"""Vobiz.ai India telephony backend: REST client, call store, VobizXML, and Pipecat serializer.

Implements Vobiz.ai's native WebSocket media-streaming and REST Call APIs without
relying on ``PlivoFrameSerializer`` (which hardcodes Plivo Basic Auth,
``api.plivo.com``, and 8 kHz G.711 μ-law):

- REST authentication uses ``X-Auth-ID`` and ``X-Auth-Token`` headers against
  ``https://api.vobiz.ai/api/v1/Account/{auth_id}/Call/``.
- VobizXML ``<Stream>`` requests HD Linear PCM (``audio/x-l16;rate=16000``) and
  XML-escapes the signed WebSocket URL.
- ``VobizFrameSerializer`` dynamically adapts to both ``audio/x-l16`` (8/16/24 kHz
  signed 16-bit LE PCM) and ``audio/x-mulaw`` (8 kHz G.711 μ-law) from the Vobiz
  ``start`` event, streams outbound audio as ``playAudio`` (default 24 kHz HD
  ``audio/x-l16``), maps ``InterruptionFrame`` to ``clearAudio``, maps inbound
  ``dtmf`` events to ``InputDTMFFrame``, performs best-effort Vobiz ``DELETE``
  hangup on ``EndFrame``/``CancelFrame``, and safely drops browser-only frames.

Pipecat modules are imported lazily on first access to ``VobizFrameSerializer``
so importing ``server`` or calling HTTP status/config routes never eagerly loads
media SDKs.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import urlencode, urlparse
from uuid import uuid4
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import quoteattr as xml_quoteattr

import httpx
from loguru import logger

if TYPE_CHECKING:
    from pipecat.serializers.base_serializer import FrameSerializer

VOBIZ_DEFAULT_API_BASE_URL = "https://api.vobiz.ai"
VOBIZ_SIGNUP_URL = "https://console.vobiz.ai/"

VOBIZ_AUDIO_ENCODING_L16 = "audio/x-l16"
VOBIZ_AUDIO_ENCODING_MULAW = "audio/x-mulaw"
VOBIZ_DEFAULT_INBOUND_CONTENT_TYPE = "audio/x-l16;rate=16000"
VOBIZ_DEFAULT_OUTBOUND_ENCODING = VOBIZ_AUDIO_ENCODING_L16
VOBIZ_DEFAULT_OUTBOUND_SAMPLE_RATE = 24000
VOBIZ_FALLBACK_AUDIO_FORMAT = "audio/x-mulaw;rate=8000"

VOBIZ_REQUIRED_OUTBOUND_ENV_VARS: tuple[str, ...] = (
    "VOBIZ_AUTH_ID",
    "VOBIZ_AUTH_TOKEN",
    "VOBIZ_FROM_NUMBER",
    "VOBIZ_PUBLIC_BASE_URL",
)

_INDIAN_MOBILE_10_RE = re.compile(r"^[6-9]\d{9}$")
_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
_PHONE_STRIP_RE = re.compile(r"[\s\-()]+")
_RATE_PARAM_RE = re.compile(r"(?:^|;)\s*rate\s*=\s*(\d+)", re.IGNORECASE)

_TRUTHY = frozenset({"1", "true", "yes", "on", "enabled"})

_ENGINE_ALIASES: dict[str, str] = {
    "live": "live",
    "gemini-live": "live",
    "cascade": "cascade",
    "tts-llm-stt": "cascade",
}

_TELEPHONY_NOISE_LANE_TO_PIPELINE: dict[str, str] = {
    "split_lane": "split",
    "split": "split",
    "single_denoised": "inline",
    "inline": "inline",
    "raw": "off",
    "off": "off",
}

_PIPELINE_TO_TELEPHONY_NOISE_LANE: dict[str, str] = {
    "split": "split_lane",
    "inline": "single_denoised",
    "off": "raw",
}

_DENOISER_CHOICES: frozenset[str] = frozenset({"auto", "krisp", "aic", "dpdfnet", "none"})

_L16_ENCODING_ALIASES = frozenset({
    "audio/x-l16",
    "audio/l16",
    "audio/pcm",
    "l16",
    "pcm",
    "pcm16",
    "linear16",
})
_MULAW_ENCODING_ALIASES = frozenset({
    "audio/x-mulaw",
    "audio/mulaw",
    "audio/pcmu",
    "mulaw",
    "ulaw",
    "pcmu",
    "g711_ulaw",
})

_PROCESS_FALLBACK_SECRET = secrets.token_urlsafe(32)
_MAX_STORED_SESSIONS = 500
_ENDED_SESSION_TTL_SECS = 86400.0
_DEFAULT_RINGING_TTL_SECS = 180.0
_DEFAULT_CONNECTED_TTL_SECS = 3600.0
_DEFAULT_MAX_CALL_SECS = 900.0
_DEFAULT_MAX_CONCURRENT_CALLS = 3
_DEFAULT_RATE_LIMIT_PER_IP = 5
_DEFAULT_RATE_LIMIT_IP_WINDOW_SECS = 600.0
_DEFAULT_RATE_LIMIT_PER_NUMBER = 3
_DEFAULT_RATE_LIMIT_NUMBER_WINDOW_SECS = 300.0
_DEFAULT_AUTH_FAIL_LIMIT_PER_IP = 10
_DEFAULT_AUTH_FAIL_WINDOW_SECS = 600.0
_MAX_RATE_LIMIT_KEYS = 4096
_MIN_DIAL_PIN_LENGTH = 12
_SIGNED_HINT_TTL_SECS = 300
_DEFAULT_ALLOWED_PREFIXES: tuple[str, ...] = ("+91",)
_ACTIVE_STATUSES = frozenset({"ringing", "answered", "connected"})


def _parse_csv_env(name: str) -> tuple[str, ...]:
    raw = os.getenv(name)
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _is_loopback_base_url(base_url: str) -> bool:
    if not base_url:
        return True
    parsed = urlparse(base_url)
    host = (parsed.hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in _TRUTHY


def _parse_positive_int(raw: Any, default: int) -> int:
    try:
        value = int(raw)
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


def _parse_positive_float(raw: Any, default: float) -> float:
    try:
        value = float(raw)
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


def normalize_audio_encoding(
    encoding: Optional[str],
    default: str = VOBIZ_AUDIO_ENCODING_L16,
) -> str:
    """Normalize a MIME or shorthand audio encoding to ``audio/x-l16`` or ``audio/x-mulaw``."""
    if not encoding:
        return default
    base = str(encoding).split(";", 1)[0].strip().lower()
    if base in _L16_ENCODING_ALIASES:
        return VOBIZ_AUDIO_ENCODING_L16
    if base in _MULAW_ENCODING_ALIASES:
        return VOBIZ_AUDIO_ENCODING_MULAW
    return default


def extract_rate_from_content_type(content_type: Optional[str]) -> Optional[int]:
    """Extract an integer ``rate=<Hz>`` parameter from a MIME contentType string."""
    if not content_type:
        return None
    match = _RATE_PARAM_RE.search(str(content_type))
    if not match:
        return None
    rate = int(match.group(1))
    return rate if rate > 0 else None


def normalize_phone_number(raw: Any) -> str:
    """Normalize Indian 10-digit numbers and validate strict E.164 format.

    Strips spaces, hyphens, and parentheses. A 10-digit Indian mobile number
    matching ``^[6-9]\\d{9}$`` is prefixed with ``+91``. The resulting number
    must match strict E.164 ``^\\+[1-9]\\d{6,14}$`` or ``ValueError`` is raised.
    """
    if not isinstance(raw, str):
        raise ValueError("Phone number must be a string.")
    cleaned = _PHONE_STRIP_RE.sub("", raw.strip())
    if not cleaned:
        raise ValueError("Phone number is required.")
    if _INDIAN_MOBILE_10_RE.fullmatch(cleaned):
        cleaned = f"+91{cleaned}"
    if not _E164_RE.fullmatch(cleaned):
        raise ValueError(
            "Invalid phone number. Provide an E.164 number (e.g. +919876543210) "
            "or a 10-digit Indian mobile number."
        )
    return cleaned


def normalize_telephony_engine(raw: Optional[str], default: str = "live") -> str:
    """Normalize engine selection to ``live`` or ``cascade``."""
    if raw is None or not str(raw).strip():
        return default
    key = str(raw).strip().lower()
    resolved = _ENGINE_ALIASES.get(key)
    if not resolved:
        raise ValueError(f"Unsupported engine {raw!r}; expected 'live' or 'cascade'.")
    return resolved


def normalize_telephony_noise_lane(
    raw: Optional[str],
    default: str = "split_lane",
) -> tuple[str, str]:
    """Return ``(api_noise_lane, pipeline_noise_lane)``.

    Accepts both API labels (``split_lane``, ``single_denoised``, ``raw``) and
    pipeline labels (``split``, ``inline``, ``off``).
    """
    candidate = default if (raw is None or not str(raw).strip()) else str(raw).strip().lower()
    pipeline_lane = _TELEPHONY_NOISE_LANE_TO_PIPELINE.get(candidate)
    if pipeline_lane is None:
        raise ValueError(
            f"Unsupported noise_lane {raw!r}; expected one of "
            "'split_lane', 'single_denoised', 'raw'."
        )
    return _PIPELINE_TO_TELEPHONY_NOISE_LANE[pipeline_lane], pipeline_lane


def normalize_telephony_denoiser(raw: Optional[str], default: str = "auto") -> str:
    """Validate and normalize the requested denoiser choice."""
    candidate = default if (raw is None or not str(raw).strip()) else str(raw).strip().lower()
    if candidate not in _DENOISER_CHOICES:
        raise ValueError(
            f"Unsupported denoiser {raw!r}; expected one of {sorted(_DENOISER_CHOICES)}."
        )
    return candidate


def _normalize_public_base_url(raw: str) -> str:
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return ""
    lower = cleaned.lower()
    if not (lower.startswith("https://") or lower.startswith("http://")):
        return ""
    return cleaned


def http_to_ws_base_url(http_base_url: str) -> str:
    """Convert an ``http(s)://`` base URL into its ``ws(s)://`` equivalent."""
    base = http_base_url.strip().rstrip("/")
    if base.lower().startswith("https://"):
        return "wss://" + base[len("https://") :]
    if base.lower().startswith("http://"):
        return "ws://" + base[len("http://") :]
    raise ValueError(f"Invalid public base URL: {http_base_url!r}")


@dataclass(frozen=True)
class VobizConfig:
    """Runtime configuration for Vobiz.ai telephony loaded from environment variables."""

    auth_id: str = ""
    auth_token: str = ""
    from_number: str = ""
    public_base_url: str = ""
    api_base_url: str = VOBIZ_DEFAULT_API_BASE_URL
    audio_in_content_type: str = VOBIZ_DEFAULT_INBOUND_CONTENT_TYPE
    audio_out_encoding: str = VOBIZ_DEFAULT_OUTBOUND_ENCODING
    audio_out_sample_rate: int = VOBIZ_DEFAULT_OUTBOUND_SAMPLE_RATE
    allow_inbound: bool = False
    webhook_token: str = ""
    dial_pin: str = ""
    allow_unauthenticated_dial: bool = False
    allowed_prefixes: tuple[str, ...] = _DEFAULT_ALLOWED_PREFIXES
    allowed_to_numbers: frozenset[str] = frozenset()
    allowed_to_numbers_configured: bool = False
    max_concurrent_calls: int = _DEFAULT_MAX_CONCURRENT_CALLS
    rate_limit_per_ip: int = _DEFAULT_RATE_LIMIT_PER_IP
    rate_limit_ip_window_secs: float = _DEFAULT_RATE_LIMIT_IP_WINDOW_SECS
    rate_limit_per_number: int = _DEFAULT_RATE_LIMIT_PER_NUMBER
    rate_limit_number_window_secs: float = _DEFAULT_RATE_LIMIT_NUMBER_WINDOW_SECS
    ringing_ttl_secs: float = _DEFAULT_RINGING_TTL_SECS
    connected_ttl_secs: float = _DEFAULT_CONNECTED_TTL_SECS
    # Hard cap on a connected call: a voicemail greeting or on-hold music never goes idle.
    max_call_secs: float = _DEFAULT_MAX_CALL_SECS
    default_persona: str = "ai-companion"
    default_engine: str = "live"
    default_model: str = "gemini-3.8-live"
    default_voice: str = "Puck"
    default_noise_lane: str = "split_lane"
    default_denoiser: str = "auto"
    start_event_timeout_secs: float = 15.0
    signing_secret: str = ""

    @classmethod
    def from_env(cls) -> "VobizConfig":
        """Read current Vobiz settings from ``os.environ``."""
        auth_id = (os.getenv("VOBIZ_AUTH_ID") or "").strip()
        auth_token = (os.getenv("VOBIZ_AUTH_TOKEN") or "").strip()
        raw_from = (os.getenv("VOBIZ_FROM_NUMBER") or "").strip()
        from_number = ""
        if raw_from:
            try:
                from_number = normalize_phone_number(raw_from)
            except ValueError:
                from_number = raw_from
        public_base_url = _normalize_public_base_url(os.getenv("VOBIZ_PUBLIC_BASE_URL") or "")
        api_base_url = (
            (os.getenv("VOBIZ_API_BASE_URL") or VOBIZ_DEFAULT_API_BASE_URL).strip().rstrip("/")
            or VOBIZ_DEFAULT_API_BASE_URL
        )
        audio_in_content_type = (
            (os.getenv("VOBIZ_AUDIO_IN_CONTENT_TYPE") or VOBIZ_DEFAULT_INBOUND_CONTENT_TYPE).strip()
            or VOBIZ_DEFAULT_INBOUND_CONTENT_TYPE
        )
        audio_out_encoding = normalize_audio_encoding(
            os.getenv("VOBIZ_AUDIO_OUT_ENCODING"),
            default=VOBIZ_DEFAULT_OUTBOUND_ENCODING,
        )
        default_out_rate = (
            8000 if audio_out_encoding == VOBIZ_AUDIO_ENCODING_MULAW else VOBIZ_DEFAULT_OUTBOUND_SAMPLE_RATE
        )
        audio_out_sample_rate = _parse_positive_int(
            os.getenv("VOBIZ_AUDIO_OUT_SAMPLE_RATE"),
            default_out_rate,
        )
        allow_inbound = _parse_bool_env("VOBIZ_ALLOW_INBOUND", default=False)
        webhook_token = (os.getenv("VOBIZ_WEBHOOK_TOKEN") or "").strip()
        dial_pin = (os.getenv("VOBIZ_DIAL_PIN") or "").strip()
        allow_unauthenticated_dial = _parse_bool_env(
            "VOBIZ_ALLOW_UNAUTHENTICATED_DIAL", default=False
        )
        raw_prefixes = _parse_csv_env("VOBIZ_ALLOWED_PREFIXES")
        if raw_prefixes:
            allowed_prefixes = tuple(
                p if p.startswith("+") else f"+{p}" for p in raw_prefixes if p != "*"
            )
            if "*" in raw_prefixes:
                allowed_prefixes = ("+",)
        else:
            allowed_prefixes = _DEFAULT_ALLOWED_PREFIXES
        raw_allowed_numbers = _parse_csv_env("VOBIZ_ALLOWED_TO_NUMBERS")
        allowed_to: set[str] = set()
        for num in raw_allowed_numbers:
            try:
                allowed_to.add(normalize_phone_number(num))
            except ValueError:
                logger.warning(
                    "[vobiz] Ignoring invalid entry in VOBIZ_ALLOWED_TO_NUMBERS: {!r}",
                    num,
                )
        max_concurrent_calls = _parse_positive_int(
            os.getenv("VOBIZ_MAX_CONCURRENT_CALLS"), _DEFAULT_MAX_CONCURRENT_CALLS
        )
        rate_limit_per_ip = _parse_positive_int(
            os.getenv("VOBIZ_RATE_LIMIT_PER_IP"), _DEFAULT_RATE_LIMIT_PER_IP
        )
        rate_limit_ip_window_secs = _parse_positive_float(
            os.getenv("VOBIZ_RATE_LIMIT_WINDOW_SECS"), _DEFAULT_RATE_LIMIT_IP_WINDOW_SECS
        )
        rate_limit_per_number = _parse_positive_int(
            os.getenv("VOBIZ_RATE_LIMIT_PER_NUMBER"), _DEFAULT_RATE_LIMIT_PER_NUMBER
        )
        rate_limit_number_window_secs = _parse_positive_float(
            os.getenv("VOBIZ_RATE_LIMIT_NUMBER_WINDOW_SECS"),
            _DEFAULT_RATE_LIMIT_NUMBER_WINDOW_SECS,
        )
        ringing_ttl_secs = _parse_positive_float(
            os.getenv("VOBIZ_RINGING_TTL_SECS"), _DEFAULT_RINGING_TTL_SECS
        )
        connected_ttl_secs = _parse_positive_float(
            os.getenv("VOBIZ_CONNECTED_TTL_SECS"), _DEFAULT_CONNECTED_TTL_SECS
        )
        max_call_secs = _parse_positive_float(
            os.getenv("VOBIZ_MAX_CALL_SECS"), _DEFAULT_MAX_CALL_SECS
        )
        default_persona = (os.getenv("VOBIZ_DEFAULT_PERSONA") or "ai-companion").strip() or "ai-companion"
        try:
            default_engine = normalize_telephony_engine(os.getenv("VOBIZ_DEFAULT_ENGINE"), default="live")
        except ValueError:
            default_engine = "live"
        default_model = (os.getenv("VOBIZ_DEFAULT_MODEL") or "gemini-3.8-live").strip() or "gemini-3.8-live"
        default_voice = (os.getenv("VOBIZ_DEFAULT_VOICE") or "Puck").strip() or "Puck"
        try:
            default_noise_lane, _ = normalize_telephony_noise_lane(
                os.getenv("VOBIZ_DEFAULT_NOISE_LANE"), default="split_lane"
            )
        except ValueError:
            default_noise_lane = "split_lane"
        try:
            default_denoiser = normalize_telephony_denoiser(
                os.getenv("VOBIZ_DEFAULT_DENOISER"), default="auto"
            )
        except ValueError:
            default_denoiser = "auto"
        start_timeout = _parse_positive_float(
            os.getenv("VOBIZ_START_EVENT_TIMEOUT_SECS"), 15.0
        )
        signing_secret = (
            (os.getenv("VOBIZ_SIGNING_SECRET") or "").strip()
            or auth_token
            or _PROCESS_FALLBACK_SECRET
        )
        return cls(
            auth_id=auth_id,
            auth_token=auth_token,
            from_number=from_number,
            public_base_url=public_base_url,
            api_base_url=api_base_url,
            audio_in_content_type=audio_in_content_type,
            audio_out_encoding=audio_out_encoding,
            audio_out_sample_rate=audio_out_sample_rate,
            allow_inbound=allow_inbound,
            webhook_token=webhook_token,
            dial_pin=dial_pin,
            allow_unauthenticated_dial=allow_unauthenticated_dial,
            allowed_prefixes=allowed_prefixes,
            allowed_to_numbers=frozenset(allowed_to),
            allowed_to_numbers_configured=bool(raw_allowed_numbers),
            max_concurrent_calls=max_concurrent_calls,
            rate_limit_per_ip=rate_limit_per_ip,
            rate_limit_ip_window_secs=rate_limit_ip_window_secs,
            rate_limit_per_number=rate_limit_per_number,
            rate_limit_number_window_secs=rate_limit_number_window_secs,
            ringing_ttl_secs=ringing_ttl_secs,
            connected_ttl_secs=connected_ttl_secs,
            max_call_secs=max_call_secs,
            default_persona=default_persona,
            default_engine=default_engine,
            default_model=default_model,
            default_voice=default_voice,
            default_noise_lane=default_noise_lane,
            default_denoiser=default_denoiser,
            start_event_timeout_secs=start_timeout,
            signing_secret=signing_secret,
        )

    @property
    def is_public_base_url(self) -> bool:
        return bool(self.public_base_url) and not _is_loopback_base_url(self.public_base_url)

    @property
    def dial_pin_valid_strength(self) -> bool:
        return len(self.dial_pin) >= _MIN_DIAL_PIN_LENGTH

    @property
    def dial_pin_required(self) -> bool:
        """Require a strong dial PIN (>=12 chars) whenever configured or on any public URL."""
        if self.dial_pin:
            return True
        return self.is_public_base_url and not self.allow_unauthenticated_dial

    def is_destination_allowed(self, normalized_to: str) -> tuple[bool, str]:
        """Validate destination against exact allowlist and country prefix rules."""
        if self.allowed_to_numbers_configured or self.allowed_to_numbers:
            if normalized_to not in self.allowed_to_numbers:
                return (
                    False,
                    "Destination number is not in VOBIZ_ALLOWED_TO_NUMBERS.",
                )
            return True, ""
        if self.allowed_prefixes and not any(
            normalized_to.startswith(prefix) for prefix in self.allowed_prefixes
        ):
            prefixes_str = ", ".join(self.allowed_prefixes)
            return (
                False,
                f"Destination country prefix is not permitted (allowed: {prefixes_str}).",
            )
        return True, ""

    @property
    def configured(self) -> bool:
        """Whether Vobiz API credentials (``VOBIZ_AUTH_ID`` and ``VOBIZ_AUTH_TOKEN``) exist."""
        return bool(self.auth_id and self.auth_token)

    @property
    def missing_outbound_vars(self) -> list[str]:
        """Ordered list of required outbound env vars that are unset or invalid."""
        missing: list[str] = []
        if not self.auth_id:
            missing.append("VOBIZ_AUTH_ID")
        if not self.auth_token:
            missing.append("VOBIZ_AUTH_TOKEN")
        if not self.from_number:
            missing.append("VOBIZ_FROM_NUMBER")
        if not self.public_base_url:
            missing.append("VOBIZ_PUBLIC_BASE_URL")
        if self.dial_pin_required and not self.dial_pin_valid_strength:
            missing.append("VOBIZ_DIAL_PIN")
        return missing

    @property
    def ready_for_outbound(self) -> bool:
        """Whether all required outbound calling settings are configured."""
        return len(self.missing_outbound_vars) == 0

    @property
    def outbound_content_type(self) -> str:
        return f"{self.audio_out_encoding};rate={self.audio_out_sample_rate}"

    def status_payload(self, active_calls: int) -> dict[str, Any]:
        """Build the public JSON response for ``GET /api/telephony/vobiz/status``.

        Never includes ``auth_id``, ``auth_token``, ``webhook_token``,
        ``dial_pin``, or ``signing_secret``.
        """
        return {
            "configured": self.configured,
            "ready_for_outbound": self.ready_for_outbound,
            "dial_pin_required": self.dial_pin_required,
            "allowed_prefixes": list(self.allowed_prefixes),
            "max_concurrent_calls": self.max_concurrent_calls,
            "from_number": self.from_number,
            "public_base_url": self.public_base_url,
            "missing": self.missing_outbound_vars,
            "audio_format": {
                "inbound": self.audio_in_content_type,
                "outbound": self.outbound_content_type,
                "fallback": VOBIZ_FALLBACK_AUDIO_FORMAT,
            },
            "active_calls": max(0, int(active_calls)),
            "signup_url": VOBIZ_SIGNUP_URL,
        }


def sign_session_token(session_id: str, secret: str) -> str:
    """Compute a URL-safe HMAC-SHA256 token bound to ``session_id``."""
    digest = hmac.new(
        secret.encode("utf-8"),
        f"vobiz-session:{session_id}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def encode_signed_session_hint(
    session: "VobizCallSession",
    secret: str,
    *,
    ttl_secs: int = _SIGNED_HINT_TTL_SECS,
) -> str:
    """Encode an expiring HMAC-signed compact session hint for cross-instance hydration."""
    payload = {
        "sid": session.session_id,
        "dir": session.direction,
        "to": session.to_number,
        "fr": session.from_number,
        "p": session.persona,
        "tn": session.tone,
        "e": session.engine,
        "nl": session.noise_lane,
        "pl": session.pipeline_noise_lane,
        "d": session.denoiser,
        "m": session.model,
        "v": session.voice,
        "sm": session.stt_model,
        "tm": session.tts_model,
        "amb": session.ambient_sound,
        "av": session.ambient_volume,
        "at": session.ambient_typing_on_tools,
        "ex": session.expressive,
        "cn": session.caller_name,
        "l": session.language,
        "exp": int(time.time()) + max(30, int(ttl_secs)),
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body_b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(
        secret.encode("utf-8"),
        f"vobiz-hint:{body_b64}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{body_b64}.{sig_b64}"


def decode_signed_session_hint(
    hint: Optional[str],
    *,
    expected_session_id: str,
    secret: str,
) -> Optional[dict[str, Any]]:
    """Verify and decode an expiring HMAC-signed session hint."""
    if not hint or "." not in hint or not secret:
        return None
    body_b64, sig_b64 = hint.split(".", 1)
    expected_sig = base64.urlsafe_b64encode(
        hmac.new(
            secret.encode("utf-8"),
            f"vobiz-hint:{body_b64}".encode("utf-8"),
            hashlib.sha256,
        ).digest()
    ).decode("ascii").rstrip("=")
    if not verify_constant_time(sig_b64, expected_sig):
        return None
    try:
        padded = body_b64 + "=" * (-len(body_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("sid") != expected_session_id:
        return None
    exp = payload.get("exp")
    if not isinstance(exp, int) or exp < int(time.time()):
        return None
    return payload


def verify_constant_time(provided: Optional[str], expected: Optional[str]) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(str(provided), str(expected))


class VobizAPIError(RuntimeError):
    """Raised when a Vobiz REST API request fails."""

    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        super().__init__(message)


@dataclass(frozen=True)
class VobizCallCreationResult:
    """Normalized result returned by ``VobizClient.create_call()``."""

    call_uuid: str
    raw_response: dict[str, Any]


_SHARED_HTTP_LOCK = threading.Lock()
_SHARED_HTTP_CLIENTS: dict[int, tuple[Optional[asyncio.AbstractEventLoop], httpx.AsyncClient]] = {}
_LAST_WARM_AT = float("-inf")
_WARM_COOLDOWN_SECS = 20.0


def get_shared_vobiz_http_client(timeout_secs: float = 15.0) -> httpx.AsyncClient:
    """Return a keep-alive pooled ``httpx.AsyncClient`` bound to the current event loop.

    Reusing TLS connections across dial/hangup requests avoids a fresh ~600-1000 ms
    transoceanic TCP+TLS handshake to ``api.vobiz.ai`` on every call. Each event
    loop keeps its own slot so secondary loops never orphan the primary loop's pool.
    """
    try:
        current_loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    loop_key = id(current_loop) if current_loop is not None else 0

    with _SHARED_HTTP_LOCK:
        # Prune closed loops/clients from the pool map.
        stale_keys = [
            k
            for k, (lp, cl) in _SHARED_HTTP_CLIENTS.items()
            if cl.is_closed or (lp is not None and lp.is_closed())
        ]
        for k in stale_keys:
            _SHARED_HTTP_CLIENTS.pop(k, None)

        entry = _SHARED_HTTP_CLIENTS.get(loop_key)
        if entry is not None:
            loop_ref, client = entry
            if (
                not client.is_closed
                and loop_ref is current_loop
                and (current_loop is None or not current_loop.is_closed())
            ):
                return client
        new_client = httpx.AsyncClient(
            timeout=timeout_secs,
            limits=httpx.Limits(
                max_connections=16,
                max_keepalive_connections=8,
                keepalive_expiry=120.0,
            ),
        )
        _SHARED_HTTP_CLIENTS[loop_key] = (current_loop, new_client)
        return new_client


async def close_shared_vobiz_http_client() -> None:
    """Close Vobiz HTTP client pools bound to the current event loop on shutdown."""
    global _LAST_WARM_AT
    try:
        current_loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    loop_key = id(current_loop) if current_loop is not None else 0

    clients_to_close: list[httpx.AsyncClient] = []
    with _SHARED_HTTP_LOCK:
        _LAST_WARM_AT = float("-inf")
        for key in list(_SHARED_HTTP_CLIENTS.keys()):
            loop_ref, client = _SHARED_HTTP_CLIENTS[key]
            if key == loop_key or loop_ref is None or loop_ref is current_loop or loop_ref.is_closed():
                _SHARED_HTTP_CLIENTS.pop(key, None)
                if not client.is_closed:
                    clients_to_close.append(client)
    for client in clients_to_close:
        try:
            await client.aclose()
        except Exception:
            pass


async def warm_vobiz_http_client(config: Optional[VobizConfig] = None) -> None:
    """Pre-warm DNS and TLS keep-alive socket to Vobiz REST API (rate-limited to 1/20s)."""
    global _LAST_WARM_AT
    cfg = config or VobizConfig.from_env()
    if not cfg.configured:
        return
    now = time.monotonic()
    with _SHARED_HTTP_LOCK:
        if (now - _LAST_WARM_AT) < _WARM_COOLDOWN_SECS:
            return
        _LAST_WARM_AT = now
    client = get_shared_vobiz_http_client(timeout_secs=5.0)
    try:
        await client.get(
            f"{cfg.api_base_url}/api/v1/Account/{cfg.auth_id}/",
            headers={
                "X-Auth-ID": cfg.auth_id,
                "X-Auth-Token": cfg.auth_token,
                "Accept": "application/json",
            },
            timeout=5.0,
        )
    except Exception:
        pass


class VobizClient:
    """Async HTTP client for Vobiz.ai REST Call APIs using X-Auth headers."""

    def __init__(
        self,
        auth_id: str,
        auth_token: str,
        *,
        api_base_url: str = VOBIZ_DEFAULT_API_BASE_URL,
        timeout_secs: float = 15.0,
        http_client: Optional[httpx.AsyncClient] = None,
    ):
        self._auth_id = auth_id.strip()
        self._auth_token = auth_token.strip()
        self._api_base_url = api_base_url.strip().rstrip("/") or VOBIZ_DEFAULT_API_BASE_URL
        self._timeout_secs = timeout_secs
        self._http_client = http_client

    def _active_http_client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        return get_shared_vobiz_http_client(timeout_secs=self._timeout_secs)

    @property
    def auth_headers(self) -> dict[str, str]:
        return {
            "X-Auth-ID": self._auth_id,
            "X-Auth-Token": self._auth_token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def calls_url(self) -> str:
        return f"{self._api_base_url}/api/v1/Account/{self._auth_id}/Call/"

    def call_detail_url(self, call_uuid: str) -> str:
        clean_uuid = str(call_uuid).strip().strip("/")
        return f"{self._api_base_url}/api/v1/Account/{self._auth_id}/Call/{clean_uuid}/"

    async def create_call(
        self,
        *,
        to_number: str,
        from_number: str,
        answer_url: str,
        hangup_url: str,
        answer_method: str = "POST",
        hangup_method: str = "POST",
    ) -> VobizCallCreationResult:
        """Initiate an outbound call via ``POST /api/v1/Account/{auth_id}/Call/``."""
        payload = {
            "from": from_number,
            "to": to_number,
            "answer_url": answer_url,
            "answer_method": answer_method,
            "hangup_url": hangup_url,
            "hangup_method": hangup_method,
        }
        url = self.calls_url()
        client = self._active_http_client()
        response = await client.post(
            url,
            headers=self.auth_headers,
            json=payload,
            timeout=self._timeout_secs,
        )

        if response.status_code < 200 or response.status_code >= 300:
            detail = self._extract_error_detail(response)
            raise VobizAPIError(
                response.status_code,
                f"Vobiz create_call failed ({response.status_code}): {detail}",
            )

        try:
            data = response.json()
            if not isinstance(data, dict):
                data = {"raw": data}
        except ValueError:
            data = {}

        call_uuid = self._extract_call_uuid(data)
        return VobizCallCreationResult(call_uuid=call_uuid, raw_response=data)

    async def hangup_call(self, call_uuid: str) -> bool:
        """Terminate an active call via ``DELETE /api/v1/Account/{auth_id}/Call/{call_uuid}/``.

        Returns ``True`` if Vobiz accepted the hangup (200/202/204) or reported
        the call already terminated (404), ``False`` otherwise.
        """
        if not call_uuid or not self._auth_id or not self._auth_token:
            return False
        url = self.call_detail_url(call_uuid)
        client = self._active_http_client()
        response = await client.delete(
            url,
            headers=self.auth_headers,
            timeout=self._timeout_secs,
        )

        if response.status_code in (200, 202, 204, 404):
            logger.debug(f"[vobiz] Hangup call {call_uuid} -> HTTP {response.status_code}")
            return True

        detail = self._extract_error_detail(response)
        logger.warning(
            f"[vobiz] Failed to hang up call {call_uuid}: HTTP {response.status_code} ({detail})"
        )
        return False

    @staticmethod
    def _extract_call_uuid(data: dict[str, Any]) -> str:
        for key in ("request_uuid", "call_uuid", "callId", "uuid", "api_id"):
            val = data.get(key)
            if isinstance(val, list) and val:
                val = val[0]
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""

    def _extract_error_detail(self, response: httpx.Response) -> str:
        detail = ""
        try:
            body = response.json()
            if isinstance(body, dict):
                for key in ("error", "message", "detail"):
                    if body.get(key):
                        detail = str(body[key])[:300]
                        break
        except ValueError:
            pass
        if not detail:
            text = (response.text or "").strip()
            detail = text[:300] if text else "Unexpected Vobiz API error"
        if self._auth_token:
            detail = detail.replace(self._auth_token, "[redacted]")
        return detail


def build_vobiz_stream_xml(
    ws_url: str,
    *,
    content_type: str = VOBIZ_DEFAULT_INBOUND_CONTENT_TYPE,
    bidirectional: bool = True,
    audio_track: str = "inbound",
    keep_call_alive: bool = True,
) -> str:
    """Render properly XML-escaped VobizXML ``<Response><Stream>...</Stream></Response>``."""
    escaped_url = xml_escape(ws_url, entities={'"': "&quot;", "'": "&apos;"})
    bidir_attr = xml_quoteattr("true" if bidirectional else "false")
    track_attr = xml_quoteattr(audio_track)
    content_type_attr = xml_quoteattr(content_type)
    keep_alive_attr = xml_quoteattr("true" if keep_call_alive else "false")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        f"  <Stream bidirectional={bidir_attr} audioTrack={track_attr} "
        f"contentType={content_type_attr} keepCallAlive={keep_alive_attr}>"
        f"{escaped_url}</Stream>\n"
        "</Response>\n"
    )


def build_vobiz_ws_url(
    public_base_url: str,
    session_id: str,
    token: str,
    *,
    hint: Optional[str] = None,
) -> str:
    """Build the signed WebSocket URL embedded in VobizXML ``<Stream>``."""
    ws_base = http_to_ws_base_url(public_base_url)
    params = {"session_id": session_id, "token": token}
    if hint:
        params["hint"] = hint
    query = urlencode(params)
    return f"{ws_base}/ws/vobiz?{query}"


@dataclass
class VobizCallSession:
    """In-memory state for a single Vobiz outbound or inbound telephony call."""

    session_id: str
    token: str
    direction: str
    status: str
    to_number: str
    from_number: str
    persona: str
    engine: str
    noise_lane: str
    pipeline_noise_lane: str
    denoiser: str
    started_at: str
    created_monotonic: float
    call_uuid: Optional[str] = None
    stream_id: Optional[str] = None
    model: Optional[str] = None
    voice: Optional[str] = None
    tone: str = "professional"
    stt_model: Optional[str] = None
    tts_model: Optional[str] = None
    ambient_sound: str = "office"
    ambient_volume: float = 0.10
    ambient_typing_on_tools: bool = True
    expressive: bool = True
    caller_name: Optional[str] = None
    language: Optional[str] = None
    ended_at: Optional[str] = None
    ended_monotonic: Optional[float] = None
    error: Optional[str] = None
    ws_connected: bool = False
    ws_owner: Optional[str] = None
    hydrated_from_hint: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize call state for ``GET/DELETE /api/telephony/vobiz/calls/{session_id}``."""
        return {
            "session_id": self.session_id,
            "status": self.status,
            "call_uuid": self.call_uuid,
            "to": self.to_number,
            "from": self.from_number,
            "persona": self.persona,
            "engine": self.engine,
            "noise_lane": self.noise_lane,
            "denoiser": self.denoiser,
            "caller_name": self.caller_name,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "error": self.error,
        }

    def to_create_response(self) -> dict[str, Any]:
        """Serialize call creation payload for ``POST /api/telephony/vobiz/call``."""
        return {
            "session_id": self.session_id,
            "call_uuid": self.call_uuid,
            "status": self.status,
            "to": self.to_number,
            "from": self.from_number,
            "persona": self.persona,
            "engine": self.engine,
            "noise_lane": self.noise_lane,
        }


class VobizCallStore:
    """Thread-safe in-memory registry for Vobiz telephony call sessions."""

    def __init__(self, *, max_sessions: int = _MAX_STORED_SESSIONS):
        self._lock = threading.Lock()
        self._sessions: dict[str, VobizCallSession] = {}
        self._ip_dial_times: dict[str, list[float]] = {}
        self._number_dial_times: dict[str, list[float]] = {}
        self._auth_fail_times: dict[str, list[float]] = {}
        self._max_sessions = max_sessions

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()
            self._ip_dial_times.clear()
            self._number_dial_times.clear()
            self._auth_fail_times.clear()

    def is_auth_rate_limited(
        self,
        client_ip: str,
        *,
        limit: int = _DEFAULT_AUTH_FAIL_LIMIT_PER_IP,
        window_secs: float = _DEFAULT_AUTH_FAIL_WINDOW_SECS,
    ) -> bool:
        now = time.monotonic()
        ip_key = (client_ip or "unknown").strip() or "unknown"
        with self._lock:
            self._prune_bucket_locked(self._auth_fail_times, now, window_secs)
            recent = [t for t in self._auth_fail_times.get(ip_key, ()) if (now - t) < window_secs]
            if recent:
                self._auth_fail_times[ip_key] = recent
            else:
                self._auth_fail_times.pop(ip_key, None)
            return len(recent) >= limit

    def record_auth_failure(
        self,
        client_ip: str,
        *,
        limit: int = _DEFAULT_AUTH_FAIL_LIMIT_PER_IP,
        window_secs: float = _DEFAULT_AUTH_FAIL_WINDOW_SECS,
    ) -> bool:
        """Record a failed PIN attempt and return True if the IP is now locked out."""
        now = time.monotonic()
        ip_key = (client_ip or "unknown").strip() or "unknown"
        with self._lock:
            self._prune_bucket_locked(self._auth_fail_times, now, window_secs)
            recent = [t for t in self._auth_fail_times.get(ip_key, ()) if (now - t) < window_secs]
            recent.append(now)
            self._auth_fail_times[ip_key] = recent
            if len(self._auth_fail_times) > _MAX_RATE_LIMIT_KEYS:
                self._cap_bucket_locked(self._auth_fail_times)
            return len(recent) >= limit

    def check_and_record_dial_quota(
        self,
        client_ip: str,
        to_number: str,
        *,
        max_concurrent: int = _DEFAULT_MAX_CONCURRENT_CALLS,
        per_ip_limit: int = _DEFAULT_RATE_LIMIT_PER_IP,
        ip_window_secs: float = _DEFAULT_RATE_LIMIT_IP_WINDOW_SECS,
        per_number_limit: int = _DEFAULT_RATE_LIMIT_PER_NUMBER,
        number_window_secs: float = _DEFAULT_RATE_LIMIT_NUMBER_WINDOW_SECS,
        ringing_ttl_secs: float = _DEFAULT_RINGING_TTL_SECS,
        connected_ttl_secs: float = _DEFAULT_CONNECTED_TTL_SECS,
    ) -> tuple[bool, str]:
        """Enforce concurrency cap plus per-IP and per-destination sliding-window limits."""
        now = time.monotonic()
        ip_key = (client_ip or "unknown").strip() or "unknown"
        with self._lock:
            self._prune_locked(
                ringing_ttl_secs=ringing_ttl_secs,
                connected_ttl_secs=connected_ttl_secs,
                ip_window_secs=ip_window_secs,
                number_window_secs=number_window_secs,
            )
            active = sum(1 for s in self._sessions.values() if s.status in _ACTIVE_STATUSES)
            if active >= max_concurrent:
                return (
                    False,
                    f"Concurrent call limit reached ({active}/{max_concurrent}). Wait for an active call to finish.",
                )

            ip_recent = [t for t in self._ip_dial_times.get(ip_key, ()) if (now - t) < ip_window_secs]
            if len(ip_recent) >= per_ip_limit:
                self._ip_dial_times[ip_key] = ip_recent
                return (
                    False,
                    f"Rate limit exceeded: max {per_ip_limit} calls per {int(ip_window_secs)}s from this client.",
                )

            num_recent = [
                t for t in self._number_dial_times.get(to_number, ()) if (now - t) < number_window_secs
            ]
            if len(num_recent) >= per_number_limit:
                self._number_dial_times[to_number] = num_recent
                return (
                    False,
                    f"Rate limit exceeded: max {per_number_limit} calls per {int(number_window_secs)}s to this number.",
                )

            ip_recent.append(now)
            num_recent.append(now)
            self._ip_dial_times[ip_key] = ip_recent
            self._number_dial_times[to_number] = num_recent
            if len(self._ip_dial_times) > _MAX_RATE_LIMIT_KEYS:
                self._cap_bucket_locked(self._ip_dial_times)
            if len(self._number_dial_times) > _MAX_RATE_LIMIT_KEYS:
                self._cap_bucket_locked(self._number_dial_times)
            return True, ""

    def _hydrate_from_hint_locked(
        self,
        session_id: str,
        token: str,
        hint: Optional[str],
        signing_secret: str,
    ) -> Optional[VobizCallSession]:
        if not hint or not signing_secret:
            return None
        expected_tok = sign_session_token(session_id, signing_secret)
        if not verify_constant_time(token, expected_tok):
            return None
        payload = decode_signed_session_hint(
            hint, expected_session_id=session_id, secret=signing_secret
        )
        if payload is None:
            return None
        session = VobizCallSession(
            session_id=session_id,
            token=expected_tok,
            direction=str(payload.get("dir") or "outbound"),
            status="ringing",
            to_number=str(payload.get("to") or ""),
            from_number=str(payload.get("fr") or ""),
            persona=str(payload.get("p") or "ai-companion"),
            engine=str(payload.get("e") or "live"),
            noise_lane=str(payload.get("nl") or "split_lane"),
            pipeline_noise_lane=str(payload.get("pl") or "split"),
            denoiser=str(payload.get("d") or "auto"),
            started_at=_utc_now_iso(),
            created_monotonic=time.monotonic(),
            model=payload.get("m"),
            voice=payload.get("v"),
            tone=str(payload.get("tn") or "professional"),
            stt_model=payload.get("sm"),
            tts_model=payload.get("tm"),
            ambient_sound=str(payload.get("amb") or "office"),
            ambient_volume=float(payload["av"]) if isinstance(payload.get("av"), (int, float)) else 0.10,
            ambient_typing_on_tools=bool(payload.get("at", True)),
            expressive=bool(payload.get("ex", True)),
            caller_name=payload.get("cn"),
            language=payload.get("l"),
            hydrated_from_hint=True,
        )
        self._prune_locked()
        self._sessions[session_id] = session
        return session

    def create(
        self,
        *,
        signing_secret: str,
        direction: str,
        to_number: str,
        from_number: str,
        persona: str,
        engine: str,
        noise_lane: str,
        pipeline_noise_lane: str,
        denoiser: str,
        model: Optional[str] = None,
        voice: Optional[str] = None,
        tone: str = "professional",
        stt_model: Optional[str] = None,
        tts_model: Optional[str] = None,
        ambient_sound: str = "office",
        ambient_volume: float = 0.10,
        ambient_typing_on_tools: bool = True,
        expressive: bool = True,
        caller_name: Optional[str] = None,
        language: Optional[str] = None,
        call_uuid: Optional[str] = None,
        status: str = "ringing",
    ) -> VobizCallSession:
        session_id = uuid4().hex
        token = sign_session_token(session_id, signing_secret)
        session = VobizCallSession(
            session_id=session_id,
            token=token,
            direction=direction,
            status=status,
            to_number=to_number,
            from_number=from_number,
            persona=persona,
            engine=engine,
            noise_lane=noise_lane,
            pipeline_noise_lane=pipeline_noise_lane,
            denoiser=denoiser,
            started_at=_utc_now_iso(),
            created_monotonic=time.monotonic(),
            call_uuid=call_uuid,
            model=model,
            voice=voice,
            tone=tone,
            stt_model=stt_model,
            tts_model=tts_model,
            ambient_sound=ambient_sound,
            ambient_volume=ambient_volume,
            ambient_typing_on_tools=ambient_typing_on_tools,
            expressive=expressive,
            caller_name=caller_name,
            language=language,
        )
        with self._lock:
            self._prune_locked()
            self._sessions[session_id] = session
        return session

    def get(self, session_id: Optional[str]) -> Optional[VobizCallSession]:
        if not session_id:
            return None
        with self._lock:
            self._prune_locked()
            return self._sessions.get(session_id)

    def find_by_call_uuid(self, call_uuid: Optional[str]) -> Optional[VobizCallSession]:
        if not call_uuid:
            return None
        clean = str(call_uuid).strip()
        with self._lock:
            for session in self._sessions.values():
                if session.call_uuid and session.call_uuid == clean:
                    return session
        return None

    def authorize_token(
        self,
        session_id: Optional[str],
        token: Optional[str],
        *,
        hint: Optional[str] = None,
        signing_secret: str = "",
    ) -> Optional[VobizCallSession]:
        if not session_id or not token:
            return None
        with self._lock:
            self._prune_locked()
            session = self._sessions.get(session_id)
            if session is None:
                session = self._hydrate_from_hint_locked(
                    session_id, token, hint, signing_secret
                )
            if session is None:
                return None
            if not verify_constant_time(token, session.token):
                return None
            return session

    def authorize_ws(
        self,
        session_id: Optional[str],
        token: Optional[str],
        *,
        hint: Optional[str] = None,
        signing_secret: str = "",
        ws_owner: Optional[str] = None,
    ) -> Optional[VobizCallSession]:
        """Validate WebSocket token and claim the single active media stream slot."""
        if not session_id or not token:
            return None
        with self._lock:
            self._prune_locked()
            session = self._sessions.get(session_id)
            if session is None:
                session = self._hydrate_from_hint_locked(
                    session_id, token, hint, signing_secret
                )
            if session is None:
                return None
            if not verify_constant_time(token, session.token):
                return None
            if session.status in ("ended", "failed") or session.ws_connected:
                return None
            session.ws_connected = True
            session.ws_owner = ws_owner
            return session

    def set_call_uuid(self, session_id: str, call_uuid: Optional[str]) -> Optional[VobizCallSession]:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None and call_uuid:
                session.call_uuid = str(call_uuid).strip()
            return session

    def mark_answered(self, session_id: str, *, call_uuid: Optional[str] = None) -> Optional[VobizCallSession]:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            if call_uuid and not session.call_uuid:
                session.call_uuid = str(call_uuid).strip()
            if session.status == "ringing":
                session.status = "answered"
            return session

    def mark_connected(
        self,
        session_id: str,
        *,
        stream_id: Optional[str] = None,
        call_uuid: Optional[str] = None,
    ) -> Optional[VobizCallSession]:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            if stream_id:
                session.stream_id = stream_id
            if call_uuid:
                session.call_uuid = call_uuid
            if session.status not in ("ended", "failed"):
                session.status = "connected"
            return session

    def release_ws(
        self,
        session_id: str,
        *,
        remote_status: Optional[str] = None,
        discard_if_hydrated: bool = False,
        ws_owner: Optional[str] = None,
    ) -> Optional[VobizCallSession]:
        """Clear ``ws_connected`` without ending a call owned elsewhere or by a newer socket."""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            if ws_owner is not None and session.ws_owner != ws_owner:
                return session
            session.ws_connected = False
            session.ws_owner = None
            if discard_if_hydrated and session.hydrated_from_hint:
                self._sessions.pop(session_id, None)
                return None
            if remote_status == "connected" and session.status not in ("ended", "failed"):
                session.status = "connected"
            return session

    def mark_ended(
        self,
        session_id: str,
        *,
        error: Optional[str] = None,
        failed: bool = False,
    ) -> Optional[VobizCallSession]:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            session.ws_connected = False
            session.ws_owner = None
            if failed:
                session.status = "failed"
            elif session.status != "failed":
                session.status = "ended"
            if session.ended_at is None:
                session.ended_at = _utc_now_iso()
                session.ended_monotonic = time.monotonic()
            if error and not session.error:
                session.error = error
            return session

    def active_count(self) -> int:
        with self._lock:
            self._prune_locked()
            return sum(1 for s in self._sessions.values() if s.status in _ACTIVE_STATUSES)

    @staticmethod
    def _cap_bucket_locked(bucket: dict[str, list[float]]) -> None:
        if len(bucket) <= _MAX_RATE_LIMIT_KEYS:
            return
        oldest = sorted(bucket.items(), key=lambda item: item[1][-1] if item[1] else 0.0)
        for key, _ in oldest[: len(bucket) - _MAX_RATE_LIMIT_KEYS]:
            bucket.pop(key, None)

    @classmethod
    def _prune_bucket_locked(
        cls,
        bucket: dict[str, list[float]],
        now: float,
        window_secs: float,
    ) -> None:
        for key in list(bucket):
            recent = [t for t in bucket[key] if (now - t) < window_secs]
            if recent:
                bucket[key] = recent
            else:
                bucket.pop(key, None)
        cls._cap_bucket_locked(bucket)

    def _prune_locked(
        self,
        *,
        ringing_ttl_secs: float = _DEFAULT_RINGING_TTL_SECS,
        connected_ttl_secs: float = _DEFAULT_CONNECTED_TTL_SECS,
        auth_window_secs: float = _DEFAULT_AUTH_FAIL_WINDOW_SECS,
        ip_window_secs: float = _DEFAULT_RATE_LIMIT_IP_WINDOW_SECS,
        number_window_secs: float = _DEFAULT_RATE_LIMIT_NUMBER_WINDOW_SECS,
    ) -> None:
        now = time.monotonic()
        self._prune_bucket_locked(self._auth_fail_times, now, auth_window_secs)
        self._prune_bucket_locked(self._ip_dial_times, now, ip_window_secs)
        self._prune_bucket_locked(self._number_dial_times, now, number_window_secs)
        for session in self._sessions.values():
            age = now - session.created_monotonic
            if session.status in ("ringing", "answered") and not session.ws_connected and age > ringing_ttl_secs:
                session.status = "ended"
                session.ended_at = session.ended_at or _utc_now_iso()
                session.ended_monotonic = session.ended_monotonic or now
                session.error = session.error or "Call timed out waiting for answer/media stream"
            elif session.status == "connected" and age > connected_ttl_secs:
                session.ws_connected = False
                session.status = "ended"
                session.ended_at = session.ended_at or _utc_now_iso()
                session.ended_monotonic = session.ended_monotonic or now
        expired = [
            sid
            for sid, s in self._sessions.items()
            if s.ended_monotonic is not None and (now - s.ended_monotonic) > _ENDED_SESSION_TTL_SECS
        ]
        for sid in expired:
            self._sessions.pop(sid, None)
        if len(self._sessions) >= self._max_sessions:
            ended_oldest = sorted(
                (s for s in self._sessions.values() if s.status not in _ACTIVE_STATUSES),
                key=lambda s: s.created_monotonic,
            )
            excess = len(self._sessions) - self._max_sessions + 1
            for s in ended_oldest[:excess]:
                self._sessions.pop(s.session_id, None)


_DEFAULT_CALL_STORE = VobizCallStore()


def get_call_store() -> VobizCallStore:
    """Return the process-wide ``VobizCallStore`` singleton."""
    return _DEFAULT_CALL_STORE


@dataclass(frozen=True)
class VobizStartEvent:
    """Parsed metadata from a Vobiz WebSocket ``start`` event."""

    stream_id: str
    call_id: Optional[str]
    encoding: str
    sample_rate: int
    channels: int = 1


def parse_vobiz_start_event(payload: dict[str, Any]) -> Optional[VobizStartEvent]:
    """Parse a Vobiz ``start`` JSON payload into ``VobizStartEvent``."""
    if not isinstance(payload, dict) or payload.get("event") != "start":
        return None
    nested_start = payload.get("start") if isinstance(payload.get("start"), dict) else {}

    stream_id = (
        payload.get("streamId")
        or payload.get("stream_id")
        or nested_start.get("streamId")
        or nested_start.get("stream_id")
        or ""
    )
    stream_id = str(stream_id).strip()
    if not stream_id:
        return None

    call_id_raw = (
        payload.get("callId")
        or payload.get("call_id")
        or payload.get("callUuid")
        or nested_start.get("callId")
        or nested_start.get("call_id")
        or nested_start.get("callUuid")
    )
    call_id = str(call_id_raw).strip() if call_id_raw else None

    media_format = (
        payload.get("mediaFormat")
        or payload.get("media_format")
        or nested_start.get("mediaFormat")
        or nested_start.get("media_format")
        or {}
    )
    if not isinstance(media_format, dict):
        media_format = {}

    raw_encoding = (
        media_format.get("encoding")
        or media_format.get("contentType")
        or media_format.get("content_type")
        or payload.get("contentType")
    )
    encoding = normalize_audio_encoding(raw_encoding, default=VOBIZ_AUDIO_ENCODING_L16)
    default_rate = 8000 if encoding == VOBIZ_AUDIO_ENCODING_MULAW else 16000
    rate_from_mime = extract_rate_from_content_type(raw_encoding)
    raw_rate = (
        media_format.get("sampleRate")
        or media_format.get("sample_rate")
        or rate_from_mime
        or default_rate
    )
    sample_rate = _parse_positive_int(raw_rate, default_rate)
    channels = _parse_positive_int(media_format.get("channels"), 1)
    return VobizStartEvent(
        stream_id=stream_id,
        call_id=call_id,
        encoding=encoding,
        sample_rate=sample_rate,
        channels=channels,
    )


async def wait_for_vobiz_start_event(
    websocket: Any,
    *,
    timeout_secs: float = 15.0,
) -> Optional[VobizStartEvent]:
    """Read WebSocket messages until a valid Vobiz ``start`` event arrives or timeout expires."""
    deadline = time.monotonic() + max(0.1, float(timeout_secs))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError("Timed out waiting for Vobiz start event")
        message = await asyncio.wait_for(websocket.receive(), timeout=remaining)
        msg_type = message.get("type")
        if msg_type == "websocket.disconnect":
            return None
        raw = message.get("text")
        if raw is None:
            raw_bytes = message.get("bytes")
            if raw_bytes is None:
                continue
            try:
                raw = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        start_event = parse_vobiz_start_event(parsed)
        if start_event is not None:
            return start_event
        if parsed.get("event") in ("stop", "hangup"):
            return None


def _build_vobiz_frame_serializer_class():
    """Construct the Pipecat ``FrameSerializer`` subclass lazily on first access."""
    from pipecat.audio import g711
    from pipecat.audio.dtmf.types import KeypadEntry
    from pipecat.audio.utils import create_stream_resampler
    from pipecat.frames.frames import (
        CancelFrame,
        EndFrame,
        EndWorkerFrame,
        Frame,
        InputAudioRawFrame,
        InputDTMFFrame,
        InterruptionFrame,
        OutputAudioRawFrame,
    )
    from pipecat.serializers.base_serializer import FrameSerializer as _PipecatFrameSerializer

    class VobizFrameSerializer(_PipecatFrameSerializer):
        """Pipecat WebSocket ``FrameSerializer`` for Vobiz.ai India telephony streams.

        Supports native HD Linear PCM (``audio/x-l16`` at 8/16/24 kHz) and
        G.711 μ-law (``audio/x-mulaw`` at 8 kHz) with automatic inbound format
        detection from Vobiz ``start`` events.
        """

        class InputParams(_PipecatFrameSerializer.InputParams):
            """Configuration parameters for ``VobizFrameSerializer``."""

            audio_in_sample_rate: Optional[int] = None
            audio_out_sample_rate: Optional[int] = None
            inbound_encoding: str = VOBIZ_AUDIO_ENCODING_L16
            outbound_encoding: str = VOBIZ_DEFAULT_OUTBOUND_ENCODING
            pipeline_sample_rate: int = 16000
            auto_hang_up: bool = True
            ignore_rtvi_messages: bool = True
            api_base_url: str = VOBIZ_DEFAULT_API_BASE_URL

        def __init__(
            self,
            stream_id: str,
            call_id: Optional[str] = None,
            auth_id: Optional[str] = None,
            auth_token: Optional[str] = None,
            params: Optional[InputParams] = None,
            *,
            client: Optional[VobizClient] = None,
        ):
            params = params or VobizFrameSerializer.InputParams()
            super().__init__(params)
            self._params: VobizFrameSerializer.InputParams = params
            self._stream_id = str(stream_id or "").strip()
            self._call_id = str(call_id).strip() if call_id else None
            self._auth_id = str(auth_id).strip() if auth_id else None
            self._auth_token = str(auth_token).strip() if auth_token else None
            self._client = client
            self._hangup_attempted = False

            self._inbound_encoding = normalize_audio_encoding(
                params.inbound_encoding, default=VOBIZ_AUDIO_ENCODING_L16
            )
            self._outbound_encoding = normalize_audio_encoding(
                params.outbound_encoding, default=VOBIZ_DEFAULT_OUTBOUND_ENCODING
            )
            default_in_rate = 8000 if self._inbound_encoding == VOBIZ_AUDIO_ENCODING_MULAW else 16000
            self._inbound_sample_rate = _parse_positive_int(
                params.audio_in_sample_rate, default_in_rate
            )
            default_out_rate = (
                8000
                if self._outbound_encoding == VOBIZ_AUDIO_ENCODING_MULAW
                else VOBIZ_DEFAULT_OUTBOUND_SAMPLE_RATE
            )
            self._outbound_sample_rate = _parse_positive_int(
                params.audio_out_sample_rate, default_out_rate
            )
            self._params.audio_in_sample_rate = self._inbound_sample_rate
            self._params.audio_out_sample_rate = self._outbound_sample_rate
            self._input_resampler_rate = self._inbound_sample_rate
            self._logged_first_inbound = False
            self._logged_first_outbound = False
            self._inbound_frames = 0
            self._inbound_bytes = 0
            self._inbound_peak_rms = 0.0
            self._outbound_frames = 0
            self._outbound_bytes = 0
            self._outbound_peak_rms = 0.0
            self._summary_logged = False

        @staticmethod
        def _fast_pcm16_rms(pcm: bytes) -> float:
            if len(pcm) < 2:
                return 0.0
            try:
                import numpy as np

                usable = len(pcm) & ~1
                arr = np.frombuffer(pcm[:usable], dtype="<i2").astype(np.float32) / 32768.0
                return float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0
            except Exception:
                return 0.0

        def _log_stream_summary(self, reason: str) -> None:
            if self._summary_logged:
                return
            self._summary_logged = True
            logger.info(
                "[vobiz] Stream summary ({}): streamId={}, in_frames={} ({}B, peak_rms={:.4f}), "
                "out_frames={} ({}B, peak_rms={:.4f})",
                reason,
                self._stream_id,
                self._inbound_frames,
                self._inbound_bytes,
                self._inbound_peak_rms,
                self._outbound_frames,
                self._outbound_bytes,
                self._outbound_peak_rms,
            )

        @property
        def stream_id(self) -> str:
            return self._stream_id

        @property
        def call_id(self) -> Optional[str]:
            return self._call_id

        @property
        def inbound_encoding(self) -> str:
            return self._inbound_encoding

        @property
        def inbound_sample_rate(self) -> int:
            return self._inbound_sample_rate

        @property
        def outbound_encoding(self) -> str:
            return self._outbound_encoding

        @property
        def outbound_sample_rate(self) -> int:
            return self._outbound_sample_rate

        @property
        def audio_in_sample_rate(self) -> int:
            return self._inbound_sample_rate

        @property
        def audio_out_sample_rate(self) -> int:
            return self._outbound_sample_rate

        def configure_from_start_event(self, payload: dict[str, Any]) -> Optional[VobizStartEvent]:
            """Dynamically apply stream ID, call ID, encoding, and rate from a Vobiz ``start`` event."""
            parsed = parse_vobiz_start_event(payload)
            if parsed is None:
                return None
            self._stream_id = parsed.stream_id
            if parsed.call_id:
                self._call_id = parsed.call_id
            self._inbound_encoding = parsed.encoding
            if parsed.sample_rate != self._inbound_sample_rate:
                self._inbound_sample_rate = parsed.sample_rate
                self._params.audio_in_sample_rate = parsed.sample_rate
                self._input_resampler = create_stream_resampler()
                self._input_resampler_rate = parsed.sample_rate
            return parsed

        async def serialize(self, frame: Frame) -> str | bytes | None:
            """Serialize Pipecat frames to Vobiz WebSocket JSON events."""
            if isinstance(frame, (EndFrame, CancelFrame)):
                self._log_stream_summary(type(frame).__name__)
                if self._params.auto_hang_up and not self._hangup_attempted:
                    self._hangup_attempted = True
                    await self._hang_up_call()
                return None

            if isinstance(frame, InterruptionFrame):
                await self._reset_audio_out()
                return json.dumps({
                    "event": "clearAudio",
                    "streamId": self._stream_id,
                })

            if isinstance(frame, OutputAudioRawFrame):
                if not frame.audio:
                    return None
                if (
                    frame.sample_rate
                    and frame.sample_rate > 0
                    and frame.sample_rate != self._outbound_sample_rate
                ):
                    pcm = await self._resample_audio_out(frame)
                else:
                    pcm = frame.audio
                if len(pcm) % 2:
                    pcm = pcm[:-1]
                if not pcm:
                    return None

                if self._outbound_encoding == VOBIZ_AUDIO_ENCODING_MULAW:
                    wire_bytes = g711.pcm_to_ulaw(pcm)
                    content_type = VOBIZ_AUDIO_ENCODING_MULAW
                else:
                    wire_bytes = pcm
                    content_type = VOBIZ_AUDIO_ENCODING_L16

                payload_b64 = base64.b64encode(wire_bytes).decode("ascii")
                self._outbound_frames += 1
                self._outbound_bytes += len(wire_bytes)
                if self._outbound_frames <= 5 or (self._outbound_frames % 25) == 0:
                    rms = self._fast_pcm16_rms(pcm)
                    if rms > self._outbound_peak_rms:
                        self._outbound_peak_rms = rms
                if not self._logged_first_outbound:
                    self._logged_first_outbound = True
                    logger.info(
                        "[vobiz] Sending first playAudio frame (streamId={}, contentType={}, sampleRate={}, bytes={})",
                        self._stream_id,
                        content_type,
                        self._outbound_sample_rate,
                        len(wire_bytes),
                    )
                return json.dumps({
                    "event": "playAudio",
                    "streamId": self._stream_id,
                    "media": {
                        "contentType": content_type,
                        "sampleRate": self._outbound_sample_rate,
                        "payload": payload_b64,
                    },
                })

            # Drop all browser-only / RTVI / telemetry / control frames cleanly.
            return None

        async def deserialize(self, data: str | bytes) -> Frame | None:
            """Deserialize Vobiz WebSocket JSON messages into Pipecat frames."""
            if isinstance(data, bytes):
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    return None
            elif isinstance(data, str):
                text = data
            else:
                return None

            try:
                message = json.loads(text)
            except ValueError:
                logger.warning("[vobiz] Ignoring malformed JSON frame on WebSocket")
                return None

            if not isinstance(message, dict):
                return None

            event = message.get("event")
            if event == "start":
                self.configure_from_start_event(message)
                return None

            if event == "media":
                media = message.get("media")
                if not isinstance(media, dict):
                    return None
                track = media.get("track")
                if isinstance(track, str) and track.strip().lower() == "outbound":
                    return None
                payload_b64 = media.get("payload")
                if not isinstance(payload_b64, str) or not payload_b64:
                    return None
                try:
                    raw_bytes = base64.b64decode(payload_b64, validate=False)
                except (binascii.Error, ValueError):
                    logger.warning("[vobiz] Ignoring invalid base64 media payload")
                    return None
                if not raw_bytes:
                    return None

                packet_mime = media.get("contentType") or media.get("encoding")
                encoding = (
                    normalize_audio_encoding(packet_mime, default=self._inbound_encoding)
                    if packet_mime
                    else self._inbound_encoding
                )
                packet_rate = (
                    media.get("sampleRate")
                    or media.get("sample_rate")
                    or extract_rate_from_content_type(packet_mime)
                    or self._inbound_sample_rate
                )
                in_rate = _parse_positive_int(packet_rate, self._inbound_sample_rate)

                if not self._logged_first_inbound:
                    self._logged_first_inbound = True
                    logger.info(
                        "[vobiz] Received first media frame (streamId={}, encoding={}, inRate={}, bytes={})",
                        self._stream_id,
                        encoding,
                        in_rate,
                        len(raw_bytes),
                    )
                if encoding == VOBIZ_AUDIO_ENCODING_MULAW:
                    pcm_bytes = g711.ulaw_to_pcm(raw_bytes)
                else:
                    pcm_bytes = raw_bytes[:-1] if (len(raw_bytes) % 2) else raw_bytes
                    if not pcm_bytes:
                        return None

                self._inbound_frames += 1
                self._inbound_bytes += len(pcm_bytes)
                if self._inbound_frames <= 5 or (self._inbound_frames % 10) == 0:
                    rms = self._fast_pcm16_rms(pcm_bytes)
                    if rms > self._inbound_peak_rms:
                        self._inbound_peak_rms = rms

                target_rate = (
                    self._sample_rate
                    if self._sample_rate > 0
                    else _parse_positive_int(self._params.pipeline_sample_rate, 16000)
                )
                if in_rate != target_rate:
                    if in_rate != self._input_resampler_rate:
                        self._input_resampler = create_stream_resampler()
                        self._input_resampler_rate = in_rate
                    pcm_bytes = await self._input_resampler.resample(pcm_bytes, in_rate, target_rate)
                    if not pcm_bytes:
                        return None

                return InputAudioRawFrame(
                    audio=pcm_bytes,
                    num_channels=1,
                    sample_rate=target_rate,
                )

            if event == "dtmf":
                dtmf_obj = message.get("dtmf")
                digit = (
                    dtmf_obj.get("digit")
                    if isinstance(dtmf_obj, dict)
                    else message.get("digit")
                )
                if digit is None:
                    return None
                digit_str = str(digit).strip()
                if not digit_str:
                    return None
                try:
                    return InputDTMFFrame(KeypadEntry(digit_str))
                except ValueError:
                    logger.warning(f"[vobiz] Ignoring invalid DTMF digit: {digit_str!r}")
                    return None

            if event in ("stop", "hangup"):
                self._log_stream_summary(f"inbound_{event}")
                return EndWorkerFrame()

            if event in ("error", "clearedAudio", "playedAudio"):
                log_fn = logger.warning if event == "error" else logger.debug
                log_fn("[vobiz] Received event={!r} streamId={} payload={}", event, self._stream_id, str(message)[:240])
                return None

            return None

        async def _hang_up_call(self) -> None:
            if not self._call_id:
                return
            client = self._client
            if client is None:
                if not (self._auth_id and self._auth_token):
                    return
                client = VobizClient(
                    self._auth_id,
                    self._auth_token,
                    api_base_url=self._params.api_base_url,
                )
            try:
                await client.hangup_call(self._call_id)
            except Exception as exc:
                logger.warning(f"[vobiz] Best-effort hangup failed for {self._call_id}: {exc}")

    VobizFrameSerializer.__module__ = __name__
    VobizFrameSerializer.__qualname__ = "VobizFrameSerializer"
    VobizFrameSerializer.InputParams.__module__ = __name__
    VobizFrameSerializer.InputParams.__qualname__ = "VobizFrameSerializer.InputParams"
    return VobizFrameSerializer


def __getattr__(name: str) -> Any:
    if name == "VobizFrameSerializer":
        cls = _build_vobiz_frame_serializer_class()
        globals()["VobizFrameSerializer"] = cls
        return cls
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "VOBIZ_AUDIO_ENCODING_L16",
    "VOBIZ_AUDIO_ENCODING_MULAW",
    "VOBIZ_DEFAULT_API_BASE_URL",
    "VOBIZ_DEFAULT_INBOUND_CONTENT_TYPE",
    "VOBIZ_DEFAULT_OUTBOUND_ENCODING",
    "VOBIZ_DEFAULT_OUTBOUND_SAMPLE_RATE",
    "VOBIZ_FALLBACK_AUDIO_FORMAT",
    "VOBIZ_REQUIRED_OUTBOUND_ENV_VARS",
    "VOBIZ_SIGNUP_URL",
    "VobizAPIError",
    "VobizCallCreationResult",
    "VobizCallSession",
    "VobizCallStore",
    "VobizClient",
    "VobizConfig",
    "VobizFrameSerializer",
    "VobizStartEvent",
    "build_vobiz_stream_xml",
    "build_vobiz_ws_url",
    "close_shared_vobiz_http_client",
    "extract_rate_from_content_type",
    "get_call_store",
    "get_shared_vobiz_http_client",
    "http_to_ws_base_url",
    "normalize_audio_encoding",
    "normalize_phone_number",
    "normalize_telephony_denoiser",
    "normalize_telephony_engine",
    "normalize_telephony_noise_lane",
    "parse_vobiz_start_event",
    "sign_session_token",
    "verify_constant_time",
    "wait_for_vobiz_start_event",
    "warm_vobiz_http_client",
]

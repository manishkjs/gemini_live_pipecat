"""Server-side session broker for the Gemini Live Interactions API (WebRTC).

The browser connects directly to Google's WebRTC edge using an ephemeral,
interaction-scoped ``auth_token`` minted here. ``GEMINI_API_KEY`` stays on the
server, and each active interaction is bound to the authenticated caller who
created it for tool execution and token revocation.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote

import httpx
from loguru import logger

LIVE_INTERACTIONS_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DUPLEX_MODEL = "gemini-live-duplex-1"
VALID_DUPLEX_THINKING_LEVELS = ("low", "medium", "high")
DEFAULT_DUPLEX_THINKING_LEVEL = "medium"
DEFAULT_TOKEN_TTL_SECS = 1800
SESSION_TTL_SECS = DEFAULT_TOKEN_TTL_SECS
MAX_ACTIVE_SESSIONS = 200
MAX_SESSIONS_PER_OWNER = 10
MAX_SYSTEM_INSTRUCTION_CHARS = 120_000
MAX_VOICE_STYLE_CHARS = 400
HTTP_TIMEOUT_SECS = 20.0
REVOKE_TIMEOUT_SECS = 10.0
TOOL_TIMEOUT_SECS = 15.0

_INTERACTION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,256}$")
_VOICE_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_LANG_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,2}$")
_SECRET_REDACT_RE = re.compile(
    r"(AIzaSy[A-Za-z0-9_-]{10,}|auth_tokens/[A-Za-z0-9_-]{8,}|voicekey_[A-Za-z0-9+/=_-]{8,}|Bearer\s+[A-Za-z0-9._~+/=-]{8,})",
    re.IGNORECASE,
)
_DUPLEX_GREET_NOTE = (
    "\n\n[Full-duplex session start: Because this is a continuous full-duplex audio call "
    "without a separate text trigger, briefly greet the caller right away in character when "
    "the session begins, then listen naturally and keep replies concise.]"
)

ToolHandler = Callable[[Any], Awaitable[None]]


class LiveInteractionError(RuntimeError):
    """Raised when the upstream Live Interactions API returns an error."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def redact_upstream_text(text: str, *, limit: int = 280) -> str:
    """Strip credentials/tokens and truncate upstream error text safely."""
    cleaned = _SECRET_REDACT_RE.sub("[REDACTED]", text or "")
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit]


def validate_interaction_id(interaction_id: Any) -> str:
    """Validate an interaction ID before interpolating it into an upstream path."""
    if not isinstance(interaction_id, str) or not _INTERACTION_ID_RE.match(interaction_id):
        raise ValueError("Invalid interaction_id.")
    return interaction_id


def normalize_duplex_thinking_level(raw: Any) -> str:
    """Map UI thinking level strings onto the levels accepted by ``gemini-live-duplex-1``.

    ``gemini-live-duplex-1`` rejects ``"minimal"`` with ``INVALID_ARGUMENT``; empty,
    ``"off"``, and ``"minimal"`` default to ``"medium"``.
    """
    level = str(raw or "").strip().lower()
    if level in ("", "off", "minimal"):
        return DEFAULT_DUPLEX_THINKING_LEVEL
    if level not in VALID_DUPLEX_THINKING_LEVELS:
        raise ValueError(
            f"Invalid thinking_level {raw!r} for {DUPLEX_MODEL}. "
            f"Expected one of {', '.join(VALID_DUPLEX_THINKING_LEVELS)}."
        )
    return level


def normalize_duplex_voice(raw: Any, *, gender: str = "female") -> str:
    """Validate a preset/library voice ID for ``gemini-live-duplex-1`` (no voice cloning)."""
    import voice_profiles

    voice = str(raw or "").strip()
    if not voice:
        return "Arlo" if gender == "male" else "Fola"
    if (
        voice_profiles.is_gemini_clone_voice(voice)
        or voice_profiles.is_custom_clone_voice(voice)
        or voice == "Custom-Live-Voice"
    ):
        raise ValueError(
            f"{DUPLEX_MODEL} does not support cloned or replicated voices (got {voice!r}). "
            "Select a preset or Voice Library voice, or switch to gemini-live-1 for voice cloning."
        )
    if not _VOICE_ID_RE.match(voice):
        raise ValueError("Invalid voice identifier.")
    return voice


def normalize_duplex_language(raw: Any) -> str:
    """Validate a BCP-47 language code for Live Interactions ``speech_config``."""
    lang = str(raw or "").strip() or "en-US"
    if not _LANG_RE.match(lang):
        raise ValueError("Invalid language code.")
    return lang


def resolve_gemini_api_key(project_id: Optional[str] = None) -> str:
    """Read ``GEMINI_API_KEY`` from env or Secret Manager without logging its value."""
    key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if key:
        return key
    resolved_project = (
        project_id
        or os.getenv("GCP_PROJECT_ID")
        or os.getenv("GOOGLE_CLOUD_PROJECT")
        or ""
    ).strip()
    if resolved_project:
        try:
            from google.cloud import secretmanager

            sm_client = secretmanager.SecretManagerServiceClient()
            sm_name = f"projects/{resolved_project}/secrets/GEMINI_API_KEY/versions/latest"
            res = sm_client.access_secret_version(request={"name": sm_name})
            key = res.payload.data.decode("utf-8").strip()
            if key:
                os.environ["GEMINI_API_KEY"] = key
                return key
        except Exception as exc:
            logger.debug("Live Interactions Secret Manager lookup note: {}", type(exc).__name__)
    raise LiveInteractionError(503, "GEMINI_API_KEY is not configured on the server.")


@dataclass
class LiveInteractionRecord:
    """Owner-bound metadata and tool handlers for one active WebRTC interaction."""

    interaction_id: str
    owner: str
    model: str
    persona_id: str
    voice: str
    auth_token_suffix: str
    session_token_hash: str = ""
    handlers: dict[str, ToolHandler] = field(default_factory=dict)
    stateful_tools: bool = False
    hydrated_cross_instance: bool = False
    created_at: float = field(default_factory=time.monotonic)
    expires_at: float = field(default_factory=lambda: time.monotonic() + SESSION_TTL_SECS)


def _hash_session_token(token: Optional[str]) -> str:
    """Return SHA-256 hex digest for a non-empty per-session client token."""
    cleaned = token.strip() if isinstance(token, str) else ""
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()


def _is_record_authorized(
    *,
    owner: str,
    record_owner: str,
    session_token: Optional[str],
    record_token_hash: str,
) -> bool:
    """Authorize tool/revoke access against the session's bound caller.

    When IAP authenticated the session (`user:<email>`), identity must always match.
    For non-IAP (`ip:<addr>`) sessions that carry a server-minted `session_token_hash`,
    the caller must present the matching `session_token` — surviving multi-egress
    proxy IP rotation while also isolating clients behind the same NAT.
    """
    if record_owner.startswith("user:"):
        return owner == record_owner
    if record_owner.startswith("ip:") and record_token_hash:
        if not isinstance(session_token, str) or not session_token.strip():
            return False
        return hmac.compare_digest(_hash_session_token(session_token), record_token_hash)
    if isinstance(session_token, str) and session_token.strip() and record_token_hash:
        return hmac.compare_digest(_hash_session_token(session_token), record_token_hash)
    return owner == record_owner


def is_stateful_persona_arch(arch: Any) -> bool:
    """Return True if ``arch`` keeps per-session state in memory across tool calls."""
    from persona_registry import MonolithicArchitecture

    return not isinstance(arch, MonolithicArchitecture)


def build_interaction_handlers(persona_id: str, *, arch: Any = None) -> dict[str, ToolHandler]:
    """Build executable tool handlers for a persona without a Pipecat LLM instance."""
    from persona_registry import get_persona_architecture
    from tool_catalog import get_current_time_handler

    clean_persona = (persona_id or "custom").strip()[:128] or "custom"
    resolved_arch = arch if arch is not None else get_persona_architecture(clean_persona)
    registry = _ToolRegistryAdapter()
    if not resolved_arch.has_exclusive_tools("live"):
        registry.register_function("get_current_time", get_current_time_handler)

    async def _noop_broadcast(_payload: dict[str, Any]) -> None:
        return None

    try:
        resolved_arch.register_handlers(registry, broadcast=_noop_broadcast, engine="live")
    except Exception as exc:
        logger.warning("Failed registering persona tool handlers for {}: {}", clean_persona, exc)
    return registry.handlers


class LiveInteractionStore:
    """Thread-safe, per-owner and TTL-bounded registry with optional shared-store persistence.

    When backed by ``shared_session_store`` (Firestore on Cloud Run or SQLite via
    ``SESSION_STORE_PATH``), ``/tool`` and ``/revoke`` calls routed to a different
    instance hydrate the owner-bound metadata and rebuild the persona's tool handlers.
    """

    def __init__(
        self,
        *,
        max_sessions: int = MAX_ACTIVE_SESSIONS,
        max_per_owner: int = MAX_SESSIONS_PER_OWNER,
        shared_store: Any = None,
        use_default_shared_store: bool = False,
    ) -> None:
        self._max_sessions = max(1, int(max_sessions))
        self._max_per_owner = max(1, int(max_per_owner))
        self._lock = threading.Lock()
        self._records: dict[str, LiveInteractionRecord] = {}
        self._shared_store = shared_store
        self._use_default_shared_store = use_default_shared_store
        self._shared_store_initialized = shared_store is not None

    def _get_shared_store(self) -> Any:
        with self._lock:
            if not self._shared_store_initialized:
                self._shared_store_initialized = True
                if self._use_default_shared_store:
                    try:
                        from shared_session_store import build_default_shared_store

                        self._shared_store = build_default_shared_store()
                    except Exception as exc:
                        logger.warning("[LiveInteractions] Shared store unavailable; using local RAM: {}", exc)
                        self._shared_store = None
            return self._shared_store

    def _purge_expired_locked(self, now: float) -> None:
        expired = [k for k, rec in self._records.items() if rec.expires_at <= now]
        for key in expired:
            self._records.pop(key, None)

    def put(self, record: LiveInteractionRecord) -> list[LiveInteractionRecord]:
        """Store ``record`` and return any same-owner records evicted for the per-owner cap.

        Persists the new record to ``shared_store`` *before* mutating local RAM or
        deleting evicted records so a transient shared-store failure leaves existing
        live calls untouched. Raises ``LiveInteractionError(429, ...)`` if the global
        cap is full of other callers' active sessions.
        """
        shared = self._get_shared_store()
        now = time.monotonic()
        with self._lock:
            self._purge_expired_locked(now)
            same_owner_keys = [
                k
                for k, rec in self._records.items()
                if rec.owner == record.owner and k != record.interaction_id
            ]
            if (
                record.interaction_id not in self._records
                and len(same_owner_keys) < self._max_per_owner
                and len(self._records) >= self._max_sessions
                and not same_owner_keys
            ):
                raise LiveInteractionError(
                    429,
                    "Server Duplex WebRTC capacity reached. Please retry in a moment.",
                )

        if shared is not None:
            ttl = max(1.0, record.expires_at - now)
            try:
                shared.put_live_interaction(
                    record.interaction_id,
                    {
                        "owner": record.owner,
                        "model": record.model,
                        "persona_id": record.persona_id,
                        "voice": record.voice,
                        "auth_token_suffix": record.auth_token_suffix,
                        "session_token_hash": record.session_token_hash,
                        "stateful_tools": bool(record.stateful_tools),
                    },
                    ttl_seconds=ttl,
                )
            except Exception as exc:
                logger.warning("[LiveInteractions] Shared store persist failed: {}", type(exc).__name__)
                raise LiveInteractionError(503, "Session store unavailable; please retry.") from exc

        evicted: list[LiveInteractionRecord] = []
        capacity_exceeded = False
        now_commit = time.monotonic()
        with self._lock:
            self._purge_expired_locked(now_commit)
            same_owner_keys = [
                k
                for k, rec in self._records.items()
                if rec.owner == record.owner and k != record.interaction_id
            ]
            while len(same_owner_keys) >= self._max_per_owner:
                oldest_key = min(same_owner_keys, key=lambda k: self._records[k].created_at)
                same_owner_keys.remove(oldest_key)
                old_rec = self._records.pop(oldest_key, None)
                if old_rec is not None:
                    evicted.append(old_rec)
            if record.interaction_id not in self._records and len(self._records) >= self._max_sessions:
                if same_owner_keys:
                    oldest_key = min(same_owner_keys, key=lambda k: self._records[k].created_at)
                    old_rec = self._records.pop(oldest_key, None)
                    if old_rec is not None:
                        evicted.append(old_rec)
                else:
                    capacity_exceeded = True
            if not capacity_exceeded:
                self._records[record.interaction_id] = record

        if capacity_exceeded:
            if shared is not None:
                try:
                    shared.delete_live_interaction(record.interaction_id)
                except Exception:
                    pass
            raise LiveInteractionError(
                429,
                "Server Duplex WebRTC capacity reached. Please retry in a moment.",
            )

        if shared is not None:
            for old_rec in evicted:
                try:
                    shared.delete_live_interaction(old_rec.interaction_id)
                except Exception as exc:
                    logger.debug("[LiveInteractions] Shared delete on evict note: {}", type(exc).__name__)
        return evicted

    def _read_shared(
        self, interaction_id: str, *, raise_on_error: bool = False
    ) -> Optional[dict[str, Any]]:
        shared = self._get_shared_store()
        if shared is None:
            return None
        try:
            data = shared.get_live_interaction(interaction_id)
        except Exception as exc:
            logger.warning("[LiveInteractions] Shared store read failed: {}", type(exc).__name__)
            if raise_on_error:
                raise LiveInteractionError(
                    503, "Session store temporarily unavailable; please retry."
                ) from exc
            return None
        if not isinstance(data, dict) or not data.get("owner"):
            return None
        return data

    def _record_from_shared_data(self, interaction_id: str, data: dict[str, Any]) -> LiveInteractionRecord:
        now_mono = time.monotonic()
        now_wall = time.time()
        expires_wall = data.get("expires_wall")
        if isinstance(expires_wall, (int, float)) and not isinstance(expires_wall, bool):
            remaining = max(0.0, float(expires_wall) - now_wall)
        else:
            remaining = float(SESSION_TTL_SECS)
        persona_id = str(data.get("persona_id") or "custom")
        return LiveInteractionRecord(
            interaction_id=interaction_id,
            owner=str(data["owner"]),
            model=str(data.get("model") or DUPLEX_MODEL),
            persona_id=persona_id,
            voice=str(data.get("voice") or "Fola"),
            auth_token_suffix=str(data.get("auth_token_suffix") or ""),
            session_token_hash=str(data.get("session_token_hash") or ""),
            handlers=build_interaction_handlers(persona_id),
            stateful_tools=bool(data.get("stateful_tools", False)),
            hydrated_cross_instance=True,
            created_at=now_mono,
            expires_at=now_mono + remaining,
        )

    def get_owned(
        self, interaction_id: str, owner: str, *, session_token: Optional[str] = None
    ) -> LiveInteractionRecord:
        now = time.monotonic()
        shared = self._get_shared_store()
        if shared is not None:
            shared_data = self._read_shared(interaction_id, raise_on_error=True)
            if shared_data is None:
                with self._lock:
                    self._records.pop(interaction_id, None)
                raise KeyError("Interaction session not found or expired.")
            if not _is_record_authorized(
                owner=owner,
                record_owner=str(shared_data["owner"]),
                session_token=session_token,
                record_token_hash=str(shared_data.get("session_token_hash") or ""),
            ):
                raise PermissionError("Interaction session belongs to another caller.")
            with self._lock:
                local_rec = self._records.get(interaction_id)
                if (
                    local_rec is not None
                    and local_rec.expires_at > now
                    and _is_record_authorized(
                        owner=owner,
                        record_owner=local_rec.owner,
                        session_token=session_token,
                        record_token_hash=local_rec.session_token_hash,
                    )
                ):
                    return local_rec
            hydrated = self._record_from_shared_data(interaction_id, shared_data)
            if hydrated.expires_at <= time.monotonic():
                raise KeyError("Interaction session not found or expired.")
            with self._lock:
                self._purge_expired_locked(time.monotonic())
                existing = self._records.get(interaction_id)
                if (
                    existing is not None
                    and existing.expires_at > time.monotonic()
                    and _is_record_authorized(
                        owner=owner,
                        record_owner=existing.owner,
                        session_token=session_token,
                        record_token_hash=existing.session_token_hash,
                    )
                ):
                    return existing
                if len(self._records) < self._max_sessions:
                    self._records[interaction_id] = hydrated
                return hydrated

        with self._lock:
            rec = self._records.get(interaction_id)
            if rec is None or rec.expires_at <= now:
                self._records.pop(interaction_id, None)
                raise KeyError("Interaction session not found or expired.")
            if not _is_record_authorized(
                owner=owner,
                record_owner=rec.owner,
                session_token=session_token,
                record_token_hash=rec.session_token_hash,
            ):
                raise PermissionError("Interaction session belongs to another caller.")
            return rec

    def pop_owned(
        self, interaction_id: str, owner: str, *, session_token: Optional[str] = None
    ) -> Optional[LiveInteractionRecord]:
        now = time.monotonic()
        shared = self._get_shared_store()
        with self._lock:
            rec = self._records.get(interaction_id)
            if rec is not None and rec.expires_at <= now:
                self._records.pop(interaction_id, None)
                rec = None
            if rec is not None:
                if not _is_record_authorized(
                    owner=owner,
                    record_owner=rec.owner,
                    session_token=session_token,
                    record_token_hash=rec.session_token_hash,
                ):
                    raise PermissionError("Interaction session belongs to another caller.")
                self._records.pop(interaction_id, None)
        if rec is None and shared is not None:
            shared_data = self._read_shared(interaction_id)
            if shared_data is None:
                return None
            if not _is_record_authorized(
                owner=owner,
                record_owner=str(shared_data["owner"]),
                session_token=session_token,
                record_token_hash=str(shared_data.get("session_token_hash") or ""),
            ):
                raise PermissionError("Interaction session belongs to another caller.")
            rec = self._record_from_shared_data(interaction_id, shared_data)
        if shared is not None:
            try:
                shared.delete_live_interaction(interaction_id)
            except Exception as exc:
                logger.debug("[LiveInteractions] Shared store delete note: {}", type(exc).__name__)
        return rec


_DEFAULT_STORE = LiveInteractionStore(use_default_shared_store=True)


def get_live_interaction_store() -> LiveInteractionStore:
    """Return the process-wide Live Interactions session registry."""
    return _DEFAULT_STORE


class _ToolRegistryAdapter:
    """Minimal ``register_function`` surface so persona architectures bind without a Pipecat LLM."""

    def __init__(self) -> None:
        self.handlers: dict[str, ToolHandler] = {}

    def register_function(self, name: str, handler: ToolHandler, **_kwargs: Any) -> None:
        if isinstance(name, str) and name.strip() and callable(handler):
            self.handlers[name.strip()] = handler


@dataclass
class _FunctionCallParamsAdapter:
    """Minimal Pipecat ``FunctionCallParams`` stand-in for direct server tool execution."""

    function_name: str
    tool_call_id: str
    arguments: dict[str, Any]
    result_callback: Callable[[Any], Awaitable[None]]


def _schema_to_interaction_tool(schema: Any) -> Optional[dict[str, Any]]:
    """Convert a Pipecat ``FunctionSchema`` (or dict) into Live Interactions tool JSON."""
    from tool_catalog import _strip_additional_properties

    if isinstance(schema, dict):
        if schema.get("type") == "google_search":
            return {"type": "google_search"}
        name = str(schema.get("name") or "").strip()
        if not name:
            return None
        params = schema.get("parameters")
        if not isinstance(params, dict):
            params = {
                "type": "object",
                "properties": schema.get("properties") or {},
                "required": list(schema.get("required") or []),
            }
        return _strip_additional_properties(
            {
                "type": "function",
                "name": name,
                "description": str(schema.get("description") or ""),
                "parameters": params,
            }
        )

    name = str(getattr(schema, "name", "") or "").strip()
    if not name:
        return None
    properties = getattr(schema, "properties", None) or {}
    required = list(getattr(schema, "required", None) or [])
    return _strip_additional_properties(
        {
            "type": "function",
            "name": name,
            "description": str(getattr(schema, "description", "") or ""),
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        }
    )


def build_interaction_context(
    *,
    persona_id: str,
    tone: str,
    language: str,
    prompt_source: str,
    raw_instruction: Optional[str],
    voice_style: Optional[str],
    live_expressive: bool = False,
    include_google_search: bool = False,
) -> tuple[str, list[dict[str, Any]], dict[str, ToolHandler], str, bool]:
    """Build system instruction, Live Interactions tool schemas, and executable handlers."""
    from persona_prompt_cards import get_session_preset
    from persona_registry import get_persona_architecture
    from tool_catalog import get_current_time_schema

    clean_persona = (persona_id or "custom").strip()[:128] or "custom"
    clean_tone = (tone or "professional").strip().lower()
    if clean_tone not in ("professional", "signature"):
        clean_tone = "professional"

    arch = get_persona_architecture(clean_persona)
    instruction_input = (raw_instruction or "").strip() or None
    if prompt_source == "preset" and clean_persona != "custom":
        preset = get_session_preset(
            clean_persona,
            engine="live",
            tone=clean_tone,
            language=language,
        )
        if preset:
            instruction_input = preset

    composed = arch.compose_system_prompt(instruction_input, engine="live") or ""
    if live_expressive:
        from persona_prompt_cards.voice_notes import live_delivery_prompt

        composed = f"{composed}\n\n{live_delivery_prompt(clean_persona)}".strip()
    clean_style = (voice_style or "").strip()[:MAX_VOICE_STYLE_CHARS]
    if clean_style:
        composed = f"{composed}\n\nVocal delivery style: {clean_style}".strip()
    composed = f"{composed}{_DUPLEX_GREET_NOTE}".strip()[:MAX_SYSTEM_INSTRUCTION_CHARS]

    raw_schemas: list[Any] = []
    if not arch.has_exclusive_tools("live"):
        raw_schemas.append(get_current_time_schema())

    try:
        raw_schemas.extend(arch.get_tool_schemas("live") or [])
    except Exception as exc:
        logger.warning("Failed loading persona tool schemas for {}: {}", clean_persona, exc)

    handlers = build_interaction_handlers(clean_persona, arch=arch)

    tools: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for schema in raw_schemas:
        converted = _schema_to_interaction_tool(schema)
        if not converted:
            continue
        tname = converted.get("name") or converted.get("type")
        if tname in seen_names:
            continue
        seen_names.add(tname)
        tools.append(converted)
    if include_google_search and "google_search" not in seen_names:
        tools.append({"type": "google_search"})

    gender = "male" if clean_persona in ("storyteller", "car-negotiator", "kabir", "abhay") else "female"
    return composed, tools, handlers, gender, is_stateful_persona_arch(arch)


def _extract_token_suffix(auth_token: str) -> str:
    prefix = "auth_tokens/"
    token = (auth_token or "").strip()
    return token[len(prefix) :] if token.startswith(prefix) else token


async def _post_json(
    client: httpx.AsyncClient,
    url: str,
    api_key: str,
    payload: dict[str, Any],
    *,
    timeout: float = HTTP_TIMEOUT_SECS,
) -> dict[str, Any]:
    try:
        resp = await client.post(
            url,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
            json=payload,
            timeout=timeout,
        )
    except httpx.TimeoutException as exc:
        raise LiveInteractionError(504, "Upstream Live Interactions request timed out.") from exc
    except httpx.HTTPError as exc:
        raise LiveInteractionError(
            502, f"Upstream Live Interactions connection failed ({type(exc).__name__})."
        ) from exc

    if resp.status_code >= 400:
        detail = redact_upstream_text(resp.text)
        mapped = 429 if resp.status_code == 429 else (400 if 400 <= resp.status_code < 500 else 502)
        raise LiveInteractionError(mapped, f"Upstream returned HTTP {resp.status_code}: {detail}")
    try:
        data = resp.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise LiveInteractionError(502, "Upstream returned invalid JSON.") from exc
    if not isinstance(data, dict):
        raise LiveInteractionError(502, "Upstream returned unexpected response shape.")
    return data


async def _delete_auth_token(
    client: httpx.AsyncClient,
    api_key: str,
    interaction_id: str,
    token_suffix: str,
) -> tuple[bool, Optional[int]]:
    if not token_suffix:
        return False, None
    encoded_id = quote(interaction_id, safe="")
    encoded_suffix = quote(token_suffix, safe="")
    url = f"{LIVE_INTERACTIONS_BASE_URL}/interactions/{encoded_id}/auth_tokens/{encoded_suffix}"
    try:
        resp = await client.delete(
            url,
            headers={"x-goog-api-key": api_key},
            timeout=REVOKE_TIMEOUT_SECS,
        )
        return resp.status_code < 400, resp.status_code
    except httpx.HTTPError as exc:
        logger.debug("[LiveInteractions] Revoke skipped on {}: {}", type(exc).__name__, exc)
        return False, None


async def create_duplex_session(
    *,
    owner: str,
    model: str = DUPLEX_MODEL,
    persona_id: str = "custom",
    tone: str = "professional",
    voice: Optional[str] = None,
    language: Optional[str] = "en-US",
    thinking_level: Optional[str] = None,
    prompt_source: str = "preset",
    system_instruction: Optional[str] = None,
    voice_style: Optional[str] = None,
    live_expressive: Optional[bool] = None,
    avatar_enabled: bool = False,
    custom_voice_audio: Optional[str] = None,
    include_google_search: bool = False,
    project_id: Optional[str] = None,
    store: Optional[LiveInteractionStore] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """Create a ``gemini-live-duplex-1`` interaction and mint an ephemeral ``auth_token``."""
    clean_model = (model or DUPLEX_MODEL).strip().lower().removeprefix("models/").removesuffix("-aistudio")
    if clean_model != DUPLEX_MODEL:
        raise ValueError(
            f"Live Interactions WebRTC broker currently supports {DUPLEX_MODEL} (got {model!r})."
        )
    if avatar_enabled:
        raise ValueError(f"Live Avatar is not supported on {DUPLEX_MODEL}.")
    if custom_voice_audio and str(custom_voice_audio).strip():
        raise ValueError(f"Custom uploaded voice audio is not supported on {DUPLEX_MODEL}.")

    resolved_lang = normalize_duplex_language(language)
    resolved_thinking = normalize_duplex_thinking_level(thinking_level)
    composed, tools, handlers, default_gender, stateful_tools = build_interaction_context(
        persona_id=persona_id,
        tone=tone,
        language=resolved_lang,
        prompt_source=prompt_source,
        raw_instruction=system_instruction,
        voice_style=voice_style,
        live_expressive=bool(live_expressive),
        include_google_search=include_google_search,
    )
    resolved_voice = normalize_duplex_voice(voice, gender=default_gender)
    api_key = resolve_gemini_api_key(project_id)

    create_payload: dict[str, Any] = {
        "model": DUPLEX_MODEL,
        "store": False,
        "system_instruction": composed,
        "generation_config": {
            "thinking_level": resolved_thinking,
            "speech_config": [{"voice": resolved_voice, "language": resolved_lang}],
        },
    }
    if tools:
        create_payload["tools"] = tools

    expire_dt = datetime.now(timezone.utc) + timedelta(seconds=DEFAULT_TOKEN_TTL_SECS)
    token_payload = {"expire_time": expire_dt.isoformat().replace("+00:00", "Z")}

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient()
    try:
        created = await _post_json(
            client,
            f"{LIVE_INTERACTIONS_BASE_URL}/interactions",
            api_key,
            create_payload,
        )
        interaction_id = validate_interaction_id(created.get("id"))
        encoded_id = quote(interaction_id, safe="")
        try:
            token_resp = await _post_json(
                client,
                f"{LIVE_INTERACTIONS_BASE_URL}/interactions/{encoded_id}/auth_tokens",
                api_key,
                token_payload,
            )
        except LiveInteractionError:
            # Upstream Live Interactions does not support REST /cancel on live sessions
            # (returns HTTP 400); unconnected sessions bill $0 and expire after 60s idle.
            logger.warning(
                "[LiveInteractions] Token mint failed after interaction creation (id_len={}); "
                "unconnected interaction will auto-expire after 60s at $0.",
                len(interaction_id),
            )
            raise
        auth_token = str(token_resp.get("auth_token") or "").strip()
        if not auth_token:
            raise LiveInteractionError(502, "Upstream did not return an ephemeral auth_token.")
        expires_at_iso = str(token_resp.get("expires_at") or token_payload["expire_time"])

        target_store = store or _DEFAULT_STORE
        session_token = secrets.token_urlsafe(24)
        now = time.monotonic()
        try:
            evicted = await asyncio.to_thread(
                target_store.put,
                LiveInteractionRecord(
                    interaction_id=interaction_id,
                    owner=owner,
                    model=DUPLEX_MODEL,
                    persona_id=persona_id,
                    voice=resolved_voice,
                    auth_token_suffix=_extract_token_suffix(auth_token),
                    session_token_hash=_hash_session_token(session_token),
                    handlers=handlers,
                    stateful_tools=stateful_tools,
                    created_at=now,
                    expires_at=now + SESSION_TTL_SECS,
                ),
            )
        except LiveInteractionError:
            await _delete_auth_token(client, api_key, interaction_id, _extract_token_suffix(auth_token))
            raise
        for old_rec in evicted:
            await _delete_auth_token(client, api_key, old_rec.interaction_id, old_rec.auth_token_suffix)
    finally:
        if owns_client:
            await client.aclose()
    logger.info(
        "[LiveInteractions] Created {} session (id_len={}, voice={}, lang={}, thinking={}, tools={})",
        DUPLEX_MODEL,
        len(interaction_id),
        resolved_voice,
        resolved_lang,
        resolved_thinking,
        len(tools),
    )
    return {
        "interaction_id": interaction_id,
        "auth_token": auth_token,
        "session_token": session_token,
        "expires_at": expires_at_iso,
        "model": DUPLEX_MODEL,
        "voice": resolved_voice,
        "language": resolved_lang,
        "thinking_level": resolved_thinking,
        "webrtc_url": f"{LIVE_INTERACTIONS_BASE_URL}/interactions/{encoded_id}:webrtc",
        "tools_count": len(tools),
    }


async def execute_duplex_tool(
    *,
    interaction_id: str,
    owner: str,
    name: str,
    call_id: str,
    arguments: Any,
    session_token: Optional[str] = None,
    store: Optional[LiveInteractionStore] = None,
) -> dict[str, Any]:
    """Execute one declared tool handler for an owner-verified Duplex interaction."""
    clean_id = validate_interaction_id(interaction_id)
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("Missing tool name.")
    if arguments is None:
        args_dict: dict[str, Any] = {}
    elif isinstance(arguments, dict):
        args_dict = arguments
    else:
        raise ValueError("Tool arguments must be a JSON object.")

    target_store = store or _DEFAULT_STORE
    record = await asyncio.to_thread(
        target_store.get_owned, clean_id, owner, session_token=session_token
    )
    if record.stateful_tools and record.hydrated_cross_instance:
        raise LiveInteractionError(
            409,
            "Stateful Duplex persona tool state is bound to its originating server instance; "
            "reconnect with session affinity instead of executing against a reset state.",
        )
    handler = record.handlers.get(clean_name)
    if handler is None:
        raise ValueError(f"Tool {clean_name!r} is not registered for this session.")

    captured: dict[str, Any] = {"done": False, "result": {}}

    async def _result_callback(result: Any) -> None:
        captured["done"] = True
        captured["result"] = result if isinstance(result, (dict, list, str, int, float, bool)) else str(result)

    params = _FunctionCallParamsAdapter(
        function_name=clean_name,
        tool_call_id=str(call_id or ""),
        arguments=args_dict,
        result_callback=_result_callback,
    )
    try:
        await asyncio.wait_for(handler(params), timeout=TOOL_TIMEOUT_SECS)
        return {
            "call_id": str(call_id or ""),
            "name": clean_name,
            "is_error": False,
            "result": captured["result"] if captured["done"] else {"status": "ok"},
        }
    except asyncio.TimeoutError:
        logger.warning("[LiveInteractions] Tool {} timed out after {}s", clean_name, TOOL_TIMEOUT_SECS)
        return {
            "call_id": str(call_id or ""),
            "name": clean_name,
            "is_error": True,
            "result": {"error": f"Tool {clean_name} timed out."},
        }
    except Exception as exc:
        logger.warning("[LiveInteractions] Tool {} failed: {}", clean_name, type(exc).__name__)
        return {
            "call_id": str(call_id or ""),
            "name": clean_name,
            "is_error": True,
            "result": {"error": redact_upstream_text(f"{type(exc).__name__}: {exc}", limit=160)},
        }


async def revoke_duplex_token(
    *,
    interaction_id: str,
    owner: str,
    session_token: Optional[str] = None,
    project_id: Optional[str] = None,
    store: Optional[LiveInteractionStore] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """Remove the session record and best-effort revoke its ephemeral auth token."""
    clean_id = validate_interaction_id(interaction_id)
    target_store = store or _DEFAULT_STORE
    record = await asyncio.to_thread(
        target_store.pop_owned, clean_id, owner, session_token=session_token
    )
    if record is None or not record.auth_token_suffix:
        return {"revoked": False}

    try:
        api_key = resolve_gemini_api_key(project_id)
    except LiveInteractionError:
        return {"revoked": False}

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient()
    try:
        revoked, status_code = await _delete_auth_token(
            client, api_key, clean_id, record.auth_token_suffix
        )
        return {"revoked": revoked} if status_code is None else {"revoked": revoked, "status_code": status_code}
    finally:
        if owns_client:
            await client.aclose()

"""Lightweight Gemini Live default constants and validators.

Kept free of heavy media SDK imports so ``server.py`` can import it at startup
without pulling in Pipecat before the first connection is accepted.
"""
from __future__ import annotations

import math
import os
import re
from typing import Any, Iterable, Mapping, Optional

from persona_identity import normalize_persona_id

# Google GenAI / Vertex Live API requires trigger_tokens in [5000, 128000].
MIN_CONTEXT_COMPRESSION_TRIGGER_TOKENS = 5000
MAX_CONTEXT_COMPRESSION_TRIGGER_TOKENS = 128000
DEFAULT_CONTEXT_COMPRESSION_TRIGGER_TOKENS = 16000

DEFAULT_LIVE_TURN_COVERAGE = "TURN_INCLUDES_ONLY_ACTIVITY"
ALLOWED_LIVE_TURN_COVERAGES = frozenset({
    "TURN_INCLUDES_ONLY_ACTIVITY",
    "TURN_INCLUDES_ALL_INPUT",
    "TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO",
})
_TURN_COVERAGE_DISABLE_VALUES = frozenset({
    "0",
    "false",
    "off",
    "no",
    "none",
    "unspecified",
    "turn_coverage_unspecified",
})

MAX_LIVE_CUSTOM_VOCABULARY_TERMS = 1000
MAX_LIVE_LABEL_LENGTH = 63
MAX_LIVE_LABEL_COUNT = 64
_LABEL_INVALID_RE = re.compile(r"[^a-z0-9_-]+")
_LABEL_KEY_START_RE = re.compile(r"^[a-z]")

# High-value domain/brand/acronym terms per canonical persona (Vertex AI input
# transcription biasing). Keep concise and avoid common dictionary words.
PERSONA_CUSTOM_VOCABULARY: dict[str, tuple[str, ...]] = {
    "debt-collector": (
        "Sahaj Finance",
        "Meera",
        "EMI",
        "NACH",
        "NEFT",
        "IMPS",
        "UPI",
        "CIBIL",
        "KYC",
        "ECS",
    ),
    "lamborghini-concierge": (
        "Lamborghini",
        "Pragya",
        "Revuelto",
        "Temerario",
        "Urus",
        "Huracan",
        "Ad Personam",
        "Sant'Agata",
        "V12",
        "Bandra",
        "Worli",
    ),
    "car-negotiator": (
        "Abhay",
        "Fortuner",
        "Innova",
        "Hycross",
        "Creta",
        "Seltos",
        "XUV700",
        "RTO",
        "IDV",
        "ex-showroom",
        "NCB",
    ),
    "ananya-advisor": (
        "Ananya",
        "Groww",
        "SIP",
        "ELSS",
        "NAV",
        "CAGR",
        "Nifty",
        "Sensex",
        "SEBI",
        "XIRR",
        "IDCW",
        "SWP",
        "STP",
        "AMC",
    ),
    "kavya-glass-buddy": (
        "Kavya",
        "Cymbal Kart",
        "UPI",
        "COD",
        "SKU",
        "OTP",
    ),
    "travel-concierge": (
        "Tara",
        "IndiGo",
        "Vistara",
        "Akasa",
        "PNR",
        "DGCA",
        "LoungeKey",
        "IGI",
        "CSMIA",
        "KIA",
    ),
    "storyteller": ("Kabir",),
    "ai-companion": ("Aisha",),
}


def _live_env_enabled(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "off", "no")


def resolve_live_turn_coverage(raw: Any = None) -> Optional[str]:
    """Return the configured Gemini Live ``TurnCoverage`` enum name, or ``None`` if disabled."""
    if raw is None:
        raw = os.getenv("GEMINI_LIVE_TURN_COVERAGE")
    if raw is None:
        return DEFAULT_LIVE_TURN_COVERAGE
    text = str(raw).strip()
    if not text:
        return DEFAULT_LIVE_TURN_COVERAGE
    if text.lower() in _TURN_COVERAGE_DISABLE_VALUES:
        return None
    upper = text.upper()
    if upper in ALLOWED_LIVE_TURN_COVERAGES:
        return upper
    return DEFAULT_LIVE_TURN_COVERAGE


def normalize_live_custom_vocabulary(
    persona_id: Optional[str] = None,
    extra_terms: Optional[Iterable[str]] = None,
    *,
    include_env: bool = True,
) -> list[str]:
    """Build a deduplicated ``custom_vocabulary`` list (capped at 1,000 terms) for a persona."""
    if include_env and not _live_env_enabled("GEMINI_LIVE_CUSTOM_VOCAB_ENABLED", default=True):
        return []
    candidates: list[str] = []
    canonical = normalize_persona_id(persona_id)
    if canonical:
        candidates.extend(PERSONA_CUSTOM_VOCABULARY.get(canonical, ()))
    if include_env:
        env_terms = os.getenv("GEMINI_LIVE_CUSTOM_VOCABULARY") or ""
        if env_terms.strip():
            candidates.extend(env_terms.split(","))
    if extra_terms is not None:
        if isinstance(extra_terms, bytes):
            extra_terms = ()
        elif isinstance(extra_terms, str):
            extra_terms = (extra_terms,)
        for item in extra_terms:
            if isinstance(item, str):
                candidates.append(item)

    result: list[str] = []
    seen: set[str] = set()
    for term in candidates:
        cleaned = " ".join(term.split()).strip()
        if not cleaned:
            continue
        folded = cleaned.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        result.append(cleaned)
        if len(result) >= MAX_LIVE_CUSTOM_VOCABULARY_TERMS:
            break
    return result


def _sanitize_label_token(raw: str) -> str:
    cleaned = _LABEL_INVALID_RE.sub("-", raw.strip().lower()).strip("-_")
    return cleaned[:MAX_LIVE_LABEL_LENGTH].rstrip("-_")


def normalize_live_billing_labels(raw: Optional[Mapping[str, Any]]) -> dict[str, str]:
    """Normalize a label map to Cloud / ``BidiGenerateContentSetup.labels`` constraints.

    Keys must begin with an ASCII letter before sanitization, values must be scalar
    (``str``, ``int``, ``float``, or ``bool``), and post-sanitization key collisions
    keep the first entry.
    """
    if not raw:
        return {}
    normalized: dict[str, str] = {}
    for raw_key, raw_val in raw.items():
        if not isinstance(raw_key, str) or not isinstance(raw_val, (str, int, float, bool)):
            continue
        stripped_key = raw_key.strip().lower()
        if not _LABEL_KEY_START_RE.match(stripped_key):
            continue
        key = _sanitize_label_token(stripped_key)
        if not key or not _LABEL_KEY_START_RE.match(key) or key in normalized:
            continue
        val = _sanitize_label_token(str(raw_val))
        normalized[key] = val
        if len(normalized) >= MAX_LIVE_LABEL_COUNT:
            break
    return normalized


def build_live_billing_labels(
    persona_id: Optional[str] = None,
    *,
    telephony_mode: bool = False,
    app_version: Optional[str] = None,
    include_env: bool = True,
) -> dict[str, str]:
    """Build PII-free billing labels for a Gemini Live session.

    ``persona`` is restricted to the allowlist of known canonical personas
    (``PERSONA_CUSTOM_VOCABULARY``); any unrecognized or untrusted client string
    collapses to ``"custom"`` to prevent PII leakage and unbounded cardinality.
    """
    if include_env and not _live_env_enabled("GEMINI_LIVE_LABELS_ENABLED", default=True):
        return {}
    normalized_pid = normalize_persona_id(persona_id)
    canonical = normalized_pid if normalized_pid in PERSONA_CUSTOM_VOCABULARY else "custom"
    raw: dict[str, str] = {
        "persona": canonical,
        "mode": "live",
        "transport": "vobiz" if telephony_mode else "web",
    }
    rev = app_version if app_version is not None else (os.getenv("K_REVISION") if include_env else None)
    if rev is not None:
        sanitized_rev = _sanitize_label_token(str(rev))
        if sanitized_rev:
            raw["app_version"] = sanitized_rev
    return normalize_live_billing_labels(raw)


def normalize_context_compression_trigger_tokens(raw: Any) -> int:
    """Normalize a client-supplied trigger threshold into ``[5000, 128000]``.

    ``None``, booleans, non-finite floats, and unparseable strings fall back to
    ``DEFAULT_CONTEXT_COMPRESSION_TRIGGER_TOKENS`` (``16000``). Valid finite
    numbers are rounded and clamped to ``[5000, 128000]``.
    """
    if raw is None or isinstance(raw, bool):
        return DEFAULT_CONTEXT_COMPRESSION_TRIGGER_TOKENS
    if isinstance(raw, int):
        return max(
            MIN_CONTEXT_COMPRESSION_TRIGGER_TOKENS,
            min(MAX_CONTEXT_COMPRESSION_TRIGGER_TOKENS, raw),
        )
    if isinstance(raw, str) and not raw.strip():
        return DEFAULT_CONTEXT_COMPRESSION_TRIGGER_TOKENS
    try:
        numeric = float(raw)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_CONTEXT_COMPRESSION_TRIGGER_TOKENS
    if not math.isfinite(numeric):
        return DEFAULT_CONTEXT_COMPRESSION_TRIGGER_TOKENS
    try:
        rounded = int(round(numeric))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_CONTEXT_COMPRESSION_TRIGGER_TOKENS
    return max(
        MIN_CONTEXT_COMPRESSION_TRIGGER_TOKENS,
        min(MAX_CONTEXT_COMPRESSION_TRIGGER_TOKENS, rounded),
    )

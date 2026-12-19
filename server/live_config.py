"""Lightweight Gemini Live default constants and validators.

Kept free of heavy media SDK imports so ``server.py`` can import it at startup
without pulling in Pipecat before the first connection is accepted.
"""
from __future__ import annotations

import math
from typing import Any

# Google GenAI / Vertex Live API requires trigger_tokens in [5000, 128000].
MIN_CONTEXT_COMPRESSION_TRIGGER_TOKENS = 5000
MAX_CONTEXT_COMPRESSION_TRIGGER_TOKENS = 128000
DEFAULT_CONTEXT_COMPRESSION_TRIGGER_TOKENS = 16000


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

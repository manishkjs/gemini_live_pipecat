"""Keep conversation content and URL credentials out of process logs.

Two log destinations exist: the process stream (Cloud Logging, readable by anyone
with project access) and the per-session diagnostics drawer (readable only with
that session's token). Conversation content belongs in the second one only.

Mark content-bearing records with ``logger.bind(private=True)``. The process sink
drops them on Cloud Run unless ``LOG_CONVERSATION_CONTENT=1`` is set.
"""
from __future__ import annotations

import logging
import os
import re
import sys
from typing import Any

_SECRET_PARAM_RE = re.compile(
    r"([?&](?:token|hint|session_token|connection_id|voice_profile_id|system_instruction"
    r"|tools|tts_voice_prompt|voice_style|caller_name)=)[^&\s\"]+",
    re.IGNORECASE,
)


def _is_true(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes")


def redact_url_secrets(text: str) -> str:
    """Replace credential and free-text query values with ``[redacted]``."""
    return _SECRET_PARAM_RE.sub(r"\1[redacted]", text)


class AccessLogRedactor(logging.Filter):
    """Redact credentials from uvicorn's HTTP and WebSocket request lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn's AccessFormatter unpacks a 5-tuple from record.args; preserve that shape.
        if (
            record.name == "uvicorn.access"
            and isinstance(record.args, tuple)
            and len(record.args) == 5
        ):
            record.args = tuple(
                redact_url_secrets(arg) if isinstance(arg, str) else arg for arg in record.args
            )
            return True
        if record.args:
            try:
                formatted = record.getMessage()
            except Exception:
                if isinstance(record.args, tuple):
                    record.args = tuple(
                        redact_url_secrets(arg) if isinstance(arg, str) else arg
                        for arg in record.args
                    )
                elif isinstance(record.args, dict):
                    record.args = {
                        key: redact_url_secrets(val) if isinstance(val, str) else val
                        for key, val in record.args.items()
                    }
            else:
                redacted = redact_url_secrets(formatted)
                if redacted != formatted:
                    record.msg = redacted
                    record.args = None
                    if hasattr(record, "color_message"):
                        record.color_message = redacted
            return True
        if isinstance(record.msg, str):
            redacted = redact_url_secrets(record.msg)
            if redacted != record.msg:
                record.msg = redacted
                if hasattr(record, "color_message"):
                    record.color_message = redacted
        return True


def allow_in_process_log(record: dict[str, Any]) -> bool:
    """Return whether the process sink may write this loguru record."""
    if not record["extra"].get("private"):
        return True
    return not os.getenv("K_SERVICE") or _is_true("LOG_CONVERSATION_CONTENT")


_process_sink_id: int | None = None


def configure_process_logging() -> int:
    """Replace loguru's default stderr sink with a privacy-aware one and return its id.

    The level defaults to INFO on Cloud Run and DEBUG elsewhere (``LOG_LEVEL``).
    On Cloud Run ``diagnose=False`` prevents tracebacks from printing local variables.
    The diagnostics drawer has its own sink and is unaffected.
    """
    global _process_sink_id
    from loguru import logger

    for sink_id in (_process_sink_id, 0):
        if sink_id is None:
            continue
        try:
            logger.remove(sink_id)
        except ValueError:
            pass
    on_cloud_run = bool(os.getenv("K_SERVICE"))
    default_level = "INFO" if on_cloud_run else "DEBUG"
    level = (os.getenv("LOG_LEVEL") or default_level).strip().upper()
    for name in ("uvicorn.access", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        if not any(isinstance(f, AccessLogRedactor) for f in uvicorn_logger.filters):
            uvicorn_logger.addFilter(AccessLogRedactor())
    _process_sink_id = logger.add(
        sys.stderr,
        level=level,
        filter=allow_in_process_log,
        diagnose=not on_cloud_run,
    )
    return _process_sink_id

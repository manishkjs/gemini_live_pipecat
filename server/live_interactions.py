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
import json
import os
import re
import threading
import time
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote

import httpx
from loguru import logger

LIVE_INTERACTIONS_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DUPLEX_MODEL = "gemini-live-duplex-1"
ALLOWED_INTERACTION_MODELS = frozenset({DUPLEX_MODEL, "gemini-live-1"})
VALID_DUPLEX_THINKING_LEVELS = ("low", "medium", "high")
DEFAULT_DUPLEX_THINKING_LEVEL = "medium"
DEFAULT_TOKEN_TTL_SECS = 1800
SESSION_TTL_SECS = 3600
MAX_ACTIVE_SESSIONS = 200
MAX_SYSTEM_INSTRUCTION_CHARS = 120_000
MAX_VOICE_STYLE_CHARS = 400
MAX_TOOL_EVENTS = 16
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
    handlers: dict[str, ToolHandler] = field(default_factory=dict)
    created_at: float = field(default_factory=time.monotonic)
    expires_at: float = field(default_factory=lambda: time.monotonic() + SESSION_TTL_SECS)


class LiveInteractionStore:
    """Thread-safe, TTL-bounded registry of active Live Interactions sessions."""

    def __init__(self, *, max_sessions: int = MAX_ACTIVE_SESSIONS) -> None:
        self._max_sessions = max(1, int(max_sessions))
        self._lock = threading.Lock()
        self._records: dict[str, LiveInteractionRecord] = {}

    def _evict_locked(self, now: float) -> None:
        expired = [k for k, rec in self._records.items() if rec.expires_at <= now]
        for key in expired:
            self._records.pop(key, None)
        while len(self._records) >= self._max_sessions:
            oldest_key = min(self._records, key=lambda k: self._records[k].created_at)
            self._records.pop(oldest_key, None)

    def put(self, record: LiveInteractionRecord) -> None:
        now = time.monotonic()
        with self._lock:
            self._evict_locked(now)
            self._records[record.interaction_id] = record

    def get_owned(self, interaction_id: str, owner: str) -> LiveInteractionRecord:
        now = time.monotonic()
        with self._lock:
            rec = self._records.get(interaction_id)
            if rec is None or rec.expires_at <= now:
                self._records.pop(interaction_id, None)
                raise KeyError("Interaction session not found or expired.")
            if rec.owner != owner:
                raise PermissionError("Interaction session belongs to another caller.")
            return rec

    def pop_owned(self, interaction_id: str, owner: str) -> Optional[LiveInteractionRecord]:
        now = time.monotonic()
        with self._lock:
            rec = self._records.get(interaction_id)
            if rec is None:
                return None
            if rec.expires_at <= now:
                self._records.pop(interaction_id, None)
                return None
            if rec.owner != owner:
                raise PermissionError("Interaction session belongs to another caller.")
            return self._records.pop(interaction_id, None)


_DEFAULT_STORE = LiveInteractionStore()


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
    include_google_search: bool = False,
) -> tuple[str, list[dict[str, Any]], dict[str, ToolHandler], str]:
    """Build system instruction, Live Interactions tool schemas, and executable handlers."""
    from persona_prompt_cards import get_session_preset
    from persona_registry import get_persona_architecture
    from tool_catalog import get_current_time_handler, get_current_time_schema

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
    clean_style = (voice_style or "").strip()[:MAX_VOICE_STYLE_CHARS]
    if clean_style:
        composed = f"{composed}\n\nVocal delivery style: {clean_style}".strip()
    composed = f"{composed}{_DUPLEX_GREET_NOTE}".strip()[:MAX_SYSTEM_INSTRUCTION_CHARS]

    registry = _ToolRegistryAdapter()
    raw_schemas: list[Any] = []
    if not arch.has_exclusive_tools("live"):
        raw_schemas.append(get_current_time_schema())
        registry.register_function("get_current_time", get_current_time_handler)

    try:
        raw_schemas.extend(arch.get_tool_schemas("live") or [])
    except Exception as exc:
        logger.warning("Failed loading persona tool schemas for {}: {}", clean_persona, exc)

    async def _noop_broadcast(_payload: dict[str, Any]) -> None:
        return None

    try:
        arch.register_handlers(registry, broadcast=_noop_broadcast, engine="live")
    except Exception as exc:
        logger.warning("Failed registering persona tool handlers for {}: {}", clean_persona, exc)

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
    return composed, tools, registry.handlers, gender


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
    composed, tools, handlers, default_gender = build_interaction_context(
        persona_id=persona_id,
        tone=tone,
        language=resolved_lang,
        prompt_source=prompt_source,
        raw_instruction=system_instruction,
        voice_style=voice_style,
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
        token_resp = await _post_json(
            client,
            f"{LIVE_INTERACTIONS_BASE_URL}/interactions/{encoded_id}/auth_tokens",
            api_key,
            token_payload,
        )
        auth_token = str(token_resp.get("auth_token") or "").strip()
        if not auth_token:
            raise LiveInteractionError(502, "Upstream did not return an ephemeral auth_token.")
        expires_at_iso = str(token_resp.get("expires_at") or token_payload["expire_time"])
    finally:
        if owns_client:
            await client.aclose()

    target_store = store or _DEFAULT_STORE
    now = time.monotonic()
    target_store.put(
        LiveInteractionRecord(
            interaction_id=interaction_id,
            owner=owner,
            model=DUPLEX_MODEL,
            persona_id=persona_id,
            voice=resolved_voice,
            auth_token_suffix=_extract_token_suffix(auth_token),
            handlers=handlers,
            created_at=now,
            expires_at=now + SESSION_TTL_SECS,
        )
    )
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
    record = target_store.get_owned(clean_id, owner)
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
    project_id: Optional[str] = None,
    store: Optional[LiveInteractionStore] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """Remove the session record and best-effort revoke its ephemeral auth token."""
    clean_id = validate_interaction_id(interaction_id)
    target_store = store or _DEFAULT_STORE
    record = target_store.pop_owned(clean_id, owner)
    if record is None or not record.auth_token_suffix:
        return {"revoked": False}

    try:
        api_key = resolve_gemini_api_key(project_id)
    except LiveInteractionError:
        return {"revoked": False}

    encoded_id = quote(clean_id, safe="")
    encoded_suffix = quote(record.auth_token_suffix, safe="")
    url = f"{LIVE_INTERACTIONS_BASE_URL}/interactions/{encoded_id}/auth_tokens/{encoded_suffix}"
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient()
    try:
        resp = await client.delete(
            url,
            headers={"x-goog-api-key": api_key},
            timeout=REVOKE_TIMEOUT_SECS,
        )
        return {"revoked": resp.status_code < 400, "status_code": resp.status_code}
    except httpx.HTTPError as exc:
        logger.debug("[LiveInteractions] Revoke skipped on {}: {}", type(exc).__name__, exc)
        return {"revoked": False}
    finally:
        if owns_client:
            await client.aclose()

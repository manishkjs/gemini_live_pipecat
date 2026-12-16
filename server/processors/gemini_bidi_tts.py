"""Vertex AI bidirectional WebSocket TTS pool and turn runner.

Connects to ``LlmBidiService/BidiGenerateContent`` for supported Gemini 3.8 TTS
models (currently ``gemini-3.8-flash-lite-tts`` on Vertex AI ``global``, ``us``,
and ``eu``). Enforces ``1 Session = 1 Turn`` backed by a bounded, pre-opened
WebSocket warm pool because ``BidiGenerateContent`` TTS:

- Captures ``speechMetadata.style`` only on Chunk 0 of a turn.
- Ends the session once ``turnComplete: true`` is sent.
- Closes idle sockets after ~60 s (we refresh queued sockets at 45 s).
"""
from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict, deque
from dataclasses import dataclass
import datetime
import hashlib
import inspect
import itertools
import json
import os
import re
import threading
import time
from typing import Any, AsyncIterator, Callable, Deque, Mapping, Optional, Sequence, Set

from loguru import logger
import websockets
import websockets.exceptions

from processors.tts_reliability import (
    DEFAULT_SAMPLE_RATE,
    TTSAudioRunawayGuard,
    strip_wav_header,
)

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
ALLOWED_BIDI_LOCATIONS_RE = re.compile(r"^[a-z0-9-]+$")
DEFAULT_BIDI_LOCATION = "global"
DEFAULT_MAX_WS_MESSAGE_BYTES = 16 * 1024 * 1024
DEFAULT_SETUP_TIMEOUT_S = 12.0
DEFAULT_ACQUIRE_TIMEOUT_S = 4.0
DEFAULT_TURN_TIMEOUT_S = 35.0
DEFAULT_IDLE_TTL_S = 45.0
DEFAULT_MAX_AGE_S = 510.0
DEFAULT_MAX_POOL_KEYS = 8
GLOBAL_FATAL_KEY_TTL_S = 600.0
MAX_GLOBAL_FATAL_KEYS = 64
TOKEN_REFRESH_MARGIN_SECS = 300.0

_BG_CLOSE_TASKS: Set[asyncio.Task[Any]] = set()
_REDACT_VOICE_RE = re.compile(r"(?:voicekey|voice)_[A-Za-z0-9_\-=+/]+")
_REDACT_BEARER_RE = re.compile(r"Bearer\s+[A-Za-z0-9._\-~+/]+=*", re.IGNORECASE)
_FATAL_BIDI_ERROR_TOKENS = (
    "voice replication key",
    "failed to decrypt",
    "not supported",
    "permission",
    "invalid_argument",
)
_FATAL_BIDI_CODE_RE = re.compile(r"\b(?:1007|403)\b")


class BidiFatalError(RuntimeError):
    """Raised when a Bidi TTS endpoint/voice key is known to fail permanently."""


def is_fatal_bidi_error(exc: BaseException) -> bool:
    """True when a Bidi TTS failure should disable Bidi rather than retry each turn."""
    if isinstance(exc, BidiFatalError):
        return True
    if isinstance(exc, websockets.exceptions.ConnectionClosed):
        code = getattr(exc.rcvd, "code", None) if exc.rcvd is not None else getattr(exc, "code", None)
        if code == 1007:
            return True
    low = str(exc or "").lower()
    return any(token in low for token in _FATAL_BIDI_ERROR_TOKENS) or bool(_FATAL_BIDI_CODE_RE.search(low))


_global_fatal_lock = threading.Lock()
_global_fatal_keys: OrderedDict[tuple[str, str, str, str], tuple[float, str]] = OrderedDict()


def _fatal_sig(project_id: str, region: str, voice: str, model: str) -> tuple[str, str, str, str]:
    voice_hash = hashlib.sha256((voice or "").encode("utf-8")).hexdigest()[:24]
    return (project_id, region, voice_hash, model)


def _lookup_global_fatal(project_id: str, region: str, voice: str, model: str) -> Optional[str]:
    sig = _fatal_sig(project_id, region, voice, model)
    now = time.monotonic()
    with _global_fatal_lock:
        entry = _global_fatal_keys.get(sig)
        if entry is None:
            return None
        expires_at, reason = entry
        if now >= expires_at:
            _global_fatal_keys.pop(sig, None)
            return None
        _global_fatal_keys.move_to_end(sig)
        return reason


def _record_global_fatal(project_id: str, region: str, voice: str, model: str, reason: str) -> None:
    sig = _fatal_sig(project_id, region, voice, model)
    expires_at = time.monotonic() + GLOBAL_FATAL_KEY_TTL_S
    with _global_fatal_lock:
        _global_fatal_keys.pop(sig, None)
        while len(_global_fatal_keys) >= MAX_GLOBAL_FATAL_KEYS:
            _global_fatal_keys.popitem(last=False)
        _global_fatal_keys[sig] = (expires_at, reason)


def clear_global_fatal_keys() -> None:
    """Clear the process-wide fatal Bidi key cache (intended for tests)."""
    with _global_fatal_lock:
        _global_fatal_keys.clear()


def redact_sensitive(text: str) -> str:
    """Strip bearer tokens and replicated voice credentials from log/error text."""
    cleaned = _REDACT_BEARER_RE.sub("Bearer <redacted>", str(text or ""))
    return _REDACT_VOICE_RE.sub("<redacted-voice-key>", cleaned)


def resolve_bidi_location(has_custom_voice: bool = False) -> str:
    """Return the Vertex AI location for Bidi TTS (custom voices require ``global``)."""
    if has_custom_voice:
        return "global"
    raw = (os.getenv("GEMINI_BIDI_TTS_LOCATION") or DEFAULT_BIDI_LOCATION).strip().lower()
    if raw and ALLOWED_BIDI_LOCATIONS_RE.match(raw):
        return raw
    return DEFAULT_BIDI_LOCATION


def bidi_ws_url(location: str) -> str:
    """Build the Vertex AI ``LlmBidiService/BidiGenerateContent`` WebSocket URL."""
    loc = (location or DEFAULT_BIDI_LOCATION).strip().lower()
    if not ALLOWED_BIDI_LOCATIONS_RE.match(loc):
        raise ValueError(f"Invalid Vertex AI location: {location!r}")
    if loc == "global":
        host = "aiplatform.googleapis.com"
    elif loc in ("us", "eu"):
        host = f"aiplatform.{loc}.rep.googleapis.com"
    else:
        host = f"{loc}-aiplatform.googleapis.com"
    return f"wss://{host}/ws/google.cloud.aiplatform.v1beta1.LlmBidiService/BidiGenerateContent"


def _ws_headers_kwarg(connect_fn: Callable[..., Any], headers: dict[str, str]) -> dict[str, Any]:
    """Support both ``additional_headers`` (websockets >=14) and ``extra_headers``."""
    try:
        params = inspect.signature(connect_fn).parameters
    except (TypeError, ValueError):
        return {"additional_headers": headers}
    if "additional_headers" in params:
        return {"additional_headers": headers}
    if "extra_headers" in params:
        return {"extra_headers": headers}
    return {"additional_headers": headers}


def is_ws_open(ws: Any) -> bool:
    """Return True when a ``websockets`` client connection is in the OPEN state."""
    if ws is None:
        return False
    state = getattr(ws, "state", None)
    if state is not None:
        name = getattr(state, "name", None)
        if isinstance(name, str):
            return name.upper() == "OPEN"
        if isinstance(state, int):
            return state == 1
        return str(state).upper().endswith("OPEN")
    if hasattr(ws, "closed"):
        return not bool(ws.closed)
    return True


def bg_close_ws(ws: Any, *, timeout: float = 2.5) -> None:
    """Close a WebSocket off the hot path so close handshakes never stall audio."""
    if ws is None:
        return

    async def _close() -> None:
        try:
            await asyncio.wait_for(ws.close(), timeout=timeout)
        except Exception:
            pass

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_close())
    _BG_CLOSE_TASKS.add(task)
    task.add_done_callback(_BG_CLOSE_TASKS.discard)


def build_bidi_setup_frame(
    project_id: str,
    location: str,
    voice: str,
    model: str,
    *,
    max_output_tokens: Optional[int] = None,
) -> dict[str, Any]:
    """Construct the initial ``BidiGenerateContent`` setup JSON frame."""
    gen_cfg: dict[str, Any] = {
        "responseModalities": ["AUDIO"],
        "speechConfig": {"voiceConfig": {"voice": voice}},
    }
    if max_output_tokens is not None and int(max_output_tokens) > 0:
        gen_cfg["maxOutputTokens"] = int(max_output_tokens)
    return {
        "setup": {
            "model": f"projects/{project_id}/locations/{location}/publishers/google/models/{model}",
            "generationConfig": gen_cfg,
        }
    }


def build_bidi_chunk_frame(
    text: str,
    *,
    style: Optional[str] = None,
    turn_complete: bool = False,
) -> dict[str, Any]:
    """Construct a single ``clientContent`` text frame (pass ``style`` on Chunk 0 only)."""
    part: dict[str, Any] = {"text": text}
    if style:
        part["speechMetadata"] = {"style": style}
    return {
        "clientContent": {
            "turns": [{"role": "user", "parts": [part]}],
            "turnComplete": bool(turn_complete),
        }
    }


def build_bidi_turn_complete_frame() -> dict[str, Any]:
    """Construct the closing ``turnComplete: true`` frame."""
    return {"clientContent": {"turnComplete": True}}


def normalize_bidi_usage_metadata(raw: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """Normalize camelCase/snake_case ``usageMetadata`` for ``cascade_pricing``."""
    if not isinstance(raw, Mapping):
        return None
    mapping = (
        ("prompt_token_count", ("prompt_token_count", "promptTokenCount")),
        ("candidates_token_count", ("candidates_token_count", "candidatesTokenCount", "response_token_count", "responseTokenCount")),
        ("thoughts_token_count", ("thoughts_token_count", "thoughtsTokenCount")),
        ("cached_content_token_count", ("cached_content_token_count", "cachedContentTokenCount")),
        ("total_token_count", ("total_token_count", "totalTokenCount")),
    )
    out: dict[str, Any] = {}
    for target, candidates in mapping:
        for key in candidates:
            val = raw.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                out[target] = val
                break
    return out or None


class VertexTokenProvider:
    """Thread-safe, lazily refreshed Google ADC OAuth access-token provider."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._creds: Any = None

    def _needs_refresh(self) -> bool:
        if self._creds is None or not getattr(self._creds, "token", None):
            return True
        if getattr(self._creds, "expired", False) or not getattr(self._creds, "valid", True):
            return True
        expiry = getattr(self._creds, "expiry", None)
        if isinstance(expiry, datetime.datetime):
            if expiry.tzinfo is None:
                now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
            else:
                now = datetime.datetime.now(datetime.timezone.utc)
            if (expiry - now).total_seconds() <= TOKEN_REFRESH_MARGIN_SECS:
                return True
        return False

    def get_token_sync(self) -> str:
        with self._lock:
            if self._creds is None:
                import google.auth

                creds, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
                self._creds = creds
            if self._needs_refresh():
                import google.auth.transport.requests

                self._creds.refresh(google.auth.transport.requests.Request())
            token = getattr(self._creds, "token", None)
            if not token:
                raise RuntimeError("Google ADC did not return an OAuth access token")
            return str(token)

    async def get_token(self) -> str:
        return await asyncio.to_thread(self.get_token_sync)


_shared_token_lock = threading.Lock()
_shared_token_provider: Optional[VertexTokenProvider] = None


def get_shared_token_provider() -> VertexTokenProvider:
    global _shared_token_provider
    with _shared_token_lock:
        if _shared_token_provider is None:
            _shared_token_provider = VertexTokenProvider()
        return _shared_token_provider


@dataclass(frozen=True)
class BidiWarmLease:
    """A single pre-opened, ready-to-use ``BidiGenerateContent`` socket."""

    ws: Any
    ws_connect_ms: float
    setup_ms: float
    was_warm: bool
    server_sid: str


_PoolKey = tuple[str, str, str, Optional[int]]


class BidiTTSWarmPool:
    """Bounded per-call WebSocket pool enforcing ``1 Session = 1 Turn``."""

    def __init__(
        self,
        *,
        project_id: str,
        target_pool_size: int = 2,
        idle_ttl_s: float = DEFAULT_IDLE_TTL_S,
        max_age_s: float = DEFAULT_MAX_AGE_S,
        setup_timeout_s: float = DEFAULT_SETUP_TIMEOUT_S,
        acquire_timeout_s: Optional[float] = None,
        max_keys: int = DEFAULT_MAX_POOL_KEYS,
        use_global_fatal_cache: bool = True,
        token_provider: Optional[VertexTokenProvider] = None,
        connect_fn: Optional[Callable[..., Any]] = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self.project_id = (project_id or "").strip()
        self.target_pool_size = max(1, min(4, int(target_pool_size)))
        self.idle_ttl_s = max(5.0, float(idle_ttl_s))
        self.max_age_s = max(self.idle_ttl_s, float(max_age_s))
        self.setup_timeout_s = max(0.1, float(setup_timeout_s))
        self.acquire_timeout_s = (
            max(0.1, float(acquire_timeout_s))
            if acquire_timeout_s is not None
            else min(self.setup_timeout_s, DEFAULT_ACQUIRE_TIMEOUT_S)
        )
        self.max_keys = max(1, int(max_keys))
        self._use_global_fatal_cache = bool(use_global_fatal_cache)
        self._token_provider = token_provider or get_shared_token_provider()
        self._connect_fn = connect_fn or websockets.connect
        self._clock = clock
        self._pools: OrderedDict[_PoolKey, Deque[dict[str, Any]]] = OrderedDict()
        self._inflight: dict[_PoolKey, Set[asyncio.Task[Any]]] = {}
        self._counter = itertools.count(1)
        self._closed = False
        self._fatal_keys: dict[_PoolKey, str] = {}

    @property
    def closed(self) -> bool:
        """True once ``close_all()`` has been called (until ``reopen()``)."""
        return self._closed

    def reopen(self) -> None:
        """Allow warming again when a TTS service instance is restarted."""
        self._closed = False
        self._fatal_keys.clear()

    def _fatal_reason(self, key: _PoolKey) -> Optional[str]:
        reason = self._fatal_keys.get(key)
        if reason is not None:
            return reason
        if self._use_global_fatal_cache:
            region, voice, model, _ = key
            return _lookup_global_fatal(self.project_id, region, voice, model)
        return None

    def mark_fatal(
        self,
        region: str,
        voice: str,
        model: str,
        reason: str,
        *,
        max_output_tokens: Optional[int] = None,
        global_scope: bool = False,
    ) -> None:
        """Record a permanent failure for a voice/model key (optionally process-wide)."""
        self._mark_fatal(
            (region, voice, model, max_output_tokens),
            redact_sensitive(str(reason)),
            global_scope=global_scope,
        )

    def _mark_fatal(self, key: _PoolKey, reason: str, *, global_scope: bool = True) -> None:
        if len(self._fatal_keys) > self.max_keys * 2:
            self._fatal_keys.clear()
        region, voice, model, _ = key
        self._fatal_keys[key] = reason
        if global_scope and self._use_global_fatal_cache:
            _record_global_fatal(self.project_id, region, voice, model, reason)
        if global_scope:
            matching_pool_keys = [k for k in list(self._pools) if k[:3] == (region, voice, model)]
            matching_inflight_keys = [k for k in list(self._inflight) if k[:3] == (region, voice, model)]
        else:
            matching_pool_keys = [key] if key in self._pools else []
            matching_inflight_keys = [key] if key in self._inflight else []
        for pk in matching_pool_keys:
            queue = self._pools.pop(pk, None)
            if queue:
                while queue:
                    bg_close_ws(queue.popleft()["ws"])
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        for ik in matching_inflight_keys:
            for task in list(self._inflight.get(ik, ())):
                if task is not current and not task.done():
                    task.cancel()

    async def _open(
        self,
        region: str,
        voice: str,
        model: str,
        max_output_tokens: Optional[int],
        *,
        timeout_s: Optional[float] = None,
    ) -> dict[str, Any]:
        if not self.project_id:
            raise BidiFatalError("Vertex Bidi TTS requires a non-empty GCP project_id")
        total_timeout = self.setup_timeout_s if timeout_s is None else max(0.1, float(timeout_s))
        deadline = time.monotonic() + total_timeout

        def _remaining() -> float:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise asyncio.TimeoutError("Bidi TTS setup timed out")
            return rem

        token = await asyncio.wait_for(self._token_provider.get_token(), timeout=_remaining())
        headers = {
            "Authorization": f"Bearer {token}",
            "x-goog-user-project": self.project_id,
        }
        url = bidi_ws_url(region)
        t0 = self._clock()
        ws = await asyncio.wait_for(
            self._connect_fn(
                url,
                max_size=DEFAULT_MAX_WS_MESSAGE_BYTES,
                **_ws_headers_kwarg(self._connect_fn, headers),
            ),
            timeout=_remaining(),
        )
        t1 = self._clock()
        try:
            setup_frame = build_bidi_setup_frame(
                self.project_id, region, voice, model, max_output_tokens=max_output_tokens
            )
            await asyncio.wait_for(ws.send(json.dumps(setup_frame)), timeout=_remaining())
            raw = await asyncio.wait_for(ws.recv(), timeout=_remaining())
            t2 = self._clock()
            parsed = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
            if not isinstance(parsed, Mapping):
                raise RuntimeError(f"Unexpected Bidi TTS setup payload type: {type(parsed).__name__}")
            if "setupComplete" in parsed and parsed["setupComplete"] is not None:
                sc = parsed["setupComplete"]
            elif "setup_complete" in parsed and parsed["setup_complete"] is not None:
                sc = parsed["setup_complete"]
            else:
                raise RuntimeError(f"Unexpected Bidi TTS setup response: {redact_sensitive(str(parsed)[:200])}")
        except BaseException:
            bg_close_ws(ws)
            raise
        srv_sid = sc.get("sessionId") if isinstance(sc, Mapping) else None
        local_id = next(self._counter)
        return {
            "ws": ws,
            "opened_at": t2,
            "ws_connect_ms": round((t1 - t0) * 1000.0, 1),
            "setup_ms": round((t2 - t1) * 1000.0, 1),
            "server_sid": srv_sid or f"local-{local_id}",
        }

    def _evict_excess_keys(self) -> None:
        while len(self._pools) > self.max_keys:
            evicted_key, queue = self._pools.popitem(last=False)
            while queue:
                bg_close_ws(queue.popleft()["ws"])
            for task in list(self._inflight.pop(evicted_key, ())):
                if not task.done():
                    task.cancel()

    def _prune(self, key: _PoolKey) -> Deque[dict[str, Any]]:
        queue = self._pools.get(key)
        if queue is None:
            queue = deque()
            self._pools[key] = queue
            self._evict_excess_keys()
        else:
            self._pools.move_to_end(key)
        now = self._clock()
        keep: list[dict[str, Any]] = []
        while queue:
            entry = queue.popleft()
            age = now - entry["opened_at"]
            if age < self.idle_ttl_s and age < self.max_age_s and is_ws_open(entry["ws"]):
                keep.append(entry)
            else:
                bg_close_ws(entry["ws"])
        queue.extend(keep)
        return queue

    def schedule_warm(
        self,
        region: str,
        voice: str,
        model: str,
        *,
        max_output_tokens: Optional[int] = None,
    ) -> None:
        """Top up the warm pool for ``(region, voice, model, max_output_tokens)`` in the background."""
        if self._closed or not self.project_id or not voice:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        key: _PoolKey = (region, voice, model, max_output_tokens)
        if self._fatal_reason(key) is not None:
            return
        queue = self._prune(key)
        inflight = self._inflight.setdefault(key, set())
        deficit = self.target_pool_size - (len(queue) + len(inflight))
        for _ in range(max(0, deficit)):
            task = loop.create_task(self._warm_slot(key))
            inflight.add(task)
            task.add_done_callback(lambda t, k=key: self._on_warm_done(k, t))

    def _on_warm_done(self, key: _PoolKey, task: asyncio.Task[Any]) -> None:
        inflight = self._inflight.get(key)
        if inflight is not None:
            inflight.discard(task)
            if not inflight:
                self._inflight.pop(key, None)

    async def _warm_slot(self, key: _PoolKey) -> None:
        region, voice, model, max_tok = key
        try:
            entry = await self._open(region, voice, model, max_tok)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            msg = redact_sensitive(str(exc))
            if is_fatal_bidi_error(exc):
                self._mark_fatal(key, msg)
                logger.warning("[BidiTTS] Disabling background warm after permanent error ({}): {}", region, msg)
            else:
                logger.debug("[BidiTTS] Background warm failed ({}): {}", region, msg)
            return
        if self._closed or self._fatal_reason(key) is not None or not is_ws_open(entry["ws"]):
            bg_close_ws(entry["ws"])
            return
        queue = self._prune(key)
        if len(queue) >= self.target_pool_size:
            bg_close_ws(entry["ws"])
            return
        queue.append(entry)

    async def acquire(
        self,
        region: str,
        voice: str,
        model: str,
        *,
        max_output_tokens: Optional[int] = None,
        use_warm: bool = True,
        replenish: bool = True,
    ) -> BidiWarmLease:
        """Acquire a ready socket (warm if available, otherwise opened on demand)."""
        key: _PoolKey = (region, voice, model, max_output_tokens)
        fatal_reason = self._fatal_reason(key)
        if fatal_reason is not None:
            raise BidiFatalError(f"Bidi TTS previously failed permanently: {fatal_reason}")
        if use_warm and not self._closed:
            queue = self._prune(key)
            if queue:
                entry = queue.popleft()
                if replenish:
                    self.schedule_warm(region, voice, model, max_output_tokens=max_output_tokens)
                return BidiWarmLease(
                    ws=entry["ws"],
                    ws_connect_ms=0.0,
                    setup_ms=0.0,
                    was_warm=True,
                    server_sid=entry["server_sid"],
                )
        try:
            entry = await self._open(
                region, voice, model, max_output_tokens, timeout_s=self.acquire_timeout_s
            )
        except Exception as exc:
            if is_fatal_bidi_error(exc):
                self._mark_fatal(key, redact_sensitive(str(exc)))
            raise
        if self._closed:
            bg_close_ws(entry["ws"])
            raise RuntimeError("BidiTTSWarmPool is closed")
        if use_warm and replenish:
            self.schedule_warm(region, voice, model, max_output_tokens=max_output_tokens)
        return BidiWarmLease(
            ws=entry["ws"],
            ws_connect_ms=entry["ws_connect_ms"],
            setup_ms=entry["setup_ms"],
            was_warm=False,
            server_sid=entry["server_sid"],
        )

    def queued_count(
        self,
        region: str,
        voice: str,
        model: str,
        *,
        max_output_tokens: Optional[int] = None,
    ) -> int:
        key: _PoolKey = (region, voice, model, max_output_tokens)
        queue = self._pools.get(key)
        return len(queue) if queue else 0

    async def close_all(self) -> None:
        """Close all idle sockets and cancel all in-flight warm tasks."""
        self._closed = True
        pending: list[asyncio.Task[Any]] = []
        for tasks in list(self._inflight.values()):
            for task in list(tasks):
                if not task.done():
                    task.cancel()
                    pending.append(task)
        self._inflight.clear()
        for queue in list(self._pools.values()):
            while queue:
                bg_close_ws(queue.popleft()["ws"])
        self._pools.clear()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


@dataclass(frozen=True)
class BidiAudioEvent:
    """Single decoded event yielded while streaming a Bidi TTS turn."""

    pcm: Optional[bytes] = None
    usage: Optional[dict[str, Any]] = None
    turn_complete: bool = False
    aborted_by_guard: bool = False
    clip_reason: Optional[str] = None


async def stream_bidi_tts_turn(
    ws: Any,
    chunks: Sequence[str],
    *,
    style: Optional[str] = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    guard: Optional[TTSAudioRunawayGuard] = None,
    turn_timeout_s: Optional[float] = None,
) -> AsyncIterator[BidiAudioEvent]:
    """Send ``chunks`` (with ``style`` on Chunk 0 only) and yield PCM/usage events.

    Always closes ``ws`` off the hot path in ``finally`` (``1 Session = 1 Turn``).
    """
    non_empty = [chunk for chunk in chunks if chunk and chunk.strip()]
    if not non_empty:
        bg_close_ws(ws)
        return

    full_text = " ".join(c.strip() for c in non_empty)
    single_chunk = len(non_empty) == 1
    out_rate = max(8000, int(sample_rate or DEFAULT_SAMPLE_RATE))
    eff_timeout = (
        max(1.0, float(turn_timeout_s))
        if turn_timeout_s is not None
        else max(DEFAULT_TURN_TIMEOUT_S, (guard.max_audio_s + 15.0) if guard is not None else DEFAULT_TURN_TIMEOUT_S)
    )
    deadline = time.monotonic() + eff_timeout
    got_turn_complete = False
    last_usage: Optional[dict[str, Any]] = None

    try:
        if single_chunk:
            await ws.send(json.dumps(build_bidi_chunk_frame(non_empty[0], style=style, turn_complete=True)))
            if guard is not None:
                guard.mark_input_complete(text=full_text, style=style or "")
        else:
            for idx, chunk_text in enumerate(non_empty):
                if guard is not None and guard.should_abort:
                    break
                # Bidi TTS reads speechMetadata.style on Chunk 0 only; append a trailing
                # space on non-final chunks so words do not merge across chunk boundaries.
                chunk_style = style if idx == 0 else None
                wire_text = (
                    chunk_text
                    if (idx == len(non_empty) - 1 or chunk_text.endswith((" ", "\n", "\t")))
                    else f"{chunk_text} "
                )
                await ws.send(json.dumps(build_bidi_chunk_frame(wire_text, style=chunk_style, turn_complete=False)))
            if not (guard is not None and guard.should_abort):
                await ws.send(json.dumps(build_bidi_turn_complete_frame()))
                if guard is not None:
                    guard.mark_input_complete(text=full_text, style=style or "")

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError("Bidi TTS turn timed out awaiting audio")
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except websockets.exceptions.ConnectionClosedOK:
                break
            except websockets.exceptions.ConnectionClosedError as exc:
                if got_turn_complete or (guard is not None and guard.should_abort):
                    break
                raise RuntimeError(f"Bidi TTS WebSocket closed ({exc.code}): {redact_sensitive(exc.reason)}") from exc

            msg = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
            if isinstance(msg.get("error"), Mapping):
                err = msg["error"]
                raise RuntimeError(
                    f"Bidi TTS error ({err.get('code')}): {redact_sensitive(str(err.get('message') or err))}"
                )
            usage = normalize_bidi_usage_metadata(msg.get("usageMetadata") or msg.get("usage_metadata"))
            if usage:
                last_usage = usage
                yield BidiAudioEvent(usage=usage)

            sc = msg.get("serverContent") or msg.get("server_content") or {}
            mt = sc.get("modelTurn") or sc.get("model_turn") or {}
            for part in mt.get("parts") or ():
                inline = part.get("inlineData") or part.get("inline_data") or {}
                b64 = inline.get("data")
                if not b64:
                    continue
                raw_pcm = strip_wav_header(base64.b64decode(b64))
                if not raw_pcm:
                    continue
                if guard is not None:
                    safe_pcm = guard.feed(raw_pcm, sample_rate=out_rate)
                    if safe_pcm:
                        yield BidiAudioEvent(pcm=safe_pcm)
                    if guard.should_abort:
                        yield BidiAudioEvent(
                            usage=last_usage,
                            aborted_by_guard=True,
                            clip_reason=guard.clip_reason,
                        )
                        return
                else:
                    yield BidiAudioEvent(pcm=raw_pcm)

            if sc.get("turnComplete") or sc.get("turn_complete"):
                got_turn_complete = True
                break

        if guard is not None and not guard.should_abort:
            tail = guard.finish()
            if tail:
                yield BidiAudioEvent(pcm=tail)

        yield BidiAudioEvent(
            usage=last_usage,
            turn_complete=got_turn_complete,
            clip_reason=guard.clip_reason if guard is not None else None,
        )
    finally:
        bg_close_ws(ws)

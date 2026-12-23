"""Reliability guards for Gemini Live WebSocket sessions.

Provides bounded, stateless/lightweight primitives ported from the
RealtimeHarness audit:
  - Server-VAD reconnect audio hold buffer (`HeldAudio`) with sample-aligned
    FIFO trimming and chunked flush pieces.
  - `goAway.time_left` duration parsing across SDK wire types.
  - Parallel tool-call quiet-chatter note attachment (`STILL_COMING_NOTE`).
  - Per-call Live tool timeout wrapper that delivers a genuine JSON
    `FunctionResponse` error payload on timeout instead of cancelling silently.
  - Environment-configurable Live idle nudge and Web `/ws` call-duration limits.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
import dataclasses
import datetime
import functools
import inspect
import math
import os
import re
from typing import Any

from loguru import logger


PCM16_BYTES_PER_SAMPLE = 2
DEFAULT_HELD_AUDIO_MAX_SECS = 10.0
DEFAULT_HELD_AUDIO_PIECE_SECS = 1.0
DEFAULT_LIVE_TOOL_TIMEOUT_SECS = 15.0
DEFAULT_LIVE_IDLE_MAX_NUDGES = 3
DEFAULT_WEB_MAX_CALL_SECS = 1800.0
MAX_PENDING_DIRECTIVES = 16
MAX_PENDING_TOOL_RESULTS = 32
MAX_HELD_AUDIO_DRAIN_PASSES = 32

STILL_COMING_NOTE = (
    "Other tool calls from this turn are still running; wait for their "
    "results before giving your final spoken answer unless the caller interrupts."
)

_DISABLE_TOKENS = frozenset({"0", "off", "false", "none", "disabled"})
_DURATION_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*(ms|s)?\s*$", re.IGNORECASE)
_PIPECAT_HANDLER_ATTRS = (
    "_pipecat_cancel_on_interruption",
    "_pipecat_cancellable_by_llm",
    "_pipecat_cleanup",
)
_RESUMPTION_HANDLE_ERROR_RE = re.compile(
    r"(?:"
    r"session[_\s-]*resumption"
    r"|resumption[_\s-]*(?:handle|token|id)"
    r"|(?:cannot|unable\s+to|failed\s+to)\s+resume"
    r"|session[_\s-]+not[_\s-]+found"
    r"|session[_\s-]+(?:has\s+)?expired"
    r"|handle[_\s-]+(?:not[_\s-]+found|(?:has\s+)?expired|invalid)"
    r"|invalid[_\s-]+(?:session|resumption)[_\s-]*(?:handle|token|id)"
    r")",
    re.IGNORECASE,
)
_NON_RESUMPTION_ERROR_RE = re.compile(
    r"(?:"
    r"quota|resource[_\s-]*exhausted|rate[_\s-]*limit"
    r"|unauthori[sz]ed|unauthenticated|permission[_\s-]*denied|oauth|credential"
    r"|deadline[_\s-]*exceeded|deadline\s+expired|certificate"
    r"|voice|avatar|model\b.*not\s+found"
    r")",
    re.IGNORECASE,
)
_IDLE_CHECKIN_PROMPTS = (
    "ask me if I am able to hear you",
    "ask me if I am still here",
)
_IDLE_GOODBYE_PROMPT = (
    "Tell me that you are not able to hear me, and you are disconnecting "
    "the call and will call back again"
)


class HeldAudio:
  """Bounded PCM16 audio ring buffer for server-VAD Live reconnects.

  Retains at most ``max_secs`` of caller PCM16 audio while a server-VAD
  Gemini Live WebSocket reconnects, trimming oldest complete audio frames
  when full so 16-bit samples are never split across byte boundaries.

  Attributes:
    max_secs: Maximum audio duration retained before oldest frames are dropped.
    sample_rate: Sample rate in Hz of currently buffered audio, or ``None``
      when empty.
    num_channels: Channel count of currently buffered audio.
    lost_bytes: Total PCM bytes trimmed due to buffer cap or format change.
  """

  def __init__(self, max_secs: float = DEFAULT_HELD_AUDIO_MAX_SECS) -> None:
    """Initializes an empty audio hold buffer."""
    self.max_secs = max(0.0, float(max_secs))
    self._buf = bytearray()
    self.sample_rate: int | None = None
    self.num_channels: int = 1
    self.lost_bytes: int = 0
    self._lost_ms_accum: float = 0.0

  def __bool__(self) -> bool:
    return bool(self._buf)

  def __len__(self) -> int:
    return len(self._buf)

  def clear(self) -> None:
    """Drops all buffered audio and resets counters."""
    self._buf.clear()
    self.sample_rate = None
    self.num_channels = 1
    self.lost_bytes = 0
    self._lost_ms_accum = 0.0

  def _record_drop(self, dropped_bytes: int) -> None:
    if dropped_bytes <= 0:
      return
    self.lost_bytes += dropped_bytes
    if self.sample_rate and self.num_channels > 0:
      bytes_per_sec = self.sample_rate * self.num_channels * PCM16_BYTES_PER_SAMPLE
      if bytes_per_sec > 0:
        self._lost_ms_accum += (dropped_bytes / bytes_per_sec) * 1000.0

  def put(self, audio: bytes, sample_rate: int, num_channels: int = 1) -> None:
    """Appends PCM16 audio, trimming oldest whole frames past ``max_secs``."""
    if not audio or sample_rate <= 0 or num_channels <= 0 or self.max_secs <= 0:
      return
    frame_bytes = num_channels * PCM16_BYTES_PER_SAMPLE
    aligned_len = len(audio) - (len(audio) % frame_bytes)
    if aligned_len <= 0:
      return
    chunk = audio[:aligned_len]

    if self.sample_rate is not None and (
        sample_rate != self.sample_rate or num_channels != self.num_channels
    ):
      self._record_drop(len(self._buf))
      self._buf.clear()

    self.sample_rate = sample_rate
    self.num_channels = num_channels
    self._buf.extend(chunk)

    max_frames = int(sample_rate * self.max_secs)
    max_bytes = max_frames * frame_bytes
    if max_bytes <= 0:
      self._record_drop(len(self._buf))
      self._buf.clear()
      return

    excess = len(self._buf) - max_bytes
    if excess > 0:
      trim = ((excess + frame_bytes - 1) // frame_bytes) * frame_bytes
      trim = min(trim, len(self._buf))
      del self._buf[:trim]
      self._record_drop(trim)

  def drain_pieces(
      self, piece_secs: float = DEFAULT_HELD_AUDIO_PIECE_SECS
  ) -> tuple[list[tuple[bytes, int]], int]:
    """Drains buffered audio into frame-aligned ``(pcm_bytes, rate)`` chunks.

    Args:
      piece_secs: Maximum duration per returned chunk in seconds.

    Returns:
      Tuple of ``(pieces, lost_ms)`` where ``pieces`` is an ordered list of
      ``(pcm_bytes, sample_rate)`` chunks and ``lost_ms`` is the duration in
      milliseconds trimmed while buffered.
    """
    if not self._buf or self.sample_rate is None:
      self.clear()
      return [], 0

    sample_rate = self.sample_rate
    frame_bytes = self.num_channels * PCM16_BYTES_PER_SAMPLE
    lost_ms = int(round(self._lost_ms_accum)) if self._lost_ms_accum > 0 else 0

    piece_frames = max(1, int(sample_rate * max(0.05, float(piece_secs))))
    piece_bytes = piece_frames * frame_bytes
    raw = bytes(self._buf)
    self.clear()

    pieces = [
        (raw[offset : offset + piece_bytes], sample_rate)
        for offset in range(0, len(raw), piece_bytes)
    ]
    return pieces, lost_ms


def parse_go_away_seconds(
    time_left: Any, *, default_secs: float = 5.0
) -> float:
  """Parses a Live ``goAway.time_left`` field into non-negative seconds.

  Supports ``datetime.timedelta``, numeric seconds, protobuf duration strings
  (e.g. ``"12s"``, ``"500ms"``, ``"12.5"``), and protobuf Duration-like objects
  exposing ``seconds``/``nanos``. Returns ``default_secs`` when ``time_left``
  is absent, boolean, non-finite, or unparseable.
  """
  if time_left is None or isinstance(time_left, bool):
    return default_secs
  if isinstance(time_left, datetime.timedelta):
    return max(0.0, time_left.total_seconds())
  if isinstance(time_left, (int, float)):
    value = float(time_left)
    return max(0.0, value) if math.isfinite(value) else default_secs
  if isinstance(time_left, str):
    match = _DURATION_RE.match(time_left)
    if not match:
      return default_secs
    value = float(match.group(1))
    if not math.isfinite(value):
      return default_secs
    unit = (match.group(2) or "s").lower()
    if unit == "ms":
      value /= 1000.0
    return max(0.0, value)
  seconds = getattr(time_left, "seconds", None)
  nanos = getattr(time_left, "nanos", 0)
  if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
    nanos_val = (
        float(nanos)
        if isinstance(nanos, (int, float)) and not isinstance(nanos, bool)
        else 0.0
    )
    total = float(seconds) + nanos_val / 1e9
    return max(0.0, total) if math.isfinite(total) else default_secs
  return default_secs


def still_open_tool_calls(
    in_flight_tool_calls: Mapping[str, str],
    completed_tool_calls: set[str] | frozenset[str],
    current_tool_call_id: str,
) -> tuple[str, ...]:
  """Returns sorted names of sibling tool calls still pending in this turn."""
  pending = [
      name or call_id
      for call_id, name in in_flight_tool_calls.items()
      if call_id != current_tool_call_id and call_id not in completed_tool_calls
  ]
  return tuple(sorted(pending))


def attach_still_coming_note(
    payload: Mapping[str, Any], pending_tool_names: Sequence[str]
) -> dict[str, Any]:
  """Returns a shallow copy of ``payload`` annotated with pending sibling tools."""
  enriched = dict(payload)
  enriched["parallel_tools_pending"] = list(pending_tool_names)
  enriched["parallel_tools_note"] = STILL_COMING_NOTE
  return enriched


def is_resumption_handle_error(error: BaseException) -> bool:
  """Returns True when ``error`` indicates a rejected or stale resumption handle.

  Transient transport errors (TCP resets, DNS blips, timeouts), auth/OAuth
  expiry, quota exhaustion, deadline exceeded, and unrelated 400/404/1011
  errors return False so reconnect attempt #1 preserves the handle.
  """
  text = f"{type(error).__name__}: {error}"
  if _RESUMPTION_HANDLE_ERROR_RE.search(text):
    return True
  if isinstance(error, (ConnectionError, TimeoutError, OSError)):
    return False
  if _NON_RESUMPTION_ERROR_RE.search(text):
    return False
  code = getattr(error, "code", None)
  if code is None:
    code = getattr(getattr(error, "rcvd", None), "code", None)
  return code in (1007, 1008)


def resolve_live_tool_timeout_secs(
    explicit_timeout_secs: float | None = None,
) -> float | None:
  """Resolves the per-call Live tool timeout in seconds, or ``None`` if disabled."""
  if explicit_timeout_secs is not None:
    try:
      val = float(explicit_timeout_secs)
    except (TypeError, ValueError):
      return DEFAULT_LIVE_TOOL_TIMEOUT_SECS
    if not math.isfinite(val) or val <= 0:
      return None
    return val

  raw = os.getenv("LIVE_TOOL_TIMEOUT_SECS")
  if raw is None or not raw.strip():
    return DEFAULT_LIVE_TOOL_TIMEOUT_SECS
  cleaned = raw.strip().lower()
  if cleaned in _DISABLE_TOKENS:
    return None
  try:
    val = float(cleaned)
  except ValueError:
    logger.warning(
        "Invalid LIVE_TOOL_TIMEOUT_SECS={!r}; using default {:.1f}s",
        raw,
        DEFAULT_LIVE_TOOL_TIMEOUT_SECS,
    )
    return DEFAULT_LIVE_TOOL_TIMEOUT_SECS
  if not math.isfinite(val) or val <= 0:
    return None
  return val


def resolve_live_idle_max_nudges() -> int:
  """Resolves how many idle check-in prompts Live sends before ending a call."""
  raw = os.getenv("LIVE_IDLE_MAX_NUDGES")
  if raw is None or not raw.strip():
    return DEFAULT_LIVE_IDLE_MAX_NUDGES
  try:
    parsed = int(raw.strip())
  except ValueError:
    logger.warning(
        "Invalid LIVE_IDLE_MAX_NUDGES={!r}; using default {}",
        raw,
        DEFAULT_LIVE_IDLE_MAX_NUDGES,
    )
    return DEFAULT_LIVE_IDLE_MAX_NUDGES
  return max(0, min(3, parsed))


def idle_nudge_prompt(retry_count: int, max_nudges: int) -> str | None:
  """Returns the idle nudge prompt for ``retry_count``, or ``None`` to hang up."""
  clamped_max = max(0, min(3, int(max_nudges)))
  if retry_count < 1 or retry_count > clamped_max:
    return None
  if retry_count == clamped_max:
    return _IDLE_GOODBYE_PROMPT
  idx = min(retry_count - 1, len(_IDLE_CHECKIN_PROMPTS) - 1)
  return _IDLE_CHECKIN_PROMPTS[idx]


def resolve_web_max_call_secs() -> float:
  """Resolves maximum Web ``/ws`` session duration in seconds (``0`` disables)."""
  raw = os.getenv("WEB_MAX_CALL_SECS")
  if raw is None or not raw.strip():
    return DEFAULT_WEB_MAX_CALL_SECS
  cleaned = raw.strip().lower()
  if cleaned in _DISABLE_TOKENS:
    return 0.0
  try:
    val = float(cleaned)
  except ValueError:
    logger.warning(
        "Invalid WEB_MAX_CALL_SECS={!r}; using default {:.0f}s",
        raw,
        DEFAULT_WEB_MAX_CALL_SECS,
    )
    return DEFAULT_WEB_MAX_CALL_SECS
  if not math.isfinite(val) or val <= 0:
    return 0.0
  return val


def _observe_cancelled_tool_task(
    task: asyncio.Task[Any], tool_name: str
) -> None:
  """Consumes exceptions from a detached timed-out tool handler task."""
  if task.cancelled():
    return
  exc = task.exception()
  if exc is not None:
    logger.debug(
        "Timed-out Live tool handler '{}' unwound with {}: {}",
        tool_name,
        type(exc).__name__,
        exc,
    )


async def _invoke_result_callback(
    callback: Callable[..., Any],
    result: Any,
    properties: Any = None,
) -> Any:
  """Calls ``result_callback`` while supporting 1-arg test fakes."""
  if properties is None:
    return await callback(result)
  try:
    sig = inspect.signature(callback)
    accepts_properties = "properties" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD
        for p in sig.parameters.values()
    )
  except (TypeError, ValueError):
    accepts_properties = True
  if accepts_properties:
    return await callback(result, properties=properties)
  return await callback(result)


def _replace_result_callback(params: Any, callback: Callable[..., Any]) -> Any:
  """Returns a copy of ``params`` bound to ``callback`` without mutating it."""
  if dataclasses.is_dataclass(params):
    return dataclasses.replace(params, result_callback=callback)
  copy_fn = getattr(params, "copy", None)
  if callable(copy_fn):
    cloned = copy_fn()
    cloned.result_callback = callback
    return cloned
  params.result_callback = callback
  return params


def wrap_live_tool_handler(
    handler: Any,
    *,
    tool_name: str,
    timeout_secs: float | None,
    on_call_finished: Callable[[str | None], None] | None = None,
) -> Any:
  """Wraps a Live tool handler so timeouts emit a real JSON ``FunctionResponse``.

  Pipecat's built-in ``function_call_timeout_secs`` emits
  ``FunctionCallCancelFrame`` without sending a ``FunctionResponse`` to Gemini
  Live, which can leave ``BLOCKING`` calls hung and conflicts with our
  ``AntiCancel`` guard. Wrapping the handler ensures a timeout cancels the
  handler with bounded cleanup and delivers a structured error dict through
  ``params.result_callback`` so Gemini always receives a matching response.

  Even when ``timeout_secs`` is disabled (``None``/``<= 0``), wraps the handler
  with a lightweight cleanup guard when ``on_call_finished`` is supplied so
  unhandled exceptions never leak in-flight tool tracking. Leaves
  ``DirectFunctionWrapper`` instances untouched so ``isinstance`` checks remain
  valid.
  """
  if not callable(handler):
    return handler
  if getattr(handler, "_live_timeout_wrapped", False):
    return handler
  # DirectFunctionWrapper is invoked via .invoke(args=..., params=...) rather
  # than handler(params); leave it unwrapped so isinstance checks stay valid.
  if hasattr(handler, "invoke") and hasattr(handler, "function"):
    return handler

  timeout_enabled = timeout_secs is not None and timeout_secs > 0
  if not timeout_enabled and on_call_finished is None:
    return handler

  @functools.wraps(handler)
  async def _timed_handler(params: Any) -> Any:
    resolved_name = getattr(params, "function_name", None) or tool_name
    call_id = getattr(params, "tool_call_id", None)
    orig_callback = getattr(params, "result_callback", None)
    if orig_callback is None:
      try:
        return await handler(params)
      finally:
        if on_call_finished is not None:
          on_call_finished(call_id)

    final_claimed = False
    final_delivered = False
    timed_out = False
    delivery_task: asyncio.Task[Any] | None = None
    delivery_ceiling = (
        max(2.0, float(timeout_secs)) if timeout_enabled and timeout_secs is not None else 0.0
    )

    released = False

    def _release_once() -> None:
      nonlocal released
      if on_call_finished is not None and not final_delivered and not released:
        released = True
        on_call_finished(call_id)

    async def _run_final_delivery(result: Any, properties: Any) -> Any:
      nonlocal final_delivered
      try:
        coro = _invoke_result_callback(orig_callback, result, properties)
        outcome = (
            await asyncio.wait_for(coro, timeout=delivery_ceiling)
            if delivery_ceiling > 0
            else await coro
        )
        final_delivered = True
        return outcome
      except BaseException:
        _release_once()
        raise

    async def _tracked_callback(result: Any, *, properties: Any = None) -> Any:
      nonlocal final_claimed, final_delivered, delivery_task
      if timed_out:
        logger.debug(
            "Ignoring late result from timed-out Live tool '{}' (id={}).",
            resolved_name,
            call_id,
        )
        return None
      is_final = (
          True if properties is None else bool(getattr(properties, "is_final", True))
      )
      if not is_final:
        return await _invoke_result_callback(orig_callback, result, properties)
      if final_claimed:
        return None
      final_claimed = True
      if not timeout_enabled:
        # No handler deadline: await directly so external cancellation cancels
        # the callback cleanly instead of detaching a shielded task.
        outcome = await _invoke_result_callback(orig_callback, result, properties)
        final_delivered = True
        return outcome
      # Run final result_callback in an independent task so cancelling a slow
      # handler at the deadline never aborts Pipecat's already-settled
      # broadcast_frame (runner_item.settled=True) or triggers duplicate sends.
      delivery_task = asyncio.create_task(_run_final_delivery(result, properties))
      return await asyncio.shield(delivery_task)

    wrapped_params = _replace_result_callback(params, _tracked_callback)
    if not timeout_enabled:
      try:
        return await handler(wrapped_params)
      finally:
        _release_once()

    assert timeout_secs is not None
    task = asyncio.create_task(handler(wrapped_params))
    try:
      done, _ = await asyncio.wait({task}, timeout=timeout_secs)
      if done:
        return task.result()

      cancel_grace = min(0.25, max(0.05, timeout_secs / 10.0))
      timed_out = True
      # Always cancel the handler task at deadline (including post-callback
      # cleanup that overruns) and observe it so no orphan task leaks.
      if not task.done():
        task.cancel()
        done_after_cancel, _ = await asyncio.wait({task}, timeout=cancel_grace)
        if done_after_cancel:
          _observe_cancelled_tool_task(task, resolved_name)
        else:
          task.add_done_callback(
              lambda done_task, name=resolved_name: _observe_cancelled_tool_task(
                  done_task, name
              )
          )

      if final_claimed:
        # Real final delivery already claimed Pipecat's result_callback; let
        # delivery_task finish within its bounded ceiling without sending a
        # rejected/duplicate timeout response.
        if delivery_task is not None and not delivery_task.done():
          done_deliv, _ = await asyncio.wait({delivery_task}, timeout=cancel_grace)
          if done_deliv:
            _observe_cancelled_tool_task(delivery_task, f"{resolved_name}:callback")
          else:
            delivery_task.add_done_callback(
                lambda done_task, name=f"{resolved_name}:callback": (
                    _observe_cancelled_tool_task(done_task, name)
                )
            )
        return None

      final_claimed = True
      logger.warning(
          "Live tool '{}' (id={}) timed out after {:.1f}s; returning timeout "
          "FunctionResponse so Gemini can continue.",
          resolved_name,
          call_id,
          timeout_secs,
      )
      timeout_payload = {
          "error": "timeout",
          "tool": resolved_name,
          "message": (
              f"Tool '{resolved_name}' timed out after {timeout_secs:g}s. "
              "Briefly let the caller know and continue without waiting for it."
          ),
      }
      try:
        await _run_final_delivery(timeout_payload, None)
      except TimeoutError:
        logger.warning(
            "Live tool '{}' (id={}) timeout FunctionResponse delivery exceeded "
            "{:.1f}s ceiling; released in-flight tracking.",
            resolved_name,
            call_id,
            delivery_ceiling,
        )
      return None
    except asyncio.CancelledError:
      for pending_task in (task, delivery_task):
        if pending_task is not None and not pending_task.done():
          pending_task.cancel()
          try:
            await asyncio.wait({pending_task}, timeout=0.25)
          except Exception:
            pass
      _release_once()
      raise
    finally:
      if delivery_task is None or delivery_task.done():
        _release_once()

  # functools.wraps copies handler.__dict__; strip _pipecat_timeout_secs so
  # Pipecat's LLMService._resolve_tool_option never re-arms silent cancellation.
  _timed_handler.__dict__.pop("_pipecat_timeout_secs", None)
  for attr in _PIPECAT_HANDLER_ATTRS:
    if hasattr(handler, attr):
      setattr(_timed_handler, attr, getattr(handler, attr))
  setattr(_timed_handler, "_live_timeout_wrapped", True)
  setattr(_timed_handler, "_live_timeout_secs", timeout_secs if timeout_enabled else None)
  return _timed_handler

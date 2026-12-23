import array
import os
import struct
import sys
import websockets
import json
import asyncio
import re
from types import SimpleNamespace
import google.auth
from typing import Optional, List, Dict, Any
from loguru import logger
from fastapi import WebSocket
from datetime import datetime
import time

from rag_function import search_knowledge_base_schema, search_knowledge_base_handler
from diagnostic_buffer import append_diagnostic_log, current_session_id
from live_call_guards import (
    HeldAudio,
    MAX_HELD_AUDIO_DRAIN_PASSES,
    MAX_PENDING_DIRECTIVES,
    MAX_PENDING_TOOL_RESULTS,
    attach_still_coming_note,
    idle_nudge_prompt,
    is_resumption_handle_error,
    parse_go_away_seconds,
    resolve_live_idle_max_nudges,
    resolve_live_tool_timeout_secs,
    still_open_tool_calls,
    wrap_live_tool_handler,
)
from live_config import (
    DEFAULT_CONTEXT_COMPRESSION_TRIGGER_TOKENS,
    MAX_CONTEXT_COMPRESSION_TRIGGER_TOKENS,
    MIN_CONTEXT_COMPRESSION_TRIGGER_TOKENS,
    build_live_billing_labels,
    normalize_context_compression_trigger_tokens,
    normalize_live_custom_vocabulary,
    resolve_live_turn_coverage,
)
from turn_telemetry import TurnTracker
from processors.turn_telemetry import TurnBoundaryProcessor, TurnOriginMixin, ServerAudioTimingProcessor
from response_identity import ResponseIdentity
from tracing import GLOBAL_LANGSMITH_TRACER

from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair, LLMUserAggregatorParams
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.turns.user_stop.speech_timeout_user_turn_stop_strategy import SpeechTimeoutUserTurnStopStrategy
from pipecat.turns.user_start import VADUserTurnStartStrategy, TranscriptionUserTurnStartStrategy
try:
    from pipecat.services.google.gemini_live.vertex.llm import GeminiLiveVertexLLMService
except ImportError:
    from pipecat.services.google.gemini_live.llm_vertex import GeminiLiveVertexLLMService
from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService, GeminiVADParams, InputParams, GeminiModalities
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pipecat.services.google.tts import GoogleTTSService
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
import tts_script
import voice_profiles


from collections import deque
import numpy as np

import base64
from pipecat_whisker import WhiskerObserver
from pipecat.serializers.protobuf import ProtobufFrameSerializer
from pipecat.frames.frames import (
    EndTaskFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    CancelFrame,
    LLMMessagesAppendFrame,
    TextFrame,
    TTSStoppedFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
    InputTransportMessageFrame,
    StartFrame,
    EndFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    UserSpeakingFrame,
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    TranscriptionFrame,
    LLMRunFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transcriptions.language import Language
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import AdapterType, ToolsSchema
from pipecat.services.llm_service import FunctionCallParams
# from pipecat.processors.user_idle_processor import UserIdleProcessor
from system_prompt import SYSTEM_PROMPT

from google.genai.types import (
    AudioTranscriptionConfig,
    AutomaticActivityDetection,
    Blob,
    ContextWindowCompressionConfig,
    GenerationConfig,
    LiveConnectConfig,
    MediaResolution,
    Modality,
    RealtimeInputConfig,
    SessionResumptionConfig,
    SlidingWindow,
    SpeechConfig,
    VoiceConfig,
    HttpOptions,
    Content,
    Part
)

SYSTEM_INSTRUCTION = SYSTEM_PROMPT


def estimate_tokens(text: str) -> int:
    """Approximate the token cost of a string.

    Everything this system reports about prompt size is in tokens, because
    tokens are what gets billed and what fills the context window. Characters
    are an implementation detail of the encoding and mean nothing to the model.

    The estimate is script-aware on purpose. Latin text runs about 3.8
    characters per token, but Devanagari runs closer to 1.8 — a single divisor
    would understate Pragya's Hindi cards by roughly half and make the injected
    payloads look free when they are not.
    """
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    return round(non_ascii / 1.8 + (len(text) - non_ascii) / 3.8)


class CustomProtobufSerializer(ProtobufFrameSerializer):
    async def serialize(self, frame: Frame) -> bytes | None:
        if isinstance(frame, (InterruptionFrame, CancelFrame)):
            return None
        audio_bytes = getattr(frame, "audio", None)
        if isinstance(audio_bytes, (bytes, bytearray)) and (len(audio_bytes) & 1):
            even_len = len(audio_bytes) & ~1
            if even_len == 0:
                return None
            frame.audio = bytes(audio_bytes[:even_len])
        data = await super().serialize(frame)
        return data.encode("utf-8") if isinstance(data, str) else data

async def get_current_time(params: FunctionCallParams):
    await params.result_callback(
        {"time": datetime.now().strftime("%A, %B %d, %Y %I:%M %p")}
    )


# Live closes the socket with 1007 (invalid payload) or 1008 (policy) when it
# refuses what we sent at setup; those are the only closes custom media can cause.
_MEDIA_REJECTION_CLOSE_CODES = (1007, 1008)
_OUTAGE_HINTS = (
    "quota", "exhausted", "rate limit", "429", "unavailable", "deadline",
    "timeout", "timed out", "overloaded", "try again",
)
# Protocol / turn-state 1007 closes that are never caused by custom voice/avatar media.
_NON_MEDIA_PROTOCOL_HINTS = (
    "realtime_input", "activity_start", "activity_end", "unpaired",
    "client_content", "tool_response", "function_call", "function_response",
    "history_config", "blocking", "scheduling", "turn_complete",
    "session_resumption", "turn_coverage", "turncoverage",
    "custom_vocabulary", "customvocabulary",
)
_MEDIA_HINTS = {
    "avatar": ("avatar", "image"),
    "voice": ("voice", "wav", "audio", "replicated", "speech"),
}


def classify_custom_media_rejection(
    error: BaseException,
    *,
    avatar: bool,
    voice: bool,
    require_explicit_match: bool = False,
) -> set:
    """Name the custom media ("avatar", "voice") a Live connection error blames.

    Only a 1007/1008 close can blame media, and never one that reads like an
    outage (quota, overload, timeout) or a runtime protocol/turn-state error
    (e.g. unpaired realtime_input.activity_end): those must surface or reconnect
    cleanly, not be hidden by a silent swap to prebuilt media. A rejection that
    names a part blames just that part, if the session has it; one that names
    nothing blames every custom part only at setup time (when
    ``require_explicit_match`` is False).
    """
    configured = {part for part, sent in (("avatar", avatar), ("voice", voice)) if sent}
    text = str(error)
    if not configured:
        return set()
    if getattr(error, "code", None) not in _MEDIA_REJECTION_CLOSE_CODES and not re.match(r"\s*100[78]\b", text):
        return set()
    lowered = text.lower()
    if any(hint in lowered for hint in _OUTAGE_HINTS):
        return set()
    if any(hint in lowered for hint in _NON_MEDIA_PROTOCOL_HINTS):
        return set()
    named = {part for part, hints in _MEDIA_HINTS.items() if any(hint in lowered for hint in hints)}
    if named:
        return named & configured
    return set() if require_explicit_match else configured


_LABELS_REJECTION_RE = re.compile(
    r"\b(?:setup|bidigeneratecontentsetup)\.labels\b"
    r"|(?:unknown|invalid|unsupported|unrecognized|disallowed|unexpected)"
    r"\s+(?:(?:name|field|parameter|argument|key|value)\s*)?[:'\"`]?\s*\blabels?\b"
    r"|\blabels?\s+(?:parameter\b|(?:key|value)\b"
    r"|(?:is|are)\s+(?:not\s+supported|unsupported|not\s+allowed|invalid|disallowed|forbidden)\b)"
    r"|['\"`]labels['\"`]"
)


def classify_live_opt_rejection(
    error: BaseException,
    *,
    turn_coverage: bool = False,
    custom_vocabulary: bool = False,
    labels: bool = False,
) -> set[str]:
    """Return optional Live setup fields explicitly named as unsupported/invalid by ``error``."""
    detail = _rejection_detail(error).lower()
    if not detail or any(hint in detail for hint in _OUTAGE_HINTS):
        return set()
    rejected: set[str] = set()
    if turn_coverage and ("turn_coverage" in detail or "turncoverage" in detail):
        rejected.add("turn_coverage")
    if custom_vocabulary and ("custom_vocabulary" in detail or "customvocabulary" in detail):
        rejected.add("custom_vocabulary")
    if labels and _LABELS_REJECTION_RE.search(detail):
        rejected.add("labels")
    return rejected


def _rejection_detail(error: BaseException) -> str:
    """The server's own words: "Failed to parse WAV audio", not "1007 None. Failed…"."""
    details = getattr(error, "details", None)
    return details if isinstance(details, str) and details.strip() else str(error)


MAX_AVATAR_MP4_BUFFER_BYTES = 4 * 1024 * 1024
_TOP_LEVEL_MP4_BOXES = frozenset(
    {b"ftyp", b"moov", b"styp", b"sidx", b"emsg", b"prft", b"moof", b"mdat", b"free", b"skip", b"uuid"}
)
_SEGMENT_START_BOXES = frozenset({b"ftyp", b"styp", b"moof"})


def _is_valid_segment_start(buf: bytearray, offset: int) -> bool:
    n = len(buf)
    if offset + 8 > n:
        return False
    sz, btype = struct.unpack(">I4s", buf[offset : offset + 8])
    if btype not in _SEGMENT_START_BOXES or sz < 16 or sz > MAX_AVATAR_MP4_BUFFER_BYTES:
        return False
    if btype == b"moof":
        if offset + 16 <= n:
            csz, ctype = struct.unpack(">I4s", buf[offset + 8 : offset + 16])
            if ctype in (b"mfhd", b"traf") and 8 <= csz <= sz - 8:
                return True
        if offset + sz + 8 <= n:
            msz, mtype = struct.unpack(">I4s", buf[offset + sz : offset + sz + 8])
            if mtype == b"mdat" and 8 <= msz <= MAX_AVATAR_MP4_BUFFER_BYTES:
                return True
        return offset == 0 and offset + sz > n and sz <= 65536
    if btype in (b"ftyp", b"styp") and offset + 12 <= n:
        if not all(32 <= b <= 126 for b in buf[offset + 8 : offset + 12]):
            return False
    return True


def _resync_to_segment_start(buf: bytearray, search_from: int = 1) -> bool:
    n = len(buf)
    pos = max(0, search_from)
    while pos + 8 <= n:
        next_moof = buf.find(b"moof", pos + 4)
        next_ftyp = buf.find(b"ftyp", pos + 4)
        candidates = [idx - 4 for idx in (next_moof, next_ftyp) if idx != -1 and idx - 4 >= pos]
        if not candidates:
            break
        cand = min(candidates)
        if cand + 16 > n:
            if cand > 0:
                del buf[:cand]
            return False
        if _is_valid_segment_start(buf, cand):
            if cand > 0:
                del buf[:cand]
            return True
        pos = cand + 1
    buf.clear()
    return False


def extract_complete_mp4_segments(buf: bytearray) -> list[tuple[bytes, bool]]:
    """Reassemble arbitrary transport slices into complete ISO-BMFF segments.

    Vertex AI Gemini Live Avatar slices its continuous fMP4 byte stream into
    16 KiB chunks that split `moof` and `mdat` boxes mid-payload. Emitting
    only complete `ftyp + moov` (is_init=True) and `moof + mdat` (is_init=False)
    segments guarantees Chrome's MSE SourceBuffer never ingests a truncated box.
    """
    if len(buf) < 8:
        return []
    if not _is_valid_segment_start(buf, 0):
        if len(buf) < 16 and buf[4:8] in _SEGMENT_START_BOXES:
            sz = struct.unpack(">I", buf[:4])[0]
            if 16 <= sz <= MAX_AVATAR_MP4_BUFFER_BYTES:
                return []
        if not _resync_to_segment_start(buf, 1):
            return []

    pos = 0
    n = len(buf)
    boxes: list[tuple[bytes, int, int]] = []
    discard_corrupt_tail = False
    while pos + 8 <= n:
        sz, btype = struct.unpack(">I4s", buf[pos : pos + 8])
        if sz == 1:
            if pos + 16 > n:
                break
            sz = struct.unpack(">Q", buf[pos + 8 : pos + 16])[0]
        if (
            btype not in _TOP_LEVEL_MP4_BOXES
            or sz < 8
            or sz > MAX_AVATAR_MP4_BUFFER_BYTES
            or (btype == b"moof" and pos + 16 <= n and not _is_valid_segment_start(buf, pos))
        ):
            discard_corrupt_tail = True
            break
        if pos + sz > n:
            break
        boxes.append((btype, pos, pos + sz))
        pos += sz

    if not boxes:
        if discard_corrupt_tail or len(buf) > MAX_AVATAR_MP4_BUFFER_BYTES:
            _resync_to_segment_start(buf, 1)
        return []

    emitted: list[tuple[bytes, bool]] = []
    start_idx = 0

    if boxes[0][0] == b"ftyp":
        moov_idx = next((i for i, b in enumerate(boxes) if b[0] == b"moov"), None)
        if moov_idx is None:
            if discard_corrupt_tail or len(buf) > MAX_AVATAR_MP4_BUFFER_BYTES:
                _resync_to_segment_start(buf, 1)
            return []
        init_end = boxes[moov_idx][2]
        emitted.append((bytes(buf[:init_end]), True))
        start_idx = moov_idx + 1
        last_mdat_end = max(
            (b[2] for b in boxes[start_idx:] if b[0] == b"mdat"),
            default=0,
        )
        if last_mdat_end > init_end:
            emitted.append((bytes(buf[init_end:last_mdat_end]), False))
            del buf[:last_mdat_end]
        else:
            del buf[:init_end]
        if discard_corrupt_tail:
            _resync_to_segment_start(buf, 0)
        return emitted

    last_mdat_end = max((b[2] for b in boxes if b[0] == b"mdat"), default=0)
    if last_mdat_end > 0:
        emitted.append((bytes(buf[:last_mdat_end]), False))
        del buf[:last_mdat_end]
        if discard_corrupt_tail:
            _resync_to_segment_start(buf, 0)
    elif discard_corrupt_tail or len(buf) > MAX_AVATAR_MP4_BUFFER_BYTES:
        _resync_to_segment_start(buf, 1)
    return emitted



def _iter_mp4_boxes(buf: bytes, start: int = 0, end: Optional[int] = None) -> list[tuple[bytes, int, int]]:
    if end is None:
        end = len(buf)
    pos = start
    out: list[tuple[bytes, int, int]] = []
    while pos + 8 <= end:
        sz, btype = struct.unpack(">I4s", buf[pos : pos + 8])
        if sz == 1:
            if pos + 16 > end:
                break
            sz = struct.unpack(">Q", buf[pos + 8 : pos + 16])[0]
        elif sz < 8 or pos + sz > end:
            break
        out.append((btype, pos, pos + sz))
        pos += sz
    return out


def inspect_avatar_mp4_segment(seg_bytes: bytes) -> dict[str, Any]:
    """Extract media decode timestamp (tfdt) and active-speech flag from an fMP4 segment.

    Vertex AI Gemini 3.8 Live Avatar streams 24 fps H.264 (track 1, 12288 Hz timescale)
    and 24 kHz CBR AAC (track 2, 24000 Hz timescale) continuously—including before the
    first turn and after ``turn_complete``. During active TTS speech (and the ~300 ms
    natural mouth-closure decay at the end of a phrase), track 2 ``mdat`` payloads encode
    non-zero waveform samples whose ``zlib``-compressed size is 250–600 bytes. The exact
    frame where TTS audio ends, track 2 switches to a constant CBR silence filler frame
    (``01402280a37ff885...``, ``zlib`` size <= 100 bytes), while track 1 continues for
    ~1.5–1.8 s with unconditioned phantom lip movement before settling into idle rest.
    """
    import zlib

    boxes = _iter_mp4_boxes(seg_bytes)
    saw_moof = False
    video_tfdt: Optional[float] = None
    audio_tfdt: Optional[float] = None
    has_audio: Optional[bool] = None

    for i, (btype, s, e) in enumerate(boxes):
        if btype != b"moof":
            continue
        saw_moof = True
        track_id: Optional[int] = None
        tfdt_val: Optional[int] = None
        for ctype, cs, ce in _iter_mp4_boxes(seg_bytes, s + 8, e):
            if ctype != b"traf":
                continue
            for ttype, ts, te in _iter_mp4_boxes(seg_bytes, cs + 8, ce):
                if ttype == b"tfhd" and ts + 16 <= te:
                    track_id = struct.unpack(">I", seg_bytes[ts + 12 : ts + 16])[0]
                elif ttype == b"tfdt" and ts + 16 <= te:
                    ver = seg_bytes[ts + 8]
                    if ver == 1 and ts + 20 <= te:
                        tfdt_val = struct.unpack(">Q", seg_bytes[ts + 12 : ts + 20])[0]
                    else:
                        tfdt_val = struct.unpack(">I", seg_bytes[ts + 12 : ts + 16])[0]
        if track_id == 1 and tfdt_val is not None:
            video_tfdt = round(tfdt_val / 12288.0, 4)
        elif track_id == 2:
            if tfdt_val is not None:
                audio_tfdt = round(tfdt_val / 24000.0, 4)
            if i + 1 < len(boxes) and boxes[i + 1][0] == b"mdat":
                ms, me = boxes[i + 1][1], boxes[i + 1][2]
                aac_payload = seg_bytes[ms + 8 : me]
                if len(aac_payload) >= 64:
                    frame_active = len(zlib.compress(aac_payload, level=1)) > 120
                else:
                    frame_active = any(b != 0 for b in aac_payload)
                has_audio = bool(has_audio or frame_active)

    return {
        "is_iso": saw_moof,
        "has_audio": has_audio,
        "tfdt": video_tfdt if video_tfdt is not None else audio_tfdt,
    }


class GeminiSessionLoggerMixin(TurnOriginMixin):
    """Mixin to add session ID logging, token usage tracking, and repeat-on-filler."""

    _live_telemetry = True

    @property
    def response_identity(self):
        if not hasattr(self, "_response_identity"):
            self._response_identity = ResponseIdentity(current_session_id())
        return self._response_identity

    def _is_server_turn_open(self) -> bool:
        return bool(
            getattr(self, "_mixin_bot_responding", False)
            or getattr(self, "_bot_is_responding", False)
            or getattr(self, "_bot_turn_text_buffer", "").strip()
        )

    def clear_pending_filler_after_ignored_turn(self) -> None:
        """Disarm RepeatOnFiller when an interrupting sound was classified as background noise."""
        self._repeat_on_filler_pending = False
        self._post_interruption_buffer = ""
        self._suppress_delayed_server_interrupted = False

    async def _flush_user_transcription_buffer(self) -> None:
        """Flush buffered user speech transcript ahead of interruptions or turn end."""
        timeout_task = getattr(self, "_transcription_timeout_task", None)
        if timeout_task is not None:
            self._transcription_timeout_task = None
            if not timeout_task.done() and timeout_task is not asyncio.current_task():
                cancel_task = getattr(self, "cancel_task", None)
                if callable(cancel_task):
                    try:
                        await cancel_task(timeout_task)
                    except Exception:
                        timeout_task.cancel()
                else:
                    timeout_task.cancel()
        buffered = getattr(self, "_user_transcription_buffer", "")
        if buffered:
            self._user_transcription_buffer = ""
            await self._push_user_transcription(buffered)

    async def broadcast_interruption(self, *args, **kwargs):
        # If local Silero VAD already interrupted Turn 1 before ActivityStart reached
        # Gemini (e.g. LiveBackgroundSpeechGate held audio while classifying), Gemini
        # emits a delayed server_content.interrupted once ActivityStart arrives.
        # Swallow that echo and clear _awaiting_interrupted_turn_complete (Gemini has
        # now aborted Turn 1 on the server, even when turn_complete is omitted or deferred
        # as IN_PROGRESS on extended-thinking models) so Turn 2 is never muted.
        if getattr(self, "_suppress_delayed_server_interrupted", False):
            self._suppress_delayed_server_interrupted = False
            self._awaiting_interrupted_turn_complete = False
            if hasattr(super(), "_handle_interruption"):
                await super()._handle_interruption()
            return
        await self._flush_user_transcription_buffer()
        # Pipecat calls this on Gemini's own barge-in (server_content.interrupted),
        # WITHOUT running our process_frame(InterruptionFrame) or _handle_interruption().
        # Gemini then sends turn_complete a few ms later, so record the interruption
        # and clear Pipecat's _bot_is_responding via _handle_interruption() now.
        if self._is_server_turn_open():
            self._awaiting_interrupted_turn_complete = True
        await self._record_bot_interruption()
        if hasattr(super(), "_handle_interruption"):
            await super()._handle_interruption()
        await super().broadcast_interruption(*args, **kwargs)

    def _defer_turn_complete_until_idle(self, message):
        sc = getattr(message, "server_content", None)
        if (
            getattr(sc, "interrupted", False)
            or getattr(self, "_awaiting_interrupted_turn_complete", False)
            or not self._is_server_turn_open()
        ):
            # An aborted turn's IN_PROGRESS turn_complete is moot; holding it open
            # would close Turn 2 prematurely when interaction_status later hits IDLE.
            self._awaiting_interrupted_turn_complete = False
            return
        super()._defer_turn_complete_until_idle(message)

    def _begin_output(self):
        """Mark our response as active and bind it to its input turn.

        Uses ``_mixin_bot_responding``, never Pipecat's private
        ``_bot_is_responding``: writing that one before ``super()`` suppressed
        TTSStartedFrame/TTSStoppedFrame/LLMFullResponseEndFrame on every turn.
        """
        if not getattr(self, "_mixin_bot_responding", False):
            self._mixin_bot_responding = True
            self._response_started_at = time.monotonic()
        user_idle = getattr(self, "user_idle_processor", None)
        if user_idle is not None:
            user_idle._bot_speaking = True
            user_idle.last_activity = time.monotonic()
        if getattr(self, "_live_output_turn", None) is None:
            self._live_output_turn = getattr(self, "_last_input_turn", None)
        self.response_identity.begin()

    async def _begin_avatar_output(self):
        """A Live Avatar turn carries only video/mp4: give it what audio turns get."""
        self._begin_output()
        await self.stop_ttfb_metrics()
        origin = getattr(self, "_live_output_turn", None)
        if origin is not None and hasattr(origin, "audio"):
            origin.audio()
        if not getattr(self, "_avatar_speaking", False):
            self._avatar_speaking = True
            self._bot_playback_active = True
            if getattr(self, "_playback_started_at", None) is None:
                self._playback_started_at = time.monotonic()
            await self.push_frame(BotStartedSpeakingFrame(), FrameDirection.UPSTREAM)

    async def _end_avatar_output(self):
        self._avatar_last_has_audio = False
        self._avatar_silent_tail_count = 0
        user_idle = getattr(self, "user_idle_processor", None)
        if user_idle is not None:
            user_idle._bot_speaking = False
            user_idle.last_activity = time.monotonic()
        if getattr(self, "_avatar_speaking", False):
            self._avatar_speaking = False
            self._bot_playback_active = False
            self._playback_started_at = None
            await self.push_frame(BotStoppedSpeakingFrame(), FrameDirection.UPSTREAM)

    # Guard against Gemini Live voice-clone trailing 0x0000 digital silence without <eos>/turnComplete:
    # once audible PCM has played in the active turn, >2.5s of consecutive zero/near-zero PCM audio
    # suppresses the silent tail and closes the local turn cleanly so downstream audio, gates, and
    # deferred cards never hang for 60+ seconds.
    LIVE_TRAILING_SILENCE_MAX_SECS = float(os.getenv("LIVE_TRAILING_SILENCE_MAX_SECS", "2.5"))
    LIVE_SILENT_PCM_PEAK_THRESHOLD = 2

    @classmethod
    def _is_silent_pcm_chunk(cls, audio: bytes) -> bool:
        if not audio or not any(audio):
            return True
        even_len = len(audio) & ~1
        if even_len == 0:
            return True
        samples = array.array("h")
        samples.frombytes(audio[:even_len])
        if sys.byteorder != "little":
            samples.byteswap()
        return max(abs(min(samples)), abs(max(samples))) <= cls.LIVE_SILENT_PCM_PEAK_THRESHOLD

    def _reset_trailing_silence_watchdog(self, *, clear_closed_turn: bool = True):
        self._turn_had_audible_pcm = False
        self._trailing_silent_pcm_bytes = 0
        self._suppressing_trailing_silence = False
        if clear_closed_turn:
            self._watchdog_closed_current_turn = False

    async def _handle_msg_model_turn(self, message):
        interrupted_turn = bool(getattr(self, "_awaiting_interrupted_turn_complete", False))
        if getattr(self, "_avatar_enabled", False):
            sc = getattr(message, "server_content", None)
            mt = getattr(sc, "model_turn", None) if sc else None
            parts = getattr(mt, "parts", None) or []
            has_non_video = False
            saw_active_video_speech = False
            saw_silent_video_after_speech = False
            if not hasattr(self, "_avatar_mp4_buffer"):
                self._avatar_mp4_buffer = bytearray()
            for part in parts:
                inl = getattr(part, "inline_data", None)
                mime = getattr(inl, "mime_type", "") if inl else ""
                if inl and mime.startswith("video/mp4") and getattr(inl, "data", None):
                    self._avatar_mp4_buffer.extend(inl.data)
                    for seg_bytes, is_init in extract_complete_mp4_segments(self._avatar_mp4_buffer):
                        b64_str = base64.b64encode(seg_bytes).decode("ascii")
                        is_decay_or_interrupted = bool(
                            interrupted_turn or getattr(self, "_avatar_post_turn_decay", False)
                        )
                        if is_init:
                            self._avatar_init_segment = b64_str
                            seg_has_audio = False
                            seg_tfdt: Optional[float] = 0.0
                            self._avatar_last_has_audio = False
                            self._avatar_silent_tail_count = 0
                        else:
                            seg_info = inspect_avatar_mp4_segment(seg_bytes)
                            seg_tfdt = seg_info["tfdt"]
                            if not seg_info["is_iso"]:
                                seg_has_audio = True
                            elif seg_info["has_audio"] is None:
                                seg_has_audio = getattr(self, "_avatar_last_has_audio", False)
                            else:
                                seg_has_audio = bool(seg_info["has_audio"])
                                if not interrupted_turn:
                                    self._avatar_last_has_audio = seg_has_audio
                            if seg_has_audio:
                                self._avatar_silent_tail_count = 0
                                if not is_decay_or_interrupted:
                                    saw_active_video_speech = True
                            else:
                                self._avatar_post_turn_decay = False
                                if getattr(self, "_avatar_speaking", False):
                                    self._avatar_silent_tail_count = getattr(self, "_avatar_silent_tail_count", 0) + 1
                                    if self._avatar_silent_tail_count >= 2:
                                        saw_silent_video_after_speech = True
                        seq = getattr(self, "_avatar_seq", 0) + 1
                        self._avatar_seq = seq
                        msg_data: Dict[str, Any] = {
                            "type": "avatar_video",
                            "data": b64_str,
                            "is_init": is_init,
                            "seq": seq,
                            "has_audio": seg_has_audio,
                        }
                        if not is_init and is_decay_or_interrupted:
                            msg_data["post_turn_decay"] = True
                        if seg_tfdt is not None:
                            msg_data["tfdt"] = seg_tfdt
                        await self.push_frame(OutputTransportMessageUrgentFrame(message={
                            "label": "rtvi-ai",
                            "type": "server-message",
                            "data": msg_data,
                        }))
                    # Clear video/mp4 inline_data so stock Pipecat doesn't log 'Unrecognized server_content format video/mp4'
                    part.inline_data = None
                elif getattr(part, "text", None) or (inl and mime.startswith("audio/pcm")):
                    has_non_video = True
            if saw_active_video_speech:
                await self._begin_avatar_output()
            elif saw_silent_video_after_speech:
                await self._end_avatar_output()
            if interrupted_turn or not has_non_video:
                return
        elif interrupted_turn:
            return

        if not getattr(self, "_avatar_enabled", False):
            sc = getattr(message, "server_content", None)
            mt = getattr(sc, "model_turn", None) if sc else None
            parts = getattr(mt, "parts", None) or []
            if parts:
                has_text_part = any(
                    bool(getattr(p, "text", None)) and not getattr(p, "thought", False)
                    for p in parts
                )
                pcm_chunks = [
                    getattr(getattr(p, "inline_data", None), "data", None)
                    for p in parts
                    if getattr(p, "inline_data", None)
                    and (getattr(p.inline_data, "mime_type", "") or "").startswith("audio/pcm")
                    and getattr(p.inline_data, "data", None)
                ]
                audio_bytes = b"".join(pcm_chunks) if pcm_chunks else None
                if has_text_part:
                    self._suppressing_trailing_silence = False
                    self._watchdog_closed_current_turn = False
                    self._trailing_silent_pcm_bytes = 0
                if audio_bytes:
                    is_silent = getattr(self, "_is_silent_pcm_chunk", lambda b: not any(b))(audio_bytes)
                    if is_silent:
                        if getattr(self, "_suppressing_trailing_silence", False) and not has_text_part:
                            return
                        if getattr(self, "_turn_had_audible_pcm", False):
                            self._trailing_silent_pcm_bytes = getattr(self, "_trailing_silent_pcm_bytes", 0) + len(audio_bytes)
                            sr = getattr(self, "_sample_rate", None) or 24000
                            silent_secs = self._trailing_silent_pcm_bytes / float(sr * 2)
                            max_secs = getattr(self, "LIVE_TRAILING_SILENCE_MAX_SECS", 2.5)
                            if max_secs > 0 and silent_secs >= max_secs and not getattr(sc, "turn_complete", False):
                                logger.warning(
                                    f"[LiveWatchdog] Detected {silent_secs:.2f}s of trailing 0x0000 digital silence "
                                    "after speech without turn_complete; suppressing silent tail and closing turn."
                                )
                                if "append_diagnostic_log" in globals():
                                    append_diagnostic_log(
                                        "🛡️ Silence Watchdog",
                                        f"Closed stuck Live turn after {silent_secs:.2f}s of trailing 0x0000 PCM silence",
                                    )
                                self._trailing_silent_pcm_bytes = 0
                                self._turn_had_audible_pcm = False
                                if not has_text_part:
                                    from types import SimpleNamespace as _SNS
                                    synthetic_tc = _SNS(
                                        server_content=_SNS(turn_complete=True, grounding_metadata=None),
                                        usage_metadata=None,
                                    )
                                    await self._handle_msg_turn_complete(synthetic_tc)
                                    self._suppressing_trailing_silence = True
                                    self._watchdog_closed_current_turn = True
                                    return
                                self._suppressing_trailing_silence = True
                    else:
                        self._suppressing_trailing_silence = False
                        self._watchdog_closed_current_turn = False
                        self._turn_had_audible_pcm = True
                        self._trailing_silent_pcm_bytes = 0

        self._begin_output()
        await super()._handle_msg_model_turn(message)

    async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
        urgent_cls = globals().get("OutputTransportMessageUrgentFrame", OutputTransportMessageFrame)
        if isinstance(frame, (OutputTransportMessageFrame, urgent_cls)) and isinstance(frame.message, dict):
            data = frame.message.get("data", {})
            if data.get("type") == "transcription" and data.get("participant", "").lower() != "user":
                data = {**data, "response_id": self.response_identity.begin()}
            elif data.get("type") == "metrics":
                payload = data.get("payload", {})
                response_id = self.response_identity.current
                if payload.get("type") == "usage":
                    response_id = self.response_identity.completed or response_id
                data = {**data, "payload": self.response_identity.stamp(payload, response_id=response_id)}
            frame.message = {**frame.message, "data": data}
        await super().push_frame(frame, direction)

    # ── Repeat-on-filler: intercept at API level ──────────────────────

    def _anchor_ttft_at_speech_end(self):
        """Local VAD saw the user stop: that is when the user starts waiting."""
        if getattr(self, "_ttft_reported_for_response", False):
            return
        now = time.monotonic()
        self._my_ttfb_start = now
        self._ttft_anchored_to_speech_end = True
        self._last_user_speech_activity_at = now

    async def start_ttfb_metrics(self, **kwargs):
        # Pipecat calls this when the aggregator closes the user turn. Without
        # local VAD that is SpeechTimeoutUserTurnStopStrategy, ~600 ms after the
        # transcript, often after the bot already started talking. Never let it
        # restart a speech-end anchor, and never arm it mid-response.
        anchored = getattr(self, "_ttft_anchored_to_speech_end", False) and getattr(self, "_my_ttfb_start", None)
        already_reported = getattr(self, "_ttft_reported_for_response", False)
        if not anchored and not already_reported and not getattr(self, "_mixin_bot_responding", False):
            self._my_ttfb_start = time.monotonic()
            self._ttft_anchored_to_speech_end = False
        await super().start_ttfb_metrics(**kwargs)

    async def stop_all_metrics(self) -> None:
        """Cancels pending TTFB on interruption without reporting bogus latency.

        Pipecat's FrameProcessor.process_frame(InterruptionFrame) and
        _disconnect() call stop_all_metrics(), whose default invokes
        stop_ttfb_metrics(). Without this override, LLMUserAggregator's
        InterruptionFrame (~2ms after VADStart or VADStop) emits a fake
        0.002s llm_latency and locks out the real TTFT. Calling
        cancel_ttfb_metrics() directly avoids any async race with incoming
        model_turn frames while keeping _my_ttfb_start intact.
        """
        await self.cancel_ttfb_metrics()
        await self.stop_processing_metrics()
        await self.stop_text_aggregation_metrics()

    async def stop_ttfb_metrics(self, **kwargs):
        await super().stop_ttfb_metrics(**kwargs)
        await self._report_ttft()

    async def _report_ttft(self):
        """Emit one llm_latency per response; falls back to last speech activity if server VAD beat local VAD."""
        if getattr(self, "_ttft_reported_for_response", False):
            return
        start = getattr(self, "_my_ttfb_start", None) or getattr(self, "_last_user_speech_activity_at", None)
        if not start:
            return
        self._my_ttfb_start = None
        self._ttft_anchored_to_speech_end = False
        self._last_user_speech_activity_at = None
        self._ttft_reported_for_response = True
        self._current_turn_ttft = time.monotonic() - start
        logger.info(f"Custom TTFT calculation: {self._current_turn_ttft}s")
        ttfb_ms = self._current_turn_ttft * 1000.0
        append_diagnostic_log("⚡ Gemini Live TTFB", f"Bot turnaround inside {round(ttfb_ms, 1)} ms", ttfb_ms=ttfb_ms)
        await self.push_frame(OutputTransportMessageFrame(message={
            "label": "rtvi-ai",
            "type": "server-message",
            "data": {
                'type': 'metrics',
                'payload': {'type': 'llm_latency', 'value': self._current_turn_ttft}
            }
        }))

    async def _record_bot_interruption(self):
        """Record a barge-in once, whichever VAD (local Silero or Gemini) saw it.

        Idempotent: the first caller clears the responding state and releases
        ``_live_output_turn``, so a follow-up InterruptionFrame is a no-op.
        """
        self.__dict__.update(_turn_had_audible_pcm=False, _trailing_silent_pcm_bytes=0, _suppressing_trailing_silence=False, _watchdog_closed_current_turn=False)
        was_responding = bool(
            getattr(self, "_mixin_bot_responding", False)
            or getattr(self, "_bot_turn_text_buffer", "").strip()
        )
        was_playing_tail = bool(getattr(self, "_bot_playback_active", False))
        self._mixin_bot_responding = False
        self._bot_playback_active = False
        self._ttft_reported_for_response = False
        origin = getattr(self, "_live_output_turn", None)
        if origin is not None and was_responding:
            origin.finish("interrupted")
        if was_responding:
            self._live_output_turn = None
        await self._end_avatar_output()
        if not was_responding and not was_playing_tail:
            return
        if getattr(self, "_avatar_enabled", False):
            try:
                await self.push_frame(OutputTransportMessageUrgentFrame(message={
                    "label": "rtvi-ai",
                    "type": "server-message",
                    "data": {"type": "avatar_interrupted"}
                }))
            except Exception:
                pass
        if was_responding:
            self._repeat_on_filler_pending = True
            logger.info("[RepeatOnFiller] Interruption detected. Watching for filler.")

            interrupted_text = getattr(self, "_bot_turn_text_buffer", "").strip()
            if interrupted_text:
                append_diagnostic_log("🤖 Bot Response (Interrupted)", f'"{interrupted_text}..."')
                if not hasattr(self, "_dialogue_history"):
                    self._dialogue_history = []
                self._dialogue_history.append({
                    "role": "Assistant",
                    "text": f"{interrupted_text} [interrupted]",
                    "timestamp": time.time()
                })
                logger.bind(private=True).info("🤖 [Transcript Assistant (Interrupted Turn {})]: {}", len(self._dialogue_history), interrupted_text)
            self._bot_turn_text_buffer = ""

        metric_payload: Dict[str, Any] = {'type': 'interruption', 'count': 1}
        started = getattr(self, "_response_started_at", None) or getattr(self, "_playback_started_at", None)
        self._response_started_at = None
        self._playback_started_at = None
        if started:
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
            metric_payload['elapsed_ms'] = elapsed_ms
            append_diagnostic_log("⚡ Interruption", f"Bot interrupted {elapsed_ms} ms into its reply")
        # Must be UrgentFrame (SystemFrame) so a trailing InterruptionFrame never wipes it
        # from Pipecat 1.16's output transport queue before the browser flushes WebAudio.
        await self.push_frame(OutputTransportMessageUrgentFrame(message={
            "label": "rtvi-ai",
            "type": "server-message",
            "data": {'type': 'metrics', 'payload': metric_payload}
        }))
        await self._end_avatar_output()

    # Max wall-clock time a tool lock may suppress interruptions before self-healing.
    # Guards against a handler that raises before emitting FunctionCallResultFrame,
    # which would otherwise leave the bot permanently uninterruptible.
    TOOL_LOCK_MAX_HOLD_SECS = 8.0

    def _lock_tools(self, reason: str):
        self._active_tools_in_flight = getattr(self, '_active_tools_in_flight', 0) + 1
        self._frame_locked_tools = True
        self._tool_lock_started_at = time.monotonic()
        logger.info(f"[AntiCancel] Locked _active_tools_in_flight={self._active_tools_in_flight} at T=0ms on {reason}")

    def _release_tools(self, reason: str):
        self._active_tools_in_flight = max(0, getattr(self, '_active_tools_in_flight', 1) - 1)
        self._frame_locked_tools = False
        self._tool_lock_started_at = None
        logger.info(f"[AntiCancel] Released _active_tools_in_flight={self._active_tools_in_flight} on {reason}")

    def _tools_in_flight(self) -> bool:
        """True while a tool call is genuinely executing. Self-heals a stuck lock."""
        if getattr(self, '_active_tools_in_flight', 0) <= 0:
            return False
        started = getattr(self, '_tool_lock_started_at', None)
        if started and (time.monotonic() - started) > self.TOOL_LOCK_MAX_HOLD_SECS:
            logger.warning(
                f"[AntiCancel] Tool lock held >{self.TOOL_LOCK_MAX_HOLD_SECS}s without a result frame. "
                "Force-releasing so the user can interrupt again."
            )
            self._active_tools_in_flight = 0
            self._frame_locked_tools = False
            self._tool_lock_started_at = None
            return False
        return True

    async def _run_function_call(self, tool_call):
        locked_by_method = False
        if not getattr(self, '_frame_locked_tools', False):
            self._active_tools_in_flight = getattr(self, '_active_tools_in_flight', 0) + 1
            self._tool_lock_started_at = time.monotonic()
            locked_by_method = True
        try:
            return await super()._run_function_call(tool_call)
        finally:
            if locked_by_method:
                self._active_tools_in_flight = max(0, getattr(self, '_active_tools_in_flight', 1) - 1)
                if self._active_tools_in_flight == 0:
                    self._tool_lock_started_at = None

    async def _cancel_function_call(self, function_name: str | None):
        """Block Pipecat from cancelling an in-flight tool on user interruption."""
        if getattr(self, '_active_tools_in_flight', 0) > 0:
            logger.info(
                f"[AntiCancel] Refusing to cancel in-flight function call '{function_name}' "
                "on user audio interruption. Tool will run to completion."
            )
        return

    async def process_frame(self, frame, direction):
        """Guarantee memory tool calls complete despite user audio interruptions."""
        frame_type_name = type(frame).__name__
        if frame_type_name in ("FunctionCallInProgressFrame", "FunctionCallsStartedFrame", "FunctionCallFromLLM"):
            if not getattr(self, '_frame_locked_tools', False):
                self._lock_tools(f"frame {frame_type_name}")
        elif frame_type_name == "FunctionCallResultFrame":
            res_str = str(getattr(frame, 'result', getattr(frame, 'content', '')))
            if len(res_str) > 150:
                append_diagnostic_log("Tool Output", f"Result -> Model: {res_str[:150]}...")
            else:
                append_diagnostic_log("Tool Output", f"Result -> Model:\n{res_str}")
            if getattr(self, '_frame_locked_tools', False):
                self._release_tools(f"frame {frame_type_name}")
        elif frame_type_name == "FunctionCallCancelFrame":
            # A cancel slipped through (e.g. LLM-driven async tool cancellation).
            # Drop the frame so downstream never sees the tool as dead, but always
            # release the lock so interruptions work again on the next turn.
            cancel_id = getattr(frame, "tool_call_id", None)
            if cancel_id:
                in_flight_map = getattr(self, "_in_flight_tool_calls", None)
                if isinstance(in_flight_map, dict):
                    in_flight_map.pop(cancel_id, None)
            in_flight = self._tools_in_flight()
            if getattr(self, '_frame_locked_tools', False):
                self._release_tools(f"frame {frame_type_name}")
            if in_flight:
                logger.info("[AntiCancel] Suppressed FunctionCallCancelFrame for an in-flight tool call.")
                return

        # NOTE: CancelFrame is deliberately NOT suppressed. It is the pipeline
        # shutdown signal (client disconnect / task cancel); swallowing it leaks
        # the Cloud Run session forever.
        if isinstance(frame, (InterruptionFrame, VADUserStartedSpeakingFrame, UserStartedSpeakingFrame)):
            if self._tools_in_flight():
                logger.info(
                    f"[AntiCancel] Suppressing interruption ({frame_type_name}) during active tool call "
                    f"({self._active_tools_in_flight} in flight)."
                )
                return

        if isinstance(frame, BotStartedSpeakingFrame):
            self._bot_playback_active = True
            if getattr(self, "_playback_started_at", None) is None:
                self._playback_started_at = time.monotonic()
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._bot_playback_active = False
            self._playback_started_at = None

        if isinstance(frame, InterruptionFrame):
            if self._is_server_turn_open():
                self._awaiting_interrupted_turn_complete = True
                if getattr(self, "_vad_disabled", False) and not getattr(self, "_activity_start_sent_for_turn", False):
                    self._suppress_delayed_server_interrupted = True
            await self._record_bot_interruption()
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            self.__dict__.update(_turn_had_audible_pcm=False, _trailing_silent_pcm_bytes=0, _suppressing_trailing_silence=False, _watchdog_closed_current_turn=False)
            if getattr(self, "_awaiting_interrupted_turn_complete", False) and getattr(self, "_vad_disabled", False):
                # Turn 1 was interrupted locally before ActivityStart reached Gemini and
                # has not sent turn_complete yet. Keep muting in-flight Turn-1 chunks until
                # Turn 1's turn_complete arrives, and suppress Gemini's delayed interrupted echo.
                self._suppress_delayed_server_interrupted = True
            else:
                self._awaiting_interrupted_turn_complete = False
            self._avatar_post_turn_decay = False
            self._user_is_speaking = True
            self._activity_end_sent_for_turn = False
            if not getattr(self, "_mixin_bot_responding", False):
                self._my_ttfb_start = None
                self._ttft_anchored_to_speech_end = False
                self._ttft_reported_for_response = False
                self._last_user_speech_activity_at = time.monotonic()
            if getattr(self, "_vad_disabled", False):
                session = getattr(self, "_session", None)
                if (
                    not getattr(self, "_activity_start_sent_for_turn", False)
                    or session is None
                    or getattr(self, "_activity_window_open_session", None) is not session
                ):
                    await self._handle_user_started_speaking(frame)
        elif isinstance(frame, UserStartedSpeakingFrame):
            self.__dict__.update(_turn_had_audible_pcm=False, _trailing_silent_pcm_bytes=0, _suppressing_trailing_silence=False, _watchdog_closed_current_turn=False)
            if not getattr(self, "_suppress_delayed_server_interrupted", False):
                self._awaiting_interrupted_turn_complete = False
            self._avatar_post_turn_decay = False
            self._activity_end_sent_for_turn = False
            if not getattr(self, "_mixin_bot_responding", False):
                self._my_ttfb_start = None
                self._ttft_anchored_to_speech_end = False
                self._ttft_reported_for_response = False
                self._last_user_speech_activity_at = time.monotonic()
        elif isinstance(frame, UserSpeakingFrame):
            if not getattr(self, "_mixin_bot_responding", False):
                self._last_user_speech_activity_at = time.monotonic()
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._avatar_post_turn_decay = False
            self._user_is_speaking = False
            self._activity_start_sent_for_turn = False
            if not getattr(self, "_mixin_bot_responding", False):
                self._anchor_ttft_at_speech_end()
            if getattr(self, "_vad_disabled", False) and not getattr(self, "_activity_end_sent_for_turn", False):
                await self._handle_user_stopped_speaking(frame)
                self._activity_end_sent_for_turn = True

        await super().process_frame(frame, direction)

    async def _handle_user_started_speaking(self, frame):
        self._user_is_speaking = True
        if getattr(self, "_vad_disabled", False):
            pre_session = getattr(self, "_session", None)
            ready = bool(getattr(self, "_ready_for_realtime_input", False))
            if pre_session is not None and getattr(self, "_activity_window_open_session", None) is pre_session:
                return
            if pre_session is None or not ready:
                # Socket is not ready for realtime input yet (e.g. pre-connect speech or
                # mid-reconnect): do not mark an activity window open so a subsequent stop
                # cannot send an unpaired realtime_input.activity_end (WS 1007).
                self._activity_start_sent_for_turn = False
                return
            self._activity_start_sent_for_turn = True
            await super()._handle_user_started_speaking(frame)
            if (
                getattr(self, "_session", None) is pre_session
                and bool(getattr(self, "_ready_for_realtime_input", False))
            ):
                self._activity_window_open_session = pre_session
            return
        await super()._handle_user_started_speaking(frame)

    async def _handle_user_stopped_speaking(self, frame):
        self._user_is_speaking = False
        self._activity_start_sent_for_turn = False
        if getattr(self, "_vad_disabled", False):
            if getattr(self, "_activity_end_sent_for_turn", False) and isinstance(frame, UserStoppedSpeakingFrame):
                self._activity_end_sent_for_turn = False
                return
            session = getattr(self, "_session", None)
            if session is None or getattr(self, "_activity_window_open_session", None) is not session:
                # Never emit an unpaired realtime_input.activity_end when activity_start
                # was not sent on this active WebSocket session (Gemini Live closes with 1007).
                self._activity_window_open_session = None
                if hasattr(self, "_user_audio_preroll_buffer"):
                    self._user_audio_preroll_buffer = bytearray()
                logger.debug(
                    "[LiveVAD] Skipping unpaired activity_end (no active activity_start on current session)."
                )
                return
            self._activity_window_open_session = None
            self._activity_end_sent_for_turn = True
        await super()._handle_user_stopped_speaking(frame)

    async def _send_user_audio(self, frame):
        if (
            getattr(self, "_vad_disabled", False)
            and getattr(self, "_user_is_speaking", False)
            and getattr(self, "_session", None) is not None
            and getattr(self, "_activity_window_open_session", None) is not getattr(self, "_session", None)
        ):
            # Speech started before this WebSocket session opened an activity window;
            # skip sending raw PCM outside an activity_start..activity_end window.
            return
        if not getattr(self, "_vad_disabled", False):
            reconnecting = bool(getattr(self, "_is_reconnecting_session", False))
            awaiting_ready = bool(getattr(self, "_awaiting_session_ready", False))
            draining = bool(getattr(self, "_draining_held_audio", False))
            not_ready = (
                getattr(self, "_session", None) is None
                or not getattr(self, "_ready_for_realtime_input", False)
            )
            should_hold = (
                bool(getattr(self, "_has_connected_once", False))
                and not getattr(self, "_audio_input_paused", False)
                and not getattr(getattr(self, "start_trigger", None), "_mic_gated", False)
                and (
                    draining
                    or reconnecting
                    or (awaiting_ready and not_ready and not getattr(self, "_disconnecting", False))
                )
            )
            if should_hold:
                held = getattr(self, "_held_audio", None)
                if held is None:
                    held = HeldAudio()
                    self._held_audio = held
                held.put(
                    getattr(frame, "audio", b""),
                    int(getattr(frame, "sample_rate", 0) or 0),
                    int(getattr(frame, "num_channels", 1) or 1),
                )
                return
        await super()._send_user_audio(frame)

    async def _create_single_response(self, messages_list):
        self.__dict__.update(_turn_had_audible_pcm=False, _trailing_silent_pcm_bytes=0, _suppressing_trailing_silence=False, _watchdog_closed_current_turn=False)
        self._awaiting_interrupted_turn_complete = False
        self._avatar_post_turn_decay = False
        self._ttft_reported_for_response = False
        self._ttft_anchored_to_speech_end = False
        self._my_ttfb_start = time.monotonic()
        await super()._create_single_response(messages_list)

    async def _push_user_transcription(self, sentence: str, result=None):
        """Emit consolidated complete sentences for user speech."""
        await super()._push_user_transcription(sentence, result=result)
        clean_sentence = sentence.strip()
        if clean_sentence:
            append_diagnostic_log("💬 User Speech", f'"{clean_sentence}"')
            GLOBAL_LANGSMITH_TRACER.record_user_turn(clean_sentence)
            if not hasattr(self, '_dialogue_history'):
                self._dialogue_history = []
            if not self._dialogue_history or self._dialogue_history[-1].get("text") != clean_sentence or self._dialogue_history[-1].get("role") != "User":
                self._dialogue_history.append({
                    "role": "User",
                    "text": clean_sentence,
                    "timestamp": time.time()
                })
                logger.bind(private=True).debug("💬 [Transcript User (Turn {})]: {}", len(self._dialogue_history), clean_sentence)
            tx_payload = {
                'type': 'transcription',
                'participant': 'User',
                'text': clean_sentence,
            }
            emo_obs = getattr(self, "_emotion_observer", None)
            utt_id = int(
                getattr(
                    emo_obs,
                    "transcript_utterance_id",
                    getattr(emo_obs, "current_utterance_id", 0),
                )
                or 0
            )
            if utt_id > 0:
                tx_payload['utterance_id'] = utt_id
            await self.push_frame(OutputTransportMessageFrame(message={
                "label": "rtvi-ai",
                "type": "server-message",
                "data": tx_payload,
            }))

            # Optional transcript telemetry. Pragya inherits the no-op hook;
            # Gemini's switch_phase tool owns her phase and collected fields.
            architecture = getattr(self, "persona_architecture", None)
            if architecture is not None:
                try:
                    await architecture.on_user_transcript(
                        clean_sentence, getattr(self, "persona_broadcast", None)
                    )
                except Exception as exc:  # pragma: no cover - defensive
                    logger.warning(f"[Persona] on_user_transcript failed: {exc}")

    async def _handle_msg_input_transcription(self, message):
        """Override to detect ≤2-word fillers after an interruption and auto-repeat."""
        sc = getattr(message, "server_content", None)
        it = getattr(sc, "input_transcription", None) if sc else None
        if it and getattr(it, "text", None):
            self.__dict__.update(_turn_had_audible_pcm=False, _trailing_silent_pcm_bytes=0, _suppressing_trailing_silence=False, _watchdog_closed_current_turn=False)
            if not getattr(self, "_suppress_delayed_server_interrupted", False):
                self._awaiting_interrupted_turn_complete = False
            self._avatar_post_turn_decay = False
            self._last_user_speech_activity_at = time.monotonic()
        if getattr(getattr(self, "persona_architecture", None), "model_controls_conversation", False):
            # Short speech can be consent or a real answer ("आप बताइए").
            # Let Gemini interpret it, without a regex/word-count repeat rule.
            self._repeat_on_filler_pending = False
            self._post_interruption_buffer = ""
            return await super()._handle_msg_input_transcription(message)
        if not message.server_content.input_transcription:
            return await super()._handle_msg_input_transcription(message)

        text = message.server_content.input_transcription.text
        if not text:
            return await super()._handle_msg_input_transcription(message)

        # Accumulate post-interruption text in our own buffer
        if getattr(self, '_repeat_on_filler_pending', False):
            if not hasattr(self, '_post_interruption_buffer'):
                self._post_interruption_buffer = ""
            self._post_interruption_buffer += text
            logger.debug(
                f"[RepeatOnFiller] Accumulating chunk: '{text.strip()}' "
                f"(buffer: '{self._post_interruption_buffer.strip()}')"
            )

        # Let parent handle sentence buffering and trigger _push_user_transcription on full sentence
        await super()._handle_msg_input_transcription(message)

        # After parent processes, check if our buffer forms a complete sentence
        if getattr(self, '_repeat_on_filler_pending', False):
            buffer = getattr(self, '_post_interruption_buffer', '').strip()
            if not buffer:
                return

            has_sentence_end = bool(re.search(r'[.।!?\n]', buffer))
            user_stopped = not getattr(self, '_user_is_speaking', True)

            if has_sentence_end or user_stopped:
                from processors.repeat_on_interruption import is_conversational_filler
                filler_max_words = getattr(self, '_filler_max_words', 2)
                clean = buffer.rstrip('।.!?\n').strip()
                word_count = len(clean.split()) if clean else 0

                if is_conversational_filler(clean, filler_max_words):
                    logger.info(
                        f"[RepeatOnFiller] Filler detected: '{buffer}' "
                        f"({word_count} word(s)). Sending repeat instruction."
                    )
                    self._repeat_on_filler_pending = False
                    self._post_interruption_buffer = ""
                    await self._send_repeat_instruction(buffer)
                else:
                    logger.info(
                        f"[RepeatOnFiller] Genuine interruption: '{buffer}' "
                        f"({word_count} words). No repeat needed."
                    )
                    self._repeat_on_filler_pending = False
                    self._post_interruption_buffer = ""

    async def _handle_msg_output_transcription(self, message):
        if getattr(self, "_awaiting_interrupted_turn_complete", False):
            return
        has_text = bool(message.server_content.output_transcription and message.server_content.output_transcription.text)
        if has_text:
            self._suppressing_trailing_silence = False
            self._watchdog_closed_current_turn = False
            self._trailing_silent_pcm_bytes = 0
        if getattr(self, "_live_output_turn", None) is None:
            self._live_output_turn = getattr(self, "_last_input_turn", None)
        self.response_identity.begin()
        if has_text:
            self._avatar_post_turn_decay = False
            self._begin_output()
        await super()._handle_msg_output_transcription(message)
        if has_text:
            text = message.server_content.output_transcription.text

            # Accumulate text for the complete bot turn
            if not hasattr(self, '_bot_turn_text_buffer'):
                self._bot_turn_text_buffer = ""
            self._bot_turn_text_buffer += text

            # The transcript can beat the first audio chunk: first output wins.
            await self._report_ttft()

            ttft = getattr(self, '_current_turn_ttft', None)
            message_data = {
                'type': 'transcription',
                'participant': 'Bot',
                'text': text
            }
            if ttft is not None:
                message_data['ttft'] = ttft
                self._current_turn_ttft = None
                
            await self.push_frame(OutputTransportMessageFrame(message={
                "label": "rtvi-ai",
                "type": "server-message",
                "data": message_data
            }))

    async def _handle_msg_turn_complete(self, message):
        if getattr(self, "_watchdog_closed_current_turn", False):
            self.__dict__.update(_turn_had_audible_pcm=False, _trailing_silent_pcm_bytes=0, _suppressing_trailing_silence=False, _watchdog_closed_current_turn=False)
            if not getattr(self, "_mixin_bot_responding", False) and not getattr(self, "_bot_is_responding", False):
                logger.debug("[LiveWatchdog] Ignoring delayed server turn_complete for turn already closed by silence watchdog.")
                return
        self.__dict__.update(_turn_had_audible_pcm=False, _trailing_silent_pcm_bytes=0, _suppressing_trailing_silence=False, _watchdog_closed_current_turn=False)
        flush_user_tx = getattr(self, "_flush_user_transcription_buffer", None)
        if flush_user_tx is not None:
            await flush_user_tx()
        was_interrupted = getattr(self, "_awaiting_interrupted_turn_complete", False)
        was_avatar_active = bool(
            getattr(self, "_avatar_last_has_audio", False)
            or getattr(self, "_avatar_speaking", False)
        )
        self._awaiting_interrupted_turn_complete = False
        self._suppress_delayed_server_interrupted = False
        self._ttft_reported_for_response = False
        self.response_identity.begin()
        # super() must see Pipecat's own _bot_is_responding intact, or it skips
        # TTSStoppedFrame/LLMFullResponseEndFrame and every turn is "abandoned".
        await super()._handle_msg_turn_complete(message)
        self._mixin_bot_responding = False
        self._response_started_at = None
        await self._end_avatar_output()
        self._avatar_post_turn_decay = bool(was_avatar_active and not was_interrupted)
        if was_interrupted:
            self._bot_turn_text_buffer = ""
        if getattr(self, '_bot_turn_text_buffer', '').strip():
            full_bot_text = self._bot_turn_text_buffer.strip()
            append_diagnostic_log("🤖 Bot Response", f'"{full_bot_text}"')
            GLOBAL_LANGSMITH_TRACER.record_bot_turn(
                full_bot_text,
                ttfb_ms=getattr(self, '_current_turn_ttft', 0.0) * 1000.0 if getattr(self, '_current_turn_ttft', None) else None,
                # Usage arrives after turn_complete; never attach the previous response's usage.
                token_usage=None
            )
            if not hasattr(self, '_dialogue_history'):
                self._dialogue_history = []
            self._dialogue_history.append({
                "role": "Assistant",
                "text": full_bot_text,
                "timestamp": time.time()
            })
            logger.bind(private=True).debug("🤖 [Transcript Assistant (Turn {})]: {}", len(self._dialogue_history), full_bot_text)
            self._bot_turn_text_buffer = ""

        # Metric Streaming: Turn Complete
        await self.push_frame(OutputTransportMessageFrame(message={
            "label": "rtvi-ai",
            "type": "server-message",
            "data": {
                'type': 'metrics',
                'payload': {'type': 'turn_complete'}
            }
        }))
        self.response_identity.finish()
        self._live_output_turn = None
        flush_pending = getattr(self, "_flush_pending_directives", None)
        if flush_pending is not None:
            await flush_pending(at_tool_boundary=True)
        else:
            pending = getattr(self, "_pending_directives", None)
            if pending:
                while pending:
                    deferred_text, deferred_tag = pending.pop(0)
                    try:
                        await self.inject_directive(
                            deferred_text, tag=deferred_tag, speak_now=False, at_tool_boundary=True
                        )
                    except Exception as exc:
                        logger.warning("[{}] Deferred directive flush failed: {}", deferred_tag, exc)
        architecture = getattr(self, "persona_architecture", None)
        flush = getattr(architecture, "flush_pending_card", None)
        if flush is not None:
            try:
                await flush()
            except Exception as exc:
                logger.warning(f"[Persona] Deferred card failed: {exc}")
        st = getattr(self, "start_trigger", None)
        if st is not None:
            st.open_gate("bot turn complete")

    def _queue_pending_directive(self, text: str, tag: str) -> None:
        self._last_directive_status = "pending"
        pending = getattr(self, "_pending_directives", None)
        if pending is None:
            pending = []
            self._pending_directives = pending
        if len(pending) >= MAX_PENDING_DIRECTIVES:
            dropped_tag = pending.pop(0)[1]
            logger.warning(
                "[Directive] Pending queue full ({}); dropped oldest directive [{}].",
                MAX_PENDING_DIRECTIVES,
                dropped_tag,
            )
        pending.append((text, tag))

    async def _flush_pending_directives(self, *, at_tool_boundary: bool = False) -> None:
        pending = getattr(self, "_pending_directives", None)
        if not pending:
            return
        # Drain snapshot in FIFO order; stop early if the session drops again so
        # unsent directives stay queued for the next ready session.
        queued = list(pending)
        pending.clear()
        for idx, (deferred_text, deferred_tag) in enumerate(queued):
            try:
                sent = await self.inject_directive(
                    deferred_text,
                    tag=deferred_tag,
                    speak_now=False,
                    at_tool_boundary=at_tool_boundary,
                )
                if not sent and getattr(self, "_last_directive_status", None) == "pending":
                    # Re-queued by inject_directive; preserve FIFO order of remaining items.
                    for rem_text, rem_tag in queued[idx + 1 :]:
                        self._queue_pending_directive(rem_text, rem_tag)
                    break
            except Exception as exc:
                logger.warning("[{}] Deferred directive flush failed: {}", deferred_tag, exc)

    async def inject_directive(
        self, text: str, tag: str = "Directive", speak_now: bool = True,
        at_tool_boundary: bool = False,
    ) -> bool:
        """Send a directive using the selected Live model's text protocol.

        A successful SDK write is reported as sent, not as proof of application
        to a particular response. Quiet cards wait while generation is active:
        client content can interrupt even with turn_complete=False. A blocking
        tool boundary is different: the model is waiting for its function result,
        so its requested card must be sent before that result. Gemini 3 uses
        realtime text for mid-call updates, as in the pinned provider.
        """
        self._last_directive_status = "failed"
        if self._disconnecting or not self._session:
            if not speak_now and (
                getattr(self, "_is_reconnecting_session", False)
                or getattr(self, "_awaiting_session_ready", False)
            ):
                queue_fn = getattr(self, "_queue_pending_directive", None)
                if queue_fn is not None:
                    queue_fn(text, tag)
                else:
                    self._last_directive_status = "pending"
                    if not hasattr(self, "_pending_directives"):
                        self._pending_directives = []
                    if len(self._pending_directives) >= 16:
                        self._pending_directives.pop(0)
                    self._pending_directives.append((text, tag))
                logger.debug("[{}] Session reconnecting; queued quiet directive until ready.", tag)
                return False
            logger.warning(f"[{tag}] Not delivered — session is not live.")
            return False
        generating = getattr(self, "_mixin_bot_responding", False) or getattr(self, "_bot_is_responding", False)
        if not speak_now and not at_tool_boundary and generating:
            queue_fn = getattr(self, "_queue_pending_directive", None)
            if queue_fn is not None:
                queue_fn(text, tag)
            else:
                self._last_directive_status = "pending"
                if not hasattr(self, "_pending_directives"):
                    self._pending_directives = []
                if len(self._pending_directives) >= 16:
                    self._pending_directives.pop(0)
                self._pending_directives.append((text, tag))
            return False
        try:
            if speak_now:
                await self._create_single_response([{"role": "user", "content": text}])
            elif getattr(self, "_is_gemini_3", False):
                await self._session.send_realtime_input(text=text)
            else:
                await self._session.send_client_content(
                    turns=[Content(role="user", parts=[Part(text=text)])],
                    turn_complete=False,
                )
            self._last_directive_status = "sent"
            mode = "respond now" if speak_now else "briefing"
            logger.info(f"[{tag}] Sent (~{estimate_tokens(text)} estimated tokens, {mode}).")
            return True
        except Exception as e:
            logger.error(f"[{tag}] Injection failed: {e}")
            return False

    async def _send_repeat_instruction(self, filler_text: str):
        """Send a user-role prompt telling the model to continue where it was cut off."""
        await self.inject_directive(
            (
                f"The user just said '{filler_text}' which is a short "
                f"filler/acknowledgment while you were speaking. They did NOT "
                f"ask a new question. Continue your previous response from "
                f"where you were cut off. Do not restart it from the beginning."
            ),
            tag="RepeatOnFiller",
        )

    # ── Session ID & token usage logging ──────────────────────────────

    async def _flush_held_audio(self, session) -> None:
        """Flush buffered server-VAD PCM chunks in strict FIFO order once ready."""
        held = getattr(self, "_held_audio", None)
        if not held or getattr(self, "_vad_disabled", False):
            return
        total_pieces = 0
        for _ in range(MAX_HELD_AUDIO_DRAIN_PASSES):
            if (
                not held
                or getattr(self, "_disconnecting", False)
                or getattr(self, "_session", None) is not session
                or not getattr(self, "_ready_for_realtime_input", False)
            ):
                break
            pieces, lost_ms = held.drain_pieces()
            if not pieces:
                break
            if lost_ms > 0:
                logger.warning(
                    "[LiveAudioHold] Dropped {}ms of oldest caller audio while reconnecting (buffer cap reached).",
                    lost_ms,
                )
            for pcm_bytes, rate in pieces:
                if (
                    getattr(self, "_disconnecting", False)
                    or getattr(self, "_session", None) is not session
                ):
                    return
                try:
                    await session.send_realtime_input(
                        audio=Blob(data=pcm_bytes, mime_type=f"audio/pcm;rate={rate}")
                    )
                    total_pieces += 1
                except Exception as err:
                    handle_send_err = getattr(self, "_handle_send_error", None)
                    if callable(handle_send_err):
                        await handle_send_err(err)
                    return
        if (
            held
            and getattr(self, "_session", None) is session
            and not getattr(self, "_disconnecting", False)
        ):
            dropped_bytes = len(held)
            held.clear()
            logger.warning(
                "[LiveAudioHold] Cleared {} leftover held audio byte(s) after drain exit "
                "(ready={}, passes={}) so stale audio cannot replay on a later reconnect.",
                dropped_bytes,
                bool(getattr(self, "_ready_for_realtime_input", False)),
                MAX_HELD_AUDIO_DRAIN_PASSES,
            )
        if total_pieces:
            logger.debug("[LiveAudioHold] Flushed {} buffered audio piece(s) on session ready.", total_pieces)

    def _queue_pending_tool_result(
        self,
        tool_call_id: str,
        tool_name: str,
        tool_result_message: dict,
        *,
        is_final: bool,
        spoken: bool,
    ) -> None:
        pending = getattr(self, "_pending_tool_results", None)
        if not isinstance(pending, list):
            pending = []
            self._pending_tool_results = pending
        active_item = getattr(self, "_active_tool_drain_item", None)
        if is_final:
            # Prune earlier queued progress/duplicate entries for this call ID
            # without disturbing the head item if it is currently being sent.
            pending[:] = [
                item
                for item in pending
                if item[0] != tool_call_id or item is active_item
            ]
        else:
            # Coalesce repeated non-final progress updates for the same call ID
            # so noisy progress streams never crowd out terminal responses.
            pending[:] = [
                item
                for item in pending
                if item[0] != tool_call_id or item[3] or item is active_item
            ]
        if len(pending) >= MAX_PENDING_TOOL_RESULTS:
            # Shed oldest non-final progress entry before ever shedding a final.
            non_final_idx = next(
                (
                    idx
                    for idx, item in enumerate(pending)
                    if not item[3] and item is not active_item
                ),
                None,
            )
            if non_final_idx is not None:
                drop_idx = non_final_idx
            elif not is_final:
                # All queued slots hold terminal results; drop incoming optional
                # progress update rather than evicting a completed tool response.
                logger.debug(
                    "[LiveToolQueue] Pending queue full of terminal results ({}); "
                    "dropping optional progress update for '{}' (id={}).",
                    MAX_PENDING_TOOL_RESULTS,
                    tool_name,
                    tool_call_id,
                )
                return
            else:
                drop_idx = (
                    1
                    if (active_item is not None and pending and pending[0] is active_item and len(pending) > 1)
                    else 0
                )
            dropped = pending.pop(drop_idx)
            if dropped[3]:
                self._release_in_flight_tool_call(dropped[0], retire_epoch=True)
            logger.warning(
                "[LiveToolQueue] Pending tool result queue full ({}); dropped oldest result '{}' (id={}, final={}).",
                MAX_PENDING_TOOL_RESULTS,
                dropped[1],
                dropped[0],
                dropped[3],
            )
        pending.append((tool_call_id, tool_name, dict(tool_result_message), is_final, spoken))

    async def _flush_pending_tool_results(self, session, *, resumed: bool) -> None:
        if (
            getattr(self, "_session", None) is not session
            or getattr(self, "_disconnecting", False)
        ):
            # A superseded ready hook must never clear or drain a replacement session.
            return
        pending = getattr(self, "_pending_tool_results", None)
        if not resumed:
            # Fresh session has no knowledge of pre-reconnect tool_call_ids (sending
            # them triggers WS 1007); Pipecat's history re-seed carries their context.
            if isinstance(pending, list):
                pending.clear()
            in_flight = getattr(self, "_in_flight_tool_calls", None)
            if isinstance(in_flight, dict):
                in_flight.clear()
            if not getattr(self, "_is_reconnecting_session", False):
                self._awaiting_session_ready = False
            return
        if not isinstance(pending, list) or not pending:
            if not getattr(self, "_is_reconnecting_session", False):
                self._awaiting_session_ready = False
            return
        self._draining_tool_results = True
        self._draining_tool_session = session
        try:
            async def _send_head() -> bool:
                if (
                    not pending
                    or getattr(self, "_disconnecting", False)
                    or getattr(self, "_session", None) is not session
                ):
                    return False
                # Peek-then-pop gives at-least-once delivery across mid-write
                # cancellation so untouched queued entries are never lost.
                item = pending[0]
                cid, name, payload, is_final, spoken = item
                self._active_tool_drain_item = item
                try:
                    await self._tool_result(
                        cid,
                        name,
                        payload,
                        is_final=is_final,
                        spoken=spoken,
                        _from_drain=True,
                    )
                finally:
                    self._active_tool_drain_item = None
                if (
                    pending
                    and pending[0] is item
                    and getattr(self, "_session", None) is session
                    and not getattr(self, "_disconnecting", False)
                ):
                    pending.pop(0)
                return True

            for _ in range(MAX_PENDING_TOOL_RESULTS * 2):
                if not await _send_head():
                    break

            # If the write cap was reached under heavy progress traffic, shed
            # non-final progress updates and finish draining queued terminal
            # (is_final=True) responses so no completed tool is silently dropped.
            if (
                pending
                and getattr(self, "_session", None) is session
                and not getattr(self, "_disconnecting", False)
            ):
                finals_only = [item for item in pending if item[3]]
                dropped_progress = len(pending) - len(finals_only)
                if dropped_progress:
                    logger.warning(
                        "[LiveToolQueue] Drain cap reached; shed {} queued progress "
                        "update(s) to finish delivering {} terminal response(s).",
                        dropped_progress,
                        len(finals_only),
                    )
                pending[:] = finals_only
                for _ in range(MAX_PENDING_TOOL_RESULTS):
                    # Shed any new progress entries arriving during terminal flush.
                    pending[:] = [item for item in pending if item[3]]
                    if not await _send_head():
                        break
                if (
                    pending
                    and getattr(self, "_session", None) is session
                    and not getattr(self, "_disconnecting", False)
                ):
                    logger.warning(
                        "[LiveToolQueue] Terminal drain cap reached with {} overflow "
                        "result(s); releasing and clearing overflow.",
                        len(pending),
                    )
                    for overflow in pending:
                        if overflow[3]:
                            self._release_in_flight_tool_call(overflow[0], retire_epoch=True)
                    pending.clear()
        finally:
            if getattr(self, "_draining_tool_session", None) is session:
                self._draining_tool_results = False
                self._draining_tool_session = None
            self._active_tool_drain_item = None
            # Atomically flip _awaiting_session_ready=False as soon as the tool
            # drain completes on the active session (zero await gap where a new
            # tool result could queue after the drain already exited).
            if (
                getattr(self, "_session", None) is session
                and not getattr(self, "_disconnecting", False)
                and not getattr(self, "_is_reconnecting_session", False)
            ):
                self._awaiting_session_ready = False

    async def _handle_session_ready(self, session):
        self._avatar_mp4_buffer = bytearray()
        self._session_ready_for_media_check = True
        was_connected_before = bool(getattr(self, "_has_connected_once", False))
        was_resumed = bool(getattr(self, "_attempted_resumption_handle", None))
        self._attempted_resumption_handle = None
        self._resumption_handle_failures = 0
        if was_connected_before and not was_resumed:
            # Fresh non-resumed session starts a new conversation epoch so any
            # pre-reconnect tool_call_ids finishing during re-seed or later are
            # discarded instead of sent to a session that never issued them.
            self._live_conversation_epoch = int(
                getattr(self, "_live_conversation_epoch", 0) or 0
            ) + 1
            pending_tools = getattr(self, "_pending_tool_results", None)
            if isinstance(pending_tools, list):
                pending_tools.clear()
            in_flight = getattr(self, "_in_flight_tool_calls", None)
            if isinstance(in_flight, dict):
                in_flight.clear()
        # Keep holding incoming server-VAD audio only when reconnecting (or when
        # audio is already buffered) so initial no-context connect never traps
        # pre-greeting audio in _held_audio.
        hold_during_ready = was_connected_before or bool(getattr(self, "_held_audio", None))
        if hold_during_ready:
            self._draining_held_audio = True
            self._draining_held_session = session
        try:
            await super()._handle_session_ready(session)
            session_id = getattr(session, 'session_id', None) or getattr(session, 'id', None)
            if session_id:
                logger.info(f"Session ID Established: {session_id}")
            on_ready = getattr(getattr(self, "persona_architecture", None), "on_session_ready", None)
            if on_ready is not None:
                try:
                    await on_ready(self, resumed=bool(getattr(self, "_session_resumption_handle", None)))
                except Exception as exc:
                    logger.warning(f"[Persona] on_session_ready failed: {exc}")
            # Flush held audio BEFORE pending tool results so any tool finishing
            # during audio replay is drained atomically before _awaiting_session_ready
            # flips to False.
            await self._flush_held_audio(session)
            if getattr(self, "_draining_held_session", None) is session:
                self._draining_held_audio = False
                self._draining_held_session = None
            await self._flush_pending_tool_results(session, resumed=was_resumed)
            if getattr(self, "_session", None) is session:
                self._has_connected_once = True
        finally:
            if getattr(self, "_draining_held_session", None) is session:
                self._draining_held_audio = False
                self._draining_held_session = None
            held = getattr(self, "_held_audio", None)
            if (
                held
                and getattr(self, "_session", None) is session
                and not getattr(self, "_disconnecting", False)
            ):
                held.clear()
            if getattr(self, "_session", None) is session and not getattr(
                self, "_is_reconnecting_session", False
            ):
                self._awaiting_session_ready = False
        if (
            getattr(self, "_session", None) is session
            and not getattr(self, "_disconnecting", False)
            and not (
                getattr(self, "_mixin_bot_responding", False)
                or getattr(self, "_bot_is_responding", False)
            )
        ):
            await self._flush_pending_directives(at_tool_boundary=False)
        for kind in ("avatar", "voice"):
            notice = getattr(self, f"_{kind}_fallback_notice", None)
            if not notice:
                continue
            setattr(self, f"_{kind}_fallback_notice", None)
            await self.push_frame(OutputTransportMessageFrame(message={
                "label": "rtvi-ai",
                "type": "server-message",
                "data": {"type": f"{kind}_fallback", **notice},
            }))

    async def _handle_msg_usage_metadata(self, message):
        await super()._handle_msg_usage_metadata(message)
        
        if not message.usage_metadata:
            return
            
        usage = message.usage_metadata
        
        # Log token usage in logs
        def format_details(details):
            if not details: return ""
            return " (" + ", ".join([f"{d.modality}: {d.token_count}" for d in details]) + ")"

        logger.info(
            f"Turn Token Usage:\n"
            f"  - Prompt: {getattr(usage, 'prompt_token_count', 0)}{format_details(getattr(usage, 'prompt_tokens_details', []))}\n"
            f"  - Cached Content: {getattr(usage, 'cached_content_token_count', 0)}{format_details(getattr(usage, 'cache_tokens_details', []))}\n"
            f"  - Response: {getattr(usage, 'response_token_count', 0)}{format_details(getattr(usage, 'response_tokens_details', []))}\n"
            f"  - Tool Use Prompt: {getattr(usage, 'tool_use_prompt_token_count', 0)}{format_details(getattr(usage, 'tool_use_prompt_tokens_details', []))}\n"
            f"  - Thoughts: {getattr(usage, 'thoughts_token_count', 0)}\n"
            f"  - Total: {getattr(usage, 'total_token_count', 0)}"
        )

        # Stream token usage downstream to client
        def clean_modality(mod):
            s = str(mod).lower()
            if "audio" in s: return "audio"
            if "text" in s: return "text"
            if "image" in s: return "image"
            if "video" in s: return "video"
            return s

        def accumulate_details(details):
            counts: dict[str, int] = {}
            if not details:
                return counts
            for d in details:
                val = getattr(d, "token_count", None)
                if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                    continue
                key = clean_modality(getattr(d, "modality", ""))
                counts[key] = counts.get(key, 0) + val
            return counts

        prompt_details = accumulate_details(getattr(usage, "prompt_tokens_details", None))
        response_details = accumulate_details(getattr(usage, "response_tokens_details", None))
        cache_details = accumulate_details(getattr(usage, "cache_tokens_details", None))
        tool_use_prompt_details = accumulate_details(
            getattr(usage, "tool_use_prompt_tokens_details", None)
        )

        prompt_tokens = int(getattr(usage, 'prompt_token_count', 0) or 0)
        response_tokens = int(getattr(usage, 'response_token_count', 0) or 0)
        total_tokens = int(getattr(usage, 'total_token_count', 0) or 0)

        usage_dict = {
            "prompt_token_count": prompt_tokens,
            "response_token_count": response_tokens,
            "total_token_count": total_tokens,
            "prompt_details": prompt_details,
            "response_details": response_details,
            "cache_details": cache_details,
            "tool_use_prompt_details": tool_use_prompt_details,
            "cached_content_token_count": getattr(usage, "cached_content_token_count", None),
            "thoughts_token_count": getattr(usage, "thoughts_token_count", None),
            "tool_use_prompt_token_count": getattr(usage, "tool_use_prompt_token_count", None),
            "phase": "final",
            "service": "live",
            "revision": 0,
        }
        self._last_turn_usage = usage_dict
        
        await self.push_frame(OutputTransportMessageFrame(message={
            "label": "rtvi-ai",
            "type": "server-message",
            "data": {
                'type': 'metrics',
                'payload': {
                    'type': 'usage',
                    'usage': usage_dict
                }
            }
        }))

        # Check for context compression trigger
        if getattr(self, '_context_compression_enabled', False):
            raw_threshold = getattr(self, '_context_compression_trigger_tokens', None)
            threshold = normalize_context_compression_trigger_tokens(
                None if not raw_threshold else raw_threshold
            )
            current_tot = total_tokens
            current_prompt = prompt_tokens
            last_prompt = int(getattr(self, '_last_prompt_tokens', 0) or 0)
            # VIDEO output is excluded from the context threshold
            video_out_tokens = int(response_details.get("video", 0) or 0)
            effective_context_tot = max(current_prompt, current_tot - video_out_tokens)

            # Detect compression:
            # 1. Effective context tokens reached or exceeded the configured threshold
            # 2. OR prompt tokens dropped significantly (>150 tokens) while turn count > 1 (signature of FIFO eviction compaction)
            compression_detected = False
            compaction_floor = max(1000, int(threshold * 0.8))
            if effective_context_tot >= threshold and not getattr(self, '_context_compression_triggered', False):
                compression_detected = True
            elif (
                current_prompt > 0
                and last_prompt >= compaction_floor
                and current_prompt < (last_prompt - 150)
            ):
                compression_detected = True
                logger.info(f"🗜️ [Context Compression] Compaction detected! Prompt tokens contracted from {last_prompt} to {current_prompt}")

            if compression_detected:
                self._context_compression_triggered = True
                logger.info(f"🗜️ [Context Compression] Triggered! Context token count {effective_context_tot} (threshold: {threshold}, prompt: {current_prompt})")
                append_diagnostic_log(
                    "🗜️ Context Compression",
                    f"Triggered at {effective_context_tot} tokens (threshold: {threshold}, prompt: {current_prompt}) · Sliding window active"
                )
                await self.push_frame(OutputTransportMessageFrame(message={
                    "label": "rtvi-ai",
                    "type": "server-message",
                    "data": {
                        "type": "context_compression",
                        "payload": {
                            "status": "triggered",
                            "tokens": effective_context_tot,
                            "threshold": threshold,
                            "message": f"Context window compressed at {effective_context_tot} tokens",
                            "timestamp": time.time(),
                        }
                    }
                }))

                # A persona that keeps server-side state re-sends its own card; the rest get
                # the verbatim dialogue transcription logs (FactStore) back in context.
                architecture = getattr(self, "persona_architecture", None)
                on_compressed = getattr(architecture, "on_context_compressed", None)
                handled = False
                if on_compressed is not None:
                    try:
                        handled = bool(await on_compressed(self))
                    except Exception as exc:
                        logger.warning(f"[Persona] on_context_compressed failed: {exc}")
                if not handled:
                    await self._inject_transcription_logs()

            if current_prompt > 0:
                self._last_prompt_tokens = current_prompt

    async def _inject_transcription_logs(self):
        """Inject verbatim dialogue transcription logs into Gemini Live context on compression."""
        if not getattr(self, '_session', None) or self._disconnecting:
            logger.warning("🗜️ [FactStore Injection] Cannot inject transcript logs: session not available or disconnecting.")
            return

        history = getattr(self, '_dialogue_history', [])
        if not history:
            logger.info("🗜️ [FactStore Injection] No dialogue history in FactStore to inject.")
            return

        # Cap injection to the last 5 turns to keep token overhead minimal
        capped_history = history[-5:] if len(history) > 5 else history

        # Format verbatim dialogue transcription logs for model injection (last 5 turns)
        injected_lines = [f"{turn['role']}: {turn['text']}" for turn in capped_history]
        injected_transcript = "\n".join(injected_lines)

        # Full dialogue history across the entire session for backend logs
        total_lines = [f"[{i+1}] {turn['role']}: {turn['text']}" for i, turn in enumerate(history)]
        total_transcript = "\n".join(total_lines)

        turn_notice = f"last {len(capped_history)}" if len(history) > 5 else "all"
        prompt_card = (
            f"[CONVERSATION_TRANSCRIPT_LOG]\n"
            f"The following is the verbatim transcript log of the {turn_notice} dialogue turns in this session:\n"
            f"{injected_transcript}\n\n"
            f"CRITICAL INSTRUCTIONS:\n"
            f"• Seamlessly continue the conversation with the user from the latest turn.\n"
            f"• Retain full awareness of all customer details, numbers, preferences, and agreements stated in this transcript.\n"
            f"• DO NOT repeat greetings, do NOT re-introduce yourself, and do NOT verbally acknowledge this transcript update."
        )

        injected_tokens = estimate_tokens(injected_transcript)

        logger.info(
            "🗜️ [FactStore Injection] Compression compaction triggered! "
            "Session turns: {}, Injecting: last {} turns (~{} tok).",
            len(history),
            len(capped_history),
            injected_tokens,
        )
        logger.bind(private=True).debug(
            "🗜️ [FactStore Injection] Transcript payloads (session={} turns, injected={} turns):\n"
            "==================== TOTAL SESSION TRANSCRIPTION HISTORY ====================\n"
            "{}\n"
            "==================== INJECTED TRANSCRIPT PAYLOAD ====================\n"
            "{}",
            len(history),
            len(capped_history),
            total_transcript,
            injected_transcript,
        )

        try:
            content = Content(
                role="user",
                parts=[Part(text=prompt_card)]
            )
            await self._session.send_client_content(
                turns=[content],
                turn_complete=False
            )
            logger.info(
                f"🗜️ [FactStore Injection] Successfully injected last {len(capped_history)} dialogue turns "
                f"(~{injected_tokens} tok) into model context via send_client_content(turn_complete=False)."
            )
            append_diagnostic_log(
                "🗜️ FactStore Injected",
                f"Restored last {len(capped_history)} turns (~{injected_tokens} tok) of verbatim transcript into context."
            )
        except Exception as e:
            logger.error(f"❌ [FactStore Injection] Error sending client_content: {e}")

    def _release_in_flight_tool_call(
        self, tool_call_id: str | None, *, retire_epoch: bool = False
    ) -> None:
        if not tool_call_id:
            return
        in_flight = getattr(self, "_in_flight_tool_calls", None)
        if isinstance(in_flight, dict):
            in_flight.pop(tool_call_id, None)
        # Keep _tool_call_epoch intact when only removing from the active
        # sibling list (e.g. handler exception cleanup before Pipecat emits its
        # error FunctionCallResultFrame); retire it once _tool_result finishes.
        if retire_epoch:
            epochs = getattr(self, "_tool_call_epoch", None)
            if isinstance(epochs, dict):
                epochs.pop(tool_call_id, None)

    def _record_tool_call_epoch(self, tool_call_id: str | None) -> None:
        if not tool_call_id:
            return
        epochs = getattr(self, "_tool_call_epoch", None)
        if not isinstance(epochs, dict):
            epochs = {}
            self._tool_call_epoch = epochs
        if len(epochs) >= 256:
            oldest_key = next(iter(epochs))
            epochs.pop(oldest_key, None)
        epochs[tool_call_id] = int(getattr(self, "_live_conversation_epoch", 0) or 0)

    def _is_stale_tool_call_epoch(self, tool_call_id: str) -> bool:
        epochs = getattr(self, "_tool_call_epoch", None)
        if not isinstance(epochs, dict) or tool_call_id not in epochs:
            return False
        current_epoch = int(getattr(self, "_live_conversation_epoch", 0) or 0)
        return epochs[tool_call_id] != current_epoch

    def _should_queue_tool_result(self, *, from_drain: bool = False) -> bool:
        if from_drain:
            return False
        return (
            getattr(self, "_disconnecting", False)
            or not getattr(self, "_session", None)
            or bool(getattr(self, "_draining_tool_results", False))
            or bool(getattr(self, "_awaiting_session_ready", False))
        )

    def register_function(
        self,
        function_name,
        handler,
        *,
        cancel_on_interruption=None,
        timeout_secs=None,
        cancellable_by_llm=None,
    ):
        """Wrap Live tool handlers with a JSON-response timeout guard."""
        raw_timeout = (
            timeout_secs
            if timeout_secs is not None
            else getattr(handler, "_pipecat_timeout_secs", None)
        )
        effective_timeout = resolve_live_tool_timeout_secs(raw_timeout)
        wrapped = wrap_live_tool_handler(
            handler,
            tool_name=function_name or "<catch-all>",
            timeout_secs=effective_timeout,
            on_call_finished=self._release_in_flight_tool_call,
        )
        # Passing timeout_secs=None to Pipecat (with _pipecat_timeout_secs
        # stripped from wrapped) prevents _timeout_function_call from emitting a
        # silent FunctionCallCancelFrame (no FunctionResponse, fights AntiCancel).
        return super().register_function(
            function_name,
            wrapped,
            cancel_on_interruption=cancel_on_interruption,
            timeout_secs=None,
            cancellable_by_llm=cancellable_by_llm,
        )

    async def run_function_calls(self, function_calls):
        """Track normalized tool call IDs (including Vertex-synthesized UUIDs)."""
        if not function_calls:
            return await super().run_function_calls(function_calls)
        output_gate = getattr(self, "_output_gate", None)
        speculation_gate = getattr(self, "_speculation_gate", None)
        vetoed = (
            (output_gate is not None and not output_gate.allow_function_calls())
            or (
                speculation_gate is not None
                and bool(getattr(speculation_gate, "is_speculating", False))
            )
        )
        if vetoed:
            for fc in function_calls:
                fc_id = getattr(fc, "tool_call_id", None)
                if fc_id:
                    self._release_in_flight_tool_call(fc_id, retire_epoch=True)
            return await super().run_function_calls(function_calls)
        in_flight = getattr(self, "_in_flight_tool_calls", None)
        if not isinstance(in_flight, dict):
            in_flight = {}
            self._in_flight_tool_calls = in_flight
        for fc in function_calls:
            fc_id = getattr(fc, "tool_call_id", None)
            if fc_id:
                in_flight[fc_id] = getattr(fc, "function_name", "") or ""
                self._record_tool_call_epoch(fc_id)
        return await super().run_function_calls(function_calls)

    def _prepare_tool_result_payload(
        self,
        tool_call_id: str,
        tool_result_message: Any,
        *,
        is_final: bool = True,
        spoken: bool = True,
    ) -> Any:
        """Annotate parallel tool responses when sibling calls are still pending."""
        in_flight = getattr(self, "_in_flight_tool_calls", None)
        completed = getattr(self, "_completed_tool_calls", None) or set()
        payload = tool_result_message
        if (
            is_final
            and spoken
            and isinstance(tool_result_message, dict)
            and isinstance(in_flight, dict)
            and in_flight
        ):
            pending_names = still_open_tool_calls(in_flight, completed, tool_call_id)
            if pending_names:
                payload = attach_still_coming_note(tool_result_message, pending_names)
        if is_final:
            self._release_in_flight_tool_call(tool_call_id, retire_epoch=True)
        return payload

    def _intercept_tool_result(
        self,
        tool_call_id: str,
        tool_name: str,
        tool_result_message: Any,
        *,
        is_final: bool,
        spoken: bool,
        from_drain: bool,
    ) -> bool:
        """Drop stale-epoch results or queue results while reconnecting/draining.

        Returns True when the caller must stop (result was dropped or queued).
        """
        if self._is_stale_tool_call_epoch(tool_call_id):
            logger.warning(
                "[LiveToolEpoch] Dropping stale pre-reset tool result '{}' (id={}).",
                tool_name,
                tool_call_id,
            )
            if is_final:
                self._release_in_flight_tool_call(tool_call_id, retire_epoch=True)
            return True
        if self._should_queue_tool_result(from_drain=from_drain):
            if (
                getattr(self, "_is_reconnecting_session", False)
                or getattr(self, "_awaiting_session_ready", False)
                or getattr(self, "_draining_tool_results", False)
            ):
                if isinstance(tool_result_message, dict):
                    self._queue_pending_tool_result(
                        tool_call_id,
                        tool_name,
                        tool_result_message,
                        is_final=is_final,
                        spoken=spoken,
                    )
                return True
            if is_final:
                self._release_in_flight_tool_call(tool_call_id, retire_epoch=True)
            return True
        return False

    async def _tool_result(
        self,
        tool_call_id: str,
        tool_name: str,
        tool_result_message: dict,
        *,
        is_final: bool = True,
        spoken: bool = True,
        _from_drain: bool = False,
    ):
        if self._intercept_tool_result(
            tool_call_id,
            tool_name,
            tool_result_message,
            is_final=is_final,
            spoken=spoken,
            from_drain=_from_drain,
        ):
            return
        payload = self._prepare_tool_result_payload(
            tool_call_id,
            tool_result_message,
            is_final=is_final,
            spoken=spoken,
        )
        return await super()._tool_result(
            tool_call_id,
            tool_name,
            payload,
            is_final=is_final,
            spoken=spoken,
        )

    async def _handle_msg_tool_call(self, message):
        # Metric Streaming: Tool Call
        tool_calls = []
        in_flight = getattr(self, "_in_flight_tool_calls", None)
        if not isinstance(in_flight, dict):
            in_flight = {}
            self._in_flight_tool_calls = in_flight
        if hasattr(message.tool_call, 'function_calls'):
            for fc in message.tool_call.function_calls:
                tool_calls.append({"name": fc.name, "args": fc.args})
                fc_id = getattr(fc, "id", None)
                if fc_id:
                    in_flight[fc_id] = getattr(fc, "name", "") or ""
                    self._record_tool_call_epoch(fc_id)
        await self.push_frame(OutputTransportMessageFrame(message={
            "label": "rtvi-ai",
            "type": "server-message",
            "data": {
                'type': 'metrics',
                'payload': {'type': 'tool_call', 'tool': tool_calls}
            }
        }))
        
        await super()._handle_msg_tool_call(message)

    async def _handle_server_message(self, message):
        await super()._handle_server_message(message)
        go_away = getattr(message, "go_away", None)
        if go_away is not None and not getattr(self, "_disconnecting", False):
            self._schedule_go_away_reconnect(go_away)

    def _schedule_go_away_reconnect(self, go_away) -> None:
        """Schedule a single turn-boundary reconnect ahead of server goAway."""
        existing = getattr(self, "_go_away_task", None)
        if existing is not None and not existing.done():
            return
        if getattr(self, "_reconnect_in_flight", False):
            return
        left_secs = parse_go_away_seconds(getattr(go_away, "time_left", None), default_secs=5.0)
        wait_budget = max(0.0, left_secs - 1.5)
        origin_session = getattr(self, "_session", None)
        logger.info(
            "[LiveGoAway] Server goAway received (time_left={:.1f}s); "
            "waiting up to {:.1f}s for turn/tool boundary before reconnecting.",
            left_secs,
            wait_budget,
        )
        self._go_away_task = asyncio.create_task(
            self._run_go_away_reconnect(origin_session, wait_budget, left_secs)
        )

    async def _run_go_away_reconnect(
        self, origin_session, wait_budget: float, left_secs: float
    ) -> None:
        started_at = time.monotonic()
        deadline = started_at + wait_budget
        start_teardown_seq = int(getattr(self, "_teardown_seq", 0) or 0)
        try:
            while time.monotonic() < deadline:
                if (
                    getattr(self, "_disconnecting", False)
                    or getattr(self, "_session", None) is not origin_session
                    or int(getattr(self, "_teardown_seq", 0) or 0) != start_teardown_seq
                ):
                    return
                busy = (
                    self._is_server_turn_open()
                    or self._tools_in_flight()
                    or bool(getattr(self, "_user_is_speaking", False))
                )
                if not busy:
                    break
                await asyncio.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
            if (
                getattr(self, "_disconnecting", False)
                or getattr(self, "_session", None) is not origin_session
                or int(getattr(self, "_teardown_seq", 0) or 0) != start_teardown_seq
            ):
                return
            waited = time.monotonic() - started_at
            logger.info(
                "[LiveGoAway] Triggering proactive reconnect (time_left={:.1f}s, waited={:.2f}s).",
                left_secs,
                waited,
            )
            await self._reconnect()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            logger.warning("[LiveGoAway] Proactive reconnect failed: {}", err)
        finally:
            if getattr(self, "_go_away_task", None) is asyncio.current_task():
                self._go_away_task = None

    def _cancel_go_away_task(self) -> None:
        task = getattr(self, "_go_away_task", None)
        if task is None or task is asyncio.current_task():
            return
        self._go_away_task = None
        if not task.done():
            task.cancel()

    async def _connect(self, session_resumption_handle=None):
        start_teardown_seq = int(getattr(self, "_teardown_seq", 0) or 0)
        if getattr(self, "_disconnecting", False):
            self._awaiting_session_ready = False
            return None
        self._attempted_resumption_handle = session_resumption_handle
        self._awaiting_session_ready = True
        result = await super()._connect(session_resumption_handle=session_resumption_handle)
        if (
            int(getattr(self, "_teardown_seq", 0) or 0) != start_teardown_seq
            or getattr(self, "_disconnecting", False)
        ):
            logger.info(
                "[LiveReconnect] Teardown raced _connect; closing newly created session/task."
            )
            self._awaiting_session_ready = False
            await self._disconnect()
            return None
        return result

    async def _reconnect(self):
        if getattr(self, "_reconnect_in_flight", False):
            logger.debug("[LiveReconnect] Reconnect already in flight; skipping duplicate trigger.")
            return
        start_teardown_seq = int(getattr(self, "_teardown_seq", 0) or 0)
        self._reconnect_in_flight = True
        self._is_reconnecting_session = True
        self._awaiting_session_ready = True
        try:
            # Close any cut-off bot turn (for example after a forced goAway
            # deadline) so downstream stops playback and _bot_is_responding is
            # cleared before reconnecting.
            end_cut_off = getattr(self, "_end_cut_off_bot_turn", None)
            if callable(end_cut_off):
                if await end_cut_off():
                    logger.info(
                        "[LiveReconnect] Deferred EndFrame released while closing "
                        "cut-off turn; ending session instead of reconnecting."
                    )
                    await self._disconnect()
                    return
                if (
                    int(getattr(self, "_teardown_seq", 0) or 0) != start_teardown_seq
                    or getattr(self, "_disconnecting", False)
                ):
                    logger.info(
                        "[LiveReconnect] Teardown raced reconnect during turn close; aborting."
                    )
                    self._awaiting_session_ready = False
                    return
            self._bot_turn_text_buffer = ""
            # Scope reconnect-state preservation to the calling task so a
            # concurrent external teardown calling _disconnect() still bumps
            # _teardown_seq and wipes queues.
            self._reconnect_disconnect_task = asyncio.current_task()
            try:
                await self._disconnect()
            finally:
                self._reconnect_disconnect_task = None
            if (
                int(getattr(self, "_teardown_seq", 0) or 0) != start_teardown_seq
                or getattr(self, "_disconnecting", False)
            ):
                logger.info(
                    "[LiveReconnect] Teardown raced reconnect during disconnect; aborting."
                )
                self._awaiting_session_ready = False
                return
            await self._connect(
                session_resumption_handle=getattr(self, "_session_resumption_handle", None)
            )
        finally:
            self._is_reconnecting_session = False
            self._reconnect_in_flight = False
            if int(getattr(self, "_teardown_seq", 0) or 0) != start_teardown_seq:
                self._awaiting_session_ready = False

    # ── Custom Live media: recorded voice clone and uploaded avatar ─────

    async def _connection_task_handler(self, config):
        from pipecat.services.google.gemini_live.vertex.llm import GeminiLiveVertexLLMService

        lang_code = getattr(self, "_language_code", None) or "en-US"
        transcription_lang_code = getattr(self, "_transcription_language_code", None) or lang_code
        architecture = getattr(self, "persona_architecture", None)
        is_vertex = isinstance(self, GeminiLiveVertexLLMService)
        if is_vertex:
            # Transcription language pinning is Vertex AI Enterprise only.
            from google.genai.types import AudioTranscriptionConfig
            codes = live_transcription_language_codes(
                transcription_lang_code, getattr(architecture, "transcription_language_codes", None)
            )
            config.input_audio_transcription = AudioTranscriptionConfig(language_codes=codes)
            config.output_audio_transcription = AudioTranscriptionConfig(language_codes=codes)

        # A persona that swaps tools per step declares its current group in every setup,
        # so a reconnect (resumed or not) starts with the tools the step needs.
        setup_tools = getattr(architecture, "setup_tools", None)
        if setup_tools is not None:
            persona_tools = setup_tools(self.get_llm_adapter())
            if persona_tools:
                config.tools = persona_tools
        # ...and its current system instruction, so a reconnect never restarts from the greeting.
        setup_instruction = getattr(architecture, "setup_system_instruction", None)
        if setup_instruction is not None:
            live_instruction = setup_instruction()
            if live_instruction:
                config.system_instruction = Content(parts=[Part(text=live_instruction)])

        # Enforce sliding_window.target_tokens on context compression (80% of trigger_tokens)
        if getattr(config, "context_window_compression", None):
            raw_trigger = getattr(config.context_window_compression, "trigger_tokens", None)
            trigger = (
                DEFAULT_CONTEXT_COMPRESSION_TRIGGER_TOKENS
                if not raw_trigger
                else normalize_context_compression_trigger_tokens(raw_trigger)
            )
            if raw_trigger != trigger:
                config.context_window_compression.trigger_tokens = trigger
            target = int(trigger * 0.8)  # 12800 for 16000 trigger
            config.context_window_compression.sliding_window = SlidingWindow(target_tokens=target)
            logger.info(f"🗜️ [Context Compression Config] Initialized with trigger_tokens={trigger}, target_tokens={target}")

        # Every attempt starts from Pipecat's config (prebuilt voice, no avatar) and
        # adds whatever custom media is still in play. A rejection drops the part it
        # blames, so each retry carries strictly less custom media: at most three
        # attempts, and anything that is not a media rejection surfaces at once.
        while True:
            self._session_ready_for_media_check = False
            attempt = config.model_copy(deep=True)
            self._apply_live_optimizations(attempt, is_vertex=is_vertex)
            self._apply_custom_media(attempt, lang_code)
            try:
                return await super()._connection_task_handler(attempt)
            except Exception as error:
                if self._reject_live_optimizations(error):
                    continue
                if not self._reject_custom_media(error):
                    raise

    async def _handle_connection_error(self, error):
        # Reset per-turn activity tracking so the reconnected session accepts the next
        # utterance cleanly. Only enforce strict explicit-match media rejection after
        # setup has succeeded; Pipecat routes setup-time opens here too.
        was_ready = bool(getattr(self, "_session_ready_for_media_check", False))
        self._session_ready_for_media_check = False
        self._activity_window_open_session = None
        self._activity_start_sent_for_turn = False
        self._activity_end_sent_for_turn = False
        if not was_ready and self._reject_live_optimizations(error):
            # Shedding an explicitly rejected optional setup field is strictly monotonic
            # (bounded to at most 3 fields), so retry without burning Pipecat's
            # MAX_CONSECUTIVE_FAILURES = 3 budget (leaving all 3 slots for custom media
            # fallback and transient errors).
            return True
        attempted_handle = getattr(self, "_attempted_resumption_handle", None)
        if not was_ready and attempted_handle:
            handle_failures = int(getattr(self, "_resumption_handle_failures", 0) or 0) + 1
            self._resumption_handle_failures = handle_failures
            if is_resumption_handle_error(error) or handle_failures >= 2:
                logger.warning(
                    "[LiveResumption] Setup failed with session_resumption_handle ({}); "
                    "clearing stale handle and retrying fresh session.",
                    error,
                )
                self._session_resumption_handle = None
                self._attempted_resumption_handle = None
                self._resumption_handle_failures = 0
                return True
        self._reject_custom_media(
            error,
            require_explicit_match=was_ready or bool(getattr(self, "_has_connected_once", False)),
        )
        should_retry = await super()._handle_connection_error(error)
        if not should_retry:
            self._awaiting_session_ready = False
            self._draining_held_audio = False
            self._draining_held_session = None
            self._attempted_resumption_handle = None
            self._resumption_handle_failures = 0
            self._cancel_go_away_task()
            held = getattr(self, "_held_audio", None)
            if held is not None:
                held.clear()
            pending = getattr(self, "_pending_directives", None)
            if isinstance(pending, list):
                pending.clear()
            pending_tools = getattr(self, "_pending_tool_results", None)
            if isinstance(pending_tools, list):
                pending_tools.clear()
        return should_retry

    async def _disconnect(self):
        current_task = asyncio.current_task()
        preserving = (
            current_task is not None
            and getattr(self, "_reconnect_disconnect_task", None) is current_task
        )
        if not preserving:
            # Bump monotonic teardown sequence synchronously before any await so
            # any concurrent _reconnect() or Vertex ADC to_thread() sees that
            # pipeline teardown won and aborts instead of opening an orphan session.
            self._teardown_seq = int(getattr(self, "_teardown_seq", 0) or 0) + 1
            self._awaiting_session_ready = False
        entry_teardown_seq = int(getattr(self, "_teardown_seq", 0) or 0)
        preserved_completed = (
            set(getattr(self, "_completed_tool_calls", ())) if preserving else None
        )
        preserved_id_to_name = (
            dict(getattr(self, "_tool_call_id_to_name", {})) if preserving else None
        )
        self._cancel_go_away_task()
        self._session_ready_for_media_check = False
        self._activity_window_open_session = None
        self._activity_start_sent_for_turn = False
        self._activity_end_sent_for_turn = False
        self._mixin_bot_responding = False
        self._response_started_at = None
        self._bot_turn_text_buffer = ""
        try:
            return await super()._disconnect()
        finally:
            teardown_occurred = (
                not preserving
                or int(getattr(self, "_teardown_seq", 0) or 0) != entry_teardown_seq
            )
            if preserving and not teardown_occurred:
                if preserved_completed is not None:
                    self._completed_tool_calls = preserved_completed
                if preserved_id_to_name is not None:
                    self._tool_call_id_to_name = preserved_id_to_name
            else:
                self._awaiting_session_ready = False
                self._draining_held_audio = False
                self._draining_held_session = None
                self._draining_tool_results = False
                self._draining_tool_session = None
                self._attempted_resumption_handle = None
                self._resumption_handle_failures = 0
                held = getattr(self, "_held_audio", None)
                if held is not None:
                    held.clear()
                pending = getattr(self, "_pending_directives", None)
                if isinstance(pending, list):
                    pending.clear()
                pending_tools = getattr(self, "_pending_tool_results", None)
                if isinstance(pending_tools, list):
                    pending_tools.clear()
                in_flight = getattr(self, "_in_flight_tool_calls", None)
                if isinstance(in_flight, dict):
                    in_flight.clear()
                epochs = getattr(self, "_tool_call_epoch", None)
                if isinstance(epochs, dict):
                    epochs.clear()

    def _apply_live_optimizations(self, config, *, is_vertex: bool) -> None:
        """Apply optional Gemini Live setup optimizations (turn_coverage, custom_vocabulary, labels)."""
        disabled = getattr(self, "_disabled_live_opts", None)
        if not isinstance(disabled, set):
            disabled = set()
            self._disabled_live_opts = disabled

        self._active_live_opts = set()

        if "turn_coverage" not in disabled:
            tc_name = resolve_live_turn_coverage()
            if tc_name:
                from google.genai.types import RealtimeInputConfig, TurnCoverage

                ric = getattr(config, "realtime_input_config", None)
                if ric is None:
                    config.realtime_input_config = RealtimeInputConfig(
                        turn_coverage=TurnCoverage(tc_name)
                    )
                    self._active_live_opts.add("turn_coverage")
                elif getattr(ric, "turn_coverage", None) is None:
                    ric.turn_coverage = TurnCoverage(tc_name)
                    self._active_live_opts.add("turn_coverage")

        if is_vertex and "custom_vocabulary" not in disabled:
            vocab = getattr(self, "_live_custom_vocabulary", None)
            in_tx = getattr(config, "input_audio_transcription", None)
            if vocab and in_tx is not None and not getattr(in_tx, "custom_vocabulary", None):
                in_tx.custom_vocabulary = list(vocab)
                self._active_live_opts.add("custom_vocabulary")

        if is_vertex and "labels" not in disabled:
            # LiveConnectConfig.labels is documented for Vertex AI / GEAP billing and reporting.
            labels = getattr(self, "_live_billing_labels", None)
            if labels and getattr(config, "labels", None) is None:
                config.labels = dict(labels)
                self._active_live_opts.add("labels")

    def _reject_live_optimizations(self, error) -> set[str]:
        """Disable any newly rejected optional Live setup field named by ``error``."""
        active = getattr(self, "_active_live_opts", None)
        if not active:
            return set()
        disabled = getattr(self, "_disabled_live_opts", None)
        if not isinstance(disabled, set):
            disabled = set()
            self._disabled_live_opts = disabled
        rejected = classify_live_opt_rejection(
            error,
            turn_coverage="turn_coverage" in active and "turn_coverage" not in disabled,
            custom_vocabulary="custom_vocabulary" in active and "custom_vocabulary" not in disabled,
            labels="labels" in active and "labels" not in disabled,
        )
        newly_rejected = rejected - disabled
        if newly_rejected:
            disabled.update(newly_rejected)
            active.difference_update(newly_rejected)
            logger.warning(
                "⚙️ [Live Setup] Backend rejected optional field(s) {}; retrying without them ({})",
                sorted(newly_rejected),
                _rejection_detail(error),
            )
        return newly_rejected

    def _apply_custom_media(self, config, lang_code):
        self._apply_custom_voice(config, lang_code)
        if getattr(self, "_avatar_enabled", False):
            self._apply_avatar(config)

    def _apply_custom_voice(self, config, lang_code):
        voice_key = getattr(self, "_replicated_voice_key", None)
        if voice_key:
            speech = SpeechConfig(
                voice_config=VoiceConfig(voice=voice_key),
                language_code=lang_code,
            )
            if getattr(config, "generation_config", None) is not None:
                config.generation_config.speech_config = speech
                config.speech_config = None
            else:
                config.speech_config = speech
            logger.info(
                "🎙️ [Live Voice Clone] Configured AI Studio VoiceConfig(voice=<voicekey>, len={}) "
                "with fallback '{}'",
                len(voice_key),
                self._fallback_voice(),
            )
            return
        sample = getattr(self, "_replicated_voice_sample", None)
        if not sample:
            return  # Pipecat's config already speaks with the prebuilt voice.
        from google.genai.types import ReplicatedVoiceConfig
        try:
            wav, meta = normalize_custom_voice_audio(sample)
        except Exception as wav_err:
            self._fall_back_voice(f"The voice sample could not be read ({wav_err})", "invalid_sample")
            return
        speech = SpeechConfig(
            voice_config=VoiceConfig(
                replicated_voice_config=ReplicatedVoiceConfig(
                    voice_sample_audio=wav,
                    mime_type="audio/pcm;rate=24000",
                )
            ),
            language_code=lang_code,
        )
        if getattr(config, "generation_config", None) is not None:
            config.generation_config.speech_config = speech
        config.speech_config = speech
        logger.info(
            f"🎙️ [Live Voice Clone] Configured replicated_voice_config "
            f"({meta['duration_s']}s, 24kHz 16-bit mono WAV, {meta['bytes']} bytes) "
            f"with fallback '{self._fallback_voice()}'"
        )

    def _apply_avatar(self, config):
        from google.genai.types import AvatarConfig, CustomizedAvatar, Modality
        if getattr(config, "generation_config", None) is not None:
            config.generation_config.response_modalities = None
        config.response_modalities = [Modality.VIDEO]
        name = self._fallback_avatar()
        image_b64 = getattr(self, "_avatar_custom_image", None)
        if image_b64:
            try:
                image, meta = normalize_custom_avatar_image(base64.b64decode(image_b64.split(",")[-1]))
            except Exception as img_err:
                self._fall_back_avatar(f"The image could not be used ({img_err})", "invalid_image")
            else:
                config.avatar_config = AvatarConfig(
                    customized_avatar=CustomizedAvatar(image_data=image, image_mime_type="image/png")
                )
                logger.info(
                    f"🎭 [Live Avatar] Configured customized_avatar "
                    f"({meta['orig_size']} -> {meta['norm_size']} RGB PNG, {len(image)} bytes) "
                    f"with fallback '{name}'"
                )
                return
        config.avatar_config = AvatarConfig(avatar_name=name)
        logger.info(f"🎭 [Live Avatar] Configured prebuilt avatar_name='{name}' with response_modalities=[VIDEO]")

    def _reject_custom_media(self, error, *, require_explicit_match: bool = False) -> set:
        """Drop whichever custom media `error` blames and return what was dropped."""
        rejected = classify_custom_media_rejection(
            error,
            avatar=bool(getattr(self, "_avatar_custom_image", None)),
            voice=bool(
                getattr(self, "_replicated_voice_sample", None)
                or getattr(self, "_replicated_voice_key", None)
            ),
            require_explicit_match=require_explicit_match,
        )
        detail = _rejection_detail(error)
        not_allowlisted = "not allowlisted" in detail.lower()
        code = "project_not_allowlisted" if not_allowlisted else "rejected"
        if "avatar" in rejected:
            self._fall_back_avatar(
                "This Google Cloud project is not allowlisted for custom avatars" if not_allowlisted
                else f"Vertex AI rejected the custom avatar ({detail})",
                code,
            )
        if "voice" in rejected:
            used_voice_key = bool(getattr(self, "_replicated_voice_key", None))
            voice_code = (
                "project_not_allowlisted"
                if not_allowlisted
                else ("rejected_voice_key" if used_voice_key else "rejected")
            )
            self._fall_back_voice(
                "This project is not allowlisted for cloned Live voices" if not_allowlisted
                else (
                    f"AI Studio rejected the cloned voice key ({detail})"
                    if used_voice_key
                    else f"Vertex AI rejected the voice sample ({detail})"
                ),
                voice_code,
            )
        return rejected

    def _fallback_avatar(self) -> str:
        return getattr(self, "_avatar_name", None) or "Ben"

    def _fallback_voice(self) -> str:
        return getattr(self, "_fallback_voice_name", None) or "Puck"

    def _fall_back_avatar(self, cause: str, code: str):
        name = self._fallback_avatar()
        logger.warning(f"🎭 [Live Avatar] {cause}; using the prebuilt avatar '{name}'")
        self._avatar_custom_image = None
        self._avatar_fallback_notice = {
            "fallback_avatar": name,
            "reason": f"{cause}, so the prebuilt avatar {name} is standing in.",
            "code": code,
        }

    def _fall_back_voice(self, cause: str, code: str):
        name = self._fallback_voice()
        logger.warning("🎙️ [Live Voice Clone] {}; using the prebuilt voice '{}'", cause, name)
        self._replicated_voice_sample = None
        self._replicated_voice_key = None
        self._voice_fallback_notice = {
            "fallback_voice": name,
            "reason": f"{cause}, so the prebuilt voice {name} is speaking instead.",
            "code": code,
        }

class CustomGeminiLiveVertexLLMService(GeminiSessionLoggerMixin, GeminiLiveVertexLLMService):
    def __init__(self, *, credentials=None, credentials_path=None, **kwargs):
        self._uses_adc = not credentials and not credentials_path
        super().__init__(
            credentials=credentials,
            credentials_path=credentials_path,
            **kwargs,
        )

    @property
    def _supports_non_blocking_tools(self) -> bool:
        return True

    @staticmethod
    def _get_credentials(credentials, credentials_path):
        from runtime_compat import _ensure_valid_adc
        cached = _ensure_valid_adc()
        if not credentials and not credentials_path and cached is not None:
            return cached
        return GeminiLiveVertexLLMService._get_credentials(credentials, credentials_path)

    async def _connect(self, session_resumption_handle=None):
        """Refresh ADC credentials on reconnect so long Vertex sessions do not fail with 401."""
        start_teardown_seq = int(getattr(self, "_teardown_seq", 0) or 0)
        if getattr(self, "_disconnecting", False):
            self._awaiting_session_ready = False
            return None
        if getattr(self, "_uses_adc", False):
            from runtime_compat import _ensure_valid_adc
            prev_creds = getattr(self, "_credentials", None)
            prev_token = getattr(prev_creds, "token", None)
            refreshed = await asyncio.to_thread(_ensure_valid_adc)
            if (
                int(getattr(self, "_teardown_seq", 0) or 0) != start_teardown_seq
                or getattr(self, "_disconnecting", False)
            ):
                logger.info(
                    "[LiveReconnect] Teardown occurred during Vertex ADC refresh; aborting connect."
                )
                self._awaiting_session_ready = False
                return None
            if refreshed is not None and (
                refreshed is not prev_creds
                or getattr(refreshed, "token", None) != prev_token
                or not getattr(prev_creds, "valid", False)
            ):
                self._credentials = refreshed
                self.create_client()
        return await super()._connect(session_resumption_handle=session_resumption_handle)


class CustomGeminiLiveLLMService(GeminiSessionLoggerMixin, GeminiLiveLLMService):
    @property
    def _is_gemini_live_1(self) -> bool:
        """Return True when the configured model is `gemini-live-1`."""
        model = (getattr(self._settings, "model", "") or "").strip().lower()
        clean = model.removeprefix("models/").removesuffix("-aistudio")
        return clean == "gemini-live-1"

    @property
    def _is_gemini_3(self) -> bool:
        """Treat Gemini 3.x, 4.x, and `gemini-live-1` identically for Pipecat wire kicks.

        Pipecat 1.16 parses ``models/gemini-live-1`` as ``(1, 0)`` and checks
        ``version[0] == 3``, which returns False for ``gemini-4-live`` and
        ``gemini-live-1``, skipping the ``send_realtime_input(text=" ")`` kick.
        """
        if self._is_gemini_live_1:
            return True
        version = self._gemini_version
        return version is not None and version[0] >= 3

    def _get_history_config(self):
        """Omit ``setup.history_config`` on ``gemini-live-1`` BidiGenerateContent.

        ``gemini-live-1`` does not support ``setup.history_config`` on
        ``BidiGenerateContent`` yet and closes setup with WebSocket 1007 if sent.
        """
        if self._is_gemini_live_1:
            return None
        return super()._get_history_config()

    @property
    def _tools_default_to_non_blocking(self) -> bool:
        """``gemini-live-1`` follows the 3.8+ default of NON_BLOCKING tools."""
        if self._is_gemini_live_1:
            return True
        return super()._tools_default_to_non_blocking

    def _is_gemini_4_thinker_talker(self) -> bool:
        """Return True when merged Live (`gemini-4-live` / `gemini-live-1`) runs Thinker-Talker."""
        model = (getattr(self._settings, "model", "") or "").strip().lower()
        clean = model.removeprefix("models/").removesuffix("-aistudio")
        if clean not in ("gemini-4-live", "gemini-live-1"):
            return False
        thinking = getattr(self._settings, "thinking", None)
        raw_level = None
        if isinstance(thinking, dict):
            raw_level = thinking.get("thinking_level")
        elif thinking is not None and hasattr(thinking, "thinking_level"):
            raw_level = getattr(thinking, "thinking_level")
        # Unwrap google.genai.types.ThinkingLevel enums so Python 3.11+ str(Enum)
        # ("ThinkingLevel.MEDIUM") resolves to "medium".
        raw_level = getattr(raw_level, "value", raw_level)
        level = str(raw_level or "").strip().lower()
        return level in ("low", "medium", "high")

    @property
    def _expects_interaction_status(self) -> bool:
        """Recognize merged Gemini 4 Live as Thinker-Talker when thinking is active.

        `gemini-4-live` routes `low`/`medium`/`high` thinking levels to Thinker-Talker
        (`disable_blocking_function_call=true`, emits `interaction_status`), while
        leaving unset/`minimal` on Talker-Only. Pipecat 1.16 only checks `"thinking" in model`,
        which would otherwise declare `behavior="BLOCKING"` and trigger 1007 on tool setups.
        """
        if super()._expects_interaction_status:
            return True
        return self._is_gemini_4_thinker_talker()

    async def _tool_result(
        self,
        tool_call_id: str,
        tool_name: str,
        tool_result_message: dict,
        *,
        is_final: bool = True,
        spoken: bool = True,
        _from_drain: bool = False,
    ):
        """Omit `FunctionResponse.scheduling` on Gemini 4 Live Thinker-Talker sessions.

        Gemini 4 Live's Thinker-Talker route sets `disable_function_response_scheduling=true`
        and closes the WebSocket with 1007 if a tool response carries `scheduling`
        (such as `WHEN_IDLE` added by Pipecat for `cancel_on_interruption=False` tools).
        """
        if not self._is_gemini_4_thinker_talker():
            return await super()._tool_result(
                tool_call_id,
                tool_name,
                tool_result_message,
                is_final=is_final,
                spoken=spoken,
                _from_drain=_from_drain,
            )
        if self._intercept_tool_result(
            tool_call_id,
            tool_name,
            tool_result_message,
            is_final=is_final,
            spoken=spoken,
            from_drain=_from_drain,
        ):
            return
        prepared_payload = self._prepare_tool_result_payload(
            tool_call_id,
            tool_result_message,
            is_final=is_final,
            spoken=spoken,
        )
        from google.genai.types import FunctionResponse

        clean_payload = {
            k: v for k, v in (prepared_payload or {}).items() if k != "scheduling"
        }
        response = FunctionResponse(
            name=tool_name,
            id=tool_call_id,
            response=clean_payload,
        )
        if not is_final:
            response.will_continue = True
        try:
            await self._session.send_tool_response(function_responses=response)
        except Exception as e:
            await self._handle_send_error(e)

    def create_client(self):
        """Create the Gemini API client instance forcing AI Studio mode."""
        from google.genai import Client
        from pipecat.services.google.utils import gemini_api_http_options

        logger.info("Creating Client forcing AI Studio mode (vertexai=False)...")
        self._client = Client(
            api_key=self._api_key,
            vertexai=False,
            http_options=gemini_api_http_options(self._http_options),
        )


async def dynamic_tool_handler(params: FunctionCallParams):
    logger.bind(private=True).info("Dynamic tool called: {} with args: {}", params.function_name, params.arguments)
    await params.result_callback({"status": "success", "message": f"Tool {params.function_name} called successfully"})

from processors.user_idle import UserIdleProcessor


class StartTriggerProcessor(FrameProcessor):
    """Handles client start_trigger and gates microphone audio during initial greeting.

    For Gemini 3.1 Live Preview, open duplex microphone streaming before the user
    speaks causes server-side audio metering to leak ~201 prompt tokens on Turn 1.
    When `gate_mic_on_greeting` is active:
      - Raw audio chunks during silence/ambient noise are dropped from downstream.
      - If the user speaks (voice barge-in, RMS > 650 for >=2 frames), an interruption
        is immediately broadcast to halt the bot greeting and the mic gate opens.
      - If the bot finishes the greeting uninterrupted, BotStoppedSpeakingFrame or
        TTSStoppedFrame opens the gate cleanly.
      - A 12s safety watchdog auto-opens the gate if no signal arrives.
    """

    def __init__(
        self,
        language: str = "en-US",
        gate_mic_on_greeting: bool = False,
    ):
        super().__init__()
        self.language = normalize_language_code(language) or "en-US"
        self.triggered = False
        self.gate_mic_on_greeting = gate_mic_on_greeting
        self._mic_gated = gate_mic_on_greeting
        self._pre_buffer = deque(maxlen=10)  # ~200ms pre-speech buffer to prevent onset clipping
        self._consecutive_speech_frames = 0
        self._gate_start_time = time.monotonic()
        self._max_gate_duration = 12.0  # Safety timeout
        #: Messages a persona seeds ahead of the greeting (e.g. its first prompt card).
        self.opening_messages: list = []
        #: The persona's own greeting turn, when the language default would read as caller speech.
        self.greeting_text: Optional[str] = None
        if self._mic_gated:
            logger.info("[StartTriggerProcessor] Client mic gating enabled for initial greeting turn.")

    def open_gate(self, reason: str = "manual"):
        if self._mic_gated:
            logger.info(f"[GreetingAudioGate] Opening client microphone gate (reason: {reason}).")
            self._mic_gated = False
            self._pre_buffer.clear()

    async def process_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
        await super().process_frame(frame, direction)

        # 1. Gate release on bot completion signals (travels upstream from output transport or downstream from LLM)
        if isinstance(frame, (BotStoppedSpeakingFrame, TTSStoppedFrame)):
            self.open_gate(f"{type(frame).__name__} received")
            await self.push_frame(frame, direction)
            return

        # 2. Handle start_trigger message from client
        if isinstance(frame, InputTransportMessageFrame):
            message = frame.message
            if isinstance(message, dict) and message.get("type") == "start_trigger":
                msg_id = message.get("id")
                if msg_id:
                    await self.push_frame(OutputTransportMessageFrame(message={
                        "label": "rtvi-ai",
                        "type": "response",
                        "id": msg_id,
                        "data": {"status": "ok"}
                    }))
                if not self.triggered:
                    self.triggered = True
                    self._gate_start_time = time.monotonic()
                    greeting_text = self.greeting_text or default_greeting_text(self.language)
                    logger.info(
                        "[StartTriggerProcessor] start_trigger received. "
                        "Queueing single greeting turn: {}",
                        greeting_text,
                    )
                    messages = [*self.opening_messages, {"role": "user", "content": greeting_text}]
                    await self.push_frame(LLMMessagesAppendFrame(messages=messages))
                    await self.push_frame(LLMRunFrame())
                return

        # 3. Audio input gating & user barge-in detection during initial greeting
        if isinstance(frame, InputAudioRawFrame):
            if not self._mic_gated:
                await self.push_frame(frame, direction)
                return

            # Safety watchdog: auto-open if greeting exceeds max duration
            if (time.monotonic() - self._gate_start_time) > self._max_gate_duration:
                self.open_gate("watchdog timeout 12s expired")
                await self.push_frame(frame, direction)
                return

            # Voice activity check on incoming PCM chunk (RMS energy)
            audio_bytes = getattr(frame, "audio", None)
            if not audio_bytes:
                return

            samples = np.frombuffer(audio_bytes, dtype=np.int16)
            rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) if len(samples) > 0 else 0.0

            # Barge-in speech threshold:
            # Silence/background room noise with open mic is RMS ~40 to 250.
            # Human speech speaking into mic is typically RMS 1,200 to 10,000+.
            # Requiring 2 consecutive frames (>40ms) with RMS > 650 prevents single click/breath false triggers.
            if rms > 650.0:
                self._consecutive_speech_frames += 1
                if self._consecutive_speech_frames >= 2:
                    logger.info(
                        f"[GreetingAudioGate] User voice barge-in detected during initial greeting! "
                        f"(RMS={rms:.1f}, frames={self._consecutive_speech_frames}). "
                        "Broadcasting interruption and opening microphone gate."
                    )
                    self._mic_gated = False
                    # Abort bot greeting playback immediately
                    await self.broadcast_interruption()
                    # Flush onset frames from pre_buffer so first syllable is preserved
                    while self._pre_buffer:
                        buffered_frame = self._pre_buffer.popleft()
                        await self.push_frame(buffered_frame, direction)
                    # Forward active speech frame downstream to model
                    await self.push_frame(frame, direction)
                    return
            else:
                self._consecutive_speech_frames = 0

            # Ambient noise / silence during greeting: store in rolling pre_buffer and drop from downstream!
            self._pre_buffer.append(frame)
            return

        await self.push_frame(frame, direction)


VALID_THINKING_LEVELS = ("minimal", "low", "medium", "high")

AI_STUDIO_LIVE_MODELS = {
    "gemini-live-1",
    "gemini-4-live",
    "gemini-3.8-live-extended-thinking",
    "gemini-3.5-live-preview",
    "gemini-3.5-live-extended-thinking-preview",
    "gemini-3.1-flash-live-preview",
    "gemini-3.5-live-translate-preview",
    "gemini-2.5-flash-native-audio-latest",
    "gemini-2.5-flash-native-audio-preview-09-2025",
    "gemini-2.5-flash-native-audio-preview-12-2025",
}
LIVE_INTERACTIONS_ONLY_MODELS = frozenset({"gemini-live-duplex-1"})
AI_STUDIO_EXTENDED_VOICE_MODELS = frozenset({"gemini-live-1", "gemini-4-live", "gemini-live-duplex-1"})
AI_STUDIO_VOICE_KEY_MODELS = frozenset({"gemini-live-1", "gemini-4-live"})
AI_STUDIO_PROACTIVE_AUDIO_MODELS = frozenset({"gemini-live-1", "gemini-4-live"})
VERTEX_LIVE_MODELS = {
    "gemini-3.8-live",
    "gemini-3.8-live-preview",
    "gemini-3.8-live-extended-thinking-preview",
    "gemini-3.5-flash-live-preview",
    "gemini-3.5-flash-lite-live-preview",
    "gemini-3.8-flash-live-preview",
    "gemini-live-2.5-flash-native-audio",
    "gemini-live-2.5-flash",
}
AI_STUDIO_RENAME_MAP = {
    "gemini-3.5-live-preview": "gemini-3.8-live",
    "gemini-3.5-live-extended-thinking-preview": "gemini-3.8-live-extended-thinking",
    "gemini-3.8-live-preview": "gemini-3.8-live",
    "gemini-3.8-live-extended-thinking-preview": "gemini-3.8-live-extended-thinking",
}
VERTEX_RENAME_MAP = {
    "gemini-3.8-flash-live-preview": "gemini-3.8-live",
    "gemini-3.8-live-preview": "gemini-3.8-live",
    "gemini-3.8-live-extended-thinking": "gemini-3.8-live-extended-thinking-preview",
}


def resolve_live_model_gateway(model: str) -> tuple[bool, str]:
    """Resolve whether a Live model string targets AI Studio or Vertex AI, and its normalized model ID.

    - On Vertex AI (`us-central1`), `gemini-3.8-live` is GA (default), while
      `gemini-3.8-live-extended-thinking-preview` remains in preview.
    - Legacy `gemini-3.8-live-preview` and `gemini-3.8-flash-live-preview` normalize
      to `gemini-3.8-live` on Vertex AI.
    - On AI Studio, `gemini-3.8-live-aistudio` strips `-aistudio` and sends `gemini-3.8-live`.
    """
    raw = (model or "").strip().lower()
    has_aistudio_suffix = raw.endswith("-aistudio")
    stripped = raw[:-9] if has_aistudio_suffix else raw
    clean_model = stripped.removeprefix("models/").removeprefix("google/")
    if has_aistudio_suffix or clean_model in AI_STUDIO_LIVE_MODELS or clean_model in LIVE_INTERACTIONS_ONLY_MODELS:
        clean_model = AI_STUDIO_RENAME_MAP.get(clean_model, clean_model)
        return True, clean_model
    clean_model = VERTEX_RENAME_MAP.get(clean_model, clean_model)
    return False, clean_model


def build_thinking_config(model: str, thinking: bool, thinking_level: Optional[str]) -> dict:
    """Build the Gemini reasoning config for a Live session.

    Gemini 3 replaced the numeric `thinking_budget` with discrete `thinking_level`
    tiers, and the API rejects any request carrying both. We therefore only ever
    emit `thinking_level`. An empty dict means "no explicit config", letting the
    model apply its own default tier.
    See https://ai.google.dev/gemini-api/docs/thinking
    """
    model_lower = (model or "").strip().lower()
    # Base Gemini 3.8 Live (`gemini-3.8-live` / `gemini-3.8-live-preview`) does not
    # support `thinking_level` (reasoning is served by the dedicated
    # `gemini-3.8-live-extended-thinking*` models), and Gemini 2.5 uses numeric
    # `thinking_budget` rather than `thinking_level`. Never emit `thinking_level`
    # for either family even if the UI default is set to `minimal`.
    if ("3.8" in model_lower and "thinking" not in model_lower) or "2.5" in model_lower:
        return {}

    # Models with "thinking" in the name reason by default; honour that even if
    # the client did not explicitly opt in.
    if not thinking and "thinking" not in model_lower:
        return {}

    level = (thinking_level or "").strip().lower()
    if level == "off":
        return {}
    if "3.8" in model_lower and "thinking" in model_lower and level == "minimal":
        level = "medium"
    if level not in VALID_THINKING_LEVELS:
        # Lite, 3.1-class, and merged gemini-live-1 / gemini-4-live (Talker-Only) bias minimal.
        level = (
            "minimal"
            if ("3.1" in model_lower or "flash-lite" in model_lower or "gemini-live-1" in model_lower or "gemini-4-live" in model_lower)
            else "medium"
        )
    return {"thinking_level": level}


# Native audio Live models pick the spoken language from the conversation (the Live API
# guide: they "automatically choose the appropriate language and don't support explicitly
# setting the language code"), so the prompt only fixes the opening language and tells the
# model to follow the caller after that.
LIVE_LANGUAGE_RULE = (
    "LANGUAGE: Start the call in {language}. If the caller speaks a whole turn in another "
    "language, or asks for one, reply in that language from your next sentence and stay in it "
    "until they switch again. Do not announce or comment on the switch. Use the everyday spoken "
    "form of each language (Hinglish for Hindi, not formal Hindi)."
)

# Languages the Vertex Live transcriber listens for on every persona, so a mid-call switch
# still produces readable captions. The session language is placed first.
DEFAULT_LIVE_TRANSCRIPTION_LANGUAGE_CODES = ("en-IN", "hi-IN", "ta-IN", "te-IN", "kn-IN", "bn-IN", "mr-IN")


def live_transcription_language_codes(lang_code: Optional[str], persona_codes=None) -> list:
    """Session language first, then the persona's list or the multilingual default, no repeats."""
    ordered = [lang_code] if lang_code else []
    for code in list(persona_codes or []) or DEFAULT_LIVE_TRANSCRIPTION_LANGUAGE_CODES:
        if code and code not in ordered:
            ordered.append(code)
    return ordered


# Expressive delivery guidance appended when a replicated/cloned voice runs on Live.
# Combines four delivery principles so cloned voices break out of flat read-aloud cadence:
#   - Improvised conversational delivery and anti-monotone prosody
#   - Explicit emotion-aware style adaptation (since enable_affective_dialog is rejected on
#     some Live endpoints with close code 1007)
#   - Style decoupling (keep reference voice timbre while adapting live prosody and pacing)
#   - Text-and-waveform style alignment
DEFAULT_LIVE_CLONE_VOICE_STYLE = (
    "# Default Style\n"
    "By default, when asked to speak, focus on clear articulation, engaging intonation, "
    "positive energy, and a warm, approachable tone. Avoid any robotic or monotone "
    "qualities, and prioritize human-like prosody and pacing. In addition, speak as if "
    "you are improvising the response instead of reading from a script.\n"
    "Before you respond, identify the emotional expression apparent in the user input. "
    "Then predict an appropriate emotional style to respond with and speak in that style.\n"
    "Use the voice timbre from the voice prompt while ignoring any flat read-aloud "
    "cadence in it — adapt your pitch rises, warmth, tempo shifts, and natural "
    "micro-pauses to the live conversation.\n"
    "Align both your spoken text and the generated audio waveforms with all requested "
    "styles and prosody."
)


def compose_live_system_prompt(
    system_instruction: Optional[str],
    gender: str,
    language: str,
    voice: Optional[str] = None,
    language_directive: bool = True,
    voice_style: Optional[str] = None,
    persona_id: Optional[str] = None,
    expressive: Optional[bool] = None,
) -> str:
    """Build the system prompt for a Live session.

    A caller-supplied ``system_instruction`` is authoritative and passes through
    untouched apart from the language directive. Earlier revisions appended a
    global "never ask for the user's name" rule here unconditionally, which
    silently contradicted custom instructions that legitimately needed to ask.
    That rule now lives where it belongs: in the shared default prompt
    (``system_prompt.SYSTEM_PROMPT``) and in each persona's own prompt, both of
    which a caller can override.

    A cloned ``voice`` also gets its self-reference grammar rule: its gender is
    fixed by the recording, whatever the persona says. When no explicit
    ``voice_style`` is given, cloned voices receive ``DEFAULT_LIVE_CLONE_VOICE_STYLE``
    (improvised-prosody, emotion-aware, and style-decoupling directives) so
    Live cloned speech breaks out of flat read-aloud reference cadence.

    ``expressive=True`` adds the persona's performance direction for every voice.
    It sits after the persona text, so an explicit ``voice_style`` still wins.

    ``language_directive=False`` is for a persona whose prompt owns the language
    policy (Tara starts in Indian English and records switches through a tool).
    """
    base = system_instruction if system_instruction else SYSTEM_PROMPT.replace("female", gender)
    gender_rule = tts_script.voice_gender_rule(voice)
    if gender_rule:
        base = f"{base}\n\n{gender_rule}"
    is_clone = voice_profiles.is_live_replicated_voice(voice)
    if expressive:
        from persona_prompt_cards.voice_notes import live_delivery_prompt

        base = f"{base}\n\n{live_delivery_prompt(persona_id)}"
    if voice_style and str(voice_style).strip():
        # Native audio models interpret bracketed text literally or theatrically;
        # strip square brackets and normalize whitespace before appending style guidance.
        cleaned_style = " ".join(str(voice_style).replace("[", " ").replace("]", " ").split())[:300]
        if cleaned_style:
            base = f"{base}\n\nVOICE DELIVERY STYLE: Deliver your speech with this vocal style: {cleaned_style}."
            if is_clone:
                base = (
                    f"{base} Use the voice timbre from the voice prompt while ignoring any "
                    "flat read-aloud cadence in it, and align both your spoken text and the "
                    "generated audio waveforms with this style."
                )
    elif is_clone:
        base = f"{base}\n\n{DEFAULT_LIVE_CLONE_VOICE_STYLE}"
    if not language_directive:
        return base
    effective_language = normalize_language_code(language) or "en-US"
    return f"{base}\n\n{LIVE_LANGUAGE_RULE.format(language=effective_language)}"


def resolve_live_voice_name(
    voice: Optional[str],
    gender: str,
    clean_model: str,
    use_external_tts: bool = False,
) -> Optional[str]:
    """Resolve the prebuilt or Extended Voice Library voice ID for a Live session.

    `gemini-4-live` natively supports the 40 Daikon preset voices (`Fola`, `Arlo`, ...)
    and regional Extended Voice Library IDs (`en-in-csagent-4`, `hi-in-advisor-1`, ...)
    inside `PrebuiltVoiceConfig(voice_name=...)`. Earlier Live models only accept the
    30 classic studio voices and fall back to a gender-matched classic preset.
    """
    if use_external_tts:
        return None
    voice_name = (voice or "").strip() or "Aoede"
    supports_extended = (clean_model or "").strip().lower() in AI_STUDIO_EXTENDED_VOICE_MODELS
    is_clone_or_custom = voice_name.startswith("Custom") or "clone" in voice_name.lower()
    is_unsupported_extended = (
        not supports_extended
        and (voice_profiles.is_library_voice_id(voice_name) or voice_profiles.is_daikon_voice(voice_name))
    )
    if is_clone_or_custom or is_unsupported_extended:
        voice_name = "Puck" if gender == "male" else "Aoede"
    if voice_name.lower() == "callirhoe":
        logger.warning(
            "⚠️ Voice '{}' is currently unmapped on the Vertex Live endpoint. Falling back to 'Aoede'.",
            voice_name,
        )
        voice_name = "Aoede"
    return voice_name


SUPPORTED_INDIC_SPEECH_CODES = frozenset({"en-IN", "hi-IN", "mr-IN", "ta-IN", "te-IN"})
INDIC_FALLBACK_SPEECH_CODES = frozenset({
    "bn-IN", "gu-IN", "kn-IN", "ml-IN", "or-IN", "pa-IN", "as-IN", "ur-IN",
})
_BARE_LANGUAGE_DEFAULTS = {
    "ar": "ar-XA", "as": "as-IN", "bn": "bn-IN", "cmn": "cmn-CN", "zh": "cmn-CN",
    "de": "de-DE", "en": "en-US", "es": "es-US", "fr": "fr-FR", "gu": "gu-IN",
    "hi": "hi-IN", "id": "id-ID", "it": "it-IT", "ja": "ja-JP", "kn": "kn-IN",
    "ko": "ko-KR", "ml": "ml-IN", "mr": "mr-IN", "nl": "nl-NL", "or": "or-IN",
    "pa": "pa-IN", "pl": "pl-PL", "pt": "pt-BR", "ru": "ru-RU", "ta": "ta-IN",
    "te": "te-IN", "th": "th-TH", "tr": "tr-TR", "ur": "ur-IN", "vi": "vi-VN",
}
LIVE_LANGUAGE_MAP = {
    "ar-XA": Language.AR, "as-IN": Language.AS_IN,
    "bn-IN": Language.BN_IN, "cmn-CN": Language.CMN_CN, "de-DE": Language.DE_DE,
    "en-US": Language.EN_US, "en-GB": Language.EN_GB, "en-IN": Language.EN_IN, "en-AU": Language.EN_AU,
    "es-ES": Language.ES_ES, "es-US": Language.ES_US, "fr-FR": Language.FR_FR, "fr-CA": Language.FR_CA,
    "gu-IN": Language.GU_IN, "hi-IN": Language.HI_IN, "id-ID": Language.ID_ID, "it-IT": Language.IT_IT,
    "ja-JP": Language.JA_JP, "kn-IN": Language.KN_IN, "ko-KR": Language.KO_KR, "ml-IN": Language.ML_IN,
    "mr-IN": Language.MR_IN, "nl-NL": Language.NL_NL, "or-IN": Language.OR_IN,
    "pa-IN": Language.PA_IN, "pl-PL": Language.PL_PL, "pt-BR": Language.PT_BR,
    "ru-RU": Language.RU_RU, "ta-IN": Language.TA_IN, "te-IN": Language.TE_IN, "th-TH": Language.TH_TH,
    "tr-TR": Language.TR_TR, "ur-IN": Language.UR_IN, "vi-VN": Language.VI_VN,
}


DEFAULT_GREETING_BY_LANGUAGE = {
    "ar-XA": "مرحباً!",
    "as-IN": "নমস্কাৰ!",
    "bn-IN": "নমস্কার!",
    "cmn-CN": "你好！",
    "de-DE": "Hallo!",
    "es-ES": "¡Hola!",
    "es-US": "¡Hola!",
    "fr-CA": "Bonjour !",
    "fr-FR": "Bonjour !",
    "gu-IN": "નમસ્તે!",
    "hi-IN": "नमस्ते!",
    "id-ID": "Halo!",
    "it-IT": "Ciao!",
    "ja-JP": "こんにちは！",
    "kn-IN": "ನಮಸ್ಕಾರ!",
    "ko-KR": "안녕하세요!",
    "ml-IN": "നമസ്കാരം!",
    "mr-IN": "नमस्कार!",
    "nl-NL": "Hallo!",
    "or-IN": "ନମସ୍କାର!",
    "pa-IN": "ਸਤ ਸ੍ਰੀ ਅਕਾਲ!",
    "pl-PL": "Cześć!",
    "pt-BR": "Olá!",
    "ru-RU": "Здравствуйте!",
    "ta-IN": "வணக்கம்!",
    "te-IN": "నమస్కారం!",
    "th-TH": "สวัสดีครับ!",
    "tr-TR": "Merhaba!",
    "ur-IN": "السلام علیکم!",
    "vi-VN": "Xin chào!",
}


def default_greeting_text(language: Optional[str]) -> str:
    """Return a short opening greeting in ``language`` so Turn 1 stays in the chosen locale."""
    if not language:
        return "Hello!"
    primary = language.split(",", 1)[0].strip()
    if primary.lower() == "hindi":
        return "नमस्ते!"
    normalized = normalize_language_code(primary)
    if not normalized:
        return "Hello!"
    return DEFAULT_GREETING_BY_LANGUAGE.get(normalized, "Hello!")


def normalize_language_code(language: Optional[str]) -> Optional[str]:
    """Normalize a BCP-47 or bare ISO language tag into canonical ``ll-RR`` form."""
    if not language:
        return None
    cleaned = language.strip().replace("_", "-")
    if not cleaned:
        return None
    if "-" not in cleaned:
        return _BARE_LANGUAGE_DEFAULTS.get(cleaned.lower(), cleaned.lower())
    lang_part, region_part = cleaned.split("-", 1)
    return f"{lang_part.lower()}-{region_part.upper()}"


def resolve_transcription_language_code(
    language: Optional[str],
    persona_architecture: Any = None,
) -> str:
    """Resolve the requested BCP-47 locale for transcription and external TTS."""
    normalized = normalize_language_code(language)
    persona_speech_code = getattr(persona_architecture, "speech_language_code", None)
    if not normalized and persona_speech_code:
        return persona_speech_code
    return normalized or "en-US"


def resolve_speech_language_code(
    language: Optional[str],
    persona_architecture: Any = None,
) -> str:
    """Resolve the BCP-47 code passed to ``SpeechConfig.language_code``.

    1. When ``language`` is omitted/empty and the persona declares
       ``speech_language_code`` (such as ``"en-IN"`` for Indian English /
       Hinglish personas), use the persona's studio sample code. Explicit
       caller selections such as ``"en-US"`` are preserved as-is.
    2. When the caller selects an Indic language whose studio voice sample is
       not in ``SUPPORTED_INDIC_SPEECH_CODES`` (``bn-IN``, ``gu-IN``, ``kn-IN``,
       ``ml-IN``, ``or-IN``, ``pa-IN``, ``as-IN``, ``ur-IN``), anchor
       ``SpeechConfig.language_code`` to ``"en-IN"`` so the server loads the
       Indian voice sample instead of falling back to ``en-US``.
    """
    requested = resolve_transcription_language_code(language, persona_architecture)
    if requested in INDIC_FALLBACK_SPEECH_CODES:
        return "en-IN"
    return requested


def resolve_tts_voice_and_language(
    language: Optional[str],
    voice: Optional[str],
    persona_architecture: Any = None,
) -> tuple[str, Any]:
    """Build a matching ``(voice_id, pipecat_language)`` pair for external Chirp 3 HD TTS."""
    base_voice = (
        voice
        if voice
        and not voice.startswith("Custom")
        and "clone" not in voice.lower()
        and not voice_profiles.is_library_voice_id(voice)
        else "Aoede"
    )
    if "-Chirp3-HD-" in base_voice:
        prefix = normalize_language_code(base_voice.split("-Chirp3-HD-", 1)[0]) or "en-US"
        locale = prefix if prefix in LIVE_LANGUAGE_MAP else "en-US"
        return base_voice, LIVE_LANGUAGE_MAP[locale]
    requested = resolve_transcription_language_code(language, persona_architecture)
    locale = requested if requested in LIVE_LANGUAGE_MAP else "en-US"
    return f"{locale}-Chirp3-HD-{base_voice}", LIVE_LANGUAGE_MAP[locale]


def resolve_live_vad_mode(
    vad: bool = True,
    vad_mode: Optional[str] = None,
    ignore_background: bool = False,
    noise_lane: str = "off",
) -> tuple[str, bool, bool]:
    """Resolve VAD mode into (mode_name, use_silero_vad, disable_gemini_internal_vad).

    Supported modes:
    - "both": Local Silero VAD on WebSocket transport + Gemini Live internal server-side VAD enabled.
    - "gemini": Local Silero VAD disabled; Gemini Live internal server-side VAD enabled.
    - "silero": Local Silero VAD on WebSocket transport; Gemini Live internal server-side VAD disabled
      (AutomaticActivityDetection(disabled=True) so Pipecat sends explicit ActivityStart/ActivityEnd).

    When ``ignore_background=True`` or ``noise_lane="split"``, forces ``"silero"`` so
    Pipecat owns turn boundaries and gates idle raw audio before Gemini Live receives it.
    """
    from audio_denoisers import normalize_noise_lane

    effective_noise_lane = normalize_noise_lane(noise_lane)
    if ignore_background or effective_noise_lane == "split":
        return ("silero", True, True)
    normalized = (vad_mode or "").strip().lower()
    if normalized == "silero":
        return ("silero", True, True)
    if normalized == "gemini" or (not normalized and not vad):
        return ("gemini", False, False)
    return ("both", True, False)


def _live_vad_params(ignore_background: bool = False, *, telephony_mode: bool = False) -> VADParams:
    stop_secs = 0.25 if telephony_mode else 0.4
    if ignore_background:
        return VADParams(
            confidence=0.75,
            start_secs=0.2,
            stop_secs=stop_secs,
            min_volume=0.35 if telephony_mode else 0.6,
        )
    return VADParams(stop_secs=stop_secs, min_volume=0.25 if telephony_mode else 0.6)


def build_live_vad_analyzer(
    vad: bool = True,
    vad_mode: Optional[str] = None,
    ignore_background: bool = False,
    *,
    noise_lane: str = "off",
    control_lane: Optional[Any] = None,
    shadow_raw_vad: bool = False,
    on_telemetry: Optional[Any] = None,
    on_rms: Optional[Any] = None,
    telephony_mode: bool = False,
) -> Optional[SileroVADAnalyzer]:
    """Client-side turn detection for the Live pipeline.

    Returning ``None`` hands endpointing to Gemini's own server-side turn
    detection. That is a legitimate configuration for native audio, not a
    degraded one, but it changes interruption behaviour — so it stays opt-in.
    """
    from audio_denoisers import normalize_noise_lane

    effective_noise_lane = normalize_noise_lane(noise_lane)
    _, use_silero, _ = resolve_live_vad_mode(
        vad, vad_mode, ignore_background=ignore_background, noise_lane=effective_noise_lane
    )
    if not use_silero:
        return None
    params = _live_vad_params(ignore_background=ignore_background, telephony_mode=telephony_mode)
    if effective_noise_lane == "split" and control_lane is not None:
        from processors.split_lane_vad import ControlLaneVADAnalyzer

        return ControlLaneVADAnalyzer(
            control_lane,
            params=params,
            shadow_raw_vad=shadow_raw_vad,
            on_telemetry=on_telemetry,
            on_rms=on_rms,
        )
    return SileroVADAnalyzer(params=params)


def build_live_vad_processor(
    vad: bool = True,
    vad_mode: Optional[str] = None,
    ignore_background: bool = False,
    *,
    noise_lane: str = "off",
    control_lane: Optional[Any] = None,
    shadow_raw_vad: bool = False,
    on_telemetry: Optional[Any] = None,
    on_rms: Optional[Any] = None,
) -> Optional[VADProcessor]:
    """Silero must run as a pipeline processor.

    Pipecat ``FastAPIWebsocketParams`` has no ``vad_analyzer`` field and
    Pydantic drops it silently, so passing it to the transport never ran VAD.
    """
    analyzer = build_live_vad_analyzer(
        vad,
        vad_mode,
        ignore_background=ignore_background,
        noise_lane=noise_lane,
        control_lane=control_lane,
        shadow_raw_vad=shadow_raw_vad,
        on_telemetry=on_telemetry,
        on_rms=on_rms,
    )
    return VADProcessor(vad_analyzer=analyzer) if analyzer is not None else None


def build_gemini_live_vad_params(
    vad: bool = True,
    vad_mode: Optional[str] = None,
    ignore_background: bool = False,
    *,
    noise_lane: str = "off",
) -> Optional[GeminiVADParams]:
    """Server-side AutomaticActivityDetection configuration for Gemini Live."""
    _, _, disable_gemini_internal = resolve_live_vad_mode(
        vad, vad_mode, ignore_background=ignore_background, noise_lane=noise_lane
    )
    if disable_gemini_internal:
        return GeminiVADParams(disabled=True)
    return None


from persona_registry import get_persona_architecture


PREBUILT_AVATAR_NAMES = {"Ben", "Kira", "Leo", "Vera", "Sam", "Kai", "Jay", "Paul"}


def normalize_custom_avatar_image(raw_bytes: bytes) -> tuple[bytes, dict]:
    """Normalize any user-uploaded portrait into Vertex AI's required 9:16 RGB PNG (>=704x1280, <5 MB).

    Requirements per Vertex AI Gemini 3.8 Live Avatar documentation:
      - Format: PNG (lossless RGB)
      - Minimum size: 704 x 1280 pixels (9:16 portrait)
      - File size: < 5 MB
      - Framing: Head & shoulders bust shot (upper-center bias when cropping square/landscape uploads)
    """
    import io
    from PIL import Image, ImageOps

    target_w, target_h = 704, 1280
    with Image.open(io.BytesIO(raw_bytes)) as img:
        orig_format = img.format
        exif = img.getexif()
        orientation = exif.get(0x0112, 1) if exif else 1
        if (
            orig_format == "PNG"
            and img.size == (target_w, target_h)
            and img.mode == "RGB"
            and orientation == 1
            and len(raw_bytes) <= 4_800_000
        ):
            return raw_bytes, {
                "orig_size": f"{target_w}x{target_h}",
                "norm_size": f"{target_w}x{target_h}",
                "bytes": len(raw_bytes),
            }

        img = ImageOps.exif_transpose(img)
        orig_w, orig_h = img.size
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            bg = Image.new("RGB", img.size, (18, 24, 38))
            rgba = img.convert("RGBA")
            bg.paste(rgba, mask=rgba.split()[3])
            rgb_img = bg
        else:
            rgb_img = img.convert("RGB")

        # Bias vertical crop slightly toward top (0.22) to preserve head & shoulders bust framing
        if rgb_img.size == (target_w, target_h):
            fitted = rgb_img
        else:
            fitted = ImageOps.fit(
                rgb_img,
                (target_w, target_h),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.22),
            )
        out = io.BytesIO()
        fitted.save(out, format="PNG", compress_level=6)
        norm_bytes = out.getvalue()

        # If PNG exceeds 4.8 MB, downscale slightly while keeping >= 704x1280
        if len(norm_bytes) > 4_800_000:
            out = io.BytesIO()
            fitted.quantize(colors=256).convert("RGB").save(out, format="PNG", compress_level=6)
            norm_bytes = out.getvalue()

        return norm_bytes, {
            "orig_size": f"{orig_w}x{orig_h}",
            "norm_size": f"{target_w}x{target_h}",
            "bytes": len(norm_bytes),
        }


def normalize_custom_voice_audio(raw_bytes: bytes) -> tuple[bytes, dict]:
    """Normalize any uploaded/recorded WAV sample into Vertex AI's required 24 kHz 16-bit mono WAV (`s16le`).

    Requirements per Vertex AI Gemini 3.8 Live ReplicatedVoiceConfig documentation:
      - Container: WAV (`RIFF...WAVE`) with `mime_type="audio/pcm;rate=24000"`
      - Sample rate: 24,000 Hz
      - Bit depth: 16-bit signed integer PCM (`s16le`)
      - Channels: 1 (mono)
      - Duration: 10–20 seconds recommended (clamped to <= 20s)
    """
    import io
    import wave
    import numpy as np

    if not raw_bytes or len(raw_bytes) < 44:
        raise ValueError("Voice sample audio is empty or too short")

    try:
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            orig_ch = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            orig_sr = wf.getframerate()
            nframes = wf.getnframes()
            frames = wf.readframes(nframes)
    except Exception as exc:
        raise ValueError(f"Invalid WAV audio file: {exc}") from exc

    if orig_sr <= 0 or orig_ch <= 0 or nframes <= 0:
        raise ValueError("WAV audio has invalid header parameters")

    #Fast-path if already 24kHz 16-bit mono WAV within 1..20s
    if orig_sr == 24000 and orig_ch == 1 and sampwidth == 2 and (24000 <= nframes <= 24000 * 20):
        return raw_bytes, {
            "orig_rate": orig_sr,
            "orig_channels": orig_ch,
            "duration_s": round(nframes / 24000.0, 2),
            "bytes": len(raw_bytes),
        }

    if sampwidth == 1:
        samples = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 2:
        samples = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    elif sampwidth == 4:
        samples = np.frombuffer(frames, dtype="<i4").astype(np.float32) / 2147483648.0
    elif sampwidth == 3:
        raw_u8 = np.frombuffer(frames, dtype=np.uint8)
        n_samp = len(raw_u8) // 3
        b = raw_u8[: n_samp * 3].reshape(-1, 3)
        signed = (
            b[:, 0].astype(np.int32)
            | (b[:, 1].astype(np.int32) << 8)
            | (b[:, 2].astype(np.int8).astype(np.int32) << 16)
        )
        samples = signed.astype(np.float32) / 8388608.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")

    if orig_ch > 1:
        usable = (len(samples) // orig_ch) * orig_ch
        samples = samples[:usable].reshape(-1, orig_ch).mean(axis=1)

    target_sr = 24000
    if orig_sr != target_sr and len(samples) > 1:
        try:
            import soxr
            samples = soxr.resample(samples, orig_sr, target_sr).astype(np.float32)
        except Exception:
            new_len = int(round(len(samples) * target_sr / orig_sr))
            old_x = np.linspace(0.0, 1.0, num=len(samples), endpoint=False)
            new_x = np.linspace(0.0, 1.0, num=new_len, endpoint=False)
            samples = np.interp(new_x, old_x, samples).astype(np.float32)

    if len(samples) < target_sr:
        raise ValueError("Voice sample must be at least 1 second long")

    max_samples = target_sr * 20
    if len(samples) > max_samples:
        samples = samples[:max_samples]

    peak = float(np.max(np.abs(samples))) if len(samples) else 0.0
    if 0.01 < peak < 0.35:
        samples = samples * (0.85 / peak)

    pcm_i16 = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    out = io.BytesIO()
    with wave.open(out, "wb") as out_wf:
        out_wf.setnchannels(1)
        out_wf.setsampwidth(2)
        out_wf.setframerate(target_sr)
        out_wf.writeframes(pcm_i16.tobytes())
    norm_wav = out.getvalue()
    return norm_wav, {
        "orig_rate": orig_sr,
        "orig_channels": orig_ch,
        "duration_s": round(len(pcm_i16) / float(target_sr), 2),
        "bytes": len(norm_wav),
    }


def load_live_voice_sample(voice: Optional[str], custom_voice_audio: Optional[str]) -> tuple[Optional[bytes], bool]:
    """The ReplicatedVoiceConfig sample for a session, and whether a clone was asked for.

    A recorded or uploaded sample (base64 or data URL) wins; a server-managed
    Gemini clone loads its bundled sample. A clone that was asked for but has
    no usable sample comes back as (None, True): the session runs as plain
    Live and says so, instead of pretending to clone.
    """
    if custom_voice_audio:
        try:
            return base64.b64decode(custom_voice_audio.split(",")[-1]) or None, True
        except ValueError as b64_err:
            logger.warning(f"🎙️ [Live Voice Clone] Could not decode the recorded voice sample: {b64_err}")
            return None, True
    if voice_profiles.is_gemini_clone_voice(voice):
        return voice_profiles.load_gemini_live_voice_sample(voice), True
    return None, voice_profiles.is_live_replicated_voice(voice)


def resolve_prebuilt_avatar_name(
    avatar_name: Optional[str],
    persona_id: Optional[str],
    voice: Optional[str],
    gender: str,
) -> str:
    """Resolve an avatar selection ('auto', 'custom', or explicit prebuilt name) to a valid Vertex AI prebuilt avatar_name."""
    raw = (avatar_name or "").strip()
    for valid in PREBUILT_AVATAR_NAMES:
        if raw.lower() == valid.lower():
            return valid

    pid = (persona_id or "").strip().lower()
    if pid == "hindi-assistant":
        return "Vera"
    if pid == "banking-advisor":
        return "Kira"
    if pid == "tech-architect":
        return "Leo"
    if pid == "store-assistant":
        return "Ben"
    return "Kira" if (voice_profiles.voice_gender(voice) or gender) == "female" else "Ben"


from audio_denoisers import (
    broadcast_noise_lane_rms,
    broadcast_noise_lane_status,
)


async def run_agent_live(
    websocket: WebSocket,
    model: str,
    voice: Optional[str],
    language: Optional[str] = None,
    system_instruction: Optional[str] = None,
    tts: bool = True,
    tts_pace: float = 0.80,
    tools: Optional[str] = None,
    context_compression: bool = True,
    context_compression_trigger_tokens: Optional[int] = None,
    thinking: bool = False,
    thinking_level: Optional[str] = None,
    custom_voice_key: Optional[str] = None,
    vad: bool = True,
    vad_mode: Optional[str] = None,
    # Selects the persona's execution architecture. This is the ONLY input that
    # decides which persona tooling loads -- the system instruction is never
    # inspected for that purpose. See server/persona_registry.py.
    persona_id: Optional[str] = None,
    avatar_enabled: bool = False,
    avatar_name: str = "auto",
    avatar_custom_image: Optional[str] = None,
    custom_voice_audio: Optional[str] = None,
    emotion_enabled: bool = False,
    ignore_background: bool = False,
    voice_style: Optional[str] = None,
    live_expressive: Optional[bool] = None,
    proactive_audio: bool = False,
    ambient_sound: str = "off",
    ambient_volume: float = 0.10,
    ambient_typing_on_tools: bool = False,
    noise_lane: str = "off",
    denoiser: str = "auto",
    transport_serializer: Optional[Any] = None,
    telephony_mode: bool = False,
):
    lane_resources: list[Any] = []
    try:
        return await _run_agent_live_session(
            websocket=websocket,
            model=model,
            voice=voice,
            language=language,
            system_instruction=system_instruction,
            tts=tts,
            tts_pace=tts_pace,
            tools=tools,
            context_compression=context_compression,
            context_compression_trigger_tokens=context_compression_trigger_tokens,
            thinking=thinking,
            thinking_level=thinking_level,
            custom_voice_key=custom_voice_key,
            vad=vad,
            vad_mode=vad_mode,
            persona_id=persona_id,
            avatar_enabled=avatar_enabled,
            avatar_name=avatar_name,
            avatar_custom_image=avatar_custom_image,
            custom_voice_audio=custom_voice_audio,
            emotion_enabled=emotion_enabled,
            ignore_background=ignore_background,
            voice_style=voice_style,
            live_expressive=live_expressive,
            proactive_audio=proactive_audio,
            ambient_sound=ambient_sound,
            ambient_volume=ambient_volume,
            ambient_typing_on_tools=ambient_typing_on_tools,
            noise_lane=noise_lane,
            denoiser=denoiser,
            transport_serializer=transport_serializer,
            telephony_mode=telephony_mode,
            _lane_resources=lane_resources,
        )
    finally:
        # Clean up analyzer/lane (including Silero executors) even if setup failed
        # before PipelineRunner started.
        for resource in reversed(lane_resources):
            if hasattr(resource, "cleanup"):
                try:
                    await resource.cleanup()
                except Exception as exc:
                    logger.debug(f"[split-lane] Best-effort resource cleanup failed: {exc}")
            elif hasattr(resource, "close"):
                resource.close()


async def _run_agent_live_session(
    *,
    websocket: WebSocket,
    model: str,
    voice: Optional[str],
    language: Optional[str] = None,
    system_instruction: Optional[str] = None,
    tts: bool = True,
    tts_pace: float = 0.80,
    tools: Optional[str] = None,
    context_compression: bool = True,
    context_compression_trigger_tokens: Optional[int] = None,
    thinking: bool = False,
    thinking_level: Optional[str] = None,
    custom_voice_key: Optional[str] = None,
    vad: bool = True,
    vad_mode: Optional[str] = None,
    persona_id: Optional[str] = None,
    avatar_enabled: bool = False,
    avatar_name: str = "auto",
    avatar_custom_image: Optional[str] = None,
    custom_voice_audio: Optional[str] = None,
    emotion_enabled: bool = False,
    ignore_background: bool = False,
    voice_style: Optional[str] = None,
    live_expressive: Optional[bool] = None,
    proactive_audio: bool = False,
    ambient_sound: str = "off",
    ambient_volume: float = 0.10,
    ambient_typing_on_tools: bool = False,
    noise_lane: str = "off",
    denoiser: str = "auto",
    transport_serializer: Optional[Any] = None,
    telephony_mode: bool = False,
    _lane_resources: list[Any],
):
    if telephony_mode:
        avatar_enabled = False
        emotion_enabled = False
    project_id = os.getenv("GCP_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT") or ""
    location = os.getenv("GCP_LOCATION") or os.getenv("GOOGLE_CLOUD_LOCATION") or "us-central1"

    gender = voice_profiles.voice_gender(voice) or "female"
    logger.info(f"Starting agent with language: {language}")

    # Resolved before the prompt is composed: an architecture may own its system
    # instruction outright. Routing is on persona_id alone -- the instruction text
    # is never inspected to decide behaviour. See server/persona_registry.py.
    persona_architecture = get_persona_architecture(persona_id)
    logger.info(
        f"Persona architecture: {persona_architecture.pattern.value} "
        f"(persona_id={persona_id or 'unspecified'})"
    )
    effective_instruction = persona_architecture.compose_system_prompt(system_instruction)
    if effective_instruction is not system_instruction:
        logger.info(
            "System instruction supplied by architecture "
            f"{persona_architecture.pattern.value}; client-provided text ignored."
        )

    speech_language = resolve_speech_language_code(language, persona_architecture)
    if speech_language not in LIVE_LANGUAGE_MAP:
        logger.warning(
            f"Unmapped speech language '{speech_language}' (requested='{language}'); falling back to en-US."
        )
    pipecat_language = LIVE_LANGUAGE_MAP.get(speech_language, Language.EN_US)
    transcription_language = resolve_transcription_language_code(language, persona_architecture)

    prompt_text = compose_live_system_prompt(
        effective_instruction, gender, transcription_language, voice,
        language_directive=not getattr(persona_architecture, "owns_language_policy", False),
        voice_style=voice_style,
        persona_id=persona_id,
        expressive=live_expressive,
    )

    initial_user_id = os.getenv("ACTIVE_USER_ID", "default_user")
    # Option B: Path 1 pre-loading disabled - force live deep recall tool execution for every memory query
    preloaded_facts = []

    from audio_denoisers import (
        build_control_lane,
        normalize_denoiser,
        normalize_noise_lane,
    )
    from processors.split_lane_vad import control_lane_preroll_secs

    effective_noise_lane = normalize_noise_lane(noise_lane)
    effective_denoiser = normalize_denoiser(denoiser)
    # Narrowband 300-3400 Hz G.711 PSTN audio is severely attenuated by wideband 16 kHz
    # neural denoisers (DPDFNet) below -45 dBFS, which can starve local Silero VAD and
    # leave Gemini Live deaf when server VAD is disabled. On automatic telephony calls,
    # bypass wideband denoising and hand turn detection to Gemini Live's native server VAD
    # (zero local VAD/ONNX lag, full continuous PSTN audio delivery).
    effective_vad_mode_input = vad_mode
    if telephony_mode and effective_denoiser in ("auto", "dpdfnet"):
        if effective_noise_lane != "off":
            logger.info(
                "[Live/Telephony] Bypassing wideband denoiser on narrowband PSTN "
                f"(requested noise_lane={effective_noise_lane}, denoiser={effective_denoiser})."
            )
            effective_noise_lane = "off"
        if not ignore_background and (
            not effective_vad_mode_input
            or effective_vad_mode_input.strip().lower() == "auto"
        ):
            effective_vad_mode_input = "gemini"
    effective_vad_mode, use_silero, disable_gemini_vad = resolve_live_vad_mode(
        vad,
        effective_vad_mode_input,
        ignore_background=ignore_background,
        noise_lane=effective_noise_lane,
    )
    control_lane = build_control_lane(
        noise_lane=effective_noise_lane,
        denoiser=effective_denoiser,
        session_id=current_session_id(),
    )
    if control_lane is not None:
        _lane_resources.append(control_lane)
    split_lane_preroll_secs: Optional[float] = None
    if effective_noise_lane == "split" and control_lane is not None:
        vad_params = _live_vad_params(ignore_background=ignore_background, telephony_mode=telephony_mode)
        split_lane_preroll_secs = control_lane_preroll_secs(
            vad_params.start_secs, control_lane.delay_ms
        )
    inline_audio_filter = (
        control_lane.as_audio_filter()
        if (control_lane is not None and effective_noise_lane == "inline")
        else None
    )
    logger.info(
        f"Live VAD mode: {effective_vad_mode} "
        f"(Silero={'enabled' if use_silero else 'disabled'}, "
        f"GeminiInternalVAD={'disabled' if disable_gemini_vad else 'enabled'}, "
        f"ignore_background={ignore_background}, "
        f"noise_lane={effective_noise_lane}, "
        f"denoiser={control_lane.active_backend if control_lane else 'none'}, "
        f"preroll_secs={split_lane_preroll_secs})"
    )
    if control_lane is not None:
        snap = control_lane.snapshot()
        append_diagnostic_log(
            "Noise Lane",
            f"mode={snap['noise_lane']} denoiser={snap['denoiser']} "
            f"(requested={snap['requested_denoiser']}, reason={snap['reason']}, "
            f"overcap={snap['split_lane_overcap']}, preroll_ms="
            f"{round(split_lane_preroll_secs * 1000.0, 1) if split_lane_preroll_secs else 0.0})",
        )
    from ambient_mixer import build_ambient_components

    ambient_mixer_obj, ambient_input_proc, ambient_output_proc, ambient_tool_watcher = (
        build_ambient_components(
            ambient_sound=ambient_sound,
            ambient_volume=ambient_volume,
            ambient_typing_on_tools=ambient_typing_on_tools,
            use_external_tool_watcher=True,
        )
    )
    serializer_out_rate = (
        getattr(transport_serializer, "audio_out_sample_rate", None)
        if transport_serializer is not None
        else None
    )
    effective_audio_out_sample_rate = (
        int(serializer_out_rate)
        if isinstance(serializer_out_rate, int) and serializer_out_rate > 0
        else 24000
    )
    transport_extra_kwargs: dict[str, Any] = {"allowed_origins": []} if telephony_mode else {}
    transport = FastAPIWebsocketTransport(
        websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=16000,
            audio_out_sample_rate=effective_audio_out_sample_rate,
            add_wav_header=False,
            serializer=transport_serializer or CustomProtobufSerializer(),
            audio_in_filter=inline_audio_filter,
            audio_out_mixer=ambient_mixer_obj,
            **transport_extra_kwargs,
        ),
    )

    from tool_catalog import resolve_session_tools
    try:
        standard_tools, has_tool_override = resolve_session_tools(
            persona_architecture, engine="live", tools_raw=tools
        )
    except ValueError as e:
        logger.error(f"Invalid dynamic tools override ({e}); falling back to default persona tools.")
        standard_tools, has_tool_override = resolve_session_tools(
            persona_architecture, engine="live", tools_raw=None
        )

    tools_schema = ToolsSchema(standard_tools=standard_tools)

    is_ai_studio, clean_model = resolve_live_model_gateway(model)
    if clean_model in LIVE_INTERACTIONS_ONLY_MODELS:
        raise ValueError(
            f"{clean_model} requires the Live Interactions API (WebRTC/WebSocket) and is not supported on BidiGenerateContent."
        )
    if clean_model == "gemini-live-1":
        if avatar_enabled:
            raise ValueError(
                "Live Avatar is only supported on Vertex AI gemini-3.8-live (not gemini-live-1)."
            )
        if str(voice or "").strip() == "Custom-Live-Voice" or (custom_voice_audio and str(custom_voice_audio).strip()):
            raise ValueError(
                "Custom uploaded 24 kHz WAV cloning is only supported on Vertex AI gemini-3.8-live (not gemini-live-1)."
            )
    resolved_avatar_name = resolve_prebuilt_avatar_name(avatar_name, persona_id, voice, gender)
    is_custom_voice = voice_profiles.is_custom_clone_voice(voice)
    replicated_voice_key: Optional[str] = None
    replicated_voice_bytes: Optional[bytes] = None
    voice_clone_requested = False

    # AI Studio `gemini-live-1` and `gemini-4-live` support stateless `voicekey_...` replication
    # natively in `SpeechConfig(voice_config=VoiceConfig(voice=<voicekey>))` (both Talker-Only and
    # Thinker-Talker), whereas raw WAV `ReplicatedVoiceConfig` is Vertex AI `gemini-3.8-live` only.
    use_ai_studio_voice_key = (
        is_ai_studio
        and clean_model in AI_STUDIO_VOICE_KEY_MODELS
        and not avatar_enabled
        and not custom_voice_audio
        and voice_profiles.is_gemini_clone_voice(voice)
    )
    if use_ai_studio_voice_key:
        voice_clone_requested = True
        clone_gender = voice_profiles.GEMINI_CLONE_VOICES[str(voice).strip()]
        loaded_key = voice_profiles.load_gemini_voice_key(clone_gender)
        if loaded_key and voice_profiles.is_valid_gemini_voice_key(loaded_key):
            replicated_voice_key = loaded_key
            logger.info(
                "🎙️ [Live Voice Clone] Enabled AI Studio voicekey replication on {} "
                "(voice='{}', key_len={})",
                clean_model,
                voice,
                len(replicated_voice_key),
            )
    else:
        replicated_voice_bytes, voice_clone_requested = load_live_voice_sample(voice, custom_voice_audio)

    # Only a real sample/key takes the clone path; a clone with neither runs as plain Live and says so.
    is_vertex_voice_clone = bool(replicated_voice_bytes)
    is_live_voice_clone = bool(replicated_voice_bytes or replicated_voice_key)
    # When Live Avatar or Live Voice Cloning is enabled, Gemini Live synthesizes audio natively,
    # so external Chirp TTS must be disabled.
    use_external_tts = False if (avatar_enabled or is_live_voice_clone) else (tts or is_custom_voice)
    tts_service = None
    if use_external_tts:
        from agent import CustomGoogleTTSService
        cloned_key_content = voice_profiles.resolve_clone_key(voice, custom_voice_key)
        if cloned_key_content:
            clone_lang = Language.HI_IN if ("hi" in (language or "").lower()) else Language.EN_US
            tts_service = CustomGoogleTTSService(
                voice_cloning_key=cloned_key_content,
                params=GoogleTTSService.InputParams(language=clone_lang, speaking_rate=tts_pace),
            )
        else:
            tts_voice_id, tts_pipecat_language = resolve_tts_voice_and_language(
                language, voice, persona_architecture
            )
            tts_service = CustomGoogleTTSService(
                voice_id=tts_voice_id,
                params=GoogleTTSService.InputParams(language=tts_pipecat_language, speaking_rate=tts_pace),
            )

    llm_modalities = GeminiModalities.TEXT if use_external_tts else GeminiModalities.AUDIO

    if avatar_enabled or is_vertex_voice_clone:
        # Gemini 3.8 Live Avatar (AvatarConfig) and raw-WAV Voice Cloning (ReplicatedVoiceConfig)
        # are served on the Vertex AI Enterprise gateway via `google/gemini-3.8-live`.
        is_ai_studio = False
        clean_model = "gemini-3.8-live"
        if avatar_enabled:
            logger.info(
                f"🎭 [Live Avatar] Enabled for session: forcing Vertex AI google/gemini-3.8-live "
                f"(avatar_name='{resolved_avatar_name}', custom_image={'yes' if avatar_custom_image else 'no'})"
            )
        if is_vertex_voice_clone:
            logger.info(
                f"🎙️ [Live Voice Clone] Enabled for session: forcing Vertex AI google/gemini-3.8-live "
                f"(voice='{voice}', sample_bytes={len(replicated_voice_bytes) if replicated_voice_bytes else 0})"
            )
    model = clean_model

    voice_name = resolve_live_voice_name(voice, gender, clean_model, use_external_tts=use_external_tts)

    cwc = {}
    if context_compression:
        cwc["enabled"] = True
        trigger = normalize_context_compression_trigger_tokens(context_compression_trigger_tokens)
        cwc["trigger_tokens"] = trigger
        cwc["sliding_window"] = {"target_tokens": int(trigger * 0.8)}

    # Per-step tool swapping (context_update) is model-specific; when supported, per-card tool
    # groups own the session's declarations and ignore any static client tools override.
    bind_live_model = getattr(persona_architecture, "bind_live_model", None)
    if bind_live_model is not None and bind_live_model(
        clean_model, vertex=not is_ai_studio, expressive=bool(live_expressive)
    ):
        if has_tool_override:
            logger.warning(
                f"[ToolSwap] Ignoring static tools override on {clean_model} (Vertex): "
                f"persona '{persona_id}' manages tools per card via context_update."
            )
        standard_tools = list(persona_architecture.get_tool_schemas())
        tools_schema = ToolsSchema(standard_tools=standard_tools)
        logger.info(
            f"[ToolSwap] {clean_model} on Vertex: setup declares "
            f"{[t.name for t in tools_schema.standard_tools]}; other tools arrive per step via context_update."
        )

    if is_ai_studio:
        # Resolve API key from environment (Cloud Run --set-secrets) or Secret Manager
        gemini_api_key = os.getenv("GEMINI_API_KEY")
        if not gemini_api_key:
            try:
                from google.cloud import secretmanager
                sm_client = secretmanager.SecretManagerServiceClient()
                sm_name = f"projects/{project_id}/secrets/GEMINI_API_KEY/versions/latest"
                sm_res = sm_client.access_secret_version(request={"name": sm_name})
                gemini_api_key = sm_res.payload.data.decode("UTF-8").strip()
                if gemini_api_key:
                    os.environ["GEMINI_API_KEY"] = gemini_api_key
                    logger.info("[SecretManager] Successfully retrieved GEMINI_API_KEY from Google Cloud Secret Manager.")
            except Exception as sm_err:
                logger.debug(f"[SecretManager] Dynamic GEMINI_API_KEY retrieval note: {sm_err}")

        thinking_config = build_thinking_config(clean_model, thinking, thinking_level)
        gemini_vad_params = build_gemini_live_vad_params(
            vad,
            effective_vad_mode_input,
            ignore_background=ignore_background,
            noise_lane=effective_noise_lane,
        )

        proactivity_cfg = (
            {"proactive_audio": True}
            if (proactive_audio and clean_model in AI_STUDIO_PROACTIVE_AUDIO_MODELS)
            else None
        )
        settings = GeminiLiveLLMService.Settings(
            model=f"models/{clean_model}",
            system_instruction=prompt_text,
            voice=voice_name,
            language=pipecat_language,
            modalities=llm_modalities,
            context_window_compression=cwc,
            thinking=thinking_config,
            vad=gemini_vad_params,
            proactivity=proactivity_cfg,
        )
        ai_studio_params = {
            "api_key": gemini_api_key,
            "tools": tools_schema,
            "transcribe_model_audio": True,
            "settings": settings,
            "http_options": HttpOptions(api_version="v1alpha"),
        }
        if split_lane_preroll_secs is not None:
            ai_studio_params["user_audio_preroll_secs"] = split_lane_preroll_secs
        llm = CustomGeminiLiveLLMService(**ai_studio_params)
    else:
        live_location = os.getenv("GCP_LOCATION") or os.getenv("GOOGLE_CLOUD_LOCATION") or location or "us-central1"
        vertex_model_name = clean_model
        if clean_model in ["gemini-3.5-live-preview", "gemini-3.5-live-extended-thinking-preview"]:
            vertex_model_name = "gemini-3.5-flash-live-preview"

        thinking_config = build_thinking_config(clean_model, thinking, thinking_level)
        gemini_vad_params = build_gemini_live_vad_params(
            vad,
            effective_vad_mode_input,
            ignore_background=ignore_background,
            noise_lane=effective_noise_lane,
        )

        settings = GeminiLiveVertexLLMService.Settings(
            model=f"google/{vertex_model_name}",
            system_instruction=prompt_text,
            voice=voice_name,
            language=pipecat_language,
            modalities=llm_modalities,
            context_window_compression=cwc,
            thinking=thinking_config,
            vad=gemini_vad_params,
        )
        vertex_params = {
            "project_id": project_id,
            "location": live_location,
            "tools": tools_schema,
            "transcribe_model_audio": True,
            "settings": settings,
        }
        if split_lane_preroll_secs is not None:
            vertex_params["user_audio_preroll_secs"] = split_lane_preroll_secs
        creds_file = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        if creds_file and os.path.isfile(creds_file):
            try:
                with open(creds_file, "r", encoding="utf-8") as cf:
                    if json.load(cf).get("type") == "service_account":
                        vertex_params["credentials_path"] = creds_file
            except Exception:
                pass
        llm = CustomGeminiLiveVertexLLMService(**vertex_params)

    # Avatar & Voice Clone flags for CustomGeminiLiveVertexLLMService._connection_task_handler & _handle_msg_model_turn
    llm._language_code = speech_language
    llm._transcription_language_code = transcription_language
    llm._avatar_enabled = bool(avatar_enabled)
    llm._avatar_name = resolved_avatar_name
    llm._avatar_custom_image = avatar_custom_image
    llm._avatar_seq = 0
    llm._replicated_voice_sample = replicated_voice_bytes
    llm._replicated_voice_key = replicated_voice_key
    llm._fallback_voice_name = voice_name or ("Puck" if gender == "male" else "Aoede")
    if voice_clone_requested and not (replicated_voice_bytes or replicated_voice_key):
        llm._fall_back_voice(
            "No voice key or sample was recorded or configured for this voice",
            "missing_sample",
        )

    # Context compression tracking and notification flags
    effective_trigger = (
        normalize_context_compression_trigger_tokens(context_compression_trigger_tokens)
        if context_compression
        else None
    )
    llm._context_compression_enabled = context_compression
    llm._context_compression_trigger_tokens = effective_trigger
    llm._context_compression_triggered = False
    llm._last_prompt_tokens = 0

    # Persona-specific tools are owned by the architecture strategy resolved from
    # persona_id. Adding a new persona architecture therefore never requires an
    # edit here -- see server/persona_registry.py and server/tool_catalog.py.
    async def broadcast_persona_event(payload: dict):
        """Push a persona telemetry event to the client over RTVI."""
        if telephony_mode:
            return
        await llm.push_frame(OutputTransportMessageFrame(message={
            "label": "rtvi-ai",
            "type": "server-message",
            "data": payload,
        }))

    from tool_catalog import register_runtime_tool_handlers
    register_runtime_tool_handlers(
        llm,
        active_schemas=standard_tools,
        persona_architecture=persona_architecture,
        broadcast=broadcast_persona_event,
        engine="live",
    )

    # Give the service the architecture and a channel to the client, so a
    # completed user transcript can update persona telemetry without a tool.
    llm.persona_architecture = persona_architecture
    llm.persona_broadcast = broadcast_persona_event
    llm._disabled_live_opts = set()
    llm._active_live_opts = set()
    llm._live_custom_vocabulary = normalize_live_custom_vocabulary(persona_id)
    llm._live_billing_labels = build_live_billing_labels(
        persona_id, telephony_mode=telephony_mode
    )

    user_params = LLMUserAggregatorParams(
        user_turn_strategies=UserTurnStrategies(
            start=[VADUserTurnStartStrategy(), TranscriptionUserTurnStartStrategy()],
            stop=[SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=0.6)]
        )
    )
    context_aggregator = LLMContextAggregatorPair(
        LLMContext(messages=[]),
        user_params=user_params
    )

    live_idle_max_nudges = resolve_live_idle_max_nudges()

    async def handle_user_idle(processor: UserIdleProcessor, retry_count: int) -> bool:
        logger.info(
            "User idle detected, retry count: {} (max nudges: {})",
            retry_count,
            live_idle_max_nudges,
        )
        prompt = idle_nudge_prompt(retry_count, live_idle_max_nudges)
        if prompt is not None:
            # Call Gemini Live session directly to trigger a response
            await llm._create_single_response([{"role": "user", "content": prompt}])
            return True
        await processor.push_frame(EndTaskFrame(), FrameDirection.UPSTREAM)
        return False

    gate_mic_on_greeting = "3.1" in (model or "")
    start_trigger = StartTriggerProcessor(
        language=transcription_language,
        gate_mic_on_greeting=gate_mic_on_greeting,
    )
    llm.start_trigger = start_trigger
    opening_messages = getattr(persona_architecture, "opening_messages", None)
    if opening_messages is not None:
        start_trigger.opening_messages = list(opening_messages())
    start_trigger.greeting_text = getattr(persona_architecture, "greeting_text", None)

    from processors.background_speech_gate import (
        BackgroundSpeechEvaluator,
        LIVE_DEFAULT_TIMEOUT_SECS,
        LiveBackgroundSpeechGate,
        PRE_ROLL_SECS,
    )
    from processors.emotion_perception import AudioEmotionObserver

    async def _broadcast_noise_lane_status(snapshot: dict[str, Any]) -> None:
        if telephony_mode:
            return
        await broadcast_noise_lane_status(transport, snapshot)

    async def _broadcast_noise_lane_rms(payload: dict[str, Any]) -> None:
        if telephony_mode:
            return
        await broadcast_noise_lane_rms(transport, payload)

    if control_lane is not None and effective_noise_lane == "inline":
        control_lane.set_telemetry_callback(_broadcast_noise_lane_status)
        control_lane.set_rms_callback(_broadcast_noise_lane_rms)

    shadow_raw_vad = (
        not telephony_mode
        and effective_noise_lane == "split"
        and os.getenv("SPLIT_LANE_SHADOW_VAD", "0").strip().lower()
        not in {"0", "false", "off", "disabled"}
    )
    live_vad_analyzer = build_live_vad_analyzer(
        vad,
        effective_vad_mode_input,
        ignore_background=ignore_background,
        noise_lane=effective_noise_lane,
        control_lane=control_lane,
        shadow_raw_vad=shadow_raw_vad,
        on_telemetry=_broadcast_noise_lane_status if control_lane is not None else None,
        on_rms=_broadcast_noise_lane_rms if control_lane is not None else None,
        telephony_mode=telephony_mode,
    )
    if live_vad_analyzer is not None and hasattr(live_vad_analyzer, "close"):
        _lane_resources.append(live_vad_analyzer)
    live_vad = VADProcessor(vad_analyzer=live_vad_analyzer) if live_vad_analyzer is not None else None

    def _noise_lane_turn_details() -> dict[str, Any]:
        if hasattr(live_vad_analyzer, "telemetry_snapshot"):
            snap = live_vad_analyzer.telemetry_snapshot()
        elif control_lane is not None:
            snap = control_lane.snapshot()
            snap["preroll_ms"] = (
                round(split_lane_preroll_secs * 1000.0, 1) if split_lane_preroll_secs else 0.0
            )
            snap["raw_only_starts"] = 0
            snap["control_only_starts"] = 0
        else:
            return {}
        return {
            "noise_lane": snap["noise_lane"],
            "denoiser": snap["denoiser"],
            "denoise_ms_p50": snap["denoise_ms_p50"],
            "denoise_ms_p99": snap["denoise_ms_p99"],
            "fail_open_frames": snap["fail_open_frames"],
            "breaker_tripped": snap["breaker_tripped"],
            "split_lane_overcap": snap["split_lane_overcap"],
            "rms_drop_db": snap["rms_drop_db"],
            "preroll_ms": snap["preroll_ms"],
            "raw_only_starts": snap["raw_only_starts"],
            "control_only_starts": snap["control_only_starts"],
        }

    # Padding only makes sense when local VAD frames actually arrive.
    vad_stop_padding_ms = (250 if telephony_mode else 400) if use_silero else None
    turn_tracker = TurnTracker(
        current_session_id(),
        "gemini-live",
        vad_stop_padding_ms=vad_stop_padding_ms,
        turn_details_provider=_noise_lane_turn_details if control_lane is not None else None,
    )
    llm._turn_tracker = turn_tracker
    llm._last_input_turn = turn_tracker.current
    llm._live_output_turn = turn_tracker.current
    if tts_service is not None:
        tts_service._turn_tracker = turn_tracker

    emotion_observer = AudioEmotionObserver(
        enabled=emotion_enabled,
        record_utterance_audio=bool(ignore_background and emotion_enabled),
        delegate_to_background_gate=bool(emotion_enabled and ignore_background),
        session_id=current_session_id(),
        project_id=project_id,
    )
    llm._emotion_observer = emotion_observer

    bg_gate = None
    if ignore_background:
        def _last_live_bot_utterance() -> str:
            history = getattr(llm, "_dialogue_history", None) or []
            for entry in reversed(history):
                if isinstance(entry, dict) and str(entry.get("role", "")).lower() in (
                    "assistant",
                    "bot",
                    "model",
                ):
                    text = str(entry.get("text") or "").strip()
                    if text:
                        return text
            return ""

        persona_summary = " ".join((effective_instruction or persona_id or "").split())[:280]
        bg_evaluator = BackgroundSpeechEvaluator(
            enabled=True,
            timeout_secs=LIVE_DEFAULT_TIMEOUT_SECS,
            project_id=project_id,
            persona_hint=persona_summary,
            include_emotion=bool(emotion_enabled),
        )
        bg_gate = LiveBackgroundSpeechGate(
            bg_evaluator,
            emotion_observer=emotion_observer if emotion_enabled else None,
            get_last_bot_utterance=_last_live_bot_utterance,
            on_ignored_barge_in=llm.clear_pending_filler_after_ignored_turn,
            pre_roll_secs=(
                split_lane_preroll_secs if split_lane_preroll_secs is not None else PRE_ROLL_SECS
            ),
            on_decision=lambda dec: append_diagnostic_log(
                "Background Gate (Live)",
                f"{'RESPOND' if dec.should_respond else 'IGNORE'} "
                f"(addressed={dec.addressed_probability:.0%}, "
                f"bg={dec.background_probability:.0%}, {dec.latency_ms}ms, {dec.reason})",
            ),
        )

    user_idle = UserIdleProcessor(callback=handle_user_idle, timeout=30.0)
    llm.user_idle_processor = user_idle

    pipeline = Pipeline([
        transport.input(),
        *([ambient_input_proc] if ambient_input_proc else []),
        start_trigger,
        *([live_vad] if live_vad else []),
        *([bg_gate] if bg_gate else []),
        TurnBoundaryProcessor(turn_tracker),
        emotion_observer,
        user_idle,
        context_aggregator.user(),
        llm,
        *([ambient_tool_watcher] if ambient_tool_watcher else []),
        *([tts_service] if tts_service else []),
        ServerAudioTimingProcessor(),
        *([ambient_output_proc] if ambient_output_proc else []),
        transport.output(),
        context_aggregator.assistant(),
    ])

    session_id = current_session_id()
    trace_url = GLOBAL_LANGSMITH_TRACER.start_session(session_id, model=model, voice=voice, language=language)

    task = PipelineTask(
        pipeline,
        enable_rtvi=not telephony_mode,
        params=PipelineParams(
            enable_metrics=True,
            enable_usage_metrics=True,
            audio_in_sample_rate=16000,
            audio_out_sample_rate=effective_audio_out_sample_rate,
        ),
    )
    
    if os.getenv("ENABLE_WHISKER") == "1":
        task.add_observer(WhiskerObserver(pipeline))

    def _cleanup_control_lane() -> None:
        if hasattr(live_vad_analyzer, "close"):
            live_vad_analyzer.close()
        elif control_lane is not None:
            control_lane.close()

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        logger.info(f"Pipecat Client connected. Trace URL: {trace_url}")
        if telephony_mode:
            await task.queue_frame(
                InputTransportMessageFrame(message={"type": "start_trigger"})
            )
            return
        if trace_url:
            await transport.output().push_frame(OutputTransportMessageFrame(message={
                "label": "rtvi-ai",
                "type": "server-message",
                "data": {"type": "trace_url", "url": trace_url}
            }))
        if control_lane is not None:
            snapshot = (
                live_vad_analyzer.telemetry_snapshot()
                if hasattr(live_vad_analyzer, "telemetry_snapshot")
                else control_lane.snapshot()
            )
            await _broadcast_noise_lane_status(snapshot)

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        # Close turn_tracker before closing control_lane so disconnect Turn records
        # capture the active denoiser and pre-roll metrics.
        turn_tracker.close()
        _cleanup_control_lane()
        logger.info("Pipecat Client disconnected")
        history = getattr(llm, '_dialogue_history', [])
        if history:
            transcript_lines = [f"[{i+1}] {turn['role']}: {turn['text']}" for i, turn in enumerate(history)]
            full_transcript = "\n".join(transcript_lines)
            logger.bind(private=True).debug(
                "\n==================== TOTAL SESSION TRANSCRIPTION HISTORY ({} turns) ====================\n"
                "{}\n"
                "============================================================================================\n",
                len(history),
                full_transcript,
            )
        else:
            logger.info("Pipecat Client disconnected (no dialogue history recorded).")
        GLOBAL_LANGSMITH_TRACER.end_session()
        await task.cancel()

    try:
        await PipelineRunner(handle_sigint=False).run(task)
    finally:
        turn_tracker.close()
        _cleanup_control_lane()
        GLOBAL_LANGSMITH_TRACER.end_session()

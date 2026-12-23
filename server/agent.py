import os
import warnings
warnings.filterwarnings("ignore", message=".*grpcio < 1.83.0.*", category=FutureWarning)
warnings.filterwarnings("ignore", message=".*vertexai.preview.rag.*")
import time
import array
import asyncio
from dataclasses import dataclass
import functools
import inspect
import math
import sys
from collections import deque
from typing import Any, Optional, List
import re
from loguru import logger
from diagnostic_buffer import current_session_id
from response_identity import ResponseIdentity

from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair, LLMUserAggregatorParams
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frameworks.rtvi.processor import RTVIProcessor, RTVI
import pipecat.turns.user_stop.turn_analyzer_user_turn_stop_strategy as _turn_stop_mod
from pipecat.services.google.llm import GoogleLLMService
from pipecat.services.google.vertex.llm import GoogleVertexLLMService

from pipecat.services.stt_service import STTService, STTSettings

# Cascade uses VAD stop_secs=0.25 and passes a ttfs_p99_latency measured with Hybrid VAD,
# which is what Pipecat's advisory warning asks for. This constant is only read by that warning.
_turn_stop_mod.VAD_STOP_SECS = 0.25
_orig_rtvi_handle_client_ready = RTVIProcessor._handle_client_ready
async def _compat_rtvi_handle_client_ready(self, request_id: str, data):
    if data is not None and getattr(data, "version", None):
        data.version = RTVI.PROTOCOL_VERSION
    return await _orig_rtvi_handle_client_ready(self, request_id, data)
RTVIProcessor._handle_client_ready = _compat_rtvi_handle_client_ready
from pipecat.services.google.stt import GoogleSTTService, language_to_google_stt_language
from pipecat.services.google.tts import GoogleTTSService, GeminiTTSService
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pipecat.serializers.protobuf import ProtobufFrameSerializer
from pipecat.frames.frames import (Frame, TranscriptionFrame, InterimTranscriptionFrame, TextFrame, InterruptionFrame, CancelFrame,
                                   EndTaskFrame, StartFrame, LLMFullResponseStartFrame, LLMFullResponseEndFrame,
                                   TTSSpeakFrame, TTSStartedFrame, TTSAudioRawFrame, TTSStoppedFrame,
                                   BotStartedSpeakingFrame, BotStoppedSpeakingFrame,
                                   ErrorFrame, OutputTransportMessageUrgentFrame as OutputTransportMessageFrame, LLMRunFrame,
                                   InputTransportMessageFrame, LLMContextFrame, AudioRawFrame,
                                   InputAudioRawFrame, UserAudioRawFrame,
                                   UserStartedSpeakingFrame, UserStoppedSpeakingFrame,
                                   VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.utils.text.transforms import strip_markdown
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from fastapi import WebSocket
from google import genai
from google.genai import types

from system_prompt import SYSTEM_PROMPT, tts_prompt
import tts_script
import voice_profiles
from turn_telemetry import TurnTracker
from stt_latency import FirstByteAfterSpeechEnd
from processors.turn_telemetry import (
    ServerAudioTimingProcessor,
    TurnBoundaryProcessor,
    TurnOriginMixin,
    UserContextOriginBinder,
)
from cascade_pricing import CascadeCostLedger
from cascade_metering import publish_cost, observe_tokens, billed_duration


VALID_STT_MODELS = {
    "gemini-transcribe-live-1",
    "gemini-transcribe-live-1-aistudio",
    "gemini-3.5-transcribe-live-preview",
    "gemini-3.5-transcribe-live-aistudio",
    "gemini-3.5-transcribe-live",
    "chirp_3",
    "chirp_2",
    "latest_long",
    "latest_short",
    "telephony",
}

VALID_LLM_MODELS = {
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash-lite-aistudio",
    "gemini-3.8-flash",
    "gemini-3.8-flash-aistudio",
    "gemini-3.7-flash",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemma-4-26b-a4b-it-maas",
    "gemma-4-26b-a4b-it",
    "gemma-4-26b-a4b-it-aistudio",
}

VALID_TTS_MODELS = {
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.8-flash-tts-aistudio",
    "gemini-3.8-flash-lite-tts-aistudio",
    "gemini-3.8-flash-lite-tts-bidi",
    "gemini-3.1-flash-tts-preview",
    "gemini-2.5-flash-lite-preview-tts",
    "gemini-2.5-flash-preview-tts",
    "gemini-2.5-pro-preview-tts",
    "google-tts",
}

VERTEX_BIDI_TTS_MODELS = {
    "gemini-3.8-flash-lite-tts-bidi",
}

AI_STUDIO_TTS_MODELS = {
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.8-flash-tts-aistudio",
    "gemini-3.8-flash-lite-tts-aistudio",
}

from persona_identity import PERSONA_VOICE_DESIGN_DEFAULTS, resolve_persona_voice_design


def _resolve_gemini_api_key(project_id: Optional[str] = None) -> str:
    """Resolve GEMINI_API_KEY from env or GCP Secret Manager for AI Studio endpoints."""
    key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if key:
        return key
    target_project = project_id or os.getenv("GCP_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT") or ""
    if not target_project:
        return ""
    try:
        from google.cloud import secretmanager
        sm_client = secretmanager.SecretManagerServiceClient()
        sm_name = f"projects/{target_project}/secrets/GEMINI_API_KEY/versions/latest"
        sm_res = sm_client.access_secret_version(request={"name": sm_name})
        key = sm_res.payload.data.decode("UTF-8").strip()
        if key:
            os.environ["GEMINI_API_KEY"] = key
    except Exception as sm_err:
        logger.debug(f"[SecretManager] Dynamic GEMINI_API_KEY retrieval note: {sm_err}")
    return key


def validate_stt_model(stt_model: Optional[str]) -> str:
    """Validates and sanitizes STT model choice, defaulting to gemini-transcribe-live-1-aistudio."""
    if stt_model in VALID_STT_MODELS:
        return stt_model
    return "gemini-transcribe-live-1-aistudio"


def is_gemini_transcribe_live_model(stt_model: str) -> bool:
    """Returns True when the STT model streams via the Gemini Live BidiGenerateContent API."""
    return stt_model.startswith(("gemini-transcribe-live", "gemini-3.5-transcribe"))


def _resolve_transcribe_live_vertex_location(clean_model: str, location: str) -> str:
    """Returns the supported Vertex AI location for a Gemini Transcribe Live model.

    gemini-transcribe-live-1 (GA) is served only in the 'us' and 'eu' multi-regions
    (global and us-central1 are unsupported / denied for public API traffic).
    Legacy gemini-3.5-transcribe-live* routes to 'global'.
    """
    if clean_model.startswith("gemini-3.5-transcribe"):
        return "global"
    norm_loc = (location or "").strip().lower()
    if norm_loc == "eu" or norm_loc.startswith("europe"):
        return "eu"
    return "us"


def resolve_transcribe_live_route(
    stt_model: str,
    location: str = "us-central1",
    has_api_key: bool = False,
) -> tuple[bool, str, str]:
    """Resolves (is_ai_studio, wire_model_name, endpoint_location) for Gemini Transcribe Live."""
    clean_model = stt_model.replace("-aistudio", "").strip()
    if "aistudio" in stt_model:
        is_ai_studio = True
    elif clean_model == "gemini-3.5-transcribe-live" and not stt_model.endswith("-preview") and has_api_key:
        is_ai_studio = True
    else:
        is_ai_studio = False

    if is_ai_studio:
        return True, clean_model, location

    wire_model = f"{clean_model}-preview" if clean_model == "gemini-3.5-transcribe-live" else clean_model
    endpoint_location = _resolve_transcribe_live_vertex_location(clean_model, location)
    return False, wire_model, endpoint_location


def validate_llm_model(llm_model: Optional[str]) -> str:
    """Validates and sanitizes LLM model choice, defaulting to gemini-3.5-flash-lite."""
    if llm_model in VALID_LLM_MODELS:
        return llm_model
    return "gemini-3.5-flash-lite"


def supports_cascade_audio_input(llm_model: Optional[str]) -> bool:
    """True when the Cascade LLM accepts raw audio input (`skip_stt=True`).

    Gemma 4 26B A4B IT MaaS (`gemma-4-26b-a4b-it-maas`) supports text and image
    inputs only, so Cascade must keep STT enabled when Gemma 4 is selected.
    """
    return not (llm_model or "").strip().lower().startswith("gemma-4")


def validate_tts_model(tts_model: Optional[str]) -> str:
    """Validates and sanitizes TTS model choice, defaulting to gemini-3.8-flash-lite-tts."""
    if tts_model in VALID_TTS_MODELS:
        return tts_model
    return "gemini-3.8-flash-lite-tts"


def build_cascade_thinking_config(actual_llm_model: str):
    """Build low-latency ThinkingConfig for Cascade LLMs.

    gemini-3.8-flash and gemini-3.7-flash reject THINKING_LEVEL_MINIMAL with
    400 INVALID_ARGUMENT on both Vertex AI and AI Studio, and require
    thinking_budget=0 to suppress reasoning tokens in real-time voice turns.
    Gemma 4 MaaS (`gemma-4-26b-a4b-it-maas`) does not support thinkingConfig
    and returns None.
    """
    if any(k in actual_llm_model for k in ["gemini-3.8", "gemini-3.7", "gemini-2.5-flash", "gemini-2.5-flash-lite"]):
        return GoogleLLMService.ThinkingConfig(thinking_budget=0)
    if any(k in actual_llm_model for k in ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3-flash"]):
        return GoogleLLMService.ThinkingConfig(thinking_level="minimal")
    return None


class CustomProtobufSerializer(ProtobufFrameSerializer):
    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, (InterruptionFrame, CancelFrame)):
            return None  # Don't serialize these frames
        audio_bytes = getattr(frame, "audio", None)
        if isinstance(audio_bytes, (bytes, bytearray)) and (len(audio_bytes) & 1):
            even_len = len(audio_bytes) & ~1
            if even_len == 0:
                return None
            frame.audio = bytes(audio_bytes[:even_len])
        return await super().serialize(frame)


_AUDIO_STREAM_END = object()


@dataclass(frozen=True, slots=True)
class _AudioStreamEnd:
    """Hybrid VAD flush sentinel carrying per-turn diagnostics for the empty-flush watchdog."""

    vad_dur: float
    turn_bytes: int
    turn_peak: int
    saw_interim: bool
    watch_empty: bool


def _env_flag(name: str, default: bool = True) -> bool:
    """Parse a boolean environment flag with a safe default."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "off", "no")


def _parse_bounded_float_env(name: str, default: float, *, low: float, high: float) -> float:
    """Parse a finite float environment variable clamped to [low, high]."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    if value < low:
        return low
    if value > high:
        return high
    return value


def _parse_nonneg_int_env(name: str, default: int) -> int:
    """Parse a non-negative integer environment variable with a safe fallback."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


DEFAULT_CASCADE_USER_TURN_STOP_TIMEOUT_SECS = 1.8
DEFAULT_CASCADE_PREFILL_VAD_SHIELD_SECS = 2.5
_MAX_CASCADE_PREFILL_VAD_SHIELD_SECS = 6.0
DEFAULT_TRANSCRIBE_EMPTY_FLUSH_TIMEOUT_SECS = 1.5
_TRANSCRIBE_EMPTY_FLUSH_MIN_PEAK = 300
_TRANSCRIBE_EMPTY_FLUSH_MIN_DUR_SECS = 0.8
_TRANSCRIBE_EMPTY_FLUSH_RECONNECT_AFTER = 3


def _pcm16_peak(data: bytes) -> int:
    """Return the peak absolute s16le sample amplitude (0..32768) without ``audioop``."""
    usable = len(data) & ~1
    if usable == 0:
        return 0
    samples = array.array("h")
    samples.frombytes(data[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    lo = min(samples)
    hi = max(samples)
    return max(-lo, hi)


def resolve_cascade_user_turn_stop_timeout_secs() -> float:
    """Return bounded empty-turn timeout for Cascade ``LLMUserAggregatorParams``.

    Pipecat defaults to 5.0s, which leaves the bot mute for 5 full seconds
    whenever STT emits no transcript after a VAD barge-in. Keeping this above
    ``ttfs_p99_latency`` (1.2s) avoids premature cutoffs while recovering fast.
    """
    return _parse_bounded_float_env(
        "CASCADE_USER_TURN_STOP_TIMEOUT_SECS",
        DEFAULT_CASCADE_USER_TURN_STOP_TIMEOUT_SECS,
        low=1.0,
        high=5.0,
    )


def _clamp_finite_shield_secs(value: float, default: float) -> float:
    """Clamp a finite prefill-shield duration to ``[0.0, _MAX_CASCADE_PREFILL_VAD_SHIELD_SECS]``."""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return min(_MAX_CASCADE_PREFILL_VAD_SHIELD_SECS, max(0.0, parsed))


@functools.lru_cache(maxsize=1)
def _make_prefill_shielded_vad_strategy_class():
    from pipecat.frames.frames import (
        EndFrame,
        FunctionCallCancelFrame,
        FunctionCallResultFrame,
        FunctionCallsStartedFrame,
    )
    from pipecat.turns.user_start import VADUserTurnStartStrategy

    class PrefillShieldedVADUserTurnStartStrategy(VADUserTurnStartStrategy):
        """Suppresses inactive-turn raw VAD-only barge-in during bounded LLM prefill windows.

        ``TranscriptionUserTurnStartStrategy`` remains active alongside this
        strategy, so any real spoken word interrupts immediately while transient
        noise/cough bursts right after a tool result or recovery prompt do not
        cancel an in-flight LLM call at 0 tokens. Raw VAD barge-in re-arms as
        soon as ``BotStartedSpeakingFrame`` arrives upstream from
        ``transport.output()``, a real user turn starts (``handle_user_turn_started``),
        the LLM prefill finishes with no active tools, or the hard ceiling expires.
        """

        def __init__(self, *, prefill_shield_secs: float = DEFAULT_CASCADE_PREFILL_VAD_SHIELD_SECS, **kwargs):
            super().__init__(**kwargs)
            self._prefill_shield_secs = _clamp_finite_shield_secs(
                prefill_shield_secs, DEFAULT_CASCADE_PREFILL_VAD_SHIELD_SECS
            )
            self._shield_until: float = 0.0
            self._arm_gen: int = 0
            self._prefill_in_flight: int = 0
            self._active_tools: set[str] = set()
            self._suppressed_vad_start_until: float = 0.0

        def arm(self, duration_secs: Optional[float] = None, *, bump_gen: bool = True) -> int:
            if duration_secs is None:
                dur = self._prefill_shield_secs
            else:
                if self._prefill_shield_secs <= 0.0:
                    return 0
                try:
                    raw = float(duration_secs)
                except (TypeError, ValueError):
                    return 0
                if not math.isfinite(raw):
                    return 0
                dur = min(_MAX_CASCADE_PREFILL_VAD_SHIELD_SECS, max(0.0, raw))
            if dur <= 0.0:
                return 0
            if bump_gen:
                self._arm_gen += 1
            self._shield_until = max(self._shield_until, time.monotonic() + dur)
            return self._arm_gen

        def arm_prefill(self) -> int:
            """Arm the shield for an in-flight LLM ``_process_context`` call."""
            self._prefill_in_flight += 1
            return self.arm(bump_gen=True)

        def release_prefill(self, token: Optional[int] = None, *, llm_tools_idle: bool = False) -> None:
            """Release an in-flight LLM ``_process_context`` prefill arm without leaking depth."""
            self._prefill_in_flight = max(0, self._prefill_in_flight - 1)
            if llm_tools_idle:
                self.clear_prefill(token, llm_tools_idle=True)

        def clear_prefill(self, token: Optional[int] = None, *, llm_tools_idle: bool = False) -> None:
            """Clear the prefill shield without wiping an active tool or newer arm."""
            if token is not None and token != self._arm_gen:
                return
            if llm_tools_idle:
                self._active_tools.clear()
            elif self._active_tools:
                return
            self._shield_until = 0.0

        def clear(self) -> None:
            self._arm_gen += 1
            self._shield_until = 0.0
            self._active_tools.clear()

        def is_shielded(self) -> bool:
            if self._prefill_shield_secs <= 0.0:
                return False
            return time.monotonic() < self._shield_until

        def consume_suppressed_vad_start(self) -> bool:
            """Return True once if a raw VAD start was suppressed shortly before a turn started."""
            suppressed = time.monotonic() < self._suppressed_vad_start_until
            self._suppressed_vad_start_until = 0.0
            return suppressed

        async def handle_user_turn_started(self) -> None:
            # LLMUserAggregator.broadcast_interruption() pushes InterruptionFrame
            # upstream/downstream without re-entering UserTurnController.process_frame(),
            # so clear the shield whenever any strategy opens a real user turn.
            self.clear()
            await super().handle_user_turn_started()

        async def process_frame(self, frame: Frame):
            if isinstance(frame, FunctionCallsStartedFrame):
                for fc in frame.function_calls:
                    if getattr(fc, "tool_call_id", None):
                        self._active_tools.add(fc.tool_call_id)
                self.arm()
            elif isinstance(frame, FunctionCallResultFrame):
                tc_id = getattr(frame, "tool_call_id", "")
                props = getattr(frame, "properties", None)
                is_final = getattr(props, "is_final", True) is not False
                was_active = bool(tc_id and tc_id in self._active_tools)
                if is_final:
                    self._active_tools.discard(tc_id)
                will_run_llm = (
                    is_final
                    and getattr(frame, "result", None) is not None
                    and getattr(frame, "run_llm", None) is not False
                    and getattr(props, "run_llm", None) is not False
                )
                if was_active and will_run_llm:
                    # Do not bump _arm_gen if the follow-up LLM _process_context is already
                    # in flight; otherwise a delayed upstream FunctionCallResultFrame would
                    # block that call's finally/release_prefill from clearing on error.
                    self.arm(bump_gen=(self._prefill_in_flight == 0))
                elif is_final and not self._active_tools and not will_run_llm:
                    self.clear_prefill()
            elif isinstance(frame, FunctionCallCancelFrame):
                tc_id = getattr(frame, "tool_call_id", "")
                was_active = bool(tc_id and tc_id in self._active_tools)
                self._active_tools.discard(tc_id)
                if was_active and bool(getattr(frame, "run_llm", False)):
                    self.arm()
                elif not self._active_tools:
                    self.clear_prefill()
            elif isinstance(frame, (BotStartedSpeakingFrame, InterruptionFrame, CancelFrame, EndFrame)):
                # Note: LLMFullResponseStart/EndFrame and TTSStartedFrame flow downstream
                # only (never reaching context_aggregator.user()); _MeteredGeminiLLMMixin
                # handles LLM prefill arm/clear directly, and BotStartedSpeakingFrame
                # travels upstream from transport.output().
                self.clear()
                self._suppressed_vad_start_until = 0.0
            elif isinstance(frame, VADUserStartedSpeakingFrame):
                remaining = self._shield_until - time.monotonic()
                if self._prefill_shield_secs > 0.0 and remaining > 0.0:
                    self._suppressed_vad_start_until = time.monotonic() + max(
                        2.0, self._prefill_shield_secs
                    )
                    logger.debug(
                        "Cascade VAD prefill shield suppressed raw VAD start ({:.2f}s remaining)",
                        remaining,
                    )
                    return
                self._shield_until = 0.0
                self._suppressed_vad_start_until = 0.0
            await super().process_frame(frame)

    return PrefillShieldedVADUserTurnStartStrategy


@functools.lru_cache(maxsize=1)
def _make_shield_aware_turn_stop_strategy_class():
    from pipecat.turns.user_stop.turn_analyzer_user_turn_stop_strategy import (
        TurnAnalyzerUserTurnStopStrategy,
    )

    class _ShieldAwareTurnAnalyzerUserTurnStopStrategy(TurnAnalyzerUserTurnStopStrategy):
        """Preserves a just-completed SmartTurn verdict across a shielded transcript-start reset.

        When the prefill shield suppresses ``VADUserStartedSpeakingFrame`` on a real
        short barge-in, SmartTurn still marks ``_turn_complete = True`` and
        ``_vad_stopped = True`` on ``VADUserStoppedSpeakingFrame``. The subsequent
        finalized ``TranscriptionFrame`` triggers ``handle_user_turn_started()``,
        whose default ``_reset()`` wipes both flags and causes Pipecat's no-VAD
        fallback to sleep ``ttfs_p99_latency - stop_secs`` (~950ms). Remembering
        that pre-start completion avoids that delay without affecting normal turns.
        """

        def __init__(self, *, vad_strategy: Any = None, **kwargs):
            super().__init__(**kwargs)
            self._vad_strategy = vad_strategy
            self._pre_start_vad_complete_until: float = 0.0

        async def handle_user_turn_started(self):
            was_complete = bool(
                self._turn_complete and self._vad_stopped and not self._vad_user_speaking
            )
            vad_suppressed = bool(
                self._vad_strategy is not None
                and self._vad_strategy.consume_suppressed_vad_start()
            )
            await super().handle_user_turn_started()
            if was_complete and vad_suppressed:
                window = max(0.5, float(getattr(self, "_stt_timeout", 1.2) or 1.2))
                self._pre_start_vad_complete_until = time.monotonic() + window
            else:
                self._pre_start_vad_complete_until = 0.0

        async def handle_user_turn_stopped(self):
            self._pre_start_vad_complete_until = 0.0
            await super().handle_user_turn_stopped()

        async def _handle_vad_user_started_speaking(self, frame):
            self._pre_start_vad_complete_until = 0.0
            await super()._handle_vad_user_started_speaking(frame)

        async def _handle_transcription(self, frame: TranscriptionFrame):
            if (
                frame.finalized
                and not self._vad_user_speaking
                and not self._vad_stopped
                and time.monotonic() < self._pre_start_vad_complete_until
            ):
                self._pre_start_vad_complete_until = 0.0
                self._vad_stopped = True
                self._turn_complete = True
            await super()._handle_transcription(frame)

    return _ShieldAwareTurnAnalyzerUserTurnStopStrategy


def build_cascade_user_turn_strategies(
    smart_turn_stop_secs: Optional[float] = None,
    prefill_shield_secs: Optional[float] = None,
):
    """Build Pipecat UserTurnStrategies with a bounded SmartTurn silence ceiling
    and a bounded raw-VAD prefill shield.

    Pipecat's default LocalSmartTurnAnalyzerV3 uses SmartTurnParams(stop_secs=3.0),
    which stalls Hindi/Hinglish turns for 3 full seconds whenever SmartTurn returns
    INCOMPLETE after an already-finalized STT transcript. Bounding stop_secs to 0.75s
    preserves brief mid-sentence pauses while eliminating 2+ second tail stalls.
    """
    from pipecat.audio.turn.smart_turn.base_smart_turn import SmartTurnParams
    from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
    from pipecat.turns.user_start import TranscriptionUserTurnStartStrategy
    from pipecat.turns.user_turn_strategies import UserTurnStrategies

    stop_secs = (
        smart_turn_stop_secs
        if smart_turn_stop_secs is not None
        else _parse_bounded_float_env("CASCADE_SMART_TURN_STOP_SECS", 0.75, low=0.3, high=3.0)
    )
    shield_secs = (
        _clamp_finite_shield_secs(prefill_shield_secs, DEFAULT_CASCADE_PREFILL_VAD_SHIELD_SECS)
        if prefill_shield_secs is not None
        else _parse_bounded_float_env(
            "CASCADE_PREFILL_VAD_SHIELD_SECS",
            DEFAULT_CASCADE_PREFILL_VAD_SHIELD_SECS,
            low=0.0,
            high=_MAX_CASCADE_PREFILL_VAD_SHIELD_SECS,
        )
    )
    vad_strategy = _make_prefill_shielded_vad_strategy_class()(prefill_shield_secs=shield_secs)
    stop_strategy_cls = _make_shield_aware_turn_stop_strategy_class()
    return UserTurnStrategies(
        start=[
            vad_strategy,
            TranscriptionUserTurnStartStrategy(use_interim=True),
        ],
        stop=[
            stop_strategy_cls(
                vad_strategy=vad_strategy,
                turn_analyzer=LocalSmartTurnAnalyzerV3(
                    params=SmartTurnParams(stop_secs=stop_secs)
                ),
            )
        ],
    )


class _LeadingSilenceTrimmer:
    """Trim leading digital silence from 16-bit mono PCM while preserving natural onset.

    Gemini 3.8 TTS prepends ~60-180 ms of near-zero PCM before the first syllable.
    This stateful per-utterance trimmer strips up to ``max_trim_ms`` of leading
    near-silence (peak amplitude below ``peak_threshold``), keeps ``headroom_ms``
    right before speech onset so soft initial consonants are never clipped, and
    applies a short linear fade-in whenever audio was trimmed to prevent clicks.
    """

    def __init__(
        self,
        sample_rate: int = 24000,
        *,
        peak_threshold: int = 180,
        headroom_ms: float = 10.0,
        max_trim_ms: float = 240.0,
        window_ms: float = 10.0,
        fade_in_ms: float = 2.0,
    ) -> None:
        self._sample_rate = max(int(sample_rate or 24000), 8000)
        self._peak_threshold = max(1, int(peak_threshold))
        self._window_bytes = max(2, int(self._sample_rate * (window_ms / 1000.0)) * 2)
        self._headroom_bytes = max(0, int(self._sample_rate * (headroom_ms / 1000.0)) * 2)
        self._max_trim_bytes = max(0, int(self._sample_rate * (max_trim_ms / 1000.0)) * 2)
        self._fade_samples = max(0, int(self._sample_rate * (fade_in_ms / 1000.0)))
        self._pending = bytearray()
        self._headroom = bytearray()
        self._trimmed_bytes = 0
        self._speech_found = False

    @property
    def trimmed_ms(self) -> float:
        return (self._trimmed_bytes / (2 * self._sample_rate)) * 1000.0

    def _window_has_speech(self, window: bytes | bytearray | memoryview) -> bool:
        samples = array.array("h")
        samples.frombytes(window)
        if sys.byteorder != "little":
            samples.byteswap()
        threshold = self._peak_threshold
        for sample in samples:
            if sample >= threshold or sample <= -threshold:
                return True
        return False

    def _apply_fade_in(self, pcm: bytearray) -> bytes:
        if self._trimmed_bytes <= 0 or self._fade_samples <= 1 or len(pcm) < 4:
            return bytes(pcm)
        fade_count = min(self._fade_samples, len(pcm) // 2)
        samples = array.array("h")
        samples.frombytes(pcm[: fade_count * 2])
        if sys.byteorder != "little":
            samples.byteswap()
        for i in range(fade_count):
            samples[i] = int((samples[i] * i) // fade_count)
        if sys.byteorder != "little":
            samples.byteswap()
        return samples.tobytes() + bytes(pcm[fade_count * 2 :])

    def process(self, pcm: bytes) -> bytes:
        if not pcm:
            return b""
        if self._speech_found:
            return pcm

        self._pending.extend(pcm)
        offset = 0
        win = self._window_bytes
        while len(self._pending) - offset >= win:
            chunk = self._pending[offset : offset + win]
            if self._window_has_speech(chunk):
                self._speech_found = True
                out = bytearray(self._headroom)
                out.extend(self._pending[offset:])
                self._headroom.clear()
                self._pending.clear()
                return self._apply_fade_in(out)

            # Still silent: slide into headroom ring and count trimmed bytes beyond headroom.
            self._headroom.extend(chunk)
            if len(self._headroom) > self._headroom_bytes:
                drop = len(self._headroom) - self._headroom_bytes
                del self._headroom[:drop]
                self._trimmed_bytes += drop
            offset += win

            if self._trimmed_bytes >= self._max_trim_bytes:
                self._speech_found = True
                out = bytearray(self._headroom)
                out.extend(self._pending[offset:])
                self._headroom.clear()
                self._pending.clear()
                return self._apply_fade_in(out)

        if offset:
            del self._pending[:offset]
        return b""

    def flush(self) -> bytes:
        """Emit any held bytes when a stream finishes before speech threshold was reached."""
        if self._speech_found:
            return b""
        self._speech_found = True
        out = bytearray(self._headroom)
        out.extend(self._pending)
        self._headroom.clear()
        self._pending.clear()
        return self._apply_fade_in(out) if out else b""


_TRANSCRIBE_AUDIO_QUEUE_MAXSIZE = 250


async def _extend_genai_aiohttp_keepalive(client, keepalive_timeout: float = 300.0):
    """Extend a google-genai aiohttp connector keepalive_timeout so idle turns reuse TLS."""
    try:
        api_client = getattr(client, "_api_client", None)
        if api_client is None or not api_client._use_aiohttp():
            return None
        session = await api_client._get_aiohttp_session()
        auth_req = getattr(session, "_auth_request", None)
        if auth_req is not None:
            if getattr(auth_req, "_session", None) is None:
                import aiohttp
                auth_session = aiohttp.ClientSession(
                    connector=aiohttp.TCPConnector(limit=0, keepalive_timeout=keepalive_timeout),
                    trust_env=True,
                )
                auth_req._session = auth_session
                return auth_session
            if getattr(auth_req._session, "connector", None) is not None:
                auth_req._session.connector._keepalive_timeout = keepalive_timeout
        elif getattr(session, "connector", None) is not None:
            session.connector._keepalive_timeout = keepalive_timeout
    except Exception as exc:
        logger.debug("Failed to extend aiohttp keepalive_timeout: {}", exc)
    return None


async def _close_genai_client(client) -> None:
    """Best-effort close of both async (aiohttp) and sync (httpx) sessions on a genai.Client."""
    if client is None:
        return
    try:
        api_client = getattr(client, "_api_client", None)
        aio_session = getattr(api_client, "_aiohttp_session", None) if api_client is not None else None
        auth_req = getattr(aio_session, "_auth_request", None) if aio_session is not None else None
        auth_session = getattr(auth_req, "_session", None) if auth_req is not None else None
        if auth_session is not None and not getattr(auth_session, "closed", True):
            await auth_session.close()
    except Exception:
        pass
    aio = getattr(client, "aio", None)
    if aio is not None and hasattr(aio, "aclose"):
        try:
            await aio.aclose()
        except Exception:
            pass
    if hasattr(client, "close"):
        try:
            client.close()
        except Exception:
            pass


class CustomGeminiTranscribeLiveService(TurnOriginMixin, STTService):
    """Speech-to-Text streaming service using Gemini Transcribe Live models.

    Supports both Vertex AI (Enterprise ADC) and Google AI Studio endpoints over WebSockets
    for gemini-transcribe-live-1 (GA) and gemini-3.5-transcribe-live.
    """
    def __init__(
        self,
        *,
        project_id: Optional[str] = None,
        location: str = "global",
        api_key: Optional[str] = None,
        model: str = "gemini-transcribe-live-1-aistudio",
        languages: Optional[List[Language]] = None,
        is_ai_studio: bool = False,
        sample_rate: int = 16000,
        **kwargs
    ):
        self.is_ai_studio = is_ai_studio
        self.project_id = project_id
        self._api_key = api_key
        self.languages = languages or [Language("en-US"), Language("hi-IN")]

        # Clean model naming: GA gemini-transcribe-live-1 has no -preview suffix on Vertex AI;
        # only legacy bare gemini-3.5-transcribe-live expands to -preview on Vertex AI.
        clean_model = model.replace("-aistudio", "").strip()
        if is_ai_studio:
            self.model_name = clean_model
            self.location = location
        else:
            self.model_name = (
                f"{clean_model}-preview"
                if clean_model == "gemini-3.5-transcribe-live"
                else clean_model
            )
            if clean_model.startswith("gemini-transcribe-live-1") and location not in ("us", "eu"):
                self.location = _resolve_transcribe_live_vertex_location(clean_model, location)
            else:
                self.location = location

        primary_lang = self.languages[0] if self.languages else Language("en-US")
        super().__init__(
            sample_rate=sample_rate,
            # Drives TurnAnalyzerUserTurnStopStrategy's fallback wait (ttfs - VAD stop_secs).
            # With Hybrid VAD (audio_stream_end), final transcripts typically arrive in ~0.35-0.6s.
            ttfs_p99_latency=1.2,
            settings=STTSettings(model=self.model_name, language=primary_lang),
            **kwargs,
        )
        self._client = self._build_client()
        self._audio_queue = asyncio.Queue(maxsize=_TRANSCRIBE_AUDIO_QUEUE_MAXSIZE)
        self._streaming_task = None
        self._stopping = False
        self._stream_start_wall_time = None
        self._latency_clock = FirstByteAfterSpeechEnd()
        self._vad_stop_secs = 0.25
        self._vad_speech_active = False
        self._saw_interim_this_turn = False
        self._awaiting_had_interim = False
        self._awaiting_current_final_since: Optional[float] = None
        self._pending_prior_final_deadlines: deque[float] = deque(maxlen=8)
        self._hybrid_vad_enabled = _env_flag("TRANSCRIBE_LIVE_HYBRID_VAD", default=True)
        self._empty_flush_timeout_secs = _parse_bounded_float_env(
            "TRANSCRIBE_LIVE_EMPTY_FLUSH_TIMEOUT_SECS",
            DEFAULT_TRANSCRIBE_EMPTY_FLUSH_TIMEOUT_SECS,
            low=0.8,
            high=4.0,
        )
        self._flush_seq = 0
        self._empty_flush_watchdog_task: Optional[asyncio.Task[Any]] = None
        self._active_receive_task: Optional[asyncio.Task[Any]] = None
        self._turn_vad_started_at: Optional[float] = None
        self._turn_audio_bytes = 0
        self._turn_audio_peak = 0
        self._saw_final_this_turn = False
        self._pending_audible_flush_unresolved = False
        self._consecutive_empty_audible_flushes = 0

    def can_generate_metrics(self) -> bool:
        return True

    async def _emit_stt_latency(self, latency: Optional[float]) -> bool:
        """STT latency = true end of user speech -> finalized transcript from Transcribe Live."""
        if latency is None or latency <= 0 or round(latency * 1000) <= 0:
            return False
        logger.info(
            "STT Latency ({}, speech end -> final): {}ms",
            getattr(self, "model_name", "Gemini Transcribe Live"),
            int(round(latency * 1000)),
        )
        msg = OutputTransportMessageFrame(message={
            "label": "rtvi-ai",
            "type": "server-message",
            "data": {"type": "metrics", "payload": {"type": "stt_latency", "value": latency}},
        })
        if getattr(self, "_last_input_turn", None) is not None:
            msg.metadata["_telemetry_turn"] = self._last_input_turn
        await self.push_frame(msg)
        return True

    async def run_stt(self, audio: bytes):
        """Streaming STT processing handled in bidirectional _streaming_worker task."""
        if False:
            yield None

    async def start(self, frame: StartFrame):
        await super().start(frame)
        if self._client is None:
            self._client = self._build_client()
        self._stopping = False
        self._stream_start_wall_time = time.time()
        self._streaming_task = self.create_task(self._streaming_worker())

    def _build_client(self):
        if self.is_ai_studio:
            return genai.Client(
                api_key=self._api_key, http_options={"api_version": "v1beta"}
            )
        return genai.Client(
            vertexai=True, project=self.project_id, location=self.location
        )

    def _drain_audio_queue(self) -> None:
        while True:
            try:
                self._audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def _cancel_empty_flush_watchdog(self, *, clear_unresolved: bool = False) -> None:
        self._flush_seq = getattr(self, "_flush_seq", 0) + 1
        task = getattr(self, "_empty_flush_watchdog_task", None)
        self._empty_flush_watchdog_task = None
        if clear_unresolved:
            self._pending_audible_flush_unresolved = False
        if task is not None and not task.done():
            task.cancel()

    def _record_empty_audible_flush_and_maybe_reconnect(self) -> int:
        recv_task = getattr(self, "_active_receive_task", None)
        if recv_task is None or recv_task.done():
            return getattr(self, "_consecutive_empty_audible_flushes", 0)
        consecutive = getattr(self, "_consecutive_empty_audible_flushes", 0) + 1
        self._consecutive_empty_audible_flushes = consecutive
        if consecutive >= _TRANSCRIBE_EMPTY_FLUSH_RECONNECT_AFTER:
            self._consecutive_empty_audible_flushes = 0
            self._pending_audible_flush_unresolved = False
            logger.warning(
                "Gemini Transcribe Live ({}) forcing stream reconnect after {} consecutive empty audible flushes",
                getattr(self, "model_name", "Gemini Transcribe Live"),
                _TRANSCRIBE_EMPTY_FLUSH_RECONNECT_AFTER,
            )
            recv_task.cancel()
        return consecutive

    def _arm_empty_flush_watchdog(self, flush: _AudioStreamEnd) -> None:
        if getattr(self, "_stopping", False) or not flush.watch_empty:
            return
        recv_task = getattr(self, "_active_receive_task", None)
        if recv_task is None or recv_task.cancelling() or recv_task.cancelled() or recv_task.done():
            return
        # If a previous audible flush received no final before this next flush was sent
        # (e.g. caller repeating "Hello?" faster than the timeout), count it now so
        # rapid repeats cannot mask a wedged stream indefinitely.
        if getattr(self, "_pending_audible_flush_unresolved", False):
            self._pending_audible_flush_unresolved = False
            self._record_empty_audible_flush_and_maybe_reconnect()
            if recv_task.cancelling() or recv_task.cancelled() or recv_task.done():
                return
        self._cancel_empty_flush_watchdog()
        self._flush_seq = getattr(self, "_flush_seq", 0) + 1
        is_audible = (
            flush.turn_peak >= _TRANSCRIBE_EMPTY_FLUSH_MIN_PEAK
            and flush.vad_dur >= _TRANSCRIBE_EMPTY_FLUSH_MIN_DUR_SECS
        )
        self._pending_audible_flush_unresolved = is_audible
        self._empty_flush_watchdog_task = asyncio.create_task(
            self._watch_empty_flush(
                self._flush_seq,
                flush.vad_dur,
                flush.turn_bytes,
                flush.turn_peak,
                flush.saw_interim,
            )
        )

    async def _watch_empty_flush(
        self,
        token: int,
        vad_dur: float,
        turn_bytes: int,
        turn_peak: int,
        saw_interim: bool,
    ) -> None:
        timeout = float(getattr(self, "_empty_flush_timeout_secs", DEFAULT_TRANSCRIBE_EMPTY_FLUSH_TIMEOUT_SECS))
        if not math.isfinite(timeout) or timeout < 0.0:
            timeout = DEFAULT_TRANSCRIBE_EMPTY_FLUSH_TIMEOUT_SECS
        try:
            await asyncio.sleep(timeout)
        except asyncio.CancelledError:
            return
        if getattr(self, "_stopping", False) or getattr(self, "_flush_seq", 0) != token:
            return
        recv_task = getattr(self, "_active_receive_task", None)
        if recv_task is None or recv_task.done():
            self._pending_audible_flush_unresolved = False
            return
        self._pending_audible_flush_unresolved = False
        is_audible = (
            turn_peak >= _TRANSCRIBE_EMPTY_FLUSH_MIN_PEAK
            and vad_dur >= _TRANSCRIBE_EMPTY_FLUSH_MIN_DUR_SECS
        )
        consecutive = (
            getattr(self, "_consecutive_empty_audible_flushes", 0) + 1
            if is_audible
            else getattr(self, "_consecutive_empty_audible_flushes", 0)
        )
        logger.warning(
            "Gemini Transcribe Live ({}) returned NO transcript {:.2f}s after audio_stream_end "
            "(vad_dur={:.2f}s, bytes={}, peak_s16le={}, saw_interim={}, consecutive_empty_audible={})",
            getattr(self, "model_name", "Gemini Transcribe Live"),
            timeout,
            vad_dur,
            turn_bytes,
            turn_peak,
            saw_interim,
            consecutive,
        )
        if is_audible:
            self._record_empty_audible_flush_and_maybe_reconnect()

    async def _shutdown_stream(self) -> None:
        self._stopping = True
        watchdog = getattr(self, "_empty_flush_watchdog_task", None)
        self._cancel_empty_flush_watchdog(clear_unresolved=True)
        if watchdog is not None and not watchdog.done():
            await asyncio.gather(watchdog, return_exceptions=True)
        if self._streaming_task:
            await self.cancel_task(self._streaming_task)
            self._streaming_task = None
        self._drain_audio_queue()
        client = self._client
        self._client = None
        await _close_genai_client(client)

    async def stop(self, frame: Frame):
        self._stopping = True
        await super().stop(frame)
        await self._shutdown_stream()

    async def cancel(self, frame: CancelFrame):
        self._stopping = True
        await super().cancel(frame)
        await self._shutdown_stream()

    async def cleanup(self):
        await self._shutdown_stream()
        await super().cleanup()

    def _enqueue_drop_oldest(self, item) -> bool:
        """Push ``item`` onto ``_audio_queue`` without blocking; drop oldest item if full."""
        queue = self._audio_queue
        if queue is None:
            return False
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            return False

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(frame, AudioRawFrame):
            if not self._stopping:
                if getattr(self, "_vad_speech_active", False) and frame.audio:
                    self._turn_audio_bytes = getattr(self, "_turn_audio_bytes", 0) + len(frame.audio)
                    peak = _pcm16_peak(frame.audio)
                    if peak > getattr(self, "_turn_audio_peak", 0):
                        self._turn_audio_peak = peak
                self._enqueue_drop_oldest(frame)
            if self._audio_passthrough:
                await self.push_frame(frame, direction)
            return
        # Run TurnOriginMixin first so _last_input_turn is bound before _emit_stt_latency pushes.
        await super().process_frame(frame, direction)
        if isinstance(frame, VADUserStartedSpeakingFrame):
            now = time.time()
            self._cancel_empty_flush_watchdog()
            self._vad_speech_active = True
            self._turn_vad_started_at = time.monotonic()
            self._turn_audio_bytes = 0
            self._turn_audio_peak = 0
            self._saw_final_this_turn = False
            awaiting_since = getattr(self, "_awaiting_current_final_since", None)
            if awaiting_since is not None:
                # Only expect a late prior final if the server actually emitted an interim
                # for that segment; noise/cough VAD bursts with zero interims owe no final.
                if (
                    getattr(self, "_awaiting_had_interim", False)
                    and 0.0 <= (now - awaiting_since) < 1.5
                ):
                    self._pending_prior_final_deadlines.append(awaiting_since + 1.5)
                self._awaiting_current_final_since = None
                self._awaiting_had_interim = False
            self._saw_interim_this_turn = False
            self._latency_clock.speech_started(now)
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            now = time.time()
            was_speaking = getattr(self, "_vad_speech_active", False)
            self._vad_speech_active = False
            stopped_latency = self._latency_clock.speech_stopped(
                decided_at=frame.timestamp or now,
                stop_secs=frame.stop_secs or self._vad_stop_secs,
            )
            sent_hybrid_end = False
            if (
                was_speaking
                and getattr(self, "_hybrid_vad_enabled", True)
                and self._audio_queue is not None
            ):
                started_at = getattr(self, "_turn_vad_started_at", None)
                vad_dur = max(0.0, (time.monotonic() - started_at) if started_at is not None else 0.0)
                watch_empty = (
                    stopped_latency is None
                    and not getattr(self, "_saw_final_this_turn", False)
                )
                sent_hybrid_end = self._enqueue_drop_oldest(
                    _AudioStreamEnd(
                        vad_dur=vad_dur,
                        turn_bytes=getattr(self, "_turn_audio_bytes", 0),
                        turn_peak=getattr(self, "_turn_audio_peak", 0),
                        saw_interim=getattr(self, "_saw_interim_this_turn", False),
                        watch_empty=watch_empty,
                    )
                )
            if sent_hybrid_end:
                # Hybrid VAD just flushed this utterance with audio_stream_end=True; any
                # arrival inside the trailing silence window preceded that flush (late prior
                # turn or mid-utterance segment). Re-arm for the post-flush final instead.
                self._latency_clock.reopen()
                if stopped_latency is None:
                    self._awaiting_current_final_since = now
                    self._awaiting_had_interim = getattr(self, "_saw_interim_this_turn", False)
                else:
                    self._awaiting_current_final_since = None
                    self._awaiting_had_interim = False
            else:
                emitted = await self._emit_stt_latency(stopped_latency)
                if emitted:
                    self._awaiting_current_final_since = None
                    self._awaiting_had_interim = False
                else:
                    self._latency_clock.reopen()
                    if was_speaking:
                        self._awaiting_current_final_since = now
                        self._awaiting_had_interim = getattr(self, "_saw_interim_this_turn", False)

    async def _streaming_worker(self):
        if self.is_ai_studio:
            tx_config = types.AudioTranscriptionConfig()
        else:
            lang_codes = [language_to_google_stt_language(lang) for lang in self.languages] if self.languages else []
            tx_config = types.AudioTranscriptionConfig(
                language_codes=lang_codes if lang_codes else None
            )

        config = types.LiveConnectConfig(
            response_modalities=["TEXT"],
            input_audio_transcription=tx_config
        )
        
        consecutive_failures = 0
        while not self._stopping:
            client = self._client
            if client is None:
                break
            try:
                async with client.aio.live.connect(model=self.model_name, config=config) as session:
                    logger.info(
                        "Gemini Transcribe Live session connected ({} - {}, loc={})",
                        "AI Studio" if self.is_ai_studio else "Vertex AI",
                        self.model_name,
                        self.location,
                    )
                    consecutive_failures = 0
                    self._consecutive_empty_audible_flushes = 0
                    meter = getattr(self, "_cascade_meter", None)
                    # Transcribe Live returns no usage_metadata, so the cost is estimated from
                    # the audio actually streamed on this connection (see cascade_pricing).
                    stream_usage = {"audio_seconds": 0.0, "transcript_chars": 0}
                    cost_key = meter.begin(
                        "stt", self.model_name, "gemini" if self.is_ai_studio else "vertex", self.location,
                        complete=True, estimated=True, usage=dict(stream_usage),
                    ) if meter else None
                    await publish_cost(self)

                    def record_stt_usage():
                        if meter:
                            meter.update(cost_key, usage=dict(stream_usage))

                    async def send_audio():
                        last_recorded = 0.0
                        sent_audio_since_flush = False
                        while not self._stopping:
                            item = await self._audio_queue.get()
                            try:
                                if item is _AUDIO_STREAM_END or isinstance(item, _AudioStreamEnd):
                                    if sent_audio_since_flush:
                                        await session.send_realtime_input(audio_stream_end=True)
                                        sent_audio_since_flush = False
                                        logger.debug(
                                            "Gemini Transcribe Live ({}): sent Hybrid VAD audio_stream_end",
                                            self.model_name,
                                        )
                                        if isinstance(item, _AudioStreamEnd):
                                            self._arm_empty_flush_watchdog(item)
                                elif item and item.audio:
                                    await session.send_realtime_input(
                                        audio=types.Blob(
                                            data=item.audio,
                                            mime_type=f"audio/pcm;rate={item.sample_rate}",
                                        )
                                    )
                                    sent_audio_since_flush = True
                                    stream_usage["audio_seconds"] += len(item.audio) / (
                                        2 * item.sample_rate * max(item.num_channels, 1)
                                    )
                                    if stream_usage["audio_seconds"] - last_recorded >= 1.0:
                                        last_recorded = stream_usage["audio_seconds"]
                                        record_stt_usage()
                            finally:
                                self._audio_queue.task_done()

                    async def receive_transcripts():
                        # `input_transcription` is one FINAL per utterance (verified live
                        # 2026-09-24), not a growing prefix, and the server never sets
                        # `finished`/`turn_complete`. Each final is therefore emitted as-is,
                        # immediately: debouncing only adds latency and overwrote back-to-back
                        # finals, and prefix de-duplication dropped repeated answers ("Yes.").
                        async def emit_final(text_to_emit: str, *, is_prior_final: bool = False):
                            if not is_prior_final:
                                self._saw_final_this_turn = True
                                self._cancel_empty_flush_watchdog(clear_unresolved=True)
                                self._consecutive_empty_audible_flushes = 0
                            else:
                                wd = getattr(self, "_empty_flush_watchdog_task", None)
                                if wd is None or wd.done():
                                    # Prior turn's final arrived before the new turn flushed;
                                    # resolve the prior unresolved audible flush without
                                    # cancelling any active Turn-2 watchdog.
                                    self._pending_audible_flush_unresolved = False
                                    self._consecutive_empty_audible_flushes = 0
                            final_latency = self._latency_clock.final_latency(time.time())
                            if final_latency is not None:
                                logger.info(f"STT final transcript (speech end -> final): {int(final_latency * 1000)}ms")
                            stream_usage["transcript_chars"] += len(text_to_emit)
                            record_stt_usage()
                            await publish_cost(self)

                            primary_lang = self.languages[0].value if self.languages else "en-US"
                            await self.push_frame(TranscriptionFrame(
                                text=text_to_emit,
                                user_id=self._user_id,
                                timestamp=time_now_iso8601(),
                                language=primary_lang,
                                finalized=True,
                            ))
                            await self.stop_processing_metrics()
                            if hasattr(self, "_handle_transcription"):
                                await self._handle_transcription(
                                    text_to_emit,
                                    is_final=True,
                                    language=primary_lang,
                                )

                        while not self._stopping:
                            async for response in session.receive():
                                if getattr(response, "usage_metadata", None):
                                    # Keep estimated=True stream_usage intact; overwriting usage
                                    # with unverified provider counters breaks estimate_transcribe_live().
                                    logger.debug(
                                        "Gemini Transcribe Live ({}) usage_metadata observed: {}",
                                        self.model_name,
                                        response.usage_metadata,
                                    )
                                server_content = getattr(response, "server_content", None)
                                if not server_content:
                                    continue

                                primary_lang = self.languages[0].value if self.languages else "en-US"

                                # 1. Real-time interim transcript for instantaneous UI streaming
                                interim = getattr(server_content, "interim_input_transcription", None)
                                if interim and interim.text:
                                    interim_text = interim.text.strip()
                                    if interim_text:
                                        self._saw_interim_this_turn = True
                                        await self.push_frame(InterimTranscriptionFrame(
                                            text=interim_text,
                                            user_id=self._user_id,
                                            timestamp=time_now_iso8601(),
                                            language=primary_lang
                                        ))

                                # 2. Final transcript of one utterance (what unblocks LLM turn-taking)
                                input_transcription = getattr(server_content, "input_transcription", None)
                                if input_transcription and input_transcription.text:
                                    transcript_text = input_transcription.text.strip()
                                    if transcript_text:
                                        now = time.time()
                                        deadlines = getattr(self, "_pending_prior_final_deadlines", None)
                                        while deadlines and deadlines[0] < now:
                                            deadlines.popleft()
                                        is_prior_final = False
                                        if deadlines:
                                            deadlines.popleft()
                                            is_prior_final = True
                                        else:
                                            self._awaiting_current_final_since = None
                                            self._awaiting_had_interim = False
                                            arrived_latency = self._latency_clock.transcript_arrived(now)
                                            if arrived_latency is not None and not await self._emit_stt_latency(
                                                arrived_latency
                                            ):
                                                self._latency_clock.reopen()
                                        await emit_final(transcript_text, is_prior_final=is_prior_final)

                    send_task = asyncio.create_task(send_audio())
                    receive_task = asyncio.create_task(receive_transcripts())
                    self._active_receive_task = receive_task
                    try:
                        done, _ = await asyncio.wait(
                            [send_task, receive_task],
                            return_when=asyncio.FIRST_COMPLETED
                        )
                    finally:
                        forced_reconnect = receive_task.cancelled() and not self._stopping
                        self._active_receive_task = None
                        self._cancel_empty_flush_watchdog(clear_unresolved=True)
                        # asyncio.wait never cancels its tasks, including when this worker
                        # itself is cancelled; without this the send loop stays parked on
                        # the audio queue forever.
                        for task in (send_task, receive_task):
                            task.cancel()
                        await asyncio.gather(send_task, receive_task, return_exceptions=True)
                        if forced_reconnect:
                            self._drain_audio_queue()
                        # Drop stale clock/flush state across session disconnects/reconnects.
                        self._pending_prior_final_deadlines.clear()
                        self._awaiting_current_final_since = None
                        self._awaiting_had_interim = False
                        self._saw_interim_this_turn = False
                        self._saw_final_this_turn = False
                    for task in done:
                        if not task.cancelled() and task.exception():
                            raise task.exception()

            except asyncio.CancelledError:
                break
            except Exception as e:
                if self._stopping:
                    break
                consecutive_failures += 1
                err_str = str(e)
                is_rotation = any(code in err_str for code in ("1008", "1000", "1001", "operation was aborted", "ConnectionClosed"))
                if is_rotation and consecutive_failures == 1:
                    logger.debug(
                        "Gemini Transcribe Live ({}) stream rotated ({}); reconnecting",
                        self.model_name,
                        err_str,
                    )
                elif consecutive_failures >= 5:
                    logger.error(
                        "Gemini Transcribe Live ({}) failing repeatedly ({}x): {}",
                        self.model_name,
                        consecutive_failures,
                        e,
                    )
                else:
                    logger.warning(
                        "Gemini Transcribe Live ({}) reconnect #{}: {}",
                        self.model_name,
                        consecutive_failures,
                        e,
                    )
                self._drain_audio_queue()
                err_lower = err_str.lower()
                is_permanent_auth = any(
                    marker in err_lower
                    for marker in ("401", "403", "api_key_invalid", "permission_denied", "not_found")
                )
                if (is_permanent_auth and consecutive_failures >= 3) or consecutive_failures >= 20:
                    logger.error(
                        "Gemini Transcribe Live ({}) stopping reconnect after {} failures: {}",
                        self.model_name,
                        consecutive_failures,
                        e,
                    )
                    try:
                        await self.push_error(f"Gemini Transcribe Live failed: {e}")
                    except Exception:
                        pass
                    break
                await asyncio.sleep(min(0.1 * (2 ** (consecutive_failures - 1)), 5.0))



class CustomGoogleSTTService(TurnOriginMixin, GoogleSTTService):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._stream_start_wall_time = None
        self._user_started_speaking_time = None
        self._user_stopped_speaking_time = None

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(frame, (VADUserStartedSpeakingFrame, UserStartedSpeakingFrame)):
            self._user_started_speaking_time = time.time()
            self._user_stopped_speaking_time = None
        elif isinstance(frame, (VADUserStoppedSpeakingFrame, UserStoppedSpeakingFrame)):
            self._user_stopped_speaking_time = time.time()
        await super().process_frame(frame, direction)

    async def _request_generator(self):
        self._stream_start_wall_time = time.time()
        async for req in super()._request_generator():
            yield req

    async def _process_responses(self, streaming_recognize):
        meter = getattr(self, "_cascade_meter", None)
        cost_key = meter.begin("stt", self._settings.model, "cloud-speech-v2", self._location, in_flight=True) if meter else None
        drained = False
        await publish_cost(self)
        try:
            async for response in streaming_recognize:
                if meter:
                    seconds = billed_duration(getattr(response, "metadata", None))
                    if seconds is not None:
                        # Each stream has a separate key; repeated request totals replace.
                        meter.update(cost_key, usage={"billed_seconds": seconds}, complete=True)
                        await publish_cost(self)
                if (int(time.time() * 1000) - self._stream_start_time) > self.STREAMING_LIMIT:
                    logger.debug("Stream timeout reached in response processing")
                    break

                if not response.results:
                    continue

                for result in response.results:
                    if not result.alternatives:
                        continue

                    transcript = result.alternatives[0].transcript
                    if not transcript:
                        continue

                    primary_language = self._get_language_codes()[0]

                    if result.is_final:
                        now = time.time()
                        stt_latency = None

                        try:
                            if getattr(result, "result_end_offset", None) and self._stream_start_wall_time:
                                dur = result.result_end_offset
                                if hasattr(dur, "total_seconds"):
                                    offset_secs = dur.total_seconds()
                                elif hasattr(dur, "seconds") and hasattr(dur, "nanos"):
                                    offset_secs = float(dur.seconds) + float(dur.nanos) / 1e9
                                else:
                                    offset_secs = float(dur)

                                speech_ended_wall = self._stream_start_wall_time + offset_secs
                                elapsed = now - speech_ended_wall
                                if 0.05 <= elapsed <= 15.0:
                                    stt_latency = elapsed

                            if stt_latency is None:
                                if self._user_stopped_speaking_time:
                                    elapsed = now - self._user_stopped_speaking_time
                                    if 0.03 <= elapsed <= 10.0:
                                        stt_latency = elapsed
                                elif getattr(self, "_last_audio_sent_time", None):
                                    elapsed = now - self._last_audio_sent_time
                                    if 0.03 <= elapsed <= 10.0:
                                        stt_latency = elapsed
                        except Exception as calc_err:
                            logger.warning(f"STT Latency calculation warning: {calc_err}")

                        if stt_latency is not None:
                            logger.info(f"STT Latency (Cloud Speech v2): {stt_latency:.3f}s ({int(stt_latency*1000)}ms)")
                            await self.push_frame(OutputTransportMessageFrame(message={
                                "label": "rtvi-ai",
                                "type": "server-message",
                                "data": {
                                    'type': 'metrics',
                                    'payload': {'type': 'stt_latency', 'value': stt_latency}
                                }
                            }))

                        self._last_transcript_was_final = True
                        await self.push_frame(
                            TranscriptionFrame(
                                transcript,
                                self._user_id,
                                time_now_iso8601(),
                                primary_language,
                                result=result,
                                finalized=True,
                            )
                        )
                        await self.stop_processing_metrics()
                        await self._handle_transcription(
                            transcript,
                            is_final=True,
                            language=primary_language,
                        )
                    else:
                        self._last_transcript_was_final = False
                        await self.push_frame(
                            InterimTranscriptionFrame(
                                transcript,
                                self._user_id,
                                time_now_iso8601(),
                                primary_language,
                                result=result,
                            )
                        )
            else:
                drained = True
        except Exception as e:
            logger.debug(f"CustomGoogleSTTService response note: {e}")
            raise
        finally:
            if meter:
                meter.update(cost_key, in_flight=False, pending_reason=None if drained else "Recognition ended before final billing was confirmed")
                await publish_cost(self)


# Constant session-wide baseline style for Gemini 3.8 TTS replicated voice clones
# (`voicekey_...`). Applied across all turns (never varying per part) so cloned
# voices break out of flat read-aloud reference prosody without introducing
# multi-turn speaker or pitch drift.
DEFAULT_CLONE_TTS_BASELINE_STYLE = (
    "Warm, natural everyday human conversation on a phone call — close-mic, "
    "spontaneous, lively natural pitch inflection, subtle organic phrasing "
    "pauses, genuine human warmth, never flat or announcer-like."
)


class CustomVertexGeminiTTSService(TurnOriginMixin, GeminiTTSService):
    def __init__(
        self,
        *,
        project_id: str,
        location: str,
        voice_id: str = "Puck",
        model: str = "gemini-3.8-flash-lite-tts",
        voice_prompt: Optional[str] = None,
        language_code: Optional[str] = None,
        tts_style: Optional[str] = None,
        tts_accent: Optional[str] = None,
        tts_pitch: Optional[str] = None,
        tts_pace: Optional[float] = None,
        tts_pace_label: Optional[str] = None,
        tts_expressive: Optional[bool] = None,
        voice_key: Optional[str] = None,
        init_client: bool = True,
        **kwargs,
    ):
        # Gemini 3.8 cloned voice (voicekey_... or voice_...). Held privately,
        # never in self._settings (which is loggable), and always sent via AI Studio:
        # the key is bound to the GEMINI_API_KEY project.
        self._voice_key = voice_key.strip() if voice_profiles.is_valid_gemini_voice_key(voice_key) else None
        self._clone_gender = voice_profiles.voice_gender(voice_id) or "male"
        self._fallback_notified = False
        if voice_id and voice_id.lower() == "callirhoe":
            voice_id = "Aoede"
        elif voice_id and "-Chirp3-HD-" in voice_id:
            voice_id = voice_id.split("-Chirp3-HD-")[-1]
        elif (
            voice_id
            and "-" in voice_id
            and not voice_id.startswith("Custom")
            and not self._voice_key
            and not voice_profiles.is_library_voice_id(voice_id)
        ):
            voice_id = voice_id.split("-")[-1]

        is_explicit_vertex = model in VERTEX_BIDI_TTS_MODELS or (
            bool(model) and model not in AI_STUDIO_TTS_MODELS and "aistudio" not in (model or "").lower()
        )
        if self._voice_key and is_explicit_vertex:
            raise ValueError(
                f"Gemini cloned voice keys are not supported on Vertex AI model {model!r}. "
                "Select a prebuilt or Voice Library voice, or switch to an AI Studio Gemini 3.8 TTS model."
            )
        self._is_aistudio = not is_explicit_vertex
        clean_tts_model = (model or "gemini-3.8-flash-lite-tts").removesuffix("-aistudio").removesuffix("-bidi")
        if tts_script.is_gemini_38_tts(clean_tts_model) and not self._voice_key:
            voice_id = voice_profiles.resolve_gemini_38_voice(voice_id, tts_accent)
        if self._is_aistudio:
            api_key = _resolve_gemini_api_key(project_id) or "dummy"
        else:
            api_key = "dummy"

        settings = GeminiTTSService.Settings(
            voice=voice_id,
            model=clean_tts_model,
            prompt=voice_prompt,
            language=language_code or "en-US",
        )
        super().__init__(api_key=api_key, settings=settings, **kwargs)
        self._is_gemini_38 = tts_script.is_gemini_38_tts(clean_tts_model)
        # Dynamic per-part speech_metadata.style and inline <vocal tags> are off by default:
        # gemini-3.8-flash-tts hits 2.3 Hz F0 spread with no speech_metadata on library voices,
        # whereas gemini-3.8-flash-lite-tts stabilizes pitch (37.2 -> 4.0 Hz on library) with a
        # constant session baseline ("calm, conversational"). Replicated voice clones (voicekey_)
        # default to a warm, natural phone-call baseline so both flash and lite avoid flat
        # read-aloud prosody while keeping multi-turn pitch drift under 1 semitone.
        self._use_speech_style = (
            tts_script.use_speech_style() if tts_expressive is None else bool(tts_expressive)
        )
        self._use_vocal_tags = (
            tts_script.use_vocal_tags() if tts_expressive is None else bool(tts_expressive)
        )
        raw_lite_baseline = os.getenv("GEMINI_38_LITE_BASELINE_STYLE", "calm, conversational").strip()
        self._lite_baseline_style = (
            None if raw_lite_baseline.lower() in ("", "none", "off", "0", "false") else raw_lite_baseline
        )
        raw_clone_baseline = os.getenv(
            "GEMINI_38_CLONE_BASELINE_STYLE",
            DEFAULT_CLONE_TTS_BASELINE_STYLE,
        ).strip()
        self._clone_baseline_style = (
            None if raw_clone_baseline.lower() in ("", "none", "off", "0", "false") else raw_clone_baseline
        )
        if self._is_gemini_38:
            # Release the first complete sentence (>= 5 words) immediately so TTS overlaps
            # with remaining LLM streaming (-200 to -250 ms TTFB), then merge the rest into
            # one tail synthesis. Set GEMINI_38_TTS_LEAD_SENTENCES=0 for single-call replies.
            lead_sentences = _parse_nonneg_int_env("GEMINI_38_TTS_LEAD_SENTENCES", 1)
            self._text_aggregator = tts_script.MinWordsSentenceAggregator(
                min_words=5,
                lead_sentences=lead_sentences,
                lead_clause_words=_parse_nonneg_int_env("GEMINI_38_TTS_LEAD_CLAUSE_WORDS", 6),
                aggregation_type=self._text_aggregation_mode,
            )
        if not init_client:
            self._client = None
            self._cost_provider = "gemini" if self._is_aistudio else "vertex"
            self._cost_region = "global" if (self._is_aistudio or "3.8" in clean_tts_model) else location
        elif self._is_aistudio:
            self._client = genai.Client(
                api_key=api_key, http_options={"api_version": "v1beta"}
            )
            self._cost_provider = "gemini"
            self._cost_region = "global"
        else:
            tts_location = "global" if "3.8" in clean_tts_model else location
            self._client = genai.Client(vertexai=True, project=project_id, location=tts_location)
            self._cost_provider = "vertex"
            self._cost_region = tts_location
        self._voice_prompt = voice_prompt
        self._language_code = language_code
        self._tts_style = tts_style
        self._tts_accent = tts_accent
        self._tts_pitch = tts_pitch
        self._tts_pace = tts_pace
        self._tts_pace_label = tts_pace_label
        self._trim_leading_silence = _env_flag("GEMINI_TTS_TRIM_LEADING_SILENCE", default=True)

    def _create_silence_trimmer(self, sample_rate: int) -> _LeadingSilenceTrimmer:
        return _LeadingSilenceTrimmer(sample_rate)

    def _create_runaway_guard(
        self,
        sample_rate: int,
        text: str,
        style: str = "",
        *,
        input_complete: bool = True,
    ):
        if not getattr(self, "_is_gemini_38", False):
            return None
        from processors.tts_reliability import TTSAudioRunawayGuard

        return TTSAudioRunawayGuard(
            sample_rate=sample_rate,
            text=text,
            style=style,
            input_complete=input_complete,
        )

    @staticmethod
    def _prepare_short_tts(text: str, style: str = "") -> tuple[str, str]:
        from processors.tts_reliability import prepare_short_tts_input

        return prepare_short_tts_input(text, style)

    def _get_greeting_cache(self):
        if not getattr(self, "_is_gemini_38", False):
            return None
        from processors.tts_reliability import get_greeting_cache

        return get_greeting_cache()

    def _create_client(self, credentials: Optional[str] = None, credentials_path: Optional[str] = None):
        # Skip GoogleBaseTTSService's unused Cloud TTS gRPC channel creation;
        # CustomVertexGeminiTTSService replaces self._client with genai.Client in __init__.
        return None

    async def process_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
        if isinstance(frame, OutputTransportMessageFrame):
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, TextFrame) and getattr(frame, "response_id", None):
            if frame.response_id != getattr(self, "_current_response_id", None):
                self._carried_direction = None  # each reply opens with its own [[direction]]
                self._pending_tags = ""
                self._ttfb_reported_response_id = None
            self._current_response_id = frame.response_id
        await super().process_frame(frame, direction)

    async def tts_process_generator(self, context_id: str, generator):
        # All audio arrives inside run_tts over HTTP, so the turn's audio context can
        # always close at LLMFullResponseEndFrame. Pipecat instead re-derives this flag
        # from "did the latest run_tts yield audio", which is False when run_tts skips a
        # markup-only fragment (a trailing <laugh> or lone [[direction]]); the turn then
        # waited out the 3 s stop-frame timeout before it could end.
        result = await super().tts_process_generator(context_id, generator)
        self._is_yielding_frames_synchronously = True
        return result


    async def start_ttfb_metrics(self, **kwargs):
        if not getattr(self, '_my_ttfb_start', None):
            self._my_ttfb_start = time.monotonic()
        await super().start_ttfb_metrics(**kwargs)

    async def stop_all_metrics(self) -> None:
        """Cancels pending TTS TTFB on interruption without bogus latency."""
        self._my_ttfb_start = None
        await self.cancel_ttfb_metrics()
        await self.stop_processing_metrics()
        await self.stop_text_aggregation_metrics()

    async def stop_ttfb_metrics(self, **kwargs):
        await super().stop_ttfb_metrics(**kwargs)
        if getattr(self, '_my_ttfb_start', None):
            latency = time.monotonic() - self._my_ttfb_start
            self._my_ttfb_start = None
            resp_id = getattr(self, '_current_response_id', None)
            if resp_id is not None and resp_id == getattr(self, '_ttfb_reported_response_id', None):
                logger.debug("TTS tail sentence latency (response_id={}): {:.3f}s", resp_id, latency)
                return
            if resp_id is not None:
                self._ttfb_reported_response_id = resp_id
            logger.info(f"TTS Latency: {latency:.3f}s")
            payload = {'type': 'tts_latency', 'value': latency}
            if resp_id:
                payload['response_id'] = resp_id
            await self.push_frame(OutputTransportMessageFrame(message={
                "label": "rtvi-ai",
                "type": "server-message",
                "data": {
                    'type': 'metrics',
                    'payload': payload,
                }
            }))

    def _voice_config(self) -> "types.VoiceConfig":
        """Cloned voicekeys and Voice Library ids (en-in-csagent-3) go in VoiceConfig(voice=...).
        PrebuiltVoiceConfig only accepts the 30 studio names and 400s on a voicekey
        ("No matching speaker voice")."""
        if getattr(self, "_voice_key", None):
            return types.VoiceConfig(voice=self._voice_key)
        if voice_profiles.is_library_voice_id(self._settings.voice):
            return types.VoiceConfig(voice=self._settings.voice)
        return types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self._settings.voice))

    @staticmethod
    def _is_voice_key_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        if "replicated voice is not enabled" in msg:
            return True
        if ("404" in msg or "not_found" in msg or "permission_denied" in msg or "403" in msg) and any(
            token in msg
            for token in (
                "the voice was not found",
                "voices not found",
                "voice not found",
                "permission to access it",
                "voicekey",
                "voice_",
            )
        ):
            return True
        return ("400" in msg or "1007" in msg or "invalid_argument" in msg or "failed to decrypt" in msg) and any(
            token in msg
            for token in (
                "voice replication key",
                "voicekey",
                "no matching speaker voice",
                "invalid voice",
                "createvoice",
            )
        )

    async def _stream_tts_with_voice_fallback(self, contents, generate_content_config):
        """Stream Gemini 3.8 cloned-voice TTS with hot-reload from /keys and prebuilt fallback."""
        yielded_any = False
        try:
            stream = await self._client.aio.models.generate_content_stream(
                model=self._settings.model, contents=contents, config=generate_content_config,
            )
            async for chunk in stream:
                yielded_any = True
                yield chunk
            return
        except Exception as exc:
            if yielded_any or not self._is_voice_key_error(exc):
                raise
            primary_exc = exc

        gender = getattr(self, "_clone_gender", None) or "male"
        fresh_key = voice_profiles.load_gemini_voice_key(gender)
        if voice_profiles.is_valid_gemini_voice_key(fresh_key) and fresh_key != self._voice_key:
            logger.info(f"[TTS] Hot-reloading rotated Gemini 3.8 voice key from disk ({gender})")
            self._voice_key = fresh_key
            retry_cfg = types.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=types.SpeechConfig(voice_config=self._voice_config()),
            )
            try:
                retry_stream = await self._client.aio.models.generate_content_stream(
                    model=self._settings.model, contents=contents, config=retry_cfg,
                )
                async for chunk in retry_stream:
                    yielded_any = True
                    yield chunk
                return
            except Exception as retry_exc:
                if yielded_any or not self._is_voice_key_error(retry_exc):
                    raise
                primary_exc = retry_exc

        fallback_voice = "Aoede" if gender == "female" else "Puck"
        err_str = re.sub(r"(?:voicekey|voice)_[A-Za-z0-9_\-=+/]+", "<redacted-voice-key>", str(primary_exc))
        err_low = err_str.lower()
        if "expired" in err_low:
            code = "expired_key"
        elif "404" in err_low or "not_found" in err_low or "not found" in err_low:
            code = "not_found"
        else:
            code = "rejected"
        logger.warning(
            f"[TTS] Gemini 3.8 cloned voice key failed ({code}); falling back to {fallback_voice}: {err_str}"
        )
        self._voice_key = None
        self._settings.voice = fallback_voice
        if not getattr(self, "_fallback_notified", False):
            self._fallback_notified = True
            await self.push_frame(OutputTransportMessageFrame(message={
                "label": "rtvi-ai",
                "type": "server-message",
                "data": {
                    "type": "voice_fallback",
                    "fallback_voice": fallback_voice,
                    "reason": err_str,
                    "code": code,
                },
            }))

        fallback_cfg = types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(voice_config=self._voice_config()),
        )
        fallback_stream = await self._client.aio.models.generate_content_stream(
            model=self._settings.model, contents=contents, config=fallback_cfg,
        )
        async for chunk in fallback_stream:
            yield chunk

    def _build_speech_metadata_style(self, lang_code: Optional[str], direction: Optional[str] = None) -> str:
        """The speech_metadata.style for one Gemini 3.8 TTS part: situational delivery only.

        The 3.8 guide ("Consistency across generations") names long character notes
        and accent or age text in `style` as the most common cause of voice drift;
        those traits belong to the voice itself (a regional library voice, a designed
        voice (voice_...), or a clone). A part therefore carries only the LLM's
        [[emotion, pitch, pace]] direction, or without one the session's short
        style, pace and non-default pitch: 'Empathetic, natural pace'.
        """
        if direction:
            situational = tts_script.situational_style(direction)
            if situational:
                return situational

        if self._voice_prompt and self._voice_prompt.strip().lower().startswith("style:"):
            # Explicit raw "Style: ... Pace: ..." string typed by the user.
            return self._voice_prompt.strip()

        style_val = (self._tts_style or "Empathetic").strip()
        if self._tts_pace_label:
            pace_val = self._tts_pace_label.strip()
        elif self._tts_pace is not None:
            if self._tts_pace < 0.9:
                pace_val = "Slow"
            elif self._tts_pace > 1.12:
                pace_val = "Brisk"
            else:
                pace_val = "Natural"
        else:
            pace_val = "Natural"
        parts = [style_val, f"{pace_val.lower()} pace"]
        pitch_val = (self._tts_pitch or "").strip()
        if pitch_val and pitch_val.lower() != "default":
            parts.append(f"{pitch_val.lower()} pitch")
        return ", ".join(parts)

    def _resolve_gemini_38_baseline_style(self) -> Optional[str]:
        """Return the constant session-wide `speech_metadata.style` for Gemini 3.8 TTS.

        Library/prebuilt voices keep the original policy (`None` on full flash,
        `self._lite_baseline_style` on flash-lite). Replicated voice clones
        (`self._voice_key`) receive `self._clone_baseline_style` on both full and
        lite models, with any non-default session style/pace/pitch folded in as a
        constant suffix so prosody stays lively without cross-turn drift.
        """
        if getattr(self, "_voice_key", None):
            base = getattr(self, "_clone_baseline_style", DEFAULT_CLONE_TTS_BASELINE_STYLE)
            if not base:
                return None
            voice_prompt = (getattr(self, "_voice_prompt", None) or "").strip()
            if voice_prompt.lower().startswith("style:"):
                return voice_prompt
            extras: list[str] = []
            style_val = (getattr(self, "_tts_style", None) or "").strip()
            if style_val and style_val.lower() != "empathetic":
                extras.append(style_val)
            pace_val = (getattr(self, "_tts_pace_label", None) or "").strip()
            if pace_val and pace_val.lower() != "natural":
                extras.append(f"{pace_val.lower()} pace")
            pitch_val = (getattr(self, "_tts_pitch", None) or "").strip()
            if pitch_val and pitch_val.lower() != "default":
                extras.append(f"{pitch_val.lower()} pitch")
            if extras:
                return f"{base} Delivery: {', '.join(extras)}."
            return base
        is_lite_38 = "lite" in (self._settings.model or "").lower()
        return getattr(self, "_lite_baseline_style", None) if is_lite_38 else None

    async def run_tts(self, text: str, context_id: str):
        # Split at any [[emotion, pitch, pace]] blocks; strip residual <vocal tags>
        # into clean punctuation unless GEMINI_38_VOCAL_TAGS=1 is explicitly enabled.
        use_tags = not getattr(self, "_is_gemini_38", False) or getattr(self, "_use_vocal_tags", False)
        pending = getattr(self, "_pending_tags", "") if use_tags else ""
        combined = f"{pending} {text}" if pending else text
        spoken, self._carried_direction = tts_script.spoken_parts(combined, getattr(self, "_carried_direction", None))
        if getattr(self, "_is_gemini_38", False) and not use_tags:
            sanitized: list[tuple[Optional[str], str]] = []
            for d, segment in spoken:
                clean_seg = tts_script.strip_vocal_tags_for_tts(segment)
                if any(ch.isalnum() for ch in tts_script.display_text(clean_seg)):
                    sanitized.append((d, clean_seg))
            spoken = sanitized
        if not spoken:
            self._pending_tags = tts_script.extract_vocal_tags(combined) if use_tags else ""
            logger.debug(f"{self}: Skipping non-spoken fragment (pending_tags={self._pending_tags!r})")
            return
        self._pending_tags = ""
        clean_text = " ".join(segment for _, segment in spoken)
        out_rate = self.sample_rate or 24000
        chunk_size = max(2, (self.chunk_size or 8192) & ~1)
        is_gemini_38 = getattr(self, "_is_gemini_38", False)
        use_speech_style = getattr(self, "_use_speech_style", False)
        prepare_short = getattr(self, "_prepare_short_tts", None)
        # Ensure language_code is a single valid BCP-47 tag (e.g. "hi-IN")
        lang_code = self._language_code
        if lang_code and "," in lang_code:
            langs = [l.strip() for l in lang_code.split(",")]
            hi_lang = next((l for l in langs if "hi" in l.lower()), None)
            lang_code = hi_lang if hi_lang else langs[0]
        cache_eligible = is_gemini_38 and len(spoken) == 1
        cache_style: Optional[str] = ""
        if cache_eligible and use_speech_style:
            cache_style = self._build_speech_metadata_style(lang_code, spoken[0][0])
        elif cache_eligible and hasattr(self, "_resolve_gemini_38_baseline_style"):
            cache_style = self._resolve_gemini_38_baseline_style()
        if cache_eligible and prepare_short is not None:
            clean_text, cache_style_str = prepare_short(clean_text, cache_style or "")
            cache_style = cache_style_str or None
        cache_voice = getattr(self, "_voice_key", None) or self._settings.voice
        get_cache = getattr(self, "_get_greeting_cache", None)
        greeting_cache = get_cache() if (cache_eligible and get_cache is not None) else None
        if greeting_cache is not None:
            cached_pcm = greeting_cache.lookup(
                self._settings.model,
                cache_voice,
                clean_text,
                cache_style or "",
                sample_rate=out_rate,
                language=lang_code or "",
                transport="sse",
            )
            if cached_pcm:
                await self.start_ttfb_metrics()
                await self.stop_ttfb_metrics()
                resp_id = getattr(self, "_current_response_id", None)
                for i in range(0, len(cached_pcm), chunk_size):
                    chunk_bytes = cached_pcm[i : i + chunk_size]
                    if chunk_bytes:
                        audio_frame = TTSAudioRawFrame(chunk_bytes, out_rate, 1)
                        if resp_id and hasattr(audio_frame, "metadata"):
                            audio_frame.metadata["response_id"] = resp_id
                        yield audio_frame
                return

        is_aistudio = getattr(self, "_is_aistudio", False)
        cost_provider = getattr(self, "_cost_provider", "gemini" if is_aistudio else "vertex")
        logger.debug(
            f"{self}: Generating TTS ({tts_script.spoken_word_count(clean_text)} words) "
            f"with model={self._settings.model} aistudio={is_aistudio}"
        )
        meter = getattr(self, "_cascade_meter", None)
        cost_key = meter.begin("tts", self._settings.model, cost_provider, self._cost_region) if meter else None
        completed = False
        completion_issue = None
        last_usage_metadata = None
        await publish_cost(self)
        try:
            await self.start_ttfb_metrics()

            voice_cfg = (
                self._voice_config()
                if hasattr(self, "_voice_config")
                else types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self._settings.voice))
            )
            if is_aistudio or getattr(self, "_is_gemini_38", False):
                speech_config = types.SpeechConfig(voice_config=voice_cfg)
                generate_content_config = types.GenerateContentConfig(
                    response_modalities=["AUDIO"],
                    speech_config=speech_config,
                )
                directed = [(segment, self._build_speech_metadata_style(lang_code, d)) for d, segment in spoken]
                if cache_eligible and use_speech_style:
                    # Same text and style as the cache key prepared above.
                    directed = [(clean_text, cache_style or "")]
                if is_gemini_38 and not use_speech_style:
                    constant_style = cache_style if cache_eligible else self._resolve_gemini_38_baseline_style()
                    if constant_style and hasattr(types, "SpeechMetadata"):
                        logger.debug(
                            f"{self}: TTS parts [constant style={constant_style!r}] "
                            f"words={tts_script.spoken_word_count(clean_text)}"
                        )
                        contents = [
                            types.Content(
                                role="user",
                                parts=[
                                    types.Part(
                                        text=clean_text,
                                        speech_metadata=types.SpeechMetadata(style=constant_style),
                                    )
                                ],
                            )
                        ]
                    elif constant_style:
                        contents = [
                            {
                                "role": "user",
                                "parts": [{"text": clean_text, "speech_metadata": {"style": constant_style}}],
                            }
                        ]
                    else:
                        # gemini-3.8-flash-tts (non-clone): plain transcript, one part, no speech_metadata.
                        logger.debug(f"{self}: TTS parts [no style] words={tts_script.spoken_word_count(clean_text)}")
                        contents = [types.Content(role="user", parts=[types.Part(text=clean_text)])]
                elif hasattr(types, "SpeechMetadata"):
                    logger.debug(f"{self}: TTS parts {[style for _, style in directed]}")
                    parts = [types.Part(text=segment, speech_metadata=types.SpeechMetadata(style=style))
                             for segment, style in directed]
                    contents = [types.Content(role="user", parts=parts)]
                else:
                    contents = [{
                        "role": "user",
                        "parts": [{"text": segment, "speech_metadata": {"style": style}} for segment, style in directed],
                    }]
            else:
                speech_config = types.SpeechConfig(
                    voice_config=voice_cfg,
                    language_code=lang_code
                )
                generate_content_config = types.GenerateContentConfig(
                    response_modalities=["AUDIO"], 
                    speech_config=speech_config,
                    system_instruction=self._voice_prompt
                )

                contents = f"""Synthesize speech for the performance defined below. The profile, scene,
performance notes, and context are direction only. Do NOT speak them.
Speak ONLY the lines under #### TRANSCRIPT.

# AUDIO PROFILE: {self._settings.voice}
## "Empathetic Voice Assistant"

## SCENE: A warm, natural conversation in colloquial Hindi/English

### PERFORMANCE
Style: {getattr(self, '_tts_style', None) or 'Warm, expressive, natural voice'}.
Pace: {getattr(self, '_tts_pace_label', None) or 'Conversational'}.

#### TRANSCRIPT
{clean_text}
"""

            if not getattr(self, "_keepalive_configured", False):
                self._keepalive_configured = True
                auth_sess = await _extend_genai_aiohttp_keepalive(getattr(self, "_client", None))
                if auth_sess is not None:
                    self._owned_auth_session = auth_sess
            if getattr(self, "_voice_key", None):
                chunk_iter = self._stream_tts_with_voice_fallback(contents, generate_content_config)
            else:
                chunk_iter = await self._client.aio.models.generate_content_stream(
                    model=self._settings.model, contents=contents, config=generate_content_config,
                )

            pcm_carry = bytearray()
            saw_first_audio = False
            emitted_audio = False
            cache_capture = (
                bytearray()
                if (greeting_cache is not None and greeting_cache.is_eligible(clean_text))
                else None
            )
            create_trimmer = getattr(self, "_create_silence_trimmer", None)
            silence_trimmer = (
                create_trimmer(out_rate)
                if (create_trimmer is not None and getattr(self, "_trim_leading_silence", True))
                else None
            )
            guard_style = (cache_style or "") if (is_gemini_38 and not use_speech_style) else (
                directed[0][1] if (is_gemini_38 and directed) else ""
            )
            create_guard = getattr(self, "_create_runaway_guard", None)
            runaway_guard = (
                create_guard(out_rate, clean_text, guard_style, input_complete=True)
                if create_guard is not None
                else None
            )
            aborted_by_guard = False

            try:
                async for chunk in chunk_iter:
                    um = getattr(chunk, "usage_metadata", None)
                    if um and (isinstance(um, dict) or getattr(um, "prompt_token_count", None) is not None or getattr(um, "total_token_count", None) is not None):
                        last_usage_metadata = um
                    parts_list = getattr(chunk, "parts", None)
                    if not parts_list and chunk.candidates and chunk.candidates[0].content:
                        parts_list = chunk.candidates[0].content.parts
                    if not parts_list:
                        continue
                    part = parts_list[0]
                    if part.inline_data and part.inline_data.data:
                        pcm_carry.extend(part.inline_data.data)
                        if not saw_first_audio:
                            if len(pcm_carry) < 44 and pcm_carry.startswith(b"RIFF"[: len(pcm_carry)]):
                                continue
                            if len(pcm_carry) >= 44 and pcm_carry[:4] == b"RIFF" and pcm_carry[8:12] == b"WAVE":
                                data_idx = pcm_carry.find(b"data", 12, min(len(pcm_carry), 256))
                                header_end = (data_idx + 8) if data_idx != -1 else 44
                                del pcm_carry[:header_end]
                            saw_first_audio = True
                        even_len = len(pcm_carry) & ~1
                        if even_len == 0:
                            continue
                        aligned = bytes(pcm_carry[:even_len])
                        del pcm_carry[:even_len]
                        if silence_trimmer is not None:
                            aligned = silence_trimmer.process(aligned)
                            if not aligned:
                                continue
                        if runaway_guard is not None:
                            aligned = runaway_guard.feed(aligned, sample_rate=out_rate)
                            if runaway_guard.should_abort:
                                aborted_by_guard = True
                            if not aligned:
                                if aborted_by_guard:
                                    logger.warning(
                                        "{} aborted runaway TTS silence stream (reason={})",
                                        self,
                                        runaway_guard.clip_reason,
                                    )
                                    break
                                continue
                        if cache_capture is not None and len(cache_capture) <= out_rate * 2 * 3:
                            cache_capture.extend(aligned)
                        if not emitted_audio:
                            emitted_audio = True
                            if silence_trimmer is not None and silence_trimmer.trimmed_ms > 0:
                                logger.debug(
                                    "{} trimmed {:.0f}ms leading TTS silence",
                                    self,
                                    silence_trimmer.trimmed_ms,
                                )
                            await self.stop_ttfb_metrics()
                        resp_id = getattr(self, "_current_response_id", None)
                        for i in range(0, len(aligned), chunk_size):
                            chunk_bytes = aligned[i : i + chunk_size]
                            if chunk_bytes:
                                audio_frame = TTSAudioRawFrame(chunk_bytes, out_rate, 1)
                                if resp_id and hasattr(audio_frame, "metadata"):
                                    audio_frame.metadata["response_id"] = resp_id
                                yield audio_frame
                        if aborted_by_guard:
                            logger.warning(
                                "{} aborted runaway TTS silence stream (reason={})",
                                self,
                                runaway_guard.clip_reason if runaway_guard else None,
                            )
                            break
            finally:
                aclose = getattr(chunk_iter, "aclose", None)
                if callable(aclose):
                    try:
                        await aclose()
                    except Exception:
                        pass

            tail_pieces: list[bytes] = []
            if silence_trimmer is not None and not aborted_by_guard:
                flushed = silence_trimmer.flush()
                if flushed:
                    if runaway_guard is not None:
                        flushed = runaway_guard.feed(flushed, sample_rate=out_rate)
                        aborted_by_guard = bool(runaway_guard.should_abort)
                    if flushed:
                        tail_pieces.append(flushed)
            if runaway_guard is not None and not aborted_by_guard:
                guard_tail = runaway_guard.finish()
                if guard_tail:
                    tail_pieces.append(guard_tail)
            if tail_pieces:
                flushed_all = b"".join(tail_pieces)
                if cache_capture is not None and len(cache_capture) <= out_rate * 2 * 3:
                    cache_capture.extend(flushed_all)
                if not emitted_audio:
                    emitted_audio = True
                    await self.stop_ttfb_metrics()
                resp_id = getattr(self, "_current_response_id", None)
                for i in range(0, len(flushed_all), chunk_size):
                    chunk_bytes = flushed_all[i : i + chunk_size]
                    if chunk_bytes:
                        audio_frame = TTSAudioRawFrame(chunk_bytes, out_rate, 1)
                        if resp_id and hasattr(audio_frame, "metadata"):
                            audio_frame.metadata["response_id"] = resp_id
                        yield audio_frame
            current_voice = getattr(self, "_voice_key", None) or self._settings.voice
            if (
                greeting_cache is not None
                and cache_capture
                and not aborted_by_guard
                and current_voice == cache_voice
                and (runaway_guard is None or runaway_guard.had_real_speech)
            ):
                greeting_cache.put(
                    self._settings.model,
                    cache_voice,
                    clean_text,
                    cache_style or "",
                    bytes(cache_capture),
                    sample_rate=out_rate,
                    language=lang_code or "",
                    transport="sse",
                )

            if aborted_by_guard and last_usage_metadata is None:
                completed = False
                completion_issue = "TTS aborted early by runaway silence guard; final usage unconfirmed"
            else:
                completed = True
        except Exception as e:
            logger.exception(f"{self} error generating TTS: {e}")
            yield ErrorFrame(error=f"Gemini TTS generation error: {str(e)}")
        finally:
            self._my_ttfb_start = None
            if meter:
                if last_usage_metadata is not None:
                    observe_tokens(meter, cost_key, last_usage_metadata)
                meter.update(
                    cost_key,
                    complete=completed,
                    issue=None if completed else (completion_issue or "TTS ended before final usage was confirmed"),
                )
                await publish_cost(self)


    async def _close_client(self):
        auth_sess = getattr(self, "_owned_auth_session", None)
        if auth_sess is not None:
            self._owned_auth_session = None
            if not getattr(auth_sess, "closed", True):
                try:
                    await auth_sess.close()
                except Exception:
                    pass
        if hasattr(super(), "_close_client"):
            await super()._close_client()
        client = getattr(self, "_client", None)
        if client is not None and hasattr(client, "close"):
            try:
                client.close()
            except Exception:
                pass

    async def cleanup(self):
        await self._close_client()
        await super().cleanup()


class VertexBidiGeminiTTSService(CustomVertexGeminiTTSService):
    """Gemini 3.8 TTS over Vertex AI ``BidiGenerateContent`` with a 2-slot warm pool.

    Enforces ``1 Session = 1 Turn`` (fresh pre-warmed socket per reply or
    mid-reply style switch, sending ``speechMetadata.style`` on Chunk 0 only).
    Never silently redirects to AI Studio or HTTP SSE: if Vertex Bidi fails,
    it emits an explicit ``ErrorFrame`` with the Vertex error.
    """

    def __init__(
        self,
        *,
        project_id: str,
        location: str = "global",
        model: str = "gemini-3.8-flash-lite-tts-bidi",
        pool_size: int = 2,
        bidi_pool=None,
        **kwargs,
    ):
        from processors.gemini_bidi_tts import BidiTTSWarmPool, resolve_bidi_location

        if kwargs.get("voice_key") or voice_profiles.is_gemini_clone_voice(kwargs.get("voice_id")):
            raise ValueError(
                "Gemini cloned voice keys are not supported on Vertex AI Bidi TTS yet. "
                "Select a prebuilt or Voice Library voice, or switch to an AI Studio Gemini 3.8 TTS model."
            )
        wire_model_arg = model or "gemini-3.8-flash-lite-tts-bidi"
        base_model = wire_model_arg.removesuffix("-bidi")
        super().__init__(
            project_id=project_id,
            location=location,
            model=wire_model_arg,
            init_client=False,
            **kwargs,
        )
        self._is_aistudio = False
        self._voice_key = None
        self._project_id = (project_id or "").strip()
        self._bidi_model = base_model
        self._bidi_location = resolve_bidi_location(has_custom_voice=False)
        self._cost_provider = "vertex"
        self._cost_region = self._bidi_location
        self._bidi_disabled = not bool(self._project_id)
        self._bidi_disable_reason: Optional[str] = (
            "GCP_PROJECT_ID is not configured" if not self._project_id else None
        )
        self._active_bidi_ws = None
        self._strict_short_cap = _env_flag("GEMINI_BIDI_TTS_STRICT_SHORT_CAP", default=False)
        self._bidi_pool = bidi_pool or BidiTTSWarmPool(
            project_id=self._project_id,
            target_pool_size=pool_size,
        )
        lead_sentences = _parse_nonneg_int_env("GEMINI_38_TTS_LEAD_SENTENCES", 1)
        self._text_aggregator = tts_script.MinWordsSentenceAggregator(
            min_words=3,
            lead_sentences=lead_sentences,
            lead_clause_words=_parse_nonneg_int_env("GEMINI_38_TTS_LEAD_CLAUSE_WORDS", 6),
            aggregation_type=self._text_aggregation_mode,
        )

    def _bidi_voice_id(self) -> str:
        return self._settings.voice

    def _schedule_bidi_warm(self) -> None:
        if self._bidi_disabled or not self._project_id:
            return
        from processors.tts_reliability import BIDI_NORMAL_MAX_OUTPUT_TOKENS

        self._bidi_pool.schedule_warm(
            self._bidi_location,
            self._bidi_voice_id(),
            self._bidi_model,
            max_output_tokens=BIDI_NORMAL_MAX_OUTPUT_TOKENS,
        )

    async def start(self, frame: StartFrame):
        await super().start(frame)
        self._bidi_disabled = not bool(self._project_id)
        self._bidi_disable_reason = "GCP_PROJECT_ID is not configured" if not self._project_id else None
        self._bidi_pool.reopen()
        self._schedule_bidi_warm()

    async def _handle_interruption(self, frame: InterruptionFrame, direction: FrameDirection):
        ws = self._active_bidi_ws
        self._active_bidi_ws = None
        if ws is not None:
            from processors.gemini_bidi_tts import bg_close_ws

            bg_close_ws(ws)
        self._my_ttfb_start = None
        await super()._handle_interruption(frame, direction)

    async def _close_client(self):
        ws = self._active_bidi_ws
        self._active_bidi_ws = None
        if ws is not None:
            from processors.gemini_bidi_tts import bg_close_ws

            bg_close_ws(ws)
        pool = getattr(self, "_bidi_pool", None)
        if pool is not None:
            await pool.close_all()
        await super()._close_client()

    async def run_tts(self, text: str, context_id: str):
        from processors.gemini_bidi_tts import (
            bg_close_ws,
            is_fatal_bidi_error,
            redact_sensitive,
            stream_bidi_tts_turn,
        )
        from processors.tts_reliability import bidi_max_output_tokens_bucket

        if self._bidi_disabled or not self._project_id:
            reason = self._bidi_disable_reason or "GCP_PROJECT_ID is not configured"
            logger.error("[BidiTTS] Refusing TTS turn (Vertex Bidi disabled): {}", reason)
            yield ErrorFrame(error=f"Vertex Bidi TTS error ({self._bidi_location}): {reason}")
            return

        prev_carried = getattr(self, "_carried_direction", None)
        prev_pending = getattr(self, "_pending_tags", "")
        use_tags = bool(getattr(self, "_use_vocal_tags", False))
        pending = prev_pending if use_tags else ""
        combined = f"{pending} {text}" if pending else text
        spoken, next_carried = tts_script.spoken_parts(combined, prev_carried)
        if not use_tags:
            sanitized: list[tuple[Optional[str], str]] = []
            for direction, segment in spoken:
                clean_seg = tts_script.strip_vocal_tags_for_tts(segment)
                if any(ch.isalnum() for ch in tts_script.display_text(clean_seg)):
                    sanitized.append((direction, clean_seg))
            spoken = sanitized
        if not spoken:
            self._pending_tags = tts_script.extract_vocal_tags(combined) if use_tags else ""
            self._carried_direction = next_carried
            return

        out_rate = self.sample_rate or 24000
        chunk_size = max(2, (self.chunk_size or 8192) & ~1)
        use_speech_style = bool(getattr(self, "_use_speech_style", False))
        lang_code = self._language_code
        if lang_code and "," in lang_code:
            langs = [l.strip() for l in lang_code.split(",")]
            lang_code = next((l for l in langs if "hi" in l.lower()), None) or langs[0]

        # Group contiguous segments sharing the same style into one Bidi session (Pattern A/B).
        groups: list[tuple[list[str], Optional[str]]] = []
        if not use_speech_style:
            base_text = " ".join(seg for _, seg in spoken)
            base_style = self._resolve_gemini_38_baseline_style()
            base_text, base_style_str = self._prepare_short_tts(base_text, base_style or "")
            groups.append(([base_text], base_style_str or None))
        else:
            for direction, seg in spoken:
                seg_style = self._build_speech_metadata_style(lang_code, direction) or None
                if groups and groups[-1][1] == seg_style:
                    groups[-1][0].append(seg)
                else:
                    groups.append(([seg], seg_style))
            if len(groups) == 1 and len(groups[0][0]) == 1:
                t_clean, s_clean = self._prepare_short_tts(groups[0][0][0], groups[0][1] or "")
                groups = [([t_clean], s_clean or None)]

        cache_eligible = len(groups) == 1 and len(groups[0][0]) == 1
        greeting_cache = self._get_greeting_cache() if cache_eligible else None
        cache_voice = self._bidi_voice_id()
        cache_text = groups[0][0][0] if cache_eligible else ""
        cache_style = (groups[0][1] or "") if cache_eligible else ""
        if greeting_cache is not None:
            cached_pcm = greeting_cache.lookup(
                self._bidi_model,
                cache_voice,
                cache_text,
                cache_style,
                sample_rate=out_rate,
                language=lang_code or "",
                transport="bidi",
            )
            if cached_pcm:
                self._carried_direction = next_carried
                self._pending_tags = ""
                await self.start_ttfb_metrics()
                await self.stop_ttfb_metrics()
                resp_id = getattr(self, "_current_response_id", None)
                for i in range(0, len(cached_pcm), chunk_size):
                    audio_frame = TTSAudioRawFrame(cached_pcm[i : i + chunk_size], out_rate, 1)
                    if resp_id and hasattr(audio_frame, "metadata"):
                        audio_frame.metadata["response_id"] = resp_id
                    yield audio_frame
                return

        self._carried_direction = next_carried
        self._pending_tags = ""
        yielded_any = False
        cache_capture = (
            bytearray()
            if (greeting_cache is not None and greeting_cache.is_eligible(cache_text))
            else None
        )
        aborted_any = False
        saw_real_speech = False
        all_groups_complete = True
        meter = getattr(self, "_cascade_meter", None)

        await self.start_ttfb_metrics()
        try:
            for seg_chunks, seg_style in groups:
                group_text = " ".join(seg_chunks)
                max_tok = bidi_max_output_tokens_bucket(group_text, strict_short_cap=self._strict_short_cap)
                try:
                    lease = await self._bidi_pool.acquire(
                        self._bidi_location,
                        self._bidi_voice_id(),
                        self._bidi_model,
                        max_output_tokens=max_tok,
                        use_warm=True,
                        replenish=True,
                    )
                except Exception as exc:
                    if getattr(self._bidi_pool, "closed", False):
                        all_groups_complete = False
                        break
                    if is_fatal_bidi_error(exc):
                        self._bidi_disabled = True
                        self._bidi_disable_reason = redact_sensitive(str(exc))
                    raise

                self._active_bidi_ws = lease.ws
                cost_key = (
                    meter.begin("tts", self._bidi_model, "vertex", self._bidi_location)
                    if meter is not None
                    else None
                )
                if meter is not None:
                    await publish_cost(self)
                completed = False
                completion_issue = None
                group_turn_complete = False
                group_aborted = False
                last_usage = None
                trimmer = (
                    self._create_silence_trimmer(out_rate)
                    if getattr(self, "_trim_leading_silence", True)
                    else None
                )
                guard = self._create_runaway_guard(
                    out_rate,
                    group_text,
                    seg_style or "",
                    input_complete=len(seg_chunks) == 1,
                )
                try:
                    async for event in stream_bidi_tts_turn(
                        lease.ws,
                        seg_chunks,
                        style=seg_style,
                        sample_rate=out_rate,
                        guard=guard,
                    ):
                        if event.usage:
                            last_usage = event.usage
                        if event.turn_complete:
                            group_turn_complete = True
                        if event.aborted_by_guard:
                            group_aborted = True
                            aborted_any = True
                            logger.warning(
                                "[BidiTTS] Aborted runaway silence (reason={})",
                                event.clip_reason,
                            )
                        if event.pcm:
                            pcm = trimmer.process(event.pcm) if trimmer is not None else event.pcm
                            if not pcm:
                                continue
                            if cache_capture is not None and len(cache_capture) <= out_rate * 2 * 3:
                                cache_capture.extend(pcm)
                            if not yielded_any:
                                yielded_any = True
                                await self.stop_ttfb_metrics()
                            resp_id = getattr(self, "_current_response_id", None)
                            for i in range(0, len(pcm), chunk_size):
                                audio_frame = TTSAudioRawFrame(pcm[i : i + chunk_size], out_rate, 1)
                                if resp_id and hasattr(audio_frame, "metadata"):
                                    audio_frame.metadata["response_id"] = resp_id
                                yield audio_frame
                    if self._active_bidi_ws is not lease.ws:
                        all_groups_complete = False
                        break
                    if trimmer is not None:
                        rem = trimmer.flush()
                        if rem:
                            if cache_capture is not None and len(cache_capture) <= out_rate * 2 * 3:
                                cache_capture.extend(rem)
                            if not yielded_any:
                                yielded_any = True
                                await self.stop_ttfb_metrics()
                            resp_id = getattr(self, "_current_response_id", None)
                            for i in range(0, len(rem), chunk_size):
                                audio_frame = TTSAudioRawFrame(rem[i : i + chunk_size], out_rate, 1)
                                if resp_id and hasattr(audio_frame, "metadata"):
                                    audio_frame.metadata["response_id"] = resp_id
                                yield audio_frame
                    saw_real_speech = saw_real_speech or bool(guard and guard.had_real_speech)
                    if group_aborted and last_usage is None:
                        completed = False
                        completion_issue = "TTS aborted early by runaway silence guard; final usage unconfirmed"
                    else:
                        completed = group_turn_complete or group_aborted
                    if not group_turn_complete:
                        all_groups_complete = False
                except asyncio.CancelledError:
                    bg_close_ws(lease.ws)
                    raise
                except Exception as exc:
                    was_interrupted = self._active_bidi_ws is not lease.ws
                    bg_close_ws(lease.ws)
                    if was_interrupted or getattr(self._bidi_pool, "closed", False):
                        all_groups_complete = False
                        break
                    completion_issue = f"Vertex Bidi TTS error: {redact_sensitive(str(exc))}"
                    raise
                finally:
                    if self._active_bidi_ws is lease.ws:
                        self._active_bidi_ws = None
                    if meter is not None and cost_key is not None:
                        if last_usage is not None:
                            observe_tokens(meter, cost_key, last_usage)
                        meter.update(
                            cost_key,
                            complete=completed,
                            issue=None if completed else (completion_issue or "Bidi TTS ended before final usage was confirmed"),
                        )
                        await publish_cost(self)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            all_groups_complete = False
            msg = redact_sensitive(str(exc))
            logger.exception(f"{self} error generating Vertex Bidi TTS: {msg}")
            if self._bidi_disabled:
                await self._bidi_pool.close_all()
            yield ErrorFrame(error=f"Vertex Bidi TTS error ({self._bidi_location}): {msg}")
        finally:
            self._my_ttfb_start = None

        if (
            greeting_cache is not None
            and cache_capture
            and not aborted_any
            and saw_real_speech
            and all_groups_complete
            and self._bidi_voice_id() == cache_voice
        ):
            greeting_cache.put(
                self._bidi_model,
                cache_voice,
                cache_text,
                cache_style,
                bytes(cache_capture),
                sample_rate=out_rate,
                language=lang_code or "",
                transport="bidi",
            )


class CustomGoogleTTSService(TurnOriginMixin, GoogleTTSService):
    async def process_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
        if isinstance(frame, OutputTransportMessageFrame):
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, TextFrame) and getattr(frame, "response_id", None):
            self._current_response_id = frame.response_id
        await super().process_frame(frame, direction)

    async def _stream_tts(self, streaming_config, text, context_id, prompt=None):
        meter = getattr(self, "_cascade_meter", None)
        voice = getattr(self._settings, "voice", "")
        model = "chirp3-instant-custom-voice" if self._voice_cloning_key else (
            "chirp3-hd" if "-Chirp3-HD-" in voice else voice or "unknown-cloud-voice"
        )
        cost_key = meter.begin("tts", model, "cloud-tts") if meter else None
        completed = False
        await publish_cost(self)
        try:
            resp_id = getattr(self, "_current_response_id", None)
            async for frame in super()._stream_tts(streaming_config, text, context_id, prompt):
                if resp_id and isinstance(frame, TTSAudioRawFrame) and hasattr(frame, "metadata"):
                    frame.metadata["response_id"] = resp_id
                yield frame
            completed = True
        finally:
            if meter:
                # Count the exact post-filter synthesis text, including whitespace.
                meter.update(cost_key, usage={"characters": len(text)}, complete=completed,
                             issue=None if completed else "Synthesis interrupted; billed characters unconfirmed")
                await publish_cost(self)

    async def start_ttfb_metrics(self, **kwargs):
        if not getattr(self, '_my_ttfb_start', None):
            self._my_ttfb_start = time.monotonic()
        await super().start_ttfb_metrics(**kwargs)

    async def stop_all_metrics(self) -> None:
        """Cancels pending TTS TTFB on interruption without bogus latency."""
        self._my_ttfb_start = None
        await self.cancel_ttfb_metrics()
        await self.stop_processing_metrics()
        await self.stop_text_aggregation_metrics()

    async def stop_ttfb_metrics(self, **kwargs):
        await super().stop_ttfb_metrics(**kwargs)
        if getattr(self, '_my_ttfb_start', None):
            latency = time.monotonic() - self._my_ttfb_start
            self._my_ttfb_start = None
            resp_id = getattr(self, '_current_response_id', None)
            if resp_id is not None and resp_id == getattr(self, '_ttfb_reported_response_id', None):
                logger.debug("TTS tail sentence latency (response_id={}): {:.3f}s", resp_id, latency)
                return
            if resp_id is not None:
                self._ttfb_reported_response_id = resp_id
            logger.info(f"TTS Latency: {latency:.3f}s")
            payload = {'type': 'tts_latency', 'value': latency}
            if resp_id:
                payload['response_id'] = resp_id
            await self.push_frame(OutputTransportMessageFrame(message={
                "label": "rtvi-ai",
                "type": "server-message",
                "data": {
                    'type': 'metrics',
                    'payload': payload,
                }
            }))


class _MeteredGeminiLLMMixin:
    """Shared metering, response_id stamping, and latency telemetry for Vertex & AI Studio LLMs."""
    _cost_provider: str = "vertex"

    async def _ensure_warm_aiohttp_session(self):
        """Extend the google-genai aiohttp TCPConnector keepalive_timeout from 15s to 300s
        so idle voice cascade turns (>15s between LLM requests) reuse the warm TLS socket."""
        if getattr(self, "_keepalive_configured", False):
            return
        self._keepalive_configured = True
        auth_sess = await _extend_genai_aiohttp_keepalive(getattr(self, "_client", None))
        if auth_sess is not None:
            self._owned_auth_session = auth_sess

    async def _close_extra_clients(self) -> None:
        fallback = getattr(self, "_aistudio_fallback_client", None)
        if fallback is not None:
            self._aistudio_fallback_client = None
            await _close_genai_client(fallback)
        auth_sess = getattr(self, "_owned_auth_session", None)
        if auth_sess is not None:
            self._owned_auth_session = None
            if not getattr(auth_sess, "closed", True):
                try:
                    await auth_sess.close()
                except Exception:
                    pass

    async def stop(self, frame: Frame):
        await super().stop(frame)
        await self._close_extra_clients()

    async def cancel(self, frame: CancelFrame):
        await super().cancel(frame)
        await self._close_extra_clients()

    async def cleanup(self):
        await self._close_extra_clients()
        await super().cleanup()

    @staticmethod
    def _is_rate_limit_error(exc: BaseException) -> bool:
        for attr in ("code", "status_code", "status"):
            raw_code = getattr(exc, attr, None)
            if raw_code is None:
                continue
            if isinstance(raw_code, int) and not isinstance(raw_code, bool):
                return raw_code == 429
            code_str = str(raw_code).strip()
            if code_str.isdigit():
                return int(code_str) == 429
            if "resource_exhausted" in code_str.lower() or "too_many_requests" in code_str.lower():
                return True
        msg = str(exc).lower()
        if any(
            phrase in msg
            for phrase in ("resource_exhausted", "request queue is full", "too many requests")
        ):
            return True
        return bool(
            re.search(r"(?:^\s*429\b|\b(?:http|status|code|error)\s*[:=]?\s*429\b)", msg)
        )

    def _log_llm_failover(self, message: str) -> None:
        logger.warning(message)

    async def _open_gemma_aistudio_fallback(self, context):
        """Fail over a rate-limited Vertex gemma-4-26b-a4b-it-maas turn to AI Studio gemma-4-26b-a4b-it."""
        if getattr(self, "_cost_provider", "vertex") != "vertex":
            return None
        project_id = getattr(self, "_project_id", None) or os.getenv("GCP_PROJECT_ID")
        api_key = _resolve_gemini_api_key(project_id)
        if not api_key:
            logger.warning(
                "[Cascade LLM] Vertex gemma-4-26b-a4b-it-maas hit 429 and no GEMINI_API_KEY is available for AI Studio failover."
            )
            return None
        adapter = self.get_llm_adapter()
        raw_sys = getattr(self._settings, "system_instruction", None)
        sys_inst = raw_sys if isinstance(raw_sys, str) else None
        params = adapter.get_llm_invocation_params(context, system_instruction=sys_inst)
        if inspect.isawaitable(params):
            params = await params
        messages = params["messages"]
        tools = params["tools"] if params.get("tools") else (getattr(self, "_tools", None) or [])
        tool_config = getattr(self, "_tool_config", None) or None
        generation_params = self._build_generation_params(
            system_instruction=params["system_instruction"],
            tools=tools,
            tool_config=tool_config,
        )
        generation_params.pop("thinking_config", None)
        generation_config = types.GenerateContentConfig(**generation_params)
        if getattr(self, "_aistudio_fallback_client", None) is None:
            self._aistudio_fallback_client = genai.Client(
                api_key=api_key, http_options={"api_version": "v1beta"}
            )
        self._my_ttfb_start = None
        await self.start_ttfb_metrics()
        logger.warning(
            "[Cascade LLM] Vertex gemma-4-26b-a4b-it-maas remained 429 (queue full) after retries; "
            "failing over turn to Google AI Studio gemma-4-26b-a4b-it"
        )
        try:
            return await self._aistudio_fallback_client.aio.models.generate_content_stream(
                model="gemma-4-26b-a4b-it",
                contents=messages,
                config=generation_config,
            )
        except BaseException:
            self._my_ttfb_start = None
            raise

    async def _stream_content(self, context):
        self._last_usage_metadata = None
        self._last_merged_usage = None
        model_name = getattr(getattr(self, "_settings", None), "model", None) or ""
        self._active_turn_model = model_name
        if hasattr(self, "_ensure_warm_aiohttp_session"):
            await self._ensure_warm_aiohttp_session()
        open_base = super()._stream_content
        is_rate_limit = getattr(self, "_is_rate_limit_error", None)
        open_fallback = getattr(self, "_open_gemma_aistudio_fallback", None)
        log_note = getattr(self, "_log_llm_failover", None)
        meter = getattr(self, "_cascade_meter", None)
        key = None
        if meter is not None:
            provider = getattr(self, "_cost_provider", "vertex")
            region = getattr(self, "_location", "global") if provider == "vertex" else "global"
            key = meter.begin(
                "llm",
                model_name,
                provider,
                region,
                input_mode=getattr(self, "_cost_input_mode", "text"),
            )
            await publish_cost(self)

        def _check_429(exc):
            if is_rate_limit is not None:
                return is_rate_limit(exc)
            return CustomGoogleVertexLLMService._is_rate_limit_error(exc)

        attempt = 0
        used_fallback = False

        async def _open_initial():
            nonlocal attempt, used_fallback
            while True:
                try:
                    return await open_base(context)
                except BaseException as exc:
                    self._my_ttfb_start = None
                    active_exc: BaseException = exc
                    if isinstance(exc, Exception) and _check_429(exc):
                        if attempt < 2:
                            import asyncio as _aio
                            import random as _rnd
                            delay = (0.35 if attempt == 0 else 0.85) + _rnd.uniform(0.0, 0.12)
                            attempt += 1
                            if log_note is not None:
                                log_note(
                                    f"[Cascade LLM] {model_name} hit 429 on stream open; retry {attempt}/2 in {delay:.2f}s"
                                )
                            await _aio.sleep(delay)
                            continue
                        if (
                            not used_fallback
                            and model_name == "gemma-4-26b-a4b-it-maas"
                            and open_fallback is not None
                        ):
                            used_fallback = True
                            try:
                                fb = await open_fallback(context)
                            except BaseException as fb_exc:
                                self._my_ttfb_start = None
                                active_exc = fb_exc
                            else:
                                if fb is not None:
                                    self._active_turn_model = "gemma-4-26b-a4b-it"
                                    if meter is not None and key is not None:
                                        meter.update(
                                            key,
                                            model="gemma-4-26b-a4b-it",
                                            provider="gemini",
                                            region="global",
                                        )
                                        await publish_cost(self)
                                    return fb
                    self._my_ttfb_start = None
                    if meter is not None and key is not None:
                        meter.update(
                            key,
                            complete=False,
                            issue="LLM request failed before final usage",
                        )
                        await publish_cost(self)
                    raise active_exc

        stream = await _open_initial()

        async def _consume_stream(initial_stream):
            nonlocal attempt, used_fallback
            cur_stream = initial_stream
            need_reopen = False
            completed = False
            yielded_any = False
            last_usage = None
            merged_usage = None
            try:
                while True:
                    try:
                        if need_reopen:
                            cur_stream = await open_base(context)
                            need_reopen = False
                        it = cur_stream.__aiter__()
                        while True:
                            try:
                                chunk = await it.__anext__()
                            except StopAsyncIteration:
                                break
                            yielded_any = True
                            um = getattr(chunk, "usage_metadata", None)
                            if um is not None:
                                um_dict = (
                                    um.model_dump(mode="json", exclude_none=True)
                                    if hasattr(um, "model_dump")
                                    else (
                                        dict(um)
                                        if isinstance(um, dict)
                                        else {k: v for k, v in vars(um).items() if v is not None}
                                        if hasattr(um, "__dict__")
                                        else {}
                                    )
                                )
                                if any(
                                    um_dict.get(k) is not None
                                    for k in (
                                        "prompt_token_count",
                                        "total_token_count",
                                        "candidates_token_count",
                                        "cached_content_token_count",
                                    )
                                ):
                                    merged_usage = {**(merged_usage or {}), **um_dict}
                                    last_usage = merged_usage
                                    self._last_usage_metadata = um
                                    self._last_merged_usage = merged_usage
                                else:
                                    try:
                                        chunk.usage_metadata = None
                                    except Exception:
                                        pass
                            yield chunk
                        completed = True
                        break
                    except Exception as exc:
                        if not yielded_any and _check_429(exc):
                            self._my_ttfb_start = None
                            if attempt < 2:
                                import asyncio as _aio
                                import random as _rnd
                                delay = (0.35 if attempt == 0 else 0.85) + _rnd.uniform(0.0, 0.12)
                                attempt += 1
                                if log_note is not None:
                                    log_note(
                                        f"[Cascade LLM] {model_name} hit 429 before first token; retry {attempt}/2 in {delay:.2f}s"
                                    )
                                await _aio.sleep(delay)
                                need_reopen = True
                                continue
                            if (
                                not used_fallback
                                and model_name == "gemma-4-26b-a4b-it-maas"
                                and open_fallback is not None
                            ):
                                used_fallback = True
                                try:
                                    fb = await open_fallback(context)
                                except BaseException:
                                    self._my_ttfb_start = None
                                    raise
                                if fb is not None:
                                    self._active_turn_model = "gemma-4-26b-a4b-it"
                                    if meter is not None and key is not None:
                                        meter.update(
                                            key,
                                            model="gemma-4-26b-a4b-it",
                                            provider="gemini",
                                            region="global",
                                        )
                                        await publish_cost(self)
                                    cur_stream = fb
                                    need_reopen = False
                                    continue
                        raise
            finally:
                if not completed:
                    self._my_ttfb_start = None
                if meter is not None and key is not None:
                    if last_usage is not None:
                        observe_tokens(meter, key, last_usage)
                    meter.update(
                        key,
                        complete=completed,
                        issue=None if completed else "LLM stream interrupted; final usage unconfirmed",
                    )
                    await publish_cost(self)

        return _consume_stream(stream)

    @property
    def response_identity(self):
        if not hasattr(self, "_response_identity"):
            self._response_identity = ResponseIdentity(current_session_id())
        return self._response_identity

    async def _process_context(self, context):
        self.response_identity.begin()
        arm_shield = getattr(self, "_prefill_shield_arm", None)
        shield_token = arm_shield() if arm_shield is not None else None
        try:
            await super()._process_context(context)
        finally:
            clear_shield = getattr(self, "_prefill_shield_clear", None)
            if clear_shield is not None:
                clear_shield(shield_token, llm_tools_idle=not getattr(self, "_function_call_tasks", None))
            self.response_identity.finish()

    async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
        identity = self.response_identity.current
        if isinstance(frame, TextFrame):
            frame.response_id = identity
        if isinstance(frame, OutputTransportMessageFrame) and isinstance(frame.message, dict):
            data = frame.message.get("data", {})
            if data.get("type") == "metrics":
                data = {**data, "payload": self.response_identity.stamp(data.get("payload", {}))}
                frame.message = {**frame.message, "data": data}
        await super().push_frame(frame, direction)
        if isinstance(frame, LLMFullResponseEndFrame):
            await super().push_frame(OutputTransportMessageFrame(message={
                "label": "rtvi-ai", "type": "server-message",
                "data": {"type": "metrics", "payload": self.response_identity.stamp({"type": "turn_complete"})},
            }), direction)

    def _maybe_unset_thinking_budget(self, generation_params: dict):
        try:
            model = self._settings.model or ""
            if "thinking_config" in generation_params:
                return
            if "gemma-4" in model or model.endswith("-maas"):
                return
            if any(k in model for k in ["gemini-3.8", "gemini-3.7", "gemini-2.5"]):
                generation_params["thinking_config"] = {"thinking_budget": 0}
            elif any(k in model for k in ["gemini-3.5-flash-lite", "gemini-3.1", "gemini-3-flash"]):
                generation_params["thinking_config"] = {"thinking_level": "minimal"}
        except Exception as e:
            logger.error(f"Failed to unset thinking budget: {e}")

    async def start_ttfb_metrics(self, **kwargs):
        if not getattr(self, '_my_ttfb_start', None):
            self._my_ttfb_start = time.monotonic()
        await super().start_ttfb_metrics(**kwargs)

    async def stop_all_metrics(self) -> None:
        """Cancels pending LLM TTFB on interruption without bogus latency."""
        self._my_ttfb_start = None
        await self.cancel_ttfb_metrics()
        await self.stop_processing_metrics()
        await self.stop_text_aggregation_metrics()

    async def stop_ttfb_metrics(self, **kwargs):
        await super().stop_ttfb_metrics(**kwargs)
        if getattr(self, '_my_ttfb_start', None):
            latency = time.monotonic() - self._my_ttfb_start
            self._my_ttfb_start = None
            logger.info(f"LLM Latency: {latency:.3f}s")
            await self.push_frame(OutputTransportMessageFrame(message={
                "label": "rtvi-ai",
                "type": "server-message",
                "data": {
                    'type': 'metrics',
                    'payload': {'type': 'llm_latency', 'value': latency}
                }
            }))

    async def start_llm_usage_metrics(self, metrics):
        await super().start_llm_usage_metrics(metrics)
        
        merged = getattr(self, "_last_merged_usage", None) or {}
        raw_prompt = merged.get("prompt_token_count")
        if raw_prompt is not None:
            prompt_tokens = raw_prompt + (merged.get("tool_use_prompt_token_count") or 0)
        else:
            prompt_tokens = getattr(metrics, "prompt_tokens", 0) or 0
        completion_tokens = merged.get("candidates_token_count")
        if completion_tokens is None:
            completion_tokens = getattr(metrics, "completion_tokens", 0) or 0
        thoughts_tokens = merged.get("thoughts_token_count")
        if thoughts_tokens is None:
            thoughts_tokens = getattr(metrics, "reasoning_tokens", None) or 0
        cached_tokens = merged.get("cached_content_token_count")
        if cached_tokens is None:
            cached_tokens = getattr(metrics, "cache_read_input_tokens", None) or 0
        if prompt_tokens > 0:
            cached_tokens = min(cached_tokens, prompt_tokens)
        total_tokens = merged.get("total_token_count") or getattr(metrics, "total_tokens", 0) or (prompt_tokens + completion_tokens + thoughts_tokens)
        cache_hit_rate = round(cached_tokens / prompt_tokens, 4) if prompt_tokens > 0 else 0.0
        
        logger.info(
            f"LLM Token Usage: Prompt: {prompt_tokens} (Cached: {cached_tokens}, Cache Hit: {cache_hit_rate * 100:.1f}%), "
            f"Response: {completion_tokens}, Thoughts: {thoughts_tokens}, Total: {total_tokens}"
        )
        
        prompt_details = {"text": prompt_tokens}
        last_meta = getattr(self, "_last_usage_metadata", None)
        if last_meta and getattr(last_meta, "prompt_tokens_details", None):
            parsed = {}
            for d in last_meta.prompt_tokens_details:
                mod = str(getattr(d, "modality", "")).lower()
                cnt = getattr(d, "token_count", 0) or 0
                if "audio" in mod:
                    parsed["audio"] = parsed.get("audio", 0) + cnt
                elif "text" in mod:
                    parsed["text"] = parsed.get("text", 0) + cnt
            if parsed:
                prompt_details = parsed

        await self.push_frame(OutputTransportMessageFrame(message={
            "label": "rtvi-ai",
            "type": "server-message",
            "data": {
                'type': 'metrics',
                'payload': {
                    'type': 'usage',
                    'usage': {
                        "prompt_token_count": prompt_tokens,
                        "response_token_count": completion_tokens,
                        "total_token_count": total_tokens,
                        "prompt_details": prompt_details,
                        "response_details": {"text": completion_tokens},
                        "phase": "final", "service": "llm", "revision": 0,
                        "model": getattr(self, "_active_turn_model", None) or self._settings.model,
                        "cached_content_token_count": cached_tokens,
                        "cache_hit_rate": cache_hit_rate,
                        "thoughts_token_count": thoughts_tokens,
                    }
                }
            }
        }))


class CustomGoogleVertexLLMService(_MeteredGeminiLLMMixin, TurnOriginMixin, GoogleVertexLLMService):
    _cost_provider = "vertex"


class CustomGoogleAIStudioLLMService(_MeteredGeminiLLMMixin, TurnOriginMixin, GoogleLLMService):
    _cost_provider = "gemini"


class TranscriptionBroadcaster(FrameProcessor):
    def __init__(self, participant: str, emotion_observer=None):
        super().__init__()
        self.participant = participant
        self._emotion_observer = emotion_observer
        # The bot's words are raw LLM tokens, with Gemini 3.8 TTS markup cut across them.
        self._bot_transcript = tts_script.TranscriptStream() if participant == "Bot" else None
        self._bot_response_id = None

    async def _send_transcription(self, text: str, response_id=None):
        # Never send "": the studio reads an empty transcription as "clear the partial".
        if not text:
            return
        logger.bind(private=True).debug("TranscriptionBroadcaster [{}]: {}", self.participant, text)
        data = {
            'type': 'transcription',
            'participant': self.participant,
            'response_id': response_id,
            'text': text,
        }
        if self.participant == "User" and self._emotion_observer is not None:
            utt_id = int(
                getattr(
                    self._emotion_observer,
                    "transcript_utterance_id",
                    getattr(self._emotion_observer, "current_utterance_id", 0),
                )
                or 0
            )
            if utt_id > 0:
                data['utterance_id'] = utt_id
                record_fn = getattr(self._emotion_observer, "record_transcribed_utterance", None)
                if callable(record_fn):
                    record_fn(utt_id)
        await self.push_frame(OutputTransportMessageFrame(message={
            "label": "rtvi-ai",
            "type": "server-message",
            "data": data,
        }))

    async def _process_bot_frame(self, frame: Frame) -> bool:
        """Stream the bot's reply through the transcript; True if the frame was handled."""
        stream = self._bot_transcript
        if isinstance(frame, (LLMFullResponseStartFrame, InterruptionFrame)):
            stream.reset()
        elif isinstance(frame, LLMFullResponseEndFrame):
            await self._send_transcription(stream.flush(), self._bot_response_id)
        elif isinstance(frame, TextFrame) and not isinstance(frame, (TranscriptionFrame, InterimTranscriptionFrame)):
            response_id = getattr(frame, "response_id", None)
            if response_id != self._bot_response_id:
                await self._send_transcription(stream.flush(), self._bot_response_id)
                self._bot_response_id = response_id
            await self._send_transcription(stream.feed(frame.text or ""), response_id)
        else:
            return False
        return True

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.DOWNSTREAM:
            if self._bot_transcript is not None and await self._process_bot_frame(frame):
                pass
            elif isinstance(frame, InterimTranscriptionFrame):
                ui_text = re.sub(r'\[.*?\]', '', frame.text or "").strip()
                if ui_text:
                    await self.push_frame(OutputTransportMessageFrame(message={
                        "label": "rtvi-ai",
                        "type": "server-message",
                        "data": {
                            'type': 'interim_transcription',
                            'participant': self.participant,
                            'text': ui_text
                        }
                    }))
            elif isinstance(frame, (TranscriptionFrame, TextFrame)):
                await self._send_transcription(re.sub(r'\[.*?\]', '', frame.text or "").strip(),
                                               getattr(frame, 'response_id', None))

        await self.push_frame(frame, direction)


class StartTriggerProcessor(FrameProcessor):
    def __init__(
        self,
        context,
        context_aggregator,
        skip_stt: bool,
        *,
        protect_initial_greeting: bool = False,
        greeting_guard_max_secs: float = 2.5,
    ):
        super().__init__()
        self.context = context
        self.context_aggregator = context_aggregator
        self.skip_stt = skip_stt
        self.triggered = False
        self._protect_initial_greeting = bool(protect_initial_greeting)
        self._greeting_guard_max_secs = max(0.2, float(greeting_guard_max_secs))
        self._greeting_guard_active = self._protect_initial_greeting
        self._greeting_guard_started_at = 0.0

    def _release_greeting_guard(self, reason: str) -> None:
        if self._greeting_guard_active:
            logger.debug(f"[StartTriggerProcessor] Releasing telephony greeting guard ({reason}).")
            self._greeting_guard_active = False

    async def process_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
        await super().process_frame(frame, direction)
        if self._greeting_guard_active:
            if isinstance(frame, StartFrame) and self._greeting_guard_started_at == 0.0:
                self._greeting_guard_started_at = time.monotonic()
            elif isinstance(
                frame,
                (BotStartedSpeakingFrame, BotStoppedSpeakingFrame, TTSStartedFrame, TTSStoppedFrame),
            ):
                self._release_greeting_guard(type(frame).__name__)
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
                    if self._protect_initial_greeting:
                        self._greeting_guard_active = True
                        self._greeting_guard_started_at = time.monotonic()
                    logger.info("[StartTriggerProcessor] start_trigger received. Queueing initial greeting turn.")
                    await self.push_frame(LLMRunFrame())
                return
        if self._greeting_guard_active and isinstance(frame, InputAudioRawFrame):
            if self._greeting_guard_started_at == 0.0:
                self._greeting_guard_started_at = time.monotonic()
            if (time.monotonic() - self._greeting_guard_started_at) >= self._greeting_guard_max_secs:
                self._release_greeting_guard("watchdog_timeout")
            else:
                # Hold pickup "Hello?" noise until the opening greeting starts playing so
                # STT/VAD does not cancel and regenerate the greeting multiple times.
                return
        await self.push_frame(frame, direction)


def cascade_greeting_text(persona_architecture, stt_language) -> str:
    """The user turn that opens a cascade call: the persona's own text when it has one (Tara's
    neutral stub), else a greeting in the session language."""
    persona_text = getattr(persona_architecture, "greeting_text", None)
    if persona_text:
        return persona_text
    from agent_live import default_greeting_text
    return default_greeting_text(stt_language)


CASCADE_LANGUAGE_RULE = (
    "LANGUAGE: Start the call in {language}. If the caller speaks a whole turn in another "
    "language, or asks for one, reply in that language from your next sentence and stay in it "
    "until they switch again. Do not announce or comment on the switch. Use the everyday spoken "
    "form of each language (Hinglish for Hindi, not formal Hindi)."
)


def _normalize_cascade_language(language: Optional[str]) -> Optional[str]:
    if not language:
        return None
    primary = language.split(",")[0].strip().replace("_", "-")
    if not primary:
        return None
    if "-" not in primary:
        return "hi-IN" if primary.lower() in ("hi", "hindi") else primary.lower()
    lang_part, region_part = primary.split("-", 1)
    return f"{lang_part.lower()}-{region_part.upper()}"


def compose_cascade_system_prompt(
    system_instruction: Optional[str],
    tts_voice: Optional[str] = None,
    clean_tts_model: str = "gemini-3.8-flash-lite-tts",
    persona_id: Optional[str] = None,
    skip_stt: bool = False,
    language: Optional[str] = None,
    language_directive: bool = True,
    tts_expressive: Optional[bool] = None,
) -> str:
    """Build the system prompt for a Cascade session without mutating caller prompts.

    Like ``compose_live_system_prompt``, a caller- or persona-supplied
    ``system_instruction`` passes through without appending a conflicting
    "Never ask for the user's name" rule. The shared default ``SYSTEM_PROMPT``
    already contains the name- and gender-neutral rules for generic sessions.
    """
    if system_instruction:
        final_system_instruction = system_instruction
    else:
        gender = voice_profiles.voice_gender(tts_voice) or "female"
        final_system_instruction = SYSTEM_PROMPT.replace("female", gender)

    speech_prompt = tts_script.speech_prompt_for(clean_tts_model, persona_id, expressive=tts_expressive)
    if speech_prompt:
        final_system_instruction += "\n\n" + speech_prompt
    gender_rule = tts_script.voice_gender_rule(tts_voice)
    if gender_rule:
        final_system_instruction += "\n\n" + gender_rule

    if language_directive and language:
        effective_lang = _normalize_cascade_language(language)
        if effective_lang:
            final_system_instruction += "\n\n" + CASCADE_LANGUAGE_RULE.format(language=effective_lang)

    if skip_stt:
        final_system_instruction += (
            "\n\nIMPORTANT: The user's input is raw audio. Listen to it and respond naturally. "
            "Strictly answer ONLY the current user query. Do not bring up previous topics or simulate future turns."
        )
    return final_system_instruction



async def run_agent(
    websocket: WebSocket,
    tts_voice: str,
    tts_pace: float,
    llm_model: str = "gemini-3.5-flash-lite",
    stt_model: str = "gemini-transcribe-live-1-aistudio",
    stt_language: str = "en-US",
    tts_model: str = "gemini-3.8-flash-lite-tts",
    tts_voice_prompt: Optional[str] = None,
    tts_style: Optional[str] = None,
    tts_accent: Optional[str] = None,
    tts_pitch: Optional[str] = None,
    tts_pace_label: Optional[str] = None,
    tts_expressive: Optional[bool] = None,
    system_instruction: Optional[str] = None,
    tools: Optional[str] = None,
    skip_stt: bool = False,
    vad: bool = True,
    vad_mode: Optional[str] = None,
    custom_voice_key: Optional[str] = None,
    persona_id: Optional[str] = None,
    emotion_enabled: bool = False,
    ignore_background: bool = False,
    ambient_sound: str = "off",
    ambient_volume: float = 0.10,
    ambient_typing_on_tools: bool = False,
    noise_lane: str = "off",
    denoiser: str = "auto",
    transport_serializer: Optional[Any] = None,
    telephony_mode: bool = False,
):
    if telephony_mode:
        emotion_enabled = False
    project_id = os.getenv("GCP_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT") or ""
    location = os.getenv("GCP_LOCATION") or os.getenv("GOOGLE_CLOUD_LOCATION") or "us-central1"

    clean_stt_model = validate_stt_model(stt_model)
    clean_llm_model = validate_llm_model(llm_model)
    clean_tts_model = validate_tts_model(tts_model)

    if skip_stt and not supports_cascade_audio_input(clean_llm_model):
        logger.warning(f"[Cascade] {clean_llm_model} does not support raw audio input; forcing skip_stt=False")
        skip_stt = False

    # Automatically apply Persona Voice Design defaults if not explicitly overridden
    resolved_vd = resolve_persona_voice_design(
        persona_id,
        tts_style=tts_style,
        tts_pace_label=tts_pace_label,
        tts_accent=tts_accent,
        tts_pitch=tts_pitch,
        tts_voice_prompt=tts_voice_prompt,
    )
    tts_style = resolved_vd["style"]
    tts_pace_label = resolved_vd["pace"]
    tts_accent = resolved_vd["accent"]
    tts_pitch = resolved_vd["pitch"]
    if resolved_vd["prompt"]:
        tts_voice_prompt = resolved_vd["prompt"]

    from audio_denoisers import (
        broadcast_noise_lane_rms,
        broadcast_noise_lane_status,
        build_control_lane,
        normalize_noise_lane,
    )

    effective_noise_lane = normalize_noise_lane(noise_lane)
    if skip_stt or effective_noise_lane == "split":
        vad = True
    elif vad_mode:
        vad = vad_mode.strip().lower() in ("both", "silero")

    # With VAD disabled the STT service's own endpointing decides turn
    # boundaries. That is a slower but sometimes steadier signal on noisy input,
    # so it is offered as a choice rather than silently forced on.
    logger.info(
        f"Client-side VAD: {'enabled' if vad else 'disabled (STT endpointing only)'} "
        f"(vad_mode={vad_mode or 'default'}, skip_stt={skip_stt}, noise_lane={effective_noise_lane})"
    )

    stt = None
    if not skip_stt:
        stt_languages = [Language(lang.strip()) for lang in stt_language.split(',')] if stt_language else [Language("en-US"), Language("hi-IN")]
        if is_gemini_transcribe_live_model(clean_stt_model):
            is_ai_studio, _wire_model, stt_loc = resolve_transcribe_live_route(
                clean_stt_model,
                location=location,
                has_api_key=bool(os.getenv("GEMINI_API_KEY")),
            )
            gemini_api_key = _resolve_gemini_api_key(project_id) if is_ai_studio else os.getenv("GEMINI_API_KEY")

            stt = CustomGeminiTranscribeLiveService(
                project_id=project_id,
                location=stt_loc,
                api_key=gemini_api_key,
                model=clean_stt_model,
                languages=stt_languages,
                is_ai_studio=is_ai_studio,
            )
        else:
            # chirp_3 is hosted in US multi-region ("us"), while chirp_2 is in us-central1
            stt_loc = "us-central1" if ("chirp_2" in clean_stt_model) else "us"
            stt = CustomGoogleSTTService(
                vertexai_project=project_id,
                location=stt_loc,
                settings=GoogleSTTService.Settings(
                    languages=stt_languages,
                    model=clean_stt_model,
                    enable_interim_results=True,
                )
            )

    from persona_registry import get_persona_architecture
    persona_architecture = get_persona_architecture(persona_id)
    if persona_id:
        logger.info(
            f"[Cascade] Persona architecture: {persona_architecture.pattern.value} "
            f"(persona_id={persona_id})"
        )
        arch_instruction = persona_architecture.compose_system_prompt(system_instruction, engine="cascade")
        if arch_instruction:
            system_instruction = arch_instruction

    final_system_instruction = compose_cascade_system_prompt(
        system_instruction,
        tts_voice=tts_voice,
        clean_tts_model=clean_tts_model,
        persona_id=persona_id,
        skip_stt=skip_stt,
        language=stt_language,
        language_directive=not getattr(persona_architecture, "owns_language_policy", False),
        tts_expressive=tts_expressive,
    )

    is_aistudio_llm = "aistudio" in clean_llm_model or clean_llm_model == "gemma-4-26b-a4b-it"
    # Always pass the exact canonical model string ("gemini-3.8-flash", "gemini-3.5-flash-lite", "gemma-4-26b-a4b-it-maas", "gemma-4-26b-a4b-it") to the SDK
    actual_llm_model = clean_llm_model.replace("-aistudio", "")
    llm_location = (
        "global"
        if (actual_llm_model.endswith("-maas") or any(k in actual_llm_model for k in ["gemini-3", "3.8", "3.7", "3.5", "gemma-4"]))
        else location
    )

    thinking_config = build_cascade_thinking_config(actual_llm_model)

    from tool_catalog import register_runtime_tool_handlers, resolve_session_tools
    try:
        cascade_tools, _ = resolve_session_tools(
            persona_architecture, engine="cascade", tools_raw=tools
        )
    except ValueError as tool_err:
        logger.error(f"[Cascade] Invalid dynamic tools override ({tool_err}); falling back to default persona tools.")
        cascade_tools, _ = resolve_session_tools(
            persona_architecture, engine="cascade", tools_raw=None
        )

    tools_list = [{
        "function_declarations": [schema.to_default_dict() for schema in cascade_tools],
    }] if cascade_tools else None

    if is_aistudio_llm:
        gemini_api_key = _resolve_gemini_api_key(project_id)
        aistudio_kwargs = {
            "api_key": gemini_api_key,
            "settings": GoogleLLMService.Settings(
                model=actual_llm_model,
                system_instruction=final_system_instruction,
                max_tokens=1024 if thinking_config else 4096,
                thinking=thinking_config,
            ),
        }
        if tools_list:
            aistudio_kwargs["tools"] = tools_list
        llm = CustomGoogleAIStudioLLMService(**aistudio_kwargs)
    else:
        llm_kwargs = {
            "project_id": project_id,
            "location": llm_location,
            "settings": GoogleVertexLLMService.Settings(
                model=actual_llm_model,
                system_instruction=final_system_instruction,
                max_tokens=1024 if thinking_config else 4096,
                thinking=thinking_config,
            ),
        }
        if tools_list:
            llm_kwargs["tools"] = tools_list
        llm = CustomGoogleVertexLLMService(**llm_kwargs)

    async def broadcast_persona_event(payload: dict):
        """Push a persona telemetry event to the client over RTVI."""
        if telephony_mode:
            return
        await llm.push_frame(OutputTransportMessageFrame(message={
            "label": "rtvi-ai",
            "type": "server-message",
            "data": payload,
        }))

    register_runtime_tool_handlers(
        llm,
        active_schemas=cascade_tools,
        persona_architecture=persona_architecture,
        broadcast=broadcast_persona_event,
        engine="cascade",
    )
    llm.persona_architecture = persona_architecture
    llm.persona_broadcast = broadcast_persona_event

    if voice_profiles.is_gemini_clone_voice(tts_voice) and not voice_profiles.supports_gemini_clone(clean_tts_model):
        raise ValueError(
            "Gemini cloned voices are only supported on AI Studio gemini-3.8-flash-lite-tts or "
            "gemini-3.8-flash-tts (not Vertex AI models). Select a prebuilt or Voice Library voice."
        )
    gemini_voice_key = voice_profiles.resolve_gemini_voice_key(tts_voice)
    if voice_profiles.is_library_voice_id(tts_voice) and not tts_script.is_gemini_38_tts(clean_tts_model):
        raise ValueError("Voice Library voices (en-in-...) require gemini-3.8-flash-tts or gemini-3.8-flash-lite-tts.")
    cascade_stop_secs = 0.7 if skip_stt else 0.25
    if stt is not None and hasattr(stt, "_vad_stop_secs"):
        stt._vad_stop_secs = cascade_stop_secs

    is_clone = voice_profiles.is_custom_clone_voice(tts_voice)
    if is_clone and clean_tts_model != "google-tts":
        raise ValueError("Cloned voices require Google TTS (Chirp 3 HD). Select it before starting Cascade.")
    cloned_key_content = voice_profiles.resolve_clone_key(tts_voice, custom_voice_key)
    if is_clone:
        tts_language = "hi-IN" if (stt_language and any(l in stt_language.lower() for l in ["hi", "hindi"])) else "en-US"
        tts = CustomGoogleTTSService(
            voice_cloning_key=cloned_key_content,
            params=GoogleTTSService.InputParams(
                language=Language(tts_language),
                speaking_rate=tts_pace,
            ),
            text_transforms=[("*", strip_markdown)],
        )
    elif clean_tts_model.startswith("gemini"):
        tts_location = "global" if "gemini-3" in clean_tts_model else location
        langs = [lang.strip() for lang in (stt_language or "en-US").split(",") if lang.strip()]
        tts_lang = next((lang for lang in langs if lang.lower().startswith("hi")), None) or (langs or ["en-US"])[0]

        # Sanitize voice name for Gemini TTS
        effective_voice = tts_voice
        if "-Chirp3-HD-" in effective_voice:
            effective_voice = effective_voice.split("-Chirp3-HD-")[-1]
        elif (
            "-" in effective_voice
            and not effective_voice.startswith("Custom")
            and not voice_profiles.is_library_voice_id(effective_voice)
        ):
            effective_voice = effective_voice.split("-")[-1]

        if effective_voice.lower() == "callirhoe":
            effective_voice = "Aoede"
        if gemini_voice_key:
            effective_voice = tts_voice  # display label only; the key travels separately

        tts_kwargs = dict(
            project_id=project_id,
            location=tts_location,
            voice_id=effective_voice,
            model=clean_tts_model,  # Use the sanitized model
            sample_rate=24000,
            voice_prompt=tts_voice_prompt,
            language_code=tts_lang,
            tts_style=tts_style,
            tts_accent=tts_accent,
            tts_pitch=tts_pitch,
            tts_pace=tts_pace,
            tts_pace_label=tts_pace_label,
            tts_expressive=tts_expressive,
            voice_key=gemini_voice_key,
            text_transforms=[
                (
                    "*",
                    tts_script.Gemini38TextFilter()
                    if tts_script.is_gemini_38_tts(clean_tts_model)
                    else strip_markdown,
                )
            ],
        )
        if clean_tts_model in ("gemini-3.8-flash-lite-tts-bidi",):
            tts = VertexBidiGeminiTTSService(**tts_kwargs)
        else:
            tts = CustomVertexGeminiTTSService(**tts_kwargs)
    else:
        effective_voice = tts_voice
        langs = [lang.strip() for lang in (stt_language or "en-US").split(",") if lang.strip()]
        tts_language = next((lang for lang in langs if lang.lower().startswith("hi")), None) or (langs or ["en-US"])[0]
        if "-" not in effective_voice:
            effective_voice = f"{tts_language}-Chirp3-HD-{effective_voice}"
        else:
            tts_language = "-".join(effective_voice.split("-")[:2])

        tts = CustomGoogleTTSService(
            voice_id=effective_voice,
            params=GoogleTTSService.InputParams(
                language=Language(tts_language),
                speaking_rate=tts_pace
            ),
            text_transforms=[("*", strip_markdown)],
        )

    turn_tracker = TurnTracker(
        current_session_id(),
        "tts-llm-stt",
        vad_stop_padding_ms=int(round(cascade_stop_secs * 1000)) if vad else None,
    )
    for service in (llm, tts, stt):
        if service is not None:
            service._turn_tracker = turn_tracker

    lane_resources: list[Any] = []
    control_lane = None
    vad_analyzer: Optional[SileroVADAnalyzer] = None
    try:
        from ambient_mixer import build_ambient_components

        ambient_mixer_obj, ambient_input_proc, ambient_output_proc, ambient_tool_watcher = (
            build_ambient_components(
                ambient_sound=ambient_sound,
                ambient_volume=ambient_volume,
                ambient_typing_on_tools=ambient_typing_on_tools,
                use_external_tool_watcher=True,
            )
        )
        from audio_denoisers import normalize_denoiser

        # Wideband 16 kHz neural denoisers (DPDFNet) misclassify 300-3400 Hz narrowband
        # PSTN speech as noise below -45 dBFS and add 50 ms algorithmic lag. Bypass
        # automatic wideband denoising on telephony so Silero receives un-attenuated PSTN.
        effective_telephony_noise_lane = (
            "off"
            if (telephony_mode and normalize_denoiser(denoiser) in ("auto", "dpdfnet"))
            else effective_noise_lane
        )
        if telephony_mode and effective_telephony_noise_lane != effective_noise_lane:
            logger.info(
                "[Cascade/Telephony] Bypassing wideband denoiser on narrowband PSTN "
                f"(requested noise_lane={effective_noise_lane}, denoiser={denoiser}); "
                f"using Silero(stop_secs={cascade_stop_secs}, min_volume=0.25)."
            )
        control_lane = build_control_lane(
            noise_lane=effective_telephony_noise_lane,
            denoiser=denoiser,
            session_id=current_session_id(),
        )
        if control_lane is not None:
            lane_resources.append(control_lane)

        inline_audio_filter = (
            control_lane.as_audio_filter()
            if (control_lane is not None and effective_noise_lane == "inline")
            else None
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
                audio_out_mixer=ambient_mixer_obj,
                audio_in_filter=inline_audio_filter,
                **transport_extra_kwargs,
            ),
        )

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
        cascade_vad_params = VADParams(
            confidence=0.55 if skip_stt else (0.75 if ignore_background else 0.7),
            start_secs=0.15 if skip_stt else 0.2,
            stop_secs=cascade_stop_secs,
            min_volume=(
                0.25
                if telephony_mode
                else (0.45 if skip_stt else 0.6)
            ),
        )
        if vad and effective_telephony_noise_lane == "split" and control_lane is not None:
            from processors.split_lane_vad import ControlLaneVADAnalyzer

            vad_analyzer = ControlLaneVADAnalyzer(
                control_lane,
                params=cascade_vad_params,
                shadow_raw_vad=shadow_raw_vad,
                on_telemetry=_broadcast_noise_lane_status,
                on_rms=_broadcast_noise_lane_rms,
            )
            lane_resources.append(vad_analyzer)
        elif vad:
            vad_analyzer = SileroVADAnalyzer(params=cascade_vad_params)
        vad_processor = VADProcessor(vad_analyzer=vad_analyzer) if vad_analyzer else None

        def _noise_lane_turn_details() -> dict[str, Any]:
            if hasattr(vad_analyzer, "telemetry_snapshot"):
                snap = vad_analyzer.telemetry_snapshot()
            elif control_lane is not None:
                snap = control_lane.snapshot()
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
                "preroll_ms": snap.get("preroll_ms", 0.0),
                "raw_only_starts": snap.get("raw_only_starts", 0),
                "control_only_starts": snap.get("control_only_starts", 0),
            }

        if control_lane is not None:
            turn_tracker.set_turn_details_provider(_noise_lane_turn_details)
        cost_meter = CascadeCostLedger(current_session_id(), skip_stt=skip_stt)
        llm._cascade_meter = cost_meter
        llm._cost_input_mode = "audio" if skip_stt else "text"
        tts._cascade_meter = cost_meter
        if stt is not None:
            stt._cascade_meter = cost_meter

        from diagnostic_buffer import append_diagnostic_log
        from processors.background_speech_gate import (
            BackgroundSpeechEvaluator,
            CascadeBackgroundSpeechGate,
        )
        from processors.emotion_perception import AudioEmotionObserver

        emotion_observer = AudioEmotionObserver(
            enabled=emotion_enabled,
            record_utterance_audio=bool(ignore_background),
            delegate_to_background_gate=bool(emotion_enabled and ignore_background),
            session_id=current_session_id(),
            project_id=project_id,
            cost_meter=cost_meter,
        )
        persona_summary = " ".join((final_system_instruction or persona_id or "").split())[:280]
        bg_evaluator = (
            BackgroundSpeechEvaluator(
                enabled=True,
                project_id=project_id,
                persona_hint=persona_summary,
                include_emotion=bool(emotion_enabled),
            )
            if ignore_background
            else None
        )
        initial_greeting = cascade_greeting_text(persona_architecture, stt_language)

        from processors.user_idle import UserIdleProcessor

        is_hindi = (stt_language or "").strip().lower().startswith("hi")
        idle_prompts = (
            {
                1: "हेलो? क्या आप मुझे सुन पा रहे हैं?",
                2: "क्या आप अभी भी कॉल पर हैं?",
                3: "आवाज़ नहीं आ रही है, इसलिए अभी कॉल समाप्त की जा रही है। कृपया दोबारा कॉल कीजिए।",
            }
            if is_hindi
            else {
                1: "Hello? Are you able to hear me?",
                2: "Are you still there?",
                3: "I am unable to hear you, so I am ending the call now. Please call back anytime.",
            }
        )

        async def _handle_cascade_user_idle(processor: UserIdleProcessor, retry_count: int) -> bool:
            if retry_count in idle_prompts:
                await processor.push_frame(
                    TTSSpeakFrame(idle_prompts[retry_count]), FrameDirection.DOWNSTREAM
                )
                if retry_count == 3:
                    # End promptly after the goodbye finishes instead of waiting another full timeout.
                    processor.timeout = min(processor.timeout, 6.0)
                return True
            await processor.push_frame(EndTaskFrame(), FrameDirection.UPSTREAM)
            return False

        raw_idle = (os.getenv("CASCADE_USER_IDLE_SECS") or "").strip()
        try:
            idle_timeout_secs = float(raw_idle) if raw_idle else 30.0
            if not math.isfinite(idle_timeout_secs):
                idle_timeout_secs = 30.0
        except (TypeError, ValueError):
            logger.warning("Invalid CASCADE_USER_IDLE_SECS={!r}; defaulting to 30.0", raw_idle)
            idle_timeout_secs = 30.0
        user_idle = (
            UserIdleProcessor(callback=_handle_cascade_user_idle, timeout=idle_timeout_secs)
            if idle_timeout_secs > 0
            else None
        )

        if skip_stt:
            from processors.audio_accumulator import AudioAccumulator
            if vad_processor is None:
                # AudioAccumulator requires VADUserStartedSpeakingFrame / VADUserStoppedSpeakingFrame
                # to segment raw user audio when streaming STT is bypassed.
                vad_analyzer = SileroVADAnalyzer(
                    params=VADParams(confidence=0.7, start_secs=0.2, stop_secs=0.4, min_volume=0.6)
                )
                vad_processor = VADProcessor(vad_analyzer=vad_analyzer)
            context = LLMContext(messages=[
                {"role": "user", "content": initial_greeting}
            ])
            stt_languages = [lang.strip() for lang in stt_language.split(',')] if stt_language else ["en-US"]
            # When Skip STT is enabled, user audio goes directly to the LLM and parallel
            # Cloud Speech (chirp_3) transcription is disabled so true STT spend is $0.
            accumulator = AudioAccumulator(
                context,
                project_id=project_id,
                stt_languages=stt_languages,
                cost_meter=None,
                enable_parallel_stt=False,
                preroll_frames=18 if (effective_noise_lane == "split" and control_lane is not None and control_lane.is_active) else 15,
            )
            accumulator._emotion_observer = emotion_observer
            bg_gate = (
                CascadeBackgroundSpeechGate(
                    bg_evaluator,
                    emotion_observer=emotion_observer,
                    get_recent_audio=lambda: (
                        accumulator._last_turn_audio,
                        accumulator._last_turn_sample_rate,
                    ),
                    get_current_utterance_id=lambda: (
                        emotion_observer.transcript_utterance_id
                        or emotion_observer.current_utterance_id
                    ),
                    on_ignored_turn=turn_tracker.mark_ignored,
                    on_decision=lambda dec: append_diagnostic_log(
                        "Background Gate (Cascade/SkipSTT)",
                        f"{'RESPOND' if dec.should_respond else 'IGNORE'} "
                        f"(addressed={dec.addressed_probability:.0%}, "
                        f"bg={dec.background_probability:.0%}, {dec.latency_ms}ms, {dec.reason})",
                    ),
                )
                if bg_evaluator is not None
                else None
            )
            context_aggregator = LLMContextAggregatorPair(context)
            start_trigger = StartTriggerProcessor(
                context,
                context_aggregator,
                skip_stt=True,
                protect_initial_greeting=telephony_mode,
            )

            pipeline_elements = [
                transport.input(),
                *([ambient_input_proc] if ambient_input_proc else []),
                start_trigger,
                *([vad_processor] if vad_processor else []),
                TurnBoundaryProcessor(turn_tracker),
                emotion_observer,
                *([user_idle] if user_idle else []),
                accumulator,
                *([bg_gate] if bg_gate else []),
                llm,
                *([ambient_tool_watcher] if ambient_tool_watcher else []),
                TranscriptionBroadcaster(participant="Bot"),
                tts,
                context_aggregator.assistant(),
                ServerAudioTimingProcessor(emit_turn_ttfb=not telephony_mode),
                *([ambient_output_proc] if ambient_output_proc else []),
                transport.output()
            ]
        else:
            context = LLMContext(messages=[
                {"role": "user", "content": initial_greeting}
            ])
            cascade_strategies = build_cascade_user_turn_strategies()
            vad_start_strategy = cascade_strategies.start[0] if cascade_strategies.start else None
            if vad_start_strategy is not None and hasattr(vad_start_strategy, "arm_prefill"):
                llm._prefill_shield_arm = vad_start_strategy.arm_prefill
                llm._prefill_shield_clear = vad_start_strategy.release_prefill
            user_params = LLMUserAggregatorParams(
                # VADProcessor above owns audio analysis and broadcasts VAD frames.
                # Feeding the same analyzer here again would process each PCM twice.
                vad_analyzer=None,
                user_turn_strategies=cascade_strategies,
                user_turn_stop_timeout=resolve_cascade_user_turn_stop_timeout_secs(),
                **({"empty_user_turn": None} if ignore_background else {}),
            )
            context_aggregator = LLMContextAggregatorPair(context, user_params=user_params)
            start_trigger = StartTriggerProcessor(
                context,
                context_aggregator,
                skip_stt=False,
                protect_initial_greeting=telephony_mode,
            )
            bg_gate = (
                CascadeBackgroundSpeechGate(
                    bg_evaluator,
                    emotion_observer=emotion_observer,
                    get_recent_audio=emotion_observer.get_last_utterance_audio,
                    get_current_utterance_id=lambda: (
                        emotion_observer.transcript_utterance_id
                        or emotion_observer.current_utterance_id
                    ),
                    on_ignored_turn=turn_tracker.mark_ignored,
                    on_decision=lambda dec: append_diagnostic_log(
                        "Background Gate (Cascade)",
                        f"{'RESPOND' if dec.should_respond else 'IGNORE'} "
                        f"(addressed={dec.addressed_probability:.0%}, "
                        f"bg={dec.background_probability:.0%}, {dec.latency_ms}ms, {dec.reason})",
                    ),
                )
                if bg_evaluator is not None
                else None
            )

            pipeline_elements = [
                transport.input(),
                *([ambient_input_proc] if ambient_input_proc else []),
                start_trigger,
                *([vad_processor] if vad_processor else []),
                TurnBoundaryProcessor(turn_tracker),
                emotion_observer,
                *([user_idle] if user_idle else []),
                stt,
                TranscriptionBroadcaster(participant="User", emotion_observer=emotion_observer),
                context_aggregator.user(),
                UserContextOriginBinder(),
                *([bg_gate] if bg_gate else []),
                llm,
                *([ambient_tool_watcher] if ambient_tool_watcher else []),
                TranscriptionBroadcaster(participant="Bot"),
                tts,
                context_aggregator.assistant(),
                ServerAudioTimingProcessor(emit_turn_ttfb=not telephony_mode),
                *([ambient_output_proc] if ambient_output_proc else []),
                transport.output()
            ]

        pipeline = Pipeline(pipeline_elements)

        task = PipelineTask(
            pipeline,
            enable_rtvi=not telephony_mode,
            params=PipelineParams(
                enable_metrics=True,
                enable_usage_metrics=True,
                report_only_initial_ttfb=False,
                audio_in_sample_rate=16000,
                audio_out_sample_rate=effective_audio_out_sample_rate,
            ),
        )

        def _cleanup_control_lane() -> None:
            if hasattr(vad_analyzer, "close"):
                vad_analyzer.close()
            if control_lane is not None:
                control_lane.close()

        @transport.event_handler("on_client_connected")
        async def on_client_connected(transport, client):
            logger.info("Pipecat Client connected to STT-LLM-TTS pipeline")
            if telephony_mode:
                await task.queue_frame(
                    InputTransportMessageFrame(message={"type": "start_trigger"})
                )
                return
            if hasattr(vad_analyzer, "telemetry_snapshot"):
                await _broadcast_noise_lane_status(vad_analyzer.telemetry_snapshot())
            elif control_lane is not None:
                await _broadcast_noise_lane_status(control_lane.snapshot())
            # Defer greeting until start_trigger message is received when user clicks Start Listening

        @transport.event_handler("on_client_disconnected")
        async def on_client_disconnected(transport, client):
            turn_tracker.close()
            _cleanup_control_lane()
            logger.info("Pipecat Client disconnected from STT-LLM-TTS pipeline")
            await task.cancel()

        runner = PipelineRunner(handle_sigint=False)
        try:
            await runner.run(task)
        finally:
            turn_tracker.close()
            _cleanup_control_lane()
    finally:
        turn_tracker.close()
        for resource in reversed(lane_resources):
            if hasattr(resource, "cleanup"):
                try:
                    await resource.cleanup()
                except Exception as exc:
                    logger.debug(f"[split-lane] Cascade resource cleanup failed: {exc}")
            elif hasattr(resource, "close"):
                resource.close()

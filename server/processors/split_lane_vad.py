"""Split-Lane VAD analyzer: denoised control lane with byte-identical raw audio lane.

Stock Pipecat ``VADProcessor.process_frame`` forwards raw ``InputAudioRawFrame``
downstream immediately and then invokes ``VADAnalyzer.analyze_audio(buffer)``.
``ControlLaneVADAnalyzer`` overrides only that public method:

- Lane B (content lane -> Gemini Live / BackgroundSpeechGate): untouched raw
  PCM frames pushed by ``VADProcessor``.
- Lane A (control lane -> Silero VAD): denoised via ``ControlLane`` on its own
  single-worker thread pool under a 20 ms watchdog, then scored by Silero.

Because Lane A adds denoiser latency (50 ms measured causal lag on DPDFNet plus
onset rise time), ``control_lane_preroll_secs`` ensures both
``GeminiLiveLLMService(user_audio_preroll_secs=...)`` and
``LiveBackgroundSpeechGate(pre_roll_secs=...)`` buffer enough raw pre-roll to
preserve the caller's first syllable without clipping.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Optional

from loguru import logger
import numpy as np
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams, VADState

from audio_denoisers import (
    ControlLane,
    DEFAULT_RMS_INTERVAL_SECS,
    DEFAULT_SAMPLE_RATE_HZ,
    _MAX_INFLIGHT_RMS_TASKS,
)

MIN_SPLIT_LANE_PREROLL_SECS = 0.5
PREROLL_ONSET_HEADROOM_SECS = 0.3
SHADOW_MATCH_WINDOW_SECS = 0.5
# DPDFNet strips ambient room noise down to ~-60 dBFS, so Pipecat's exponential
# volume smoother starts near 0.0 instead of riding the raw noise floor. Keeping
# raw-tuned min_volume=0.6 on the denoised lane delays soft speech detection by
# 220-600 ms and clips opening syllables out of the pre-roll buffer. Silero's
# neural confidence gates non-speech cleanly on denoised audio; shadow raw VAD
# keeps the caller's original min_volume for an honest raw-vs-denoised delta.
DENOISED_LANE_MIN_VOLUME = 0.0


def control_lane_preroll_secs(start_secs: float, denoiser_delay_ms: float) -> float:
    """Compute raw audio pre-roll duration covering Silero + denoiser onset lag.

    Args:
        start_secs: Silero ``VADParams.start_secs`` confirmation window.
        denoiser_delay_ms: Algorithmic latency of the active control-lane denoiser.

    Returns:
        Pre-roll window in seconds, floored at ``0.5 s`` so Lane A's delayed
        onset never clips the first syllable on Lane B.
    """
    safe_start = max(0.0, float(start_secs))
    safe_delay_secs = max(0.0, float(denoiser_delay_ms)) / 1000.0
    return round(
        max(MIN_SPLIT_LANE_PREROLL_SECS, safe_start + safe_delay_secs + PREROLL_ONSET_HEADROOM_SECS),
        4,
    )


class _ShadowRawComparator:
    """Tracks raw-vs-denoised Silero speech-start divergences in audio-stream time.

    Follows Pipecat ``VADController._handle_vad`` semantics:
      - Speech begins on transition into ``VADState.SPEAKING`` from non-speaking.
      - Speech stays active across ``VADState.STOPPING`` dips (so brief
        mid-utterance pauses never fabricate extra starts).
      - Speech ends only on ``VADState.QUIET``.

    Because Lane A lags raw audio by 40-200 ms, starts on raw vs. control within
    ``match_window_secs`` of stream audio time are paired as the same utterance.
    Using cumulative audio time (samples / sample_rate) makes counts invariant
    between real-time calls and faster-than-real-time offline replays.
    """

    def __init__(self, *, match_window_secs: float = SHADOW_MATCH_WINDOW_SECS) -> None:
        self._window = max(0.05, float(match_window_secs))
        self._stream_secs = 0.0
        self._raw_speaking = False
        self._control_speaking = False
        self._pending_raw_start_at: Optional[float] = None
        self._pending_control_start_at: Optional[float] = None
        self._last_control_start_at: Optional[float] = None
        self._last_raw_start_at: Optional[float] = None
        self.raw_only_starts = 0
        self.control_only_starts = 0

    @staticmethod
    def _next_speaking(prev: bool, state: VADState) -> bool:
        if state == VADState.SPEAKING:
            return True
        if state == VADState.QUIET:
            return False
        # STARTING / STOPPING preserve the current confirmed speaking state.
        return prev

    def observe(
        self,
        raw_state: VADState,
        control_state: VADState,
        *,
        chunk_secs: float = 0.02,
    ) -> None:
        self._stream_secs += max(0.0, float(chunk_secs))
        now = self._stream_secs

        raw_now = self._next_speaking(self._raw_speaking, raw_state)
        control_now = self._next_speaking(self._control_speaking, control_state)

        raw_entered = raw_now and not self._raw_speaking
        control_entered = control_now and not self._control_speaking

        if raw_entered:
            self._last_raw_start_at = now
            if self._pending_control_start_at is not None and (
                now - self._pending_control_start_at
            ) <= self._window:
                self._pending_control_start_at = None
            elif control_now or (
                self._last_control_start_at is not None
                and (now - self._last_control_start_at) <= self._window
            ):
                pass
            else:
                if self._pending_raw_start_at is not None:
                    self.raw_only_starts += 1
                self._pending_raw_start_at = now

        if control_entered:
            self._last_control_start_at = now
            if self._pending_raw_start_at is not None and (
                now - self._pending_raw_start_at
            ) <= self._window:
                self._pending_raw_start_at = None
            elif raw_now or (
                self._last_raw_start_at is not None
                and (now - self._last_raw_start_at) <= self._window
            ):
                pass
            else:
                if self._pending_control_start_at is not None:
                    self.control_only_starts += 1
                self._pending_control_start_at = now

        if self._pending_raw_start_at is not None:
            if control_now:
                self._pending_raw_start_at = None
            elif (not raw_now) or ((now - self._pending_raw_start_at) > self._window):
                self.raw_only_starts += 1
                self._pending_raw_start_at = None

        if self._pending_control_start_at is not None:
            if raw_now:
                self._pending_control_start_at = None
            elif (not control_now) or ((now - self._pending_control_start_at) > self._window):
                self.control_only_starts += 1
                self._pending_control_start_at = None

        self._raw_speaking = raw_now
        self._control_speaking = control_now

    def flush(self) -> None:
        """Finalize any unmatched pending speech starts at stream end."""
        if self._pending_raw_start_at is not None:
            self.raw_only_starts += 1
            self._pending_raw_start_at = None
        if self._pending_control_start_at is not None:
            self.control_only_starts += 1
            self._pending_control_start_at = None


class ControlLaneVADAnalyzer(SileroVADAnalyzer):
    """``SileroVADAnalyzer`` subclass running ``ControlLane`` strictly on Lane A.

    Raw frames forwarded downstream by ``VADProcessor`` are never touched.
    """

    def __init__(
        self,
        control_lane: ControlLane,
        *,
        sample_rate: Optional[int] = None,
        params: Optional[VADParams] = None,
        shadow_raw_vad: bool = False,
        on_telemetry: Optional[Callable[[dict[str, Any]], Any]] = None,
        telemetry_interval_secs: float = 2.0,
        on_rms: Optional[Callable[[dict[str, Any]], Any]] = None,
        rms_interval_secs: float = DEFAULT_RMS_INTERVAL_SECS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._control_lane = control_lane
        # Only allocate a shadow Silero model/executor when denoising is actually active.
        self._shadow_enabled = bool(shadow_raw_vad) and control_lane.is_active
        self._shadow_analyzer: Optional[SileroVADAnalyzer] = (
            SileroVADAnalyzer(sample_rate=sample_rate, params=params)
            if self._shadow_enabled
            else None
        )
        self._comparator = _ShadowRawComparator()
        self._on_telemetry = on_telemetry
        self._telemetry_interval_secs = max(0.25, float(telemetry_interval_secs))
        self._on_rms = on_rms
        self._rms_interval_secs = max(0.05, float(rms_interval_secs))
        self._clock = clock
        self._last_telemetry_at = 0.0
        self._telemetry_tasks: set[asyncio.Task[Any]] = set()
        self._last_rms_at = 0.0
        self._rms_batch: list[list[float | int]] = []
        self._rms_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False
        # Avoid duplicate periodic emissions from ControlLane when analyzer owns snapshots/RMS.
        if self._on_telemetry is not None:
            self._control_lane.set_telemetry_callback(None)
        if self._on_rms is not None:
            self._control_lane.set_rms_callback(None)
        self._raw_min_volume = (
            params.min_volume if params is not None else VADParams().min_volume
        )
        primary_params = self._primary_vad_params(params)
        super().__init__(sample_rate=sample_rate, params=primary_params)

    def _primary_vad_params(self, params: Optional[VADParams]) -> Optional[VADParams]:
        """Relax min_volume on Lane A only when denoising is active."""
        if not self._control_lane.is_active:
            return params
        base = params if params is not None else VADParams()
        if base.min_volume <= DENOISED_LANE_MIN_VOLUME:
            return base
        return base.model_copy(update={"min_volume": DENOISED_LANE_MIN_VOLUME})

    @property
    def control_lane(self) -> ControlLane:
        return self._control_lane

    @property
    def preroll_secs(self) -> float:
        return control_lane_preroll_secs(self._params.start_secs, self._control_lane.delay_ms)

    def set_sample_rate(self, sample_rate: int) -> None:
        # Configure shadow sample_rate BEFORE super().set_sample_rate() because
        # VADAnalyzer.set_sample_rate() immediately dispatches to self.set_params(),
        # which forwards to the shadow analyzer and divides by shadow.sample_rate.
        if self._shadow_analyzer is not None:
            self._shadow_analyzer.set_sample_rate(sample_rate)
        super().set_sample_rate(sample_rate)

    def set_params(self, params: VADParams) -> None:
        # When super().set_sample_rate() dispatches self.set_params(self._params),
        # `params` already carries the relaxed Lane A min_volume. Keep shadow raw VAD
        # at the caller's original raw min_volume while updating if a new params object is passed.
        if params is not self._params:
            self._raw_min_volume = params.min_volume
        super().set_params(self._primary_vad_params(params) or params)
        if self._shadow_analyzer is not None and self._shadow_analyzer.sample_rate > 0:
            shadow_params = (
                params.model_copy(update={"min_volume": self._raw_min_volume})
                if params.min_volume != self._raw_min_volume
                else params
            )
            self._shadow_analyzer.set_params(shadow_params)

    async def analyze_audio(self, buffer: bytes) -> VADState:
        """Denoise ``buffer`` on Lane A and evaluate Silero VAD on the cleaned audio."""
        sr = self.sample_rate or DEFAULT_SAMPLE_RATE_HZ
        control_audio = await self._control_lane.process(buffer, sample_rate=sr)

        if not control_audio:
            # Denoiser is still buffering its initial STFT window; keep current state.
            control_state = self._vad_state
        else:
            control_state = await super().analyze_audio(control_audio)

        raw_state: Optional[VADState] = None
        if self._shadow_analyzer is not None and self._control_lane.is_active:
            try:
                raw_state = await self._shadow_analyzer.analyze_audio(buffer)
                chunk_secs = (len(buffer) // 2) / float(sr) if sr > 0 else 0.02
                self._comparator.observe(raw_state, control_state, chunk_secs=chunk_secs)
            except Exception as exc:
                logger.debug(f"[split-lane] Shadow raw VAD observation skipped: {exc}")

        self._maybe_emit_rms(raw_state, control_state)
        self._maybe_emit_telemetry()
        return control_state

    def _maybe_emit_rms(
        self,
        raw_state: Optional[VADState],
        control_state: VADState,
    ) -> None:
        if self._on_rms is None or self._closed:
            return
        raw_rms, clean_rms = self._control_lane.last_rms_pair
        raw_speaking = 1 if raw_state == VADState.SPEAKING else 0
        clean_speaking = 1 if control_state == VADState.SPEAKING else 0
        self._rms_batch.append(
            [round(raw_rms, 4), round(clean_rms, 4), raw_speaking, clean_speaking]
        )
        if len(self._rms_batch) > 16:
            del self._rms_batch[:-16]
        now = self._clock()
        if (now - self._last_rms_at) < self._rms_interval_secs:
            return
        self._last_rms_at = now
        if len(self._rms_tasks) >= _MAX_INFLIGHT_RMS_TASKS:
            self._rms_batch = []
            return
        samples = self._rms_batch
        self._rms_batch = []
        payload = {
            **self._control_lane.rms_meta(),
            "raw_only_starts": self._comparator.raw_only_starts,
            "samples": samples,
        }
        try:
            result = self._on_rms(payload)
            if asyncio.iscoroutine(result):
                task = asyncio.get_running_loop().create_task(result)
                self._rms_tasks.add(task)
                task.add_done_callback(self._rms_tasks.discard)
        except Exception as exc:
            logger.debug(f"[split-lane] RMS callback skipped: {exc}")

    def _maybe_emit_telemetry(self, *, force: bool = False) -> None:
        if self._on_telemetry is None or self._closed:
            return
        now = self._clock()
        if not force and (now - self._last_telemetry_at) < self._telemetry_interval_secs:
            return
        self._last_telemetry_at = now
        try:
            result = self._on_telemetry(self.telemetry_snapshot())
            if asyncio.iscoroutine(result):
                task = asyncio.get_running_loop().create_task(result)
                self._telemetry_tasks.add(task)
                task.add_done_callback(self._telemetry_tasks.discard)
        except Exception as exc:
            logger.debug(f"[split-lane] Telemetry callback skipped: {exc}")

    def telemetry_snapshot(self) -> dict[str, Any]:
        """Return merged denoiser + split-lane VAD telemetry snapshot."""
        snap = self._control_lane.snapshot()
        snap["preroll_ms"] = round(self.preroll_secs * 1000.0, 1)
        snap["raw_only_starts"] = self._comparator.raw_only_starts
        snap["control_only_starts"] = self._comparator.control_only_starts
        snap["shadow_raw_vad"] = self._shadow_enabled
        return snap

    def close(self) -> None:
        """Idempotently finalize shadow counters, cancel pending telemetry tasks, and release lane."""
        if self._closed:
            return
        self._closed = True
        self._comparator.flush()
        for task in list(self._telemetry_tasks):
            if not task.done():
                task.cancel()
        self._telemetry_tasks.clear()
        for task in list(self._rms_tasks):
            if not task.done():
                task.cancel()
        self._rms_tasks.clear()
        self._rms_batch.clear()
        self._control_lane.close()

    async def cleanup(self) -> None:
        """Pipecat lifecycle cleanup: shut down lane, shadow Silero, and primary Silero."""
        self.close()
        if self._shadow_analyzer is not None:
            await self._shadow_analyzer.cleanup()
        await super().cleanup()

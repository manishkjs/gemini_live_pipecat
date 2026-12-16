"""Offline noisy-audio loopback harness for Split-Lane Audio vs Raw Silero VAD.

Runs completely offline (zero Vertex / AI Studio API calls) using a mock
Gemini Live sink that records ``ActivityStart``, ``ActivityEnd``, pre-rolled
raw PCM chunks, and SHA-256 hashes of every byte pushed downstream.

Usage:
    PYTHONPATH=server server/venv/bin/python server/tests/audio_harness/eval_split_lane.py
    taskset -c 0,1 PYTHONPATH=server server/venv/bin/python server/tests/audio_harness/eval_split_lane.py --load-test
"""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import statistics
import sys
import threading
import time
from typing import Optional

import numpy as np
import soundfile as sf

SERVER_DIR = Path(__file__).resolve().parents[2]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    EndFrame,
    Frame,
    InputAudioRawFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from audio_denoisers import (
    DPDFNetDenoiser,
    SplitLaneAdmissionLimiter,
    build_control_lane,
)
from processors.split_lane_vad import ControlLaneVADAnalyzer, control_lane_preroll_secs

SR = 16000
CHUNK_SAMPLES = 320  # 20 ms
CAFE_OGG = SERVER_DIR / "assets" / "ambience" / "cafe.ogg"


def _resample_linear(samples: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr == dst_sr:
        return samples.astype(np.float32, copy=False)
    dst_len = int(round(len(samples) * dst_sr / float(src_sr)))
    src_idx = np.linspace(0, len(samples) - 1, dst_len, dtype=np.float64)
    return np.interp(src_idx, np.arange(len(samples), dtype=np.float64), samples).astype(np.float32)


def _load_wav_or_synth(path: Optional[Path], duration_secs: float, f0_hz: float) -> np.ndarray:
    if path is not None and path.is_file():
        data, file_sr = sf.read(str(path), dtype="float32")
        if data.ndim > 1:
            data = data.mean(axis=1)
        audio = _resample_linear(data, file_sr, SR)
        if len(audio) >= int(duration_secs * SR):
            return audio[: int(duration_secs * SR)]
    n = int(round(duration_secs * SR))
    t = np.arange(n, dtype=np.float32) / float(SR)
    syllable_env = 0.5 * (1.0 + np.sin(2.0 * np.pi * 3.8 * t))
    speech = (
        0.55 * np.sin(2.0 * np.pi * f0_hz * t)
        + 0.30 * np.sin(2.0 * np.pi * (2.0 * f0_hz) * t)
        + 0.15 * np.sin(2.0 * np.pi * (3.0 * f0_hz) * t)
    ) * syllable_env
    return (speech * 0.25).astype(np.float32)


def _load_cafe_noise(length: int) -> np.ndarray:
    if CAFE_OGG.is_file():
        data, file_sr = sf.read(str(CAFE_OGG), dtype="float32")
        if data.ndim > 1:
            data = data.mean(axis=1)
        cafe = _resample_linear(data, file_sr, SR)
        reps = int(np.ceil(length / max(1, len(cafe))))
        return np.tile(cafe, reps)[:length]
    rng = np.random.default_rng(7)
    return (0.05 * rng.standard_normal(length)).astype(np.float32)


def _scale_rms(signal: np.ndarray, target_rms: float) -> np.ndarray:
    rms = float(np.sqrt(np.mean(signal * signal))) + 1e-8
    return signal * (target_rms / rms)


def _synth_fan_and_horn(length: int, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    white = rng.standard_normal(length).astype(np.float32)
    # Simple low-pass ceiling fan rumble + periodic car horn bursts.
    kernel = np.ones(16, dtype=np.float32) / 16.0
    fan = np.convolve(white, kernel, mode="same")
    fan = _scale_rms(fan, 0.06)
    horn = np.zeros(length, dtype=np.float32)
    t_horn = np.arange(int(0.45 * SR), dtype=np.float32) / float(SR)
    blast = 0.18 * (np.sin(2.0 * np.pi * 420.0 * t_horn) + 0.6 * np.sin(2.0 * np.pi * 525.0 * t_horn))
    for sec in (2, 11, 18, 27, 36, 44):
        idx = sec * SR
        if idx + len(blast) <= length:
            horn[idx : idx + len(blast)] += blast
    return fan + horn


def _mix_at_snr(clean: np.ndarray, noise: np.ndarray, snr_db: float) -> np.ndarray:
    speech_mask = np.abs(clean) > 0.005
    speech_rms = float(np.sqrt(np.mean(clean[speech_mask] ** 2))) if np.any(speech_mask) else 0.1
    target_noise_rms = speech_rms / (10.0 ** (snr_db / 20.0))
    return np.clip(clean + _scale_rms(noise, target_noise_rms), -1.0, 1.0).astype(np.float32)


class _MockGeminiLiveSink(FrameProcessor):
    """Simulates Pipecat's GeminiLiveLLMService manual-VAD pre-roll + gating."""

    def __init__(self, preroll_secs: float) -> None:
        super().__init__()
        self._preroll_max_bytes = int(round(preroll_secs * SR * 2))
        self._preroll: deque[tuple[float, bytes]] = deque()
        self._preroll_bytes = 0
        self._in_activity = False
        self.received_raw_hashes: list[str] = []
        self.sent_windows: list[tuple[float, float, int]] = []
        self._cur_start_audio_sec: Optional[float] = None
        self._cur_window_bytes = 0
        self._processed_samples = 0

    @property
    def current_stream_sec(self) -> float:
        return self._processed_samples / float(SR)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            frame_start_sec = self.current_stream_sec
            self._processed_samples += len(frame.audio) // 2
            self.received_raw_hashes.append(hashlib.sha256(frame.audio).hexdigest())
            if self._in_activity:
                self._cur_window_bytes += len(frame.audio)
            else:
                self._preroll.append((frame_start_sec, frame.audio))
                self._preroll_bytes += len(frame.audio)
                while self._preroll_bytes > self._preroll_max_bytes and self._preroll:
                    _, old = self._preroll.popleft()
                    self._preroll_bytes -= len(old)
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            if not self._in_activity:
                self._in_activity = True
                earliest = (
                    self._preroll[0][0] if self._preroll else self.current_stream_sec
                )
                self._cur_start_audio_sec = earliest
                self._cur_window_bytes = sum(len(b) for _, b in self._preroll)
                self._preroll.clear()
                self._preroll_bytes = 0
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            if self._in_activity:
                self._in_activity = False
                self.sent_windows.append(
                    (
                        self._cur_start_audio_sec or self.current_stream_sec,
                        self.current_stream_sec,
                        self._cur_window_bytes,
                    )
                )
                self._cur_start_audio_sec = None
                self._cur_window_bytes = 0
        await self.push_frame(frame, direction)


@dataclass(frozen=True)
class EvalResult:
    scenario: str
    mode: str
    raw_sha256_exact: bool
    turn_count: int
    expected_turns: int
    max_onset_clip_ms: float
    mean_end_lag_ms: float
    false_starts: int
    denoise_p50_ms: float
    fail_open_frames: int


async def _run_scenario(
    name: str,
    waveform: np.ndarray,
    speech_intervals: list[tuple[float, float]],
    *,
    split_lane: bool,
) -> EvalResult:
    pcm_all = (np.clip(waveform, -1.0, 1.0) * 32767.0).astype("<i2")
    chunks = [
        pcm_all[i : i + CHUNK_SAMPLES].tobytes()
        for i in range(0, len(pcm_all) - CHUNK_SAMPLES + 1, CHUNK_SAMPLES)
    ]
    expected_hashes = [hashlib.sha256(c).hexdigest() for c in chunks]

    vad_params = VADParams(start_secs=0.2, stop_secs=0.4)
    limiter = SplitLaneAdmissionLimiter(max_sessions=4)
    lane = None
    if split_lane:
        lane = build_control_lane(
            noise_lane="split", denoiser="dpdfnet", session_id=f"eval-{name}", limiter=limiter
        )
        assert lane is not None
        analyzer = ControlLaneVADAnalyzer(lane, params=vad_params, shadow_raw_vad=True)
        preroll_secs = control_lane_preroll_secs(vad_params.start_secs, lane.delay_ms)
    else:
        analyzer = SileroVADAnalyzer(params=vad_params)
        preroll_secs = vad_params.start_secs + 0.1  # Pipecat default auto-size (0.30 s)

    proc = VADProcessor(vad_analyzer=analyzer)
    sink = _MockGeminiLiveSink(preroll_secs=preroll_secs)
    task = PipelineTask(
        Pipeline([proc, sink]),
        params=PipelineParams(audio_in_sample_rate=SR, audio_out_sample_rate=24000),
    )

    try:
        async def _feed() -> None:
            for chunk in chunks:
                await task.queue_frame(
                    InputAudioRawFrame(audio=chunk, sample_rate=SR, num_channels=1)
                )
            await task.queue_frame(EndFrame())

        await asyncio.gather(
            PipelineRunner(handle_sigint=False).run(task),
            _feed(),
        )

        snap = (
            analyzer.telemetry_snapshot()
            if hasattr(analyzer, "telemetry_snapshot")
            else {"denoise_ms_p50": 0.0, "fail_open_frames": 0}
        )
        assert proc.is_usable, f"VADProcessor became unusable during {name}!"
    finally:
        await analyzer.cleanup()

    # Measure onset clipping against ground-truth speech intervals & false starts outside intervals.
    onset_clips_ms: list[float] = []
    end_lags_ms: list[float] = []
    matched_windows: set[int] = set()
    for s_start, s_end in speech_intervals:
        overlaps = [
            (w_idx, w_start, w_end)
            for w_idx, (w_start, w_end, _) in enumerate(sink.sent_windows)
            if w_end >= s_start and w_start <= s_end
        ]
        if overlaps:
            for w_idx, _, _ in overlaps:
                matched_windows.add(w_idx)
            first_start = overlaps[0][1]
            last_end = overlaps[-1][2]
            onset_clips_ms.append(max(0.0, (first_start - s_start) * 1000.0))
            end_lags_ms.append((last_end - s_end) * 1000.0)

    false_starts = len(sink.sent_windows) - len(matched_windows)
    return EvalResult(
        scenario=name,
        mode="split(dpdfnet)" if split_lane else "raw(silero)",
        raw_sha256_exact=(sink.received_raw_hashes == expected_hashes),
        turn_count=len(sink.sent_windows),
        expected_turns=len(speech_intervals),
        max_onset_clip_ms=round(max(onset_clips_ms) if onset_clips_ms else 0.0, 1),
        mean_end_lag_ms=round(statistics.mean(end_lags_ms) if end_lags_ms else 0.0, 1),
        false_starts=false_starts,
        denoise_p50_ms=float(snap["denoise_ms_p50"]),
        fail_open_frames=int(snap["fail_open_frames"]),
    )


def _current_rss_bytes() -> int:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def _run_concurrency_load_test(stream_counts: tuple[int, ...] = (12, 24, 40)) -> None:
    print("\n=== Concurrent Shared-Session DPDFNet Load Test ===")
    sample_audio = _synth_fan_and_horn(4 * SR, seed=11)
    pcm_chunks = [
        (np.clip(sample_audio[i : i + CHUNK_SAMPLES], -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        for i in range(0, len(sample_audio) - CHUNK_SAMPLES + 1, CHUNK_SAMPLES)
    ]
    # Warm shared ONNX session once.
    warm = DPDFNetDenoiser()
    warm.process(pcm_chunks[0])
    rss_base = _current_rss_bytes()

    for n_streams in stream_counts:
        denoisers = [DPDFNetDenoiser() for _ in range(n_streams)]
        latencies_ms: list[float] = []
        lat_lock = threading.Lock()
        barrier = threading.Barrier(n_streams)
        t_wall_start = 0.0

        def _worker(d: DPDFNetDenoiser) -> None:
            local_lat: list[float] = []
            barrier.wait()
            for chunk in pcm_chunks:
                t0 = time.perf_counter()
                d.process(chunk)
                local_lat.append((time.perf_counter() - t0) * 1000.0)
            with lat_lock:
                latencies_ms.extend(local_lat)

        threads = [threading.Thread(target=_worker, args=(d,)) for d in denoisers]
        t_wall_start = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wall_secs = time.perf_counter() - t_wall_start
        rss_delta_mb = (_current_rss_bytes() - rss_base) / (1024.0 * 1024.0)
        latencies_ms.sort()
        p50 = latencies_ms[len(latencies_ms) // 2]
        p99 = latencies_ms[int(len(latencies_ms) * 0.99)]
        total_audio_secs = n_streams * (len(pcm_chunks) * 0.02)
        realtime_ratio = wall_secs / 4.0
        print(
            f"streams={n_streams:2d} | wall={wall_secs:.2f}s for 4.0s audio "
            f"(rt_factor={realtime_ratio:.2f}x) | chunk p50={p50:.2f}ms p99={p99:.2f}ms "
            f"| +RSS={rss_delta_mb:.2f} MiB ({total_audio_secs:.0f} stream-sec)"
        )


async def _main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--load-test", action="store_true", help="Run 12/24/40-stream CPU load test")
    parser.add_argument(
        "--speech-wav",
        type=Path,
        default=None,
        help="Optional local WAV file for clean speech (or set SPLIT_LANE_SPEECH_WAV)",
    )
    args = parser.parse_args()

    env_wav = os.getenv("SPLIT_LANE_SPEECH_WAV")
    speech_path = args.speech_wav or (Path(env_wav) if env_wav else None)
    speech_burst = _load_wav_or_synth(
        speech_path if (speech_path is not None and speech_path.is_file()) else None,
        5.0,
        145.0,
    )
    total_len = 36 * SR
    clean = np.zeros(total_len, dtype=np.float32)
    intervals = [(4.0, 9.0), (15.0, 20.0), (26.0, 31.0)]
    for s_start, _ in intervals:
        idx = int(s_start * SR)
        clean[idx : idx + len(speech_burst)] = speech_burst

    fan_horn = _synth_fan_and_horn(total_len, seed=3)
    cafe = _load_cafe_noise(total_len)
    combined_noise = fan_horn + _scale_rms(cafe, 0.05)

    scenarios: list[tuple[str, np.ndarray, list[tuple[float, float]]]] = [
        ("noise_only_fan_horn_cafe", combined_noise, []),
        ("speech_plus_noise_10db", _mix_at_snr(clean, combined_noise, 10.0), intervals),
        ("speech_plus_noise_5db", _mix_at_snr(clean, combined_noise, 5.0), intervals),
        ("speech_plus_noise_0db", _mix_at_snr(clean, combined_noise, 0.0), intervals),
    ]

    print(
        f"{'Scenario':26s} | {'Mode':15s} | {'SHA256':6s} | {'Turns':7s} | "
        f"{'False':5s} | {'Clip(ms)':8s} | {'EndLag':7s} | {'p50(ms)':7s} | {'FailOpen':8s}"
    )
    print("-" * 113)
    for name, wav, gt in scenarios:
        for split_lane in (False, True):
            res = await _run_scenario(name, wav, gt, split_lane=split_lane)
            print(
                f"{res.scenario:26s} | {res.mode:15s} | {str(res.raw_sha256_exact):6s} | "
                f"{res.turn_count:2d}/{res.expected_turns:<4d} | {res.false_starts:5d} | "
                f"{res.max_onset_clip_ms:8.1f} | {res.mean_end_lag_ms:7.1f} | "
                f"{res.denoise_p50_ms:7.2f} | {res.fail_open_frames:8d}"
            )
            assert res.raw_sha256_exact, f"Lane B mutated audio in {res.scenario}/{res.mode}!"
            assert res.fail_open_frames <= 5, (
                f"Excessive fail-open frames ({res.fail_open_frames}) in {res.scenario}!"
            )

    if args.load_test:
        _run_concurrency_load_test()


if __name__ == "__main__":
    asyncio.run(_main())

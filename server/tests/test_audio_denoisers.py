"""Unit tests for server/audio_denoisers.py."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest import mock

import numpy as np
from pipecat.frames.frames import FilterEnableFrame

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import audio_denoisers
from audio_denoisers import (
    ControlLane,
    DPDFNET_CAUSAL_DELAY_MS,
    DPDFNetDenoiser,
    DenoiserCapability,
    PassthroughDenoiser,
    SplitLaneAdmissionLimiter,
    build_control_lane,
    describe_denoisers,
    normalize_denoiser,
    normalize_noise_lane,
    resolve_denoiser,
)


def _sine_pcm16(seconds: float = 0.2, freq_hz: float = 440.0, sr: int = 16000) -> bytes:
    n = int(round(seconds * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    wave = 0.25 * np.sin(2.0 * np.pi * freq_hz * t)
    return (wave * 32767.0).astype("<i2").tobytes()


class _SlowOrFailingDenoiser:
    """Deterministic fake denoiser for watchdog, busy-skip, and breaker tests."""

    def __init__(self, *, sleep_secs: float = 0.0, fail: bool = False) -> None:
        self.sleep_secs = sleep_secs
        self.fail = fail
        self.calls = 0
        self.resets = 0
        self.closed = False
        self.closed_during_process = False
        self._in_process = False

    @property
    def name(self) -> str:
        return "fake"

    @property
    def delay_ms(self) -> float:
        return 10.0

    def process(self, pcm16: bytes, sample_rate: int = 16000) -> bytes:
        del sample_rate
        self.calls += 1
        self._in_process = True
        try:
            if self.sleep_secs > 0:
                time.sleep(self.sleep_secs)
            if self.fail:
                raise RuntimeError("boom")
            return bytes(b ^ 0x01 for b in pcm16)
        finally:
            self._in_process = False

    def reset(self) -> None:
        self.resets += 1

    def close(self) -> None:
        if self._in_process:
            self.closed_during_process = True
        self.closed = True


class AudioDenoisersTest(unittest.TestCase):
    def test_normalization_helpers(self) -> None:
        self.assertEqual("off", normalize_noise_lane(None))
        self.assertEqual("off", normalize_noise_lane("invalid"))
        self.assertEqual("split", normalize_noise_lane(" SPLIT "))
        self.assertEqual("inline", normalize_noise_lane("inline"))

        self.assertEqual("auto", normalize_denoiser(None))
        self.assertEqual("auto", normalize_denoiser("bogus"))
        self.assertEqual("dpdfnet", normalize_denoiser(" DPDFNET "))
        self.assertEqual("krisp", normalize_denoiser("krisp"))
        self.assertEqual("aic", normalize_denoiser("aic"))
        self.assertEqual("none", normalize_denoiser("none"))

    def test_dpdfnet_warmup_reset_and_shared_session_thread_safety(self) -> None:
        pcm = _sine_pcm16(seconds=0.4)
        chunk_bytes = 512 * 2  # Browser 512-sample chunks @ 16 kHz

        # Partial chunk (< 320 samples) buffers cleanly and returns empty bytes.
        warmup = DPDFNetDenoiser()
        self.assertEqual(b"", warmup.process(pcm[: 100 * 2]))
        self.assertEqual(DPDFNET_CAUSAL_DELAY_MS, warmup.delay_ms)
        self.assertEqual(153024, warmup.state_bytes)

        # Reset produces bit-identical output on repeated pass.
        warmup.reset()
        pass1 = b"".join(
            warmup.process(pcm[i : i + chunk_bytes])
            for i in range(0, len(pcm), chunk_bytes)
        )
        warmup.reset()
        pass2 = b"".join(
            warmup.process(pcm[i : i + chunk_bytes])
            for i in range(0, len(pcm), chunk_bytes)
        )
        self.assertGreater(len(pass1), 0)
        self.assertEqual(pass1, pass2)

        # 8 concurrent streams share ONE InferenceSession with zero cross-talk.
        denoisers = [DPDFNetDenoiser() for _ in range(8)]
        self.assertEqual(1, len({d.shared_session_id for d in denoisers}))
        outputs: list[bytes] = [b""] * 8

        def _worker(idx: int) -> None:
            d = denoisers[idx]
            outputs[idx] = b"".join(
                d.process(pcm[i : i + chunk_bytes])
                for i in range(0, len(pcm), chunk_bytes)
            )

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        for out in outputs:
            self.assertEqual(pass1, out)

    def test_dpdfnet_rejects_non_16khz(self) -> None:
        denoiser = DPDFNetDenoiser()
        with self.assertRaisesRegex(ValueError, "16000 Hz"):
            denoiser.process(_sine_pcm16(0.04), sample_rate=24000)

    def test_resolve_denoiser_auto_and_licensed_fallbacks(self) -> None:
        backend, cap = resolve_denoiser("auto")
        self.assertEqual("dpdfnet", backend.name)
        self.assertTrue(cap.active)
        self.assertIsNone(cap.fallback_from)

        backend_krisp, cap_krisp = resolve_denoiser("krisp")
        self.assertEqual("dpdfnet", backend_krisp.name)
        self.assertEqual("krisp", cap_krisp.fallback_from)
        self.assertIn("krisp", cap_krisp.reason)

        backend_aic, cap_aic = resolve_denoiser("aic")
        self.assertEqual("dpdfnet", backend_aic.name)
        self.assertEqual("aic", cap_aic.fallback_from)
        self.assertIn("aic", cap_aic.reason)

        backend_none, cap_none = resolve_denoiser("none")
        self.assertIsInstance(backend_none, PassthroughDenoiser)
        self.assertEqual("none", cap_none.name)

    def test_resolve_denoiser_fails_open_when_model_missing(self) -> None:
        with mock.patch.object(audio_denoisers, "resolve_dpdfnet_model_path", return_value=None):
            backend, cap = resolve_denoiser("dpdfnet")
        self.assertIsInstance(backend, PassthroughDenoiser)
        self.assertFalse(cap.active)
        self.assertEqual("dpdfnet", cap.fallback_from)

    def test_control_lane_watchdog_busy_skip_and_breaker_reset(self) -> None:
        async def _scenario() -> None:
            fake = _SlowOrFailingDenoiser(sleep_secs=0.05)
            cap = DenoiserCapability("fake", True, "active", delay_ms=10.0, requested="fake")
            limiter = SplitLaneAdmissionLimiter(max_sessions=4)
            lane = ControlLane(
                fake,
                cap,
                noise_lane="split",
                session_id="s-slow",
                watchdog_secs=0.012,
                breaker_threshold=3,
                breaker_cooldown_secs=0.08,
                limiter=limiter,
            )
            try:
                raw = _sine_pcm16(0.02)
                t0 = time.monotonic()
                out1 = await lane.process(raw)
                dt1 = (time.monotonic() - t0) * 1000.0
                self.assertEqual(raw, out1)
                self.assertLess(dt1, 35.0)

                # Immediate micro-burst frame right after timeout busy-skips (< 10 ms)
                # without falsely piling a second breaker strike onto a single brief spike.
                t1 = time.monotonic()
                out2 = await lane.process(raw)
                dt2 = (time.monotonic() - t1) * 1000.0
                self.assertEqual(raw, out2)
                self.assertLess(dt2, 10.0)
                self.assertFalse(lane.breaker_tripped)

                # Once the in-flight call stays wedged past 2x watchdog (>= 24 ms),
                # subsequent busy-skips count as breaker strikes and trip the breaker.
                await asyncio.sleep(0.016)
                self.assertEqual(raw, await lane.process(raw))  # strike 2
                self.assertEqual(raw, await lane.process(raw))  # strike 3 -> trips
                self.assertTrue(lane.breaker_tripped)
                self.assertTrue(lane.breaker_open)

                fake.sleep_secs = 0.0
                await asyncio.sleep(0.11)
                self.assertFalse(lane.breaker_open)
                out4 = await lane.process(raw)
                self.assertNotEqual(raw, out4)
                self.assertGreaterEqual(fake.resets, 1)

                snap = lane.snapshot()
                self.assertEqual(1, snap["timeout_frames"])
                self.assertGreaterEqual(snap["busy_skip_frames"], 2)
                self.assertEqual(1, snap["breaker_trips"])
                self.assertGreaterEqual(snap["frames_processed"], 1)
            finally:
                lane.close()

            await asyncio.sleep(0.03)
            self.assertEqual(0, limiter.active_count)
            self.assertTrue(fake.closed)
            self.assertFalse(fake.closed_during_process)

        asyncio.run(_scenario())

    def test_control_lane_close_does_not_race_with_inflight_process(self) -> None:
        async def _scenario() -> None:
            # 1) Fake denoiser detects concurrent close() during process().
            fake = _SlowOrFailingDenoiser(sleep_secs=0.05)
            cap = DenoiserCapability("fake", True, "active", delay_ms=10.0, requested="fake")
            limiter = SplitLaneAdmissionLimiter(max_sessions=4)
            lane = ControlLane(
                fake,
                cap,
                noise_lane="split",
                session_id="s-race",
                watchdog_secs=0.012,
                limiter=limiter,
            )
            raw = _sine_pcm16(0.02)
            # Timeout leaves fake.process() running on the single worker thread.
            await lane.process(raw)
            lane.close()
            await asyncio.sleep(0.08)
            self.assertTrue(fake.closed)
            self.assertFalse(fake.closed_during_process)

            # 2) Real DPDFNetDenoiser suffers zero ValueError when close() hits mid-inference.
            errors: list[Exception] = []
            dpdf_lane = build_control_lane(
                noise_lane="split", denoiser="dpdfnet", session_id="s-dpdf-race", limiter=limiter
            )
            self.assertIsNotNone(dpdf_lane)
            big_chunk = _sine_pcm16(0.4)
            fut = dpdf_lane._executor.submit(dpdf_lane._denoiser.process, big_chunk, 16000)
            dpdf_lane.close()
            try:
                fut.result(timeout=2.0)
            except Exception as exc:
                errors.append(exc)
            self.assertEqual([], errors)

        asyncio.run(_scenario())

    def test_control_lane_exception_breaker_and_reset(self) -> None:
        async def _scenario() -> None:
            fake = _SlowOrFailingDenoiser(fail=True)
            cap = DenoiserCapability("fake", True, "active", delay_ms=10.0, requested="fake")
            limiter = SplitLaneAdmissionLimiter(max_sessions=2)
            lane = ControlLane(
                fake,
                cap,
                session_id="s-err",
                breaker_threshold=3,
                breaker_cooldown_secs=10.0,
                limiter=limiter,
            )
            try:
                raw = _sine_pcm16(0.02)
                for _ in range(3):
                    self.assertEqual(raw, await lane.process(raw))
                self.assertTrue(lane.breaker_tripped)
                self.assertTrue(lane.breaker_open)
                await asyncio.sleep(0.02)
                self.assertGreaterEqual(fake.resets, 1)
                snap = lane.snapshot()
                self.assertEqual(3, snap["error_frames"])
            finally:
                lane.close()

        asyncio.run(_scenario())

    def test_admission_cap_unique_tokens_prevent_duplicate_and_unscoped_bypass(self) -> None:
        async def _scenario() -> None:
            limiter = SplitLaneAdmissionLimiter(max_sessions=1)
            # Duplicate session_id (e.g. "__unscoped__") MUST NOT share one admission slot.
            lane1 = build_control_lane(
                noise_lane="split", denoiser="dpdfnet", session_id="__unscoped__", limiter=limiter
            )
            lane2 = build_control_lane(
                noise_lane="split", denoiser="dpdfnet", session_id="__unscoped__", limiter=limiter
            )
            self.assertIsNotNone(lane1)
            self.assertIsNotNone(lane2)
            try:
                self.assertTrue(lane1.is_active)
                self.assertFalse(lane1.overcap)
                self.assertFalse(lane2.is_active)
                self.assertTrue(lane2.overcap)
                self.assertEqual("none", lane2.active_backend)
                self.assertEqual(1, limiter.overcap_count)

                raw = _sine_pcm16(0.04)
                self.assertEqual(raw, await lane2.process(raw))
                self.assertTrue(lane2.snapshot()["split_lane_overcap"])

                # Closing the rejected lane must never release lane1's slot.
                lane2.close()
                self.assertEqual(1, limiter.active_count)
            finally:
                lane1.close()
                lane1.close()  # Idempotent close
                lane2.close()

            self.assertEqual(0, limiter.active_count)

            # Slot is now reusable.
            lane3 = build_control_lane(
                noise_lane="split", denoiser="dpdfnet", session_id="s3", limiter=limiter
            )
            self.assertIsNotNone(lane3)
            try:
                self.assertTrue(lane3.is_active)
                self.assertFalse(lane3.overcap)
            finally:
                lane3.close()

        asyncio.run(_scenario())

    def test_inline_audio_filter_adapter_emits_live_telemetry(self) -> None:
        async def _scenario() -> None:
            limiter = SplitLaneAdmissionLimiter(max_sessions=2)
            emitted: list[dict] = []

            async def _on_telemetry(snap: dict) -> None:
                emitted.append(snap)

            lane = build_control_lane(
                noise_lane="inline",
                denoiser="dpdfnet",
                session_id="s-inline",
                limiter=limiter,
                on_telemetry=_on_telemetry,
                telemetry_interval_secs=0.25,
            )
            self.assertIsNotNone(lane)
            flt = lane.as_audio_filter()
            await flt.start(16000)
            raw = _sine_pcm16(0.04)
            filtered = await flt.filter(raw)
            self.assertGreater(len(filtered), 0)
            self.assertNotEqual(raw, filtered)
            await asyncio.sleep(0.02)
            self.assertGreaterEqual(len(emitted), 1)
            self.assertEqual("inline", emitted[-1]["noise_lane"])
            self.assertEqual("dpdfnet", emitted[-1]["denoiser"])
            self.assertGreaterEqual(emitted[-1]["frames_processed"], 1)
            self.assertIn("preroll_ms", emitted[-1])
            self.assertIn("raw_only_starts", emitted[-1])

            await flt.process_frame(FilterEnableFrame(enable=False))
            self.assertEqual(raw, await flt.filter(raw))

            await flt.stop()
            self.assertEqual(0, limiter.active_count)

        asyncio.run(_scenario())

    def test_describe_denoisers_env_max_sessions_and_sanitized_paths(self) -> None:
        with mock.patch.dict(os.environ, {"SPLIT_LANE_MAX_SESSIONS": "18"}):
            info = describe_denoisers()
        self.assertEqual(18, info["max_sessions"])
        self.assertTrue(info["backends"]["dpdfnet"]["active"])
        self.assertTrue(info["backends"]["dpdfnet"]["model_present"])
        self.assertEqual("dpdfnet_baseline.onnx", info["backends"]["dpdfnet"]["model_filename"])
        self.assertNotIn("model_path", info["backends"]["dpdfnet"])
        self.assertEqual(["krisp", "aic", "dpdfnet", "none"], info["auto_order"])


if __name__ == "__main__":
    unittest.main()

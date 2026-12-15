"""Unit tests for Split-Lane VAD analyzer, agent_live wiring, TurnTracker, and /connect."""

from __future__ import annotations

import ast
import asyncio
import hashlib
from pathlib import Path
import sys
import time
import unittest

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from loguru import logger
import numpy as np
from pipecat.audio.vad.vad_analyzer import VADParams, VADState
from pipecat.frames.frames import (
    EndFrame,
    ErrorFrame,
    Frame,
    InputAudioRawFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import agent_live
from audio_denoisers import (
    ControlLane,
    DenoiserCapability,
    SplitLaneAdmissionLimiter,
    build_control_lane,
    get_admission_limiter,
)
import diagnostic_buffer
from processors.split_lane_vad import (
    ControlLaneVADAnalyzer,
    _ShadowRawComparator,
    control_lane_preroll_secs,
)
import server
from turn_telemetry import TurnTracker


class _CaptureSink(FrameProcessor):
    """Downstream test sink capturing every frame and any ErrorFrame."""

    def __init__(self) -> None:
        super().__init__()
        self.audio_frames: list[InputAudioRawFrame] = []
        self.error_frames: list[ErrorFrame] = []
        self.all_frames: list[Frame] = []
        self.audio_timestamps: list[float] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        self.all_frames.append(frame)
        if isinstance(frame, ErrorFrame):
            self.error_frames.append(frame)
        if isinstance(frame, InputAudioRawFrame):
            self.audio_frames.append(frame)
            self.audio_timestamps.append(time.monotonic())
        await self.push_frame(frame, direction)


class _BufferingFakeDenoiser:
    """Returns empty bytes on the first call, then raw bytes."""

    def __init__(self, *, sleep_secs: float = 0.0) -> None:
        self.calls = 0
        self.sleep_secs = sleep_secs

    @property
    def name(self) -> str:
        return "buffering-fake"

    @property
    def delay_ms(self) -> float:
        return 50.0

    def process(self, pcm16: bytes, sample_rate: int = 16000) -> bytes:
        del sample_rate
        self.calls += 1
        if self.sleep_secs > 0:
            time.sleep(self.sleep_secs)
        if self.calls == 1:
            return b""
        return pcm16

    def reset(self) -> None:
        pass

    def close(self) -> None:
        pass


def _noisy_speech_chunks(
    num_chunks: int = 40, chunk_samples: int = 512, sr: int = 16000
) -> list[bytes]:
    rng = np.random.default_rng(42)
    chunks: list[bytes] = []
    for idx in range(num_chunks):
        t = (idx * chunk_samples + np.arange(chunk_samples, dtype=np.float32)) / float(sr)
        fan = 0.12 * rng.standard_normal(chunk_samples).astype(np.float32)
        tone = 0.25 * np.sin(2.0 * np.pi * 220.0 * t) if 8 <= idx <= 28 else 0.0
        pcm = np.clip(fan + tone, -1.0, 1.0)
        chunks.append((pcm * 32767.0).astype("<i2").tobytes())
    return chunks


class SplitLaneVadTest(unittest.TestCase):
    def setUp(self) -> None:
        srv = sys.modules.get("server")
        if srv is not None and hasattr(srv, "_CONNECT_LIMITER"):
            srv._CONNECT_LIMITER.clear()
        sa = sys.modules.get("session_access")
        if sa is not None and hasattr(sa, "_sessions"):
            sa._sessions.clear()

    def test_control_lane_preroll_formula(self) -> None:
        self.assertEqual(0.5, control_lane_preroll_secs(0.2, 0.0))
        self.assertEqual(0.52, control_lane_preroll_secs(0.2, 20.0))
        self.assertEqual(0.55, control_lane_preroll_secs(0.2, 50.0))
        self.assertEqual(0.65, control_lane_preroll_secs(0.3, 50.0))

    def test_lane_b_byte_identical_shadow_setup_usable_and_cleanup(self) -> None:
        async def _scenario() -> None:
            error_logs: list[str] = []
            sink_id = logger.add(
                lambda msg: error_logs.append(str(msg)),
                level="ERROR",
            )
            limiter = SplitLaneAdmissionLimiter(max_sessions=2)
            lane = build_control_lane(
                noise_lane="split",
                denoiser="dpdfnet",
                session_id="s-sha",
                limiter=limiter,
                watchdog_secs=0.25,
            )
            self.assertIsNotNone(lane)
            emitted: list[dict] = []
            analyzer = ControlLaneVADAnalyzer(
                lane,
                params=VADParams(start_secs=0.2, stop_secs=0.4),
                shadow_raw_vad=True,
                on_telemetry=lambda snap: emitted.append(snap),
                telemetry_interval_secs=0.25,
            )
            proc = VADProcessor(vad_analyzer=analyzer)
            sink = _CaptureSink()
            task = PipelineTask(
                Pipeline([proc, sink]),
                params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=24000),
            )

            # Use 512-sample chunks matching browser AudioWorklet framing.
            chunks = _noisy_speech_chunks(num_chunks=30, chunk_samples=512)
            input_hashes = [hashlib.sha256(c).hexdigest() for c in chunks]

            try:
                async def _feed() -> None:
                    for chunk in chunks:
                        await task.queue_frame(
                            InputAudioRawFrame(audio=chunk, sample_rate=16000, num_channels=1)
                        )
                    await task.queue_frame(EndFrame())

                await asyncio.gather(
                    PipelineRunner(handle_sigint=False).run(task),
                    _feed(),
                )

                # Must never trip VADProcessor setup ZeroDivisionError or log per-frame Silero errors.
                self.assertTrue(proc.is_usable)
                self.assertEqual([], sink.error_frames)
                self.assertEqual([], error_logs)
                self.assertIsNotNone(analyzer._shadow_analyzer)
                self.assertEqual(16000, analyzer._shadow_analyzer.sample_rate)

                output_hashes = [hashlib.sha256(f.audio).hexdigest() for f in sink.audio_frames]
                self.assertEqual(input_hashes, output_hashes)

                snap = analyzer.telemetry_snapshot()
                self.assertEqual("split", snap["noise_lane"])
                self.assertEqual("dpdfnet", snap["denoiser"])
                self.assertEqual(550.0, snap["preroll_ms"])
                self.assertGreaterEqual(snap["frames_processed"], 30)
                self.assertGreater(snap["rms_drop_db"], 0.0)
                self.assertGreaterEqual(len(emitted), 1)
            finally:
                logger.remove(sink_id)
                await analyzer.cleanup()
                # Double-close must be idempotent and never emit a second poisoned snapshot.
                count_after_first = len(emitted)
                analyzer.close()
                self.assertEqual(count_after_first, len(emitted))

            self.assertEqual(0, limiter.active_count)
            self.assertTrue(analyzer._executor._shutdown)
            self.assertTrue(analyzer._shadow_analyzer._executor._shutdown)

        asyncio.run(_scenario())

    def test_inactive_or_overcap_lane_skips_shadow_silero_allocation(self) -> None:
        limiter = SplitLaneAdmissionLimiter(max_sessions=0)
        lane_overcap = build_control_lane(
            noise_lane="split", denoiser="dpdfnet", session_id="s-overcap", limiter=limiter
        )
        self.assertIsNotNone(lane_overcap)
        analyzer_overcap = ControlLaneVADAnalyzer(lane_overcap, shadow_raw_vad=True)
        try:
            self.assertIsNone(analyzer_overcap._shadow_analyzer)
            self.assertFalse(analyzer_overcap.telemetry_snapshot()["shadow_raw_vad"])
        finally:
            asyncio.run(analyzer_overcap.cleanup())

        lane_none = build_control_lane(
            noise_lane="split", denoiser="none", session_id="s-none", limiter=limiter
        )
        self.assertIsNotNone(lane_none)
        analyzer_none = ControlLaneVADAnalyzer(lane_none, shadow_raw_vad=True)
        try:
            self.assertIsNone(analyzer_none._shadow_analyzer)
        finally:
            asyncio.run(analyzer_none.cleanup())

    def test_shadow_comparator_handles_stopping_flutter_and_stream_clock(self) -> None:
        # 1) Mid-utterance SPEAKING -> STOPPING -> SPEAKING flutter must not fabricate starts.
        comp = _ShadowRawComparator(match_window_secs=0.5)
        comp.observe(VADState.SPEAKING, VADState.QUIET, chunk_secs=0.02)
        comp.observe(VADState.STOPPING, VADState.QUIET, chunk_secs=0.02)
        comp.observe(VADState.SPEAKING, VADState.SPEAKING, chunk_secs=0.04)
        comp.observe(VADState.STOPPING, VADState.SPEAKING, chunk_secs=0.02)
        comp.observe(VADState.SPEAKING, VADState.SPEAKING, chunk_secs=0.02)
        comp.observe(VADState.QUIET, VADState.QUIET, chunk_secs=0.02)
        comp.flush()
        self.assertEqual(0, comp.raw_only_starts)
        self.assertEqual(0, comp.control_only_starts)

        # 2) Unrelated raw-only start and control-only start 3.0 s apart in audio time stay distinct
        # even when called immediately in a tight loop (faster than real time).
        comp2 = _ShadowRawComparator(match_window_secs=0.5)
        comp2.observe(VADState.SPEAKING, VADState.QUIET, chunk_secs=0.02)
        comp2.observe(VADState.QUIET, VADState.QUIET, chunk_secs=0.02)
        for _ in range(150):  # 3.0 s of stream silence
            comp2.observe(VADState.QUIET, VADState.QUIET, chunk_secs=0.02)
        comp2.observe(VADState.QUIET, VADState.SPEAKING, chunk_secs=0.02)
        comp2.observe(VADState.QUIET, VADState.QUIET, chunk_secs=0.02)
        comp2.flush()
        self.assertEqual(1, comp2.raw_only_starts)
        self.assertEqual(1, comp2.control_only_starts)

    def test_empty_warmup_chunk_and_hung_denoiser_do_not_stall_lane_b(self) -> None:
        async def _scenario() -> None:
            fake = _BufferingFakeDenoiser(sleep_secs=0.05)
            cap = DenoiserCapability("buffering-fake", True, "active", delay_ms=50.0)
            limiter = SplitLaneAdmissionLimiter(max_sessions=2)
            lane = ControlLane(
                fake,
                cap,
                noise_lane="split",
                session_id="s-stall",
                watchdog_secs=0.012,
                breaker_threshold=3,
                breaker_cooldown_secs=10.0,
                limiter=limiter,
            )
            analyzer = ControlLaneVADAnalyzer(lane, params=VADParams(stop_secs=0.4))
            proc = VADProcessor(vad_analyzer=analyzer)
            sink = _CaptureSink()
            task = PipelineTask(
                Pipeline([proc, sink]),
                params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=24000),
            )

            chunks = _noisy_speech_chunks(num_chunks=6, chunk_samples=512)
            try:
                fast_fake = _BufferingFakeDenoiser(sleep_secs=0.0)
                fast_lane = ControlLane(fast_fake, cap, session_id="s-buf", limiter=limiter)
                fast_analyzer = ControlLaneVADAnalyzer(fast_lane)
                fast_analyzer.set_sample_rate(16000)
                try:
                    self.assertEqual(VADState.QUIET, await fast_analyzer.analyze_audio(chunks[0]))
                finally:
                    await fast_analyzer.cleanup()

                t_start = time.monotonic()

                async def _feed() -> None:
                    for chunk in chunks:
                        await task.queue_frame(
                            InputAudioRawFrame(audio=chunk, sample_rate=16000, num_channels=1)
                        )
                        await asyncio.sleep(0.015)
                    await task.queue_frame(EndFrame())

                await asyncio.gather(
                    PipelineRunner(handle_sigint=False).run(task),
                    _feed(),
                )
                total_elapsed_ms = (time.monotonic() - t_start) * 1000.0

                self.assertEqual(len(chunks), len(sink.audio_frames))
                self.assertLess(total_elapsed_ms, 220.0)
                self.assertTrue(lane.breaker_tripped)
            finally:
                await analyzer.cleanup()

        asyncio.run(_scenario())

    def test_rtvi_noise_lane_status_reaches_websocket_client(self) -> None:
        """Verify agent_live.broadcast_noise_lane_status serializes onto the WebSocket."""
        mini_app = FastAPI()

        @mini_app.websocket("/ws-test")
        async def _ws_test(websocket: WebSocket) -> None:
            await websocket.accept()
            transport = FastAPIWebsocketTransport(
                websocket,
                params=FastAPIWebsocketParams(
                    audio_in_enabled=False,
                    audio_out_enabled=False,
                    add_wav_header=False,
                    serializer=agent_live.CustomProtobufSerializer(),
                ),
            )
            task = PipelineTask(
                Pipeline([transport.input(), transport.output()]),
                params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=24000),
            )

            @transport.event_handler("on_client_connected")
            async def _on_connected(_transport, _client) -> None:
                await agent_live.broadcast_noise_lane_status(
                    transport,
                    {
                        "noise_lane": "split",
                        "denoiser": "dpdfnet",
                        "active": True,
                    },
                )
                await asyncio.sleep(0.05)
                await task.queue_frame(EndFrame())

            @transport.event_handler("on_client_disconnected")
            async def _on_disconnected(_transport, _client) -> None:
                await task.cancel()

            await PipelineRunner(handle_sigint=False).run(task)

        client = TestClient(mini_app)
        received_payloads: list[bytes] = []
        with client.websocket_connect("/ws-test") as ws:
            for _ in range(8):
                chunk = ws.receive_bytes()
                received_payloads.append(chunk)
                if b"noise_lane_status" in chunk:
                    break

        joined = b"".join(received_payloads)
        self.assertIn(b"noise_lane_status", joined)
        self.assertIn(b"dpdfnet", joined)

    def test_agent_live_vad_mode_coupling_and_static_wiring(self) -> None:
        self.assertEqual(
            ("silero", True, True),
            agent_live.resolve_live_vad_mode(vad=False, vad_mode="gemini", noise_lane="split"),
        )
        self.assertEqual(
            ("both", True, False),
            agent_live.resolve_live_vad_mode(vad=True, vad_mode="both", noise_lane="off"),
        )
        self.assertEqual(
            ("both", True, False),
            agent_live.resolve_live_vad_mode(vad=True, vad_mode="both", noise_lane="inline"),
        )

        gemini_vad = agent_live.build_gemini_live_vad_params(
            vad=False, vad_mode="gemini", noise_lane="split"
        )
        self.assertIsNotNone(gemini_vad)
        self.assertTrue(gemini_vad.disabled)

        limiter = SplitLaneAdmissionLimiter(max_sessions=2)
        lane = build_control_lane(
            noise_lane="split", denoiser="dpdfnet", session_id="s-wire", limiter=limiter
        )
        self.assertIsNotNone(lane)
        try:
            analyzer = agent_live.build_live_vad_analyzer(
                vad=False, vad_mode="gemini", noise_lane="split", control_lane=lane
            )
            self.assertIsInstance(analyzer, ControlLaneVADAnalyzer)
            asyncio.run(analyzer.cleanup())
        finally:
            lane.close()

        source = (SERVER_DIR / "agent_live.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        ws_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "FastAPIWebsocketParams"
        ]
        self.assertGreaterEqual(len(ws_calls), 1)
        for call in ws_calls:
            kw_names = {kw.arg for kw in call.keywords}
            self.assertNotIn("audio_filter", kw_names)
            self.assertIn("audio_in_filter", kw_names)

        self.assertIn("user_audio_preroll_secs", source)
        self.assertIn("pre_roll_secs=", source)
        self.assertIn("OutputTransportMessageUrgentFrame", source)

    def test_turn_tracker_preserves_denoiser_metrics_on_disconnect(self) -> None:
        sid = "test-split-lane-turn-telemetry"
        diagnostic_buffer.clear_diagnostic_logs(session_id=sid)
        limiter = SplitLaneAdmissionLimiter(max_sessions=2)
        lane = build_control_lane(
            noise_lane="split", denoiser="dpdfnet", session_id=sid, limiter=limiter
        )
        self.assertIsNotNone(lane)
        analyzer = ControlLaneVADAnalyzer(lane, params=VADParams(start_secs=0.2, stop_secs=0.4))
        tracker = TurnTracker(
            sid,
            "gemini-live",
            vad_stop_padding_ms=400,
            turn_details_provider=lambda: {
                k: analyzer.telemetry_snapshot()[k]
                for k in (
                    "noise_lane",
                    "denoiser",
                    "denoise_ms_p50",
                    "fail_open_frames",
                    "breaker_tripped",
                    "split_lane_overcap",
                    "preroll_ms",
                    "raw_only_starts",
                    "control_only_starts",
                )
            },
        )
        try:
            tracker.start()
            tracker.stop(vad=True, now=10.0)
            # Closing turn_tracker before analyzer preserves real backend & pre-roll.
            tracker.close()
        finally:
            asyncio.run(analyzer.cleanup())

        turn_records = [
            r
            for r in diagnostic_buffer.TURN_LATENCY_RECORDS
            if r.get("session_id") == sid and r.get("stage") == "turn" and r.get("status") == "abandoned"
        ]
        self.assertGreaterEqual(len(turn_records), 1)
        rec = turn_records[-1]
        self.assertEqual("split", rec["noise_lane"])
        self.assertEqual("dpdfnet", rec["denoiser"])
        self.assertEqual(550.0, rec["preroll_ms"])

    def test_rejected_ws_handshake_cannot_evict_live_admission_slot(self) -> None:
        limiter = get_admission_limiter()
        limiter.reset_for_tests(max_sessions=1)
        victim_sid = "victim-session-123"
        victim_lane = build_control_lane(
            noise_lane="split", denoiser="dpdfnet", session_id=victim_sid, limiter=limiter
        )
        self.assertIsNotNone(victim_lane)
        try:
            self.assertTrue(victim_lane.is_active)
            self.assertEqual(1, limiter.active_count)

            client = TestClient(server.app)
            with self.assertRaises(Exception):
                with client.websocket_connect(
                    f"/ws?bot_type=gemini-live&session_id={victim_sid}&connection_id=bogus-conn"
                ) as ws:
                    ws.receive_text()

            # Victim's admission slot MUST still be occupied!
            self.assertEqual(1, limiter.active_count)
            rival = build_control_lane(
                noise_lane="split", denoiser="dpdfnet", session_id="rival", limiter=limiter
            )
            self.assertIsNotNone(rival)
            try:
                self.assertTrue(rival.overcap)
                self.assertFalse(rival.is_active)
            finally:
                rival.close()
        finally:
            victim_lane.close()
            limiter.reset_for_tests(max_sessions=None)

    def test_server_connect_validation_and_denoisers_endpoint(self) -> None:
        client = TestClient(server.app)

        resp_diag = client.get("/api/audio/denoisers")
        self.assertEqual(200, resp_diag.status_code)
        body = resp_diag.json()
        self.assertTrue(body["backends"]["dpdfnet"]["active"])
        self.assertNotIn("model_path", body["backends"]["dpdfnet"])
        self.assertEqual("dpdfnet_baseline.onnx", body["backends"]["dpdfnet"]["model_filename"])

        resp_ok = client.post(
            "/connect?bot_type=gemini-live&model=gemini-3.8-live&noise_lane=split&denoiser=dpdfnet",
            json={},
        )
        self.assertEqual(200, resp_ok.status_code)
        ws_url = resp_ok.json()["ws_url"]
        self.assertIn("noise_lane=split", ws_url)
        self.assertIn("denoiser=dpdfnet", ws_url)

        # Empty/blank noise_lane is consistently normalized as omitted in both query and JSON body.
        import session_access as _sa
        _sa.discard(resp_ok.json()["session_id"])
        resp_empty_q = client.post("/connect?bot_type=gemini-live&noise_lane=%20%20", json={})
        self.assertEqual(200, resp_empty_q.status_code)
        _sa.discard(resp_empty_q.json()["session_id"])
        resp_empty_b = client.post("/connect?bot_type=gemini-live", json={"noise_lane": ""})
        self.assertEqual(200, resp_empty_b.status_code)
        _sa.discard(resp_empty_b.json()["session_id"])

        resp_bad_lane = client.post(
            "/connect?bot_type=gemini-live&noise_lane=bogus",
            json={},
        )
        self.assertEqual(400, resp_bad_lane.status_code)

        resp_bad_denoiser = client.post(
            "/connect?bot_type=gemini-live&noise_lane=split&denoiser=rnnoise",
            json={},
        )
        self.assertEqual(400, resp_bad_denoiser.status_code)

    def test_live_rms_stream_emits_batched_raw_and_clean_samples(self) -> None:
        """Split-Lane & Inline emit ~10 Hz RMS batches without duplicates, capped under backpressure."""
        async def _scenario() -> None:
            limiter = SplitLaneAdmissionLimiter(max_sessions=4)
            # 1. Split-Lane: pre-attached lane callback must be cleared (zero dupes) and emit ~10 Hz
            lane = build_control_lane(
                noise_lane="split",
                denoiser="dpdfnet",
                session_id="test-rms-stream",
                limiter=limiter,
                watchdog_secs=0.25,
            )
            self.assertIsNotNone(lane)
            lane_dupes: list[dict] = []
            lane.set_rms_callback(lambda payload: lane_dupes.append(payload))
            rms_batches: list[dict] = []
            now = [1.0]
            analyzer = ControlLaneVADAnalyzer(
                lane,
                params=VADParams(confidence=0.7, start_secs=0.2, stop_secs=0.4, min_volume=0.6),
                shadow_raw_vad=True,
                on_rms=lambda payload: rms_batches.append(payload),
                clock=lambda: now[0],
            )
            try:
                analyzer.set_sample_rate(16000)
                rng = np.random.default_rng(7)
                for _ in range(12):
                    now[0] += 0.032
                    noise = (rng.normal(0.0, 0.12, 512)).clip(-0.9, 0.9)
                    chunk = (noise * 32767.0).astype(np.int16).tobytes()
                    await analyzer.analyze_audio(chunk)
                # 12 * 32ms = 384ms at 90ms gate -> 4 emissions (~10.4 Hz), zero lane dupes.
                self.assertEqual(0, len(lane_dupes))
                self.assertGreaterEqual(len(rms_batches), 4)
                latest = rms_batches[-1]
                self.assertEqual("split", latest["noise_lane"])
                self.assertEqual("dpdfnet", latest["denoiser"])
                self.assertTrue(latest["active"])
                self.assertGreaterEqual(len(latest["samples"]), 1)
                raw_rms, clean_rms, raw_vad, clean_vad = latest["samples"][-1]
                self.assertGreater(raw_rms, 0.05)
                self.assertLess(clean_rms, raw_rms)
                self.assertIn(raw_vad, (0, 1))
                self.assertIn(clean_vad, (0, 1))
            finally:
                await analyzer.cleanup()

            # 2. Inline mode emits RMS directly from ControlLane + caps stuck async tasks at <=2
            inline_batches: list[dict] = []
            stuck_gate = asyncio.Event()

            async def _slow_cb(payload: dict) -> None:
                inline_batches.append(payload)
                await stuck_gate.wait()

            in_now = [1.0]
            in_lane = build_control_lane(
                noise_lane="inline",
                denoiser="dpdfnet",
                session_id="test-inline-rms",
                limiter=limiter,
                watchdog_secs=0.25,
            )
            self.assertIsNotNone(in_lane)
            in_lane._clock = lambda: in_now[0]
            in_lane.set_rms_callback(_slow_cb)
            try:
                audio_filter = in_lane.as_audio_filter()
                rng = np.random.default_rng(9)
                for _ in range(20):
                    in_now[0] += 0.032
                    chunk = ((rng.normal(0.0, 0.12, 512)).clip(-0.9, 0.9) * 32767.0).astype(np.int16).tobytes()
                    await audio_filter.filter(chunk)
                await asyncio.sleep(0)
                self.assertLessEqual(len(in_lane._rms_tasks), 2)
                self.assertGreaterEqual(len(inline_batches), 1)
                self.assertEqual("inline", inline_batches[0]["noise_lane"])
            finally:
                stuck_gate.set()
                in_lane.close()

        asyncio.run(_scenario())

    def test_rtvi_noise_lane_rms_reaches_websocket_client_and_cascade_connect(self) -> None:
        """Production broadcast_noise_lane_rms delivers over WS and Cascade /connect accepts noise_lane."""
        from audio_denoisers import broadcast_noise_lane_rms
        import agent
        from processors.audio_accumulator import AudioAccumulator

        # 1. Verify Cascade /connect accepts noise_lane=split + denoiser=auto and forwards into ws_url
        client_main = TestClient(server.app)
        resp_cascade = client_main.post(
            "/connect?bot_type=tts-llm-stt&noise_lane=split&denoiser=auto",
            json={},
        )
        self.assertEqual(200, resp_cascade.status_code)
        ws_url = resp_cascade.json()["ws_url"]
        self.assertIn("bot_type=tts-llm-stt", ws_url)
        self.assertIn("noise_lane=split", ws_url)
        self.assertIn("denoiser=auto", ws_url)

        # Verify Cascade run_agent signature & AudioAccumulator preroll_frames support
        import inspect
        sig = inspect.signature(agent.run_agent)
        self.assertIn("noise_lane", sig.parameters)
        self.assertIn("denoiser", sig.parameters)
        acc = AudioAccumulator(None, project_id="test-proj", preroll_frames=18)
        self.assertEqual(18, acc._preroll_frames.maxlen)

        # 2. Verify broadcast_noise_lane_rms delivers over real FastAPIWebsocketTransport
        app = FastAPI()
        received_payloads: list[bytes] = []

        @app.websocket("/ws-rms-test")
        async def ws_rms_test(websocket: WebSocket) -> None:
            await websocket.accept()
            transport = FastAPIWebsocketTransport(
                websocket,
                params=FastAPIWebsocketParams(
                    audio_in_enabled=True,
                    audio_out_enabled=True,
                    add_wav_header=False,
                    serializer=agent_live.CustomProtobufSerializer(),
                ),
            )
            task = PipelineTask(Pipeline([transport.input(), transport.output()]))

            @transport.event_handler("on_client_connected")
            async def _on_conn(_t, _c) -> None:
                await broadcast_noise_lane_rms(
                    transport,
                    {
                        "noise_lane": "split",
                        "denoiser": "dpdfnet",
                        "active": True,
                        "overcap": False,
                        "breaker_open": False,
                        "rms_drop_db": 18.5,
                        "raw_only_starts": 2,
                        "samples": [[0.18, 0.012, 1, 0]],
                    },
                )

            @transport.event_handler("on_client_disconnected")
            async def _on_disc(_t, _c) -> None:
                await task.cancel()

            await PipelineRunner(handle_sigint=False).run(task)

        with TestClient(app) as client:
            with client.websocket_connect("/ws-rms-test") as ws:
                for _ in range(10):
                    raw = ws.receive_bytes()
                    received_payloads.append(raw)
                    if b"noise_lane_rms" in raw:
                        break

        combined = b"".join(received_payloads)
        self.assertIn(b"noise_lane_rms", combined)
        self.assertIn(b"18.5", combined)

    def test_denoised_lane_relaxes_min_volume_and_cascade_accumulator_preserves_raw_bytes(self) -> None:
        """Lane A relaxes min_volume on denoised audio (avoiding soft-speech lag) while shadow keeps raw min_volume."""
        from processors.audio_accumulator import AudioAccumulator
        from processors.split_lane_vad import DENOISED_LANE_MIN_VOLUME

        async def _scenario() -> None:
            limiter = SplitLaneAdmissionLimiter(max_sessions=4)
            lane = build_control_lane(
                noise_lane="split",
                denoiser="dpdfnet",
                session_id="test-min-volume-cascade",
                limiter=limiter,
                watchdog_secs=0.25,
            )
            self.assertIsNotNone(lane)
            raw_params = VADParams(confidence=0.7, start_secs=0.2, stop_secs=0.4, min_volume=0.6)
            analyzer = ControlLaneVADAnalyzer(
                lane,
                params=raw_params,
                shadow_raw_vad=True,
            )
            try:
                # Assert literal 0.0 (not just the imported constant) so reverting to 0.6 fails.
                self.assertEqual(0.0, analyzer.params.min_volume)
                self.assertEqual(DENOISED_LANE_MIN_VOLUME, analyzer.params.min_volume)
                self.assertIsNotNone(analyzer._shadow_analyzer)
                self.assertEqual(0.6, analyzer._shadow_analyzer.params.min_volume)

                # Confirm set_sample_rate preserves relaxed Lane A min_volume & original shadow min_volume.
                analyzer.set_sample_rate(16000)
                self.assertEqual(0.0, analyzer.params.min_volume)
                self.assertEqual(0.6, analyzer._shadow_analyzer.params.min_volume)

                # Confirm 3s of loud stationary noise at -20 dBFS triggers 0 false speech starts.
                rng = np.random.default_rng(123)
                noise_chunks = [
                    (rng.normal(0.0, 0.10, 512).clip(-0.9, 0.9) * 32767.0).astype(np.int16).tobytes()
                    for _ in range(95)
                ]
                vad_proc = VADProcessor(vad_analyzer=analyzer)
                acc = AudioAccumulator(None, project_id="test-proj", preroll_frames=18)
                sink = _CaptureSink()
                task = PipelineTask(Pipeline([vad_proc, acc, sink]))
                await task.queue_frames(
                    [InputAudioRawFrame(audio=c, sample_rate=16000, num_channels=1) for c in noise_chunks]
                    + [EndFrame()]
                )
                await PipelineRunner(handle_sigint=False).run(task)
                self.assertTrue(vad_proc.is_usable)
                self.assertEqual(0, len(sink.error_frames))
                self.assertEqual(18, len(acc._preroll_frames))
                # Raw audio frames passed through untouched into AudioAccumulator preroll.
                expected_tail = b"".join(noise_chunks[-18:])
                actual_tail = b"".join(f.audio for f in acc._preroll_frames)
                self.assertEqual(hashlib.sha256(expected_tail).hexdigest(), hashlib.sha256(actual_tail).hexdigest())
                # No false speech starts on stationary noise even with min_volume=0.0.
                self.assertEqual(0, analyzer.telemetry_snapshot()["control_only_starts"])
                self.assertFalse(acc._accumulating)
            finally:
                await analyzer.cleanup()

            # Overcap / passthrough lane keeps caller's original min_volume=0.6.
            none_lane = build_control_lane(
                noise_lane="split",
                denoiser="none",
                session_id="test-min-volume-none",
                limiter=limiter,
            )
            self.assertIsNotNone(none_lane)
            none_analyzer = ControlLaneVADAnalyzer(none_lane, params=raw_params, shadow_raw_vad=True)
            try:
                self.assertEqual(0.6, none_analyzer.params.min_volume)
            finally:
                await none_analyzer.cleanup()

        asyncio.run(_scenario())


if __name__ == "__main__":
    unittest.main()

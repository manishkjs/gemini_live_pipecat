"""Unit tests for Cascade STT & TTFB latency optimizations.

Verifies:
1. Hybrid VAD (`audio_stream_end=True`) in `CustomGeminiTranscribeLiveService`:
   - Enqueues `_AUDIO_STREAM_END` after `VADUserStoppedSpeakingFrame` (multi-turn Cycle 1 & 2)
   - Never sends duplicate or pre-audio `audio_stream_end` signals (including after reconnect)
   - Respects `TRANSCRIBE_LIVE_HYBRID_VAD=0` opt-out
   - Reports `stt_latency` on finalized `input_transcription`, not mid-speech interims
2. Bounded SmartTurn stop ceiling (`build_cascade_user_turn_strategies`):
   - Defaults to `0.75s` (down from Pipecat's `3.0s`) and clamps env overrides to `[0.3, 3.0]`
   - Preserves default `start` strategies
3. First-sentence pipelining in `CustomVertexGeminiTTSService`:
   - Releases Sentence #1 (`>= 5` words) immediately while holding Sentence #2+ as one tail
   - Suppresses duplicate `tts_latency` overwrites on Sentence #2 for the same `response_id`
4. Zero-click leading digital silence trimmer (`_LeadingSilenceTrimmer`):
   - Strips ~160 ms leading digital silence while keeping 10 ms headroom + 2 ms fade-in
   - Caps trimming at 240 ms and never drops all-silent short fixtures on `flush()`
"""

from __future__ import annotations

import array
import asyncio
import os
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

server_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if server_dir not in sys.path:
    sys.path.insert(0, server_dir)

import agent
from google.genai import types
from pipecat.frames.frames import (
    InputAudioRawFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
    TextFrame,
    TTSAudioRawFrame,
    TTSStoppedFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.transcriptions.language import Language


def _pcm_constant(sample_value: int, duration_ms: float, sample_rate: int = 24000) -> bytes:
    count = int(sample_rate * (duration_ms / 1000.0))
    arr = array.array("h", [sample_value] * count)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


class TestHybridVadTranscribeLive(unittest.IsolatedAsyncioTestCase):
    def _make_service(self, env: dict[str, str] | None = None):
        with (
            patch("agent.genai.Client"),
            patch.dict(os.environ, env or {}, clear=False),
        ):
            svc = agent.CustomGeminiTranscribeLiveService(
                api_key="fake-key",
                model="gemini-transcribe-live-1-aistudio",
                languages=[Language.EN_US],
                is_ai_studio=True,
            )
        return svc

    async def test_hybrid_vad_sends_audio_stream_end_in_order_across_two_turns(self) -> None:
        svc = self._make_service()
        sent_events: list[str] = []

        async def _record_realtime_input(**kwargs):
            if kwargs.get("audio") is not None:
                sent_events.append("audio")
            if kwargs.get("audio_stream_end"):
                sent_events.append("audio_stream_end")

        async def _receive():
            await asyncio.Event().wait()
            yield None  # pragma: no cover

        session = MagicMock()
        session.send_realtime_input = AsyncMock(side_effect=_record_realtime_input)
        session.receive = _receive
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=session)
        ctx.__aexit__ = AsyncMock(return_value=False)
        svc._client.aio.live.connect = MagicMock(return_value=ctx)

        worker = asyncio.create_task(svc._streaming_worker())
        await asyncio.sleep(0.02)

        with patch.object(agent.STTService, "process_frame", new=AsyncMock()):
            # Cycle 1: start -> audio -> stop -> expect audio then audio_stream_end
            await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
            await svc.process_frame(
                InputAudioRawFrame(audio=b"\x01\x02" * 160, sample_rate=16000, num_channels=1),
                FrameDirection.DOWNSTREAM,
            )
            await svc.process_frame(
                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=100.25),
                FrameDirection.DOWNSTREAM,
            )
            # Duplicate stop without a new start must NOT queue a second flush.
            await svc.process_frame(
                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=100.5),
                FrameDirection.DOWNSTREAM,
            )
            # Cycle 2: start -> audio -> stop -> expect second audio_stream_end
            await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
            await svc.process_frame(
                InputAudioRawFrame(audio=b"\x03\x04" * 160, sample_rate=16000, num_channels=1),
                FrameDirection.DOWNSTREAM,
            )
            await svc.process_frame(
                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=103.25),
                FrameDirection.DOWNSTREAM,
            )

        await asyncio.sleep(0.05)
        svc._stopping = True
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

        self.assertEqual(sent_events, ["audio", "audio_stream_end", "audio", "audio_stream_end"])

    async def test_hybrid_vad_skips_stream_end_when_no_audio_sent_or_disabled(self) -> None:
        svc = self._make_service()
        sent_events: list[str] = []

        async def _record_realtime_input(**kwargs):
            if kwargs.get("audio_stream_end"):
                sent_events.append("audio_stream_end")

        async def _receive():
            await asyncio.Event().wait()
            yield None  # pragma: no cover

        session = MagicMock()
        session.send_realtime_input = AsyncMock(side_effect=_record_realtime_input)
        session.receive = _receive
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=session)
        ctx.__aexit__ = AsyncMock(return_value=False)
        svc._client.aio.live.connect = MagicMock(return_value=ctx)

        worker = asyncio.create_task(svc._streaming_worker())
        await asyncio.sleep(0.02)

        with patch.object(agent.STTService, "process_frame", new=AsyncMock()):
            await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
            await svc.process_frame(
                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=100.25),
                FrameDirection.DOWNSTREAM,
            )

        await asyncio.sleep(0.04)
        svc._stopping = True
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual(sent_events, [])

        # Opt-out flag disables queuing altogether.
        svc_off = self._make_service(env={"TRANSCRIBE_LIVE_HYBRID_VAD": "0"})
        with patch.object(agent.STTService, "process_frame", new=AsyncMock()):
            await svc_off.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
            await svc_off.process_frame(
                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=100.25),
                FrameDirection.DOWNSTREAM,
            )
        self.assertTrue(svc_off._audio_queue.empty())

    async def test_stt_latency_reported_on_final_transcript_not_interim(self) -> None:
        svc = self._make_service()
        emitted_metrics: list[dict] = []

        async def _capture_push(frame, direction=FrameDirection.DOWNSTREAM):
            if isinstance(frame, OutputTransportMessageUrgentFrame) and isinstance(frame.message, dict):
                payload = frame.message.get("data", {}).get("payload", {})
                if payload.get("type") == "stt_latency":
                    emitted_metrics.append(payload)

        svc.push_frame = _capture_push
        svc._handle_transcription = AsyncMock()
        svc.stop_processing_metrics = AsyncMock()

        now = 500.0
        svc._latency_clock.speech_started(now)
        # Speech ended at 501.0 (VAD decided at 501.25 with stop_secs=0.25).
        svc._latency_clock.speech_stopped(decided_at=501.25, stop_secs=0.25)

        calls = {"n": 0}

        def _receive():
            async def _gen():
                calls["n"] += 1
                if calls["n"] == 1:
                    # Interim arrives right at speech_end + 0.05s -> must NOT emit stt_latency!
                    yield types.LiveServerMessage(
                        server_content=types.LiveServerContent(
                            interim_input_transcription=types.Transcription(text="Kaun")
                        )
                    )
                    # Final arrives at speech_end + 0.42s -> MUST emit stt_latency (~0.42s)!
                    yield types.LiveServerMessage(
                        server_content=types.LiveServerContent(
                            input_transcription=types.Transcription(text="Kaun Sachin hai?")
                        )
                    )
                else:
                    svc._stopping = True

            return _gen()

        session = MagicMock()
        session.send_realtime_input = AsyncMock()
        session.receive = _receive
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=session)
        ctx.__aexit__ = AsyncMock(return_value=False)
        svc._client.aio.live.connect = MagicMock(return_value=ctx)

        times = iter([501.42, 501.42, 501.42])
        with patch("agent.time.time", side_effect=lambda: next(times, 501.42)):
            await asyncio.wait_for(svc._streaming_worker(), timeout=2.0)

        self.assertEqual(len(emitted_metrics), 1)
        self.assertAlmostEqual(emitted_metrics[0]["value"], 0.42, places=3)

    async def test_zero_or_negative_stt_latency_is_never_emitted(self) -> None:
        svc = self._make_service()
        emitted: list = []
        svc.push_frame = AsyncMock(side_effect=lambda frame, d=None: emitted.append(frame))
        await svc._emit_stt_latency(0.0)
        await svc._emit_stt_latency(0.0004)
        await svc._emit_stt_latency(-0.1)
        self.assertEqual(emitted, [])

    async def test_server_audio_timing_emits_measured_turn_ttfb_once_on_first_audio(self) -> None:
        from pipecat.processors.frame_processor import FrameProcessor
        from processors.turn_telemetry import ORIGIN_KEY, ServerAudioTimingProcessor
        from turn_telemetry import TurnTracker

        tracker = TurnTracker("s-ttfb", "tts-llm-stt", vad_stop_padding_ms=250)
        # Turn 0 synthetic greeting has no vad_stop -> must NOT emit turn_ttfb.
        proc = ServerAudioTimingProcessor(emit_turn_ttfb=True)
        emitted: list = []
        proc.push_frame = AsyncMock(side_effect=lambda f, d=FrameDirection.DOWNSTREAM: emitted.append(f))

        with patch.object(FrameProcessor, "process_frame", new=AsyncMock()):
            greeting_frame = TTSAudioRawFrame(b"\x01\x02" * 40, 24000, 1)
            greeting_frame.metadata[ORIGIN_KEY] = tracker.current
            greeting_frame.metadata["response_id"] = "resp-greeting"
            await proc.process_frame(greeting_frame, FrameDirection.DOWNSTREAM)
            self.assertEqual(
                [f for f in emitted if isinstance(f, OutputTransportMessageUrgentFrame)],
                [],
            )

            # Turn 1 real user turn: vad_stop recorded 1.2s ago + 250ms padding -> ~1.45s turn_ttfb ONCE.
            tracker.start()
            turn = tracker.stop(vad=True, now=100.0)
            with patch("turn_telemetry.time.monotonic", return_value=101.2):
                f1 = TTSAudioRawFrame(b"\x01\x02" * 40, 24000, 1)
                f1.metadata[ORIGIN_KEY] = turn
                f1.metadata["response_id"] = "resp-1"
                await proc.process_frame(f1, FrameDirection.DOWNSTREAM)

                # Second audio chunk (e.g. Sentence #2) must NOT emit a second turn_ttfb!
                f2 = TTSAudioRawFrame(b"\x03\x04" * 40, 24000, 1)
                f2.metadata[ORIGIN_KEY] = turn
                f2.metadata["response_id"] = "resp-1"
                await proc.process_frame(f2, FrameDirection.DOWNSTREAM)

        metric_frames = [f for f in emitted if isinstance(f, OutputTransportMessageUrgentFrame)]
        self.assertEqual(len(metric_frames), 1)
        payload = metric_frames[0].message["data"]["payload"]
        self.assertEqual(payload["type"], "turn_ttfb")
        self.assertEqual(payload["response_id"], "resp-1")
        self.assertAlmostEqual(payload["value"], 1.45, places=3)

        # Telephony mode (emit_turn_ttfb=False) suppresses RTVI turn_ttfb emission.
        telephony_proc = ServerAudioTimingProcessor(emit_turn_ttfb=False)
        telephony_emitted: list = []
        telephony_proc.push_frame = AsyncMock(
            side_effect=lambda f, d=FrameDirection.DOWNSTREAM: telephony_emitted.append(f)
        )
        tracker.start()
        turn2 = tracker.stop(vad=True, now=200.0)
        with patch.object(FrameProcessor, "process_frame", new=AsyncMock()):
            tf = TTSAudioRawFrame(b"\x01\x02" * 40, 24000, 1)
            tf.metadata[ORIGIN_KEY] = turn2
            await telephony_proc.process_frame(tf, FrameDirection.DOWNSTREAM)
        self.assertEqual(
            [f for f in telephony_emitted if isinstance(f, OutputTransportMessageUrgentFrame)],
            [],
        )


class TestSmartTurnStrategyBounds(unittest.TestCase):
    def test_default_and_clamped_smart_turn_stop_secs(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CASCADE_SMART_TURN_STOP_SECS", None)
            strategies = agent.build_cascade_user_turn_strategies()
        self.assertEqual(len(strategies.stop), 1)
        self.assertAlmostEqual(strategies.stop[0]._turn_analyzer._params.stop_secs, 0.75)
        self.assertGreaterEqual(len(strategies.start), 2)

        with patch.dict(os.environ, {"CASCADE_SMART_TURN_STOP_SECS": "0.05"}):
            clamped_low = agent.build_cascade_user_turn_strategies()
        self.assertAlmostEqual(clamped_low.stop[0]._turn_analyzer._params.stop_secs, 0.3)

        with patch.dict(os.environ, {"CASCADE_SMART_TURN_STOP_SECS": "9.0"}):
            clamped_high = agent.build_cascade_user_turn_strategies()
        self.assertAlmostEqual(clamped_high.stop[0]._turn_analyzer._params.stop_secs, 3.0)

        with patch.dict(os.environ, {"CASCADE_SMART_TURN_STOP_SECS": "not-a-number"}):
            fallback = agent.build_cascade_user_turn_strategies()
        self.assertAlmostEqual(fallback.stop[0]._turn_analyzer._params.stop_secs, 0.75)


class TestLeadingSilenceTrimmer(unittest.TestCase):
    def test_trims_leading_silence_preserving_headroom_and_fade_in(self) -> None:
        trimmer = agent._LeadingSilenceTrimmer(sample_rate=24000)
        # 160 ms of near-zero silence + 40 ms of speech (amplitude 4000).
        silent_lead = _pcm_constant(10, 160.0)
        speech = _pcm_constant(4000, 40.0)

        # Split across two chunks (like streamed HTTP TTS chunks).
        part1 = trimmer.process(silent_lead[: len(silent_lead) // 2])
        self.assertEqual(part1, b"")
        part2 = trimmer.process(silent_lead[len(silent_lead) // 2 :] + speech)

        # 160 ms silence trimmed down to 10 ms headroom -> ~150 ms trimmed.
        self.assertGreaterEqual(trimmer.trimmed_ms, 140.0)
        self.assertLessEqual(trimmer.trimmed_ms, 160.0)
        # Released bytes = 10 ms headroom + 40 ms speech = 50 ms (2400 bytes at 24 kHz mono).
        expected_bytes = int(24000 * 0.050) * 2
        self.assertEqual(len(part2), expected_bytes)

        # After speech is found, subsequent chunks pass through untouched (zero delay).
        tail_silence = _pcm_constant(0, 30.0)
        self.assertEqual(trimmer.process(tail_silence), tail_silence)
        self.assertEqual(trimmer.flush(), b"")

    def test_caps_trim_at_max_trim_ms_and_flushes_all_silent_fixtures(self) -> None:
        trimmer = agent._LeadingSilenceTrimmer(sample_rate=24000, max_trim_ms=240.0)
        # 300 ms of pure silence must release once max_trim_ms (240 ms) is reached.
        out = trimmer.process(_pcm_constant(0, 300.0))
        self.assertGreater(len(out), 0)
        self.assertAlmostEqual(trimmer.trimmed_ms, 240.0, delta=10.0)

        # Short all-silent mock fixture must be flushed cleanly at EOF without dropping audio.
        short_trimmer = agent._LeadingSilenceTrimmer(sample_rate=24000)
        fixture = _pcm_constant(0, 20.0)
        self.assertEqual(short_trimmer.process(fixture), b"")
        flushed = short_trimmer.flush()
        self.assertGreater(len(flushed), 0)

    def test_immediate_speech_at_sample_zero_is_untouched(self) -> None:
        trimmer = agent._LeadingSilenceTrimmer(sample_rate=24000)
        speech = _pcm_constant(5000, 30.0)
        out = trimmer.process(speech)
        self.assertEqual(out, speech)
        self.assertEqual(trimmer.trimmed_ms, 0.0)


class TestTtsFirstSentencePipeliningAndMetrics(unittest.IsolatedAsyncioTestCase):
    def _make_tts(self, env: dict[str, str] | None = None):
        from pipecat.services.google.tts import GeminiTTSService

        with (
            patch.object(GeminiTTSService, "_create_client", return_value=None),
            patch("agent.genai.Client"),
            patch("agent._resolve_gemini_api_key", return_value="fake-key"),
            patch.dict(os.environ, env or {}, clear=False),
        ):
            return agent.CustomVertexGeminiTTSService(
                project_id="p",
                location="us-central1",
                voice_id="Aoede",
                model="gemini-3.8-flash-tts",
                sample_rate=24000,
            )

    async def test_gemini_38_tts_releases_first_sentence_early_and_keeps_ttfb_from_first_sentence(self) -> None:
        svc = self._make_tts()
        self.assertEqual(svc._text_aggregator._lead_sentences, 1)

        text = (
            "Sachin Tendulkar toh cricket ke legend hain. "
            "Aap bataiye aaj kitna amount pay kar sakte hain? "
            "Baaki kab denge?"
        )
        early = [a.text async for a in svc._text_aggregator.aggregate(text)]
        self.assertEqual(early, ["Sachin Tendulkar toh cricket ke legend hain."])
        tail = await svc._text_aggregator.flush()
        self.assertEqual(
            tail.text,
            "Aap bataiye aaj kitna amount pay kar sakte hain? Baaki kab denge?",
        )

        # Two run_tts calls under the same response_id must emit tts_latency ONLY once (Sentence #1).
        emitted_tts_metrics: list[dict] = []

        async def _capture_push(frame, direction=FrameDirection.DOWNSTREAM):
            if isinstance(frame, OutputTransportMessageUrgentFrame) and isinstance(frame.message, dict):
                payload = frame.message.get("data", {}).get("payload", {})
                if payload.get("type") == "tts_latency":
                    emitted_tts_metrics.append(payload)

        svc.push_frame = _capture_push
        svc._cascade_meter = None

        async def _fake_stream(model, contents, config):
            async def _gen():
                yield SimpleNamespace(
                    parts=[SimpleNamespace(inline_data=SimpleNamespace(data=_pcm_constant(3000, 30.0)))],
                    candidates=None,
                    usage_metadata=None,
                )

            return _gen()

        svc._client = SimpleNamespace(
            aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=_fake_stream))
        )

        with patch.object(agent.GeminiTTSService, "process_frame", new=AsyncMock()):
            tf1 = TextFrame(text="Sentence one.")
            tf1.response_id = "resp-1"
            await svc.process_frame(tf1, FrameDirection.DOWNSTREAM)

        frames_1 = [f async for f in svc.run_tts("Sentence one.", "ctx-1")]
        frames_2 = [f async for f in svc.run_tts("Sentence two.", "ctx-1")]
        self.assertTrue(any(isinstance(f, TTSAudioRawFrame) for f in frames_1))
        self.assertTrue(any(isinstance(f, TTSAudioRawFrame) for f in frames_2))
        self.assertEqual(len(emitted_tts_metrics), 1)
        self.assertEqual(emitted_tts_metrics[0]["response_id"], "resp-1")

        # Next turn's response_id resets and emits its own tts_latency once.
        with patch.object(agent.GeminiTTSService, "process_frame", new=AsyncMock()):
            tf2 = TextFrame(text="Next turn.")
            tf2.response_id = "resp-2"
            await svc.process_frame(tf2, FrameDirection.DOWNSTREAM)
        _ = [f async for f in svc.run_tts("Next turn.", "ctx-2")]
        self.assertEqual(len(emitted_tts_metrics), 2)
        self.assertEqual(emitted_tts_metrics[1]["response_id"], "resp-2")

    async def test_empty_audio_tts_clears_ttfb_start_for_next_turn(self) -> None:
        svc = self._make_tts()
        emitted_tts_metrics: list[dict] = []

        async def _capture_push(frame, direction=FrameDirection.DOWNSTREAM):
            if isinstance(frame, OutputTransportMessageUrgentFrame) and isinstance(frame.message, dict):
                payload = frame.message.get("data", {}).get("payload", {})
                if payload.get("type") == "tts_latency":
                    emitted_tts_metrics.append(payload)

        svc.push_frame = _capture_push
        svc._cascade_meter = None

        call_idx = {"n": 0}

        async def _fake_stream(model, contents, config):
            call_idx["n"] += 1
            idx = call_idx["n"]

            async def _gen():
                if idx == 1:
                    # Empty audio turn (completed=True, emitted_audio=False)
                    return
                yield SimpleNamespace(
                    parts=[SimpleNamespace(inline_data=SimpleNamespace(data=_pcm_constant(3000, 30.0)))],
                    candidates=None,
                    usage_metadata=None,
                )

            return _gen()

        svc._client = SimpleNamespace(
            aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=_fake_stream))
        )

        _ = [f async for f in svc.run_tts("Silent empty turn.", "ctx-empty")]
        self.assertIsNone(svc._my_ttfb_start)
        await asyncio.sleep(0.15)
        _ = [f async for f in svc.run_tts("Real turn two.", "ctx-real")]
        self.assertEqual(len(emitted_tts_metrics), 1)
        self.assertLess(emitted_tts_metrics[0]["value"], 0.1)

    async def test_transcribe_live_usage_metadata_does_not_corrupt_estimated_cost(self) -> None:
        from cascade_pricing import CascadeCostLedger

        with patch("agent.genai.Client"):
            svc = agent.CustomGeminiTranscribeLiveService(
                api_key="fake-key",
                model="gemini-transcribe-live-1-aistudio",
                languages=[Language.EN_US],
                is_ai_studio=True,
            )
        ledger = CascadeCostLedger("call-usage-meta")
        svc._cascade_meter = ledger
        svc.push_frame = AsyncMock()
        svc._handle_transcription = AsyncMock()
        svc.stop_processing_metrics = AsyncMock()

        calls = {"n": 0}

        def _receive():
            async def _gen():
                calls["n"] += 1
                if calls["n"] == 1:
                    await asyncio.sleep(0.03)
                    yield types.LiveServerMessage(
                        usage_metadata=types.UsageMetadata(
                            prompt_token_count=1500,
                            response_token_count=100,
                            total_token_count=1600,
                        ),
                        server_content=types.LiveServerContent(
                            input_transcription=types.Transcription(text="Hello world")
                        ),
                    )
                else:
                    svc._stopping = True

            return _gen()

        session = MagicMock()
        session.send_realtime_input = AsyncMock()
        session.receive = _receive
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=session)
        ctx.__aexit__ = AsyncMock(return_value=False)
        svc._client.aio.live.connect = MagicMock(return_value=ctx)

        await svc._audio_queue.put(
            InputAudioRawFrame(audio=b"\x01\x02" * 16000, sample_rate=16000, num_channels=1)
        )
        await asyncio.wait_for(svc._streaming_worker(), timeout=2.0)

        stt_stage = ledger.snapshot()["stages"][0]
        self.assertTrue(stt_stage["complete"])
        self.assertTrue(stt_stage["estimated"])
        self.assertEqual(stt_stage["issues"], [])
        self.assertGreater(float(stt_stage["known_usd"]), 0.0)

    async def test_hybrid_vad_ignores_stale_prior_and_mid_utterance_finals_for_clock(self) -> None:
        with patch("agent.genai.Client"):
            svc = agent.CustomGeminiTranscribeLiveService(
                api_key="fake-key",
                model="gemini-transcribe-live-1-aistudio",
                languages=[Language.EN_US],
                is_ai_studio=True,
            )
        emitted_latencies: list[float] = []

        async def _capture_push(frame, direction=FrameDirection.DOWNSTREAM):
            if isinstance(frame, OutputTransportMessageUrgentFrame) and isinstance(frame.message, dict):
                payload = frame.message.get("data", {}).get("payload", {})
                if payload.get("type") == "stt_latency":
                    emitted_latencies.append(payload["value"])

        svc.push_frame = _capture_push
        svc._handle_transcription = AsyncMock()
        svc.stop_processing_metrics = AsyncMock()

        # Simulate Turn 1 (produced an interim) stopped without final yet -> Turn 2 starts ->
        # Turn 1's late final arrives during Turn 2 -> Turn 2 stops -> Turn 2's real final arrives!
        with patch.object(agent.STTService, "process_frame", new=AsyncMock()):
            with patch("agent.time.time", return_value=100.0):
                await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
            svc._saw_interim_this_turn = True
            with patch("agent.time.time", return_value=101.25):
                await svc.process_frame(
                    VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=101.25),
                    FrameDirection.DOWNSTREAM,
                )
            with patch("agent.time.time", return_value=101.5):
                await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)

            # Mid-Turn-2 arrival (late Turn 1 final at 101.8) + post-Turn-2-stop real final (102.6).
            calls = {"n": 0}

            def _receive():
                async def _gen():
                    calls["n"] += 1
                    if calls["n"] == 1:
                        with patch("agent.time.time", return_value=101.8):
                            yield types.LiveServerMessage(
                                server_content=types.LiveServerContent(
                                    input_transcription=types.Transcription(text="Turn 1 late")
                                )
                            )
                        with patch("agent.time.time", return_value=102.25):
                            await svc.process_frame(
                                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=102.25),
                                FrameDirection.DOWNSTREAM,
                            )
                        with patch("agent.time.time", return_value=102.60):
                            yield types.LiveServerMessage(
                                server_content=types.LiveServerContent(
                                    input_transcription=types.Transcription(text="Turn 2 real")
                                )
                            )
                    else:
                        svc._stopping = True

                return _gen()

            session = MagicMock()
            session.send_realtime_input = AsyncMock()
            session.receive = _receive
            ctx = MagicMock()
            ctx.__aenter__ = AsyncMock(return_value=session)
            ctx.__aexit__ = AsyncMock(return_value=False)
            svc._client.aio.live.connect = MagicMock(return_value=ctx)

            await asyncio.wait_for(svc._streaming_worker(), timeout=2.0)

        # Turn 2's true speech end is 102.25 - 0.25 = 102.0; real final arrived at 102.60 -> 0.60s!
        self.assertEqual(len(emitted_latencies), 1)
        self.assertAlmostEqual(emitted_latencies[0], 0.60, places=3)

    async def test_hybrid_vad_ignores_mid_utterance_window_final_and_emits_real_post_flush_final(self) -> None:
        with patch("agent.genai.Client"):
            svc = agent.CustomGeminiTranscribeLiveService(
                api_key="fake-key",
                model="gemini-transcribe-live-1-aistudio",
                languages=[Language.EN_US],
                is_ai_studio=True,
            )
        emitted_latencies: list[float] = []

        async def _capture_push(frame, direction=FrameDirection.DOWNSTREAM):
            if isinstance(frame, (OutputTransportMessageFrame, OutputTransportMessageUrgentFrame)) and isinstance(frame.message, dict):
                payload = frame.message.get("data", {}).get("payload", {})
                if payload.get("type") == "stt_latency":
                    emitted_latencies.append(payload["value"])

        svc.push_frame = _capture_push
        svc._handle_transcription = AsyncMock()
        svc.stop_processing_metrics = AsyncMock()

        # Turn 1: mid-utterance final lands 20ms after speech_end (inside 250ms silence window)
        # before Hybrid VAD sends audio_stream_end -> must NOT emit bogus 20ms; must emit
        # the real post-flush final at 900ms!
        # Turn 2: fast final inside window with no post-flush final, followed by Turn 3 normal
        # post-flush final -> Turn 3 must still emit accurately!
        with patch.object(agent.STTService, "process_frame", new=AsyncMock()):
            with patch("agent.time.time", return_value=99.0):
                await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)

            calls = {"n": 0}

            def _receive():
                async def _gen():
                    calls["n"] += 1
                    if calls["n"] == 1:
                        with patch("agent.time.time", return_value=100.02):
                            yield types.LiveServerMessage(
                                server_content=types.LiveServerContent(
                                    input_transcription=types.Transcription(text="Part one")
                                )
                            )
                        with patch("agent.time.time", return_value=100.25):
                            await svc.process_frame(
                                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=100.25),
                                FrameDirection.DOWNSTREAM,
                            )
                        with patch("agent.time.time", return_value=100.90):
                            yield types.LiveServerMessage(
                                server_content=types.LiveServerContent(
                                    input_transcription=types.Transcription(text="Part two")
                                )
                            )
                        # Turn 2: window-only final, no post-flush final
                        with patch("agent.time.time", return_value=102.0):
                            await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
                        with patch("agent.time.time", return_value=102.15):
                            yield types.LiveServerMessage(
                                server_content=types.LiveServerContent(
                                    input_transcription=types.Transcription(text="Hi")
                                )
                            )
                        with patch("agent.time.time", return_value=102.25):
                            await svc.process_frame(
                                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=102.25),
                                FrameDirection.DOWNSTREAM,
                            )
                        # Turn 3: normal post-flush final must NOT be dropped by Turn 2!
                        with patch("agent.time.time", return_value=103.0):
                            await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
                        with patch("agent.time.time", return_value=103.50):
                            await svc.process_frame(
                                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=103.50),
                                FrameDirection.DOWNSTREAM,
                            )
                        with patch("agent.time.time", return_value=103.85):
                            yield types.LiveServerMessage(
                                server_content=types.LiveServerContent(
                                    input_transcription=types.Transcription(text="Turn three")
                                )
                            )
                    else:
                        svc._stopping = True

                return _gen()

            session = MagicMock()
            session.send_realtime_input = AsyncMock()
            session.receive = _receive
            ctx = MagicMock()
            ctx.__aenter__ = AsyncMock(return_value=session)
            ctx.__aexit__ = AsyncMock(return_value=False)
            svc._client.aio.live.connect = MagicMock(return_value=ctx)

            await asyncio.wait_for(svc._streaming_worker(), timeout=2.0)

        # Turn 1: 100.90 - 100.00 = 0.90s (NOT 0.02s!); Turn 3: 103.85 - 103.25 = 0.60s!
        self.assertEqual(len(emitted_latencies), 2)
        self.assertAlmostEqual(emitted_latencies[0], 0.90, places=3)
        self.assertAlmostEqual(emitted_latencies[1], 0.60, places=3)

    async def test_hybrid_vad_skips_late_prior_final_after_rapid_short_turn2_stop(self) -> None:
        """Turn 1 stops -> rapid short Turn 2 stops BEFORE Turn 1's final lands -> Turn 2 still reports exact 700ms."""
        with patch("agent.genai.Client"):
            svc = agent.CustomGeminiTranscribeLiveService(
                api_key="fake-key",
                model="gemini-transcribe-live-1-aistudio",
                languages=[Language.EN_US],
                is_ai_studio=True,
            )
        emitted_latencies: list[float] = []

        async def _capture_push(frame, direction=FrameDirection.DOWNSTREAM):
            if isinstance(frame, (OutputTransportMessageFrame, OutputTransportMessageUrgentFrame)) and isinstance(frame.message, dict):
                payload = frame.message.get("data", {}).get("payload", {})
                if payload.get("type") == "stt_latency":
                    emitted_latencies.append(payload["value"])

        svc.push_frame = _capture_push
        svc._handle_transcription = AsyncMock()
        svc.stop_processing_metrics = AsyncMock()

        with patch.object(agent.STTService, "process_frame", new=AsyncMock()):
            calls = {"n": 0}

            def _receive():
                async def _gen():
                    calls["n"] += 1
                    if calls["n"] == 1:
                        # Turn 1: user speaks (emits interim), stops at 201.25 (no final yet)
                        with patch("agent.time.time", return_value=200.5):
                            await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
                        with patch("agent.time.time", return_value=200.8):
                            yield types.LiveServerMessage(
                                server_content=types.LiveServerContent(
                                    interim_input_transcription=types.Transcription(text="First")
                                )
                            )
                        with patch("agent.time.time", return_value=201.25):
                            await svc.process_frame(
                                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=201.25),
                                FrameDirection.DOWNSTREAM,
                            )
                        # Rapid short Turn 2: starts at 201.30, stops at 201.60 (speech end 201.35)
                        with patch("agent.time.time", return_value=201.30):
                            await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
                        with patch("agent.time.time", return_value=201.60):
                            await svc.process_frame(
                                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=201.60),
                                FrameDirection.DOWNSTREAM,
                            )
                        # Turn 1's late final arrives at 201.65 (AFTER Turn 2 stopped!) -> must NOT be attributed to Turn 2
                        with patch("agent.time.time", return_value=201.65):
                            yield types.LiveServerMessage(
                                server_content=types.LiveServerContent(
                                    input_transcription=types.Transcription(text="First clause")
                                )
                            )
                        # Turn 2's real final arrives at 202.05 -> 202.05 - 201.35 = 0.70s!
                        with patch("agent.time.time", return_value=202.05):
                            yield types.LiveServerMessage(
                                server_content=types.LiveServerContent(
                                    input_transcription=types.Transcription(text="Wait")
                                )
                            )
                    else:
                        svc._stopping = True

                return _gen()

            session = MagicMock()
            session.send_realtime_input = AsyncMock()
            session.receive = _receive
            ctx = MagicMock()
            ctx.__aenter__ = AsyncMock(return_value=session)
            ctx.__aexit__ = AsyncMock(return_value=False)
            svc._client.aio.live.connect = MagicMock(return_value=ctx)

            await asyncio.wait_for(svc._streaming_worker(), timeout=2.0)

        self.assertEqual(len(emitted_latencies), 1)
        self.assertAlmostEqual(emitted_latencies[0], 0.70, places=3)

    async def test_noise_cough_without_interim_does_not_swallow_next_utterance_stt_latency(self) -> None:
        """A noise/cough VAD burst with zero interims must not swallow a real utterance starting 0.5s later."""
        with patch("agent.genai.Client"):
            svc = agent.CustomGeminiTranscribeLiveService(
                api_key="fake-key",
                model="gemini-transcribe-live-1-aistudio",
                languages=[Language.EN_US],
                is_ai_studio=True,
            )
        emitted_latencies: list[float] = []

        async def _capture_push(frame, direction=FrameDirection.DOWNSTREAM):
            if isinstance(frame, (OutputTransportMessageFrame, OutputTransportMessageUrgentFrame)) and isinstance(frame.message, dict):
                payload = frame.message.get("data", {}).get("payload", {})
                if payload.get("type") == "stt_latency":
                    emitted_latencies.append(payload["value"])

        svc.push_frame = _capture_push
        svc._handle_transcription = AsyncMock()
        svc.stop_processing_metrics = AsyncMock()

        with patch.object(agent.STTService, "process_frame", new=AsyncMock()):
            calls = {"n": 0}

            def _receive():
                async def _gen():
                    calls["n"] += 1
                    if calls["n"] == 1:
                        # Noise/cough segment: VAD starts and stops, ZERO interims/finals from STT
                        with patch("agent.time.time", return_value=100.0):
                            await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
                        with patch("agent.time.time", return_value=100.25):
                            await svc.process_frame(
                                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=100.25),
                                FrameDirection.DOWNSTREAM,
                            )
                        # Real short utterance starts 0.5s later -> speech ends 101.10, VAD stop 101.35, final 101.65
                        with patch("agent.time.time", return_value=100.75):
                            await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
                        with patch("agent.time.time", return_value=100.95):
                            yield types.LiveServerMessage(
                                server_content=types.LiveServerContent(
                                    interim_input_transcription=types.Transcription(text="Check")
                                )
                            )
                        with patch("agent.time.time", return_value=101.35):
                            await svc.process_frame(
                                VADUserStoppedSpeakingFrame(stop_secs=0.25, timestamp=101.35),
                                FrameDirection.DOWNSTREAM,
                            )
                        with patch("agent.time.time", return_value=101.65):
                            yield types.LiveServerMessage(
                                server_content=types.LiveServerContent(
                                    input_transcription=types.Transcription(text="Check balance")
                                )
                            )
                    else:
                        svc._stopping = True

                return _gen()

            session = MagicMock()
            session.send_realtime_input = AsyncMock()
            session.receive = _receive
            ctx = MagicMock()
            ctx.__aenter__ = AsyncMock(return_value=session)
            ctx.__aexit__ = AsyncMock(return_value=False)
            svc._client.aio.live.connect = MagicMock(return_value=ctx)

            await asyncio.wait_for(svc._streaming_worker(), timeout=2.0)

        # 101.65 - (101.35 - 0.25) = 0.55s — NOT swallowed by the earlier noise cough!
        self.assertEqual(len(emitted_latencies), 1)
        self.assertAlmostEqual(emitted_latencies[0], 0.55, places=3)


class TestEndToEndCascadeTurnTtfbPipeline(unittest.IsolatedAsyncioTestCase):
    async def test_real_cascade_pipeline_propagates_origin_and_emits_turn_ttfb_across_turns(self) -> None:
        from diagnostic_buffer import TURN_LATENCY_RECORDS
        from pipecat.frames.frames import (
            EndFrame,
            LLMContextFrame,
            LLMFullResponseEndFrame,
            LLMFullResponseStartFrame,
            LLMRunFrame,
            StartFrame,
            TranscriptionFrame,
        )
        from pipecat.pipeline.pipeline import Pipeline
        from pipecat.pipeline.runner import PipelineRunner
        from pipecat.pipeline.task import PipelineParams, PipelineTask
        from pipecat.processors.aggregators.llm_context import LLMContext
        from pipecat.processors.aggregators.llm_response_universal import (
            LLMContextAggregatorPair,
            LLMUserAggregatorParams,
        )
        from pipecat.processors.frame_processor import FrameProcessor
        from processors.turn_telemetry import (
            ORIGIN_KEY,
            ServerAudioTimingProcessor,
            TurnBoundaryProcessor,
            TurnOriginMixin,
            UserContextOriginBinder,
        )
        from turn_telemetry import TurnTracker

        class _BaseLLM(FrameProcessor):
            def __init__(self):
                super().__init__()
                self.seen_origins = []
                self._turn_seq = 0

            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, LLMContextFrame):
                    self.seen_origins.append(frame.metadata.get(ORIGIN_KEY))
                    self._turn_seq += 1
                    resp_id = f"resp-{self._turn_seq}"
                    await self.push_frame(LLMFullResponseStartFrame())
                    tf = TextFrame(text=f"Reply {self._turn_seq}.")
                    tf.response_id = resp_id
                    await self.push_frame(tf)
                    await self.push_frame(LLMFullResponseEndFrame())
                else:
                    await self.push_frame(frame, direction)

        class _FakeLLM(TurnOriginMixin, _BaseLLM):
            pass

        class _BaseTTS(FrameProcessor):
            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, TextFrame):
                    af = TTSAudioRawFrame(_pcm_constant(3000, 20.0), 24000, 1)
                    if getattr(frame, "response_id", None):
                        af.metadata["response_id"] = frame.response_id
                    await self.push_frame(af)
                    await self.push_frame(TTSStoppedFrame())
                else:
                    await self.push_frame(frame, direction)

        class _FakeTTS(TurnOriginMixin, _BaseTTS):
            pass

        emitted_turn_ttfb: list[dict] = []

        class _Sink(FrameProcessor):
            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, OutputTransportMessageUrgentFrame) and isinstance(frame.message, dict):
                    payload = frame.message.get("data", {}).get("payload", {})
                    if payload.get("type") == "turn_ttfb":
                        emitted_turn_ttfb.append(payload)
                await self.push_frame(frame, direction)

        tracker = TurnTracker("e2e-cascade-ttfb", "tts-llm-stt", vad_stop_padding_ms=250)
        context = LLMContext(messages=[{"role": "user", "content": "Namaste!"}])
        agg = LLMContextAggregatorPair(
            context,
            user_params=LLMUserAggregatorParams(
                vad_analyzer=None,
                user_turn_strategies=agent.build_cascade_user_turn_strategies(smart_turn_stop_secs=0.3),
            ),
        )
        llm = _FakeLLM()
        tts = _FakeTTS()
        llm._turn_tracker = tracker
        tts._turn_tracker = tracker

        pipeline = Pipeline([
            TurnBoundaryProcessor(tracker),
            agg.user(),
            UserContextOriginBinder(),
            llm,
            tts,
            agg.assistant(),
            ServerAudioTimingProcessor(emit_turn_ttfb=True),
            _Sink(),
        ])
        task = PipelineTask(
            pipeline,
            enable_rtvi=False,
            params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=24000),
        )

        async def _drive():
            await asyncio.sleep(0.05)
            # Turn 0 synthetic greeting -> must NOT emit turn_ttfb!
            await task.queue_frame(LLMRunFrame())
            await asyncio.sleep(0.08)

            # Turn 1 real user turn -> MUST emit turn_ttfb with turn_id=1 and response_id=resp-2!
            await task.queue_frame(VADUserStartedSpeakingFrame())
            await task.queue_frame(
                InputAudioRawFrame(audio=_pcm_constant(2000, 100.0, 16000), sample_rate=16000, num_channels=1)
            )
            await task.queue_frame(VADUserStoppedSpeakingFrame(stop_secs=0.25))
            await task.queue_frame(
                TranscriptionFrame(text="Kaun Sachin hai?", user_id="u", timestamp="2026-12-11T00:00:00Z", finalized=True)
            )
            # Feed silence frames in case SmartTurn predicts INCOMPLETE (bounded to 0.3s!)
            for _ in range(18):
                await task.queue_frame(
                    InputAudioRawFrame(audio=_pcm_constant(0, 20.0, 16000), sample_rate=16000, num_channels=1)
                )
                await asyncio.sleep(0.025)
                if len(emitted_turn_ttfb) >= 1:
                    break

            # Turn 2 real user turn (Cycle-2) -> MUST emit turn_ttfb with turn_id=2 and response_id=resp-3!
            await task.queue_frame(VADUserStartedSpeakingFrame())
            await task.queue_frame(
                InputAudioRawFrame(audio=_pcm_constant(2000, 100.0, 16000), sample_rate=16000, num_channels=1)
            )
            await task.queue_frame(VADUserStoppedSpeakingFrame(stop_secs=0.25))
            await task.queue_frame(
                TranscriptionFrame(text="Sachin Tendulkar?", user_id="u", timestamp="2026-12-11T00:00:01Z", finalized=True)
            )
            for _ in range(18):
                await task.queue_frame(
                    InputAudioRawFrame(audio=_pcm_constant(0, 20.0, 16000), sample_rate=16000, num_channels=1)
                )
                await asyncio.sleep(0.025)
                if len(emitted_turn_ttfb) >= 2:
                    break
            await asyncio.sleep(0.05)
            await task.queue_frame(EndFrame())

        runner = PipelineRunner(handle_sigint=False)
        await asyncio.gather(runner.run(task), _drive())

        # Turn 0 had origin None; Turns 1 and 2 had real Turn objects!
        self.assertIsNone(llm.seen_origins[0])
        self.assertIsNotNone(llm.seen_origins[1])
        self.assertIsNotNone(llm.seen_origins[2])
        self.assertEqual(llm.seen_origins[1].turn_id, 1)
        self.assertEqual(llm.seen_origins[2].turn_id, 2)

        self.assertEqual(len(emitted_turn_ttfb), 2)
        self.assertEqual(emitted_turn_ttfb[0]["turn_id"], 1)
        self.assertEqual(emitted_turn_ttfb[0]["response_id"], "resp-2")
        self.assertGreaterEqual(emitted_turn_ttfb[0]["value"], 0.25)
        self.assertEqual(emitted_turn_ttfb[1]["turn_id"], 2)
        self.assertEqual(emitted_turn_ttfb[1]["response_id"], "resp-3")
        self.assertGreaterEqual(emitted_turn_ttfb[1]["value"], 0.25)

        turn_records = [
            r for r in TURN_LATENCY_RECORDS
            if r["session_id"] == "e2e-cascade-ttfb" and r["stage"] == "turn" and r["turn_id"] in (1, 2)
        ]
        self.assertEqual(len(turn_records), 2)
        self.assertEqual([r["status"] for r in turn_records], ["ok", "ok"])

    async def test_skip_stt_audio_accumulator_and_bg_gate_preserve_turn_origin(self) -> None:
        from pipecat.frames.frames import LLMContextFrame
        from pipecat.processors.aggregators.llm_context import LLMContext
        from processors.audio_accumulator import AudioAccumulator
        from processors.background_speech_gate import (
            BackgroundSpeechDecision,
            CascadeBackgroundSpeechGate,
        )
        from processors.turn_telemetry import ORIGIN_KEY
        from turn_telemetry import TurnTracker

        tracker = TurnTracker("e2e-skip-stt", "tts-llm-stt", vad_stop_padding_ms=700)
        ctx = LLMContext(messages=[{"role": "user", "content": "Hello"}])
        acc = AudioAccumulator(ctx, project_id="test-proj", enable_parallel_stt=False)
        acc_frames: list = []
        acc.push_frame = AsyncMock(side_effect=lambda f, d=FrameDirection.DOWNSTREAM: acc_frames.append(f))

        tracker.start()
        turn = tracker.stop(vad=True, now=10.0)
        await acc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await acc.process_frame(
            InputAudioRawFrame(audio=b"\x01\x02" * 1600, sample_rate=16000, num_channels=1),
            FrameDirection.DOWNSTREAM,
        )
        stop = VADUserStoppedSpeakingFrame(stop_secs=0.7)
        stop.metadata[ORIGIN_KEY] = turn
        await acc.process_frame(stop, FrameDirection.DOWNSTREAM)

        ctx_frames = [f for f in acc_frames if isinstance(f, LLMContextFrame)]
        self.assertEqual(len(ctx_frames), 1)
        self.assertIs(ctx_frames[0].metadata.get(ORIGIN_KEY), turn)

        # Also verify CascadeBackgroundSpeechGate preserves turn_origin even when ctx lacks ORIGIN_KEY.
        fake_eval = SimpleNamespace(
            enabled=True,
            evaluate=AsyncMock(
                return_value=BackgroundSpeechDecision(
                    should_respond=True,
                    addressed_probability=0.95,
                    background_probability=0.05,
                    latency_ms=10,
                    reason="addressed",
                )
            ),
        )
        gate = CascadeBackgroundSpeechGate(fake_eval)
        gate_out: list = []
        gate.push_frame = AsyncMock(side_effect=lambda f, d=FrameDirection.DOWNSTREAM: gate_out.append(f))
        await gate.process_frame(stop, FrameDirection.DOWNSTREAM)
        raw_ctx = LLMContextFrame(LLMContext(messages=[{"role": "user", "content": "Hi Meera"}]))
        await gate.process_frame(raw_ctx, FrameDirection.DOWNSTREAM)
        out_ctx = [f for f in gate_out if isinstance(f, LLMContextFrame)]
        self.assertEqual(len(out_ctx), 1)
        self.assertIs(out_ctx[0].metadata.get(ORIGIN_KEY), turn)

    async def test_async_tts_closing_after_llm_end_records_ok_and_emits_turn_ttfb(self) -> None:
        """Async TTS services emit audio + TTSStoppedFrame after LLMFullResponseEndFrame passes through."""
        from diagnostic_buffer import TURN_LATENCY_RECORDS
        from pipecat.frames.frames import LLMFullResponseEndFrame, TTSStoppedFrame
        from processors.turn_telemetry import ORIGIN_KEY, ServerAudioTimingProcessor
        from turn_telemetry import TurnTracker

        tracker = TurnTracker("e2e-async-tts-order", "tts-llm-stt", vad_stop_padding_ms=250)
        tracker.start()
        turn = tracker.stop(vad=True, now=10.0)
        proc = ServerAudioTimingProcessor(emit_turn_ttfb=True)
        emitted: list = []
        proc.push_frame = AsyncMock(side_effect=lambda f, d=FrameDirection.DOWNSTREAM: emitted.append(f))

        # 1. LLMFullResponseEndFrame arrives BEFORE audio (async TTS worker still synthesizing)
        llm_end = LLMFullResponseEndFrame()
        llm_end.metadata[ORIGIN_KEY] = turn
        await proc.process_frame(llm_end, FrameDirection.DOWNSTREAM)
        self.assertIsNone(turn.status)

        # 2. First audio frame arrives -> sets first_audio & emits turn_ttfb
        audio = TTSAudioRawFrame(_pcm_constant(3000, 20.0), 24000, 1)
        audio.metadata[ORIGIN_KEY] = turn
        audio.metadata["response_id"] = "resp-async-1"
        await proc.process_frame(audio, FrameDirection.DOWNSTREAM)

        # 3. TTSStoppedFrame finishes the utterance -> closes turn as "ok" (not "abandoned")
        stopped = TTSStoppedFrame()
        stopped.metadata[ORIGIN_KEY] = turn
        await proc.process_frame(stopped, FrameDirection.DOWNSTREAM)

        self.assertEqual(turn.status, "ok")
        ttfb_msgs = [
            f.message["data"]["payload"]
            for f in emitted
            if isinstance(f, OutputTransportMessageUrgentFrame)
            and isinstance(f.message, dict)
            and f.message.get("data", {}).get("payload", {}).get("type") == "turn_ttfb"
        ]
        self.assertEqual(len(ttfb_msgs), 1)
        self.assertEqual(ttfb_msgs[0]["response_id"], "resp-async-1")
        records = [
            r for r in TURN_LATENCY_RECORDS
            if r["session_id"] == "e2e-async-tts-order" and r["turn_id"] == turn.turn_id
        ]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "ok")

    async def test_noise_vad_stop_before_synthetic_llm_run_does_not_inflate_turn_ttfb(self) -> None:
        """A noise VAD stop with no transcript followed by LLMRunFrame must stay unattributed."""
        from pipecat.frames.frames import (
            EndFrame,
            LLMContextFrame,
            LLMFullResponseEndFrame,
            LLMFullResponseStartFrame,
            LLMRunFrame,
        )
        from pipecat.pipeline.pipeline import Pipeline
        from pipecat.pipeline.runner import PipelineRunner
        from pipecat.pipeline.task import PipelineParams, PipelineTask
        from pipecat.processors.aggregators.llm_context import LLMContext
        from pipecat.processors.aggregators.llm_response_universal import (
            LLMContextAggregatorPair,
            LLMUserAggregatorParams,
        )
        from pipecat.processors.frame_processor import FrameProcessor
        from processors.turn_telemetry import (
            ORIGIN_KEY,
            ServerAudioTimingProcessor,
            TurnBoundaryProcessor,
            TurnOriginMixin,
            UserContextOriginBinder,
        )
        from turn_telemetry import TurnTracker

        class _BaseLLM(FrameProcessor):
            def __init__(self):
                super().__init__()
                self.seen_origins = []

            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, LLMContextFrame):
                    self.seen_origins.append(frame.metadata.get(ORIGIN_KEY))
                    await self.push_frame(LLMFullResponseStartFrame())
                    await self.push_frame(TextFrame(text="Welcome!"))
                    await self.push_frame(LLMFullResponseEndFrame())
                else:
                    await self.push_frame(frame, direction)

        class _FakeLLM(TurnOriginMixin, _BaseLLM):
            pass

        class _BaseTTS(FrameProcessor):
            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, TextFrame):
                    await self.push_frame(TTSAudioRawFrame(_pcm_constant(2000, 20.0), 24000, 1))
                    await self.push_frame(TTSStoppedFrame())
                else:
                    await self.push_frame(frame, direction)

        class _FakeTTS(TurnOriginMixin, _BaseTTS):
            pass

        emitted_turn_ttfb: list[dict] = []

        class _Sink(FrameProcessor):
            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, OutputTransportMessageUrgentFrame) and isinstance(frame.message, dict):
                    payload = frame.message.get("data", {}).get("payload", {})
                    if payload.get("type") == "turn_ttfb":
                        emitted_turn_ttfb.append(payload)
                await self.push_frame(frame, direction)

        tracker = TurnTracker("e2e-noise-greeting", "tts-llm-stt", vad_stop_padding_ms=250)
        context = LLMContext(messages=[{"role": "user", "content": "Say hello."}])
        agg = LLMContextAggregatorPair(
            context,
            user_params=LLMUserAggregatorParams(
                vad_analyzer=None,
                user_turn_strategies=agent.build_cascade_user_turn_strategies(smart_turn_stop_secs=0.3),
            ),
        )
        llm, tts = _FakeLLM(), _FakeTTS()
        llm._turn_tracker = tracker
        tts._turn_tracker = tracker

        pipeline = Pipeline([
            TurnBoundaryProcessor(tracker),
            agg.user(),
            UserContextOriginBinder(),
            llm,
            tts,
            agg.assistant(),
            ServerAudioTimingProcessor(emit_turn_ttfb=True),
            _Sink(),
        ])
        task = PipelineTask(
            pipeline,
            enable_rtvi=False,
            params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=24000),
        )

        async def _drive():
            await asyncio.sleep(0.05)
            # Noise/cough trips VAD with NO transcript, then synthetic LLMRunFrame fires later.
            await task.queue_frame(VADUserStartedSpeakingFrame())
            await task.queue_frame(VADUserStoppedSpeakingFrame(stop_secs=0.25))
            await asyncio.sleep(0.15)
            await task.queue_frame(LLMRunFrame())
            await asyncio.sleep(0.10)
            await task.queue_frame(EndFrame())

        await asyncio.gather(PipelineRunner(handle_sigint=False).run(task), _drive())
        self.assertEqual(len(llm.seen_origins), 1)
        self.assertIsNone(llm.seen_origins[0])
        self.assertEqual(emitted_turn_ttfb, [])

    async def test_tool_call_followup_turn_preserves_origin_and_emits_turn_ttfb(self) -> None:
        """Cascade tool-call turn keeps Turn#1 across upstream LLMAssistantAggregator follow-up and blocks interrupted tools."""
        from diagnostic_buffer import TURN_LATENCY_RECORDS
        from pipecat.frames.frames import (
            EndFrame,
            FunctionCallInProgressFrame,
            FunctionCallResultFrame,
            FunctionCallsStartedFrame,
            FunctionCallFromLLM,
            InterruptionFrame,
            LLMContextFrame,
            LLMFullResponseEndFrame,
            LLMFullResponseStartFrame,
            TranscriptionFrame,
        )
        from pipecat.pipeline.pipeline import Pipeline
        from pipecat.pipeline.runner import PipelineRunner
        from pipecat.pipeline.task import PipelineParams, PipelineTask
        from pipecat.processors.aggregators.llm_context import LLMContext
        from pipecat.processors.aggregators.llm_response_universal import (
            LLMContextAggregatorPair,
            LLMUserAggregatorParams,
        )
        from pipecat.processors.frame_processor import FrameProcessor
        from processors.turn_telemetry import (
            ORIGIN_KEY,
            ServerAudioTimingProcessor,
            TurnBoundaryProcessor,
            TurnOriginMixin,
            UserContextOriginBinder,
        )
        from turn_telemetry import TurnTracker

        class _BaseToolLLM(FrameProcessor):
            def __init__(self):
                super().__init__()
                self.seen_calls: list[tuple[FrameDirection, object]] = []
                self._step = 0

            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, LLMContextFrame):
                    origin = frame.metadata.get(ORIGIN_KEY)
                    self.seen_calls.append((direction, origin))
                    self._step += 1
                    if self._step == 1:
                        # Turn 1 initial call: invoke tool lookup_account (no spoken audio yet)
                        fc = FunctionCallFromLLM(
                            function_name="lookup_account",
                            tool_call_id="call-t1",
                            arguments={"id": "42"},
                            context=frame.context,
                        )
                        await self.push_frame(LLMFullResponseStartFrame())
                        await self.push_frame(FunctionCallsStartedFrame(function_calls=[fc]))
                        await self.push_frame(
                            FunctionCallInProgressFrame(
                                function_name="lookup_account",
                                tool_call_id="call-t1",
                                arguments={"id": "42"},
                            )
                        )
                        await self.push_frame(LLMFullResponseEndFrame())
                        await asyncio.sleep(0.05)
                        await self.push_frame(
                            FunctionCallResultFrame(
                                function_name="lookup_account",
                                tool_call_id="call-t1",
                                arguments={"id": "42"},
                                result={"balance": 8500},
                                run_llm=True,
                            )
                        )
                    elif self._step == 2:
                        # Turn 1 follow-up (UPSTREAM from LLMAssistantAggregator): speak final answer!
                        await self.push_frame(LLMFullResponseStartFrame())
                        tf = TextFrame(text="Your overdue balance is 8500 rupees.")
                        tf.response_id = "resp-tool-1"
                        await self.push_frame(tf)
                        await self.push_frame(LLMFullResponseEndFrame())
                    elif self._step == 3:
                        # Turn 2 interrupted tool: emit in-progress then let caller barge in before result
                        fc2 = FunctionCallFromLLM(
                            function_name="slow_lookup",
                            tool_call_id="call-t2-int",
                            arguments={},
                            context=frame.context,
                        )
                        await self.push_frame(LLMFullResponseStartFrame())
                        await self.push_frame(FunctionCallsStartedFrame(function_calls=[fc2]))
                        await self.push_frame(
                            FunctionCallInProgressFrame(
                                function_name="slow_lookup",
                                tool_call_id="call-t2-int",
                                arguments={},
                            )
                        )
                        await self.push_frame(LLMFullResponseEndFrame())
                else:
                    await self.push_frame(frame, direction)

        class _FakeToolLLM(TurnOriginMixin, _BaseToolLLM):
            pass

        class _BaseTTS(FrameProcessor):
            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, TextFrame):
                    af = TTSAudioRawFrame(_pcm_constant(3000, 20.0), 24000, 1)
                    if getattr(frame, "response_id", None):
                        af.metadata["response_id"] = frame.response_id
                    await self.push_frame(af)
                    await self.push_frame(TTSStoppedFrame())
                else:
                    await self.push_frame(frame, direction)

        class _FakeTTS(TurnOriginMixin, _BaseTTS):
            pass

        emitted_turn_ttfb: list[dict] = []

        class _Sink(FrameProcessor):
            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, OutputTransportMessageUrgentFrame) and isinstance(frame.message, dict):
                    payload = frame.message.get("data", {}).get("payload", {})
                    if payload.get("type") == "turn_ttfb":
                        emitted_turn_ttfb.append(payload)
                await self.push_frame(frame, direction)

        tracker = TurnTracker("e2e-tool-ttfb", "tts-llm-stt", vad_stop_padding_ms=250)
        context = LLMContext(messages=[])
        agg = LLMContextAggregatorPair(
            context,
            user_params=LLMUserAggregatorParams(
                vad_analyzer=None,
                user_turn_strategies=agent.build_cascade_user_turn_strategies(smart_turn_stop_secs=0.3),
            ),
        )
        llm, tts = _FakeToolLLM(), _FakeTTS()
        llm._turn_tracker = tracker
        tts._turn_tracker = tracker

        pipeline = Pipeline([
            TurnBoundaryProcessor(tracker),
            agg.user(),
            UserContextOriginBinder(),
            llm,
            tts,
            agg.assistant(),
            ServerAudioTimingProcessor(emit_turn_ttfb=True),
            _Sink(),
        ])
        task = PipelineTask(
            pipeline,
            enable_rtvi=False,
            params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=24000),
        )

        async def _drive():
            await asyncio.sleep(0.05)
            # Turn 1: user asks question -> tool call -> upstream follow-up -> spoken answer!
            await task.queue_frame(VADUserStartedSpeakingFrame())
            await task.queue_frame(
                InputAudioRawFrame(audio=_pcm_constant(2000, 100.0, 16000), sample_rate=16000, num_channels=1)
            )
            await task.queue_frame(VADUserStoppedSpeakingFrame(stop_secs=0.25))
            await task.queue_frame(
                TranscriptionFrame(text="What is my balance?", user_id="u", timestamp="2026-12-11T00:00:00Z", finalized=True)
            )
            for _ in range(25):
                await task.queue_frame(
                    InputAudioRawFrame(audio=_pcm_constant(0, 20.0, 16000), sample_rate=16000, num_channels=1)
                )
                await asyncio.sleep(0.025)
                if len(emitted_turn_ttfb) >= 1:
                    break
            await asyncio.sleep(0.05)

            # Turn 2: triggers tool then gets interrupted BEFORE tool completes; late upstream
            # tool context must NOT re-bind Turn 2 or emit turn_ttfb!
            await task.queue_frame(VADUserStartedSpeakingFrame())
            await task.queue_frame(
                InputAudioRawFrame(audio=_pcm_constant(2000, 100.0, 16000), sample_rate=16000, num_channels=1)
            )
            await task.queue_frame(VADUserStoppedSpeakingFrame(stop_secs=0.25))
            await task.queue_frame(
                TranscriptionFrame(text="Check something else", user_id="u", timestamp="2026-12-11T00:00:02Z", finalized=True)
            )
            for _ in range(20):
                await task.queue_frame(
                    InputAudioRawFrame(audio=_pcm_constant(0, 20.0, 16000), sample_rate=16000, num_channels=1)
                )
                await asyncio.sleep(0.025)
                if len(llm.seen_calls) >= 3:
                    break
            await task.queue_frame(InterruptionFrame())
            await asyncio.sleep(0.05)
            await task.queue_frame(EndFrame())

        await asyncio.gather(PipelineRunner(handle_sigint=False).run(task), _drive())

        # Call 1 (DOWNSTREAM) and Call 2 (UPSTREAM post-tool follow-up) BOTH carry Turn#1!
        self.assertGreaterEqual(len(llm.seen_calls), 2)
        self.assertEqual(llm.seen_calls[0][0], FrameDirection.DOWNSTREAM)
        self.assertEqual(llm.seen_calls[1][0], FrameDirection.UPSTREAM)
        self.assertIsNotNone(llm.seen_calls[0][1])
        self.assertIs(llm.seen_calls[1][1], llm.seen_calls[0][1])
        self.assertEqual(llm.seen_calls[1][1].turn_id, 1)

        # Turn 1 emitted ONE real turn_ttfb covering tool wait + TTS, and closed as "ok"!
        self.assertEqual(len(emitted_turn_ttfb), 1)
        self.assertEqual(emitted_turn_ttfb[0]["turn_id"], 1)
        self.assertEqual(emitted_turn_ttfb[0]["response_id"], "resp-tool-1")
        self.assertGreaterEqual(emitted_turn_ttfb[0]["value"], 0.30)

        t1_records = [
            r for r in TURN_LATENCY_RECORDS
            if r["session_id"] == "e2e-tool-ttfb" and r["stage"] == "turn" and r["turn_id"] == 1
        ]
        self.assertEqual(len(t1_records), 1)
        self.assertEqual(t1_records[0]["status"], "ok")


class TestCascadeEmptyFlushAndPrefillShield(unittest.IsolatedAsyncioTestCase):
    def test_user_turn_stop_timeout_bounds(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CASCADE_USER_TURN_STOP_TIMEOUT_SECS", None)
            self.assertAlmostEqual(agent.resolve_cascade_user_turn_stop_timeout_secs(), 1.8)
        with patch.dict(os.environ, {"CASCADE_USER_TURN_STOP_TIMEOUT_SECS": "0.1"}):
            self.assertAlmostEqual(agent.resolve_cascade_user_turn_stop_timeout_secs(), 1.0)
        with patch.dict(os.environ, {"CASCADE_USER_TURN_STOP_TIMEOUT_SECS": "12.0"}):
            self.assertAlmostEqual(agent.resolve_cascade_user_turn_stop_timeout_secs(), 5.0)
        with patch.dict(os.environ, {"CASCADE_USER_TURN_STOP_TIMEOUT_SECS": "abc"}):
            self.assertAlmostEqual(agent.resolve_cascade_user_turn_stop_timeout_secs(), 1.8)
        for bad in ("nan", "NaN", "-nan", "inf", "-inf"):
            with patch.dict(os.environ, {"CASCADE_USER_TURN_STOP_TIMEOUT_SECS": bad}):
                self.assertAlmostEqual(agent.resolve_cascade_user_turn_stop_timeout_secs(), 1.8)

        # Explicit non-finite or unbounded prefill_shield_secs / arm() are clamped or ignored.
        s_nan = agent.build_cascade_user_turn_strategies(prefill_shield_secs=float("nan"))
        self.assertAlmostEqual(s_nan.start[0]._prefill_shield_secs, agent.DEFAULT_CASCADE_PREFILL_VAD_SHIELD_SECS)
        s_inf = agent.build_cascade_user_turn_strategies(prefill_shield_secs=float("inf"))
        self.assertAlmostEqual(s_inf.start[0]._prefill_shield_secs, agent.DEFAULT_CASCADE_PREFILL_VAD_SHIELD_SECS)
        s_big = agent.build_cascade_user_turn_strategies(prefill_shield_secs=99.0)
        self.assertAlmostEqual(s_big.start[0]._prefill_shield_secs, agent._MAX_CASCADE_PREFILL_VAD_SHIELD_SECS)
        self.assertIs(type(s_nan.start[0]), type(s_big.start[0]))
        self.assertIs(type(s_nan.stop[0]), type(s_big.stop[0]))
        self.assertEqual(s_big.start[0].arm(float("inf")), 0)
        self.assertEqual(s_big.start[0].arm(float("nan")), 0)
        self.assertFalse(s_big.start[0].is_shielded())

    def test_pcm16_peak_handles_silence_odd_bytes_and_full_scale(self) -> None:
        import struct

        self.assertEqual(agent._pcm16_peak(b""), 0)
        self.assertEqual(agent._pcm16_peak(b"\xff"), 0)
        self.assertEqual(agent._pcm16_peak(b"\x00\x00\x00\x00"), 0)
        self.assertEqual(agent._pcm16_peak(struct.pack("<h", -32768) + b"\x7f"), 32768)
        self.assertEqual(agent._pcm16_peak(struct.pack("<hh", -450, 1200)), 1200)

    async def test_prefill_shield_suppresses_raw_vad_allows_transcription_and_expires(self) -> None:
        from pipecat.frames.frames import (
            BotStartedSpeakingFrame,
            FunctionCallResultFrame,
            FunctionCallsStartedFrame,
            FunctionCallFromLLM,
            TranscriptionFrame,
            VADUserStartedSpeakingFrame,
        )
        from pipecat.turns.user_start import VADUserTurnStartStrategy

        strategies = agent.build_cascade_user_turn_strategies(prefill_shield_secs=0.08)
        vad_strat, tx_strat = strategies.start[0], strategies.start[1]
        self.assertIsInstance(vad_strat, VADUserTurnStartStrategy)

        vad_fired: list[int] = []
        tx_fired: list[int] = []

        async def _rec_vad(*_a, **_kw):
            vad_fired.append(1)

        async def _rec_tx(*_a, **_kw):
            tx_fired.append(1)

        vad_strat.report_user_turn_started = _rec_vad
        tx_strat.report_user_turn_started = _rec_tx

        # 1. Tool call arms shield; raw VAD noise is suppressed, real transcription still fires.
        await vad_strat.process_frame(
            FunctionCallsStartedFrame(
                function_calls=[FunctionCallFromLLM("SearchTool", "c1", {}, None)]
            )
        )
        await vad_strat.process_frame(VADUserStartedSpeakingFrame())
        self.assertEqual(len(vad_fired), 0)
        await tx_strat.process_frame(TranscriptionFrame(text="hello", user_id="u", timestamp=""))
        self.assertEqual(len(tx_fired), 1)

        # 2. BotStartedSpeakingFrame immediately clears shield for instant barge-in.
        await vad_strat.process_frame(
            FunctionCallResultFrame("SearchTool", "c1", {}, {"flights": []})
        )
        self.assertTrue(vad_strat.is_shielded())
        await vad_strat.process_frame(BotStartedSpeakingFrame())
        self.assertFalse(vad_strat.is_shielded())
        await vad_strat.process_frame(VADUserStartedSpeakingFrame())
        self.assertEqual(len(vad_fired), 1)

        # 3. Cycle-2 arm expires automatically after hard ceiling even if clear() is never called.
        vad_strat.arm(0.05)
        self.assertTrue(vad_strat.is_shielded())
        await asyncio.sleep(0.07)
        self.assertFalse(vad_strat.is_shielded())
        await vad_strat.process_frame(VADUserStartedSpeakingFrame())
        self.assertEqual(len(vad_fired), 2)

        # 4. Disabled shield (0.0) never suppresses raw VAD.
        disabled = agent.build_cascade_user_turn_strategies(prefill_shield_secs=0.0).start[0]
        disabled_fired: list[int] = []
        disabled.report_user_turn_started = lambda *_a, **_kw: asyncio.sleep(0, result=disabled_fired.append(1))
        disabled.arm()
        await disabled.process_frame(VADUserStartedSpeakingFrame())
        self.assertEqual(len(disabled_fired), 1)

    async def test_empty_flush_watchdog_warns_ignores_silence_and_reconnects_after_three_audible(self) -> None:
        svc = agent.CustomGeminiTranscribeLiveService(api_key="k", is_ai_studio=True)
        svc._empty_flush_timeout_secs = 0.02
        svc.push_frame = AsyncMock()
        warnings: list[str] = []

        recv_task = asyncio.create_task(asyncio.sleep(10))
        svc._active_receive_task = recv_task
        sink_id = agent.logger.add(lambda msg: warnings.append(str(msg)), level="WARNING")
        try:
            # Low-amplitude burst (peak < 300) logs WARNING but does NOT count toward reconnect.
            for i in range(4):
                svc._flush_seq = i + 1
                await svc._watch_empty_flush(svc._flush_seq, vad_dur=1.2, turn_bytes=38400, turn_peak=40, saw_interim=False)
            self.assertEqual(svc._consecutive_empty_audible_flushes, 0)
            self.assertFalse(recv_task.cancelled())

            # Short audible burst (< 0.8s) logs WARNING but does NOT count toward reconnect.
            svc._flush_seq = 10
            await svc._watch_empty_flush(10, vad_dur=0.25, turn_bytes=8000, turn_peak=2500, saw_interim=False)
            self.assertEqual(svc._consecutive_empty_audible_flushes, 0)

            # Three consecutive audible >= 0.8s empty flushes cancel _active_receive_task to reconnect.
            for seq in (11, 12, 13):
                svc._flush_seq = seq
                await svc._watch_empty_flush(seq, vad_dur=1.5, turn_bytes=48000, turn_peak=4000, saw_interim=False)
            await asyncio.sleep(0)
            self.assertTrue(recv_task.cancelled())
            self.assertEqual(svc._consecutive_empty_audible_flushes, 0)
            self.assertTrue(any("peak_s16le=4000" in w for w in warnings))
            self.assertTrue(any("forcing stream reconnect" in w for w in warnings))

            # Cancelled / stale token does NOT log or increment.
            before = len(warnings)
            svc._flush_seq = 20
            task = asyncio.create_task(svc._watch_empty_flush(20, 1.5, 48000, 4000, False))
            svc._empty_flush_watchdog_task = task
            svc._cancel_empty_flush_watchdog()
            await asyncio.sleep(0.04)
            self.assertEqual(len(warnings), before)
        finally:
            agent.logger.remove(sink_id)
            if not recv_task.done():
                recv_task.cancel()
                await asyncio.gather(recv_task, return_exceptions=True)

    async def test_prefill_shield_races_cancel_frames_and_handle_user_turn_started(self) -> None:
        from pipecat.frames.frames import (
            EndFrame,
            FunctionCallCancelFrame,
            FunctionCallFromLLM,
            FunctionCallResultFrame,
            FunctionCallsStartedFrame,
            InterruptionFrame,
        )

        strategies = agent.build_cascade_user_turn_strategies(prefill_shield_secs=1.5)
        vad_strat = strategies.start[0]

        # 1. Mid-tool race: LLM _process_context returns while tool task is in flight and
        # FunctionCallsStartedFrame already reached vad_strat -> shield MUST stay armed.
        t1 = vad_strat.arm()
        await vad_strat.process_frame(
            FunctionCallsStartedFrame(function_calls=[FunctionCallFromLLM("Search", "tc-1", {}, None)])
        )
        vad_strat.clear_prefill(t1, llm_tools_idle=False)
        self.assertTrue(vad_strat.is_shielded())
        self.assertIn("tc-1", vad_strat._active_tools)

        # Even if llm_tools_idle=True, stale token t1 cannot wipe newer arm from FunctionCallsStartedFrame.
        vad_strat.clear_prefill(t1, llm_tools_idle=True)
        self.assertTrue(vad_strat.is_shielded())

        # 2. Overlapping calls A & B: A's clear_prefill cannot wipe B's shield.
        vad_strat.clear()
        ta = vad_strat.arm()
        tb = vad_strat.arm()
        vad_strat.clear_prefill(ta, llm_tools_idle=True)
        self.assertTrue(vad_strat.is_shielded())
        vad_strat.clear_prefill(tb, llm_tools_idle=True)
        self.assertFalse(vad_strat.is_shielded())

        # 3. Inverse FunctionCallResultFrame race: fast follow-up completes before upstream result arrives.
        await vad_strat.process_frame(
            FunctionCallsStartedFrame(function_calls=[FunctionCallFromLLM("Search", "tc-2", {}, None)])
        )
        t_followup = vad_strat.arm()
        vad_strat.clear_prefill(t_followup, llm_tools_idle=True)
        self.assertFalse(vad_strat.is_shielded())
        await vad_strat.process_frame(
            FunctionCallResultFrame("Search", "tc-2", {}, {"ok": True})
        )
        self.assertFalse(vad_strat.is_shielded())

        # 4. FunctionCallCancelFrame(run_llm=False) after InterruptionFrame must NOT re-arm.
        await vad_strat.process_frame(
            FunctionCallsStartedFrame(function_calls=[FunctionCallFromLLM("Search", "tc-3", {}, None)])
        )
        await vad_strat.process_frame(InterruptionFrame())
        self.assertFalse(vad_strat.is_shielded())
        await vad_strat.process_frame(
            FunctionCallCancelFrame("Search", "tc-3", run_llm=False)
        )
        self.assertFalse(vad_strat.is_shielded())

        # 5. FunctionCallCancelFrame(run_llm=True) on active tool (timeout) DOES re-arm.
        await vad_strat.process_frame(
            FunctionCallsStartedFrame(function_calls=[FunctionCallFromLLM("Search", "tc-4", {}, None)])
        )
        await vad_strat.process_frame(
            FunctionCallCancelFrame("Search", "tc-4", run_llm=True)
        )
        self.assertTrue(vad_strat.is_shielded())

        # 6. FunctionCallResultFrame with result=None or run_llm=False clears without re-arming.
        vad_strat.clear()
        await vad_strat.process_frame(
            FunctionCallsStartedFrame(function_calls=[FunctionCallFromLLM("Search", "tc-5", {}, None)])
        )
        await vad_strat.process_frame(FunctionCallResultFrame("Search", "tc-5", {}, None))
        self.assertFalse(vad_strat.is_shielded())

        await vad_strat.process_frame(
            FunctionCallsStartedFrame(function_calls=[FunctionCallFromLLM("Search", "tc-6", {}, None)])
        )
        await vad_strat.process_frame(FunctionCallResultFrame("Search", "tc-6", {}, {"ok": 1}, run_llm=False))
        self.assertFalse(vad_strat.is_shielded())

        # 7. handle_user_turn_started() and EndFrame clear the shield.
        vad_strat.arm()
        await vad_strat.handle_user_turn_started()
        self.assertFalse(vad_strat.is_shielded())
        vad_strat.arm()
        await vad_strat.process_frame(EndFrame())
        self.assertFalse(vad_strat.is_shielded())

    async def test_shielded_short_finalized_barge_in_avoids_stt_fallback_delay(self) -> None:
        from pipecat.audio.turn.base_turn_analyzer import EndOfTurnState
        from pipecat.frames.frames import (
            EndFrame,
            LLMContextFrame,
            STTMetadataFrame,
            TranscriptionFrame,
            VADUserStartedSpeakingFrame,
            VADUserStoppedSpeakingFrame,
        )
        from pipecat.pipeline.pipeline import Pipeline
        from pipecat.pipeline.runner import PipelineRunner
        from pipecat.pipeline.task import PipelineTask
        from pipecat.processors.aggregators.llm_context import LLMContext
        from pipecat.processors.aggregators.llm_response_universal import (
            LLMContextAggregatorPair,
            LLMUserAggregatorParams,
        )
        from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

        strategies = agent.build_cascade_user_turn_strategies(
            smart_turn_stop_secs=0.3, prefill_shield_secs=2.5
        )
        vad_strat = strategies.start[0]
        stop_strat = strategies.stop[0]
        stop_strat._turn_analyzer.analyze_end_of_turn = AsyncMock(
            return_value=(EndOfTurnState.COMPLETE, None)
        )
        stop_strat._turn_analyzer.append_audio = MagicMock(return_value=EndOfTurnState.INCOMPLETE)

        seen_context_times: list[float] = []
        seen_tx_time: list[float] = []

        class _Recorder(FrameProcessor):
            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, LLMContextFrame) and direction == FrameDirection.DOWNSTREAM:
                    seen_context_times.append(time.monotonic())
                await self.push_frame(frame, direction)

        pair = LLMContextAggregatorPair(
            LLMContext(messages=[]),
            user_params=LLMUserAggregatorParams(
                vad_analyzer=None,
                user_turn_strategies=strategies,
            ),
        )
        task = PipelineTask(Pipeline([pair.user(), _Recorder()]))
        runner = PipelineRunner(handle_sigint=False)

        async def _drive():
            try:
                await asyncio.sleep(0.05)
                await task.queue_frame(STTMetadataFrame(service_name="stt", ttfs_p99_latency=1.2))
                await asyncio.sleep(0.02)
                vad_strat.arm()
                await task.queue_frame(VADUserStartedSpeakingFrame(start_secs=0.2))
                await asyncio.sleep(0.04)
                await task.queue_frame(VADUserStoppedSpeakingFrame(stop_secs=0.25))
                await asyncio.sleep(0.05)
                seen_tx_time.append(time.monotonic())
                await task.queue_frame(
                    TranscriptionFrame(text="Stop please", user_id="u", timestamp="", finalized=True)
                )
                await asyncio.sleep(0.25)
                # Shield must also be cleared after the transcript-driven turn started.
                self.assertFalse(vad_strat.is_shielded())
            finally:
                await task.queue_frame(EndFrame())

        await asyncio.wait_for(asyncio.gather(runner.run(task), _drive()), timeout=5.0)
        self.assertTrue(seen_context_times, "LLMContextFrame was not emitted")
        delay = seen_context_times[-1] - seen_tx_time[0]
        self.assertLess(delay, 0.25, f"Expected immediate finalize, got {delay:.3f}s delay")

    async def test_empty_flush_watchdog_shutdown_disconnected_early_final_and_rapid_repeat(self) -> None:
        import struct
        from types import SimpleNamespace
        from pipecat.frames.frames import (
            AudioRawFrame,
            VADUserStartedSpeakingFrame,
            VADUserStoppedSpeakingFrame,
        )
        from pipecat.processors.frame_processor import FrameDirection

        # 1. Disconnected stream: no warnings, no counter increment.
        svc = agent.CustomGeminiTranscribeLiveService(api_key="k", is_ai_studio=True)
        svc._empty_flush_timeout_secs = 0.02
        svc.push_frame = AsyncMock()
        warnings: list[str] = []
        sink_id = agent.logger.add(lambda msg: warnings.append(str(msg)), level="WARNING")
        try:
            await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
            svc._turn_vad_started_at = time.monotonic() - 1.2
            await svc.process_frame(
                AudioRawFrame(audio=struct.pack("<h", 4000) * 160, sample_rate=16000, num_channels=1),
                FrameDirection.DOWNSTREAM,
            )
            await svc.process_frame(VADUserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
            await asyncio.sleep(0.05)
            self.assertEqual(len(warnings), 0)
            self.assertEqual(svc._consecutive_empty_audible_flushes, 0)

            # 2. _shutdown_stream awaits active watchdog task immediately.
            wd = asyncio.create_task(asyncio.sleep(10))
            svc._empty_flush_watchdog_task = wd
            svc._streaming_task = None
            svc._client = None
            await svc._shutdown_stream()
            self.assertTrue(wd.done())

            # 3. E2E _streaming_worker: rapid deaf repeats (< timeout) reconnect and drain stale queue.
            svc2 = agent.CustomGeminiTranscribeLiveService(api_key="k", is_ai_studio=True)
            svc2._empty_flush_timeout_secs = 0.25
            connects = 0
            sent_per_conn: dict[int, list[str]] = {}
            second_conn_ready = asyncio.Event()

            class _FakeSession:
                def __init__(self, cid: int):
                    self.cid = cid
                    self.sent = sent_per_conn.setdefault(cid, [])

                async def send_realtime_input(self, **kwargs):
                    if kwargs.get("audio_stream_end"):
                        self.sent.append("end")
                    elif kwargs.get("audio") is not None:
                        self.sent.append("audio")

                async def receive(self):
                    if self.cid == 2:
                        second_conn_ready.set()
                    await asyncio.sleep(10)
                    yield SimpleNamespace()

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_a):
                    return False

            def _fake_connect(**_kw):
                nonlocal connects
                connects += 1
                return _FakeSession(connects)

            svc2._client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=_fake_connect)))
            svc2.push_frame = AsyncMock()
            svc2.stop_processing_metrics = AsyncMock()
            worker = asyncio.create_task(svc2._streaming_worker())
            try:
                await asyncio.sleep(0.03)
                loud = struct.pack("<h", 4000) * 160
                for _ in range(4):
                    await svc2.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
                    svc2._turn_vad_started_at = time.monotonic() - 1.2
                    await svc2.process_frame(
                        AudioRawFrame(audio=loud, sample_rate=16000, num_channels=1),
                        FrameDirection.DOWNSTREAM,
                    )
                    await svc2.process_frame(VADUserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
                    await asyncio.sleep(0.02)
                await asyncio.wait_for(second_conn_ready.wait(), timeout=1.0)
                self.assertGreaterEqual(connects, 2)
                self.assertEqual(sent_per_conn.get(2, []), [])
            finally:
                svc2._stopping = True
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

            # 4. Early final before VADUserStoppedSpeakingFrame -> watch_empty is False.
            svc3 = agent.CustomGeminiTranscribeLiveService(api_key="k", is_ai_studio=True)
            svc3.push_frame = AsyncMock()
            await svc3.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
            svc3._saw_final_this_turn = True
            svc3._turn_vad_started_at = time.monotonic() - 1.2
            await svc3.process_frame(
                AudioRawFrame(audio=struct.pack("<h", 4000) * 160, sample_rate=16000, num_channels=1),
                FrameDirection.DOWNSTREAM,
            )
            await svc3.process_frame(VADUserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
            items = []
            while not svc3._audio_queue.empty():
                items.append(svc3._audio_queue.get_nowait())
            flushes = [it for it in items if isinstance(it, agent._AudioStreamEnd)]
            self.assertEqual(len(flushes), 1)
            self.assertFalse(flushes[0].watch_empty)

            # 5. Late prior-turn final does NOT cancel Turn 2 watchdog or reset consecutive counter.
            svc4 = agent.CustomGeminiTranscribeLiveService(api_key="k", is_ai_studio=True)
            svc4._empty_flush_timeout_secs = 0.08
            svc4._consecutive_empty_audible_flushes = 2
            svc4._pending_prior_final_deadlines.append(time.time() + 5.0)
            turn2_recv_queue: asyncio.Queue = asyncio.Queue()
            turn2_connects = 0
            turn2_second = asyncio.Event()

            class _LatePriorSession:
                def __init__(self, cid: int):
                    self.cid = cid

                async def send_realtime_input(self, **_kw):
                    pass

                async def receive(self):
                    if self.cid == 2:
                        turn2_second.set()
                        await asyncio.sleep(10)
                    while True:
                        item = await turn2_recv_queue.get()
                        yield item

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_a):
                    return False

            def _lp_connect(**_kw):
                nonlocal turn2_connects
                turn2_connects += 1
                return _LatePriorSession(turn2_connects)

            svc4._client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=_lp_connect)))
            svc4.push_frame = AsyncMock()
            svc4.stop_processing_metrics = AsyncMock()
            w4 = asyncio.create_task(svc4._streaming_worker())
            try:
                await asyncio.sleep(0.03)
                # Simulate Turn 2 audible flush already armed while consecutive=2.
                svc4._consecutive_empty_audible_flushes = 2
                svc4._pending_prior_final_deadlines.append(time.time() + 5.0)
                await svc4.process_frame(
                    AudioRawFrame(audio=struct.pack("<h", 4000) * 160, sample_rate=16000, num_channels=1),
                    FrameDirection.DOWNSTREAM,
                )
                await svc4._audio_queue.put(
                    agent._AudioStreamEnd(vad_dur=1.2, turn_bytes=320, turn_peak=4000, saw_interim=False, watch_empty=True)
                )
                await asyncio.sleep(0.02)
                # Deliver late prior-turn final; it must be consumed without resetting watchdog/counter.
                await turn2_recv_queue.put(
                    SimpleNamespace(server_content=SimpleNamespace(input_transcription=SimpleNamespace(text="old turn")))
                )
                await asyncio.wait_for(turn2_second.wait(), timeout=1.0)
                self.assertEqual(turn2_connects, 2)
            finally:
                svc4._stopping = True
                w4.cancel()
                await asyncio.gather(w4, return_exceptions=True)
        finally:
            agent.logger.remove(sink_id)

    async def test_background_speech_gate_drops_unconfirmed_shielded_vad_before_cycle_2(self) -> None:
        from pipecat.frames.frames import (
            BotStartedSpeakingFrame,
            UserStartedSpeakingFrame,
            VADUserStartedSpeakingFrame,
            VADUserStoppedSpeakingFrame,
        )
        from pipecat.processors.frame_processor import FrameDirection
        from processors.background_speech_gate import CascadeBackgroundSpeechGate

        evaluator = MagicMock(enabled=True)
        chunks = iter([(b"\x11" * 320, 16000), (b"\x22" * 320, 16000)])
        gate = CascadeBackgroundSpeechGate(
            evaluator,
            get_recent_audio=lambda: next(chunks, (b"", 16000)),
            get_current_utterance_id=lambda: 1,
        )
        gate.push_frame = AsyncMock()

        # Shielded cough: VADStart + VADStop without UserStartedSpeakingFrame.
        await gate.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await gate.process_frame(VADUserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        self.assertEqual(len(gate._open_vad_segments), 1)

        # Next real VADStart drops stale unconfirmed cough segment.
        await gate.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        self.assertEqual(len(gate._open_vad_segments), 0)
        await gate.process_frame(UserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await gate.process_frame(VADUserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        self.assertEqual(len(gate._open_vad_segments), 1)
        self.assertEqual(gate._open_vad_segments[0][2], b"\x22" * 320)

        # BotStartedSpeakingFrame clears unconfirmed segments when turn was not confirmed.
        gate._user_turn_confirmed = False
        await gate.process_frame(BotStartedSpeakingFrame(), FrameDirection.UPSTREAM)
        self.assertEqual(len(gate._open_vad_segments), 0)
        self.assertFalse(gate._turn_open_in_aggregator)

    async def test_r2_delayed_tool_result_during_inflight_followup_and_interim_bargein(self) -> None:
        from pipecat.audio.turn.base_turn_analyzer import EndOfTurnState
        from pipecat.frames.frames import (
            EndFrame,
            FunctionCallFromLLM,
            FunctionCallResultFrame,
            FunctionCallsStartedFrame,
            InterimTranscriptionFrame,
            LLMContextFrame,
            STTMetadataFrame,
            TranscriptionFrame,
            VADUserStartedSpeakingFrame,
            VADUserStoppedSpeakingFrame,
        )
        from pipecat.pipeline.pipeline import Pipeline
        from pipecat.pipeline.runner import PipelineRunner
        from pipecat.pipeline.task import PipelineTask
        from pipecat.processors.aggregators.llm_context import LLMContext
        from pipecat.processors.aggregators.llm_response_universal import (
            LLMContextAggregatorPair,
            LLMUserAggregatorParams,
        )
        from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

        strategies = agent.build_cascade_user_turn_strategies(
            smart_turn_stop_secs=0.3, prefill_shield_secs=2.5
        )
        vad_strat = strategies.start[0]

        # 1. Delayed upstream FunctionCallResultFrame arriving while Call #2 is in-flight
        # must NOT bump _arm_gen or prevent Call #2's release_prefill from clearing on error.
        t1 = vad_strat.arm_prefill()
        await vad_strat.process_frame(
            FunctionCallsStartedFrame(function_calls=[FunctionCallFromLLM("Search", "tc-r2", {}, None)])
        )
        vad_strat.release_prefill(t1, llm_tools_idle=False)
        self.assertTrue(vad_strat.is_shielded())
        self.assertEqual(vad_strat._prefill_in_flight, 0)

        t2 = vad_strat.arm_prefill()
        await vad_strat.process_frame(
            FunctionCallResultFrame("Search", "tc-r2", {}, {"flights": []})
        )
        self.assertEqual(vad_strat._arm_gen, t2)
        vad_strat.release_prefill(t2, llm_tools_idle=True)
        self.assertFalse(vad_strat.is_shielded())
        self.assertEqual(vad_strat._prefill_in_flight, 0)

        # 2. Post-VAD-stop InterimTranscriptionFrame -> finalized TranscriptionFrame during
        # shield must NOT wipe _pre_start_vad_complete_until (no +950ms delay).
        stop_strat = strategies.stop[0]
        stop_strat._turn_analyzer.analyze_end_of_turn = AsyncMock(
            return_value=(EndOfTurnState.COMPLETE, None)
        )
        stop_strat._turn_analyzer.append_audio = MagicMock(return_value=EndOfTurnState.INCOMPLETE)
        seen_ctx: list[float] = []
        seen_final: list[float] = []

        class _Rec(FrameProcessor):
            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, LLMContextFrame) and direction == FrameDirection.DOWNSTREAM:
                    seen_ctx.append(time.monotonic())
                await self.push_frame(frame, direction)

        pair = LLMContextAggregatorPair(
            LLMContext(messages=[]),
            user_params=LLMUserAggregatorParams(vad_analyzer=None, user_turn_strategies=strategies),
        )
        task = PipelineTask(Pipeline([pair.user(), _Rec()]))
        runner = PipelineRunner(handle_sigint=False)

        async def _drive():
            try:
                await asyncio.sleep(0.05)
                await task.queue_frame(STTMetadataFrame(service_name="stt", ttfs_p99_latency=1.2))
                await asyncio.sleep(0.02)
                vad_strat.arm()
                await task.queue_frame(VADUserStartedSpeakingFrame(start_secs=0.2))
                await asyncio.sleep(0.04)
                await task.queue_frame(VADUserStoppedSpeakingFrame(stop_secs=0.25))
                await asyncio.sleep(0.04)
                await task.queue_frame(
                    InterimTranscriptionFrame(text="Stop", user_id="u", timestamp="")
                )
                await asyncio.sleep(0.04)
                seen_final.append(time.monotonic())
                await task.queue_frame(
                    TranscriptionFrame(text="Stop please", user_id="u", timestamp="", finalized=True)
                )
                await asyncio.sleep(0.25)
            finally:
                await task.queue_frame(EndFrame())

        await asyncio.wait_for(asyncio.gather(runner.run(task), _drive()), timeout=5.0)
        self.assertTrue(seen_ctx)
        self.assertLess(seen_ctx[-1] - seen_final[0], 0.25)

    async def test_r2_healthy_mid_sentence_pauses_with_prior_finals_do_not_reconnect(self) -> None:
        import struct
        from pipecat.frames.frames import (
            AudioRawFrame,
            VADUserStartedSpeakingFrame,
            VADUserStoppedSpeakingFrame,
        )
        from pipecat.processors.frame_processor import FrameDirection

        svc = agent.CustomGeminiTranscribeLiveService(api_key="k", is_ai_studio=True)
        svc._empty_flush_timeout_secs = 0.5
        recv_q: asyncio.Queue = asyncio.Queue()
        connects = 0

        class _Sess:
            async def send_realtime_input(self, **_kw):
                pass

            async def receive(self):
                while True:
                    yield await recv_q.get()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

        def _conn(**_kw):
            nonlocal connects
            connects += 1
            return _Sess()

        svc._client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=_conn)))
        svc.push_frame = AsyncMock()
        svc.stop_processing_metrics = AsyncMock()
        loud = struct.pack("<h", 4000) * 160
        worker = asyncio.create_task(svc._streaming_worker())
        try:
            await asyncio.sleep(0.03)
            for idx in range(1, 5):
                await svc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
                svc._turn_vad_started_at = time.monotonic() - 1.2
                await svc.process_frame(
                    AudioRawFrame(audio=loud, sample_rate=16000, num_channels=1),
                    FrameDirection.DOWNSTREAM,
                )
                await recv_q.put(
                    SimpleNamespace(
                        server_content=SimpleNamespace(
                            interim_input_transcription=SimpleNamespace(text=f"seg {idx}")
                        )
                    )
                )
                await asyncio.sleep(0.01)
                if idx > 1:
                    # Prior segment's final arrives while speaking the current segment (no Turn-2 watchdog yet).
                    await recv_q.put(
                        SimpleNamespace(
                            server_content=SimpleNamespace(
                                input_transcription=SimpleNamespace(text=f"Healthy segment {idx - 1}")
                            )
                        )
                    )
                    await asyncio.sleep(0.01)
                await svc.process_frame(VADUserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
                await asyncio.sleep(0.02)
            self.assertEqual(connects, 1)
            self.assertEqual(svc._consecutive_empty_audible_flushes, 0)
        finally:
            svc._stopping = True
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        # Also verify recv_task.cancelling() suppresses spurious watchdog creation on same tick.
        svc_c = agent.CustomGeminiTranscribeLiveService(api_key="k", is_ai_studio=True)
        rt = asyncio.create_task(asyncio.sleep(10))
        svc_c._active_receive_task = rt
        svc_c._consecutive_empty_audible_flushes = 2
        svc_c._pending_audible_flush_unresolved = True
        svc_c._arm_empty_flush_watchdog(
            agent._AudioStreamEnd(vad_dur=1.2, turn_bytes=320, turn_peak=4000, saw_interim=False, watch_empty=True)
        )
        self.assertTrue(rt.cancelling() > 0)
        self.assertIsNone(svc_c._empty_flush_watchdog_task)
        self.assertFalse(svc_c._pending_audible_flush_unresolved)
        await asyncio.gather(rt, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()

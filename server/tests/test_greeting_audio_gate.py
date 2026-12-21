import sys, os
server_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if server_dir not in sys.path:
    sys.path.insert(0, server_dir)
import unittest
import asyncio
import time
import numpy as np
from collections import deque

from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    BotStoppedSpeakingFrame,
    TTSStoppedFrame,
    InputTransportMessageFrame,
    LLMMessagesAppendFrame,
    LLMRunFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from agent_live import StartTriggerProcessor


class TestGreetingAudioGate(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pushed_frames = []
        self.interruption_count = 0

    def _make_processor(self, gate_mic_on_greeting: bool = True):
        processor = StartTriggerProcessor(
            language="en-US",
            gate_mic_on_greeting=gate_mic_on_greeting,
        )

        async def mock_push_frame(frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
            self.pushed_frames.append((frame, direction))

        async def mock_broadcast_interruption():
            self.interruption_count += 1

        processor.push_frame = mock_push_frame
        processor.broadcast_interruption = mock_broadcast_interruption
        return processor

    def _make_audio_frame(self, rms_amplitude: float, duration_ms: int = 20):
        num_samples = int(16 * duration_ms)
        if rms_amplitude <= 0:
            samples = np.zeros(num_samples, dtype=np.int16)
        else:
            peak = min(32767.0, rms_amplitude * np.sqrt(2.0))
            t = np.linspace(0, duration_ms / 1000.0, num_samples, endpoint=False)
            samples = (np.sin(2 * np.pi * 300 * t) * peak).astype(np.int16)
        return InputAudioRawFrame(
            audio=samples.tobytes(),
            num_channels=1,
            sample_rate=16000,
        )

    async def test_silence_suppressed_when_gated(self):
        processor = self._make_processor(gate_mic_on_greeting=True)
        self.assertTrue(processor._mic_gated)

        ambient_frame = self._make_audio_frame(rms_amplitude=150.0)
        for _ in range(5):
            await processor.process_frame(ambient_frame, FrameDirection.DOWNSTREAM)

        audio_pushed = [f for f, d in self.pushed_frames if isinstance(f, InputAudioRawFrame)]
        self.assertEqual(len(audio_pushed), 0)
        self.assertTrue(processor._mic_gated)

    async def test_normal_greeting_completion_via_bot_stopped_speaking(self):
        processor = self._make_processor(gate_mic_on_greeting=True)
        self.assertTrue(processor._mic_gated)

        bot_stop = BotStoppedSpeakingFrame()
        await processor.process_frame(bot_stop, FrameDirection.UPSTREAM)

        self.assertFalse(processor._mic_gated)

        ambient_frame = self._make_audio_frame(rms_amplitude=150.0)
        await processor.process_frame(ambient_frame, FrameDirection.DOWNSTREAM)

        audio_pushed = [f for f, d in self.pushed_frames if isinstance(f, InputAudioRawFrame)]
        self.assertEqual(len(audio_pushed), 1)

    async def test_normal_greeting_completion_via_tts_stopped(self):
        processor = self._make_processor(gate_mic_on_greeting=True)
        self.assertTrue(processor._mic_gated)

        tts_stop = TTSStoppedFrame()
        await processor.process_frame(tts_stop, FrameDirection.DOWNSTREAM)

        self.assertFalse(processor._mic_gated)

    async def test_voice_barge_in_triggers_interruption_and_flushes_prebuffer(self):
        processor = self._make_processor(gate_mic_on_greeting=True)
        self.assertTrue(processor._mic_gated)

        silence_frame = self._make_audio_frame(rms_amplitude=50.0)
        for _ in range(3):
            await processor.process_frame(silence_frame, FrameDirection.DOWNSTREAM)

        self.assertEqual(len(self.pushed_frames), 0)
        self.assertEqual(self.interruption_count, 0)

        voice_frame_1 = self._make_audio_frame(rms_amplitude=2500.0)
        voice_frame_2 = self._make_audio_frame(rms_amplitude=3000.0)

        await processor.process_frame(voice_frame_1, FrameDirection.DOWNSTREAM)
        self.assertEqual(self.interruption_count, 0)

        await processor.process_frame(voice_frame_2, FrameDirection.DOWNSTREAM)

        self.assertEqual(self.interruption_count, 1)
        self.assertFalse(processor._mic_gated)

        audio_pushed = [f for f, d in self.pushed_frames if isinstance(f, InputAudioRawFrame)]
        self.assertGreaterEqual(len(audio_pushed), 2)

    async def test_passthrough_when_gate_mic_disabled(self):
        processor = self._make_processor(gate_mic_on_greeting=False)
        self.assertFalse(processor._mic_gated)

        frame = self._make_audio_frame(rms_amplitude=100.0)
        await processor.process_frame(frame, FrameDirection.DOWNSTREAM)

        audio_pushed = [f for f, d in self.pushed_frames if isinstance(f, InputAudioRawFrame)]
        self.assertEqual(len(audio_pushed), 1)

    async def test_watchdog_timeout_opens_gate(self):
        processor = self._make_processor(gate_mic_on_greeting=True)
        processor._gate_start_time = time.monotonic() - 15.0

        frame = self._make_audio_frame(rms_amplitude=50.0)
        await processor.process_frame(frame, FrameDirection.DOWNSTREAM)

        self.assertFalse(processor._mic_gated)

    async def test_hindi_start_trigger_uses_namaste_greeting(self):
        processor = StartTriggerProcessor(language="hi-IN", gate_mic_on_greeting=True)
        pushed = []

        async def capture(frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
            pushed.append(frame)

        processor.push_frame = capture
        await processor.process_frame(
            InputTransportMessageFrame(message={"type": "start_trigger", "id": "t1"}),
            FrameDirection.DOWNSTREAM,
        )
        append_frames = [f for f in pushed if isinstance(f, LLMMessagesAppendFrame)]
        self.assertEqual(len(append_frames), 1)
        self.assertEqual(append_frames[0].messages, [{"role": "user", "content": "नमस्ते!"}])

    async def test_non_english_start_trigger_uses_locale_greeting_instead_of_english_hello(self):
        for locale, expected_greeting in (
            ("mr-IN", "नमस्कार!"),
            ("ta-IN", "வணக்கம்!"),
            ("es-ES", "¡Hola!"),
            ("en-US", "Hello!"),
            ("en-IN", "Hello!"),
        ):
            processor = StartTriggerProcessor(language=locale, gate_mic_on_greeting=False)
            pushed = []

            async def capture(frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
                pushed.append(frame)

            processor.push_frame = capture
            await processor.process_frame(
                InputTransportMessageFrame(message={"type": "start_trigger", "id": locale}),
                FrameDirection.DOWNSTREAM,
            )
            append_frames = [f for f in pushed if isinstance(f, LLMMessagesAppendFrame)]
            self.assertEqual(len(append_frames), 1, locale)
            self.assertEqual(append_frames[0].messages, [{"role": "user", "content": expected_greeting}], locale)

    def test_create_client_does_not_mutate_os_environ(self):
        from unittest.mock import patch
        from agent_live import CustomGeminiLiveLLMService

        svc = CustomGeminiLiveLLMService.__new__(CustomGeminiLiveLLMService)
        svc._api_key = "dummy-key"
        svc._http_options = None

        observed_env = {}

        def fake_client(**kwargs):
            observed_env["GOOGLE_CLOUD_PROJECT"] = os.environ.get("GOOGLE_CLOUD_PROJECT")
            observed_env["GOOGLE_APPLICATION_CREDENTIALS"] = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
            return object()

        with patch.dict(
            os.environ,
            {"GOOGLE_CLOUD_PROJECT": "my-gcp-proj", "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/creds.json"},
            clear=False,
        ), patch("google.genai.Client", side_effect=fake_client):
            svc.create_client()

        self.assertEqual(observed_env["GOOGLE_CLOUD_PROJECT"], "my-gcp-proj")
        self.assertEqual(observed_env["GOOGLE_APPLICATION_CREDENTIALS"], "/tmp/creds.json")

    def test_cached_tts_preamble_lock_and_instant_barge_in(self):
        import asyncio
        import time
        import numpy as np
        from pipecat.frames.frames import (
            CancelFrame,
            InputAudioRawFrame,
            InputTransportMessageFrame,
            InterruptionFrame,
            LLMMessagesAppendFrame,
            LLMRunFrame,
            TTSAudioRawFrame,
            TTSStartedFrame,
            TTSStoppedFrame,
        )
        from pipecat.processors.frame_processor import FrameDirection
        from agent_live import StartTriggerProcessor

        async def _run():
            proc = StartTriggerProcessor(language="en-IN", gate_mic_on_greeting=False)
            downstream = []
            sink_frames = []
            interruptions = []

            async def fake_push(frame, direction=FrameDirection.DOWNSTREAM):
                downstream.append(frame)

            async def fake_broadcast():
                interruptions.append(True)

            class FakeSink:
                async def queue_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
                    sink_frames.append(frame)

            proc.push_frame = fake_push
            proc.broadcast_interruption = fake_broadcast
            proc.preamble_output = FakeSink()
            proc.opening_messages = [{"role": "user", "content": "[PRE_CALL] Caller: Aarav"}]
            proc.cached_preamble_pcm = b"\x01\x00" * (24000 * 2)  # 2.0s @ 24 kHz
            proc.cached_preamble_sample_rate = 24000
            proc.cached_preamble_text = "Welcome to AirJet Airways GDPR preamble."
            proc.cached_preamble_context_note = "[PREAMBLE_TTS_STARTED] Do not repeat."
            proc.preamble_barge_in_lock_secs = 8.0
            proc.greeting_text = "[CALL_CONNECTED]"

            await proc.process_frame(InputTransportMessageFrame(message={"type": "start_trigger"}))
            await asyncio.sleep(0.05)

            # LLM receives seed context + 1 initial LLMRunFrame (silent because
            # `_inference_on_context_initialization=False`), and NEVER receives TTSAudioRawFrame
            appends = [f for f in downstream if isinstance(f, LLMMessagesAppendFrame)]
            self.assertEqual(len(appends), 1)
            self.assertEqual(len(appends[0].messages), 2)
            self.assertEqual(len([f for f in downstream if isinstance(f, LLMRunFrame)]), 1)
            self.assertEqual([f for f in downstream if isinstance(f, TTSAudioRawFrame)], [])
            # Sink received TTSStartedFrame + audio chunks directly
            self.assertTrue(any(isinstance(f, TTSStartedFrame) for f in sink_frames))
            self.assertTrue(any(isinstance(f, TTSAudioRawFrame) for f in sink_frames))

            loud = (np.full(320, 4000, dtype=np.int16)).tobytes()
            quiet = (np.full(320, 10, dtype=np.int16)).tobytes()

            # Within 8s lock: loud speech MUST be dropped (no barge-in!)
            await proc.process_frame(InputAudioRawFrame(audio=loud, sample_rate=16000, num_channels=1))
            await proc.process_frame(InputAudioRawFrame(audio=loud, sample_rate=16000, num_channels=1))
            self.assertTrue(proc._preamble_active)
            self.assertEqual(interruptions, [])
            self.assertEqual([f for f in downstream if isinstance(f, InputAudioRawFrame)], [])

            # Advance clock past 8s lock: quiet chunk enters pre_buffer, then 2 loud chunks barge in!
            proc._gate_start_time = time.monotonic() - 8.5
            await proc.process_frame(InputAudioRawFrame(audio=quiet, sample_rate=16000, num_channels=1))
            await proc.process_frame(InputAudioRawFrame(audio=loud, sample_rate=16000, num_channels=1))
            await proc.process_frame(InputAudioRawFrame(audio=loud, sample_rate=16000, num_channels=1))

            self.assertFalse(proc._preamble_active)
            self.assertFalse(proc._mic_gated)
            self.assertEqual(len(interruptions), 1)
            self.assertTrue(any(isinstance(f, InterruptionFrame) for f in sink_frames))
            self.assertTrue(any(isinstance(f, TTSStoppedFrame) for f in sink_frames))
            forwarded = [f for f in downstream if isinstance(f, InputAudioRawFrame)]
            # Both pre-buffered chunks (quiet + first loud) + triggering loud chunk forwarded instantaneously
            self.assertEqual(len(forwarded), 3)
            # Still no second LLMRunFrame on barge-in (only the initial silent context-init run)
            self.assertEqual(len([f for f in downstream if isinstance(f, LLMRunFrame)]), 1)

            await proc.process_frame(CancelFrame())

        asyncio.run(_run())

    def test_cached_tts_preamble_natural_completion_triggers_opening_once(self):
        import asyncio
        from pipecat.frames.frames import (
            InputTransportMessageFrame,
            LLMMessagesAppendFrame,
            LLMRunFrame,
            TTSStoppedFrame,
        )
        from pipecat.processors.frame_processor import FrameDirection
        from agent_live import StartTriggerProcessor

        async def _run():
            proc = StartTriggerProcessor(language="en-IN", gate_mic_on_greeting=False)
            downstream = []
            sink_frames = []

            async def fake_push(frame, direction=FrameDirection.DOWNSTREAM):
                downstream.append(frame)

            class FakeSink:
                async def queue_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
                    sink_frames.append(frame)

            proc.push_frame = fake_push
            proc.preamble_output = FakeSink()
            proc.opening_messages = [{"role": "user", "content": "[PRE_CALL] Caller: Aarav"}]
            proc.cached_preamble_pcm = b"\x01\x00" * (24000 // 20)  # 50ms
            proc.cached_preamble_sample_rate = 24000
            proc.cached_preamble_context_note = "[PREAMBLE_TTS_STARTED]"
            proc.preamble_barge_in_lock_secs = 8.0
            proc.greeting_text = "[CALL_CONNECTED]"

            await proc.process_frame(InputTransportMessageFrame(message={"type": "start_trigger"}))
            await asyncio.sleep(0.15)

            self.assertFalse(proc._preamble_active)
            self.assertFalse(proc._mic_gated)
            self.assertTrue(any(isinstance(f, TTSStoppedFrame) for f in sink_frames))
            appends = [f for f in downstream if isinstance(f, LLMMessagesAppendFrame)]
            # Seed append (2 msgs) + completion append (only [CALL_CONNECTED], no duplicate opening!)
            self.assertEqual(len(appends), 2)
            self.assertEqual(appends[1].messages, [{"role": "user", "content": "[CALL_CONNECTED]"}])
            # 1 silent init LLMRunFrame + 1 post-preamble opening LLMRunFrame
            self.assertEqual(len([f for f in downstream if isinstance(f, LLMRunFrame)]), 2)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()

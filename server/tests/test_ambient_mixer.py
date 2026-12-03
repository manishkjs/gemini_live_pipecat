"""Unit tests for server/ambient_mixer.py."""

from __future__ import annotations

import asyncio
import math
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import soundfile as sf

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from pipecat.frames.frames import (  # noqa: E402
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    FunctionCallCancelFrame,
    FunctionCallInProgressFrame,
    FunctionCallResultFrame,
    InputTransportMessageFrame,
    MixerEnableFrame,
    MixerUpdateSettingsFrame,
    OutputTransportMessageUrgentFrame,
    StartFrame,
)
from pipecat.processors.frame_processor import FrameDirection  # noqa: E402
from pipecat.processors.frameworks.rtvi import RTVIClientMessageFrame  # noqa: E402

import ambient_mixer  # noqa: E402


class _CaptureProcessorMixin:
    """Attach a frame recorder to a FrameProcessor's push_frame."""

    @staticmethod
    def attach(proc):
        captured = []

        async def _capture(frame, direction=FrameDirection.DOWNSTREAM):
            captured.append((frame, direction))

        proc.push_frame = _capture
        return captured


class AmbientHelpersTest(unittest.TestCase):
    def test_normalize_ambient_sound(self):
        self.assertEqual(ambient_mixer.normalize_ambient_sound("CallCenter"), "callcenter")
        self.assertEqual(ambient_mixer.normalize_ambient_sound(" office "), "office")
        self.assertEqual(ambient_mixer.normalize_ambient_sound("cafe"), "cafe")
        self.assertEqual(ambient_mixer.normalize_ambient_sound("off"), "off")
        self.assertEqual(ambient_mixer.normalize_ambient_sound("unknown"), "off")
        self.assertEqual(ambient_mixer.normalize_ambient_sound(None), "off")

    def test_normalize_ambient_volume_bounds_and_invalid(self):
        self.assertAlmostEqual(ambient_mixer.normalize_ambient_volume(0.15), 0.15)
        self.assertAlmostEqual(ambient_mixer.normalize_ambient_volume(-0.2), 0.0)
        self.assertAlmostEqual(ambient_mixer.normalize_ambient_volume(0.99), ambient_mixer.MAX_AMBIENT_VOLUME)
        self.assertAlmostEqual(ambient_mixer.normalize_ambient_volume("NaN"), ambient_mixer.DEFAULT_AMBIENT_VOLUME)
        self.assertAlmostEqual(ambient_mixer.normalize_ambient_volume(math.inf), ambient_mixer.DEFAULT_AMBIENT_VOLUME)
        self.assertAlmostEqual(ambient_mixer.normalize_ambient_volume(True), ambient_mixer.DEFAULT_AMBIENT_VOLUME)

    def test_real_bundled_assets_exist_and_are_24khz_mono(self):
        paths = ambient_mixer.resolve_ambient_asset_paths()
        self.assertEqual(set(paths.keys()), {"callcenter", "office", "cafe", "typing"})
        for key, path in paths.items():
            data, sr = sf.read(path, dtype="int16")
            self.assertEqual(sr, 24000, f"{key} must be 24000 Hz")
            self.assertEqual(data.ndim, 1, f"{key} must be mono")
            rms = float(np.sqrt(np.mean((data.astype(np.float32) / 32768.0) ** 2)))
            self.assertGreater(rms, 0.05, f"{key} RMS too quiet: {rms}")
            self.assertLess(rms, 0.20, f"{key} RMS too hot: {rms}")

    def test_build_ambient_components_disabled_returns_none_tuple(self):
        self.assertEqual(
            ambient_mixer.build_ambient_components(ambient_sound="off", ambient_typing_on_tools=False),
            (None, None, None, None),
        )


class AmbientSoundMixerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        sr = 24000
        # 100 ms constant-amplitude tracks at distinct frequencies so layers are trivially verifiable.
        t = np.arange(int(sr * 0.10), dtype=np.float32) / sr
        callcenter = (np.sin(2 * np.pi * 220.0 * t) * 10000.0).astype(np.int16)
        office = (np.sin(2 * np.pi * 440.0 * t) * 10000.0).astype(np.int16)
        typing = (np.sin(2 * np.pi * 1200.0 * t) * 12000.0).astype(np.int16)
        sf.write(root / "callcenter.ogg", callcenter, sr)
        sf.write(root / "office.ogg", office, sr)
        sf.write(root / "typing.ogg", typing, sr)
        self.sound_files = {
            "callcenter": str(root / "callcenter.ogg"),
            "office": str(root / "office.ogg"),
            "typing": str(root / "typing.ogg"),
        }

    def tearDown(self):
        self._tmpdir.cleanup()

    async def test_fade_in_and_seamless_loop_wrap(self):
        mixer = ambient_mixer.AmbientSoundMixer(
            sound_files=self.sound_files,
            default_sound="callcenter",
            volume=0.20,
        )
        await mixer.start(24000)
        # 20 ms chunks = 480 samples; 10 chunks = 200 ms (wraps twice past 100 ms file).
        silence = b"\x00" * (480 * 2)
        rms_values = []
        for _ in range(10):
            mixed = await mixer.mix(silence)
            arr = np.frombuffer(mixed, dtype=np.int16).astype(np.float32) / 32768.0
            rms_values.append(float(np.sqrt(np.mean(arr ** 2))))

        # First chunk ramps up from 0 (so softer than settled chunks); later chunks never drop to 0 on wrap.
        self.assertGreater(rms_values[0], 0.001)
        self.assertGreater(rms_values[4], rms_values[0])
        for settled_rms in rms_values[4:]:
            self.assertGreater(settled_rms, 0.03)

    async def test_speech_ducking_lowers_ambient_contribution(self):
        mixer = ambient_mixer.AmbientSoundMixer(
            sound_files=self.sound_files,
            default_sound="callcenter",
            volume=0.25,
        )
        await mixer.start(24000)
        silence = b"\x00" * (960 * 2)
        for _ in range(5):
            await mixer.mix(silence)
        unducked_gain = mixer._base_gain
        self.assertAlmostEqual(unducked_gain, 0.25, places=3)

        # Feed loud speech chunks (RMS ~0.30 > 0.015 threshold) so ducking engages smoothly.
        t = np.arange(960, dtype=np.float32) / 24000.0
        voice = (np.sin(2 * np.pi * 600.0 * t) * 14000.0).astype(np.int16).tobytes()
        for _ in range(5):
            await mixer.mix(voice)
        self.assertAlmostEqual(
            mixer._base_gain,
            0.25 * ambient_mixer.SPEECH_DUCK_FACTOR,
            places=3,
        )

    async def test_typing_overlay_plays_over_off_and_base_and_fades_out(self):
        mixer = ambient_mixer.AmbientSoundMixer(
            sound_files=self.sound_files,
            default_sound="off",
            volume=0.15,
        )
        await mixer.start(24000)
        silence = b"\x00" * (960 * 2)
        # Base is off and typing is inactive -> pure silence bypass.
        self.assertEqual(await mixer.mix(silence), silence)

        # Turn typing overlay on while base remains off -> solo typing plays.
        await mixer.process_frame(MixerUpdateSettingsFrame(settings={"typing_active": True}))
        for _ in range(4):
            out = await mixer.mix(silence)
        rms_typing = float(np.sqrt(np.mean((np.frombuffer(out, dtype=np.int16) / 32768.0) ** 2)))
        self.assertGreater(rms_typing, 0.02)

        # Turn base ambience on simultaneously -> both base and typing gains are active.
        await mixer.process_frame(MixerUpdateSettingsFrame(settings={"sound": "office"}))
        for _ in range(4):
            await mixer.mix(silence)
        self.assertAlmostEqual(mixer._base_gain, 0.15, places=3)
        self.assertGreater(mixer._typing_gain, 0.15)

        # Fade typing back off -> base ambience continues uninterrupted!
        await mixer.process_frame(MixerUpdateSettingsFrame(settings={"typing_active": False}))
        for _ in range(5):
            await mixer.mix(silence)
        self.assertAlmostEqual(mixer._typing_gain, 0.0, places=4)
        self.assertAlmostEqual(mixer._base_gain, 0.15, places=3)

        # Disable mixing completely -> smooth fade to silence.
        await mixer.process_frame(MixerEnableFrame(enable=False))
        for _ in range(5):
            out = await mixer.mix(silence)
        self.assertEqual(out, silence)

    async def test_live_track_switch_crossfades_without_zero_drop(self):
        mixer = ambient_mixer.AmbientSoundMixer(
            sound_files=self.sound_files,
            default_sound="callcenter",
            volume=0.20,
        )
        await mixer.start(24000)
        silence = b"\x00" * (480 * 2)
        for _ in range(5):
            await mixer.mix(silence)

        await mixer.process_frame(MixerUpdateSettingsFrame(settings={"sound": "office"}))
        self.assertGreater(mixer._crossfade_samples_left, 0)
        chunk = await mixer.mix(silence)
        rms = float(np.sqrt(np.mean((np.frombuffer(chunk, dtype=np.int16) / 32768.0) ** 2)))
        self.assertGreater(rms, 0.02)

    async def test_mid_fadeout_track_switch_crossfades_without_click(self):
        mixer = ambient_mixer.AmbientSoundMixer(
            sound_files=self.sound_files,
            default_sound="office",
            volume=0.25,
        )
        await mixer.start(24000)
        silence = b"\x00" * (480 * 2)
        for _ in range(5):
            await mixer.mix(silence)

        # Switch to "off", mix 1 chunk (20 ms) so base_gain is mid-fadeout (~0.17), then switch to callcenter.
        await mixer.process_frame(MixerUpdateSettingsFrame(settings={"sound": "off"}))
        prev_chunk = np.frombuffer(await mixer.mix(silence), dtype=np.int16).astype(np.float32) / 32768.0
        self.assertGreater(mixer._base_gain, 0.05)

        await mixer.process_frame(MixerUpdateSettingsFrame(settings={"sound": "callcenter"}))
        self.assertGreater(mixer._crossfade_samples_left, 0)
        next_chunk = np.frombuffer(await mixer.mix(silence), dtype=np.int16).astype(np.float32) / 32768.0
        boundary_jump = abs(float(next_chunk[0]) - float(prev_chunk[-1]))
        self.assertLess(boundary_jump, 0.04, f"Hard click across mid-fadeout switch: {boundary_jump}")


class AmbientProcessorsTest(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_tools_and_cancel_refcounting(self):
        out_proc = ambient_mixer.AmbientOutputProcessor(
            ambient_sound="callcenter",
            ambient_volume=0.12,
            typing_on_tools=True,
            watchdog_secs=5.0,
            min_typing_hold_secs=0.0,
        )
        captured = _CaptureProcessorMixin.attach(out_proc)

        await out_proc.process_frame(
            FunctionCallInProgressFrame(function_name="lookup_a", tool_call_id="c1", arguments={})
        )
        await out_proc.process_frame(
            FunctionCallInProgressFrame(function_name="lookup_b", tool_call_id="c2", arguments={})
        )
        mixer_frames = [f for f, _ in captured if isinstance(f, MixerUpdateSettingsFrame)]
        self.assertEqual(len(mixer_frames), 1)
        self.assertEqual(mixer_frames[0].settings, {"typing_active": True})

        # Completing only c1 keeps typing active while c2 is still running.
        await out_proc.process_frame(
            FunctionCallResultFrame(function_name="lookup_a", tool_call_id="c1", arguments={}, result={})
        )
        mixer_frames = [f for f, _ in captured if isinstance(f, MixerUpdateSettingsFrame)]
        self.assertEqual(len(mixer_frames), 1)

        # Cancelling c2 clears active tools and fades typing out.
        await out_proc.process_frame(
            FunctionCallCancelFrame(function_name="lookup_b", tool_call_id="c2")
        )
        mixer_frames = [f for f, _ in captured if isinstance(f, MixerUpdateSettingsFrame)]
        self.assertEqual(len(mixer_frames), 2)
        self.assertEqual(mixer_frames[1].settings, {"typing_active": False})

        await out_proc.process_frame(CancelFrame())

    async def test_watchdog_clears_stuck_tool_typing(self):
        out_proc = ambient_mixer.AmbientOutputProcessor(
            ambient_sound="off",
            ambient_volume=0.12,
            typing_on_tools=True,
            watchdog_secs=0.06,
        )
        captured = _CaptureProcessorMixin.attach(out_proc)

        await out_proc.on_tool_start("stuck-call")
        self.assertTrue(out_proc.current_state()["typing_active"])
        await asyncio.sleep(0.12)
        self.assertFalse(out_proc.current_state()["typing_active"])
        mixer_frames = [f for f, _ in captured if isinstance(f, MixerUpdateSettingsFrame)]
        self.assertEqual(
            [f.settings for f in mixer_frames],
            [{"typing_active": True}, {"typing_active": False}],
        )

    async def test_bot_speaking_upstream_frames_emit_rtvi_notifications(self):
        out_proc = ambient_mixer.AmbientOutputProcessor(ambient_sound="office")
        captured = _CaptureProcessorMixin.attach(out_proc)

        await out_proc.process_frame(BotStartedSpeakingFrame(), FrameDirection.UPSTREAM)
        await out_proc.process_frame(BotStoppedSpeakingFrame(), FrameDirection.UPSTREAM)

        rtvi = [
            f.message["data"]
            for f, direction in captured
            if isinstance(f, OutputTransportMessageUrgentFrame) and direction == FrameDirection.DOWNSTREAM
        ]
        self.assertEqual(
            rtvi,
            [
                {"type": "bot_speaking", "speaking": True},
                {"type": "bot_speaking", "speaking": False},
            ],
        )
        upstream_types = [type(f) for f, direction in captured if direction == FrameDirection.UPSTREAM]
        self.assertEqual(upstream_types, [BotStartedSpeakingFrame, BotStoppedSpeakingFrame])

    async def test_ambient_input_processor_handles_live_update_and_acks(self):
        out_proc = ambient_mixer.AmbientOutputProcessor(
            ambient_sound="callcenter",
            ambient_volume=0.12,
            typing_on_tools=False,
        )
        out_captured = _CaptureProcessorMixin.attach(out_proc)
        in_proc = ambient_mixer.AmbientInputProcessor(out_proc)
        in_captured = _CaptureProcessorMixin.attach(in_proc)

        await in_proc.process_frame(
            InputTransportMessageFrame(
                message={
                    "id": "msg-42",
                    "type": "ambient_update",
                    "data": {"sound": "cafe", "volume": 0.22, "typing_on_tools": True},
                }
            )
        )
        # Input processor consumes ambient_update so downstream never sees it.
        self.assertEqual(in_captured, [])

        mixer_frames = [f for f, _ in out_captured if isinstance(f, MixerUpdateSettingsFrame)]
        self.assertEqual(len(mixer_frames), 1)
        self.assertEqual(mixer_frames[0].settings["sound"], "cafe")
        self.assertAlmostEqual(mixer_frames[0].settings["volume"], 0.22)

        acks = [
            f.message
            for f, _ in out_captured
            if isinstance(f, OutputTransportMessageUrgentFrame) and f.message.get("type") == "response"
        ]
        self.assertEqual(len(acks), 1)
        self.assertEqual(acks[0]["id"], "msg-42")
        self.assertEqual(acks[0]["data"]["sound"], "cafe")
        self.assertTrue(acks[0]["data"]["typing_on_tools"])

    async def test_cascade_tool_watcher_forwards_to_output_processor(self):
        out_proc = ambient_mixer.AmbientOutputProcessor(
            ambient_sound="office",
            typing_on_tools=True,
            min_typing_hold_secs=0.0,
        )
        out_captured = _CaptureProcessorMixin.attach(out_proc)
        watcher = ambient_mixer.AmbientToolWatcher(out_proc)
        watcher_captured = _CaptureProcessorMixin.attach(watcher)

        start_frame = FunctionCallInProgressFrame(function_name="crm_lookup", tool_call_id="t1", arguments={})
        end_frame = FunctionCallResultFrame(function_name="crm_lookup", tool_call_id="t1", arguments={}, result={"ok": True})
        await watcher.process_frame(start_frame)
        await watcher.process_frame(end_frame)

        # Watcher must forward original frames downstream intact.
        self.assertEqual([f for f, _ in watcher_captured], [start_frame, end_frame])
        mixer_frames = [f.settings for f, _ in out_captured if isinstance(f, MixerUpdateSettingsFrame)]
        self.assertEqual(mixer_frames, [{"typing_active": True}, {"typing_active": False}])

    async def test_min_typing_hold_and_immediate_release_on_bot_speaking(self):
        out_proc = ambient_mixer.AmbientOutputProcessor(
            ambient_sound="callcenter",
            typing_on_tools=True,
            min_typing_hold_secs=0.40,
        )
        captured = _CaptureProcessorMixin.attach(out_proc)

        await out_proc.on_tool_start("fast-tool")
        await out_proc.on_tool_end("fast-tool")
        # Fast tool stays typing during the minimum hold window so the caller hears keystrokes.
        self.assertTrue(out_proc.current_state()["typing_active"])

        # As soon as the bot starts speaking, the hold releases immediately so typing doesn't overlap speech.
        await out_proc.process_frame(BotStartedSpeakingFrame(), FrameDirection.UPSTREAM)
        self.assertFalse(out_proc.current_state()["typing_active"])
        mixer_frames = [f.settings for f, _ in captured if isinstance(f, MixerUpdateSettingsFrame)]
        self.assertEqual(mixer_frames, [{"typing_active": True}, {"typing_active": False}])

        await out_proc.process_frame(CancelFrame())

    async def test_ambient_input_processor_client_message_and_dedup(self):
        out_proc = ambient_mixer.AmbientOutputProcessor(ambient_sound="callcenter", ambient_volume=0.12)
        out_captured = _CaptureProcessorMixin.attach(out_proc)
        in_proc = ambient_mixer.AmbientInputProcessor(out_proc)
        in_captured = _CaptureProcessorMixin.attach(in_proc)

        # Simulate both InputTransportMessageFrame (client-message) and RTVIClientMessageFrame
        # carrying the same msg_id: update and ack must execute exactly once.
        await in_proc.process_frame(
            InputTransportMessageFrame(
                message={
                    "id": "cm-99",
                    "label": "rtvi-ai",
                    "type": "client-message",
                    "data": {"t": "ambient_update", "d": {"sound": "office", "volume": 0.19}},
                }
            )
        )
        await in_proc.process_frame(
            RTVIClientMessageFrame(
                msg_id="cm-99",
                type="ambient_update",
                data={"sound": "office", "volume": 0.19},
            )
        )
        self.assertEqual(in_captured, [])
        mixer_frames = [f.settings for f, _ in out_captured if isinstance(f, MixerUpdateSettingsFrame)]
        self.assertEqual(len(mixer_frames), 1)
        self.assertEqual(mixer_frames[0]["sound"], "office")
        self.assertAlmostEqual(mixer_frames[0]["volume"], 0.19)

    async def test_start_frame_emits_initial_ambient_state_handshake(self):
        from pipecat.frames.frames import EndFrame
        from pipecat.pipeline.pipeline import Pipeline
        from pipecat.pipeline.runner import PipelineRunner
        from pipecat.pipeline.task import PipelineTask
        from pipecat.processors.frame_processor import FrameProcessor

        seen = []

        class _Sink(FrameProcessor):
            async def process_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
                await super().process_frame(frame, direction)
                seen.append(frame)
                await self.push_frame(frame, direction)

        out_proc = ambient_mixer.AmbientOutputProcessor(
            ambient_sound="callcenter",
            ambient_volume=0.14,
            typing_on_tools=True,
        )
        task = PipelineTask(Pipeline([out_proc, _Sink()]), enable_rtvi=False)
        await task.queue_frames([EndFrame()])
        await PipelineRunner(handle_sigint=False).run(task)

        state_msgs = [
            f.message["data"]
            for f in seen
            if isinstance(f, OutputTransportMessageUrgentFrame)
            and (f.message.get("data") or {}).get("type") == "ambient_state"
        ]
        self.assertEqual(
            state_msgs,
            [
                {
                    "type": "ambient_state",
                    "sound": "callcenter",
                    "volume": 0.14,
                    "typing_on_tools": True,
                    "typing_active": False,
                }
            ],
        )


if __name__ == "__main__":
    unittest.main()

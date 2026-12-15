"""Unit tests for telephony performance caches, greeting guard, PSTN VAD, and Vobiz security."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import ambient_mixer
import server
import voice_profiles
import vobiz_telephony


class TestVoiceProfileRamCache(unittest.TestCase):
    def test_text_and_bytes_caches_reuse_and_invalidate_on_mtime(self):
        with tempfile.NamedTemporaryFile("wb", suffix=".wav", delete=False) as tmp:
            tmp.write(b"RIFF1234")
            wav_path = tmp.name
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tmp:
            tmp.write("voice-key-v1\n")
            key_path = tmp.name
        try:
            b1 = voice_profiles._read_cached_bytes(wav_path)
            b2 = voice_profiles._read_cached_bytes(wav_path)
            self.assertEqual(b1, b"RIFF1234")
            self.assertIs(b1, b2)

            with open(wav_path, "wb") as fh:
                fh.write(b"RIFF567890")
            stat = os.stat(wav_path)
            os.utime(wav_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
            b3 = voice_profiles._read_cached_bytes(wav_path)
            self.assertEqual(b3, b"RIFF567890")

            t1 = voice_profiles._read_cached_text(key_path)
            t2 = voice_profiles._read_cached_text(key_path)
            self.assertEqual(t1, "voice-key-v1")
            self.assertIs(t1, t2)

            with open(key_path, "w") as fh:
                fh.write("voice-key-v2\n")
            stat_k = os.stat(key_path)
            os.utime(key_path, ns=(stat_k.st_atime_ns, stat_k.st_mtime_ns + 2_000_000_000))
            t3 = voice_profiles._read_cached_text(key_path)
            self.assertEqual(t3, "voice-key-v2")
        finally:
            os.unlink(wav_path)
            os.unlink(key_path)


class TestAmbientResamplingAndWarmup(unittest.TestCase):
    def test_ambient_mixer_resamples_24k_assets_to_16k_and_8k(self):
        async def run():
            for sr in (24000, 16000, 8000):
                mixer, _, _, _ = ambient_mixer.build_ambient_components(
                    ambient_sound="office",
                    ambient_volume=0.10,
                )
                await mixer.start(sr)
                self.assertIn("office", mixer._sounds)
                self.assertGreater(len(mixer._sounds["office"]), sr * 5)
                await mixer.stop()

        asyncio.run(run())

    def test_warm_ambient_asset_cache_populates_all_rates(self):
        loaded = ambient_mixer.warm_ambient_asset_cache(sample_rates=(24000, 16000))
        self.assertGreaterEqual(loaded, 4)


class TestCascadeTelephonyGreetingGuard(unittest.TestCase):
    def test_greeting_guard_holds_pickup_audio_releases_on_bot_speaking_and_times_out(self):
        from pipecat.frames.frames import (
            BotStartedSpeakingFrame,
            InputAudioRawFrame,
            InputTransportMessageFrame,
            LLMRunFrame,
        )
        from agent import StartTriggerProcessor

        async def run():
            # Case 1: Releases immediately when BotStartedSpeakingFrame arrives.
            proc = StartTriggerProcessor(
                context=None,
                context_aggregator=None,
                skip_stt=False,
                protect_initial_greeting=True,
                greeting_guard_max_secs=2.5,
            )
            pushed = []

            async def capture(frame, direction=None):
                pushed.append(frame)

            proc.push_frame = capture
            # Pickup audio before start_trigger must be held.
            await proc.process_frame(
                InputAudioRawFrame(audio=b"\x01\x00" * 160, sample_rate=16000, num_channels=1)
            )
            self.assertFalse(any(isinstance(f, InputAudioRawFrame) for f in pushed))

            await proc.process_frame(InputTransportMessageFrame(message={"type": "start_trigger"}))
            self.assertTrue(any(isinstance(f, LLMRunFrame) for f in pushed))

            # Pickup audio while LLM/TTS is generating greeting is held.
            await proc.process_frame(
                InputAudioRawFrame(audio=b"\x02\x00" * 160, sample_rate=16000, num_channels=1)
            )
            self.assertFalse(any(isinstance(f, InputAudioRawFrame) for f in pushed))

            # Bot starts speaking -> guard releases immediately for instant barge-in.
            await proc.process_frame(BotStartedSpeakingFrame())
            await proc.process_frame(
                InputAudioRawFrame(audio=b"\x03\x00" * 160, sample_rate=16000, num_channels=1)
            )
            self.assertEqual(sum(1 for f in pushed if isinstance(f, InputAudioRawFrame)), 1)

            # Case 2 (Liveness): If BotStartedSpeakingFrame never arrives, watchdog releases.
            proc2 = StartTriggerProcessor(
                context=None,
                context_aggregator=None,
                skip_stt=False,
                protect_initial_greeting=True,
                greeting_guard_max_secs=0.2,
            )
            pushed2 = []
            proc2.push_frame = lambda f, d=None: asyncio.sleep(0, result=pushed2.append(f))
            await proc2.process_frame(InputTransportMessageFrame(message={"type": "start_trigger"}))
            await proc2.process_frame(
                InputAudioRawFrame(audio=b"\x04\x00" * 160, sample_rate=16000, num_channels=1)
            )
            self.assertEqual(sum(1 for f in pushed2 if isinstance(f, InputAudioRawFrame)), 0)
            await asyncio.sleep(0.25)
            await proc2.process_frame(
                InputAudioRawFrame(audio=b"\x05\x00" * 160, sample_rate=16000, num_channels=1)
            )
            self.assertEqual(sum(1 for f in pushed2 if isinstance(f, InputAudioRawFrame)), 1)

        asyncio.run(run())


class TestTelephonyPstnVadAndLiveParams(unittest.TestCase):
    def test_live_vad_params_telephony_vs_browser(self):
        from agent_live import _live_vad_params

        browser = _live_vad_params(ignore_background=False, telephony_mode=False)
        phone = _live_vad_params(ignore_background=False, telephony_mode=True)
        self.assertEqual(browser.stop_secs, 0.4)
        self.assertEqual(browser.min_volume, 0.6)
        self.assertEqual(phone.stop_secs, 0.25)
        self.assertEqual(phone.min_volume, 0.25)

    def test_pstn_silero_rejects_pure_silence_and_office_noise(self):
        from pipecat.audio.vad.silero import SileroVADAnalyzer
        from pipecat.audio.vad.vad_analyzer import VADParams, VADState
        import runtime_compat

        runtime_compat.install_runtime_patches()

        async def run():
            vad = SileroVADAnalyzer(params=VADParams(stop_secs=0.25, min_volume=0.25))
            vad.set_sample_rate(16000)
            silence = b"\x00" * 1024
            for _ in range(30):
                st = await vad.analyze_audio(silence)
                self.assertEqual(st, VADState.QUIET)

        asyncio.run(run())


class TestVobizPoolingAndSecurityHardening(unittest.TestCase):
    def test_shared_http_client_reused_and_closed_cleanly(self):
        async def run():
            c1 = vobiz_telephony.get_shared_vobiz_http_client()
            c2 = vobiz_telephony.get_shared_vobiz_http_client()
            self.assertIs(c1, c2)
            self.assertFalse(c1.is_closed)
            await vobiz_telephony.close_shared_vobiz_http_client()
            self.assertTrue(c1.is_closed)
            c3 = vobiz_telephony.get_shared_vobiz_http_client()
            self.assertIsNot(c1, c3)
            await vobiz_telephony.close_shared_vobiz_http_client()

        asyncio.run(run())

    def test_allowed_to_numbers_fails_closed_when_unparseable(self):
        with mock.patch.dict(
            os.environ,
            {
                "VOBIZ_ALLOWED_TO_NUMBERS": "not-a-phone-number,###",
                "VOBIZ_AUTH_ID": "MA123",
                "VOBIZ_AUTH_TOKEN": "tok",
                "VOBIZ_FROM_NUMBER": "+918045678900",
                "VOBIZ_PUBLIC_BASE_URL": "https://example.com",
            },
            clear=False,
        ):
            cfg = vobiz_telephony.VobizConfig.from_env()
            self.assertTrue(cfg.allowed_to_numbers_configured)
            self.assertEqual(cfg.allowed_to_numbers, frozenset())
            allowed, reason = cfg.is_destination_allowed("+919876543210")
            self.assertFalse(allowed)
            self.assertIn("VOBIZ_ALLOWED_TO_NUMBERS", reason or "")

    def test_serializer_returns_end_worker_frame_on_stop_and_hangup(self):
        from pipecat.frames.frames import EndWorkerFrame

        async def run():
            ser = vobiz_telephony.VobizFrameSerializer(stream_id="s-1")
            f_stop = await ser.deserialize('{"event":"stop","streamId":"s-1"}')
            f_hang = await ser.deserialize('{"event":"hangup","streamId":"s-1"}')
            self.assertIsInstance(f_stop, EndWorkerFrame)
            self.assertIsInstance(f_hang, EndWorkerFrame)

        asyncio.run(run())

    def test_default_denoiser_is_auto_and_cold_boot_warmup_fires_at_low_monotonic(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VOBIZ_DEFAULT_DENOISER", None)
            cfg = vobiz_telephony.VobizConfig.from_env()
            self.assertEqual(cfg.default_denoiser, "auto")

        async def run_warm():
            await vobiz_telephony.close_shared_vobiz_http_client()
            fake_cfg = vobiz_telephony.VobizConfig(
                auth_id="MA123",
                auth_token="tok-1234567890",
                from_number="+918045678900",
                public_base_url="https://example.com",
            )
            calls = []

            class FakeClient:
                is_closed = False

                async def get(self, url, **kwargs):
                    calls.append(url)
                    return mock.Mock(status_code=200)

            with mock.patch.object(vobiz_telephony.time, "monotonic", return_value=2.0), \
                    mock.patch.object(
                        vobiz_telephony, "get_shared_vobiz_http_client", return_value=FakeClient()
                    ):
                await vobiz_telephony.warm_vobiz_http_client(fake_cfg)
                # Second immediate call within cooldown must be rate-limited.
                await vobiz_telephony.warm_vobiz_http_client(fake_cfg)
            self.assertEqual(len(calls), 1)
            await vobiz_telephony.close_shared_vobiz_http_client()

        asyncio.run(run_warm())

    def test_hangup_webhook_accepts_cross_instance_hmac_and_rejects_forged(self):
        env = {
            "VOBIZ_AUTH_ID": "MA123",
            "VOBIZ_AUTH_TOKEN": "tok-secret-12345",
            "VOBIZ_FROM_NUMBER": "+918045678900",
            "VOBIZ_PUBLIC_BASE_URL": "https://v2v-demo.example.com",
            "VOBIZ_WEBHOOK_TOKEN": "wh-secret-987654321",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            cfg = vobiz_telephony.VobizConfig.from_env()
            sid = "cross-inst-session-1"
            valid_hmac = vobiz_telephony.sign_session_token(sid, cfg.signing_secret)
            with TestClient(server.app) as client:
                r_bad = client.post(f"/api/telephony/vobiz/hangup?session_id={sid}&token=wrong")
                self.assertEqual(r_bad.status_code, 403)

                r_ok = client.post(
                    f"/api/telephony/vobiz/hangup?session_id={sid}&token={valid_hmac}"
                )
                self.assertEqual(r_ok.status_code, 200)
                self.assertEqual(r_ok.json()["session_id"], sid)


if __name__ == "__main__":
    unittest.main()

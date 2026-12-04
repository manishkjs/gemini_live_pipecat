"""Gemini 3.8 TTS cloned voice (voicekey_...) routing.

The Gemini clone is a different product from the Chirp 3 HD clones: its
credential goes in `VoiceConfig(voice=...)` on gemini-3.8-flash(-lite)-tts, is
bound to the AI Studio GEMINI_API_KEY project, and must never be sent to Chirp
or to PrebuiltVoiceConfig (400 "No matching speaker voice found").
"""
import os
import tempfile
import unittest
from unittest.mock import patch

from google.genai import types

import voice_profiles


class TestGeminiCloneSelection(unittest.TestCase):
    def test_gemini_clone_is_not_mistaken_for_a_chirp_clone(self):
        for voice in ("Gemini-Clone-Male", "Gemini-Clone-Female"):
            self.assertTrue(voice_profiles.is_gemini_clone_voice(voice))
            self.assertFalse(voice_profiles.is_custom_clone_voice(voice))
            self.assertFalse(voice_profiles.is_male_clone_voice(voice))
            self.assertFalse(voice_profiles.is_female_clone_voice(voice))
            self.assertIsNone(voice_profiles.resolve_clone_key(voice))
        self.assertEqual(voice_profiles.voice_gender("Gemini-Clone-Female"), "female")
        self.assertEqual(voice_profiles.voice_gender("Gemini-Clone-Male"), "male")

    def test_named_and_chirp_voices_never_load_the_gemini_key(self):
        with patch.object(voice_profiles, "load_gemini_voice_key") as load:
            for voice in ("Puck", "Custom-Male", "Custom-Female", "Custom-Key", ""):
                self.assertIsNone(voice_profiles.resolve_gemini_voice_key(voice))
            load.assert_not_called()

    def test_key_resolves_from_env_path(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("  voicekey_CAESfake  \n")
        try:
            with patch.dict(os.environ, {"GEMINI_TTS_VOICE_KEY_MALE": f.name, "GEMINI_TTS_VOICE_KEY_FEMALE": f.name}):
                self.assertEqual(voice_profiles.resolve_gemini_voice_key("Gemini-Clone-Male"), "voicekey_CAESfake")
                self.assertEqual(voice_profiles.resolve_gemini_voice_key("Gemini-Clone-Female"), "voicekey_CAESfake")
        finally:
            os.unlink(f.name)

    def test_missing_key_fails_loudly(self):
        with patch.object(voice_profiles, "load_gemini_voice_key", return_value=None):
            with self.assertRaisesRegex(ValueError, "Gemini 3.8 cloned voice"):
                voice_profiles.resolve_gemini_voice_key("Gemini-Clone-Male")

    def test_non_voicekey_content_is_rejected(self):
        with patch.object(voice_profiles, "load_gemini_voice_key", return_value="not-a-voicekey"):
            with self.assertRaisesRegex(ValueError, "voicekey_"):
                voice_profiles.resolve_gemini_voice_key("Gemini-Clone-Male")

    def test_stateful_voice_id_prefix_is_accepted_with_fidelity_warning(self):
        with patch.object(voice_profiles, "load_gemini_voice_key", return_value="voice_stateful_1yr_id"):
            with self.assertLogs("voice_profiles", level="WARNING") as cm:
                self.assertEqual(voice_profiles.resolve_gemini_voice_key("Gemini-Clone-Male"), "voice_stateful_1yr_id")
            self.assertTrue(any("voicekey_" in msg for msg in cm.output))

    def test_keys_mount_takes_priority_over_local_server_copy(self):
        checked = []
        def fake_isfile(p):
            checked.append(p)
            return p == "/keys/gemini_3_8_voicekey_m.txt"
        with patch.dict(os.environ, {}, clear=False), \
             patch("os.path.isfile", side_effect=fake_isfile):
            os.environ.pop("GEMINI_TTS_VOICE_KEY_MALE", None)
            chosen = voice_profiles.get_gemini_voice_key_file("male")
            self.assertEqual(chosen, "/keys/gemini_3_8_voicekey_m.txt")
            self.assertEqual(checked[0], "/keys/gemini_3_8_voicekey_m.txt")

    def test_only_gemini_38_tts_models_accept_the_clone(self):
        for model in ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts", "gemini-3.8-flash-lite-tts-aistudio"):
            self.assertTrue(voice_profiles.supports_gemini_clone(model), model)
        for model in ("google-tts", "gemini-2.5-flash-preview-tts", "gemini-3.1-flash-tts-preview"):
            self.assertFalse(voice_profiles.supports_gemini_clone(model), model)


class TestGeminiCloneSpeechConfig(unittest.TestCase):
    def _service(self, **kw):
        # The pipecat base builds a Cloud TTS client in __init__; these tests are
        # about request shape, so they must not depend on local credentials.
        from agent import CustomVertexGeminiTTSService
        from pipecat.services.google.tts import GeminiTTSService
        with patch.object(GeminiTTSService, "_create_client", return_value=None), \
             patch("agent.genai.Client", return_value=None), \
             patch("agent._resolve_gemini_api_key", return_value="fake-key"):
            return CustomVertexGeminiTTSService(project_id="p", location="us-central1", **kw)

    def test_voice_key_goes_in_voice_config_voice_never_prebuilt(self):
        for sample_key in ("voicekey_CAESfake", "voice_stateful123"):
            svc = self._service(voice_id="Gemini-Clone-Male", model="gemini-3.8-flash-lite-tts", voice_key=sample_key)
            cfg = svc._voice_config()
            self.assertIsInstance(cfg, types.VoiceConfig)
            self.assertEqual(cfg.voice, sample_key)
            self.assertIsNone(cfg.prebuilt_voice_config)
            self.assertTrue(svc._is_aistudio, "voicekeys are bound to the AI Studio GEMINI_API_KEY project")
            self.assertNotIn(sample_key, svc._settings.voice, "the credential must not live in loggable settings")

    def test_named_voice_still_uses_prebuilt(self):
        svc = self._service(voice_id="Puck", model="gemini-3.8-flash-tts")
        cfg = svc._voice_config()
        self.assertIsNone(cfg.voice)
        self.assertEqual(cfg.prebuilt_voice_config.voice_name, "Puck")

    def test_expired_voicekey_hot_reloads_rotated_disk_key_without_fallback(self):
        import asyncio
        from types import SimpleNamespace

        svc = self._service(voice_id="Gemini-Clone-Male", model="gemini-3.8-flash-lite-tts", voice_key="voicekey_OLD_EXPIRED")
        svc._sample_rate = 24000
        pushed = []

        async def fake_push(frame, *a, **kw):
            pushed.append(frame)

        async def fake_noop(*a, **kw):
            pass

        svc.push_frame = fake_push
        svc.start_ttfb_metrics = fake_noop
        svc.stop_ttfb_metrics = fake_noop

        seen_voices = []

        async def fake_stream(*, model, contents, config):
            vc = config.speech_config.voice_config
            seen_voices.append(vc.voice or vc.prebuilt_voice_config.voice_name)
            if vc.voice == "voicekey_OLD_EXPIRED":
                raise RuntimeError('400 INVALID_ARGUMENT. {"error":{"code":400,"message":"Voice replication key has expired. Please generate a new key with CreateVoice method."}}')
            async def ok_chunks():
                yield SimpleNamespace(
                    usage_metadata=None,
                    parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b"\x01\x02" * 16))],
                    candidates=[],
                )
            return ok_chunks()

        svc._client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=fake_stream)))

        async def run():
            with patch.object(voice_profiles, "load_gemini_voice_key", return_value="voicekey_FRESH_ROTATED"):
                frames = [f async for f in svc.run_tts("Hello world", "ctx-1")]
                self.assertEqual(len(frames), 1)
                self.assertEqual(seen_voices, ["voicekey_OLD_EXPIRED", "voicekey_FRESH_ROTATED"])
                self.assertEqual(svc._voice_key, "voicekey_FRESH_ROTATED")
                self.assertEqual(pushed, [])

        asyncio.run(run())

    def test_expired_voicekey_falls_back_to_puck_and_notifies_ui_when_disk_still_expired(self):
        import asyncio
        from types import SimpleNamespace

        sample_expired = "voicekey_CAES+oYoP/AWkUfROXL45=="
        svc = self._service(voice_id="Gemini-Clone-Male", model="gemini-3.8-flash-lite-tts", voice_key=sample_expired)
        svc._sample_rate = 24000
        pushed = []

        async def fake_push(frame, *a, **kw):
            pushed.append(frame)

        async def fake_noop(*a, **kw):
            pass

        svc.push_frame = fake_push
        svc.start_ttfb_metrics = fake_noop
        svc.stop_ttfb_metrics = fake_noop

        seen_voices = []

        async def fake_stream(*, model, contents, config):
            vc = config.speech_config.voice_config
            seen_voices.append(vc.voice or vc.prebuilt_voice_config.voice_name)
            if vc.voice == sample_expired:
                raise RuntimeError(f"400 INVALID_ARGUMENT: Voice replication key {sample_expired} has expired.")
            async def ok_chunks():
                yield SimpleNamespace(
                    usage_metadata=None,
                    parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b"\x01\x02" * 16))],
                    candidates=[],
                )
            return ok_chunks()

        svc._client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=fake_stream)))

        async def run():
            with patch.object(voice_profiles, "load_gemini_voice_key", return_value=sample_expired):
                frames = [f async for f in svc.run_tts("Hello world", "ctx-1")]
                self.assertEqual(len(frames), 1)
                self.assertEqual(seen_voices, [sample_expired, "Puck"])
                self.assertIsNone(svc._voice_key)
                self.assertEqual(svc._settings.voice, "Puck")
                self.assertEqual(len(pushed), 1)
                msg = pushed[0].message["data"]
                self.assertEqual(msg["type"], "voice_fallback")
                self.assertEqual(msg["fallback_voice"], "Puck")
                self.assertEqual(msg["code"], "expired_key")
                self.assertNotIn("CAES", msg["reason"])
                self.assertNotIn("AWkUfROXL45", msg["reason"])
                self.assertIn("<redacted-voice-key>", msg["reason"])

        asyncio.run(run())

    def test_404_not_found_and_replicated_disabled_fall_back_cleanly(self):
        import asyncio
        from types import SimpleNamespace

        for err_msg, expected_code in (
            ("404 NOT_FOUND: The voice was not found or the caller does not have permission to access it.", "not_found"),
            ("400 INVALID_ARGUMENT: Replicated voice is not enabled for this model.", "rejected"),
        ):
            svc = self._service(voice_id="Gemini-Clone-Male", model="gemini-3.8-flash-tts", voice_key="voice_missing123")
            svc._sample_rate = 24000
            pushed = []

            async def fake_push(frame, *a, _p=pushed, **kw):
                _p.append(frame)

            async def fake_noop(*a, **kw):
                pass

            svc.push_frame = fake_push
            svc.start_ttfb_metrics = fake_noop
            svc.stop_ttfb_metrics = fake_noop

            async def fake_stream(*, model, contents, config, _msg=err_msg):
                vc = config.speech_config.voice_config
                if vc.voice == "voice_missing123":
                    raise RuntimeError(_msg)

                async def ok_chunks():
                    yield SimpleNamespace(
                        usage_metadata=None,
                        parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b"\x01\x02" * 16))],
                        candidates=[],
                    )

                return ok_chunks()

            svc._client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=fake_stream)))

            async def run(_svc=svc, _pushed=pushed, _code=expected_code):
                with patch.object(voice_profiles, "load_gemini_voice_key", return_value="voice_missing123"):
                    frames = [f async for f in _svc.run_tts("Hello world", "ctx-404")]
                    self.assertEqual(len(frames), 1)
                    self.assertEqual(_svc._settings.voice, "Puck")
                    self.assertEqual(_pushed[0].message["data"]["code"], _code)

            asyncio.run(run())


class TestGeminiLiveReplicatedVoice(unittest.TestCase):
    def test_live_replicated_voice_detection_and_manish_sample(self):
        self.assertTrue(voice_profiles.is_live_replicated_voice("Gemini-Clone-Male"))
        self.assertTrue(voice_profiles.is_live_replicated_voice("Gemini-Clone-Female"))
        self.assertTrue(voice_profiles.is_live_replicated_voice("Custom-Live-Voice"))
        self.assertFalse(voice_profiles.is_live_replicated_voice("Puck"))
        self.assertFalse(voice_profiles.is_live_replicated_voice("Custom-Male"))

        with tempfile.NamedTemporaryFile("wb", suffix=".wav", delete=False) as f:
            f.write(b"RIFF\x24\x00\x00\x00WAVEfmt ")
        try:
            with patch.dict(
                os.environ,
                {"GEMINI_LIVE_VOICE_SAMPLE_MALE": f.name, "GEMINI_LIVE_VOICE_SAMPLE_FEMALE": f.name},
            ):
                for voice in ("Gemini-Clone-Male", "Gemini-Clone-Female"):
                    sample = voice_profiles.load_gemini_live_voice_sample(voice)
                    self.assertIsNotNone(sample)
                    self.assertTrue(sample.startswith(b"RIFF"))
                self.assertIsNone(voice_profiles.load_gemini_live_voice_sample("Puck"))
        finally:
            os.unlink(f.name)

    def test_normalize_custom_voice_audio_resamples_to_24k_mono_s16le_wav(self):
        import io
        import wave
        import numpy as np
        from agent_live import normalize_custom_voice_audio

        # Create a 5-second stereo 48kHz 16-bit WAV
        sr = 48000
        dur = 5.0
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        tone = (np.sin(2 * np.pi * 220 * t) * 12000).astype(np.int16)
        stereo = np.column_stack([tone, tone]).ravel()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(stereo.tobytes())

        norm_bytes, meta = normalize_custom_voice_audio(buf.getvalue())
        self.assertTrue(norm_bytes.startswith(b"RIFF"))
        self.assertEqual(meta["orig_rate"], 48000)
        self.assertEqual(meta["orig_channels"], 2)
        self.assertAlmostEqual(meta["duration_s"], 5.0, places=1)

        with wave.open(io.BytesIO(norm_bytes), "rb") as out_wf:
            self.assertEqual(out_wf.getnchannels(), 1)
            self.assertEqual(out_wf.getsampwidth(), 2)
            self.assertEqual(out_wf.getframerate(), 24000)
            self.assertEqual(out_wf.getnframes(), 24000 * 5)

    def test_connect_stores_custom_voice_audio_outside_ws_url(self):
        from fastapi.testclient import TestClient
        import server
        import session_access

        session_access._sessions.clear()
        client = TestClient(server.app)
        fake_wav_b64 = "data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YQAAAAA="
        res = client.post(
            "/connect?bot_type=gemini-live&voice=Custom-Live-Voice",
            json={"custom_voice_audio": fake_wav_b64},
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertNotIn("UklGRiQ", data["ws_url"])
        self.assertNotIn("custom_voice_audio", data["ws_url"])
        self.assertEqual(session_access.take_custom_voice_audio(data["session_id"]), fake_wav_b64)
        self.assertIsNone(session_access.take_custom_voice_audio(data["session_id"]))


if __name__ == "__main__":
    unittest.main()


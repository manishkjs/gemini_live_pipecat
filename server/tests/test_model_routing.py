import unittest
import os
import sys

server_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if server_dir not in sys.path:
    sys.path.insert(0, server_dir)

from agent import validate_stt_model, validate_llm_model, validate_tts_model


class TestModelRouting(unittest.TestCase):
    def test_stt_model_validation(self):
        from agent import is_gemini_transcribe_live_model, resolve_transcribe_live_route

        # Gemini Transcribe Live 1 (GA: Vertex AI US/EU + AI Studio)
        self.assertEqual(validate_stt_model("gemini-transcribe-live-1"), "gemini-transcribe-live-1")
        self.assertEqual(
            validate_stt_model("gemini-transcribe-live-1-aistudio"),
            "gemini-transcribe-live-1-aistudio",
        )
        self.assertTrue(is_gemini_transcribe_live_model("gemini-transcribe-live-1"))
        self.assertTrue(is_gemini_transcribe_live_model("gemini-transcribe-live-1-aistudio"))
        self.assertFalse(is_gemini_transcribe_live_model("chirp_3"))
        self.assertFalse(is_gemini_transcribe_live_model("gemini-transcribe-1"))

        # Vertex AI gemini-transcribe-live-1 must stay on Vertex AI (even when GEMINI_API_KEY is set),
        # keep its exact GA model name (no -preview), and map to supported multi-regions us/eu only.
        self.assertEqual(
            resolve_transcribe_live_route("gemini-transcribe-live-1", location="us-central1", has_api_key=True),
            (False, "gemini-transcribe-live-1", "us"),
        )
        self.assertEqual(
            resolve_transcribe_live_route("gemini-transcribe-live-1", location="global", has_api_key=True),
            (False, "gemini-transcribe-live-1", "us"),
        )
        self.assertEqual(
            resolve_transcribe_live_route("gemini-transcribe-live-1", location="europe-west4", has_api_key=True),
            (False, "gemini-transcribe-live-1", "eu"),
        )
        self.assertEqual(
            resolve_transcribe_live_route("gemini-transcribe-live-1-aistudio", location="us-central1", has_api_key=True),
            (True, "gemini-transcribe-live-1", "us-central1"),
        )

        # Gemini 3.5 Transcribe Live (legacy routing preserved)
        self.assertEqual(validate_stt_model("gemini-3.5-transcribe-live"), "gemini-3.5-transcribe-live")
        self.assertEqual(validate_stt_model("gemini-3.5-transcribe-live-aistudio"), "gemini-3.5-transcribe-live-aistudio")
        self.assertEqual(
            resolve_transcribe_live_route("gemini-3.5-transcribe-live-preview", location="us-central1", has_api_key=True),
            (False, "gemini-3.5-transcribe-live-preview", "global"),
        )
        self.assertEqual(
            resolve_transcribe_live_route("gemini-3.5-transcribe-live", location="us-central1", has_api_key=True),
            (True, "gemini-3.5-transcribe-live", "us-central1"),
        )
        self.assertEqual(
            resolve_transcribe_live_route("gemini-3.5-transcribe-live", location="us-central1", has_api_key=False),
            (False, "gemini-3.5-transcribe-live-preview", "global"),
        )
        # Legacy Cloud Speech v2 models
        self.assertEqual(validate_stt_model("chirp_3"), "chirp_3")
        self.assertEqual(validate_stt_model("chirp_2"), "chirp_2")
        self.assertEqual(validate_stt_model("latest_long"), "latest_long")
        # Fallback for unknown defaults to gemini-transcribe-live-1-aistudio
        self.assertEqual(validate_stt_model("unknown_stt"), "gemini-transcribe-live-1-aistudio")

    def test_llm_model_validation(self):
        from agent import build_cascade_thinking_config, supports_cascade_audio_input

        # Gemini & Vertex MaaS tiers
        self.assertEqual(validate_llm_model("gemini-3.5-flash-lite"), "gemini-3.5-flash-lite")
        self.assertEqual(validate_llm_model("gemini-3.8-flash"), "gemini-3.8-flash")
        self.assertEqual(validate_llm_model("gemini-3.8-flash-aistudio"), "gemini-3.8-flash-aistudio")
        self.assertEqual(validate_llm_model("gemini-3.7-flash"), "gemini-3.7-flash")
        self.assertEqual(validate_llm_model("gemini-2.5-flash"), "gemini-2.5-flash")
        self.assertEqual(validate_llm_model("gemini-2.5-flash-lite"), "gemini-2.5-flash-lite")
        self.assertEqual(validate_llm_model("gemma-4-26b-a4b-it-maas"), "gemma-4-26b-a4b-it-maas")
        # Unlaunched / removed models should fallback to gemini-3.5-flash-lite
        self.assertEqual(validate_llm_model("gemma-4-31b-it-maas"), "gemini-3.5-flash-lite")
        self.assertEqual(validate_llm_model("gemini-2.5-pro"), "gemini-3.5-flash-lite")
        self.assertEqual(validate_llm_model("gemini-3.5-pro"), "gemini-3.5-flash-lite")
        self.assertEqual(validate_llm_model("gemini-2.0-flash"), "gemini-3.5-flash-lite")
        self.assertEqual(validate_llm_model("gemini-2.0-flash-lite"), "gemini-3.5-flash-lite")
        self.assertEqual(validate_llm_model("gemini-3.5-flash"), "gemini-3.5-flash-lite")
        self.assertEqual(validate_llm_model("gemini-3.6-flash"), "gemini-3.5-flash-lite")

        # gemini-3.8-flash rejects THINKING_LEVEL_MINIMAL on both Vertex AI and AI Studio;
        # must use thinking_budget=0 (never thinking_level='minimal').
        cfg_38 = build_cascade_thinking_config("gemini-3.8-flash")
        self.assertIsNotNone(cfg_38)
        self.assertEqual(getattr(cfg_38, "thinking_budget", None), 0)
        self.assertIsNone(getattr(cfg_38, "thinking_level", None))

        cfg_35_lite = build_cascade_thinking_config("gemini-3.5-flash-lite")
        self.assertIsNotNone(cfg_35_lite)
        self.assertEqual(getattr(cfg_35_lite, "thinking_level", None), "minimal")

        # Gemma 4 MaaS does not support thinkingConfig or raw audio input (skip_stt).
        self.assertIsNone(build_cascade_thinking_config("gemma-4-26b-a4b-it-maas"))
        self.assertFalse(supports_cascade_audio_input("gemma-4-26b-a4b-it-maas"))
        self.assertTrue(supports_cascade_audio_input("gemini-3.5-flash-lite"))
        self.assertTrue(supports_cascade_audio_input("gemini-3.8-flash"))

    def test_tts_model_validation(self):
        self.assertEqual(validate_tts_model("gemini-3.8-flash-tts"), "gemini-3.8-flash-tts")
        self.assertEqual(validate_tts_model("gemini-3.8-flash-lite-tts"), "gemini-3.8-flash-lite-tts")
        self.assertEqual(validate_tts_model("gemini-3.1-flash-tts-preview"), "gemini-3.1-flash-tts-preview")
        self.assertEqual(validate_tts_model("gemini-2.5-flash-lite-preview-tts"), "gemini-2.5-flash-lite-preview-tts")
        self.assertEqual(validate_tts_model("gemini-2.5-flash-preview-tts"), "gemini-2.5-flash-preview-tts")
        self.assertEqual(validate_tts_model("google-tts"), "google-tts")
        self.assertEqual(validate_tts_model("unknown_tts"), "gemini-3.8-flash-lite-tts")

    def test_live_model_gateway_routing(self):
        from agent_live import resolve_live_model_gateway, build_thinking_config

        # Vertex AI GA 3.8 Live (default) and legacy preview alias
        self.assertEqual(resolve_live_model_gateway("gemini-3.8-live"), (False, "gemini-3.8-live"))
        self.assertEqual(resolve_live_model_gateway("gemini-3.8-live-preview"), (False, "gemini-3.8-live"))
        self.assertEqual(resolve_live_model_gateway("gemini-3.8-flash-live-preview"), (False, "gemini-3.8-live"))

        # Vertex AI Extended Thinking remains -preview
        self.assertEqual(
            resolve_live_model_gateway("gemini-3.8-live-extended-thinking-preview"),
            (False, "gemini-3.8-live-extended-thinking-preview"),
        )

        # AI Studio 3.8 Live via -aistudio suffix and Extended Thinking
        self.assertEqual(resolve_live_model_gateway("gemini-3.8-live-aistudio"), (True, "gemini-3.8-live"))
        self.assertEqual(
            resolve_live_model_gateway("gemini-3.8-live-extended-thinking"),
            (True, "gemini-3.8-live-extended-thinking"),
        )

        # Vertex AI 2.5 Native Audio vs AI Studio 2.5 Native Audio
        self.assertEqual(
            resolve_live_model_gateway("gemini-live-2.5-flash-native-audio"),
            (False, "gemini-live-2.5-flash-native-audio"),
        )
        self.assertEqual(
            resolve_live_model_gateway("gemini-2.5-flash-native-audio-latest"),
            (True, "gemini-2.5-flash-native-audio-latest"),
        )

        # Base gemini-3.8-live never emits thinking_level; extended-thinking does
        self.assertEqual(build_thinking_config("gemini-3.8-live", True, "medium"), {})
        self.assertEqual(
            build_thinking_config("gemini-3.8-live-extended-thinking-preview", False, None),
            {"thinking_level": "medium"},
        )

        # AI Studio Gemini 4 Live (merged Talker-Only + Thinker-Talker)
        self.assertEqual(resolve_live_model_gateway("gemini-4-live"), (True, "gemini-4-live"))
        self.assertEqual(resolve_live_model_gateway("gemini-4-live-aistudio"), (True, "gemini-4-live"))
        self.assertEqual(build_thinking_config("gemini-4-live", False, None), {})
        self.assertEqual(build_thinking_config("gemini-4-live", True, "off"), {})
        self.assertEqual(build_thinking_config("gemini-4-live", True, "minimal"), {"thinking_level": "minimal"})
        self.assertEqual(build_thinking_config("gemini-4-live", True, "low"), {"thinking_level": "low"})
        self.assertEqual(build_thinking_config("gemini-4-live", True, "medium"), {"thinking_level": "medium"})
        self.assertEqual(build_thinking_config("gemini-4-live", True, "high"), {"thinking_level": "high"})

    def test_gemini_4_live_merged_thinking_tool_behavior(self):
        from types import SimpleNamespace
        from agent_live import CustomGeminiLiveLLMService

        def make_svc(model: str, thinking: dict):
            svc = CustomGeminiLiveLLMService.__new__(CustomGeminiLiveLLMService)
            svc._settings = SimpleNamespace(model=model, thinking=thinking)
            return svc

        # Talker-only modes (unset / minimal) keep standard blocking tool support
        svc_off = make_svc("models/gemini-4-live", {})
        self.assertTrue(svc_off._is_gemini_3)
        self.assertFalse(svc_off._expects_interaction_status)
        self.assertTrue(svc_off._supports_blocking_tools)

        svc_min = make_svc("models/gemini-4-live", {"thinking_level": "minimal"})
        self.assertTrue(svc_min._is_gemini_3)
        self.assertFalse(svc_min._expects_interaction_status)
        self.assertTrue(svc_min._supports_blocking_tools)

        # Legacy 2.5 remains non-Gemini-3
        svc_25 = make_svc("models/gemini-2.5-flash-native-audio-latest", {})
        self.assertFalse(svc_25._is_gemini_3)

        # Thinker-talker modes (low / medium / high) enable interaction_status and disable BLOCKING
        for lvl in ("low", "medium", "high"):
            svc_tt = make_svc("models/gemini-4-live", {"thinking_level": lvl})
            self.assertTrue(svc_tt._expects_interaction_status, f"Expected Thinker-Talker for {lvl}")
            self.assertFalse(svc_tt._supports_blocking_tools, f"Must disable BLOCKING tools for {lvl}")

        # Enum-typed ThinkingConfig (google.genai.types.ThinkingLevel.MEDIUM) must also resolve
        from google.genai import types as genai_types
        svc_enum = make_svc(
            "models/gemini-4-live",
            genai_types.ThinkingConfig(thinking_level=genai_types.ThinkingLevel.MEDIUM),
        )
        self.assertTrue(svc_enum._expects_interaction_status)
        self.assertFalse(svc_enum._supports_blocking_tools)

    def test_gemini_4_live_thinker_talker_omits_function_response_scheduling(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from agent_live import CustomGeminiLiveLLMService

        svc = CustomGeminiLiveLLMService.__new__(CustomGeminiLiveLLMService)
        svc._settings = SimpleNamespace(
            model="models/gemini-4-live",
            thinking={"thinking_level": "medium"},
        )
        svc._disconnecting = False
        svc._session = SimpleNamespace(send_tool_response=AsyncMock())

        asyncio.run(
            svc._tool_result(
                "call-1",
                "get_weather",
                {"temp_c": 31, "scheduling": "WHEN_IDLE"},
                is_final=True,
                spoken=True,
            )
        )

        svc._session.send_tool_response.assert_awaited_once()
        sent_resp = svc._session.send_tool_response.call_args.kwargs["function_responses"]
        self.assertEqual(sent_resp.name, "get_weather")
        self.assertEqual(sent_resp.id, "call-1")
        self.assertIsNone(sent_resp.scheduling)
        self.assertIsNone(sent_resp.will_continue)
        self.assertNotIn("scheduling", sent_resp.response)
        self.assertEqual(sent_resp.response, {"temp_c": 31})

        # Intermediate non-final result preserves will_continue=True while still omitting scheduling
        svc._session.send_tool_response.reset_mock()
        asyncio.run(
            svc._tool_result(
                "call-2",
                "get_weather",
                {"status": "loading"},
                is_final=False,
                spoken=False,
            )
        )
        sent_partial = svc._session.send_tool_response.call_args.kwargs["function_responses"]
        self.assertIsNone(sent_partial.scheduling)
        self.assertTrue(sent_partial.will_continue)

    def test_gemini_4_live_daikon_and_library_voices_and_style(self):
        from agent_live import compose_live_system_prompt, resolve_live_voice_name
        import voice_profiles

        self.assertEqual(len(voice_profiles.GEMINI_4_DAIKON_VOICES), 40)
        self.assertEqual(voice_profiles.voice_gender("Fola"), "female")
        self.assertEqual(voice_profiles.voice_gender("Arlo"), "male")

        # Gemini 4 Live preserves Daikon & Extended Voice Library IDs natively
        self.assertEqual(resolve_live_voice_name("Fola", "female", "gemini-4-live"), "Fola")
        self.assertEqual(resolve_live_voice_name("Arlo", "male", "gemini-4-live"), "Arlo")
        self.assertEqual(
            resolve_live_voice_name("en-in-csagent-4", "male", "gemini-4-live"),
            "en-in-csagent-4",
        )
        self.assertEqual(
            resolve_live_voice_name("hi-in-advisor-1", "female", "gemini-4-live"),
            "hi-in-advisor-1",
        )

        # Earlier Live models safely fall back to gender-matched classic voices
        self.assertEqual(resolve_live_voice_name("Fola", "female", "gemini-3.8-live"), "Aoede")
        self.assertEqual(resolve_live_voice_name("Arlo", "male", "gemini-3.8-live"), "Puck")
        self.assertEqual(
            resolve_live_voice_name("en-in-csagent-4", "male", "gemini-3.8-live"),
            "Puck",
        )

        # Live voice style strips square brackets so native audio never speaks brackets aloud
        prompt = compose_live_system_prompt(
            "You are a concise helper.",
            "female",
            "en-IN",
            voice="Fola",
            voice_style="[Warm] friendly delivery with gentle pauses",
        )
        self.assertIn("VOICE DELIVERY STYLE: Deliver your speech with this vocal style: Warm friendly delivery with gentle pauses.", prompt)
        self.assertNotIn("[Warm]", prompt)

    def test_gemini_4_live_voicekey_clone_config_and_fallback(self):
        from types import SimpleNamespace
        from google.genai.types import GenerationConfig, LiveConnectConfig
        from agent_live import CustomGeminiLiveLLMService

        svc = CustomGeminiLiveLLMService.__new__(CustomGeminiLiveLLMService)
        svc._replicated_voice_key = "voicekey_TEST_STATELESS_KEY"
        svc._replicated_voice_sample = None
        svc._fallback_voice_name = "Puck"

        # Case 1: top-level speech_config when generation_config is absent
        cfg = LiveConnectConfig()
        svc._apply_custom_voice(cfg, "hi-IN")
        self.assertIsNotNone(cfg.speech_config)
        self.assertEqual(cfg.speech_config.language_code, "hi-IN")
        self.assertEqual(cfg.speech_config.voice_config.voice, "voicekey_TEST_STATELESS_KEY")
        self.assertIsNone(cfg.speech_config.voice_config.replicated_voice_config)

        # Case 2: when generation_config is present (Pipecat AI Studio setup), set only
        # generation_config.speech_config and clear top-level speech_config so google-genai
        # never emits duplicate speechConfig in the setup.generation_config oneof.
        cfg_with_gen = LiveConnectConfig(generation_config=GenerationConfig())
        svc._apply_custom_voice(cfg_with_gen, "en-IN")
        self.assertIsNone(cfg_with_gen.speech_config)
        self.assertEqual(cfg_with_gen.generation_config.speech_config.language_code, "en-IN")
        self.assertEqual(
            cfg_with_gen.generation_config.speech_config.voice_config.voice,
            "voicekey_TEST_STATELESS_KEY",
        )

        # A 1007 voice rejection clears the voice key and records a fallback notice
        err = SimpleNamespace(code=1007, details="Replicated voice is not supported for this tier.")
        rejected = svc._reject_custom_media(err)
        self.assertEqual(rejected, {"voice"})
        self.assertIsNone(svc._replicated_voice_key)
        self.assertEqual(svc._voice_fallback_notice["fallback_voice"], "Puck")

    def test_live_vad_modes(self):
        from agent_live import (
            resolve_live_vad_mode,
            build_live_vad_analyzer,
            build_gemini_live_vad_params,
        )

        # 1. 'both' (default): Silero VAD enabled + Gemini Internal VAD enabled (disabled=None)
        self.assertEqual(resolve_live_vad_mode(True, "both"), ("both", True, False))
        self.assertIsNotNone(build_live_vad_analyzer(True, "both"))
        self.assertIsNone(build_gemini_live_vad_params(True, "both"))

        # 2. 'gemini': Silero VAD disabled + Gemini Internal VAD enabled
        self.assertEqual(resolve_live_vad_mode(False, "gemini"), ("gemini", False, False))
        self.assertIsNone(build_live_vad_analyzer(False, "gemini"))
        self.assertIsNone(build_gemini_live_vad_params(False, "gemini"))

        # 3. 'silero': Silero VAD enabled + Gemini Internal VAD disabled (disabled=True)
        self.assertEqual(resolve_live_vad_mode(True, "silero"), ("silero", True, True))
        self.assertIsNotNone(build_live_vad_analyzer(True, "silero"))
        silero_only_params = build_gemini_live_vad_params(True, "silero")
        self.assertIsNotNone(silero_only_params)
        self.assertTrue(silero_only_params.disabled)


class TestVoiceCloningRouting(unittest.TestCase):
    def test_voice_cloning_key_loading(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import voice_profiles
        with tempfile.TemporaryDirectory() as folder:
            for gender, env in (("male", "CLONE_TTS_VOICE_KEY_MALE"), ("female", "CLONE_TTS_VOICE_KEY_FEMALE")):
                path = Path(folder) / f"{gender}.txt"
                path.write_text(f"dummy-{gender}-credential\n")
                with patch.dict(os.environ, {env: str(path)}):
                    self.assertEqual(voice_profiles.get_voice_cloning_key_file(gender), str(path))
                    self.assertEqual(voice_profiles.load_voice_cloning_key(gender), f"dummy-{gender}-credential")

    def test_clone_voice_matchers(self):
        import voice_profiles

        # Male matchers
        self.assertTrue(voice_profiles.is_male_clone_voice("Custom-Male"))
        self.assertTrue(voice_profiles.is_male_clone_voice("Chirp3-HD-Clone-Male"))
        self.assertTrue(voice_profiles.is_male_clone_voice("hi-IN-Chirp3-HD-Custom-Male"))
        self.assertFalse(voice_profiles.is_male_clone_voice("Custom-Female"))
        self.assertFalse(voice_profiles.is_male_clone_voice("Aoede"))
        self.assertFalse(voice_profiles.is_male_clone_voice(None))

        # Female matchers
        self.assertTrue(voice_profiles.is_female_clone_voice("Custom-Female"))
        self.assertTrue(voice_profiles.is_female_clone_voice("Chirp3-HD-Clone-Female"))
        self.assertTrue(voice_profiles.is_female_clone_voice("hi-IN-Chirp3-HD-Custom-Female"))
        self.assertFalse(voice_profiles.is_female_clone_voice("Custom-Male"))
        self.assertFalse(voice_profiles.is_female_clone_voice("Puck"))
        self.assertFalse(voice_profiles.is_female_clone_voice(None))

        # Custom clone matchers
        self.assertTrue(voice_profiles.is_custom_clone_voice("Custom-Male"))
        self.assertTrue(voice_profiles.is_custom_clone_voice("Custom-Female"))
        self.assertTrue(voice_profiles.is_custom_clone_voice("Custom-Key"))
        self.assertFalse(voice_profiles.is_custom_clone_voice("Aoede"))
        self.assertFalse(voice_profiles.is_custom_clone_voice(None))


class TestLiveAvatarRouting(unittest.TestCase):
    def test_resolve_prebuilt_avatar_name(self):
        from agent_live import resolve_prebuilt_avatar_name

        # Explicit prebuilt avatar names (case-insensitive)
        self.assertEqual(resolve_prebuilt_avatar_name("Vera", "debt-collector", "Gacrux", "female"), "Vera")
        self.assertEqual(resolve_prebuilt_avatar_name("kira", "debt-collector", "Gacrux", "female"), "Kira")
        self.assertEqual(resolve_prebuilt_avatar_name("leo", None, "Puck", "male"), "Leo")

        # Auto-match by persona or voice/gender
        self.assertEqual(resolve_prebuilt_avatar_name("auto", "hindi-assistant", "Gacrux", "female"), "Vera")
        self.assertEqual(resolve_prebuilt_avatar_name("auto", "banking-advisor", "Aoede", "female"), "Kira")
        self.assertEqual(resolve_prebuilt_avatar_name("auto", "tech-architect", "Puck", "male"), "Leo")
        self.assertEqual(resolve_prebuilt_avatar_name("custom", "custom", "Puck", "male"), "Ben")
        self.assertEqual(resolve_prebuilt_avatar_name("custom", "custom", "Kore", "female"), "Kira")

    def test_auto_avatar_follows_the_voice_before_the_default_gender(self):
        from agent_live import resolve_prebuilt_avatar_name

        self.assertEqual(resolve_prebuilt_avatar_name("auto", None, "Puck", "female"), "Ben")
        self.assertEqual(resolve_prebuilt_avatar_name("auto", None, "Achernar", "male"), "Kira")
        self.assertEqual(resolve_prebuilt_avatar_name("auto", None, "Custom-Live-Voice", "female"), "Kira",
                         "a recorded voice has no known gender, so the default decides")


class TestVoiceGender(unittest.TestCase):
    def test_every_studio_voice_label_agrees(self):
        import re
        import voice_profiles

        repo = os.path.dirname(server_dir)
        with open(os.path.join(repo, "demos/voice-studio/src/lib/voice-session.ts"), encoding="utf-8") as f:
            labels = dict(re.findall(r'\["([\w-]+)", "[^"]*\((Male|Female)\)"\]', f.read()))
        self.assertGreater(len(labels), 25)
        for voice, gender in labels.items():
            self.assertEqual(voice_profiles.voice_gender(voice), gender.lower(), voice)

    def test_voices_outside_the_list(self):
        import voice_profiles

        self.assertEqual(voice_profiles.voice_gender("Gacrux"), "female")
        self.assertEqual(voice_profiles.voice_gender("hi-IN-Chirp3-HD-Charon"), "male")
        for unknown in ("Custom-Live-Voice", "Custom-Key", "", None):
            self.assertIsNone(voice_profiles.voice_gender(unknown), unknown)

    def test_live_prompt_uses_the_voice_gender(self):
        from agent_live import compose_live_system_prompt
        import voice_profiles

        self.assertIn("male AI assistant", compose_live_system_prompt(None, voice_profiles.voice_gender("Puck"), "en-US"))

    def test_live_clone_voices_get_self_reference_grammar(self):
        from agent_live import (
            DEFAULT_LIVE_CLONE_VOICE_STYLE,
            LIVE_LANGUAGE_RULE,
            compose_live_system_prompt,
        )

        prompt = compose_live_system_prompt("Be terse.", "male", "hi-IN", voice="Gemini-Clone-Male")
        self.assertIn("सकता हूँ", prompt)
        self.assertIn(DEFAULT_LIVE_CLONE_VOICE_STYLE, prompt)
        self.assertTrue(prompt.startswith("Be terse.\n\nVOICE GENDER:"), prompt)
        self.assertTrue(prompt.endswith(LIVE_LANGUAGE_RULE.format(language="hi-IN")), prompt)
        custom = compose_live_system_prompt(
            "Be terse.", "male", "hi-IN", voice="Gemini-Clone-Male", voice_style="Whisper softly"
        )
        self.assertIn("VOICE DELIVERY STYLE: Deliver your speech with this vocal style: Whisper softly.", custom)
        self.assertNotIn(DEFAULT_LIVE_CLONE_VOICE_STYLE, custom)
        self.assertEqual(compose_live_system_prompt("Be terse.", "male", "hi-IN", voice="Puck"),
                         "Be terse.\n\n" + LIVE_LANGUAGE_RULE.format(language="hi-IN"),
                         "named voices are left to the persona")

    def test_cascade_prompt_injects_hinglish_language_rule_when_language_provided(self):
        from agent import CASCADE_LANGUAGE_RULE, compose_cascade_system_prompt

        prompt = compose_cascade_system_prompt(
            "Resolve INR 8,500 overdue balance.",
            tts_voice="Gemini-Clone-Male",
            clean_tts_model="gemini-3.8-flash-tts",
            persona_id="debt-collector",
            language="hi-IN,en-US",
        )
        self.assertIn(CASCADE_LANGUAGE_RULE.format(language="hi-IN"), prompt)
        self.assertIn("Hinglish for Hindi, not formal Hindi", prompt)
        self.assertIn("सकता हूँ", prompt)

        no_lang_rule = compose_cascade_system_prompt(
            "Tara base prompt.",
            tts_voice="Sulafat",
            clean_tts_model="gemini-3.8-flash-tts",
            persona_id="travel-concierge",
            language="en-IN",
            language_directive=False,
        )
        self.assertNotIn("LANGUAGE: Start the call", no_lang_rule)


    def test_normalize_custom_avatar_image_produces_704x1280_rgb_png(self):
        import io
        from PIL import Image
        from agent_live import normalize_custom_avatar_image

        # 1. Square RGBA input -> 704x1280 RGB PNG
        rgba_src = Image.new("RGBA", (420, 420), color=(90, 140, 210, 180))
        src_buf = io.BytesIO()
        rgba_src.save(src_buf, format="PNG")
        norm_bytes, meta = normalize_custom_avatar_image(src_buf.getvalue())

        self.assertEqual(meta["orig_size"], "420x420")
        self.assertEqual(meta["norm_size"], "704x1280")
        self.assertLess(len(norm_bytes), 5_000_000)

        with Image.open(io.BytesIO(norm_bytes)) as out_img:
            self.assertEqual(out_img.size, (704, 1280))
            self.assertEqual(out_img.format, "PNG")
            self.assertEqual(out_img.mode, "RGB")


class TestGemma4RateLimitFailover(unittest.TestCase):
    def test_gemma_4_maas_429_queue_full_retries_clears_stale_ttfb_and_fails_over_to_aistudio(self):
        import asyncio
        from decimal import Decimal
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        import agent
        from cascade_pricing import CascadeCostLedger

        self.assertEqual(agent.validate_llm_model("gemma-4-26b-a4b-it-aistudio"), "gemma-4-26b-a4b-it-aistudio")
        self.assertEqual(agent.validate_llm_model("gemma-4-26b-a4b-it"), "gemma-4-26b-a4b-it")
        self.assertFalse(agent.supports_cascade_audio_input("gemma-4-26b-a4b-it-aistudio"))
        self.assertFalse(agent.supports_cascade_audio_input("gemma-4-26b-a4b-it-maas"))

        class FakeBaseLLM:
            def __init__(self):
                self._settings = SimpleNamespace(model="gemma-4-26b-a4b-it-maas")
                self._project_id = "demo-proj"
                self._location = "global"
                self._my_ttfb_start = None
                self.base_calls = 0

            async def _stream_content(self, params_from_context):
                self.base_calls += 1
                self._my_ttfb_start = 100.0  # Simulate GoogleLLMService starting TTFB timer before RPC

                async def failing_gen():
                    raise RuntimeError(
                        '429 Too Many Requests. {\'message\': \'{"error":{"code":429,"message":"The request queue is full.","status":"RESOURCE_EXHAUSTED"}}\'}'
                    )
                    yield  # pragma: no cover

                return failing_gen()

        class TestVertexGemma(agent._MeteredGeminiLLMMixin, FakeBaseLLM):
            _cascade_provider = "vertex"

        async def run_scenario():
            # 1) Failover succeeds when AI Studio fallback stream yields chunks
            svc = TestVertexGemma()
            ledger = CascadeCostLedger("sess-gemma-failover", skip_stt=False)
            svc._cascade_meter = ledger
            svc._cost_input_mode = "text"

            fallback_chunk = SimpleNamespace(
                usage_metadata=SimpleNamespace(
                    prompt_token_count=798,
                    candidates_token_count=41,
                    cached_content_token_count=0,
                    thoughts_token_count=0,
                    total_token_count=839,
                    prompt_tokens_details=None,
                    cache_tokens_details=None,
                )
            )

            async def fake_aistudio_stream():
                yield fallback_chunk

            with patch("asyncio.sleep", new=AsyncMock()), \
                 patch.object(svc, "_open_gemma_aistudio_fallback", new=AsyncMock(return_value=fake_aistudio_stream())):
                stream = await svc._stream_content(SimpleNamespace())
                received = [c async for c in stream]

            self.assertEqual(len(received), 1)
            self.assertEqual(svc.base_calls, 3)  # Initial attempt + 2 retries before AI Studio failover
            self.assertEqual(svc._active_turn_model, "gemma-4-26b-a4b-it")
            snap = ledger.snapshot()
            llm_stage = snap["stages"][1]
            self.assertTrue(llm_stage["complete"])
            self.assertEqual(Decimal(llm_stage["known_usd"]), Decimal("0"))
            self.assertEqual(llm_stage["rates"][0]["provider"], "gemini")
            self.assertEqual(llm_stage["rates"][0]["model"], "gemma-4-26b-a4b-it")

            # 2) If no fallback key is available, _my_ttfb_start is cleared so Turn N+1 never inherits a 15.6s stale timer
            svc_no_fb = TestVertexGemma()
            with patch("asyncio.sleep", new=AsyncMock()), \
                 patch.object(svc_no_fb, "_open_gemma_aistudio_fallback", new=AsyncMock(return_value=None)):
                with self.assertRaisesRegex(RuntimeError, "request queue is full"):
                    stream2 = await svc_no_fb._stream_content(SimpleNamespace())
                    async for _ in stream2:
                        pass
            self.assertIsNone(svc_no_fb._my_ttfb_start)

            # 3) G1 regression: when open_base raises on stream open (before yielding a generator) AND
            #    AI Studio fallback ALSO arms _my_ttfb_start then raises, _my_ttfb_start is reset to None
            #    and the cost ledger stage is marked failed (never stuck 'Awaiting final provider usage').
            class RaiseOnOpenBase:
                def __init__(self):
                    self._settings = SimpleNamespace(model="gemma-4-26b-a4b-it-maas")
                    self._project_id = "demo-proj"
                    self._location = "global"
                    self._my_ttfb_start = None
                    self.open_calls = 0

                async def _stream_content(self, params_from_context):
                    self.open_calls += 1
                    self._my_ttfb_start = 100.0
                    err = RuntimeError("429 Too Many Requests: The request queue is full.")
                    err.code = 429
                    raise err

            class RaiseOnOpenVertexGemma(agent._MeteredGeminiLLMMixin, RaiseOnOpenBase):
                _cascade_provider = "vertex"

            svc_both_fail = RaiseOnOpenVertexGemma()
            ledger_fail = CascadeCostLedger("sess-gemma-both-fail", skip_stt=False)
            svc_both_fail._cascade_meter = ledger_fail
            svc_both_fail._cost_input_mode = "text"

            async def failing_aistudio_open(_ctx):
                svc_both_fail._my_ttfb_start = 200.0
                # Simulate real _open_gemma_aistudio_fallback try/except resetting _my_ttfb_start,
                # AND verify _open_initial's outer handler also resets even if a custom hook forgot.
                raise RuntimeError("AI Studio fallback 503 unavailable")

            with patch("asyncio.sleep", new=AsyncMock()), \
                 patch.object(svc_both_fail, "_open_gemma_aistudio_fallback", side_effect=failing_aistudio_open):
                with self.assertRaisesRegex(RuntimeError, "AI Studio fallback 503 unavailable"):
                    await svc_both_fail._stream_content(SimpleNamespace())

            self.assertEqual(svc_both_fail.open_calls, 3)
            self.assertIsNone(svc_both_fail._my_ttfb_start)
            fail_stage = ledger_fail.snapshot()["stages"][1]
            self.assertFalse(fail_stage["complete"])
            self.assertIn("LLM request failed before final usage", fail_stage["issues"])
            self.assertNotIn("Awaiting final provider usage", fail_stage["issues"])

            # 4) G2 regression: non-429 errors whose message contains '1429' are NOT treated as rate limits
            err_400_with_1429 = RuntimeError("400 Bad Request: input token count (1429) exceeds context limit")
            err_400_with_1429.code = 400
            self.assertFalse(agent.CustomGoogleVertexLLMService._is_rate_limit_error(err_400_with_1429))
            plain_1429 = RuntimeError("Invalid argument: prompt has 1429 tokens")
            self.assertFalse(agent.CustomGoogleVertexLLMService._is_rate_limit_error(plain_1429))
            real_429 = RuntimeError("429 Too Many Requests: The request queue is full.")
            self.assertTrue(agent.CustomGoogleVertexLLMService._is_rate_limit_error(real_429))

        asyncio.run(run_scenario())


if __name__ == "__main__":
    unittest.main()




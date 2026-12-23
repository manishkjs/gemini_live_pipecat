"""Unit tests for Gemini Live setup optimizations (turn_coverage, custom_vocabulary, labels, SDK)."""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

server_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if server_dir not in sys.path:
    sys.path.insert(0, server_dir)

import agent_live
import live_config
from google.genai import _common, _live_converters as lc, types


class TestLiveConfigOptimizations(unittest.TestCase):
    def test_resolve_live_turn_coverage_defaults_overrides_and_disable(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_LIVE_TURN_COVERAGE", None)
            self.assertEqual(
                live_config.resolve_live_turn_coverage(), "TURN_INCLUDES_ONLY_ACTIVITY"
            )
        for off in ("0", "false", "OFF", "none", "unspecified", "TURN_COVERAGE_UNSPECIFIED"):
            self.assertIsNone(live_config.resolve_live_turn_coverage(off), msg=off)
        self.assertEqual(
            live_config.resolve_live_turn_coverage("turn_includes_all_input"),
            "TURN_INCLUDES_ALL_INPUT",
        )
        self.assertEqual(
            live_config.resolve_live_turn_coverage("TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO"),
            "TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO",
        )
        # Unknown/garbage falls back to safe default.
        self.assertEqual(
            live_config.resolve_live_turn_coverage("BOGUS_VALUE"),
            "TURN_INCLUDES_ONLY_ACTIVITY",
        )
        with patch.dict(os.environ, {"GEMINI_LIVE_TURN_COVERAGE": "off"}):
            self.assertIsNone(live_config.resolve_live_turn_coverage())

    def test_normalize_live_custom_vocabulary_persona_dedup_cap_and_env(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_LIVE_CUSTOM_VOCAB_ENABLED", None)
            os.environ.pop("GEMINI_LIVE_CUSTOM_VOCABULARY", None)
            # Alias resolves to canonical persona vocabulary.
            pragya_vocab = live_config.normalize_live_custom_vocabulary("pragya")
            self.assertIn("Lamborghini", pragya_vocab)
            self.assertIn("Revuelto", pragya_vocab)
            self.assertEqual(
                pragya_vocab,
                live_config.normalize_live_custom_vocabulary("lamborghini-concierge"),
            )
            # Unknown persona returns empty list.
            self.assertEqual(live_config.normalize_live_custom_vocabulary("unknown-id"), [])
            # Case-insensitive dedup preserves first casing; blanks and non-strings ignored.
            merged = live_config.normalize_live_custom_vocabulary(
                "debt-collector",
                extra_terms=["sahaj   finance", "  ", "QwikPay", "qwikpay", 123],  # type: ignore[list-item]
            )
            self.assertEqual(merged.count("Sahaj Finance"), 1)
            self.assertNotIn("sahaj finance", merged)
            self.assertEqual(merged[-1], "QwikPay")
            # Hard cap at 1,000 terms.
            many = [f"Term{i}" for i in range(1200)]
            capped = live_config.normalize_live_custom_vocabulary(None, extra_terms=many)
            self.assertEqual(len(capped), 1000)
            # Bare str / bytes extra_terms must not be split into individual characters.
            self.assertEqual(
                live_config.normalize_live_custom_vocabulary(None, extra_terms="Sahaj"),
                ["Sahaj"],
            )
            self.assertEqual(
                live_config.normalize_live_custom_vocabulary(None, extra_terms=b"raw"),  # type: ignore[arg-type]
                [],
            )

        with patch.dict(os.environ, {"GEMINI_LIVE_CUSTOM_VOCABULARY": "Xylotek, Traefik"}):
            env_vocab = live_config.normalize_live_custom_vocabulary(None)
            self.assertEqual(env_vocab, ["Xylotek", "Traefik"])

        with patch.dict(os.environ, {"GEMINI_LIVE_CUSTOM_VOCAB_ENABLED": "0"}):
            self.assertEqual(live_config.normalize_live_custom_vocabulary("debt-collector"), [])

    def test_normalize_and_build_live_billing_labels(self) -> None:
        cleaned = live_config.normalize_live_billing_labels({
            "Persona": "Lamborghini Concierge!",
            "1bad_key": "ignored",
            "_underscore_start": "ignored_because_leading_underscore",
            "-dash_start": "ignored_because_leading_dash",
            "": "ignored",
            "none_val": None,
            "dict_val": {"nested": 1},
            "list_val": ["a", "b"],
            "a" * 80 + "1": "first_wins",
            "a" * 80 + "2": "second_dropped",
            "ok_key": "V2V-Demo_01",
            123: "non-str-key",  # type: ignore[dict-item]
        })
        self.assertEqual(cleaned["persona"], "lamborghini-concierge")
        self.assertNotIn("1bad_key", cleaned)
        self.assertNotIn("_underscore_start", cleaned)
        self.assertNotIn("underscore_start", cleaned)
        self.assertNotIn("dash_start", cleaned)
        self.assertNotIn("none_val", cleaned)
        self.assertNotIn("dict_val", cleaned)
        self.assertNotIn("list_val", cleaned)
        self.assertEqual(cleaned["a" * 63], "first_wins")
        self.assertEqual(cleaned["ok_key"], "v2v-demo_01")

        # Cap at 64 labels.
        big = {f"k{i}": f"v{i}" for i in range(80)}
        self.assertEqual(len(live_config.normalize_live_billing_labels(big)), 64)

        # Untrusted / PII / punctuation-only persona_id collapses to "custom"; punct app_version omitted.
        for bad_pid in ("alice@example.com", "user-phone-9876543210", "unknown-id", "!!!", "🤖"):
            lbl = live_config.build_live_billing_labels(bad_pid, app_version="---", include_env=False)
            self.assertEqual(lbl, {"persona": "custom", "mode": "live", "transport": "web"}, msg=bad_pid)

        with patch.dict(os.environ, {"K_REVISION": "v2v-demo-00143-cxm"}, clear=False):
            os.environ.pop("GEMINI_LIVE_LABELS_ENABLED", None)
            labels = live_config.build_live_billing_labels("tara", telephony_mode=True)
            self.assertEqual(
                labels,
                {
                    "persona": "travel-concierge",
                    "mode": "live",
                    "transport": "vobiz",
                    "app_version": "v2v-demo-00143-cxm",
                },
            )

        with patch.dict(os.environ, {"GEMINI_LIVE_LABELS_ENABLED": "0"}):
            self.assertEqual(live_config.build_live_billing_labels("tara"), {})

    def test_classify_live_opt_rejection_explicit_only(self) -> None:
        for label_msg in (
            'Unknown name "labels" at setup',
            "Unknown field: labels",
            "labels is not supported in this region",
            "Invalid argument: labels are not supported for this model.",
            "Unsupported field: labels",
            "field labels is not allowed in BidiGenerateContentSetup",
            "Invalid label value: v2v-demo-00143-cxm",
            "unknown field `labels` at setup",
            "setup.labels is invalid",
        ):
            self.assertEqual(
                agent_live.classify_live_opt_rejection(
                    RuntimeError(label_msg),
                    turn_coverage=True,
                    custom_vocabulary=True,
                    labels=True,
                ),
                {"labels"},
                msg=label_msg,
            )
        self.assertEqual(
            agent_live.classify_live_opt_rejection(
                RuntimeError("Invalid field turnCoverage"),
                turn_coverage=True,
            ),
            {"turn_coverage"},
        )
        self.assertEqual(
            agent_live.classify_live_opt_rejection(
                RuntimeError("custom_vocabulary is not supported"),
                custom_vocabulary=True,
            ),
            {"custom_vocabulary"},
        )
        # Negative cases: generic/auth/quota/outage/voice/prose errors must NOT blame optional fields.
        for msg in (
            "401 UNAUTHENTICATED",
            "429 RESOURCE_EXHAUSTED on labels quota",
            "503 Service Unavailable for turn_coverage",
            "replicated_voice_config rejected",
            "network timeout",
            "400 API error mentioning labels in docs",
        ):
            self.assertEqual(
                agent_live.classify_live_opt_rejection(
                    RuntimeError(msg),
                    turn_coverage=True,
                    custom_vocabulary=True,
                    labels=True,
                ),
                set(),
                msg=msg,
            )

    def test_google_genai_version_at_least_3_4_0(self) -> None:
        ver = importlib.metadata.version("google-genai")
        m = re.match(r"^(\d+)\.(\d+)\.(\d+)", ver)
        self.assertIsNotNone(m, f"Unparseable google-genai version: {ver}")
        parts = tuple(int(m.group(i)) for i in (1, 2, 3))
        self.assertGreaterEqual(parts, (3, 4, 0), f"Expected google-genai >= 3.4.0, got {ver}")


class TestLiveOptimizationsWireAndFallback(unittest.IsolatedAsyncioTestCase):
    def _make_mixin_stub(self) -> agent_live.GeminiSessionLoggerMixin:
        svc = agent_live.GeminiSessionLoggerMixin.__new__(agent_live.GeminiSessionLoggerMixin)
        svc._disabled_live_opts = set()
        svc._active_live_opts = set()
        svc._live_custom_vocabulary = ["Sahaj Finance", "UPI"]
        svc._live_billing_labels = {"persona": "debt-collector", "mode": "live", "transport": "web"}
        return svc

    def test_apply_preserves_aad_and_scopes_custom_vocab_to_vertex_input(self) -> None:
        svc = self._make_mixin_stub()
        aad = types.AutomaticActivityDetection(disabled=True)

        # Vertex: gets turn_coverage (preserving AAD), custom_vocabulary on input ONLY, and labels.
        v_cfg = types.LiveConnectConfig(
            realtime_input_config=types.RealtimeInputConfig(automatic_activity_detection=aad),
            input_audio_transcription=types.AudioTranscriptionConfig(language_codes=["en-IN"]),
            output_audio_transcription=types.AudioTranscriptionConfig(language_codes=["en-IN"]),
        )
        svc._apply_live_optimizations(v_cfg, is_vertex=True)
        self.assertTrue(v_cfg.realtime_input_config.automatic_activity_detection.disabled)
        self.assertEqual(
            v_cfg.realtime_input_config.turn_coverage,
            types.TurnCoverage.TURN_INCLUDES_ONLY_ACTIVITY,
        )
        self.assertEqual(v_cfg.input_audio_transcription.custom_vocabulary, ["Sahaj Finance", "UPI"])
        self.assertIsNone(v_cfg.output_audio_transcription.custom_vocabulary)
        self.assertEqual(v_cfg.labels, {"persona": "debt-collector", "mode": "live", "transport": "web"})

        # Verify wire serialization through google-genai 3.4.0 vertex converter (matching AsyncLive.connect).
        d = _common.convert_to_dict(
            lc._LiveConnectParameters_to_vertex(
                MagicMock(),
                {"model": "google/gemini-3.8-live", "config": v_cfg.model_dump(exclude_none=True)},
                {},
            )
        )
        d.pop("config", None)
        wire = json.loads(json.dumps(_common.encode_unserializable_types(d)))
        self.assertEqual(wire["setup"]["realtimeInputConfig"]["turn_coverage"], "TURN_INCLUDES_ONLY_ACTIVITY")
        self.assertEqual(wire["setup"]["inputAudioTranscription"]["custom_vocabulary"], ["Sahaj Finance", "UPI"])
        self.assertEqual(wire["setup"]["labels"]["persona"], "debt-collector")

        # AI Studio (mldev): gets turn_coverage ONLY (omits Vertex-only custom_vocabulary and labels).
        m_cfg = types.LiveConnectConfig(
            input_audio_transcription=types.AudioTranscriptionConfig(),
        )
        svc._apply_live_optimizations(m_cfg, is_vertex=False)
        self.assertEqual(
            m_cfg.realtime_input_config.turn_coverage,
            types.TurnCoverage.TURN_INCLUDES_ONLY_ACTIVITY,
        )
        self.assertIsNone(m_cfg.input_audio_transcription.custom_vocabulary)
        self.assertIsNone(m_cfg.labels)
        dm = _common.convert_to_dict(
            lc._LiveConnectParameters_to_mldev(
                MagicMock(),
                {"model": "models/gemini-live-1", "config": m_cfg.model_dump(exclude_none=True)},
                {},
            )
        )
        dm.pop("config", None)
        m_wire = json.loads(json.dumps(_common.encode_unserializable_types(dm)))
        self.assertEqual(m_wire["setup"]["realtimeInputConfig"]["turn_coverage"], "TURN_INCLUDES_ONLY_ACTIVITY")
        self.assertNotIn("labels", m_wire["setup"])
        self.assertNotIn("custom_vocabulary", m_wire["setup"].get("inputAudioTranscription", {}))

        # input_audio_transcription=None is handled cleanly.
        none_tx_cfg = types.LiveConnectConfig()
        svc._apply_live_optimizations(none_tx_cfg, is_vertex=True)
        self.assertNotIn("custom_vocabulary", svc._active_live_opts)

    async def test_rejection_is_idempotent_and_does_not_burn_pipecat_failure_budget(self) -> None:
        from google.genai.errors import APIError

        svc = object.__new__(agent_live.CustomGeminiLiveVertexLLMService)
        svc._disabled_live_opts = set()
        svc._active_live_opts = set()
        svc._live_custom_vocabulary = ["Sahaj Finance", "UPI"]
        svc._live_billing_labels = {"persona": "debt-collector", "mode": "live", "transport": "web"}
        svc._replicated_voice_sample = b"fake-wav"
        svc._avatar_custom_image = None
        svc._fallback_voice_name = "Aoede"
        svc._session_ready_for_media_check = False
        svc._consecutive_failures = 0
        svc._disconnecting = False
        svc.push_error = AsyncMock()

        # 1. Sequentially reject all 3 optional fields + custom voice (4 errors > MAX_CONSECUTIVE_FAILURES=3).
        errors = [
            RuntimeError("Unsupported field: labels"),
            RuntimeError('Unknown name "custom_vocabulary" at setup'),
            RuntimeError("Invalid field turnCoverage"),
            APIError(1007, {"error": {"message": "replicated_voice_config rejected"}}),
        ]
        for err in errors:
            cfg = types.LiveConnectConfig(
                input_audio_transcription=types.AudioTranscriptionConfig(language_codes=["en-IN"])
            )
            svc._apply_live_optimizations(cfg, is_vertex=True)
            svc._session_ready_for_media_check = False
            should_reconnect = await svc._handle_connection_error(err)
            self.assertTrue(should_reconnect, msg=f"Failed to retry on {err}")

        # 3 optional-field rejections consumed 0 failures; only the custom voice rejection counted (1/3).
        self.assertEqual(svc._consecutive_failures, 1)
        self.assertEqual(svc._disabled_live_opts, {"labels", "custom_vocabulary", "turn_coverage"})
        self.assertIsNone(svc._replicated_voice_sample)
        svc.push_error.assert_not_called()

        # 5th attempt has all 3 optional fields omitted.
        clean_cfg = types.LiveConnectConfig(
            input_audio_transcription=types.AudioTranscriptionConfig(language_codes=["en-IN"])
        )
        svc._apply_live_optimizations(clean_cfg, is_vertex=True)
        self.assertIsNone(clean_cfg.labels)
        self.assertIsNone(clean_cfg.input_audio_transcription.custom_vocabulary)
        self.assertIsNone(clean_cfg.realtime_input_config)

        # 2. Idempotency: calling _reject_live_optimizations twice on the same error returns empty on 2nd call.
        svc._disabled_live_opts = set()
        svc._active_live_opts = {"labels", "turn_coverage"}
        err_dup = RuntimeError('Unknown name "labels"')
        self.assertEqual(svc._reject_live_optimizations(err_dup), {"labels"})
        self.assertEqual(svc._reject_live_optimizations(err_dup), set())
        self.assertEqual(svc._active_live_opts, {"turn_coverage"})

        # 3. Mid-session (was_ready=True) error must NOT disable optional fields and DOES increment failure count.
        svc._disabled_live_opts = set()
        svc._active_live_opts = {"labels"}
        svc._session_ready_for_media_check = True
        svc._consecutive_failures = 0
        await svc._handle_connection_error(RuntimeError('Unknown name "labels"'))
        self.assertEqual(svc._disabled_live_opts, set())
        self.assertEqual(svc._consecutive_failures, 1)


if __name__ == "__main__":
    unittest.main()

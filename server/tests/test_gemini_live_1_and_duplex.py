"""Unit and route tests for Gemini Live 1 (GA) and Gemini Live Duplex 1 (WebRTC broker)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

import agent_live
import live_interactions
from tool_catalog import uses_per_card_live_tool_swap


class _DummyLoggerHost(agent_live.GeminiSessionLoggerMixin):
    def __init__(self) -> None:
        self.pushed = []
        self._last_turn_usage = None
        self._context_compression_enabled = False
        self._last_prompt_tokens = 0

    async def push_frame(self, frame, *_args, **_kwargs) -> None:
        self.pushed.append(frame)


class _FakeBaseLive:
    async def _handle_msg_usage_metadata(self, _message) -> None:
        return None


class _UsageHost(agent_live.GeminiSessionLoggerMixin, _FakeBaseLive):
    def __init__(self) -> None:
        self.pushed = []
        self._last_turn_usage = None
        self._context_compression_enabled = False
        self._last_prompt_tokens = 0

    async def push_frame(self, frame, *_args, **_kwargs) -> None:
        self.pushed.append(frame)


class GeminiLive1RoutingAndCompatTests(unittest.TestCase):
    def test_resolve_live_model_gateway_includes_live_1_and_duplex(self) -> None:
        self.assertEqual(agent_live.resolve_live_model_gateway("gemini-live-1"), (True, "gemini-live-1"))
        self.assertEqual(agent_live.resolve_live_model_gateway("gemini-live-1-aistudio"), (True, "gemini-live-1"))
        self.assertEqual(
            agent_live.resolve_live_model_gateway("gemini-live-duplex-1"),
            (True, "gemini-live-duplex-1"),
        )
        self.assertEqual(agent_live.resolve_live_model_gateway("gemini-3.8-live"), (False, "gemini-3.8-live"))

    def _make_svc(self, model: str, thinking_level: str | None = None):
        svc = agent_live.CustomGeminiLiveLLMService.__new__(agent_live.CustomGeminiLiveLLMService)
        thinking = {"thinking_level": thinking_level} if thinking_level is not None else {}
        svc._settings = SimpleNamespace(model=model, thinking=thinking)
        return svc

    def test_gemini_live_1_overrides_pipecat_1_16_quirks(self) -> None:
        svc = self._make_svc("models/gemini-live-1")
        self.assertTrue(svc._is_gemini_live_1)
        self.assertTrue(svc._is_gemini_3)
        self.assertIsNone(svc._get_history_config())
        self.assertTrue(svc._tools_default_to_non_blocking)
        self.assertFalse(svc._expects_interaction_status)
        self.assertTrue(svc._supports_blocking_tools)

        svc_min = self._make_svc("models/gemini-live-1", "minimal")
        self.assertFalse(svc_min._expects_interaction_status)
        self.assertTrue(svc_min._supports_blocking_tools)

        for lvl in ("low", "medium", "high"):
            svc_tt = self._make_svc("models/gemini-live-1", lvl)
            self.assertTrue(svc_tt._expects_interaction_status, f"level={lvl}")
            self.assertFalse(svc_tt._supports_blocking_tools, f"level={lvl}")

        svc_4 = self._make_svc("models/gemini-4-live")
        self.assertFalse(svc_4._is_gemini_live_1)
        self.assertIsNotNone(svc_4._get_history_config())

    def test_resolve_live_voice_name_allows_extended_voices_on_live_1_and_duplex(self) -> None:
        for model in ("gemini-live-1", "gemini-live-duplex-1"):
            self.assertEqual(agent_live.resolve_live_voice_name("Fola", "female", model), "Fola")
            self.assertEqual(
                agent_live.resolve_live_voice_name("en-in-csagent-4", "female", model),
                "en-in-csagent-4",
            )
        # Negative case: legacy 3.8 falls back for Daikon voices.
        self.assertEqual(agent_live.resolve_live_voice_name("Fola", "female", "gemini-3.8-live"), "Aoede")

    def test_usage_metadata_forwards_and_sums_cache_details(self) -> None:
        host = _UsageHost()
        msg = SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=6790,
                response_token_count=64,
                total_token_count=7078,
                cached_content_token_count=2116,
                thoughts_token_count=224,
                tool_use_prompt_token_count=0,
                prompt_tokens_details=[
                    SimpleNamespace(modality="MediaModality.TEXT", token_count=6718),
                    SimpleNamespace(modality="MediaModality.AUDIO", token_count=72),
                ],
                response_tokens_details=[
                    SimpleNamespace(modality="MediaModality.AUDIO", token_count=64),
                ],
                cache_tokens_details=[
                    SimpleNamespace(modality="MediaModality.TEXT", token_count=1000),
                    SimpleNamespace(modality="TEXT", token_count=1094),
                    SimpleNamespace(modality="MediaModality.AUDIO", token_count=22),
                    SimpleNamespace(modality="TEXT", token_count=-5),
                    SimpleNamespace(modality="TEXT", token_count=True),
                    SimpleNamespace(modality="TEXT", token_count=None),
                ],
                tool_use_prompt_tokens_details=[],
            )
        )
        asyncio.run(host._handle_msg_usage_metadata(msg))
        self.assertEqual(len(host.pushed), 1)
        usage = host.pushed[0].message["data"]["payload"]["usage"]
        self.assertEqual(usage["cached_content_token_count"], 2116)
        self.assertEqual(usage["cache_details"], {"text": 2094, "audio": 22})
        self.assertEqual(usage["prompt_details"], {"text": 6718, "audio": 72})

    def test_tool_swap_false_for_gemini_live_1_even_with_clone_voice(self) -> None:
        self.assertFalse(
            uses_per_card_live_tool_swap(
                "travel-concierge",
                bot_type="gemini-live",
                model="gemini-live-1",
                avatar_enabled=False,
                voice="Gemini-Clone-Male",
                has_custom_voice_audio=False,
            )
        )


class LiveInteractionsBrokerTests(unittest.TestCase):
    def test_normalizers_and_redaction(self) -> None:
        self.assertEqual(live_interactions.normalize_duplex_thinking_level(None), "medium")
        self.assertEqual(live_interactions.normalize_duplex_thinking_level("off"), "medium")
        self.assertEqual(live_interactions.normalize_duplex_thinking_level("minimal"), "medium")
        self.assertEqual(live_interactions.normalize_duplex_thinking_level("LOW"), "low")
        with self.assertRaises(ValueError):
            live_interactions.normalize_duplex_thinking_level("ultra")

        self.assertEqual(live_interactions.normalize_duplex_voice("Fola"), "Fola")
        self.assertEqual(live_interactions.normalize_duplex_voice("en-in-csagent-4"), "en-in-csagent-4")
        for bad_voice in ("Gemini-Clone-Male", "Gemini-Clone-Female", "Custom-Live-Voice", "Custom-Male", "bad voice!"):
            with self.assertRaises(ValueError, msg=bad_voice):
                live_interactions.normalize_duplex_voice(bad_voice)

        redacted = live_interactions.redact_upstream_text(
            "failed key=AIzaSyTEST1234567890 tok=auth_tokens/abcdef1234567890 vk=voicekey_ABCDEFGH123456"
        )
        self.assertNotIn("AIzaSy", redacted)
        self.assertNotIn("abcdef1234567890", redacted)
        self.assertNotIn("voicekey_", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_store_bounds_and_owner_isolation(self) -> None:
        store = live_interactions.LiveInteractionStore(max_sessions=2)
        for i in range(3):
            store.put(
                live_interactions.LiveInteractionRecord(
                    interaction_id=f"interaction_{i}_12345678",
                    owner="alice@example.com",
                    model="gemini-live-duplex-1",
                    persona_id="custom",
                    voice="Fola",
                    auth_token_suffix=f"suf{i}",
                )
            )
        with self.assertRaises(KeyError):
            store.get_owned("interaction_0_12345678", "alice@example.com")
        rec = store.get_owned("interaction_2_12345678", "alice@example.com")
        self.assertEqual(rec.auth_token_suffix, "suf2")
        with self.assertRaises(PermissionError):
            store.get_owned("interaction_2_12345678", "bob@example.com")

    def test_create_execute_and_revoke_lifecycle(self) -> None:
        seen_requests: list[tuple[str, str, dict | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode()) if request.content else None
            seen_requests.append((request.method, str(request.url), body))
            if request.method == "POST" and request.url.path == "/v1beta/interactions":
                return httpx.Response(200, json={"id": "v1_test_interaction_12345678"})
            if request.method == "POST" and request.url.path.endswith("/auth_tokens"):
                return httpx.Response(
                    200,
                    json={"auth_token": "auth_tokens/deadbeef12345678", "expires_at": "2026-12-17T03:00:00Z"},
                )
            if request.method == "DELETE":
                return httpx.Response(200, json={})
            return httpx.Response(404, json={"error": "not found"})

        store = live_interactions.LiveInteractionStore()

        async def _run() -> None:
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                with patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaSyFAKEKEYFORUNITTEST12345"}):
                    created = await live_interactions.create_duplex_session(
                        owner="alice@example.com",
                        persona_id="custom",
                        voice="Fola",
                        language="en-US",
                        thinking_level="minimal",
                        store=store,
                        http_client=client,
                    )
                self.assertEqual(created["interaction_id"], "v1_test_interaction_12345678")
                self.assertEqual(created["thinking_level"], "medium")
                self.assertEqual(created["auth_token"], "auth_tokens/deadbeef12345678")
                self.assertNotIn("AIzaSyFAKEKEYFORUNITTEST12345", json.dumps(created))

                create_body = seen_requests[0][2]
                self.assertIsNotNone(create_body)
                self.assertFalse(create_body["store"])
                self.assertEqual(create_body["model"], "gemini-live-duplex-1")
                self.assertEqual(create_body["generation_config"]["thinking_level"], "medium")

                # Execute registered tool as owner.
                res = await live_interactions.execute_duplex_tool(
                    interaction_id=created["interaction_id"],
                    owner="alice@example.com",
                    name="get_current_time",
                    call_id="c1",
                    arguments={"is_explicit_request": True},
                    store=store,
                )
                self.assertFalse(res["is_error"])
                self.assertIn("time", res["result"])

                # Reject wrong owner and unregistered tool.
                with self.assertRaises(PermissionError):
                    await live_interactions.execute_duplex_tool(
                        interaction_id=created["interaction_id"],
                        owner="mallory@example.com",
                        name="get_current_time",
                        call_id="c2",
                        arguments={},
                        store=store,
                    )
                with self.assertRaises(ValueError):
                    await live_interactions.execute_duplex_tool(
                        interaction_id=created["interaction_id"],
                        owner="alice@example.com",
                        name="unregistered_tool",
                        call_id="c3",
                        arguments={},
                        store=store,
                    )

                # Timeout returns is_error=True instead of hanging.
                async def _slow(_params):
                    await asyncio.sleep(0.2)

                store.get_owned(created["interaction_id"], "alice@example.com").handlers["slow_tool"] = _slow
                with patch.object(live_interactions, "TOOL_TIMEOUT_SECS", 0.02):
                    timeout_res = await live_interactions.execute_duplex_tool(
                        interaction_id=created["interaction_id"],
                        owner="alice@example.com",
                        name="slow_tool",
                        call_id="c4",
                        arguments={},
                        store=store,
                    )
                self.assertTrue(timeout_res["is_error"])

                # Wrong owner cannot revoke.
                with self.assertRaises(PermissionError):
                    await live_interactions.revoke_duplex_token(
                        interaction_id=created["interaction_id"],
                        owner="mallory@example.com",
                        store=store,
                        http_client=client,
                    )

                # Owner revokes and strips auth_tokens/ prefix in DELETE path.
                with patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaSyFAKEKEYFORUNITTEST12345"}):
                    rev = await live_interactions.revoke_duplex_token(
                        interaction_id=created["interaction_id"],
                        owner="alice@example.com",
                        store=store,
                        http_client=client,
                    )
                self.assertTrue(rev["revoked"])
                self.assertTrue(seen_requests[-1][1].endswith("/auth_tokens/deadbeef12345678"))
                self.assertNotIn("auth_tokens/auth_tokens", seen_requests[-1][1])

        asyncio.run(_run())


class LiveInteractionsRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from fastapi.testclient import TestClient
        import server

        cls.server = server
        cls.client = TestClient(server.app)

    def test_connect_and_vobiz_reject_incompatible_live_models(self) -> None:
        r_duplex = self.client.post("/connect?bot_type=gemini-live&model=gemini-live-duplex-1", json={})
        self.assertEqual(r_duplex.status_code, 400)
        self.assertIn("Live Interactions", r_duplex.json()["detail"])

        r_avatar = self.client.post(
            "/connect?bot_type=gemini-live&model=gemini-live-1&avatar_enabled=true",
            json={},
        )
        self.assertEqual(r_avatar.status_code, 400)
        self.assertIn("Live Avatar", r_avatar.json()["detail"])

        r_wav = self.client.post(
            "/connect?bot_type=gemini-live&model=gemini-live-1&voice=Custom-Live-Voice",
            json={},
        )
        self.assertEqual(r_wav.status_code, 400)

        r_vobiz = self.client.post(
            "/api/telephony/vobiz/call",
            json={"to": "+919876543210", "engine": "live", "model": "gemini-live-duplex-1"},
        )
        self.assertEqual(r_vobiz.status_code, 400)

    def test_live_interactions_session_route_validation_and_origin(self) -> None:
        r_clone = self.client.post(
            "/api/live-interactions/session",
            json={"model": "gemini-live-duplex-1", "voice": "Gemini-Clone-Male"},
        )
        self.assertEqual(r_clone.status_code, 400)

        r_origin = self.client.post(
            "/api/live-interactions/session",
            headers={"Origin": "https://evil.example.com"},
            json={"model": "gemini-live-duplex-1", "voice": "Fola"},
        )
        self.assertEqual(r_origin.status_code, 403)


if __name__ == "__main__":
    unittest.main()

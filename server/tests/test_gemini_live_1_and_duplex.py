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
from shared_session_store import SQLiteSharedStore
from tool_catalog import uses_per_card_live_tool_swap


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
        for raw in ("gemini-live-1", "gemini-live-1-aistudio", "models/gemini-live-1", " google/Gemini-Live-1 "):
            self.assertEqual(agent_live.resolve_live_model_gateway(raw), (True, "gemini-live-1"), raw)
        for raw in ("gemini-live-duplex-1", "models/gemini-live-duplex-1", "google/GEMINI-LIVE-DUPLEX-1", " gemini-live-duplex-1 "):
            self.assertEqual(agent_live.resolve_live_model_gateway(raw), (True, "gemini-live-duplex-1"), raw)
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

    def test_protocol_1007_never_blames_voice_clone_and_voice_key_sets_distinct_code(self) -> None:
        unpaired = RuntimeError(
            "1007 None. Unpaired realtime_input.activity_end: "
            "send activity_start before streaming input and activity_end when done."
        )
        self.assertEqual(
            agent_live.classify_custom_media_rejection(unpaired, avatar=False, voice=True),
            set(),
        )
        # Mid-session unnamed 1007 must not blame custom media when require_explicit_match=True.
        generic_1007 = SimpleNamespace(code=1007, details="Invalid payload in realtime message.")
        self.assertEqual(
            agent_live.classify_custom_media_rejection(
                generic_1007, avatar=True, voice=True, require_explicit_match=True
            ),
            set(),
        )
        # Explicit AI Studio voice key rejection sets rejected_voice_key (not Vertex 'rejected').
        svc = self._make_svc("models/gemini-live-1")
        svc._replicated_voice_key = "voicekey_TEST"
        svc._fallback_voice_name = "Aoede"
        rejected = svc._reject_custom_media(
            SimpleNamespace(code=1007, details="Replicated voice key expired.")
        )
        self.assertEqual(rejected, {"voice"})
        self.assertEqual(svc._voice_fallback_notice["code"], "rejected_voice_key")
        self.assertIn("AI Studio rejected the cloned voice key", svc._voice_fallback_notice["reason"])

        # Setup-time generic 1007 (before _handle_session_ready) STILL falls back via _handle_connection_error,
        # while post-ready generic 1007 preserves the cloned voice key.
        from unittest.mock import AsyncMock

        svc_setup = self._make_svc("models/gemini-live-1")
        svc_setup._replicated_voice_key = "voicekey_SETUP"
        svc_setup._fallback_voice_name = "Aoede"
        svc_setup._session_ready_for_media_check = False
        with patch.object(agent_live.GeminiLiveLLMService, "_handle_connection_error", new=AsyncMock()):
            asyncio.run(svc_setup._handle_connection_error(SimpleNamespace(code=1007, details="Invalid argument.")))
        self.assertIsNone(svc_setup._replicated_voice_key)
        self.assertEqual(svc_setup._voice_fallback_notice["code"], "rejected_voice_key")

        svc_ready = self._make_svc("models/gemini-live-1")
        svc_ready._replicated_voice_key = "voicekey_READY"
        svc_ready._fallback_voice_name = "Aoede"
        svc_ready._session_ready_for_media_check = True
        with patch.object(agent_live.GeminiLiveLLMService, "_handle_connection_error", new=AsyncMock()):
            asyncio.run(svc_ready._handle_connection_error(SimpleNamespace(code=1007, details="Invalid argument.")))
        self.assertEqual(svc_ready._replicated_voice_key, "voicekey_READY")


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

    def test_context_compression_does_not_false_trigger_below_threshold_on_barge_in(self) -> None:
        host = _UsageHost()
        host._context_compression_enabled = True
        host._context_compression_trigger_tokens = 5000
        host._context_compression_triggered = False
        host._last_prompt_tokens = 1025
        msg = SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=584,
                response_token_count=255,
                total_token_count=1050,
                cached_content_token_count=None,
                thoughts_token_count=211,
                tool_use_prompt_token_count=None,
                prompt_tokens_details=[SimpleNamespace(modality="TEXT", token_count=514), SimpleNamespace(modality="AUDIO", token_count=70)],
                response_tokens_details=[SimpleNamespace(modality="AUDIO", token_count=255)],
                cache_tokens_details=[],
                tool_use_prompt_tokens_details=[],
            )
        )
        asyncio.run(host._handle_msg_usage_metadata(msg))
        self.assertFalse(host._context_compression_triggered)
        self.assertEqual(len(host.pushed), 1)  # Only usage frame, no compression toast.

    def test_context_compression_still_triggers_on_real_near_threshold_drop(self) -> None:
        host = _UsageHost()
        host._context_compression_enabled = True
        host._context_compression_trigger_tokens = 5000
        host._context_compression_triggered = False

        def _turn(prompt: int, total: int):
            return SimpleNamespace(
                usage_metadata=SimpleNamespace(
                    prompt_token_count=prompt,
                    response_token_count=200,
                    total_token_count=total,
                    cached_content_token_count=None,
                    thoughts_token_count=0,
                    tool_use_prompt_token_count=None,
                    prompt_tokens_details=[SimpleNamespace(modality="TEXT", token_count=prompt)],
                    response_tokens_details=[SimpleNamespace(modality="AUDIO", token_count=200)],
                    cache_tokens_details=[],
                    tool_use_prompt_tokens_details=[],
                )
            )

        async def _run() -> None:
            for prompt in (3000, 3900, 4700):
                await host._handle_msg_usage_metadata(_turn(prompt, prompt + 200))
            self.assertFalse(host._context_compression_triggered)
            # Compaction triggered between 4700 and 5000, dropping next turn to 4050.
            await host._handle_msg_usage_metadata(_turn(4050, 4250))

        asyncio.run(_run())
        self.assertTrue(host._context_compression_triggered)
        self.assertTrue(
            any(
                getattr(f, "message", {}).get("data", {}).get("type") == "context_compression"
                for f in host.pushed
            )
        )

    def test_store_bounds_and_owner_isolation(self) -> None:
        # Per-owner cap evicts ONLY the same owner's oldest record, returning it for revocation.
        store = live_interactions.LiveInteractionStore(max_sessions=3, max_per_owner=2)
        store.put(live_interactions.LiveInteractionRecord("victim_session_1234", "victim@example.com", "gemini-live-duplex-1", "custom", "Fola", "vsuf"))
        e1 = store.put(live_interactions.LiveInteractionRecord("alice_session_0_1234", "alice@example.com", "gemini-live-duplex-1", "custom", "Fola", "a0"))
        self.assertEqual(e1, [])
        e2 = store.put(live_interactions.LiveInteractionRecord("alice_session_1_1234", "alice@example.com", "gemini-live-duplex-1", "custom", "Fola", "a1"))
        self.assertEqual(e2, [])
        e3 = store.put(live_interactions.LiveInteractionRecord("alice_session_2_1234", "alice@example.com", "gemini-live-duplex-1", "custom", "Fola", "a2"))
        self.assertEqual([r.interaction_id for r in e3], ["alice_session_0_1234"])
        # Victim's session is still intact.
        self.assertEqual(store.get_owned("victim_session_1234", "victim@example.com").auth_token_suffix, "vsuf")
        # A brand-new user when global cap is full of other users' sessions gets HTTP 429 instead of evicting anyone.
        with self.assertRaises(live_interactions.LiveInteractionError) as ctx:
            store.put(live_interactions.LiveInteractionRecord("carol_session_0_1234", "carol@example.com", "gemini-live-duplex-1", "custom", "Fola", "c0"))
        self.assertEqual(ctx.exception.status_code, 429)
        with self.assertRaises(PermissionError):
            store.get_owned("alice_session_2_1234", "bob@example.com")

    def test_cross_instance_shared_store_tool_and_revoke(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "shared.db")
            shared_a = SQLiteSharedStore(db_path)
            shared_b = SQLiteSharedStore(db_path)
            store_a = live_interactions.LiveInteractionStore(shared_store=shared_a)
            store_b = live_interactions.LiveInteractionStore(shared_store=shared_b)
            store_a.put(
                live_interactions.LiveInteractionRecord(
                    "shared_int_12345678",
                    "alice@example.com",
                    "gemini-live-duplex-1",
                    "custom",
                    "Fola",
                    "hexsuffix9999",
                )
            )
            # Instance B (empty RAM) hydrates record, rebuilds handlers, runs tool, and revokes.
            res = asyncio.run(
                live_interactions.execute_duplex_tool(
                    interaction_id="shared_int_12345678",
                    owner="alice@example.com",
                    name="get_current_time",
                    call_id="cx",
                    arguments={"is_explicit_request": True},
                    store=store_b,
                )
            )
            self.assertFalse(res["is_error"])
            self.assertIn("time", res["result"])
            popped = store_b.pop_owned("shared_int_12345678", "alice@example.com")
            self.assertIsNotNone(popped)
            self.assertEqual(popped.auth_token_suffix, "hexsuffix9999")
            self.assertIsNone(shared_a.get_live_interaction("shared_int_12345678"))
            # Instance A must evict its stale RAM entry immediately once Instance B revoked it.
            with self.assertRaises(KeyError):
                store_a.get_owned("shared_int_12345678", "alice@example.com")

    def test_shared_store_failure_rollback_ttl_preservation_and_owner_cache_isolation(self) -> None:
        import tempfile
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "shared2.db")
            shared_a = SQLiteSharedStore(db_path)
            shared_b = SQLiteSharedStore(db_path)
            store_a = live_interactions.LiveInteractionStore(max_sessions=4, max_per_owner=1, shared_store=shared_a)
            store_b = live_interactions.LiveInteractionStore(max_sessions=4, max_per_owner=1, shared_store=shared_b)

            now = time.monotonic()
            store_a.put(
                live_interactions.LiveInteractionRecord(
                    "alice_live_12345678",
                    "alice@example.com",
                    "gemini-live-duplex-1",
                    "custom",
                    "Fola",
                    "live_suf",
                    created_at=now,
                    expires_at=now + 2.0,
                )
            )
            # A failing shared-store write on the next put MUST leave alice_live_12345678 intact in RAM and DB.
            with patch.object(shared_a, "put_live_interaction", side_effect=RuntimeError("db down")):
                with self.assertRaises(live_interactions.LiveInteractionError) as ctx:
                    store_a.put(
                        live_interactions.LiveInteractionRecord(
                            "alice_next_12345678",
                            "alice@example.com",
                            "gemini-live-duplex-1",
                            "custom",
                            "Fola",
                            "next_suf",
                        )
                    )
                self.assertEqual(ctx.exception.status_code, 503)
            self.assertEqual(store_a.get_owned("alice_live_12345678", "alice@example.com").auth_token_suffix, "live_suf")
            self.assertIsNotNone(shared_a.get_live_interaction("alice_live_12345678"))

            # Transient shared-store read error returns 503 without destroying local RAM state.
            with patch.object(shared_a, "get_live_interaction", side_effect=RuntimeError("transient")):
                with self.assertRaises(live_interactions.LiveInteractionError) as ctx_rd:
                    store_a.get_owned("alice_live_12345678", "alice@example.com")
                self.assertEqual(ctx_rd.exception.status_code, 503)
            self.assertEqual(store_a.get_owned("alice_live_12345678", "alice@example.com").auth_token_suffix, "live_suf")

            # Unauthorized probe on Instance B MUST NOT cache the victim record in Instance B RAM.
            with self.assertRaises(PermissionError):
                store_b.get_owned("alice_live_12345678", "mallory@example.com")
            self.assertNotIn("alice_live_12345678", store_b._records)

            # Hydrating on Instance B preserves remaining short TTL (<= 2.5s, NOT reset to 1800s).
            hydrated = store_b.get_owned("alice_live_12345678", "alice@example.com")
            self.assertTrue(hydrated.hydrated_cross_instance)
            self.assertLessEqual(hydrated.expires_at - time.monotonic(), 2.5)

            # Concurrent cold-start _get_shared_store() calls all see the initialized store, never None.
            created_stores: list[object] = []
            sentinel = object()

            def _slow_factory():
                time.sleep(0.02)
                return sentinel

            lazy_store = live_interactions.LiveInteractionStore(use_default_shared_store=True)
            with patch("shared_session_store.build_default_shared_store", side_effect=_slow_factory):
                threads = [
                    threading.Thread(target=lambda: created_stores.append(lazy_store._get_shared_store()))
                    for _ in range(6)
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
            self.assertEqual(len(created_stores), 6)
            self.assertTrue(all(s is sentinel for s in created_stores))

    def test_cross_instance_stateful_persona_tool_rejected_with_409(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "stateful.db")
            shared_a = SQLiteSharedStore(db_path)
            shared_b = SQLiteSharedStore(db_path)
            store_a = live_interactions.LiveInteractionStore(shared_store=shared_a)
            store_b = live_interactions.LiveInteractionStore(shared_store=shared_b)
            handlers = live_interactions.build_interaction_handlers("travel-concierge")
            store_a.put(
                live_interactions.LiveInteractionRecord(
                    "travel_int_12345678",
                    "alice@example.com",
                    "gemini-live-duplex-1",
                    "travel-concierge",
                    "Fola",
                    "trv_suf",
                    handlers=handlers,
                    stateful_tools=True,
                )
            )
            # Same-instance execution has hydrated_cross_instance=False (allowed).
            self.assertFalse(store_a.get_owned("travel_int_12345678", "alice@example.com").hydrated_cross_instance)
            # Cross-instance execution raises HTTP 409 instead of running against blank reset state.
            with self.assertRaises(live_interactions.LiveInteractionError) as ctx:
                asyncio.run(
                    live_interactions.execute_duplex_tool(
                        interaction_id="travel_int_12345678",
                        owner="alice@example.com",
                        name="get_current_time",
                        call_id="c_trv",
                        arguments={},
                        store=store_b,
                    )
                )
            self.assertEqual(ctx.exception.status_code, 409)

    def test_session_token_survives_proxy_ip_rotation_and_enforces_iap_strictly(self) -> None:
        store = live_interactions.LiveInteractionStore()
        tok = "secret_session_tok_123456"
        store.put(
            live_interactions.LiveInteractionRecord(
                "proxy_int_12345678",
                "ip:172.253.31.208",
                "gemini-live-duplex-1",
                "custom",
                "Fola",
                "suf1",
                session_token_hash=live_interactions._hash_session_token(tok),
            )
        )
        # Rotated proxy IP with matching session_token succeeds.
        rec = store.get_owned("proxy_int_12345678", "ip:172.253.31.209", session_token=tok)
        self.assertEqual(rec.auth_token_suffix, "suf1")
        # Same IP WITHOUT session_token (same-NAT neighbor) is rejected!
        with self.assertRaises(PermissionError):
            store.get_owned("proxy_int_12345678", "ip:172.253.31.208")
        # Wrong session_token is rejected!
        with self.assertRaises(PermissionError):
            store.get_owned("proxy_int_12345678", "ip:172.253.31.208", session_token="wrong")
        # Revoke from rotated proxy IP with matching session_token succeeds.
        popped = store.pop_owned("proxy_int_12345678", "ip:172.253.31.210", session_token=tok)
        self.assertIsNotNone(popped)

        # IAP user:<email> record ALWAYS requires matching email even if session_token matches.
        store.put(
            live_interactions.LiveInteractionRecord(
                "iap_int_12345678",
                "user:alice@example.com",
                "gemini-live-duplex-1",
                "custom",
                "Fola",
                "suf2",
                session_token_hash=live_interactions._hash_session_token(tok),
            )
        )
        with self.assertRaises(PermissionError):
            store.get_owned("iap_int_12345678", "user:bob@example.com", session_token=tok)
        self.assertEqual(
            store.get_owned("iap_int_12345678", "user:alice@example.com").auth_token_suffix,
            "suf2",
        )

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

        store = live_interactions.LiveInteractionStore(max_sessions=4, max_per_owner=2)

        async def _run() -> None:
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                with patch.dict(os.environ, {"GEMINI_API_KEY": "test-fake-gemini-key-0001"}):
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
                self.assertNotIn("test-fake-gemini-key-0001", json.dumps(created))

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
                with patch.dict(os.environ, {"GEMINI_API_KEY": "test-fake-gemini-key-0001"}):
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
        for variant in ("gemini-live-duplex-1", "models/gemini-live-duplex-1", "google/GEMINI-LIVE-DUPLEX-1", " gemini-live-duplex-1 "):
            r_duplex = self.client.post(f"/connect?bot_type=gemini-live&model={variant.replace(' ', '%20')}", json={})
            self.assertEqual(r_duplex.status_code, 400, variant)
            self.assertIn("Live Interactions", r_duplex.json()["detail"])

        for variant in ("gemini-live-1", "models/gemini-live-1", "Gemini-Live-1"):
            r_avatar = self.client.post(
                f"/connect?bot_type=gemini-live&model={variant}&avatar_enabled=true",
                json={},
            )
            self.assertEqual(r_avatar.status_code, 400, variant)
            self.assertIn("Live Avatar", r_avatar.json()["detail"])

            r_wav = self.client.post(
                f"/connect?bot_type=gemini-live&model={variant}&voice=Custom-Live-Voice",
                json={},
            )
            self.assertEqual(r_wav.status_code, 400, variant)

        for variant in ("gemini-live-duplex-1", "models/gemini-live-duplex-1", "google/GEMINI-LIVE-DUPLEX-1"):
            r_vobiz = self.client.post(
                "/api/telephony/vobiz/call",
                json={"to": "+919876543210", "engine": "live", "model": variant},
            )
            self.assertEqual(r_vobiz.status_code, 400, variant)

        r_vobiz_wav = self.client.post(
            "/api/telephony/vobiz/call",
            json={"to": "+919876543210", "engine": "live", "model": "models/gemini-live-1", "voice": "Custom-Live-Voice"},
        )
        self.assertEqual(r_vobiz_wav.status_code, 400)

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

    def test_tool_and_revoke_routes_and_rate_limit(self) -> None:
        r_missing = self.client.post(
            "/api/live-interactions/tool",
            json={"interaction_id": "nonexistent_12345678", "name": "get_current_time", "call_id": "c1", "arguments": {}},
        )
        self.assertEqual(r_missing.status_code, 404)

        r_rev_missing = self.client.post(
            "/api/live-interactions/revoke",
            json={"interaction_id": "nonexistent_12345678"},
        )
        self.assertEqual(r_rev_missing.status_code, 200)
        self.assertFalse(r_rev_missing.json()["revoked"])

        with patch.object(self.server._LIVE_TOOL_LIMITER, "allow", return_value=False):
            r_rl = self.client.post(
                "/api/live-interactions/tool",
                json={"interaction_id": "nonexistent_12345678", "name": "get_current_time", "call_id": "c1", "arguments": {}},
            )
            self.assertEqual(r_rl.status_code, 429)

        with patch.object(
            live_interactions,
            "execute_duplex_tool",
            side_effect=live_interactions.LiveInteractionError(409, "stateful cross-instance"),
        ):
            r_409 = self.client.post(
                "/api/live-interactions/tool",
                json={"interaction_id": "travel_int_12345678", "name": "get_current_time", "call_id": "c1", "arguments": {}},
            )
            self.assertEqual(r_409.status_code, 409)
            self.assertIn("stateful", r_409.json()["detail"])


class CacheDefaultsAndThinkingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from fastapi.testclient import TestClient
        import server

        cls.client = TestClient(server.app)

    def test_build_thinking_config_per_model_family(self) -> None:
        import agent_live

        # Gemini 2.5 and base 3.8 Live must never emit thinking_level.
        for model in (
            "gemini-live-2.5-flash-native-audio",
            "gemini-2.5-flash-native-audio-latest",
            "gemini-live-2.5-flash",
            "gemini-3.8-live",
            "GEMINI-3.8-LIVE",
        ):
            self.assertEqual(agent_live.build_thinking_config(model, True, "minimal"), {}, model)
            self.assertEqual(agent_live.build_thinking_config(model, True, "medium"), {}, model)

        # 3.8 Extended Thinking promotes minimal to medium instead of downgrading.
        for model in ("gemini-3.8-live-extended-thinking", "gemini-3.8-live-extended-thinking-preview"):
            self.assertEqual(agent_live.build_thinking_config(model, True, "minimal"), {"thinking_level": "medium"})
            self.assertEqual(agent_live.build_thinking_config(model, False, None), {"thinking_level": "medium"})
            self.assertEqual(agent_live.build_thinking_config(model, True, "high"), {"thinking_level": "high"})

        # Merged Live 1 / 4 Live bias minimal case-insensitively when thinking=True, and keep {} when False.
        for model in ("gemini-live-1", "GEMINI-LIVE-1", "gemini-4-live"):
            self.assertEqual(agent_live.build_thinking_config(model, True, None), {"thinking_level": "minimal"}, model)
            self.assertEqual(agent_live.build_thinking_config(model, False, None), {}, model)

        # Duplex is not matched by "gemini-live-1" substring.
        self.assertEqual(
            agent_live.build_thinking_config("gemini-live-duplex-1", True, None),
            {"thinking_level": "medium"},
        )

    def test_normalize_context_compression_trigger_tokens(self) -> None:
        import live_config

        cases = [
            (None, 16000),
            (True, 16000),
            (False, 16000),
            ("", 16000),
            ("   ", 16000),
            ("abc", 16000),
            (float("nan"), 16000),
            (float("inf"), 16000),
            (-100, 5000),
            (0, 5000),
            (3000, 5000),
            (5000, 5000),
            ("16000.7", 16001),
            (128000, 128000),
            (999999, 128000),
            (10**400, 128000),
            (-(10**400), 5000),
        ]
        for raw, expected in cases:
            self.assertEqual(live_config.normalize_context_compression_trigger_tokens(raw), expected, f"raw={raw!r}")

    def test_canonical_tool_serialization_nested_and_deduped(self) -> None:
        import json
        import tool_catalog

        raw_a = json.dumps([{
            "name": "lookup",
            "description": "Look up record",
            "properties": {
                "z": {
                    "type": "object",
                    "properties": {"y": {"type": "string"}, "x": {"type": "integer"}},
                    "required": ["y", "x", "y"],
                },
                "a": {"type": "integer", "additionalProperties": False},
            },
            "required": ["z", "a", "a"],
        }])
        raw_b = json.dumps([{
            "name": "lookup",
            "description": "Look up record",
            "properties": {
                "a": {"type": "integer"},
                "z": {
                    "type": "object",
                    "properties": {"x": {"type": "integer"}, "y": {"type": "string"}},
                    "required": ["x", "y"],
                },
            },
            "required": ["a", "z"],
        }])
        norm_a = tool_catalog.normalize_tool_definitions(raw_a)
        norm_b = tool_catalog.normalize_tool_definitions(raw_b)
        self.assertEqual(json.dumps(norm_a), json.dumps(norm_b))
        self.assertEqual(norm_a[0]["required"], ["a", "z"])
        self.assertEqual(norm_a[0]["properties"]["z"]["required"], ["x", "y"])

        # Mixed-type dict keys from direct Python callers do not raise TypeError.
        mixed = tool_catalog._strip_additional_properties({1: "one", "a": "alpha"})
        self.assertEqual(list(mixed.keys()), [1, "a"])

        # Literal payload data under default/example/examples/enum/const is preserved verbatim.
        with_default = tool_catalog.normalize_tool_definitions([{
            "name": "cfg",
            "properties": {
                "opts": {
                    "type": "object",
                    "default": {"required": ["z", "a", "z"]},
                    "example": {"required": ["b", "a"]},
                    "enum": ["low", "high", "low"],
                }
            },
        }])
        self.assertEqual(with_default[0]["properties"]["opts"]["default"], {"required": ["z", "a", "z"]})
        self.assertEqual(with_default[0]["properties"]["opts"]["example"], {"required": ["b", "a"]})
        self.assertEqual(with_default[0]["properties"]["opts"]["enum"], ["low", "high", "low"])

        # Top-level parameters named after schema keywords are still stripped & canonicalized,
        # and literal default dicts are deep-copied instead of aliased.
        src_default = {"required": ["z", "a"]}
        kw_param = tool_catalog.normalize_tool_definitions([{
            "name": "set_pref",
            "properties": {
                "default": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"b": {"type": "string"}, "a": {"type": "string"}},
                    "required": ["b", "a", "b"],
                    "default": src_default,
                }
            },
        }])
        default_schema = kw_param[0]["properties"]["default"]
        self.assertNotIn("additionalProperties", default_schema)
        self.assertEqual(default_schema["required"], ["a", "b"])
        self.assertEqual(list(default_schema["properties"].keys()), ["a", "b"])
        self.assertIsNot(default_schema["default"], src_default)

    def test_connection_task_handler_writes_back_trigger_and_target(self) -> None:
        from google.genai import types
        import agent_live

        class _Base:
            async def _connection_task_handler(self, config):
                return config

        class _Combined(agent_live.GeminiSessionLoggerMixin, _Base):
            _language_code = "en-US"
            _transcription_language_code = "en-US"
            persona_architecture = None
            _system_instruction = ""

            def _apply_custom_media(self, attempt, lang_code):
                return None

        for raw_trigger, exp_trigger, exp_target in [
            (None, 16000, 12800),
            (0, 16000, 12800),
            (10000, 10000, 8000),
            (999999, 128000, 102400),
        ]:
            cwc = types.ContextWindowCompressionConfig(trigger_tokens=raw_trigger)
            cfg = types.LiveConnectConfig(context_window_compression=cwc)
            asyncio.run(_Combined()._connection_task_handler(cfg))
            self.assertEqual(cfg.context_window_compression.trigger_tokens, exp_trigger, f"raw={raw_trigger}")
            self.assertEqual(
                cfg.context_window_compression.sliding_window.target_tokens,
                exp_target,
                f"raw={raw_trigger}",
            )

    def test_bot_connect_normalizes_trigger_thinking_null_and_tools(self) -> None:
        from unittest.mock import patch
        from urllib.parse import parse_qs, urlsplit
        import server

        self.addCleanup(server.session_access._sessions.clear)

        def _connect(query: str, body: dict) -> dict[str, list[str]]:
            server.session_access._sessions.clear()
            with patch.object(server._CONNECT_LIMITER, "allow", return_value=True):
                resp = self.client.post(f"/connect?bot_type=gemini-live&model=gemini-live-1&{query}", json=body)
            self.assertEqual(resp.status_code, 200, (query, body, resp.text))
            return parse_qs(urlsplit(resp.json()["ws_url"]).query, keep_blank_values=True)

        self.assertEqual(_connect("", {"context_compression_trigger_tokens": 3000})["context_compression_trigger_tokens"], ["5000"])
        self.assertEqual(_connect("", {"context_compression_trigger_tokens": True})["context_compression_trigger_tokens"], ["16000"])
        self.assertEqual(_connect("", {"context_compression_trigger_tokens": 999999})["context_compression_trigger_tokens"], ["128000"])
        self.assertEqual(_connect("", {"context_compression_trigger_tokens": "abc"})["context_compression_trigger_tokens"], ["16000"])
        self.assertEqual(_connect("context_compression_trigger_tokens=abc", {})["context_compression_trigger_tokens"], ["16000"])
        self.assertEqual(_connect("context_compression_trigger_tokens=", {})["context_compression_trigger_tokens"], ["16000"])
        self.assertEqual(_connect("context_compression_trigger_tokens=3000", {})["context_compression_trigger_tokens"], ["5000"])

        q_null = _connect("thinking=true&thinking_level=low", {"thinking_level": None})
        self.assertNotIn("thinking_level", q_null)
        q_blank = _connect("thinking=true&thinking_level=low", {"thinking_level": "   "})
        self.assertNotIn("thinking_level", q_blank)
        q_query_blank = _connect("thinking=true&thinking_level=%20%20", {})
        self.assertNotIn("thinking_level", q_query_blank)

        q_tools = _connect(
            "persona_id=custom",
            {"tools": [{"name": "t", "properties": {"b": {"type": "string"}, "a": {"type": "string"}}, "required": ["b", "a", "a"]}]},
        )
        self.assertEqual(
            q_tools["tools"][0],
            '[{"name": "t", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}, "required": ["a", "b"]}]',
        )


if __name__ == "__main__":
    unittest.main()

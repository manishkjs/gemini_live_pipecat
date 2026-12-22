"""Regression tests for call-path plumbing: logging, cross-instance state, latency and assets."""
import asyncio
import gc
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import log_privacy
import phone_registry
import server
import session_access
from shared_session_store import FirestoreSharedStore, SharedStoreError, SQLiteSharedStore
from static_assets import PrecompressedStaticFiles
import tts_script


def _collect(text: str, step: int, **kwargs) -> list[str]:
    async def run() -> list[str]:
        aggregator = tts_script.MinWordsSentenceAggregator(**kwargs)
        out = []
        for i in range(0, len(text), step):
            async for piece in aggregator.aggregate(text[i : i + step]):
                out.append(piece.text)
        tail = await aggregator.flush()
        return out + ([tail.text] if tail else [])

    return asyncio.run(run())


class LogPrivacyTest(unittest.TestCase):
    def test_private_records_reach_the_process_log_only_when_allowed(self):
        private, public = {"extra": {"private": True}}, {"extra": {}}
        with patch.dict(os.environ, {"K_SERVICE": "svc"}):
            os.environ.pop("LOG_CONVERSATION_CONTENT", None)
            self.assertFalse(log_privacy.allow_in_process_log(private))
            self.assertTrue(log_privacy.allow_in_process_log(public))
            with patch.dict(os.environ, {"LOG_CONVERSATION_CONTENT": "1"}):
                self.assertTrue(log_privacy.allow_in_process_log(private))

    def test_access_log_hides_credentials_but_keeps_routing_params(self):
        from uvicorn.logging import AccessFormatter

        redactor = log_privacy.AccessLogRedactor()
        for name, msg, args in (
            (
                "uvicorn.error",
                '%s - "WebSocket %s" [accepted]',
                ("1.2.3.4", "/ws/vobiz?session_id=abc&token=SECRET&hint=PHONE&model=gemini-live-1"),
            ),
            (
                "uvicorn.error",
                "GET /ws?session_id=abc&token=SECRET&hint=PHONE&model=gemini-live-1",
                None,
            ),
            (
                "uvicorn.error",
                "GET %(path)s",
                ({"path": "/ws?session_id=abc&token=SECRET&hint=PHONE&model=gemini-live-1"},),
            ),
            (
                "uvicorn.error",
                "GET /ws?session_id=abc&token=%s&hint=%s&model=%s",
                ("SECRET", "PHONE", "gemini-live-1"),
            ),
        ):
            record = logging.LogRecord(name, logging.INFO, "f", 1, msg, args, None)
            redactor.filter(record)
            message = record.getMessage()
            self.assertNotIn("SECRET", message)
            self.assertNotIn("PHONE", message)
            self.assertIn("session_id=abc", message)
            self.assertIn("model=gemini-live-1", message)

        # Uvicorn AccessFormatter unpacks a 5-tuple from record.args; verify it stays intact.
        access_rec = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            "f",
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("1.2.3.4:99", "GET", "/ws?session_id=abc&token=SECRET&model=gemini-live-1", "1.1", 101),
            None,
        )
        redactor.filter(access_rec)
        formatted = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False).format(
            access_rec
        )
        self.assertNotIn("SECRET", formatted)
        self.assertIn("session_id=abc", formatted)
        self.assertIn("token=[redacted]", formatted)

        # Uvicorn DefaultFormatter color_message must stay intact for non-secret logs.
        from uvicorn.logging import DefaultFormatter

        banner = logging.LogRecord(
            "uvicorn.error",
            logging.INFO,
            "f",
            1,
            "Uvicorn running on %s://%s:%d (Press CTRL+C to quit)",
            ("http", "0.0.0.0", 7860),
            None,
        )
        banner.color_message = "Uvicorn running on \x1b[1m%s://%s:%d\x1b[0m (Press CTRL+C to quit)"
        redactor.filter(banner)
        colored = DefaultFormatter("%(message)s", use_colors=True).format(banner)
        self.assertIn("http://0.0.0.0:7860", colored)
        self.assertNotIn("%s://%s:%d", colored)

    def test_cloud_run_process_sink_disables_diagnose_and_hides_tara_context_pii(self):
        import io
        from loguru import logger
        from persona_registry import TaraTravelConciergeArchitecture

        buf = io.StringIO()
        with patch.dict(os.environ, {"K_SERVICE": "v2v-demo"}, clear=False):
            os.environ.pop("LOG_CONVERSATION_CONTENT", None)
            with patch("log_privacy.sys.stderr", buf):
                sink_id = log_privacy.configure_process_logging()
                try:
                    # Exception local variable must not appear when diagnose=False on Cloud Run.
                    try:
                        caller_secret = "+91-98765-SECRET"
                        raise RuntimeError("boom")
                    except RuntimeError:
                        logger.exception("tool failed")
                    # Tara CONTEXT_UPDATE trace must be filtered out as private=True.
                    arch = TaraTravelConciergeArchitecture()
                    arch.bind_live_model("gemini-3.8-live", vertex=True)
                    arch.setup_system_instruction()
                    arch.engine.handle("SelectLanguageTool", {"language": "Hindi"})
                    arch.engine.state.travellers_confirmed = False
                    arch.engine.state.email = "rahul.sharma@example.com"
                    arch.swapper.last_frame = {
                        "tools": ["SelectLanguageTool"],
                        "previous_tools": [],
                        "instruction": arch._live_instruction(setup=True),
                    }
                    arch.swapper.frames = 1
                    arch._trace_frame(0, True)
                finally:
                    try:
                        logger.remove(sink_id)
                    except ValueError:
                        pass
        output = buf.getvalue()
        self.assertNotIn("+91-98765-SECRET", output)
        self.assertNotIn("rahul.sharma@example.com", output)


class StageDirectionTest(unittest.TestCase):
    def _spoken(self, text: str) -> str:
        filtered = asyncio.run(tts_script.Gemini38TextFilter().filter(text))
        return " ".join(segment for _, segment in tts_script.spoken_parts(filtered, None)[0])

    def test_script_notation_becomes_a_vocal_tag(self):
        self.assertEqual(self._spoken("(laughs) Arre wah!"), "<laugh> Arre wah!")
        self.assertEqual(self._spoken("*sighs softly* Theek hai ji."), "<sigh> Theek hai ji.")
        self.assertEqual(self._spoken("*clears throat* Namaste."), "<throat-clearing> Namaste.")

    def test_ordinary_parentheses_and_emphasis_are_still_spoken(self):
        self.assertEqual(self._spoken("Do din (approx) lagenge."), "Do din (approx) lagenge.")
        self.assertEqual(self._spoken("Yeh *bahut* zaroori hai."), "Yeh bahut zaroori hai.")
        self.assertEqual(
            self._spoken("Take a deep **breath** and press **Pause**, then talk."),
            "Take a deep breath and press Pause, then talk.",
        )
        self.assertEqual(
            self._spoken("I need a *short pause* between calls."),
            "I need a short pause between calls.",
        )

    def test_transcript_hides_cues_for_every_token_split(self):
        cases = (
            ("(laughs) Arre (approx) do *sighs* din lagenge (ok).", "Arre (approx) do din lagenge (ok)."),
            ("Hi ( laughs ) there.", "Hi there."),
            ("*  laughs* ok", "ok"),
            ("Sure **clears throat** hello.", "Sure **clears throat** hello."),
            ("***sighs*** ok", "***sighs*** ok"),
            ("Take a deep **breath** and press **Pause**, then talk.", "Take a deep **breath** and press **Pause**, then talk."),
            ("I need a *short pause* between calls.", "I need a *short pause* between calls."),
        )
        for text, expected in cases:
            self.assertEqual(tts_script.transcript_text(text), expected, text)
            for step in range(1, min(12, len(text) + 1)):
                stream = tts_script.TranscriptStream()
                shown = "".join(stream.feed(text[i : i + step]) for i in range(0, len(text), step)) + stream.flush()
                self.assertEqual(shown, expected, f"text={text!r} step={step}")


class LeadClauseTest(unittest.TestCase):
    REPLY = (
        "[[warm, low pitch, relaxed]] Namaste ji, main Sahaj Finance se Meera bol rahi hoon, "
        "aapke loan ke baare mein baat karni thi. Kya abhi baat kar sakte hain, ya baad mein?"
    )
    OPTIONS = {"min_words": 5, "lead_sentences": 1, "lead_clause_words": 6}

    def test_first_clause_is_released_once_and_nothing_is_lost(self):
        for step in (1, 4, 9):
            pieces = _collect(self.REPLY, step, **self.OPTIONS)
            self.assertEqual(len(pieces), 2, pieces)
            self.assertTrue(pieces[0].endswith("bol rahi hoon,"), pieces[0])
            self.assertEqual(" ".join(pieces), self.REPLY)

    def test_never_splits_inside_a_direction_a_number_or_a_short_opener(self):
        pieces = _collect("[[one, two, three, four, five, six, seven]] Haan ji, bilkul.", 3, **self.OPTIONS)
        self.assertEqual(len(pieces), 1)
        pieces = _collect("Aapka total balance abhi 8,500 rupaye hai", 2, **self.OPTIONS)
        self.assertEqual(len(pieces), 1)
        pieces = _collect("Please **note that your total payment today is, exactly,** five hundred rupees.", 4, **self.OPTIONS)
        self.assertEqual(len(pieces), 1)

    def test_interruption_and_flush_allow_a_new_first_clause(self):
        async def run() -> list[str]:
            aggregator = tts_script.MinWordsSentenceAggregator(**self.OPTIONS)
            first = []
            for _ in range(2):
                async for piece in aggregator.aggregate(self.REPLY[:95]):
                    first.append(piece.text)
                await aggregator.handle_interruption()
            return first

        self.assertEqual(len(asyncio.run(run())), 2)


class GenaiClientCostTest(unittest.TestCase):
    def test_clients_share_ssl_contexts_per_transport(self):
        from runtime_compat import install_runtime_patches

        install_runtime_patches()
        from google import genai
        from google.genai import _api_client

        genai.Client(api_key="x")
        with patch.object(
            _api_client.ssl._module, "create_default_context", side_effect=AssertionError("CA bundle parsed again")
        ):
            second = genai.Client(api_key="x")
        api = second._api_client
        self.assertIsNot(api._websocket_ssl_ctx["ssl"], api._async_client_session_request_args["ssl"])
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SSL_CERT_FILE", None)
            os.environ.pop("SSL_CERT_DIR", None)
            genai.Client(api_key="x")
            with patch.object(
                _api_client.httpx2._module,
                "create_ssl_context",
                side_effect=AssertionError("httpx2 SSL context rebuilt"),
            ):
                genai.Client(api_key="x")


class SharedStoreClaimTest(unittest.TestCase):
    def test_sqlite_claim_is_single_use_across_instances(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "s.db")
            a = session_access.SessionStore(shared_store=SQLiteSharedStore(path))
            b = session_access.SessionStore(shared_store=SQLiteSharedStore(path))
            sid, token, join = a.issue("s1", instructions="hello", tools="[]")
            self.assertIsNone(b.claim(sid, "wrong"))
            handoff = b.claim(sid, join)
            self.assertEqual((handoff["instructions"], handoff["tools"]), ("hello", "[]"))
            self.assertTrue(b.authorized(sid, token))
            self.assertIsNone(a.claim(sid, join))

    def test_firestore_claim_uses_one_read_and_one_write(self):
        store = FirestoreSharedStore("p")
        calls = []
        doc = {
            "updateTime": "t1",
            "fields": store._encode_fields(
                {"join_token": "j", "join_expires_wall": 9e9, "expires_wall": 9e9, "instructions": "hi"}
            ),
        }

        def request(method, url, payload=None):
            calls.append((method, payload))
            return doc if method == "GET" else {}

        with patch.object(store, "_request", request):
            handoff, record = store.claim_session_with_record("s", "j")
            self.assertEqual(handoff["instructions"], "hi")
            self.assertIsNone(record["join_token"])
        self.assertEqual([method for method, _ in calls], ["GET", "POST"])
        write = calls[1][1]["writes"][0]
        self.assertEqual(write["currentDocument"], {"updateTime": "t1"})
        self.assertIn("join_token", write["updateMask"]["fieldPaths"])

    def test_cross_instance_claim_does_not_fail_if_fallback_get_session_errors(self):
        class MinimalShared:
            def claim_session(self, sid, join):
                return {"instructions": "hi", "tools": None}

            def get_session(self, sid):
                raise SharedStoreError("transient timeout")

        store = session_access.SessionStore(shared_store=MinimalShared())
        handoff = store.claim("s1", "j1")
        self.assertEqual(handoff["instructions"], "hi")

    def test_firestore_read_survives_one_timeout(self):
        store = FirestoreSharedStore("p")
        with patch.object(store, "_request", side_effect=[SharedStoreError("timed out"), {"fields": {}}]):
            self.assertEqual(store._get_doc("d"), {"fields": {}})
        with patch.object(store, "_request", side_effect=SharedStoreError("down")):
            with self.assertRaises(SharedStoreError):
                store._get_doc("d")

    def test_firestore_update_retries_on_a_race_and_gives_up_eventually(self):
        store = FirestoreSharedStore("p")
        with patch.object(store, "_get_doc", return_value=None), patch("shared_session_store.time.sleep"):
            with patch.object(store, "_commit", side_effect=[False, True]) as commit:
                store.update_document("d", lambda doc: {"n": 1})
                self.assertEqual(commit.call_count, 2)
            with patch.object(store, "_commit", return_value=False):
                with self.assertRaises(SharedStoreError):
                    store.update_document("d", lambda doc: {"n": 1})


class PhoneRegistryTest(unittest.TestCase):
    LIMITS = {
        "client_ip": "1.1.1.1", "max_concurrent": 2, "per_ip_limit": 10, "ip_window_secs": 60.0,
        "per_number_limit": 10, "number_window_secs": 60.0, "hold_secs": 100.0,
    }

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "s.db")
        self.a = phone_registry.PhoneRegistry(SQLiteSharedStore(self.path))
        self.b = phone_registry.PhoneRegistry(SQLiteSharedStore(self.path))

    def test_call_limit_and_state_hold_across_instances(self):
        self.assertTrue(self.a.reserve("c1", to_number="+911", **self.LIMITS)[0])
        self.assertTrue(self.b.reserve("c2", to_number="+912", **self.LIMITS)[0])
        self.assertFalse(self.b.reserve("c3", to_number="+913", **self.LIMITS)[0])
        self.assertEqual(self.b.mark_connected("c1", owner="inst-b"), "connected")
        self.assertEqual(self.a.mark_connected("c1", owner="inst-a"), "already_connected")
        self.assertFalse(self.a.finish("c1", owner="inst-a"))
        self.assertEqual(self.a.state("c1"), "connected")
        self.assertTrue(self.b.finish("c1", owner="inst-b"))
        self.assertEqual(self.a.state("c1"), "ended")
        self.assertEqual(self.a.mark_connected("c1", owner="inst-a"), "ended")
        self.assertEqual(self.a.state("c1"), "ended")
        self.assertFalse(self.a.reserve("c1", to_number="+911", **self.LIMITS)[0])
        self.assertTrue(self.a.reserve("c4", to_number="+914", **self.LIMITS)[0])

    def test_clock_skew_does_not_drop_recent_rate_limit_timestamps(self):
        base = 1_700_000_000.0
        limits = {**self.LIMITS, "max_concurrent": 10, "per_ip_limit": 2, "per_number_limit": 10}
        with patch("phone_registry.time.time", return_value=base + 5.0):
            self.assertTrue(self.a.reserve("s1", to_number="+911", **limits)[0])
        with patch("phone_registry.time.time", return_value=base):
            self.assertTrue(self.b.reserve("s2", to_number="+912", **limits)[0])
            self.assertFalse(self.b.reserve("s3", to_number="+913", **limits)[0])

    def test_slot_expires_if_its_instance_dies_and_numbers_are_hashed(self):
        limits = {**self.LIMITS, "max_concurrent": 1}
        self.assertTrue(self.a.reserve("c1", to_number="+919876543210", **limits)[0])
        with patch("phone_registry.time.time", return_value=phone_registry.time.time() + 101):
            self.assertTrue(self.b.reserve("c2", to_number="+919876543210", **limits)[0])
        stored = json.dumps(SQLiteSharedStore(self.path).read_document(phone_registry.REGISTRY_DOC))
        self.assertNotIn("9876543210", stored)
        self.assertNotIn("1.1.1.1", stored)

    def test_store_outage_degrades_state_poll_and_fails_closed_on_dial_and_answer(self):
        from vobiz_telephony import VobizCallStore, VobizConfig, VobizStartEvent

        class Broken:
            def read_document(self, name):
                raise SharedStoreError("down")

            def update_document(self, name, fn):
                raise SharedStoreError("down")

        broken_registry = phone_registry.PhoneRegistry(Broken())
        with patch.object(phone_registry, "_registry", broken_registry):
            # Status polling degrades gracefully (returns None).
            self.assertIsNone(asyncio.run(server._phone_registry_call("state", "c1")))

        # Dial endpoint refuses with 503 before calling carrier when shared store is down.
        cfg = VobizConfig(
            auth_id="id",
            auth_token="tok",
            from_number="+91111",
            public_base_url="https://example.test",
            signing_secret="secret-key-for-test",
            dial_pin="test-pin-1234",
        )
        store = VobizCallStore()
        fake_client = AsyncMock()
        client = TestClient(server.app)
        with (
            patch.object(phone_registry, "_registry", broken_registry),
            patch("vobiz_telephony.VobizConfig.from_env", return_value=cfg),
            patch("vobiz_telephony.get_call_store", return_value=store),
            patch.object(server, "_create_vobiz_client", return_value=fake_client),
        ):
            resp = client.post(
                "/api/telephony/vobiz/call",
                headers={"x-vobiz-pin": "test-pin-1234"},
                json={"to": "+919876543210", "persona": "debt-collector", "engine": "live"},
            )
        self.assertEqual(resp.status_code, 503)
        self.assertIn("coordination store", resp.json()["error"])
        fake_client.create_call.assert_not_called()

        # Mid-ring outage on /ws/vobiz rejects only the uncertain socket (1011) and releases
        # local ws_connected without sending a carrier hangup or marking the origin failed
        # (because another instance may own the live call during the store outage).
        sess = store.create(
            signing_secret=cfg.signing_secret,
            direction="outbound",
            to_number="+919876543210",
            from_number=cfg.from_number,
            persona="debt-collector",
            engine="live",
            noise_lane="off",
            pipeline_noise_lane="off",
            denoiser="off",
            call_uuid="vobiz-call-1",
        )
        closed = []

        class FakeWS:
            async def accept(self):
                pass

            async def close(self, code=1000, reason=""):
                closed.append((code, reason))

        async def run_mid_ring():
            with (
                patch.object(phone_registry, "_registry", broken_registry),
                patch("vobiz_telephony.VobizConfig.from_env", return_value=cfg),
                patch("vobiz_telephony.get_call_store", return_value=store),
                patch(
                    "vobiz_telephony.wait_for_vobiz_start_event",
                    AsyncMock(
                        return_value=VobizStartEvent(
                            stream_id="st-o", call_id="vobiz-call-1", encoding="audio/x-l16", sample_rate=16000
                        )
                    ),
                ),
                patch.object(server, "_create_vobiz_client", return_value=fake_client),
            ):
                await server.vobiz_websocket_endpoint(FakeWS(), session_id=sess.session_id, token=sess.token)

        asyncio.run(run_mid_ring())
        self.assertEqual(closed, [(1011, "Unable to verify call ownership")])
        fake_client.hangup_call.assert_not_called()
        local_sess = store.get(sess.session_id)
        self.assertEqual(local_sess.status, "ringing")
        self.assertFalse(local_sess.ws_connected)

    def test_ringing_hold_expires_before_connected_extension_and_ws_owner_guards_release(self):
        from vobiz_telephony import VobizCallStore

        base = 1_700_000_000.0
        ring_limits = {**self.LIMITS, "max_concurrent": 1, "hold_secs": 210.0}
        with patch("phone_registry.time.time", return_value=base):
            self.assertTrue(self.a.reserve("r1", to_number="+911", **ring_limits)[0])
        # Ringing slot expires after ringing TTL (210s), not 1,110s, and expired outbound r1
        # cannot recreate a slot past max_concurrent once r2 has taken capacity.
        with patch("phone_registry.time.time", return_value=base + 220.0):
            self.assertIsNone(self.a.state("r1"))
            self.assertTrue(self.a.reserve("r2", to_number="+912", **ring_limits)[0])
            self.assertEqual(self.a.mark_connected("r2", owner="o2", hold_secs=930.0), "connected")
            self.assertEqual(
                self.a.mark_connected("r1", owner="o1", hold_secs=930.0, allow_unreserved=False),
                "unknown",
            )
            # Inbound unreserved calls also honor max_concurrent atomically.
            self.assertEqual(
                self.a.mark_connected(
                    "in-1", owner="o3", hold_secs=930.0, allow_unreserved=True, max_concurrent=1
                ),
                "capacity_reached",
            )
        # Connected lease stays active well past ringing TTL because mark_connected extended it.
        with patch("phone_registry.time.time", return_value=base + 600.0):
            self.assertEqual(self.a.state("r2"), "connected")

        # release_ws with a stale ws_owner never clears a replacement socket's local state.
        store = VobizCallStore()
        sess = store.create(
            signing_secret="sec",
            direction="outbound",
            to_number="+913",
            from_number="+910",
            persona="debt-collector",
            engine="live",
            noise_lane="off",
            pipeline_noise_lane="off",
            denoiser="off",
        )
        self.assertIsNotNone(store.authorize_ws(sess.session_id, sess.token, ws_owner="sock-1"))
        store.release_ws(sess.session_id, ws_owner="sock-1")
        self.assertIsNotNone(store.authorize_ws(sess.session_id, sess.token, ws_owner="sock-2"))
        store.release_ws(sess.session_id, ws_owner="sock-1")
        self.assertTrue(store.get(sess.session_id).ws_connected)
        self.assertEqual(store.get(sess.session_id).ws_owner, "sock-2")

    def test_vobiz_ws_rejects_post_connect_hangup_and_duplicate_instance_without_ending_live_call(self):
        from vobiz_telephony import (
            VobizCallStore,
            VobizConfig,
            VobizStartEvent,
            encode_signed_session_hint,
        )

        cfg = VobizConfig(
            auth_id="id",
            auth_token="tok",
            from_number="+91111",
            public_base_url="https://example.test",
            signing_secret="secret-key-for-test",
        )
        launched = []

        async def fake_pipeline(*_args, **_kwargs):
            launched.append(True)

        class FakeWS:
            def __init__(self):
                self.closed = []

            async def accept(self):
                pass

            async def close(self, code=1000, reason=""):
                self.closed.append((code, reason))

        def make_session(store, to_number):
            return store.create(
                signing_secret=cfg.signing_secret,
                direction="outbound",
                to_number=to_number,
                from_number=cfg.from_number,
                persona="debt-collector",
                engine="live",
                noise_lane="off",
                pipeline_noise_lane="off",
                denoiser="off",
            )

        async def scenario():
            # Case 1: Hangup occurs AFTER WS connects and BEFORE carrier sends start event.
            store1 = VobizCallStore()
            sess1 = make_session(store1, "+91999")
            self.assertTrue(self.a.reserve(sess1.session_id, to_number="+91999", **self.LIMITS)[0])

            async def start_after_hangup(_ws, **_kw):
                self.b.finish(sess1.session_id)
                return VobizStartEvent(stream_id="st-1", call_id="c-1", encoding="audio/x-l16", sample_rate=16000)

            ws1 = FakeWS()
            with (
                patch.object(phone_registry, "_registry", self.a),
                patch("vobiz_telephony.VobizConfig.from_env", return_value=cfg),
                patch("vobiz_telephony.get_call_store", return_value=store1),
                patch("vobiz_telephony.wait_for_vobiz_start_event", side_effect=start_after_hangup),
                patch.object(server, "load_pipeline", return_value=fake_pipeline),
            ):
                await server.vobiz_websocket_endpoint(ws1, session_id=sess1.session_id, token=sess1.token)
            self.assertEqual(launched, [])
            self.assertEqual(ws1.closed, [(1008, "Call already ended")])

            # Case 2: Duplicate carrier WS lands on Instance B while Instance A owns connected call.
            store2 = VobizCallStore()
            sess2 = make_session(store2, "+91888")
            self.assertTrue(self.a.reserve(sess2.session_id, to_number="+91888", **self.LIMITS)[0])
            self.assertEqual(self.a.mark_connected(sess2.session_id, owner="inst-a"), "connected")
            hint = encode_signed_session_hint(sess2, cfg.signing_secret)
            store_b = VobizCallStore()

            async def start_dup(_ws, **_kw):
                return VobizStartEvent(stream_id="st-2", call_id="c-2", encoding="audio/x-l16", sample_rate=16000)

            ws2 = FakeWS()
            with (
                patch.object(phone_registry, "_registry", self.b),
                patch("vobiz_telephony.VobizConfig.from_env", return_value=cfg),
                patch("vobiz_telephony.get_call_store", return_value=store_b),
                patch("vobiz_telephony.wait_for_vobiz_start_event", side_effect=start_dup),
                patch.object(server, "load_pipeline", return_value=fake_pipeline),
            ):
                await server.vobiz_websocket_endpoint(
                    ws2, session_id=sess2.session_id, token=sess2.token, hint=hint
                )
            self.assertEqual(launched, [])
            self.assertEqual(ws2.closed, [(1008, "Call already active")])
            self.assertEqual(self.a.state(sess2.session_id), "connected")
            # Losing hydrated instance must immediately clear its local slot (never stuck at ws_connected=True).
            self.assertEqual(store_b.active_count(), 0)
            self.assertIsNone(store_b.get(sess2.session_id))

            # Case 3: Duplicate WS hits originating instance A (non-hydrated) while B owns call.
            sess3 = make_session(store2, "+91777")
            self.assertTrue(self.a.reserve(sess3.session_id, to_number="+91777", **self.LIMITS)[0])
            self.assertEqual(self.b.mark_connected(sess3.session_id, owner="inst-b"), "connected")
            ws3 = FakeWS()
            with (
                patch.object(phone_registry, "_registry", self.a),
                patch("vobiz_telephony.VobizConfig.from_env", return_value=cfg),
                patch("vobiz_telephony.get_call_store", return_value=store2),
                patch("vobiz_telephony.wait_for_vobiz_start_event", side_effect=start_dup),
                patch.object(server, "load_pipeline", return_value=fake_pipeline),
            ):
                await server.vobiz_websocket_endpoint(ws3, session_id=sess3.session_id, token=sess3.token)
            self.assertEqual(ws3.closed, [(1008, "Call already active")])
            local3 = store2.get(sess3.session_id)
            self.assertIsNotNone(local3)
            self.assertFalse(local3.ws_connected)
            self.assertEqual(local3.status, "connected")
            # Finish sess2 & sess3 so capacity frees up cleanly for Cases 4-6.
            self.assertTrue(self.a.finish(sess2.session_id, owner="inst-a"))
            self.assertTrue(self.b.finish(sess3.session_id, owner="inst-b"))

            # Case 4: Pre-start timeout on stray duplicate B must not kill unowned ringing call for A.
            store4 = VobizCallStore()
            sess4 = make_session(store4, "+91666")
            self.assertTrue(self.a.reserve(sess4.session_id, to_number="+91666", **self.LIMITS)[0])
            hint4 = encode_signed_session_hint(sess4, cfg.signing_secret)
            ws4 = FakeWS()
            with (
                patch.object(phone_registry, "_registry", self.b),
                patch("vobiz_telephony.VobizConfig.from_env", return_value=cfg),
                patch("vobiz_telephony.get_call_store", return_value=store_b),
                patch("vobiz_telephony.wait_for_vobiz_start_event", side_effect=asyncio.TimeoutError()),
                patch.object(server, "load_pipeline", return_value=fake_pipeline),
            ):
                await server.vobiz_websocket_endpoint(
                    ws4, session_id=sess4.session_id, token=sess4.token, hint=hint4
                )
            self.assertEqual(self.a.state(sess4.session_id), "ringing")
            self.assertEqual(store_b.active_count(), 0)
            self.assertTrue(self.a.finish(sess4.session_id))

            # Case 5: Delayed mark_connected timeout rejects cleanly without launching duplicate audio.
            sess5 = make_session(store4, "+91555")
            self.assertTrue(self.a.reserve(sess5.session_id, to_number="+91555", **self.LIMITS)[0])
            self.assertEqual(self.a.mark_connected(sess5.session_id, owner="inst-a"), "connected")
            hint5 = encode_signed_session_hint(sess5, cfg.signing_secret)
            ws5 = FakeWS()
            with (
                patch.object(phone_registry, "_registry", self.b),
                patch.object(server, "_claim_shared_call_ownership", AsyncMock(return_value=None)),
                patch("vobiz_telephony.VobizConfig.from_env", return_value=cfg),
                patch("vobiz_telephony.get_call_store", return_value=store_b),
                patch("vobiz_telephony.wait_for_vobiz_start_event", side_effect=start_dup),
                patch.object(server, "load_pipeline", return_value=fake_pipeline),
            ):
                await server.vobiz_websocket_endpoint(
                    ws5, session_id=sess5.session_id, token=sess5.token, hint=hint5
                )
            self.assertEqual(launched, [])
            self.assertEqual(ws5.closed, [(1011, "Unable to verify call ownership")])
            self.assertEqual(self.a.state(sess5.session_id), "connected")
            self.assertEqual(store_b.active_count(), 0)
            self.assertTrue(self.a.finish(sess5.session_id, owner="inst-a"))

            # Case 6: Real slow mark_connected that commits after timeout is reconciled via owner ID.
            sess6 = make_session(store4, "+91444")
            self.assertTrue(self.a.reserve(sess6.session_id, to_number="+91444", **self.LIMITS)[0])
            orig_mark = self.a.mark_connected

            def slow_late_commit(sid, owner=None, *, hold_secs=None, cancel_event=None, **_kw):
                import time as _t

                # Commit first (simulating in-flight RPC), then delay return past timeout_secs.
                res = orig_mark(sid, owner=owner, hold_secs=hold_secs, cancel_event=None)
                _t.sleep(0.06)
                return res

            with patch.object(phone_registry, "_registry", self.a):
                with patch.object(self.a, "mark_connected", side_effect=slow_late_commit):
                    got = await server._claim_shared_call_ownership(
                        sess6.session_id, owner="slow-owner", hold_secs=60.0, timeout_secs=0.02
                    )
                    self.assertIsNone(got)
                await asyncio.sleep(0.12)
            self.assertEqual(self.a.state(sess6.session_id), "ended")

            # Case 7: Outer CancelledError during claim signals cancel_event AND reconciles late commit.
            sess7 = make_session(store4, "+91333")
            self.assertTrue(self.a.reserve(sess7.session_id, to_number="+91333", **self.LIMITS)[0])
            seen_cancel = []
            started = threading.Event()
            release_worker = threading.Event()

            def gated_commit(sid, owner=None, *, hold_secs=None, cancel_event=None, **_kw):
                res = orig_mark(sid, owner=owner, hold_secs=hold_secs, cancel_event=None)
                started.set()
                release_worker.wait(timeout=2.0)
                seen_cancel.append(bool(cancel_event and cancel_event.is_set()))
                return res

            with patch.object(phone_registry, "_registry", self.a):
                with patch.object(self.a, "mark_connected", side_effect=gated_commit):
                    task = asyncio.create_task(
                        server._claim_shared_call_ownership(
                            sess7.session_id, owner="cancelled-owner", hold_secs=60.0, timeout_secs=5.0
                        )
                    )
                    while not started.is_set():
                        await asyncio.sleep(0.005)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    release_worker.set()
                await asyncio.sleep(0.08)
            self.assertEqual(seen_cancel, [True])
            self.assertEqual(self.a.state(sess7.session_id), "ended")

            # Case 8: Ambiguous commit error (write succeeded, HTTP response lost) still reconciles.
            sess8 = make_session(store4, "+91222")
            self.assertTrue(self.a.reserve(sess8.session_id, to_number="+91222", **self.LIMITS)[0])

            def commit_then_drop_response(sid, owner=None, **kw):
                orig_mark(sid, owner=owner, hold_secs=kw.get("hold_secs"))
                raise SharedStoreError("response lost after commit")

            with patch.object(phone_registry, "_registry", self.a):
                with patch.object(self.a, "mark_connected", side_effect=commit_then_drop_response):
                    got8 = await server._claim_shared_call_ownership(
                        sess8.session_id, owner="lost-ack-owner", hold_secs=60.0, timeout_secs=2.0
                    )
                    self.assertIsNone(got8)
                await asyncio.sleep(0.08)
            self.assertEqual(self.a.state(sess8.session_id), "ended")

            # Case 9: Timed-out reserve on POST /call that committed late reconciles to ended.
            sess9 = make_session(store4, "+91111")
            orig_reserve = self.a.reserve

            def slow_reserve_commit(sid, **kw):
                import time as _t

                res = orig_reserve(sid, **{k: v for k, v in kw.items() if k != "cancel_event"})
                _t.sleep(0.06)
                return res

            with patch.object(phone_registry, "_registry", self.a):
                with patch.object(self.a, "reserve", side_effect=slow_reserve_commit):
                    got9 = await server._reserve_shared_call_slot(
                        sess9.session_id, to_number="+91111", timeout_secs=0.02, **self.LIMITS
                    )
                    self.assertIsNone(got9)
                await asyncio.sleep(0.12)
            self.assertEqual(self.a.state(sess9.session_id), "ended")

            # Case 10: Cancelling POST /api/telephony/vobiz/call during reserve clears BOTH
            # the shared slot and the local store slot so a retry on the same instance succeeds.
            from types import SimpleNamespace
            from starlette.requests import Request as StarletteRequest

            cfg1 = VobizConfig(
                auth_id="id",
                auth_token="tok",
                from_number="+91111",
                public_base_url="https://example.test",
                signing_secret="secret-key-for-test",
                dial_pin="test-pin-1234",
                max_concurrent_calls=1,
            )
            store10 = VobizCallStore()
            fake_vobiz = AsyncMock()
            fake_vobiz.create_call = AsyncMock(return_value=SimpleNamespace(call_uuid="uuid-retry-ok"))
            body_bytes = json.dumps(
                {"to": "+919876543210", "persona": "debt-collector", "engine": "live"}
            ).encode("utf-8")

            def make_req():
                sent = False

                async def recv():
                    nonlocal sent
                    if sent:
                        return {"type": "http.request", "body": b"", "more_body": False}
                    sent = True
                    return {"type": "http.request", "body": body_bytes, "more_body": False}

                return StarletteRequest(
                    {
                        "type": "http",
                        "method": "POST",
                        "path": "/api/telephony/vobiz/call",
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"x-vobiz-pin", b"test-pin-1234"),
                        ],
                        "client": ("1.2.3.4", 12345),
                    },
                    recv,
                )

            res_started = threading.Event()
            res_release = threading.Event()
            reg10 = phone_registry.PhoneRegistry(SQLiteSharedStore(str(Path(self.path).with_name("r10.db"))))
            orig_res10 = reg10.reserve

            def blocked_reserve(sid, **kw):
                res = orig_res10(sid, **{k: v for k, v in kw.items() if k != "cancel_event"})
                res_started.set()
                res_release.wait(timeout=2.0)
                return res

            with (
                patch.object(phone_registry, "_registry", reg10),
                patch("vobiz_telephony.VobizConfig.from_env", return_value=cfg1),
                patch("vobiz_telephony.get_call_store", return_value=store10),
                patch.object(server, "_create_vobiz_client", return_value=fake_vobiz),
            ):
                with patch.object(reg10, "reserve", side_effect=blocked_reserve):
                    req_task = asyncio.create_task(server.create_vobiz_outbound_call(make_req()))
                    for _ in range(400):
                        if res_started.is_set() or req_task.done():
                            break
                        await asyncio.sleep(0.005)
                    self.assertTrue(res_started.is_set(), f"reserve not reached: done={req_task.done()} res={req_task.result() if req_task.done() else None}")
                    req_task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await req_task
                    res_release.set()
                await asyncio.sleep(0.1)
                self.assertEqual(store10.active_count(), 0)
                fake_vobiz.create_call.assert_not_called()
                retry_resp = await server.create_vobiz_outbound_call(make_req())
                self.assertEqual(getattr(retry_resp, "status_code", 200), 200)

        asyncio.run(scenario())


class CallLimitTest(unittest.TestCase):
    def test_short_call_is_untouched_and_errors_propagate(self):
        hang_up = AsyncMock()
        self.assertFalse(asyncio.run(server._run_with_call_limit(asyncio.sleep(0), limit_secs=1, hang_up=hang_up)))
        hang_up.assert_not_awaited()

        async def boom():
            raise ValueError("x")

        with self.assertRaises(ValueError):
            asyncio.run(server._run_with_call_limit(boom(), limit_secs=1, hang_up=hang_up))

    def test_limit_hangs_up_then_cancels_a_call_that_never_ends(self):
        cancelled = []

        async def endless():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        hang_up = AsyncMock(side_effect=RuntimeError("carrier down"))
        ended = asyncio.run(
            server._run_with_call_limit(endless(), limit_secs=0.01, hang_up=hang_up, grace_secs=0.01)
        )
        self.assertTrue(ended)
        hang_up.assert_awaited_once()
        self.assertEqual(cancelled, [True])

    def test_limit_bounds_stuck_cancel_and_consumes_grace_failure(self):
        async def run():
            unhandled = []
            loop = asyncio.get_running_loop()
            prev = loop.get_exception_handler()
            loop.set_exception_handler(lambda _l, ctx: unhandled.append(ctx.get("message")))
            try:
                # 1. Task that delays cancellation beyond cancel_grace_secs must not block caller.
                release = asyncio.Event()
                force_closed = []

                async def stubborn():
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        await release.wait()

                async def force_close():
                    force_closed.append(True)

                ended = await asyncio.wait_for(
                    server._run_with_call_limit(
                        stubborn(),
                        limit_secs=0.01,
                        hang_up=AsyncMock(),
                        grace_secs=0.01,
                        cancel_grace_secs=0.02,
                        on_force_close=force_close,
                    ),
                    timeout=0.3,
                )
                self.assertTrue(ended)
                self.assertEqual(force_closed, [True])
                release.set()
                await asyncio.sleep(0.02)

                # 2. Task that raises during hang_up grace window must not leave unhandled exception.
                fail_now = asyncio.Event()

                async def fail_in_grace():
                    await fail_now.wait()
                    raise RuntimeError("grace failure")

                async def trigger_fail():
                    fail_now.set()
                    await asyncio.sleep(0.01)

                ended2 = await server._run_with_call_limit(
                    fail_in_grace(), limit_secs=0.01, hang_up=trigger_fail, grace_secs=0.05
                )
                self.assertTrue(ended2)
                gc.collect()
                await asyncio.sleep(0)
                self.assertEqual(unhandled, [])
            finally:
                loop.set_exception_handler(prev)

        asyncio.run(run())


class ReadinessTest(unittest.TestCase):
    def test_readyz_follows_warmup_and_healthz_never_waits(self):
        client = TestClient(server.app)
        with patch.object(server, "_WARMUP_FINISHED", False):
            self.assertEqual(client.get("/readyz").status_code, 503)
            self.assertEqual(client.get("/healthz").status_code, 200)

        async def warm():
            with patch.object(server, "warm_media_pipelines", side_effect=RuntimeError("boom")):
                await server._warm_in_background()

        with patch.object(server, "_WARMUP_FINISHED", False):
            asyncio.run(warm())
            self.assertEqual(client.get("/readyz").status_code, 200)

    def test_startup_objects_leave_the_collector(self):
        try:
            server._freeze_startup_objects()
            self.assertGreater(gc.get_freeze_count(), 1000)
        finally:
            gc.unfreeze()


class StaticAssetsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, body in (("a.js", b"raw"), ("a.js.br", b"BR"), ("a.js.gz", b"GZ"), ("b.js", b"only")):
            (Path(tmp.name) / name).write_bytes(body)
        app = FastAPI()
        app.mount("/assets", PrecompressedStaticFiles(directory=tmp.name))
        self.client = TestClient(app)

    def _raw(self, path, **headers):
        with self.client.stream("GET", path, headers=headers) as response:
            return response.status_code, response.headers, b"".join(response.iter_raw())

    def test_serves_best_accepted_encoding_with_original_type(self):
        for accept, encoding, body in (
            ("gzip, br", "br", b"BR"),
            ("gzip", "gzip", b"GZ"),
            ("identity", None, b"raw"),
            ("br;q=0", None, b"raw"),
            ("br;q=0.000, gzip", "gzip", b"GZ"),
            ("br;level=1;q=0", None, b"raw"),
            ("gzip;q=1.0, br;q=0.5", "gzip", b"GZ"),
        ):
            status, headers, raw = self._raw("/assets/a.js", **{"accept-encoding": accept})
            self.assertEqual((status, headers.get("content-encoding"), raw), (200, encoding, body), accept)
            self.assertIn("javascript", headers["content-type"])
            self.assertIn("immutable", headers["cache-control"])
            self.assertIn("Accept-Encoding", headers["vary"])

    def test_conditional_not_modified_uses_compressed_etag(self):
        first = self.client.get("/assets/a.js", headers={"accept-encoding": "br"})
        etag = first.headers["etag"]
        second = self.client.get("/assets/a.js", headers={"accept-encoding": "br", "if-none-match": etag})
        self.assertEqual(second.status_code, 304)
        self.assertEqual(second.headers["etag"], etag)
        self.assertIn("immutable", second.headers["cache-control"])
        self.assertIn("Accept-Encoding", second.headers["vary"])

    def test_missing_variant_and_missing_file(self):
        self.assertEqual(self._raw("/assets/b.js", **{"accept-encoding": "br"})[2], b"only")
        self.assertEqual(self.client.get("/assets/none.js").status_code, 404)
        self.assertEqual(self.client.get("/assets/x%00y.js", headers={"accept-encoding": "br"}).status_code, 404)
        self.assertEqual(
            self.client.get("/assets/" + ("a" * 300) + ".js", headers={"accept-encoding": "br"}).status_code,
            404,
        )


class LiveExpressiveTest(unittest.TestCase):
    def test_direction_is_added_only_when_enabled(self):
        from agent_live import compose_live_system_prompt
        from persona_prompt_cards.voice_notes import LIVE_DELIVERY_NOTES, LIVE_EXPRESSIVE_STYLE

        def prompt(**kwargs):
            return compose_live_system_prompt("Be Meera.", "female", "hi-IN", voice="Aoede", **kwargs)

        self.assertEqual(prompt(persona_id="debt-collector"), prompt(persona_id="debt-collector", expressive=False))
        on = prompt(persona_id="debt-collector", expressive=True)
        self.assertTrue(on.startswith("Be Meera."))
        self.assertIn(LIVE_EXPRESSIVE_STYLE, on)
        self.assertIn(LIVE_DELIVERY_NOTES["debt-collector"], on)
        self.assertNotIn("<", LIVE_EXPRESSIVE_STYLE)
        self.assertNotIn("[[", LIVE_EXPRESSIVE_STYLE)
        styled = prompt(persona_id="debt-collector", expressive=True, voice_style="Whisper")
        self.assertGreater(styled.index("Whisper"), styled.index(LIVE_EXPRESSIVE_STYLE))

    def test_every_noted_persona_has_a_live_performance(self):
        from persona_prompt_cards.voice_notes import LIVE_DELIVERY_NOTES, VOICE_NOTES
        from persona_registry import TaraTravelConciergeArchitecture

        self.assertTrue(set(VOICE_NOTES).issubset(set(LIVE_DELIVERY_NOTES)))
        self.assertIn("travel-concierge", LIVE_DELIVERY_NOTES)

        arch = TaraTravelConciergeArchitecture()
        arch.bind_live_model("gemini-3.8-live", vertex=True, expressive=True)
        si = arch.setup_system_instruction()
        self.assertIn("# Voice performance", si)
        self.assertIn(LIVE_DELIVERY_NOTES["travel-concierge"], si)
        arch_off = TaraTravelConciergeArchitecture()
        arch_off.bind_live_model("gemini-3.8-live", vertex=True, expressive=False)
        self.assertNotIn("# Voice performance", arch_off.setup_system_instruction())


if __name__ == "__main__":
    unittest.main()

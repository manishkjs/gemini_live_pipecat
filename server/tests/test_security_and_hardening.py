"""Regression tests for security hardening, IAP auth, pooling, and lifecycle fixes."""
from __future__ import annotations

import asyncio
import inspect
import os
import sys
import threading
import time
import unittest
import urllib.error
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from google.auth import jwt as google_jwt
from google.auth.crypt import es256
from pipecat.frames.frames import (
    AudioRawFrame,
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    StartFrame,
    VADUserStartedSpeakingFrame,
)
from starlette.websockets import WebSocketDisconnect

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import cascade_pricing  # noqa: E402
import demo_users  # noqa: E402
import diagnostic_buffer  # noqa: E402
import iap_auth  # noqa: E402
import server  # noqa: E402
import session_access  # noqa: E402
import tracing  # noqa: E402
import visit_counter  # noqa: E402
import vobiz_telephony  # noqa: E402
from processors.user_idle import UserIdleProcessor  # noqa: E402
from shared_session_store import FirestoreSharedStore  # noqa: E402


def _make_es256_pair(kid: str = "k-test"):
    priv = ec.generate_private_key(ec.SECP256R1())
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    pub_pem = (
        priv.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )
    signer = es256.ES256Signer.from_string(priv_pem, key_id=kid)
    return signer, {kid: pub_pem}


def _sign_iap(signer, *, aud: str, email: str = "accounts.google.com:Alice@google.com", iss: str = iap_auth.IAP_ISSUER, exp_offset: int = 300) -> str:
    now = int(time.time())
    tok = google_jwt.encode(
        signer,
        {"iss": iss, "aud": aud, "email": email, "iat": now, "exp": now + exp_offset},
    )
    return tok.decode("utf-8") if isinstance(tok, bytes) else tok


class TestSessionCapacityAndRamHold(unittest.TestCase):
    def test_default_max_sessions_is_ten(self):
        self.assertEqual(session_access.MAX_SESSIONS, 10)
        self.assertEqual(session_access.JOIN_TTL_SECONDS, 120)
        self.assertEqual(session_access.MAX_PENDING_PER_OWNER, 2)

    def test_join_ttl_survives_slow_mic_prompt_and_expires_after_120s(self):
        now = [1000.0]
        store = session_access.SessionStore(shared_store=None, now_fn=lambda: now[0])
        sid, _, join = store.issue("s-mic", owner="user:frank@google.com")
        now[0] = 1090.0  # 90s elapsed while user answers browser mic prompt
        self.assertTrue(store.consume_join(sid, join))
        sid2, _, join2 = store.issue("s-exp", owner="user:frank@google.com")
        now[0] = 1211.0  # 121s elapsed
        self.assertFalse(store.consume_join(sid2, join2))

    def test_pending_join_per_owner_cap_prevents_starving_other_users_and_vobiz(self):
        store = session_access.SessionStore(shared_store=None)
        s1, _, j1 = store.issue("a1", owner="user:alice@google.com")
        store.issue("a2", owner="user:alice@google.com")
        with self.assertRaises(session_access.PendingJoinLimitError):
            store.issue("a3", owner="user:alice@google.com")
        # Another user and Vobiz still succeed; connecting s1 frees a pending slot for alice.
        store.issue("b1", owner="user:bob@google.com")
        store.open_anonymous_connection("vobiz-1")
        self.assertTrue(store.consume_join(s1, j1))
        store.open_connection(s1)
        store.issue("a4", owner="user:alice@google.com")

    def test_issue_drops_bulky_payloads_after_shared_store_success(self):
        mock_shared = MagicMock()
        mock_shared.create_session.return_value = True
        store = session_access.SessionStore(shared_store=mock_shared)
        sid, _, _ = store.issue(
            "s-ram",
            instructions="secret prompt",
            tools="[]",
            avatar_custom_image="A" * 50_000,
            custom_voice_audio="B" * 50_000,
        )
        rec = store._sessions[sid]
        for field in ("instructions", "tools", "avatar_custom_image", "custom_voice_audio"):
            self.assertNotIn(field, rec)
        self.assertEqual(store.active_connection_count(), 1)

    def test_issue_retains_payloads_locally_when_no_shared_store(self):
        store = session_access.SessionStore(shared_store=None)
        sid, _, _ = store.issue("s-local", avatar_custom_image="A" * 100)
        self.assertEqual(store._sessions[sid]["avatar_custom_image"], "A" * 100)
        handoff = store.take_handoff(sid)
        self.assertEqual(handoff["avatar_custom_image"], "A" * 100)
        self.assertNotIn("avatar_custom_image", store._sessions[sid])


class TestIapAuthAndDemoUsers(unittest.TestCase):
    AUD = "/projects/12345/global/backendServices/67890"

    def setUp(self):
        iap_auth.reset_iap_cert_cache()
        self.signer, self.certs = _make_es256_pair("kid-1")

    def tearDown(self):
        iap_auth.reset_iap_cert_cache()

    def test_verify_valid_and_reject_invalid_tokens(self):
        good = _sign_iap(self.signer, aud=self.AUD)
        with patch.object(iap_auth, "_fetch_iap_certs", return_value=self.certs) as fetch_mock:
            self.assertEqual(iap_auth.verify_iap_assertion(good, self.AUD), "alice@google.com")
            self.assertIsNone(iap_auth.verify_iap_assertion(_sign_iap(self.signer, aud="wrong"), self.AUD))
            self.assertIsNone(iap_auth.verify_iap_assertion(_sign_iap(self.signer, aud=self.AUD, iss="https://evil.example"), self.AUD))
            self.assertIsNone(iap_auth.verify_iap_assertion(_sign_iap(self.signer, aud=self.AUD, exp_offset=-60), self.AUD))
            self.assertIsNone(iap_auth.verify_iap_assertion("eyJhbGciOiJub25lIn0.e30.", self.AUD))
            self.assertIsNone(iap_auth.verify_iap_assertion("not-a-jwt", self.AUD))
            # Unknown kid must be rate-limited (no repeated outbound fetches within 30s).
            other_signer, _ = _make_es256_pair("kid-unknown")
            for _ in range(5):
                self.assertIsNone(iap_auth.verify_iap_assertion(_sign_iap(other_signer, aud=self.AUD), self.AUD))
            self.assertEqual(fetch_mock.call_count, 1)

    def test_empty_cache_outage_applies_backoff(self):
        tok = _sign_iap(self.signer, aud=self.AUD)
        with patch.object(iap_auth, "_fetch_iap_certs", side_effect=RuntimeError("gstatic down")) as fetch_mock:
            for _ in range(10):
                self.assertIsNone(iap_auth.verify_iap_assertion(tok, self.AUD))
            self.assertEqual(fetch_mock.call_count, 1)

    def test_demo_users_rejects_spoofed_header_on_cloud_run_and_under_iap(self):
        spoof = {"X-Goog-Authenticated-User-Email": "accounts.google.com:victim@google.com"}
        with patch.dict(os.environ, {"K_SERVICE": "v2v-demo"}, clear=False):
            os.environ.pop("IAP_AUDIENCE", None)
            os.environ.pop("ALLOW_UNVERIFIED_IAP_HEADER", None)
            self.assertIsNone(demo_users.googler_email(spoof))
        with patch.dict(os.environ, {"IAP_AUDIENCE": self.AUD}, clear=False), \
             patch.object(iap_auth, "_fetch_iap_certs", return_value=self.certs):
            self.assertIsNone(demo_users.googler_email(spoof))
            good = _sign_iap(self.signer, aud=self.AUD, email="accounts.google.com:Real@google.com")
            self.assertEqual(
                demo_users.googler_email({**spoof, "X-Goog-IAP-JWT-Assertion": good}),
                "real@google.com",
            )


class TestServerSecurityRoutes(unittest.TestCase):
    AUD = "/projects/12345/global/backendServices/67890"

    def setUp(self):
        session_access._default_store.clear()
        server._CONNECT_LIMITER.clear()
        server._VOICES_LIMITER.clear()
        with server._LIVE_VOICES_LOCK:
            server._LIVE_VOICES_CACHE.clear()
        iap_auth.reset_iap_cert_cache()
        self.client = TestClient(server.app)

    def tearDown(self):
        session_access._default_store.clear()
        server._CONNECT_LIMITER.clear()
        server._VOICES_LIMITER.clear()
        iap_auth.reset_iap_cert_cache()

    def test_docs_disabled_and_healthz_ok(self):
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertEqual(self.client.get("/healthz").json(), {"status": "ok"})

    def test_cors_does_not_reflect_untrusted_origin(self):
        resp = self.client.options(
            "/connect",
            headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
        )
        self.assertNotIn("access-control-allow-origin", resp.headers)

        ok = self.client.options(
            "/connect",
            headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST"},
        )
        self.assertEqual(ok.headers.get("access-control-allow-origin"), "http://localhost:5173")

    def test_connect_rejects_spoofed_forwarded_host(self):
        resp = self.client.post(
            "/connect?bot_type=tts-llm-stt",
            json={},
            headers={"X-Forwarded-Host": "evil.attacker.test"},
        )
        self.assertEqual(resp.status_code, 400)

    def test_ws_rejects_missing_token_and_bad_origin(self):
        with self.assertRaises(WebSocketDisconnect) as exc_tok:
            with self.client.websocket_connect("/ws?bot_type=tts-llm-stt") as ws:
                ws.receive_text()
        self.assertEqual(exc_tok.exception.code, 1008)

        with self.assertRaises(WebSocketDisconnect) as exc_orig:
            with self.client.websocket_connect(
                "/ws?bot_type=tts-llm-stt",
                headers={"Origin": "https://evil.example"},
            ) as ws:
                ws.receive_text()
        self.assertEqual(exc_orig.exception.code, 1008)

    def test_iap_middleware_redirects_spa_blocks_api_allows_healthz_and_vobiz_webhook(self):
        signer, certs = _make_es256_pair("kid-1")
        env = {
            "IAP_AUDIENCE": self.AUD,
            "CANONICAL_APP_URL": "https://demo.example.com",
            "VOBIZ_PUBLIC_BASE_URL": "https://v2v-demo.example.run.app",
        }
        with patch.dict(os.environ, env, clear=False), \
             patch.object(iap_auth, "_fetch_iap_certs", return_value=certs):
            self.assertEqual(self.client.get("/healthz").status_code, 200)
            redir = self.client.get("//evil.example/foo?a=1", follow_redirects=False)
            self.assertEqual(redir.status_code, 302)
            self.assertTrue(redir.headers["location"].startswith("https://demo.example.com/"))
            self.assertEqual(self.client.post("/connect?bot_type=tts-llm-stt", json={}).status_code, 401)
            self.assertEqual(self.client.get("/api/live-voices").status_code, 401)
            # Vobiz answer webhook bypasses IAP and is rejected by Vobiz's own 403 auth.
            self.assertEqual(self.client.post("/api/telephony/vobiz/answer").status_code, 403)
            # WebSocket without IAP JWT is rejected.
            with self.assertRaises(WebSocketDisconnect) as ws_exc:
                with self.client.websocket_connect("/ws?bot_type=tts-llm-stt&session_id=s&connection_id=c") as ws:
                    ws.receive_text()
            self.assertEqual(ws_exc.exception.code, 1008)

            good = _sign_iap(signer, aud=self.AUD, email="accounts.google.com:alice@google.com")
            ok = self.client.post(
                "/connect?bot_type=tts-llm-stt",
                json={},
                headers={"X-Goog-IAP-JWT-Assertion": good, "Host": "demo.example.com"},
            )
            self.assertEqual(ok.status_code, 200)
            self.assertTrue(ok.json()["ws_url"].startswith("ws://demo.example.com/ws?") or ok.json()["ws_url"].startswith("wss://demo.example.com/ws?"))

            # Already on canonical host -> MUST return 401 (no infinite 302 loop).
            same_host = self.client.get("/", headers={"Host": "demo.example.com"}, follow_redirects=False)
            self.assertEqual(same_host.status_code, 401)
            # Asset path on bypass host -> 401 (not 302).
            asset = self.client.get("/assets/app.js", headers={"Host": "v2v-demo.example.run.app"}, follow_redirects=False)
            self.assertEqual(asset.status_code, 401)
            # CORSMiddleware is outermost: allowlisted preflight returns 200 even under IAP.
            preflight = self.client.options(
                "/connect",
                headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST"},
            )
            self.assertEqual(preflight.status_code, 200)
            self.assertEqual(preflight.headers.get("access-control-allow-origin"), "http://localhost:5173")

    def test_cloud_run_fails_closed_when_iap_audience_missing(self):
        env = {"K_SERVICE": "v2v-demo", "IAP_AUDIENCE": ""}
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("ALLOW_UNAUTHENTICATED_CLOUD_RUN", None)
            self.assertEqual(self.client.post("/connect?bot_type=tts-llm-stt", json={}).status_code, 503)
            with self.assertRaises(WebSocketDisconnect) as ws_exc:
                with self.client.websocket_connect("/ws?bot_type=tts-llm-stt&session_id=s&connection_id=c") as ws:
                    ws.receive_text()
            self.assertEqual(ws_exc.exception.code, 1011)
            with self.assertRaises(RuntimeError):
                asyncio.run(server.lifespan(server.app).__aenter__())

    def test_canonical_host_returns_503_when_iap_certs_unavailable(self):
        signer, _ = _make_es256_pair("kid-down")
        tok = _sign_iap(signer, aud=self.AUD)
        env = {"IAP_AUDIENCE": self.AUD, "CANONICAL_APP_URL": "https://demo.example.com"}
        with patch.dict(os.environ, env, clear=False), \
             patch.object(iap_auth, "_fetch_iap_certs", side_effect=RuntimeError("outage")):
            resp = self.client.get(
                "/",
                headers={"Host": "demo.example.com", "X-Goog-IAP-JWT-Assertion": tok},
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 503)

    def test_connect_rate_limit_keys_per_iap_user_and_strips_lb_proxy_ip(self):
        signer, certs = _make_es256_pair("kid-1")
        env = {"IAP_AUDIENCE": self.AUD, "CONNECT_RATE_LIMIT_PER_MIN": "1", "LB_PROXY_IPS": "198.51.100.10"}
        with patch.dict(os.environ, env, clear=False), \
             patch.object(iap_auth, "_fetch_iap_certs", return_value=certs):
            tok_a = _sign_iap(signer, aud=self.AUD, email="a@google.com")
            tok_b = _sign_iap(signer, aud=self.AUD, email="b@google.com")
            self.assertEqual(
                self.client.post("/connect?bot_type=tts-llm-stt", json={}, headers={"X-Goog-IAP-JWT-Assertion": tok_a, "X-Forwarded-For": "1.1.1.1, 198.51.100.10"}).status_code,
                200,
            )
            self.assertEqual(
                self.client.post("/connect?bot_type=tts-llm-stt", json={}, headers={"X-Goog-IAP-JWT-Assertion": tok_a, "X-Forwarded-For": "1.1.1.1, 198.51.100.10"}).status_code,
                429,
            )
            # Second Googler behind the same LB IP is not throttled by user A.
            self.assertEqual(
                self.client.post("/connect?bot_type=tts-llm-stt", json={}, headers={"X-Goog-IAP-JWT-Assertion": tok_b, "X-Forwarded-For": "2.2.2.2, 198.51.100.10"}).status_code,
                200,
            )

        fake_req = MagicMock()
        fake_req.headers = {"x-forwarded-for": "9.9.9.9, 1.2.3.4, 198.51.100.10"}
        fake_req.client = None
        with patch.dict(os.environ, {"LB_PROXY_IPS": "198.51.100.10"}, clear=False):
            self.assertEqual(server._extract_client_ip(fake_req), "1.2.3.4")

    def test_live_voices_validates_bcp47_negative_caches_and_closes_client(self):
        self.assertEqual(self.client.get("/api/live-voices?language_code=en_US;bad").status_code, 400)
        fake_client = MagicMock()
        fake_client.voices.list.side_effect = RuntimeError("boom")
        with patch.dict(os.environ, {"GEMINI_API_KEY": "k"}, clear=False), \
             patch("google.genai.Client", return_value=fake_client) as ctor:
            r1 = self.client.get("/api/live-voices?language_code=zz-ZZ")
            r2 = self.client.get("/api/live-voices?language_code=zz-ZZ")
            self.assertEqual(r1.json()["source"], "error")
            self.assertEqual(r2.json()["source"], "error_cache")
            self.assertEqual(ctor.call_count, 1)
            fake_client.close.assert_called_once()


class TestDiagnosticBufferTracingAndVobizStore(unittest.TestCase):
    def test_diagnostic_buffer_concurrent_access_has_zero_errors(self):
        diagnostic_buffer.bind_session("conc", "tts-llm-stt")
        errors = []
        stop = threading.Event()

        def writer():
            try:
                i = 0
                while not stop.is_set() and i < 300:
                    diagnostic_buffer.append_diagnostic_log("Evt", f"msg {i}")
                    diagnostic_buffer.record_metric("conc", i, "tts-llm-stt", "tts", 10.0)
                    i += 1
            except Exception as exc:
                errors.append(exc)

        def reader():
            try:
                for _ in range(300):
                    diagnostic_buffer.get_recent_diagnostic_logs(50, session_id="conc")
                    diagnostic_buffer.get_latency_summary("conc")
            except Exception as exc:
                errors.append(exc)

        def clearer():
            try:
                for _ in range(100):
                    diagnostic_buffer.clear_diagnostic_logs("conc")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=fn) for fn in (writer, reader, clearer)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        stop.set()
        self.assertEqual(errors, [])

    def test_tracer_disabled_returns_none(self):
        with patch.dict(os.environ, {"LANGSMITH_TRACING": "false"}, clear=False):
            os.environ.pop("LANGSMITH_API_KEY", None)
            tracer = tracing.LangSmithTracer()
            self.assertIsNone(tracer.start_session("s1", "m", "Puck", "en-US"))
            self.assertIsNone(tracer.get_current_trace_url())

    def test_vobiz_store_prunes_expired_rate_limit_keys(self):
        store = vobiz_telephony.VobizCallStore()
        for i in range(200):
            store.record_auth_failure(f"10.0.0.{i}", window_secs=60.0)
        self.assertEqual(len(store._auth_fail_times), 200)
        with store._lock:
            for k in store._auth_fail_times:
                store._auth_fail_times[k] = [0.0]
            store._prune_locked(auth_window_secs=1.0)
        self.assertEqual(len(store._auth_fail_times), 0)

    def test_shared_store_uses_pooled_http_and_maps_http_errors(self):
        fake_resp = MagicMock(status_code=404, reason_phrase="Not Found", headers={}, content=b'{"error":"NOT_FOUND"}', text="")
        fake_client = MagicMock()
        fake_client.request.return_value = fake_resp
        store = FirestoreSharedStore("proj", "db")
        with patch.object(store, "_token", return_value="tok"), \
             patch.object(iap_auth, "get_shared_http_client", return_value=fake_client):
            with self.assertRaises(urllib.error.HTTPError) as exc:
                store._request("GET", "https://firestore.googleapis.com/v1/projects/proj/databases/db/documents/x")
            self.assertEqual(exc.exception.code, 404)

    def test_visit_counter_uses_pooled_http_and_handles_404(self):
        fake_client = MagicMock()
        fake_client.get.return_value = MagicMock(status_code=404)
        with patch.object(visit_counter, "_firestore_doc_path", return_value="projects/p/databases/d/documents/c/x"), \
             patch.object(visit_counter, "_get_firestore_token", return_value="tok"), \
             patch.object(iap_auth, "get_shared_http_client", return_value=fake_client):
            self.assertEqual(visit_counter._firestore_get_visits(), 0)


class TestAgentLifecycleIdleAndEmotion(unittest.IsolatedAsyncioTestCase):
    def test_emotion_defaults_off_and_ledger_records_auxiliary_stage(self):
        import agent
        import agent_live
        self.assertIs(inspect.signature(agent.run_agent).parameters["emotion_enabled"].default, False)
        self.assertIs(inspect.signature(agent_live.run_agent_live).parameters["emotion_enabled"].default, False)
        self.assertIs(inspect.signature(server.websocket_endpoint).parameters["emotion_enabled"].default, False)

        ledger = cascade_pricing.CascadeCostLedger("s-emo")
        ledger.begin(
            "emotion",
            "gemini-decision-1",
            "gemini",
            complete=True,
            usage={"prompt_token_count": 40, "response_token_count": 2, "audio_seconds": 1.5},
        )
        snap = ledger.snapshot()
        self.assertEqual([s["stage"] for s in snap["stages"]], ["stt", "llm", "tts"])
        self.assertEqual(len(snap["auxiliary_stages"]), 1)
        self.assertEqual(snap["auxiliary_stages"][0]["requests"], 1)
        self.assertEqual(snap["auxiliary_stages"][0]["prompt_tokens"], 40)

    async def test_transcribe_live_bounded_queue_and_client_close_and_cycle2(self):
        import agent

        created = []

        def make_client(**kwargs):
            c = MagicMock()
            c.aio = MagicMock()
            c.aio.aclose = AsyncMock()
            c.close = MagicMock()
            c._api_client = None
            created.append(c)
            return c

        from pipecat.clocks.system_clock import SystemClock
        from pipecat.processors.frame_processor import FrameProcessorSetup
        from pipecat.utils.asyncio.task_manager import TaskManager

        with patch.object(agent.genai, "Client", side_effect=make_client):
            svc = agent.CustomGeminiTranscribeLiveService(api_key="k", is_ai_studio=True)
            svc.push_frame = AsyncMock()
            await svc.setup(
                FrameProcessorSetup(
                    clock=SystemClock(),
                    task_manager=TaskManager(),
                    pipeline_worker=MagicMock(),
                )
            )
            self.addAsyncCleanup(svc.cleanup)
            for i in range(300):
                await svc.process_frame(AudioRawFrame(audio=bytes([i % 251]) * 4, sample_rate=16000, num_channels=1), direction=None)
            self.assertEqual(svc._audio_queue.qsize(), agent._TRANSCRIBE_AUDIO_QUEUE_MAXSIZE)
            # VADUserStoppedSpeakingFrame on a FULL queue must not deadlock (P0-1 regression).
            from pipecat.frames.frames import VADUserStoppedSpeakingFrame
            svc._vad_speech_active = True
            await asyncio.wait_for(
                svc.process_frame(VADUserStoppedSpeakingFrame(), direction=None),
                timeout=0.5,
            )
            self.assertEqual(svc._audio_queue.qsize(), agent._TRANSCRIBE_AUDIO_QUEUE_MAXSIZE)
            await svc.cleanup()
            self.assertEqual(svc._audio_queue.qsize(), 0)
            self.assertIsNone(svc._client)
            created[0].aio.aclose.assert_awaited_once()
            created[0].close.assert_called_once()

            # Cycle-2 start rebuilds client cleanly.
            with patch.object(svc, "create_task", side_effect=lambda coro, *a, **kw: (coro.close(), None)[1]):
                await svc.start(StartFrame())
            self.assertIs(svc._client, created[1])

    async def test_user_idle_processor_fires_resets_and_cleans_up(self):
        from pipecat.clocks.system_clock import SystemClock
        from pipecat.processors.frame_processor import FrameProcessorSetup
        from pipecat.utils.asyncio.task_manager import TaskManager

        fired = []

        async def cb(proc, count):
            fired.append(count)
            if count == 1:
                raise RuntimeError("transient push error")
            return count < 3

        proc = UserIdleProcessor(callback=cb, timeout=0.05)
        proc.push_frame = AsyncMock()
        await proc.setup(
            FrameProcessorSetup(
                clock=SystemClock(),
                task_manager=TaskManager(),
                pipeline_worker=MagicMock(),
            )
        )
        self.addAsyncCleanup(proc.cleanup)
        await proc.process_frame(StartFrame())
        await proc.process_frame(BotStartedSpeakingFrame())
        await asyncio.sleep(0.28)
        self.assertEqual(fired, [])
        await proc.process_frame(BotStoppedSpeakingFrame())
        await asyncio.sleep(0.55)
        self.assertGreaterEqual(len(fired), 2)
        proc.timeout = 6.0
        await proc.process_frame(VADUserStartedSpeakingFrame())
        self.assertEqual(proc.retry_count, 0)
        self.assertEqual(proc.timeout, 0.05)
        await proc.cleanup()
        self.assertIsNone(proc.timer_task)

    async def test_keepalive_extension_and_tts_llm_extra_client_close(self):
        import agent

        auth_sess = MagicMock(closed=False)
        auth_sess.close = AsyncMock()
        auth_req = MagicMock(_session=None)
        aio_sess = MagicMock(_auth_request=auth_req, connector=None)
        api_client = MagicMock()
        api_client._use_aiohttp.return_value = True
        api_client._get_aiohttp_session = AsyncMock(return_value=aio_sess)
        client = MagicMock(_api_client=api_client)
        client.aio = MagicMock(aclose=AsyncMock())
        client.close = MagicMock()

        with patch("aiohttp.ClientSession", return_value=auth_sess), \
             patch("aiohttp.TCPConnector") as conn_cls:
            owned = await agent._extend_genai_aiohttp_keepalive(client, keepalive_timeout=300.0)
            self.assertIs(owned, auth_sess)
            self.assertIs(auth_req._session, auth_sess)
            conn_cls.assert_called_once_with(limit=0, keepalive_timeout=300.0)

        fallback = MagicMock(_api_client=None)
        fallback.aio = MagicMock(aclose=AsyncMock())
        fallback.close = MagicMock()
        mixin = agent._MeteredGeminiLLMMixin()
        mixin._aistudio_fallback_client = fallback
        mixin._owned_auth_session = auth_sess
        await mixin._close_extra_clients()
        fallback.aio.aclose.assert_awaited_once()
        fallback.close.assert_called_once()
        auth_sess.close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()

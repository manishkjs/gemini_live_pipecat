"""Unit tests for runtime_compat credential/SSL caching and ONNX session pooling."""

from __future__ import annotations

import datetime
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import numpy as np

import runtime_compat


class _FakeCreds:
    def __init__(self, token: str = "tok-1", expires_in_secs: float = 3600.0):
        self.token = token
        self.valid = True
        self.expired = False
        self.expiry = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
            seconds=expires_in_secs
        )
        self.refresh_calls = 0

    def refresh(self, _request):
        self.refresh_calls += 1
        self.valid = True
        self.expired = False


class TestRuntimeCompatPerf(unittest.TestCase):
    def setUp(self):
        runtime_compat.install_runtime_patches()
        with runtime_compat._VERTEX_CREDS_LOCK:
            runtime_compat._VERTEX_CREDS_CACHE.clear()

    def test_vertex_credentials_cache_reuses_fresh_token_and_refreshes_near_expiry(self):
        created: list[_FakeCreds] = []

        def fake_default(scopes=None):
            cred = _FakeCreds(token=f"tok-{len(created) + 1}", expires_in_secs=3600.0)
            cred.valid = False  # force initial refresh on first load
            created.append(cred)
            return cred, "proj"

        with mock.patch.object(runtime_compat, "_ensure_valid_adc", return_value=None), \
                mock.patch("google.auth.default", side_effect=fake_default), \
                mock.patch("google.auth.transport.requests.Request", return_value=object()):
            c1 = runtime_compat.get_cached_vertex_credentials()
            c2 = runtime_compat.get_cached_vertex_credentials()
            self.assertIs(c1, c2)
            self.assertEqual(len(created), 1)
            self.assertEqual(c1.refresh_calls, 1)

            # Force near-expiry (< 120s margin) -> must refresh on next Cycle-2 call.
            c1.expiry = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
                seconds=30
            )
            c3 = runtime_compat.get_cached_vertex_credentials()
            self.assertEqual(len(created), 2)
            self.assertIsNot(c1, c3)

    def test_vertex_credentials_concurrent_refresh_coalesces_to_single_refresh(self):
        created: list[_FakeCreds] = []
        barrier = threading.Barrier(4)

        def fake_default(scopes=None):
            time.sleep(0.02)
            cred = _FakeCreds(token=f"tok-{len(created) + 1}", expires_in_secs=3600.0)
            cred.valid = False
            created.append(cred)
            return cred, "proj"

        results: list[object] = []
        errors: list[Exception] = []

        def worker():
            try:
                barrier.wait(timeout=5)
                results.append(runtime_compat.get_cached_vertex_credentials())
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(runtime_compat, "_ensure_valid_adc", return_value=None), \
                mock.patch("google.auth.default", side_effect=fake_default), \
                mock.patch("google.auth.transport.requests.Request", return_value=object()):
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].refresh_calls, 1)

    def test_vertex_credentials_cache_invalidates_on_file_mtime_change(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tmp:
            tmp.write('{"type": "service_account", "id": 1}')
            path = tmp.name
        try:
            calls = 0

            def fake_from_file(p, scopes=None):
                nonlocal calls
                calls += 1
                return _FakeCreds(token=f"file-tok-{calls}")

            with mock.patch(
                "google.oauth2.service_account.Credentials.from_service_account_file",
                side_effect=fake_from_file,
            ), mock.patch("google.auth.transport.requests.Request", return_value=object()):
                c1 = runtime_compat.get_cached_vertex_credentials(credentials_path=path)
                c2 = runtime_compat.get_cached_vertex_credentials(credentials_path=path)
                self.assertIs(c1, c2)
                self.assertEqual(calls, 1)

                # Bump file mtime -> cache must miss and reload.
                stat = os.stat(path)
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
                c3 = runtime_compat.get_cached_vertex_credentials(credentials_path=path)
                self.assertIsNot(c1, c3)
                self.assertEqual(calls, 2)
        finally:
            os.unlink(path)

    def test_genai_ssl_ctx_cache_reuses_and_expires(self):
        calls = 0
        sentinel_a = object()
        sentinel_b = object()

        def fake_orig():
            nonlocal calls
            calls += 1
            return sentinel_a if calls == 1 else sentinel_b

        orig_saved = runtime_compat._orig_genai_get_client_cert_ssl_ctx
        try:
            runtime_compat._orig_genai_get_client_cert_ssl_ctx = fake_orig
            with runtime_compat._GENAI_SSL_CTX_LOCK:
                runtime_compat._genai_ssl_ctx_cached = False
                runtime_compat._genai_ssl_ctx_value = None
                runtime_compat._genai_ssl_ctx_expires_at = 0.0

            v1 = runtime_compat._get_cached_genai_client_cert_ssl_ctx()
            v2 = runtime_compat._get_cached_genai_client_cert_ssl_ctx()
            self.assertIs(v1, sentinel_a)
            self.assertIs(v2, sentinel_a)
            self.assertEqual(calls, 1)

            with runtime_compat._GENAI_SSL_CTX_LOCK:
                runtime_compat._genai_ssl_ctx_expires_at = time.monotonic() - 1.0
            v3 = runtime_compat._get_cached_genai_client_cert_ssl_ctx()
            self.assertIs(v3, sentinel_b)
            self.assertEqual(calls, 2)
        finally:
            runtime_compat._orig_genai_get_client_cert_ssl_ctx = orig_saved
            with runtime_compat._GENAI_SSL_CTX_LOCK:
                runtime_compat._genai_ssl_ctx_cached = False
                runtime_compat._genai_ssl_ctx_expires_at = 0.0

    def test_silero_onnx_session_is_shared_with_isolated_rnn_states(self):
        from pipecat.audio.vad.silero import SileroVADAnalyzer

        v1 = SileroVADAnalyzer()
        v2 = SileroVADAnalyzer()
        v1.set_sample_rate(16000)
        v2.set_sample_rate(16000)

        self.assertIs(v1._model.session, v2._model.session)
        self.assertIsNot(v1._model._state, v2._model._state)

        # Mutate v1 with a non-zero tone; v2's state must remain untouched (all zeros).
        t = np.arange(512, dtype=np.float32) / 16000.0
        tone = (np.sin(2.0 * np.pi * 440.0 * t) * 16000.0).astype("<i2").tobytes()
        v2_before = v2._model._state.copy()
        _ = v1.voice_confidence(tone)
        self.assertFalse(np.array_equal(v1._model._state, v2_before))
        self.assertTrue(np.array_equal(v2._model._state, v2_before))

    def test_smart_turn_onnx_session_is_shared_with_isolated_buffers(self):
        from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3

        st1 = LocalSmartTurnAnalyzerV3()
        st2 = LocalSmartTurnAnalyzerV3()

        self.assertIs(st1._session, st2._session)
        self.assertIsNot(st1._audio_buffer, st2._audio_buffer)

        # Concurrent calls on two instances sharing the read-only session must succeed.
        errors: list[Exception] = []

        def run_infer(analyzer):
            try:
                res = analyzer._predict_endpoint(np.zeros(16000, dtype=np.float32))
                self.assertIn("prediction", res)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=run_infer, args=(st1,))
        t2 = threading.Thread(target=run_infer, args=(st2,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()

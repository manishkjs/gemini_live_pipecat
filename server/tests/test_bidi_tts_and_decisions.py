"""Unit tests for Decisions API v2 defaults/pricing, TTS runaway guard, and Vertex Bidi TTS."""
from __future__ import annotations

import asyncio
import base64
from decimal import Decimal
import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

import numpy as np

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

import cascade_pricing  # noqa: E402
from processors import background_speech_gate, emotion_perception  # noqa: E402
from processors.gemini_bidi_tts import (  # noqa: E402
    BidiFatalError,
    BidiTTSWarmPool,
    bidi_ws_url,
    build_bidi_chunk_frame,
    build_bidi_setup_frame,
    clear_global_fatal_keys,
    is_fatal_bidi_error,
    normalize_bidi_usage_metadata,
    redact_sensitive,
    resolve_bidi_location,
    stream_bidi_tts_turn,
)
from processors.tts_reliability import (  # noqa: E402
    BIDI_NORMAL_MAX_OUTPUT_TOKENS,
    BIDI_SHORT_MAX_OUTPUT_TOKENS,
    GreetingBackchannelCache,
    TTSAudioRunawayGuard,
    bidi_max_output_tokens_bucket,
    compute_bidi_max_output_tokens,
    prepare_short_tts_input,
    trim_runaway_silence_pcm16,
)
import tts_script  # noqa: E402
import voice_profiles  # noqa: E402


def _pcm_tone(amplitude: int, duration_s: float, sample_rate: int = 24000) -> bytes:
    n = max(1, int(round(sample_rate * duration_s)))
    return np.full(n, amplitude, dtype="<i2").tobytes()


def _pcm_zeros(duration_s: float, sample_rate: int = 24000) -> bytes:
    n = max(1, int(round(sample_rate * duration_s)))
    return bytes(n * 2)


class _FakeWebSocket:
    """Minimal in-memory WebSocket matching ``websockets`` client behavior."""

    def __init__(self, incoming: list[str | Exception], *, sid: str = "srv-1", send_setup_ok: bool = True):
        self._incoming: list[str | Exception] = []
        if send_setup_ok:
            self._incoming.append(json.dumps({"setupComplete": {"sessionId": sid}}))
        self._incoming.extend(incoming)
        self.sent: list[dict] = []
        self.closed = False
        self.close_calls = 0

    async def send(self, data: str) -> None:
        if self.closed:
            raise RuntimeError("send on closed socket")
        self.sent.append(json.loads(data))

    async def recv(self) -> str:
        if self.closed:
            import websockets

            raise websockets.exceptions.ConnectionClosedOK(None, None)
        if not self._incoming:
            import websockets

            raise websockets.exceptions.ConnectionClosedOK(None, None)
        item = self._incoming.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True
        self.close_calls += 1


class _FakeTokenProvider:
    async def get_token(self) -> str:
        return "fake-oauth-token"


class TestDecisionsV2ConfigAndPricing(unittest.TestCase):
    def test_default_model_and_env_rollback(self):
        self.assertEqual(emotion_perception.DEFAULT_DECISION_MODEL, "gemini-decision-2")
        self.assertEqual(background_speech_gate.DEFAULT_DECISION_MODEL, "gemini-decision-2")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_DECISION_MODEL", None)
            self.assertEqual(emotion_perception.resolve_decision_model(), "gemini-decision-2")
        with patch.dict(os.environ, {"GEMINI_DECISION_MODEL": "gemini-decision-1"}, clear=False):
            self.assertEqual(emotion_perception.resolve_decision_model(), "gemini-decision-1")
            self.assertEqual(emotion_perception.resolve_decision_model("custom-model"), "custom-model")
        # Negative case: blank env var falls back cleanly to default.
        with patch.dict(os.environ, {"GEMINI_DECISION_MODEL": "   "}, clear=False):
            self.assertEqual(emotion_perception.resolve_decision_model(), "gemini-decision-2")

    def test_decisions_pricing_and_bidi_tts_rate_card(self):
        card = cascade_pricing.rate_card("emotion", "gemini-decision-2", "gemini")
        self.assertIsNotNone(card)
        self.assertEqual(card["text_in"], "0.10")
        self.assertEqual(card["text_out"], "0.00")

        ledger = cascade_pricing.CascadeCostLedger("sess-dec")
        ledger.begin(
            "emotion",
            "gemini-decision-2",
            "gemini",
            complete=True,
            usage={
                "prompt_token_count": 10_000,
                "response_token_count": 0,
                "total_token_count": 10_000,
                "audio_seconds": 2.0,
            },
        )
        snap = ledger.snapshot()
        aux = snap["auxiliary_stages"][0]
        self.assertTrue(aux["complete"])
        self.assertEqual(Decimal(aux["known_usd"]), Decimal("0.001"))
        self.assertEqual(aux["issues"], [])

        # Bidi TTS suffix maps to the exact gemini-3.8-flash-lite-tts rate card.
        bidi_card = cascade_pricing.rate_card("tts", "gemini-3.8-flash-lite-tts-bidi", "vertex", at="2026-12-16")
        self.assertEqual((bidi_card["text_in"], bidi_card["audio_out"]), ("0.50", "6.00"))
        self.assertTrue(tts_script.is_gemini_38_tts("gemini-3.8-flash-lite-tts-bidi"))
        self.assertFalse(voice_profiles.supports_gemini_clone("gemini-3.8-flash-lite-tts-bidi"))
        # Negative case: unrelated model stays unsupported.
        self.assertFalse(tts_script.is_gemini_38_tts("gemini-3.1-flash-tts-preview"))
        self.assertFalse(voice_profiles.supports_gemini_clone("google-tts"))


class TestTTSReliability(unittest.TestCase):
    def test_prepare_short_tts_input_trims_ellipsis_and_stretch_words(self):
        text, style = prepare_short_tts_input("Hello...", "warm, sleepy, trailing off, unhurried")
        self.assertEqual(text, "Hello")
        self.assertEqual(style, "warm")
        # Whisper style is preserved; multi-word lines stay untouched.
        t_long, s_long = prepare_short_tts_input("Wait for a second...", "slowly, unhurried")
        self.assertEqual(t_long, "Wait for a second...")
        self.assertEqual(s_long, "slowly, unhurried")
        _, s_whisper = prepare_short_tts_input("Hi...", "soft whisper, trailing off")
        self.assertIn("whisper", s_whisper)

    def test_runaway_guard_aborts_exact_zeros_after_input_complete(self):
        guard = TTSAudioRunawayGuard(text="hello", style="warm", input_complete=True)
        out_speech = guard.feed(_pcm_tone(2000, 0.30))
        self.assertGreater(len(out_speech), 0)
        self.assertFalse(guard.should_abort)
        # 1.2s of exact zeros exceeds 0.9s short-utterance threshold.
        out_tail = guard.feed(_pcm_zeros(1.20))
        self.assertTrue(guard.should_abort)
        self.assertEqual(guard.clip_reason, "exact_zero_runaway")
        # Only ~40 ms cosine-faded tail should be emitted, not 1.2 s of zeros.
        self.assertLessEqual(len(out_tail), int(24000 * 0.05) * 2)

    def test_runaway_guard_preserves_mid_turn_pause_before_input_complete(self):
        guard = TTSAudioRunawayGuard(text="This is a longer multi-chunk reply.", input_complete=False)
        self.assertGreater(len(guard.feed(_pcm_tone(2000, 0.30))), 0)
        # 1.6s silence before mark_input_complete must NOT abort.
        guard.feed(_pcm_zeros(1.60))
        self.assertFalse(guard.should_abort)
        # Speech resumes: buffered pause is kept intact.
        resumed = guard.feed(_pcm_tone(2000, 0.20))
        self.assertGreater(len(resumed), len(_pcm_tone(2000, 1.50)))
        guard.mark_input_complete(text="This is a longer multi-chunk reply.")
        guard.feed(_pcm_zeros(1.60))
        self.assertFalse(guard.should_abort)
        guard.feed(_pcm_zeros(1.10))
        self.assertTrue(guard.should_abort)

    def test_runaway_guard_whisper_floor_and_max_duration_cap(self):
        whisper = TTSAudioRunawayGuard(text="secret message here", style="soft intimate whisper")
        self.assertEqual(whisper.silence_rms_threshold, 12.0)
        self.assertGreater(len(whisper.feed(_pcm_tone(20, 0.20))), 0)
        self.assertTrue(whisper.had_real_speech)

        capped = TTSAudioRunawayGuard(text="hello", max_audio_s=0.50)
        out = capped.feed(_pcm_tone(3000, 1.20))
        self.assertTrue(capped.should_abort)
        self.assertEqual(capped.clip_reason, "max_duration_cap")
        self.assertLessEqual(len(out), int(24000 * 0.52) * 2)

    def test_runaway_guard_finish_drops_zeros_preserves_brief_quiet_nonzero(self):
        zero_guard = TTSAudioRunawayGuard(text="hello")
        self.assertEqual(zero_guard.feed(_pcm_zeros(0.20)), b"")
        self.assertEqual(zero_guard.finish(), b"")

        long_zero = TTSAudioRunawayGuard(text="hello")
        self.assertEqual(long_zero.feed(_pcm_zeros(1.60)), b"")
        self.assertTrue(long_zero.should_abort)
        self.assertEqual(long_zero.clip_reason, "leading_silence_only")

        quiet_nonzero = TTSAudioRunawayGuard(text="hello")
        raw = _pcm_tone(16, 0.02)
        self.assertEqual(quiet_nonzero.feed(raw), b"")
        self.assertEqual(quiet_nonzero.finish(), raw)
        self.assertFalse(quiet_nonzero.had_real_speech)

    def test_greeting_cache_hashes_voice_key_and_evicts_lru(self):
        cache = GreetingBackchannelCache(max_entries=2)
        secret_key = "voicekey_SUPER_SECRET_SHOULD_NOT_APPEAR"
        pcm = _pcm_tone(1500, 0.40) + _pcm_zeros(0.80)
        self.assertTrue(cache.put("gemini-3.8-flash-lite-tts", secret_key, "Hello?", "warm", pcm))
        for key in cache._store:
            self.assertNotIn("SUPER_SECRET", repr(key))
        hit = cache.lookup("gemini-3.8-flash-lite-tts", secret_key, "hello?", "WARM")
        self.assertIsNotNone(hit)
        self.assertLess(len(hit), len(pcm))
        # Reject multi-word lines and all-silent PCM.
        self.assertFalse(cache.put("gemini-3.8-flash-lite-tts", "Puck", "one two three words", "", _pcm_tone(1500, 0.40)))
        self.assertFalse(cache.put("gemini-3.8-flash-lite-tts", "Puck", "Hi", "", _pcm_zeros(0.40)))
        trimmed, clipped, reason = trim_runaway_silence_pcm16(pcm, text="Hello?")
        self.assertTrue(clipped and reason == "exact_zero_runaway" and len(trimmed) < len(pcm))

    def test_bidi_token_buckets_and_compute(self):
        self.assertEqual(bidi_max_output_tokens_bucket("Hello"), BIDI_NORMAL_MAX_OUTPUT_TOKENS)
        self.assertEqual(bidi_max_output_tokens_bucket("Hello", strict_short_cap=True), BIDI_SHORT_MAX_OUTPUT_TOKENS)
        self.assertIsNone(bidi_max_output_tokens_bucket(" ".join(["word"] * 35)))
        self.assertGreaterEqual(compute_bidi_max_output_tokens("Hello"), 85)


class TestBidiWarmPoolAndService(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        clear_global_fatal_keys()

    def tearDown(self) -> None:
        clear_global_fatal_keys()

    def test_url_setup_usage_and_redaction(self):
        self.assertIn("aiplatform.googleapis.com", bidi_ws_url("global"))
        self.assertIn("aiplatform.us.rep.googleapis.com", bidi_ws_url("us"))
        self.assertIn("aiplatform.eu.rep.googleapis.com", bidi_ws_url("eu"))
        with self.assertRaises(ValueError):
            bidi_ws_url("us/../evil")
        self.assertEqual(resolve_bidi_location(has_custom_voice=True), "global")
        setup = build_bidi_setup_frame("proj-1", "global", "Puck", "gemini-3.8-flash-lite-tts", max_output_tokens=125)
        self.assertEqual(setup["setup"]["generationConfig"]["maxOutputTokens"], 125)
        self.assertEqual(setup["setup"]["generationConfig"]["speechConfig"]["voiceConfig"]["voice"], "Puck")
        c0 = build_bidi_chunk_frame("Hi ", style="warm", turn_complete=False)
        c1 = build_bidi_chunk_frame("there", style=None, turn_complete=True)
        self.assertIn("speechMetadata", c0["clientContent"]["turns"][0]["parts"][0])
        self.assertNotIn("speechMetadata", c1["clientContent"]["turns"][0]["parts"][0])
        norm = normalize_bidi_usage_metadata({"promptTokenCount": 7, "candidatesTokenCount": 48, "totalTokenCount": 55})
        self.assertEqual(norm, {"prompt_token_count": 7, "candidates_token_count": 48, "total_token_count": 55})
        self.assertNotIn("SECRET", redact_sensitive("Bearer tokSECRET voicekey_SECRET voice_SECRET"))

    async def test_warm_pool_replenishes_enforces_one_turn_and_closes_cleanly(self):
        now = [100.0]
        created: list[_FakeWebSocket] = []

        async def fake_connect(url, **kwargs):
            ws = _FakeWebSocket([], sid=f"sid-{len(created) + 1}")
            created.append(ws)
            return ws

        pool = BidiTTSWarmPool(
            project_id="proj-1",
            target_pool_size=2,
            idle_ttl_s=45.0,
            token_provider=_FakeTokenProvider(),
            connect_fn=fake_connect,
            clock=lambda: now[0],
        )
        pool.schedule_warm("global", "Puck", "gemini-3.8-flash-lite-tts", max_output_tokens=500)
        await asyncio.sleep(0.05)
        self.assertEqual(pool.queued_count("global", "Puck", "gemini-3.8-flash-lite-tts", max_output_tokens=500), 2)

        lease1 = await pool.acquire("global", "Puck", "gemini-3.8-flash-lite-tts", max_output_tokens=500)
        self.assertTrue(lease1.was_warm)
        await asyncio.sleep(0.05)
        # Acquire immediately replenished back to 2 warm sockets.
        self.assertEqual(pool.queued_count("global", "Puck", "gemini-3.8-flash-lite-tts", max_output_tokens=500), 2)

        lease2 = await pool.acquire("global", "Puck", "gemini-3.8-flash-lite-tts", max_output_tokens=500)
        self.assertNotEqual(lease1.ws, lease2.ws)
        self.assertTrue(lease2.was_warm)

        # Idle TTL expiry closes stale sockets.
        await asyncio.sleep(0.05)
        now[0] += 50.0
        lease3 = await pool.acquire("global", "Puck", "gemini-3.8-flash-lite-tts", max_output_tokens=500, replenish=False)
        self.assertFalse(lease3.was_warm)

        await pool.close_all()
        await asyncio.sleep(0.02)
        for ws in created:
            if ws not in (lease1.ws, lease2.ws, lease3.ws):
                self.assertTrue(ws.closed)

    async def test_stream_bidi_turn_chunk0_only_style_and_timeout_and_close(self):
        tone = _pcm_tone(2500, 0.20)
        ws = _FakeWebSocket(
            [
                json.dumps({"serverContent": {"modelTurn": {"parts": [{"inlineData": {"data": base64.b64encode(tone).decode()}}]}}}),
                json.dumps({"usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 10, "totalTokenCount": 15}, "serverContent": {"turnComplete": True}}),
            ],
            send_setup_ok=False,
        )
        events = [e async for e in stream_bidi_tts_turn(ws, ["Hello ", "world"], style="warm")]
        await asyncio.sleep(0.02)
        self.assertTrue(ws.closed)
        self.assertEqual(len(ws.sent), 3)  # chunk 0, chunk 1, turnComplete
        self.assertEqual(ws.sent[0]["clientContent"]["turns"][0]["parts"][0]["speechMetadata"], {"style": "warm"})
        self.assertNotIn("speechMetadata", ws.sent[1]["clientContent"]["turns"][0]["parts"][0])
        self.assertTrue(ws.sent[2]["clientContent"]["turnComplete"])
        self.assertTrue(any(e.turn_complete for e in events))
        self.assertTrue(any(e.pcm == tone for e in events))

    async def test_vertex_bidi_rejects_clone_voice_and_never_falls_back_to_aistudio(self):
        import agent
        from pipecat.frames.frames import ErrorFrame
        import websockets.exceptions
        from websockets.frames import Close

        # 1. Both VertexBidiGeminiTTSService and explicit Vertex CustomVertexGeminiTTSService reject clone keys.
        with self.assertRaises(ValueError):
            agent.VertexBidiGeminiTTSService(
                project_id="proj-1",
                voice_id="Gemini-Clone-Male",
                voice_key="voicekey_OTHER_PROJECT_KEY",
                bidi_pool=BidiTTSWarmPool(project_id="proj-1", token_provider=_FakeTokenProvider()),
            )
        with self.assertRaises(ValueError):
            agent.VertexBidiGeminiTTSService(
                project_id="proj-1",
                voice_id="Gemini-Clone-Female",
                bidi_pool=BidiTTSWarmPool(project_id="proj-1", token_provider=_FakeTokenProvider()),
            )
        with self.assertRaises(ValueError):
            agent.CustomVertexGeminiTTSService(
                project_id="proj-1",
                location="us-central1",
                voice_id="Gemini-Clone-Male",
                model="gemini-3.1-flash-tts-preview",
                voice_key="voicekey_OTHER_PROJECT_KEY",
            )

        # 2. On Vertex setup error (e.g. 403), VertexBidi emits ErrorFrame and never calls AI Studio / super().run_tts.
        dials = {"n": 0}

        async def fail_connect(url, **kwargs):
            dials["n"] += 1
            return _FakeWebSocket(
                [websockets.exceptions.ConnectionClosedError(Close(1007, "403 permission denied"), None)],
                send_setup_ok=False,
            )

        pool = BidiTTSWarmPool(
            project_id="proj-1",
            token_provider=_FakeTokenProvider(),
            connect_fn=fail_connect,
        )
        svc = agent.VertexBidiGeminiTTSService(
            project_id="proj-1",
            voice_id="Puck",
            bidi_pool=pool,
        )
        self.assertFalse(svc._is_aistudio)
        self.assertIsNone(svc._client)
        self.assertEqual(svc._cost_provider, "vertex")
        with patch.object(agent, "publish_cost", AsyncMock()), \
             patch.object(agent.CustomVertexGeminiTTSService, "run_tts") as super_run:
            frames = [f async for f in svc.run_tts("Hello from Vertex", "ctx-1")]
            super_run.assert_not_called()
        self.assertTrue(svc._bidi_disabled)
        self.assertEqual(len(frames), 1)
        self.assertIsInstance(frames[0], ErrorFrame)
        self.assertIn("Vertex Bidi TTS error", frames[0].error)
        dials_after_first = dials["n"]
        # Subsequent turn fails fast with ErrorFrame, 0 extra dials, never calls AI Studio.
        with patch.object(agent, "publish_cost", AsyncMock()), \
             patch.object(agent.CustomVertexGeminiTTSService, "run_tts") as super_run:
            frames2 = [f async for f in svc.run_tts("Second turn", "ctx-2")]
            super_run.assert_not_called()
        self.assertEqual(dials["n"], dials_after_first)
        self.assertIsInstance(frames2[0], ErrorFrame)
        await svc._close_client()

    async def test_sse_runaway_abort_closes_stream_and_greeting_cache_hits(self):
        import agent
        from types import SimpleNamespace

        cache = GreetingBackchannelCache(max_entries=16)
        svc = agent.CustomVertexGeminiTTSService(
            project_id="proj-1",
            location="global",
            voice_id="Puck",
            model="gemini-3.8-flash-lite-tts",
        )
        svc._get_greeting_cache = lambda: cache
        closed_flag = {"closed": False}

        async def runaway_sse(*, model, contents, config):
            async def _gen():
                try:
                    yield SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(inline_data=SimpleNamespace(data=_pcm_tone(2000, 0.25)))]))])
                    for _ in range(10):
                        yield SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(inline_data=SimpleNamespace(data=_pcm_zeros(0.30)))]))])
                finally:
                    closed_flag["closed"] = True
            return _gen()

        svc._client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=runaway_sse)))
        with patch.object(agent, "publish_cost", AsyncMock()), patch.object(agent, "_extend_genai_aiohttp_keepalive", AsyncMock(return_value=None)):
            frames = [f async for f in svc.run_tts("Hello", "ctx-runaway")]
        self.assertTrue(closed_flag["closed"])
        total_pcm = sum(len(f.audio) for f in frames)
        self.assertLess(total_pcm, int(24000 * 0.50) * 2)
        self.assertEqual(cache.size, 0)  # Aborted runaway must not be cached.

        calls = 0

        async def clean_sse(*, model, contents, config):
            nonlocal calls
            calls += 1
            async def _gen():
                yield SimpleNamespace(
                    usage_metadata={"prompt_token_count": 2, "candidates_token_count": 8, "total_token_count": 10},
                    candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(inline_data=SimpleNamespace(data=_pcm_tone(2000, 0.30)))]))],
                )
            return _gen()

        svc._client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=clean_sse)))
        with patch.object(agent, "publish_cost", AsyncMock()), patch.object(agent, "_extend_genai_aiohttp_keepalive", AsyncMock(return_value=None)):
            f1 = [f async for f in svc.run_tts("Hello?", "ctx-g1")]
            f2 = [f async for f in svc.run_tts("Hello?", "ctx-g2")]
        self.assertEqual(calls, 1)
        self.assertEqual(b"".join(f.audio for f in f1), b"".join(f.audio for f in f2))
        await svc._close_client()

    async def test_vertex_bidi_happy_path_pricing_interruption_and_cycle2(self):
        import agent
        from pipecat.frames.frames import InterruptionFrame
        from pipecat.processors.frame_processor import FrameDirection

        tone = _pcm_tone(2500, 0.20)
        sockets: list[_FakeWebSocket] = []

        async def fake_connect(url, **kwargs):
            ws = _FakeWebSocket(
                [
                    json.dumps({"serverContent": {"modelTurn": {"parts": [{"inlineData": {"data": base64.b64encode(tone).decode()}}]}}}),
                    json.dumps({"usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 48, "totalTokenCount": 55}, "serverContent": {"turnComplete": True}}),
                ],
                sid=f"sid-{len(sockets) + 1}",
            )
            sockets.append(ws)
            return ws

        cache = GreetingBackchannelCache(max_entries=16)
        pool = BidiTTSWarmPool(project_id="proj-1", target_pool_size=1, token_provider=_FakeTokenProvider(), connect_fn=fake_connect)
        svc = agent.VertexBidiGeminiTTSService(project_id="proj-1", voice_id="Puck", bidi_pool=pool)
        svc._get_greeting_cache = lambda: cache
        svc._cascade_meter = cascade_pricing.CascadeCostLedger("sess-ok")
        with patch.object(agent, "publish_cost", AsyncMock()):
            frames = [f async for f in svc.run_tts("This is a complete reply.", "ctx-1")]
        self.assertTrue(any(len(f.audio) > 0 for f in frames))
        stage = svc._cascade_meter.snapshot()["stages"][2]
        self.assertTrue(stage["complete"])
        self.assertGreater(Decimal(stage["known_usd"]), Decimal(0))

        # Interruption immediately closes active Bidi socket.
        active = _FakeWebSocket([], send_setup_ok=False)
        svc._active_bidi_ws = active
        with patch.object(agent.CustomVertexGeminiTTSService, "_handle_interruption", AsyncMock()):
            await svc._handle_interruption(InterruptionFrame(), FrameDirection.DOWNSTREAM)
        await asyncio.sleep(0.02)
        self.assertTrue(active.closed)
        self.assertIsNone(svc._active_bidi_ws)

        # Cycle 2: close_all then reopen allows new warming.
        await svc._close_client()
        self.assertTrue(pool._closed)
        pool.reopen()
        self.assertFalse(pool._closed)
        await svc._close_client()

    async def test_r1_regressions_setup_empty_cancel_bad_json_and_fatal_fast_fail(self):
        import websockets.exceptions
        from websockets.frames import Close
        from processors.tts_reliability import compute_max_tts_duration_s, is_cacheable_short_greeting

        # 1. Empty {"setupComplete": {}} must succeed (not falsy-dropped).
        async def empty_sc_connect(url, **kwargs):
            return _FakeWebSocket([json.dumps({"setupComplete": {}})], send_setup_ok=False)

        pool_ok = BidiTTSWarmPool(project_id="p-empty", token_provider=_FakeTokenProvider(), connect_fn=empty_sc_connect)
        lease = await pool_ok.acquire("global", "Puck", "gemini-3.8-flash-lite-tts", replenish=False)
        self.assertTrue(lease.server_sid.startswith("local-"))
        await pool_ok.close_all()

        # 2. CancelledError during _open() recv closes the socket.
        recv_started = asyncio.Event()
        release = asyncio.Event()
        leaked = []

        class _HangingWS(_FakeWebSocket):
            async def recv(self):
                recv_started.set()
                await release.wait()
                return "{}"

        async def hang_connect(url, **kwargs):
            ws = _HangingWS([], send_setup_ok=False)
            leaked.append(ws)
            return ws

        pool_hang = BidiTTSWarmPool(project_id="p-hang", token_provider=_FakeTokenProvider(), connect_fn=hang_connect)
        task = asyncio.create_task(pool_hang.acquire("global", "Puck", "gemini-3.8-flash-lite-tts", replenish=False))
        await recv_started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.02)
        self.assertTrue(leaked[0].closed)
        await pool_hang.close_all()

        # 3. Malformed JSON, non-dict JSON, and {"setupComplete": null} close the socket.
        for bad_payload in ("not-json", "[1, 2, 3]", json.dumps({"setupComplete": None})):
            bad_ws = []

            async def bad_connect(url, _p=bad_payload, _arr=bad_ws, **kwargs):
                ws = _FakeWebSocket([_p], send_setup_ok=False)
                _arr.append(ws)
                return ws

            pool_bad = BidiTTSWarmPool(project_id="p-bad", token_provider=_FakeTokenProvider(), connect_fn=bad_connect)
            with self.assertRaises(Exception):
                await pool_bad.acquire("global", "Puck", "gemini-3.8-flash-lite-tts", replenish=False)
            await asyncio.sleep(0.02)
            self.assertTrue(bad_ws[0].closed)

        # 4. acquire() fails fast on fatal key without dialing again (and across a new session pool).
        connects = {"n": 0}

        async def fatal_connect(url, **kwargs):
            connects["n"] += 1
            return _FakeWebSocket(
                [websockets.exceptions.ConnectionClosedError(Close(1007, "Failed to decrypt Voice Replication Key"), None)],
                send_setup_ok=False,
            )

        pool_f1 = BidiTTSWarmPool(project_id="p-fat", target_pool_size=2, token_provider=_FakeTokenProvider(), connect_fn=fatal_connect)
        pool_f1.schedule_warm("global", "voicekey_BAD_CROSS", "gemini-3.8-flash-lite-tts", max_output_tokens=500)
        await asyncio.sleep(0.05)
        after_warm = connects["n"]
        with self.assertRaises(BidiFatalError):
            await pool_f1.acquire("global", "voicekey_BAD_CROSS", "gemini-3.8-flash-lite-tts", max_output_tokens=500)
        self.assertEqual(connects["n"], after_warm)
        # New session pool for same fatal key makes 0 dials.
        pool_f2 = BidiTTSWarmPool(project_id="p-fat", target_pool_size=2, token_provider=_FakeTokenProvider(), connect_fn=fatal_connect)
        with self.assertRaises(BidiFatalError):
            await pool_f2.acquire("global", "voicekey_BAD_CROSS", "gemini-3.8-flash-lite-tts", max_output_tokens=500)
        self.assertEqual(connects["n"], after_warm)

        # 5. speech_prompt_for strips -bidi; digit-heavy phone numbers get generous budget; CJK sentence excluded from greeting cache.
        self.assertEqual(
            tts_script.speech_prompt_for("gemini-3.8-flash-lite-tts-bidi"),
            tts_script.speech_prompt_for("gemini-3.8-flash-lite-tts"),
        )
        self.assertGreaterEqual(compute_max_tts_duration_s("+919876543210"), 8.0)
        self.assertFalse(is_cacheable_short_greeting("今日はとてもいい天気ですね、散歩に行きましょうか。"))
        self.assertTrue(is_fatal_bidi_error(RuntimeError("received 1007 invalid")))
        self.assertFalse(is_fatal_bidi_error(RuntimeError("transient on port 40312")))
        self.assertFalse(is_fatal_bidi_error(asyncio.TimeoutError("blip")))

    async def test_r1_regressions_cache_poisoning_isolation_and_ledger_discard(self):
        import agent
        from types import SimpleNamespace

        # 1. Language & transport isolation in GreetingBackchannelCache.
        cache = GreetingBackchannelCache(max_entries=16)
        cache.put("m", "Puck", "Hello?", "", _pcm_tone(1200, 0.3), language="hi-IN", transport="sse")
        self.assertIsNone(cache.lookup("m", "Puck", "Hello?", "", language="en-US", transport="sse"))
        self.assertIsNone(cache.lookup("m", "Puck", "Hello?", "", language="hi-IN", transport="bidi"))
        self.assertIsNotNone(cache.lookup("m", "Puck", "Hello?", "", language="hi-IN", transport="sse"))

        # 2. Failed clone fallback to Puck must NOT poison clone key in cache.
        svc = agent.CustomVertexGeminiTTSService(
            project_id="p-pois",
            location="global",
            voice_id="Gemini-Clone-Male",
            model="gemini-3.8-flash-lite-tts",
            voice_key="voicekey_BROKEN_ONE",
        )
        svc._get_greeting_cache = lambda: cache
        cache.clear()
        calls = {"n": 0}

        async def fallback_sse(*, model, contents, config):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("404 NOT_FOUND: The voice was not found")

            async def _gen():
                yield SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(inline_data=SimpleNamespace(data=_pcm_tone(1111, 0.3)))]))])
            return _gen()

        svc._client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=fallback_sse)))
        with patch.object(voice_profiles, "load_gemini_voice_key", return_value="voicekey_BROKEN_ONE"), \
             patch.object(agent, "publish_cost", AsyncMock()), \
             patch.object(agent, "_extend_genai_aiohttp_keepalive", AsyncMock(return_value=None)):
            frames = [f async for f in svc.run_tts("Okay.", "ctx-p")]
        self.assertTrue(len(frames) >= 1)
        self.assertEqual(cache.size, 0)

        # 3. Runaway abort without usage marks complete=False with clear issue.
        svc_r = agent.CustomVertexGeminiTTSService(project_id="p-r", location="global", voice_id="Puck", model="gemini-3.8-flash-lite-tts")
        svc_r._get_greeting_cache = lambda: cache
        svc_r._cascade_meter = cascade_pricing.CascadeCostLedger("sess-r")

        async def runaway(*, model, contents, config):
            async def _gen():
                yield SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(inline_data=SimpleNamespace(data=_pcm_tone(2000, 0.25)))]))])
                yield SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(inline_data=SimpleNamespace(data=_pcm_zeros(1.2)))]))])
            return _gen()

        svc_r._client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=runaway)))
        with patch.object(agent, "publish_cost", AsyncMock()), patch.object(agent, "_extend_genai_aiohttp_keepalive", AsyncMock(return_value=None)):
            _ = [f async for f in svc_r.run_tts("Hello", "ctx-r")]
        rec = next(iter(svc_r._cascade_meter.records.values()))
        self.assertFalse(rec["complete"])
        self.assertIn("runaway silence guard", rec["issue"])

        # 4. Transient acquire TimeoutError emits ErrorFrame without disabling Bidi or calling AI Studio; discard() bumps revision; decision stage shown.
        from pipecat.frames.frames import ErrorFrame

        async def timeout_connect(url, **kwargs):
            raise asyncio.TimeoutError("blip")

        pool_t = BidiTTSWarmPool(project_id="p-t", token_provider=_FakeTokenProvider(), connect_fn=timeout_connect)
        svc_t = agent.VertexBidiGeminiTTSService(project_id="p-t", voice_id="Puck", bidi_pool=pool_t)
        with patch.object(agent, "publish_cost", AsyncMock()), \
             patch.object(agent.CustomVertexGeminiTTSService, "run_tts") as super_run:
            t_frames = [f async for f in svc_t.run_tts("Transient test reply", "ctx-t")]
            super_run.assert_not_called()
        self.assertFalse(svc_t._bidi_disabled)
        self.assertEqual(len(t_frames), 1)
        self.assertIsInstance(t_frames[0], ErrorFrame)

        ledger = cascade_pricing.CascadeCostLedger("sess-aux")
        k_tmp = ledger.begin("tts", "gemini-3.8-flash-lite-tts", "vertex")
        rev_before = ledger.revision
        ledger.discard(k_tmp)
        self.assertEqual(ledger.revision, rev_before + 1)
        ledger.begin("decision", "gemini-decision-2", "gemini", complete=True, usage={"prompt_token_count": 1000, "response_token_count": 0, "total_token_count": 1000})
        snap = ledger.snapshot()
        self.assertEqual([a["stage"] for a in snap["auxiliary_stages"]], ["decision"])
        self.assertEqual(Decimal(snap["auxiliary_stages"][0]["known_usd"]), Decimal("0.0001"))

    async def test_r2_regressions_no_global_poison_circuit_breaker_and_cjk(self):
        import agent
        from types import SimpleNamespace
        from processors.tts_reliability import (
            TTSAudioRunawayGuard,
            is_cacheable_short_greeting,
            prepare_short_tts_input,
        )

        # 1. Stream-phase INVALID_ARGUMENT on shared Puck emits ErrorFrame and must NOT poison User B.
        from pipecat.frames.frames import ErrorFrame

        async def bad_stream_connect(url, **kwargs):
            return _FakeWebSocket([
                json.dumps({"error": {"code": 400, "message": "INVALID_ARGUMENT: bad style"}}),
            ])

        dials_b = {"n": 0}

        async def ok_stream_connect(url, **kwargs):
            dials_b["n"] += 1
            return _FakeWebSocket([
                json.dumps({"serverContent": {"modelTurn": {"parts": [{"inlineData": {"data": base64.b64encode(_pcm_tone(1000, 0.2)).decode(), "mimeType": "audio/pcm;rate=24000"}}]}, "turnComplete": True}}),
            ])

        svc_a = agent.VertexBidiGeminiTTSService(
            project_id="p-share",
            voice_id="Puck",
            bidi_pool=BidiTTSWarmPool(project_id="p-share", token_provider=_FakeTokenProvider(), connect_fn=bad_stream_connect),
        )
        with patch.object(agent, "publish_cost", AsyncMock()), \
             patch.object(agent.CustomVertexGeminiTTSService, "run_tts") as super_run:
            a_frames = [f async for f in svc_a.run_tts("Bad turn test reply", "ctx-a")]
            super_run.assert_not_called()
        self.assertFalse(svc_a._bidi_disabled)
        self.assertIsInstance(a_frames[0], ErrorFrame)

        svc_b = agent.VertexBidiGeminiTTSService(
            project_id="p-share",
            voice_id="Puck",
            bidi_pool=BidiTTSWarmPool(project_id="p-share", token_provider=_FakeTokenProvider(), connect_fn=ok_stream_connect),
        )
        with patch.object(agent, "publish_cost", AsyncMock()):
            _ = [f async for f in svc_b.run_tts("Healthy turn reply", "ctx-b")]
        self.assertGreaterEqual(dials_b["n"], 1)
        self.assertFalse(svc_b._bidi_disabled)
        await svc_a._bidi_pool.close_all()
        await svc_b._bidi_pool.close_all()

        # 2. Transient timeout leaves Bidi enabled so next healthy turn recovers (no silent AI Studio fallback).
        async def timeout_connect(url, **kwargs):
            raise asyncio.TimeoutError("brownout")

        svc_cb = agent.VertexBidiGeminiTTSService(
            project_id="p-cb",
            voice_id="Puck",
            bidi_pool=BidiTTSWarmPool(project_id="p-cb", token_provider=_FakeTokenProvider(), connect_fn=timeout_connect),
        )
        with patch.object(agent, "publish_cost", AsyncMock()), \
             patch.object(agent.CustomVertexGeminiTTSService, "run_tts") as super_run:
            f1 = [f async for f in svc_cb.run_tts("First brownout line", "ctx-1")]
            super_run.assert_not_called()
            self.assertIsInstance(f1[0], ErrorFrame)
            self.assertFalse(svc_cb._bidi_disabled)
            svc_cb._bidi_pool._connect_fn = ok_stream_connect
            f_ok = [f async for f in svc_cb.run_tts("Recovery line ok", "ctx-ok")]
            self.assertTrue(any(not isinstance(f, ErrorFrame) for f in f_ok))
            await svc_cb._bidi_pool.close_all()

        # 3. _mark_fatal drains queued warm sockets; closed pool does not trigger SSE fallback.
        warmed_ws = []

        async def track_connect(url, **kwargs):
            ws = _FakeWebSocket([])
            warmed_ws.append(ws)
            return ws

        pool_q = BidiTTSWarmPool(project_id="p-q", target_pool_size=2, token_provider=_FakeTokenProvider(), connect_fn=track_connect)
        pool_q.schedule_warm("global", "Puck", "gemini-3.8-flash-lite-tts", max_output_tokens=500)
        await asyncio.sleep(0.05)
        self.assertEqual(len(warmed_ws), 2)
        pool_q.mark_fatal("global", "Puck", "gemini-3.8-flash-lite-tts", "403 denied", global_scope=False, max_output_tokens=500)
        await asyncio.sleep(0.02)
        self.assertEqual(len(pool_q._pools), 0)
        self.assertTrue(all(w.closed for w in warmed_ws))

        # 3b. Closed pool during acquire returns cleanly without calling super().run_tts or yielding ErrorFrame.
        async def _collect(agen):
            return [f async for f in agen]

        acq_started = asyncio.Event()
        release_acq = asyncio.Event()

        async def slow_connect(url, **kwargs):
            acq_started.set()
            await release_acq.wait()
            return _FakeWebSocket([])

        pool_c = BidiTTSWarmPool(project_id="p-close", token_provider=_FakeTokenProvider(), connect_fn=slow_connect)
        svc_c = agent.VertexBidiGeminiTTSService(project_id="p-close", voice_id="Puck", bidi_pool=pool_c)
        with patch.object(agent.CustomVertexGeminiTTSService, "run_tts") as super_run:
            t = asyncio.create_task(_collect(svc_c.run_tts("Shutdown during acquire", "ctx-c")))
            await acq_started.wait()
            pool_c._closed = True
            release_acq.set()
            closed_frames = await t
            super_run.assert_not_called()
        self.assertEqual(closed_frames, [])
        await pool_c.close_all()

        # 3c. Out-of-band barge-in (ConnectionClosedOK) during Group 1 must not dial Group 2.
        group_dials = {"n": 0}
        svc_bi_ref = []

        async def barge_connect(url, **kwargs):
            group_dials["n"] += 1
            if group_dials["n"] == 1:
                class _BargeWS(_FakeWebSocket):
                    async def recv(self):
                        import websockets.exceptions
                        from websockets.frames import Close
                        if not self._setup_sent:
                            return await super().recv()
                        if svc_bi_ref:
                            svc_bi_ref[0]._active_bidi_ws = None
                        raise websockets.exceptions.ConnectionClosedOK(Close(1000, "barge"), None)
                return _BargeWS([])
            return _FakeWebSocket([])

        svc_bi = agent.VertexBidiGeminiTTSService(
            project_id="p-bi",
            voice_id="Puck",
            bidi_pool=BidiTTSWarmPool(project_id="p-bi", token_provider=_FakeTokenProvider(), connect_fn=barge_connect),
        )
        svc_bi._use_speech_style = True
        svc_bi_ref.append(svc_bi)
        with patch.object(agent, "publish_cost", AsyncMock()):
            _ = [f async for f in svc_bi.run_tts("[[calm]] First part here. [[excited]] Second part here.", "ctx-bi")]
        self.assertEqual(group_dials["n"], 1)
        await svc_bi._bidi_pool.close_all()

        # 4. Greeting cache excludes digits & hashes text; strict_short_cap skips digits; CJK uncapped; commas & pauses.
        self.assertFalse(is_cacheable_short_greeting("OTP 482913"))
        self.assertFalse(is_cacheable_short_greeting("+919876543210"))
        cache = GreetingBackchannelCache(max_entries=8)
        self.assertTrue(cache.put("m", "Puck", "SecretGreeting", "warm", _pcm_tone(1000, 0.25)))
        for k in cache._store:
            self.assertNotIn("secretgreeting", str(k).lower())
            self.assertNotIn("warm", str(k).lower())
        self.assertEqual(bidi_max_output_tokens_bucket("+919876543210", strict_short_cap=True), BIDI_NORMAL_MAX_OUTPUT_TOKENS)
        jp_long = "あ" * 192
        self.assertIsNone(bidi_max_output_tokens_bucket(jp_long))
        _, cleaned_style = prepare_short_tts_input("Hello...", "calm, slow, unhurried, conversational")
        self.assertEqual(cleaned_style, "calm, conversational")
        guard = TTSAudioRunawayGuard(text="This is a multi word reply with a pause", sample_rate=24000)
        guard.feed(_pcm_tone(1500, 0.5))
        guard.feed(_pcm_zeros(1.6))
        self.assertFalse(guard.should_abort)
        guard.feed(_pcm_tone(1500, 0.4))
        self.assertFalse(guard.should_abort)

    async def test_single_pass_decisions_combines_addressed_and_emotion(self):
        from types import SimpleNamespace
        from pipecat.classifiers.base_classifier import ChoiceResult
        from pipecat.frames.frames import VADUserStartedSpeakingFrame

        # 1. Delegated AudioEmotionObserver creates NO classifier of its own, keeps recording enabled.
        with patch.object(emotion_perception, "GoogleDecisionsClassifier") as clf_cls:
            obs = emotion_perception.AudioEmotionObserver(
                enabled=True,
                delegate_to_background_gate=True,
                api_key="fake-key",
                session_id="sess-1p",
                cost_meter=cascade_pricing.CascadeCostLedger("sess-1p"),
            )
            clf_cls.assert_not_called()
        self.assertIsNone(obs._classifier)
        self.assertFalse(obs.is_usable)
        self.assertTrue(obs._record_utterance_audio)

        # 2. Evaluator with include_emotion=True sends 1 single ask() call with both questions.
        ask_calls = []
        usage_box = SimpleNamespace(input_tokens=0, output_tokens=0)

        class _FakeClassifier:
            model = "gemini-decision-2"
            client = SimpleNamespace(usage=usage_box)

            async def ask(self, *, state, questions, inputs=()):
                ask_calls.append((list(questions.keys()), len(inputs)))
                usage_box.input_tokens += 240
                return {
                    "addressed": ChoiceResult(choice="assistant", confidence=0.95, probabilities={"assistant": 0.95, "side_talk": 0.05}),
                    "emotion": ChoiceResult(choice="calm", confidence=0.82, probabilities={"calm": 0.82, "frustrated": 0.18}),
                }

        ev = background_speech_gate.BackgroundSpeechEvaluator(
            enabled=True,
            classifier=_FakeClassifier(),
            include_emotion=True,
        )
        pcm_16k = _pcm_tone(1500, 0.5, sample_rate=16000)
        dec = await ev.evaluate(transcript="Check my balance", audio_pcm=pcm_16k, sample_rate=16000)
        self.assertEqual(ask_calls, [(["addressed", "emotion"], 1)])
        self.assertTrue(dec.should_respond)
        self.assertIsNotNone(dec.emotion_result)
        self.assertEqual(dec.emotion_result.choice, "calm")
        dec_tagged = dec.with_utterance_ids(7)
        self.assertIs(dec_tagged.emotion_result, dec.emotion_result)

        # 3. CascadeBackgroundSpeechGate emits user_emotion on respond (combined_pass=True) and suppresses on ignore.
        pushed = []

        async def capture_push(frame, *a, **kw):
            pushed.append(frame)

        obs.push_frame = capture_push
        gate = background_speech_gate.CascadeBackgroundSpeechGate(ev, emotion_observer=obs)
        gate.push_frame = AsyncMock()
        await gate._emit_decision(dec_tagged)
        self.assertEqual(len(pushed), 1)
        data = pushed[0].message["data"]
        self.assertEqual(data["type"], "user_emotion")
        self.assertEqual(data["utterance_id"], 7)
        self.assertEqual(data["emotion"], "calm")
        self.assertTrue(data["combined_pass"])
        self.assertEqual(data["model"], "gemini-decision-2")
        self.assertEqual(len(obs._cost_meter.records), 1)

        pushed.clear()
        ignored = background_speech_gate.BackgroundSpeechDecision(
            should_respond=False,
            addressed_probability=0.1,
            background_probability=0.9,
            latency_ms=40,
            reason="side_talk",
            emotion_result=dec.emotion_result,
        )
        await gate._emit_decision(ignored)
        self.assertEqual(pushed, [])

        # 4. LiveBackgroundSpeechGate queues emotion before flushing VAD start, flushed with next utterance_id.
        obs2 = emotion_perception.AudioEmotionObserver(enabled=True, delegate_to_background_gate=True)
        pushed2 = []

        async def cap2(frame, *a, **kw):
            pushed2.append(frame)

        obs2.push_frame = cap2
        live_gate = background_speech_gate.LiveBackgroundSpeechGate(ev, emotion_observer=obs2)
        live_gate._held_start_frame = VADUserStartedSpeakingFrame()
        await live_gate._forward_combined_emotion(dec)
        self.assertEqual(len(pushed2), 0)
        obs2._begin_utterance()
        await asyncio.sleep(0.02)
        self.assertEqual(len(pushed2), 1)
        self.assertEqual(pushed2[0].message["data"]["utterance_id"], 1)
        self.assertTrue(pushed2[0].message["data"]["combined_pass"])


if __name__ == "__main__":
    unittest.main()

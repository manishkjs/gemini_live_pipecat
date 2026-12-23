"""Unit tests for RealtimeHarness-derived Gemini Live reliability guards."""

from __future__ import annotations

import asyncio
import datetime
import os
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loguru import logger
from pipecat.frames.frames import (
    FunctionCallCancelFrame,
    InputAudioRawFrame,
)
from pipecat.services.llm_service import FunctionCallParams

import agent_live
import live_call_guards
import log_privacy
import server


class _FakeBaseLiveService:
  """Minimal async base emulating Pipecat's GeminiLiveLLMService hooks."""

  def __init__(self) -> None:
    self._disconnecting = False
    self._session = None
    self._ready_for_realtime_input = False
    self._session_resumption_handle = None
    self._completed_tool_calls: set[str] = set()
    self._tool_call_id_to_name: dict[str, str] = {}
    self._bot_is_responding = False
    self._consecutive_failures = 0
    self._user_transcription_buffer = ""
    self._transcription_timeout_task = None
    self._vad_disabled = False
    self._audio_input_paused = False
    self._is_gemini_3 = False
    self._functions: dict[str, SimpleNamespace] = {}
    self.connect_calls: list[str | None] = []
    self.disconnect_calls = 0
    self.tool_results_sent: list[tuple[str, str, dict, bool, bool]] = []
    self.pushed_user_transcriptions: list[str] = []
    self.interruption_broadcasts = 0
    self.frames: list[object] = []
    self.audio_forwarded: list[bytes] = []
    self.fail_handle_error_return = True

  async def push_frame(self, frame, direction=None):
    self.frames.append(frame)

  async def process_frame(self, frame, direction=None):
    pass

  async def _connect(self, session_resumption_handle=None):
    self.connect_calls.append(session_resumption_handle)

  async def _disconnect(self):
    self.disconnect_calls += 1
    self._disconnecting = True
    self._session = None
    self._completed_tool_calls = set()
    self._tool_call_id_to_name = {}
    self._ready_for_realtime_input = False
    self._disconnecting = False

  async def _reconnect(self):
    await self._disconnect()
    await self._connect(session_resumption_handle=self._session_resumption_handle)

  async def _handle_session_ready(self, session):
    self._session = session
    self._ready_for_realtime_input = True

  async def _handle_connection_error(self, error):
    self._consecutive_failures += 1
    return self.fail_handle_error_return

  async def _handle_server_message(self, message):
    pass

  async def _handle_msg_turn_complete(self, message):
    self._bot_is_responding = False

  async def _handle_msg_usage_metadata(self, message):
    pass

  async def _handle_msg_tool_call(self, message):
    if hasattr(message.tool_call, "function_calls"):
      for fc in message.tool_call.function_calls:
        self._tool_call_id_to_name[fc.id] = fc.name

  async def _tool_result(
      self,
      tool_call_id: str,
      tool_name: str,
      tool_result_message: dict,
      *,
      is_final: bool = True,
      spoken: bool = True,
  ):
    self.tool_results_sent.append(
        (tool_call_id, tool_name, dict(tool_result_message), is_final, spoken)
    )

  async def _push_user_transcription(self, sentence: str, result=None):
    self.pushed_user_transcriptions.append(sentence)

  async def broadcast_interruption(self, *args, **kwargs):
    self.interruption_broadcasts += 1

  async def _handle_interruption(self):
    self._bot_is_responding = False

  async def _send_user_audio(self, frame):
    self.audio_forwarded.append(frame.audio)

  def register_function(
      self,
      function_name,
      handler,
      *,
      cancel_on_interruption=None,
      timeout_secs=None,
      cancellable_by_llm=None,
  ):
    self._functions[function_name] = SimpleNamespace(
        handler=handler,
        cancel_on_interruption=cancel_on_interruption,
        timeout_secs=timeout_secs,
        cancellable_by_llm=cancellable_by_llm,
    )


class _HarnessLiveService(
    agent_live.GeminiSessionLoggerMixin, _FakeBaseLiveService
):
  """Combines the real GeminiSessionLoggerMixin with the lightweight base."""

  def __init__(self) -> None:
    _FakeBaseLiveService.__init__(self)


class TestHeldAudioAndParsers(unittest.TestCase):

  def test_held_audio_sample_aligned_fifo_trim_and_piece_drain(self):
    held = live_call_guards.HeldAudio(max_secs=1.0)
    # 16kHz mono PCM16 = 32,000 bytes/sec. Push 1.5s across 3 chunks + odd byte.
    chunk_a = b"\x01\x02" * 8000  # 0.5s
    chunk_b = b"\x03\x04" * 8000  # 0.5s
    chunk_c = b"\x05\x06" * 8000 + b"\xff"  # 0.5s + stray trailing odd byte
    held.put(chunk_a, 16000, 1)
    held.put(chunk_b, 16000, 1)
    held.put(chunk_c, 16000, 1)

    pieces, lost_ms = held.drain_pieces(piece_secs=0.5)
    self.assertEqual(len(pieces), 2)
    self.assertEqual(pieces[0], (chunk_b, 16000))
    self.assertEqual(pieces[1], (chunk_c[:-1], 16000))
    self.assertEqual(lost_ms, 500)
    self.assertFalse(held)

  def test_held_audio_resets_on_sample_rate_change(self):
    held = live_call_guards.HeldAudio(max_secs=5.0)
    # 1.0s at 8kHz mono PCM16 = 16,000 bytes -> switching to 16kHz drops 1000ms.
    held.put(b"\x01\x02" * 8000, 8000, 1)
    held.put(b"\x09\x0a" * 800, 16000, 1)
    pieces, lost_ms = held.drain_pieces(piece_secs=1.0)
    self.assertEqual(pieces, [(b"\x09\x0a" * 800, 16000)])
    self.assertEqual(lost_ms, 1000)

  def test_parse_go_away_seconds_variants_and_negatives(self):
    self.assertEqual(
        live_call_guards.parse_go_away_seconds(datetime.timedelta(seconds=9.5)),
        9.5,
    )
    self.assertEqual(live_call_guards.parse_go_away_seconds("12.5s"), 12.5)
    self.assertEqual(live_call_guards.parse_go_away_seconds("750ms"), 0.75)
    self.assertEqual(live_call_guards.parse_go_away_seconds(4), 4.0)
    self.assertEqual(
        live_call_guards.parse_go_away_seconds(
            SimpleNamespace(seconds=3, nanos=250_000_000)
        ),
        3.25,
    )
    self.assertEqual(live_call_guards.parse_go_away_seconds(-5.0), 0.0)
    self.assertEqual(
        live_call_guards.parse_go_away_seconds(True, default_secs=6.0), 6.0
    )
    self.assertEqual(
        live_call_guards.parse_go_away_seconds(float("nan"), default_secs=6.0),
        6.0,
    )
    self.assertEqual(
        live_call_guards.parse_go_away_seconds("garbage", default_secs=6.0),
        6.0,
    )

  def test_idle_nudge_prompts_and_env_resolvers(self):
    self.assertIsNone(live_call_guards.idle_nudge_prompt(1, 0))
    self.assertIn("disconnecting", live_call_guards.idle_nudge_prompt(1, 1))
    self.assertIsNone(live_call_guards.idle_nudge_prompt(2, 1))
    self.assertIn("hear you", live_call_guards.idle_nudge_prompt(1, 2))
    self.assertIn("disconnecting", live_call_guards.idle_nudge_prompt(2, 2))
    self.assertIsNone(live_call_guards.idle_nudge_prompt(3, 2))
    self.assertIn("still here", live_call_guards.idle_nudge_prompt(2, 3))
    self.assertIn("disconnecting", live_call_guards.idle_nudge_prompt(3, 3))
    self.assertIsNone(live_call_guards.idle_nudge_prompt(4, 3))

    with mock.patch.dict(os.environ, {"LIVE_IDLE_MAX_NUDGES": "1"}):
      self.assertEqual(live_call_guards.resolve_live_idle_max_nudges(), 1)
    with mock.patch.dict(os.environ, {"WEB_MAX_CALL_SECS": "off"}):
      self.assertEqual(live_call_guards.resolve_web_max_call_secs(), 0.0)
    with mock.patch.dict(os.environ, {"LIVE_TOOL_TIMEOUT_SECS": "0"}):
      self.assertIsNone(live_call_guards.resolve_live_tool_timeout_secs())


class TestLiveReconnectAndResumption(unittest.IsolatedAsyncioTestCase):

  async def test_reconnect_preserves_completed_tools_but_teardown_wipes_them(self):
    svc = _HarnessLiveService()
    svc._completed_tool_calls = {"tc-1", "tc-2"}
    svc._tool_call_id_to_name = {"tc-1": "lookup", "tc-2": "book"}
    svc._session_resumption_handle = "resume-tok-1"

    await svc._reconnect()

    self.assertEqual(svc._completed_tool_calls, {"tc-1", "tc-2"})
    self.assertEqual(
        svc._tool_call_id_to_name, {"tc-1": "lookup", "tc-2": "book"}
    )
    self.assertEqual(svc.connect_calls, ["resume-tok-1"])

    # Full teardown (_disconnect outside _reconnect) must wipe everything.
    await svc._disconnect()
    self.assertEqual(svc._completed_tool_calls, set())
    self.assertEqual(svc._tool_call_id_to_name, {})

  async def test_concurrent_reconnect_is_single_flight(self):
    svc = _HarnessLiveService()
    gate = asyncio.Event()
    orig_disconnect = svc._disconnect

    async def slow_disconnect():
      await orig_disconnect()
      await gate.wait()

    svc._disconnect = slow_disconnect
    t1 = asyncio.create_task(svc._reconnect())
    await asyncio.sleep(0)
    t2 = asyncio.create_task(svc._reconnect())
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(t1, t2)
    self.assertEqual(svc.disconnect_calls, 1)
    self.assertEqual(len(svc.connect_calls), 1)

  async def test_stale_resumption_handle_clears_once_without_burning_failure_budget(
      self,
  ):
    svc = _HarnessLiveService()
    svc._has_connected_once = True
    svc._replicated_voice_key = "fake-voice-key"
    svc._session_resumption_handle = "expired-handle"
    await svc._connect(session_resumption_handle="expired-handle")

    # First pre-ready failure clears stale handle, preserves cloned voice, and
    # retries without consuming MAX_CONSECUTIVE_FAILURES.
    should_retry = await svc._handle_connection_error(
        RuntimeError("1008 session resumption token expired")
    )
    self.assertTrue(should_retry)
    self.assertIsNone(svc._session_resumption_handle)
    self.assertEqual(svc._replicated_voice_key, "fake-voice-key")
    self.assertEqual(svc._consecutive_failures, 0)

    # Second pre-ready failure (now with handle None) hits normal failure budget.
    await svc._connect(session_resumption_handle=None)
    svc.fail_handle_error_return = False
    should_retry_2 = await svc._handle_connection_error(
        RuntimeError("transient error")
    )
    self.assertFalse(should_retry_2)
    self.assertEqual(svc._consecutive_failures, 1)

    # Transient TCP/DNS blip preserves the resumption handle on attempt #1.
    svc_blip = _HarnessLiveService()
    svc_blip._has_connected_once = True
    svc_blip._session_resumption_handle = "live-handle"
    await svc_blip._connect(session_resumption_handle="live-handle")
    should_retry_blip = await svc_blip._handle_connection_error(
        ConnectionResetError("TCP reset / DNS blip")
    )
    self.assertTrue(should_retry_blip)
    self.assertEqual(svc_blip._session_resumption_handle, "live-handle")
    self.assertEqual(svc_blip._consecutive_failures, 1)

    # Second consecutive setup failure on the same handle falls back to fresh.
    await svc_blip._connect(session_resumption_handle="live-handle")
    should_retry_blip_2 = await svc_blip._handle_connection_error(
        ConnectionResetError("TCP reset / DNS blip")
    )
    self.assertTrue(should_retry_blip_2)
    self.assertIsNone(svc_blip._session_resumption_handle)

  async def test_post_ready_error_preserves_valid_resumption_handle(self):
    svc = _HarnessLiveService()
    svc._session_resumption_handle = "good-handle"
    await svc._connect(session_resumption_handle="good-handle")
    await svc._handle_session_ready(SimpleNamespace(id="sess-1"))

    should_retry = await svc._handle_connection_error(
        RuntimeError("network reset mid-call")
    )
    self.assertTrue(should_retry)
    self.assertEqual(svc._session_resumption_handle, "good-handle")

  async def test_vertex_connect_refreshes_adc_and_rebuilds_client(self):
    svc = agent_live.CustomGeminiLiveVertexLLMService.__new__(
        agent_live.CustomGeminiLiveVertexLLMService
    )
    svc._uses_adc = True
    svc._credentials = SimpleNamespace(token="old-tok", valid=False)
    svc.create_client = mock.MagicMock()

    refreshed = SimpleNamespace(token="new-tok", valid=True)
    with (
        mock.patch("runtime_compat._ensure_valid_adc", return_value=refreshed),
        mock.patch.object(
            agent_live.GeminiSessionLoggerMixin,
            "_connect",
            new=mock.AsyncMock(return_value=None),
        ) as mock_super_connect,
    ):
      await svc._connect(session_resumption_handle="h1")

    self.assertIs(svc._credentials, refreshed)
    svc.create_client.assert_called_once()
    mock_super_connect.assert_awaited_once_with(session_resumption_handle="h1")

  async def test_vertex_connect_skips_adc_refresh_for_explicit_credentials(self):
    svc = agent_live.CustomGeminiLiveVertexLLMService.__new__(
        agent_live.CustomGeminiLiveVertexLLMService
    )
    svc._uses_adc = False
    svc._credentials = SimpleNamespace(token="explicit-tok", valid=True)
    svc.create_client = mock.MagicMock()

    with (
        mock.patch("runtime_compat._ensure_valid_adc") as mock_adc,
        mock.patch.object(
            agent_live.GeminiSessionLoggerMixin,
            "_connect",
            new=mock.AsyncMock(return_value=None),
        ),
    ):
      await svc._connect()

    mock_adc.assert_not_called()
    svc.create_client.assert_not_called()


class TestGoAwayAndHeldAudio(unittest.IsolatedAsyncioTestCase):

  async def test_go_away_waits_for_turn_boundary_and_does_not_self_cancel(self):
    svc = _HarnessLiveService()
    session = SimpleNamespace(id="live-sess-1")
    await svc._handle_session_ready(session)
    svc._bot_is_responding = True
    svc._session_resumption_handle = "resume-goaway"

    reconnected = asyncio.Event()
    orig_reconnect = svc._reconnect

    async def tracked_reconnect():
      await orig_reconnect()
      reconnected.set()

    svc._reconnect = tracked_reconnect

    go_away_msg = SimpleNamespace(
        go_away=SimpleNamespace(time_left=datetime.timedelta(seconds=2.5))
    )
    await svc._handle_server_message(go_away_msg)
    # Duplicate goAway while task active must not spawn a second task.
    first_task = svc._go_away_task
    await svc._handle_server_message(go_away_msg)
    self.assertIs(svc._go_away_task, first_task)

    await asyncio.sleep(0.05)
    self.assertFalse(reconnected.is_set())

    # End the active turn: proactive reconnect should fire cleanly.
    svc._bot_is_responding = False
    await asyncio.wait_for(reconnected.wait(), timeout=1.0)
    self.assertEqual(svc.connect_calls, ["resume-goaway"])
    await asyncio.sleep(0)
    self.assertIsNone(svc._go_away_task)

  async def test_go_away_enforces_hard_deadline_when_turn_never_clears(self):
    svc = _HarnessLiveService()
    await svc._handle_session_ready(SimpleNamespace(id="sess-stuck"))
    svc._bot_is_responding = True

    reconnected = asyncio.Event()
    orig_reconnect = svc._reconnect

    async def tracked_reconnect():
      await orig_reconnect()
      reconnected.set()

    svc._reconnect = tracked_reconnect

    # time_left=1.6s -> wait_budget = 0.1s; must fire even while busy.
    await svc._handle_server_message(
        SimpleNamespace(go_away=SimpleNamespace(time_left="1.6s"))
    )
    await asyncio.wait_for(reconnected.wait(), timeout=1.0)
    self.assertEqual(svc.disconnect_calls, 1)

  async def test_server_vad_holds_audio_during_reconnect_and_flushes_on_ready(
      self,
  ):
    svc = _HarnessLiveService()
    await svc._handle_session_ready(SimpleNamespace(id="s1"))
    # Simulate reconnect in flight (session dropped, awaiting new session).
    svc._session = None
    svc._ready_for_realtime_input = False
    svc._awaiting_session_ready = True

    pcm1 = b"\x11\x22" * 160
    pcm2 = b"\x33\x44" * 160
    await svc._send_user_audio(
        InputAudioRawFrame(audio=pcm1, sample_rate=16000, num_channels=1)
    )
    await svc._send_user_audio(
        InputAudioRawFrame(audio=pcm2, sample_rate=16000, num_channels=1)
    )
    self.assertEqual(svc.audio_forwarded, [])

    sent_blobs = []
    new_session = SimpleNamespace(
        id="s2",
        send_realtime_input=mock.AsyncMock(
            side_effect=lambda **kw: sent_blobs.append(kw["audio"].data)
        ),
    )
    await svc._handle_session_ready(new_session)
    self.assertEqual(b"".join(sent_blobs), pcm1 + pcm2)

  async def test_local_silero_vad_and_greeting_gate_never_buffer_held_audio(
      self,
  ):
    svc = _HarnessLiveService()
    await svc._handle_session_ready(SimpleNamespace(id="s1"))
    svc._session = None
    svc._ready_for_realtime_input = False
    svc._awaiting_session_ready = True
    svc._vad_disabled = True  # Local Silero VAD mode

    await svc._send_user_audio(
        InputAudioRawFrame(audio=b"\x11\x22" * 160, sample_rate=16000, num_channels=1)
    )
    self.assertIsNone(getattr(svc, "_held_audio", None))

    # Server-VAD with greeting mic gate active must also not buffer.
    svc._vad_disabled = False
    svc.start_trigger = SimpleNamespace(_mic_gated=True)
    await svc._send_user_audio(
        InputAudioRawFrame(audio=b"\x11\x22" * 160, sample_rate=16000, num_channels=1)
    )
    self.assertIsNone(getattr(svc, "_held_audio", None))

  async def test_inject_directive_queues_during_reconnect_and_flushes_fifo(self):
    svc = _HarnessLiveService()
    svc._session = None
    svc._awaiting_session_ready = True

    # Quiet directives queue (capped at 16); speak_now=True still fails fast.
    self.assertFalse(await svc.inject_directive("speak!", speak_now=True))
    self.assertEqual(svc._last_directive_status, "failed")

    for idx in range(18):
      self.assertFalse(
          await svc.inject_directive(
              f"card-{idx}", tag=f"T{idx}", speak_now=False
          )
      )
      self.assertEqual(svc._last_directive_status, "pending")

    self.assertEqual(len(svc._pending_directives), 16)
    self.assertEqual(svc._pending_directives[0][0], "card-2")

    delivered = []
    ready_session = SimpleNamespace(
        id="s-ready",
        send_client_content=mock.AsyncMock(
            side_effect=lambda turns, turn_complete: delivered.append(
                turns[0].parts[0].text
            )
        ),
    )
    await svc._handle_session_ready(ready_session)
    self.assertEqual(delivered, [f"card-{i}" for i in range(2, 18)])
    self.assertEqual(svc._pending_directives, [])


class TestToolTimeoutsParallelGuardsAndTranscripts(
    unittest.IsolatedAsyncioTestCase
):

  async def test_tool_timeout_emits_real_function_response_and_ignores_late_write(
      self,
  ):
    svc = _HarnessLiveService()
    late_write_attempted = asyncio.Event()

    async def hung_tool(params: FunctionCallParams):
      try:
        await asyncio.sleep(5.0)
      except asyncio.CancelledError:
        await params.result_callback({"late": True})
        late_write_attempted.set()
        raise

    hung_tool._pipecat_cancel_on_interruption = False
    svc.register_function("slow_lookup", hung_tool, timeout_secs=0.05)
    reg = svc._functions["slow_lookup"]
    # Pipecat base must NOT receive timeout_secs (no silent FunctionCallCancelFrame).
    self.assertIsNone(reg.timeout_secs)
    self.assertFalse(getattr(reg.handler, "_pipecat_cancel_on_interruption"))

    results = []

    async def cb(result, *, properties=None):
      results.append(result)

    params = FunctionCallParams(
        function_name="slow_lookup",
        tool_call_id="tc-slow",
        arguments={},
        llm=svc,
        pipeline_worker=None,
        context=None,
        result_callback=cb,
    )
    await reg.handler(params)
    await asyncio.wait_for(late_write_attempted.wait(), timeout=0.5)

    self.assertEqual(len(results), 1)
    self.assertEqual(results[0]["error"], "timeout")
    self.assertEqual(results[0]["tool"], "slow_lookup")

  async def test_uncooperative_tool_swallowing_cancel_still_unblocks_within_grace(
      self,
  ):
    release = asyncio.Event()

    async def stubborn_tool(params: FunctionCallParams):
      try:
        await asyncio.sleep(5.0)
      except asyncio.CancelledError:
        await release.wait()

    wrapped = live_call_guards.wrap_live_tool_handler(
        stubborn_tool, tool_name="stubborn", timeout_secs=0.05
    )
    results = []

    async def cb(result):
      results.append(result)

    params = SimpleNamespace(
        function_name="stubborn",
        tool_call_id="tc-stubborn",
        result_callback=cb,
    )
    try:
      await asyncio.wait_for(wrapped(params), timeout=0.5)
      self.assertEqual(len(results), 1)
      self.assertEqual(results[0]["error"], "timeout")
    finally:
      release.set()

  async def test_parallel_tool_calls_attach_still_coming_only_while_siblings_open(
      self,
  ):
    svc = _HarnessLiveService()
    svc._session = SimpleNamespace(id="live-s1")
    msg = SimpleNamespace(
        tool_call=SimpleNamespace(
            function_calls=[
                SimpleNamespace(id="tc-a", name="get_weather", args={}),
                SimpleNamespace(id="tc-b", name="get_flight", args={}),
            ]
        )
    )
    await svc._handle_msg_tool_call(msg)

    orig_payload = {"temp": 28}
    await svc._tool_result("tc-a", "get_weather", orig_payload)
    # Caller's original dict must not be mutated.
    self.assertNotIn("parallel_tools_note", orig_payload)
    first_sent = svc.tool_results_sent[0][2]
    self.assertEqual(first_sent["parallel_tools_pending"], ["get_flight"])
    self.assertIn("parallel_tools_note", first_sent)

    # Mark tc-a completed as Pipecat does, then send tc-b.
    svc._completed_tool_calls.add("tc-a")
    await svc._tool_result("tc-b", "get_flight", {"flight": "6E-123"})
    second_sent = svc.tool_results_sent[1][2]
    self.assertNotIn("parallel_tools_note", second_sent)

    # Cycle-2 negative test: cancelled tool in Turn 1 must not taint Turn 2.
    await svc._handle_msg_tool_call(
        SimpleNamespace(
            tool_call=SimpleNamespace(
                function_calls=[SimpleNamespace(id="tc-dead", name="bad_tool", args={})]
            )
        )
    )
    await svc.process_frame(
        FunctionCallCancelFrame(function_name="bad_tool", tool_call_id="tc-dead"),
        direction=None,
    )
    await svc._handle_msg_tool_call(
        SimpleNamespace(
            tool_call=SimpleNamespace(
                function_calls=[SimpleNamespace(id="tc-solo", name="good_tool", args={})]
            )
        )
    )
    await svc._tool_result("tc-solo", "good_tool", {"ok": True})
    solo_sent = svc.tool_results_sent[2][2]
    self.assertNotIn("parallel_tools_note", solo_sent)

  async def test_thinker_talker_tool_result_attaches_still_coming_and_strips_scheduling(
      self,
  ):
    svc = agent_live.CustomGeminiLiveLLMService.__new__(
        agent_live.CustomGeminiLiveLLMService
    )
    svc._disconnecting = False
    svc._settings = SimpleNamespace(
        model="models/gemini-4-live", thinking={"thinking_level": "medium"}
    )
    svc._in_flight_tool_calls = {"tc-1": "first", "tc-2": "second"}
    svc._completed_tool_calls = set()
    captured = []
    svc._session = SimpleNamespace(
        send_tool_response=mock.AsyncMock(
            side_effect=lambda function_responses: captured.append(function_responses)
        )
    )
    await svc._tool_result(
        "tc-1", "first", {"ok": True, "scheduling": "WHEN_IDLE"}
    )
    self.assertEqual(len(captured), 1)
    resp = captured[0].response
    self.assertNotIn("scheduling", resp)
    self.assertEqual(resp["parallel_tools_pending"], ["second"])

  async def test_flush_user_transcription_on_interruption_and_turn_complete(self):
    svc = _HarnessLiveService()
    svc._user_transcription_buffer = "haan theek hai"
    svc._bot_turn_text_buffer = "Okay, confirmed."

    await svc._handle_msg_turn_complete(SimpleNamespace())
    self.assertEqual(svc.pushed_user_transcriptions, ["haan theek hai"])
    self.assertEqual(
        [t["role"] for t in svc._dialogue_history], ["User", "Assistant"]
    )

    # Non-suppressed barge-in flushes buffered text before broadcast.
    svc._user_transcription_buffer = "wait stop"
    await svc.broadcast_interruption()
    self.assertEqual(
        svc.pushed_user_transcriptions, ["haan theek hai", "wait stop"]
    )
    self.assertEqual(svc.interruption_broadcasts, 1)

    # Suppressed delayed interruption must NOT flush Turn 2's in-flight text.
    svc._user_transcription_buffer = "my next question"
    svc._suppress_delayed_server_interrupted = True
    await svc.broadcast_interruption()
    self.assertEqual(svc._user_transcription_buffer, "my next question")

  async def test_inject_transcription_logs_redacts_verbatim_transcript_from_info(
      self,
  ):
    svc = _HarnessLiveService()
    svc._session = SimpleNamespace(send_client_content=mock.AsyncMock())
    svc._dialogue_history = [
        {"role": "User", "text": "My PAN number is ABCDE1234F", "timestamp": 1.0},
        {"role": "Assistant", "text": "Noted your PAN.", "timestamp": 2.0},
    ]

    info_records: list[str] = []
    private_debug_records: list[str] = []
    sink_info = logger.add(
        lambda msg: info_records.append(str(msg)),
        level="INFO",
        filter=lambda r: not r["extra"].get("private"),
    )
    sink_priv = logger.add(
        lambda msg: private_debug_records.append(str(msg)),
        level="DEBUG",
        filter=lambda r: bool(r["extra"].get("private")),
    )
    try:
      await svc._inject_transcription_logs()
    finally:
      logger.remove(sink_info)
      logger.remove(sink_priv)

    joined_info = "\n".join(info_records)
    self.assertIn("Session turns: 2", joined_info)
    self.assertNotIn("ABCDE1234F", joined_info)
    self.assertIn("ABCDE1234F", "\n".join(private_debug_records))
    with mock.patch.dict(
        os.environ,
        {"K_SERVICE": "v2v-demo", "LOG_CONVERSATION_CONTENT": "0"},
        clear=False,
    ):
      self.assertFalse(
          log_privacy.allow_in_process_log({"extra": {"private": True}})
      )
      self.assertTrue(
          log_privacy.allow_in_process_log({"extra": {"private": False}})
      )

  async def test_usage_metadata_emits_tool_use_prompt_details(self):
    svc = _HarnessLiveService()
    msg = SimpleNamespace(
        usage_metadata=SimpleNamespace(
            prompt_token_count=100,
            response_token_count=50,
            total_token_count=200,
            tool_use_prompt_token_count=50,
            prompt_tokens_details=[SimpleNamespace(modality="TEXT", token_count=100)],
            tool_use_prompt_tokens_details=[
                SimpleNamespace(modality="TEXT", token_count=50)
            ],
            response_tokens_details=[
                SimpleNamespace(modality="AUDIO", token_count=50)
            ],
            cache_tokens_details=[],
            cached_content_token_count=0,
            thoughts_token_count=0,
        )
    )
    await svc._handle_msg_usage_metadata(msg)
    self.assertEqual(svc._last_turn_usage["tool_use_prompt_token_count"], 50)
    self.assertEqual(svc._last_turn_usage["tool_use_prompt_details"], {"text": 50})

  async def test_web_call_limit_enforces_hangup_and_log_prefix(self):
    hung_up = asyncio.Event()

    async def hang_up():
      hung_up.set()

    async def endless():
      await asyncio.sleep(10)

    ended = await server._run_with_call_limit(
        endless(),
        limit_secs=0.02,
        hang_up=hang_up,
        grace_secs=0.02,
        cancel_grace_secs=0.05,
        log_prefix="[web]",
    )
    self.assertTrue(ended)
    self.assertTrue(hung_up.is_set())


class TestRealPipecatMROInvariants(unittest.IsolatedAsyncioTestCase):
  """Tests real Pipecat 1.16.0 subclasses (no FakeBase) for Round 1 invariants."""

  def _make_real_live_service(self) -> agent_live.CustomGeminiLiveLLMService:
    with mock.patch.object(
        agent_live.CustomGeminiLiveLLMService, "create_client", return_value=None
    ):
      svc = agent_live.CustomGeminiLiveLLMService(
          api_key="test-key",
          model="models/gemini-live-1",
      )
    svc.push_frame = mock.AsyncMock()
    svc.stop_all_metrics = mock.AsyncMock()
    return svc

  async def test_held_audio_strict_fifo_and_no_drops_during_reseed_and_flush(
      self,
  ):
    svc = self._make_real_live_service()
    svc._has_connected_once = True
    svc._vad_disabled = False
    svc._awaiting_session_ready = True
    svc._session = None
    svc._ready_for_realtime_input = False

    # Pre-ready audio arrives while reconnecting.
    old_a = b"\x01\x00" * 16000  # 1.0s
    old_b = b"\x02\x00" * 16000  # 1.0s
    live_reseed = b"\x03\x00" * 320
    live_mid_flush = b"\x04\x00" * 320
    await svc._send_user_audio(InputAudioRawFrame(audio=old_a, sample_rate=16000, num_channels=1))
    await svc._send_user_audio(InputAudioRawFrame(audio=old_b, sample_rate=16000, num_channels=1))

    delivered: list[bytes] = []
    sent_mid_flush = False

    async def fake_send_realtime_input(**kwargs):
      nonlocal sent_mid_flush
      blob = kwargs.get("audio")
      if blob is not None:
        delivered.append(blob.data)
        if not sent_mid_flush:
          sent_mid_flush = True
          # Live audio arrives while piece 1 is mid-await; must stay ordered behind old_b.
          await svc._send_user_audio(
              InputAudioRawFrame(audio=live_mid_flush, sample_rate=16000, num_channels=1)
          )

    session = SimpleNamespace(
        id="reseed-sess",
        send_realtime_input=mock.AsyncMock(side_effect=fake_send_realtime_input),
        send_client_content=mock.AsyncMock(),
    )

    # Simulate Pipecat's no-handle re-seed path: awaits before setting ready=True.
    svc._context = SimpleNamespace()
    svc._session_resumption_handle = None

    async def fake_create_initial_response(*, for_reconnect: bool = False):
      self.assertTrue(for_reconnect)
      # Live audio arriving during re-seed await must be held, NOT dropped.
      await svc._send_user_audio(
          InputAudioRawFrame(audio=live_reseed, sample_rate=16000, num_channels=1)
      )
      svc._ready_for_realtime_input = True

    svc._create_initial_response = fake_create_initial_response
    await svc._handle_session_ready(session)

    self.assertEqual(b"".join(delivered), old_a + old_b + live_reseed + live_mid_flush)
    self.assertFalse(svc._awaiting_session_ready)
    self.assertFalse(svc._draining_held_audio)

  async def test_forced_go_away_reconnect_closes_cut_off_bot_turn_and_flushes_directives(
      self,
  ):
    svc = self._make_real_live_service()
    svc._session = SimpleNamespace(close=mock.AsyncMock(), id="s1")
    svc._bot_is_responding = True
    svc._mixin_bot_responding = True
    svc._bot_turn_text_buffer = "Half spoken reply"
    svc._connect = mock.AsyncMock()

    await svc._reconnect()

    self.assertFalse(svc._bot_is_responding)
    self.assertFalse(svc._mixin_bot_responding)
    self.assertEqual(svc._bot_turn_text_buffer, "")
    frame_names = [type(call.args[0]).__name__ for call in svc.push_frame.call_args_list]
    self.assertIn("TTSStoppedFrame", frame_names)
    self.assertIn("LLMFullResponseEndFrame", frame_names)

    # Quiet directive queued during reconnect now flushes cleanly on ready.
    self.assertFalse(await svc.inject_directive("resume card", speak_now=False))
    ready_session = SimpleNamespace(
        id="s2",
        send_realtime_input=mock.AsyncMock(),
        send_client_content=mock.AsyncMock(),
    )
    svc._session_resumption_handle = "h2"
    svc._attempted_resumption_handle = "h2"
    await svc._handle_session_ready(ready_session)
    ready_session.send_realtime_input.assert_awaited_once_with(text="resume card")

  async def test_decorator_timeout_secs_stripped_from_pipecat_and_honored_by_wrapper(
      self,
  ):
    svc = self._make_real_live_service()

    async def decorated_tool(params: FunctionCallParams):
      await params.result_callback({"ok": True})

    decorated_tool._pipecat_timeout_secs = 5.0
    decorated_tool._pipecat_cancel_on_interruption = False
    svc.register_function("decorated", decorated_tool)

    item = svc._functions["decorated"]
    self.assertIsNone(item.timeout_secs)
    self.assertFalse(item.cancel_on_interruption)
    self.assertEqual(getattr(item.handler, "_live_timeout_secs", None), 5.0)
    self.assertFalse(hasattr(item.handler, "_pipecat_timeout_secs"))

  async def test_vertex_idless_parallel_tool_calls_attach_still_coming(self):
    with (
        mock.patch.object(
            agent_live.CustomGeminiLiveVertexLLMService,
            "_get_credentials",
            return_value=SimpleNamespace(token="t", valid=True),
        ),
        mock.patch.object(
            agent_live.CustomGeminiLiveVertexLLMService,
            "create_client",
            return_value=None,
        ),
    ):
      svc = agent_live.CustomGeminiLiveVertexLLMService(
          project_id="proj", location="us-central1"
      )
    svc.push_frame = mock.AsyncMock()
    svc._context = SimpleNamespace()
    dispatched = []

    async def capture_run(fcs):
      dispatched.extend(fcs)

    with mock.patch.object(
        agent_live.GeminiLiveVertexLLMService,
        "run_function_calls",
        new=mock.AsyncMock(side_effect=capture_run),
    ):
      msg = SimpleNamespace(
          tool_call=SimpleNamespace(
              function_calls=[
                  SimpleNamespace(id=None, name="weather", args={}),
                  SimpleNamespace(id=None, name="flight", args={}),
              ]
          )
      )
      await svc._handle_msg_tool_call(msg)

    self.assertEqual(len(dispatched), 2)
    sent_payloads = []
    svc._session = SimpleNamespace(
        send_tool_response=mock.AsyncMock(
            side_effect=lambda function_responses: sent_payloads.append(
                function_responses.response
            )
        )
    )
    await svc._tool_result(dispatched[0].tool_call_id, "weather", {"temp": 25})
    self.assertEqual(sent_payloads[0]["parallel_tools_pending"], ["flight"])
    svc._completed_tool_calls.add(dispatched[0].tool_call_id)
    await svc._tool_result(dispatched[1].tool_call_id, "flight", {"gate": "A1"})
    self.assertNotIn("parallel_tools_note", sent_payloads[1])

  async def test_timeout_race_during_suspended_orig_callback_delivers_exactly_one_response(
      self,
  ):
    # Real Pipecat sets runner_item.settled=True before awaiting broadcast_frame;
    # our wrapper must shield the first final delivery instead of cancelling it
    # and re-invoking a settled callback (which Pipecat would reject).
    delivered = []
    settled = False
    callback_done = asyncio.Event()

    async def pipecat_like_cb(result, *, properties=None):
      nonlocal settled
      if settled:
        return  # Mirrors Pipecat llm_service.py:2046 ignoring duplicate calls
      settled = True
      await asyncio.sleep(0.08)
      delivered.append(result)
      callback_done.set()

    async def tool_finishing_at_deadline(params: FunctionCallParams):
      await asyncio.sleep(0.03)
      await params.result_callback({"real": True})

    wrapped = live_call_guards.wrap_live_tool_handler(
        tool_finishing_at_deadline,
        tool_name="race_tool",
        timeout_secs=0.05,
    )
    params = FunctionCallParams(
        function_name="race_tool",
        tool_call_id="tc-race",
        arguments={},
        llm=None,
        pipeline_worker=None,
        context=None,
        result_callback=pipecat_like_cb,
    )
    await wrapped(params)
    await asyncio.wait_for(callback_done.wait(), timeout=0.5)
    self.assertEqual(delivered, [{"real": True}])

  async def test_post_callback_overrun_handler_is_cancelled_and_observed(self):
    post_cancelled = asyncio.Event()
    delivered = []

    async def post_overrun_tool(params: FunctionCallParams):
      await params.result_callback({"ok": True})
      try:
        await asyncio.sleep(5.0)
      except asyncio.CancelledError:
        post_cancelled.set()
        raise

    wrapped = live_call_guards.wrap_live_tool_handler(
        post_overrun_tool, tool_name="post_overrun", timeout_secs=0.05
    )
    params = FunctionCallParams(
        function_name="post_overrun",
        tool_call_id="tc-post",
        arguments={},
        llm=None,
        pipeline_worker=None,
        context=None,
        result_callback=mock.AsyncMock(side_effect=lambda r, **kw: delivered.append(r)),
    )
    await wrapped(params)
    await asyncio.wait_for(post_cancelled.wait(), timeout=0.5)
    self.assertEqual(delivered, [{"ok": True}])

  def test_resumption_handle_error_classifier_excludes_non_handle_errors(self):
    positives = (
        RuntimeError("1008 session resumption token expired"),
        RuntimeError("Session not found for resumption handle"),
        RuntimeError("Cannot resume session"),
        SimpleNamespace(code=1008),
    )
    for err in positives:
      with self.subTest(positive=str(err)):
        self.assertTrue(live_call_guards.is_resumption_handle_error(err))

    negatives = (
        ConnectionResetError("TCP reset / DNS blip"),
        OSError("connect failed :10080"),
        RuntimeError("req_id=10079 upstream error"),
        RuntimeError("401 Unauthorized: Token has expired."),
        RuntimeError("401 UNAUTHENTICATED: access token expired"),
        RuntimeError("received 1011 (internal error) Deadline expired"),
        RuntimeError("504 DEADLINE_EXCEEDED: Deadline expired before operation could complete."),
        RuntimeError("404 NOT_FOUND: Publisher model gemini-live-1 was not found"),
        RuntimeError("400 INVALID_ARGUMENT: Unsupported voice name 'Foo'"),
        RuntimeError("1008 RESOURCE_EXHAUSTED: Quota exceeded"),
        RuntimeError("SSL certificate has expired"),
    )
    for err in negatives:
      with self.subTest(negative=str(err)):
        self.assertFalse(live_call_guards.is_resumption_handle_error(err))

  async def test_held_audio_never_strands_on_initial_no_context_ready_or_pass_cap(
      self,
  ):
    svc = self._make_real_live_service()
    svc._vad_disabled = False
    # Case 1: initial connect before _context arrives -> _ready_for_realtime_input stays False.
    svc._context = None
    svc._session_resumption_handle = None

    async def suspending_on_ready(service, *, resumed: bool):
      await service._send_user_audio(
          InputAudioRawFrame(audio=b"\x01\x00" * 160, sample_rate=16000, num_channels=1)
      )

    svc.persona_architecture = SimpleNamespace(on_session_ready=suspending_on_ready)
    s1 = SimpleNamespace(id="s1", send_realtime_input=mock.AsyncMock())
    await svc._handle_session_ready(s1)
    self.assertFalse(getattr(svc, "_held_audio", None))
    self.assertFalse(getattr(svc, "_draining_held_audio", False))

    # Case 2: drain-pass cap exhausted under continuous incoming audio -> tail cleared.
    svc._has_connected_once = True
    svc._awaiting_session_ready = True
    svc._session = None
    svc._ready_for_realtime_input = False
    svc.persona_architecture = None
    await svc._send_user_audio(
        InputAudioRawFrame(audio=b"\x02\x00" * 160, sample_rate=16000, num_channels=1)
    )

    async def flood_on_send(**kwargs):
      await svc._send_user_audio(
          InputAudioRawFrame(audio=b"\x03\x00" * 160, sample_rate=16000, num_channels=1)
      )

    s2 = SimpleNamespace(
        id="s2",
        send_realtime_input=mock.AsyncMock(side_effect=flood_on_send),
    )
    svc._session_resumption_handle = "resume-2"
    svc._attempted_resumption_handle = "resume-2"
    await svc._handle_session_ready(s2)
    self.assertFalse(getattr(svc, "_held_audio", None))
    self.assertFalse(getattr(svc, "_draining_held_audio", False))

  async def test_fresh_session_rejects_late_pre_reconnect_tool_ids_by_epoch(self):
    svc = self._make_real_live_service()
    svc._has_connected_once = True
    svc._record_tool_call_epoch("old-1")
    svc._in_flight_tool_calls = {"old-1": "slow_lookup"}

    sent = []
    fresh = SimpleNamespace(
        id="s-fresh",
        send_tool_response=mock.AsyncMock(
            side_effect=lambda function_responses: sent.append(function_responses)
        ),
    )
    svc._session_resumption_handle = None
    svc._attempted_resumption_handle = None
    svc._context = SimpleNamespace()

    async def reseed_with_concurrent_stale_result(*, for_reconnect: bool = False):
      # Tool finishing DURING fresh-session re-seeding must be dropped.
      await svc._tool_result("old-1", "slow_lookup", {"result": "during-reseed"})
      svc._ready_for_realtime_input = True

    svc._create_initial_response = reseed_with_concurrent_stale_result
    await svc._handle_session_ready(fresh)
    # Tool finishing AFTER fresh session ready must also be dropped.
    svc._record_tool_call_epoch("old-2")
    svc._tool_call_epoch["old-2"] = 0
    await svc._tool_result("old-2", "slow_lookup", {"result": "after-ready"})
    self.assertEqual(sent, [])

    # New tool issued in epoch 1 sends normally.
    svc._record_tool_call_epoch("new-1")
    await svc._tool_result("new-1", "fresh_lookup", {"ok": True})
    self.assertEqual([r.id for r in sent], ["new-1"])

  async def test_pending_tool_drain_preserves_order_and_survives_cancellation(
      self,
  ):
    svc = self._make_real_live_service()
    svc._has_connected_once = True
    svc._is_reconnecting_session = True
    svc._awaiting_session_ready = True
    svc._session = None
    await svc._tool_result("old", "first", {"a": 1}, is_final=True)
    await svc._tool_result("b", "second", {"step": 1}, is_final=False)

    # Ordering: while 'old' is sending, live final for 'b' must prune queued
    # progress for 'b' and send AFTER 'old' (never progress after final).
    sent_order = []
    triggered_live_b = False

    async def ordered_send(function_responses):
      nonlocal triggered_live_b
      sent_order.append((function_responses.id, bool(function_responses.will_continue)))
      if not triggered_live_b:
        triggered_live_b = True
        await svc._tool_result("b", "second", {"done": True}, is_final=True)

    s_resumed = SimpleNamespace(
        id="s-resumed",
        send_tool_response=mock.AsyncMock(side_effect=ordered_send),
    )
    svc._session_resumption_handle = "h-resume"
    svc._attempted_resumption_handle = "h-resume"
    svc._is_reconnecting_session = False
    await svc._handle_session_ready(s_resumed)
    self.assertEqual(sent_order, [("old", False), ("b", False)])

    # Cancellation: cancelling mid-send preserves both head and untouched tail.
    svc._is_reconnecting_session = True
    svc._awaiting_session_ready = True
    svc._session = None
    await svc._tool_result("c1", "first", {"a": 1}, is_final=True)
    await svc._tool_result("c2", "second", {"b": 2}, is_final=True)

    started_c1 = asyncio.Event()

    async def stalling_send(function_responses):
      started_c1.set()
      await asyncio.sleep(5.0)

    s_cancel = SimpleNamespace(
        id="s-cancel",
        send_tool_response=mock.AsyncMock(side_effect=stalling_send),
    )
    svc._session_resumption_handle = "h-cancel"
    svc._attempted_resumption_handle = "h-cancel"
    svc._is_reconnecting_session = False
    drain_task = asyncio.create_task(svc._handle_session_ready(s_cancel))
    await asyncio.wait_for(started_c1.wait(), timeout=0.5)
    drain_task.cancel()
    with self.assertRaises(asyncio.CancelledError):
      await drain_task
    self.assertEqual([item[0] for item in svc._pending_tool_results], ["c1", "c2"])

  async def test_tool_finishing_during_held_audio_flush_is_delivered_not_stranded(
      self,
  ):
    svc = self._make_real_live_service()
    svc._has_connected_once = True
    svc._vad_disabled = False
    svc._awaiting_session_ready = True
    svc._session = None
    svc._ready_for_realtime_input = False

    await svc._send_user_audio(
        InputAudioRawFrame(audio=b"\x01\x00" * 16000, sample_rate=16000, num_channels=1)
    )
    svc._in_flight_tool_calls = {"tc-mid-audio": "lookup"}
    svc._record_tool_call_epoch("tc-mid-audio")

    sent_tools = []
    fired_tool = False

    async def send_audio_with_mid_tool(**kwargs):
      nonlocal fired_tool
      if not fired_tool and kwargs.get("audio") is not None:
        fired_tool = True
        await svc._tool_result("tc-mid-audio", "lookup", {"ok": True})

    s_resumed = SimpleNamespace(
        id="s-audio-tool",
        send_realtime_input=mock.AsyncMock(side_effect=send_audio_with_mid_tool),
        send_tool_response=mock.AsyncMock(
            side_effect=lambda function_responses: sent_tools.append(
                function_responses.id
            )
        ),
    )
    svc._session_resumption_handle = "h-audio-tool"
    svc._attempted_resumption_handle = "h-audio-tool"
    await svc._handle_session_ready(s_resumed)

    self.assertEqual(sent_tools, ["tc-mid-audio"])
    self.assertEqual(getattr(svc, "_pending_tool_results", []), [])
    self.assertFalse(svc._awaiting_session_ready)
    self.assertEqual(svc._in_flight_tool_calls, {})

  async def test_stale_handler_exception_retains_epoch_for_pipecat_error_result(
      self,
  ):
    svc = self._make_real_live_service()
    svc._has_connected_once = True
    svc._in_flight_tool_calls = {"old-err": "boom"}
    svc._record_tool_call_epoch("old-err")

    async def failing_tool(params: FunctionCallParams):
      raise RuntimeError("upstream failed")

    svc.register_function("boom", failing_tool, timeout_secs=5.0)
    sent = []
    fresh = SimpleNamespace(
        id="s-fresh-err",
        send_tool_response=mock.AsyncMock(
            side_effect=lambda function_responses: sent.append(function_responses)
        ),
    )
    svc._session_resumption_handle = None
    svc._attempted_resumption_handle = None
    await svc._handle_session_ready(fresh)

    params = FunctionCallParams(
        function_name="boom",
        tool_call_id="old-err",
        arguments={},
        llm=svc,
        pipeline_worker=None,
        context=None,
        result_callback=mock.AsyncMock(),
    )
    with self.assertRaisesRegex(RuntimeError, "upstream failed"):
      await svc._functions["boom"].handler(params)

    await svc._tool_result("old-err", "boom", {"error": "upstream failed"})
    self.assertEqual(sent, [])
    self.assertNotIn("old-err", svc._tool_call_epoch)

  async def test_delivery_task_failure_and_disabled_timeout_cancel_cleanup(self):
    cb_started = asyncio.Event()
    cb_cancelled = asyncio.Event()
    released_1 = []

    async def blocked_cb(result, *, properties=None):
      cb_started.set()
      try:
        await asyncio.sleep(5.0)
      except asyncio.CancelledError:
        cb_cancelled.set()
        raise

    async def tool_1(params: FunctionCallParams):
      await params.result_callback({"ok": True})

    wrapped_1 = live_call_guards.wrap_live_tool_handler(
        tool_1,
        tool_name="t1",
        timeout_secs=None,
        on_call_finished=lambda cid: released_1.append(cid),
    )
    t1 = asyncio.create_task(
        wrapped_1(
            FunctionCallParams(
                function_name="t1",
                tool_call_id="tc-cancel-none",
                arguments={},
                llm=None,
                pipeline_worker=None,
                context=None,
                result_callback=blocked_cb,
            )
        )
    )
    await asyncio.wait_for(cb_started.wait(), timeout=0.5)
    t1.cancel()
    with self.assertRaises(asyncio.CancelledError):
      await t1
    await asyncio.wait_for(cb_cancelled.wait(), timeout=0.5)
    self.assertEqual(released_1, ["tc-cancel-none"])

    released_2 = []

    async def raising_cb(result, *, properties=None):
      raise RuntimeError("transport closed")

    wrapped_2 = live_call_guards.wrap_live_tool_handler(
        tool_1,
        tool_name="t2",
        timeout_secs=0.5,
        on_call_finished=lambda cid: released_2.append(cid),
    )
    with self.assertRaisesRegex(RuntimeError, "transport closed"):
      await wrapped_2(
          FunctionCallParams(
              function_name="t2",
              tool_call_id="tc-raise-cb",
              arguments={},
              llm=None,
              pipeline_worker=None,
              context=None,
              result_callback=raising_cb,
          )
      )
    self.assertEqual(released_2, ["tc-raise-cb"])

  async def test_timeout_response_delivery_is_bounded_by_delivery_ceiling(self):
    released = []

    async def hung_tool(params: FunctionCallParams):
      await asyncio.sleep(5.0)

    async def hung_cb(result, *, properties=None):
      await asyncio.sleep(10.0)

    wrapped = live_call_guards.wrap_live_tool_handler(
        hung_tool,
        tool_name="hung_both",
        timeout_secs=0.05,
        on_call_finished=lambda cid: released.append(cid),
    )
    params = FunctionCallParams(
        function_name="hung_both",
        tool_call_id="tc-hung-cb",
        arguments={},
        llm=None,
        pipeline_worker=None,
        context=None,
        result_callback=hung_cb,
    )
    # Patch asyncio.wait_for ceiling inside live_call_guards only via timeout check:
    # delivery_ceiling is max(2.0, timeout_secs)=2.0s; verify it terminates cleanly
    # within 2.5s and releases in-flight tracking instead of hanging forever.
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(wrapped(params), timeout=2.8)
    elapsed = asyncio.get_running_loop().time() - started
    self.assertGreaterEqual(elapsed, 1.9)
    self.assertEqual(released, ["tc-hung-cb"])

  async def test_tool_drain_sheds_progress_spam_and_delivers_terminal_finals(
      self,
  ):
    svc = self._make_real_live_service()
    svc._has_connected_once = True
    svc._is_reconnecting_session = True
    svc._awaiting_session_ready = True
    svc._session = None
    svc._in_flight_tool_calls = {"old": "lookup", "extra": "status"}
    svc._record_tool_call_epoch("old")
    svc._record_tool_call_epoch("extra")
    await svc._tool_result("old", "lookup", {"ok": True}, is_final=True)

    sent_ids = []
    writes = 0

    async def spam_progress_on_send(function_responses):
      nonlocal writes
      writes += 1
      sent_ids.append((function_responses.id, bool(function_responses.will_continue)))
      if writes <= 70:
        await svc._tool_result(
            "noisy", "stream", {"step": writes}, is_final=False
        )
      if writes == 64:
        await svc._tool_result("extra", "status", {"done": True}, is_final=True)

    s_resumed = SimpleNamespace(
        id="s-spam",
        send_tool_response=mock.AsyncMock(side_effect=spam_progress_on_send),
    )
    svc._session_resumption_handle = "h-spam"
    svc._attempted_resumption_handle = "h-spam"
    svc._is_reconnecting_session = False
    await svc._handle_session_ready(s_resumed)

    self.assertIn(("old", False), sent_ids)
    self.assertIn(("extra", False), sent_ids)
    self.assertEqual(svc._pending_tool_results, [])
    self.assertFalse(svc._awaiting_session_ready)

  async def test_real_pipecat_handle_function_call_result_end_to_end_and_thinker_talker_epoch(
      self,
  ):
    from pipecat.frames.frames import FunctionCallResultFrame

    svc = self._make_real_live_service()
    svc._has_connected_once = True
    svc._vad_disabled = False
    svc._awaiting_session_ready = True
    svc._session = None
    svc._ready_for_realtime_input = False
    svc._tool_call_id_to_name = {"c1": "t1", "c2": "t2"}
    svc._in_flight_tool_calls = {"c1": "t1", "c2": "t2"}
    svc._record_tool_call_epoch("c1")
    svc._record_tool_call_epoch("c2")

    await svc._send_user_audio(
        InputAudioRawFrame(audio=b"\x01\x00" * 160, sample_rate=16000, num_channels=1)
    )
    await svc._handle_function_call_result(
        FunctionCallResultFrame(function_name="t1", tool_call_id="c1", arguments={}, result={"v": 1})
    )

    wire = []
    fired_c2 = False

    async def on_audio(**kwargs):
      nonlocal fired_c2
      if kwargs.get("audio") is not None:
        wire.append(("audio", len(kwargs["audio"].data)))
        if not fired_c2:
          fired_c2 = True
          await svc._handle_function_call_result(
              FunctionCallResultFrame(function_name="t2", tool_call_id="c2", arguments={}, result={"v": 2})
          )

    async def on_tool(function_responses):
      wire.append(("tool", function_responses.id))

    s2 = SimpleNamespace(
        id="s2-e2e",
        send_realtime_input=mock.AsyncMock(side_effect=on_audio),
        send_tool_response=mock.AsyncMock(side_effect=on_tool),
    )
    svc._session_resumption_handle = "h-e2e"
    svc._attempted_resumption_handle = "h-e2e"
    await svc._handle_session_ready(s2)

    self.assertEqual(wire, [("audio", 320), ("tool", "c1"), ("tool", "c2")])
    self.assertEqual(svc._pending_tool_results, [])
    self.assertFalse(svc._awaiting_session_ready)
    self.assertEqual(svc._in_flight_tool_calls, {})

    # Thinker-Talker stale epoch drop verification.
    svc._settings = SimpleNamespace(
        model="models/gemini-4-live", thinking={"thinking_level": "medium"}
    )
    svc._record_tool_call_epoch("stale-tt")
    svc._live_conversation_epoch = 2
    svc._in_flight_tool_calls["stale-tt"] = "tt_tool"
    await svc._tool_result("stale-tt", "tt_tool", {"ok": True})
    self.assertEqual(len(wire), 3)
    self.assertNotIn("stale-tt", svc._tool_call_epoch)

  async def test_progress_never_evicts_full_finals_queue_and_superseded_ready_preserves_new_session(
      self,
  ):
    svc = self._make_real_live_service()
    svc._has_connected_once = True
    svc._is_reconnecting_session = True
    svc._awaiting_session_ready = True
    svc._session = None

    # Fill all 32 slots with terminal results, then submit an optional progress
    # update; all 32 finals must survive untouched.
    for idx in range(live_call_guards.MAX_PENDING_TOOL_RESULTS):
      cid = f"x{idx}"
      svc._in_flight_tool_calls = getattr(svc, "_in_flight_tool_calls", {})
      svc._in_flight_tool_calls[cid] = f"fn_{idx}"
      svc._record_tool_call_epoch(cid)
      await svc._tool_result(cid, f"fn_{idx}", {"i": idx}, is_final=True)

    await svc._tool_result("prog-extra", "stream", {"step": 1}, is_final=False)
    queued_ids = [item[0] for item in svc._pending_tool_results]
    self.assertEqual(len(queued_ids), live_call_guards.MAX_PENDING_TOOL_RESULTS)
    self.assertIn("x0", queued_ids)
    self.assertNotIn("prog-extra", queued_ids)

    # Superseded non-resumed ready hook must NOT wipe a replacement session's
    # active _in_flight_tool_calls when its slow on_ready finally unwinds.
    release_old_hook = asyncio.Event()
    old_hook_entered = asyncio.Event()

    async def slow_old_on_ready(service, *, resumed: bool):
      old_hook_entered.set()
      await release_old_hook.wait()

    svc2 = self._make_real_live_service()
    svc2._has_connected_once = True
    svc2.persona_architecture = SimpleNamespace(on_session_ready=slow_old_on_ready)
    s_old = SimpleNamespace(id="s-old")
    s_new = SimpleNamespace(id="s-new")
    old_task = asyncio.create_task(svc2._handle_session_ready(s_old))
    await asyncio.wait_for(old_hook_entered.wait(), timeout=0.5)

    # Replacement session takes over and starts a new active tool call.
    svc2.persona_architecture = None
    svc2._session = s_new
    svc2._in_flight_tool_calls = {"new-call": "active_tool"}
    release_old_hook.set()
    await old_task
    self.assertIs(svc2._session, s_new)
    self.assertEqual(svc2._in_flight_tool_calls, {"new-call": "active_tool"})

  async def test_disabled_timeout_still_cleans_in_flight_tool_on_exception(self):
    released = []

    async def exploding_tool(params: FunctionCallParams):
      raise RuntimeError("boom")

    wrapped = live_call_guards.wrap_live_tool_handler(
        exploding_tool,
        tool_name="boom",
        timeout_secs=None,
        on_call_finished=lambda cid: released.append(cid),
    )
    params = SimpleNamespace(
        function_name="boom",
        tool_call_id="tc-boom",
        result_callback=mock.AsyncMock(),
    )
    with self.assertRaisesRegex(RuntimeError, "boom"):
      await wrapped(params)
    self.assertEqual(released, ["tc-boom"])

  async def test_tool_result_during_reconnect_queued_and_drained_on_resume_only(
      self,
  ):
    svc = self._make_real_live_service()
    svc._is_reconnecting_session = True
    svc._awaiting_session_ready = True
    svc._session = None
    svc._in_flight_tool_calls = {"tc-1": "lookup"}

    await svc._tool_result("tc-1", "lookup", {"status": "ok"})
    self.assertEqual(len(svc._pending_tool_results), 1)

    sent = []
    resumed_session = SimpleNamespace(
        id="s-resumed",
        send_tool_response=mock.AsyncMock(
            side_effect=lambda function_responses: sent.append(function_responses)
        ),
    )
    svc._session_resumption_handle = "resume-1"
    svc._attempted_resumption_handle = "resume-1"
    svc._is_reconnecting_session = False
    await svc._handle_session_ready(resumed_session)
    self.assertEqual(len(sent), 1)
    self.assertEqual(sent[0].id, "tc-1")
    self.assertEqual(svc._pending_tool_results, [])

    # On a fresh (non-resumed) session, queued old tool_call_ids must be discarded
    # instead of causing WS 1007.
    svc._is_reconnecting_session = True
    svc._awaiting_session_ready = True
    svc._session = None
    await svc._tool_result("tc-old", "lookup", {"status": "stale"})
    fresh_session = SimpleNamespace(
        id="s-fresh", send_tool_response=mock.AsyncMock()
    )
    svc._session_resumption_handle = None
    svc._attempted_resumption_handle = None
    svc._is_reconnecting_session = False
    await svc._handle_session_ready(fresh_session)
    fresh_session.send_tool_response.assert_not_awaited()
    self.assertEqual(svc._pending_tool_results, [])

  async def test_teardown_racing_vertex_adc_reconnect_leaks_zero_orphan_sessions(
      self,
  ):
    """Regression for teardown racing _reconnect -> Vertex ADC to_thread()."""
    from agent_live import CustomGeminiLiveVertexLLMService
    import threading

    adc_started = threading.Event()
    adc_release = threading.Event()
    opened_sessions = []

    class FakeCtx:
      def __init__(self, sid):
        self.sid = sid
        self.closed = False

      async def __aenter__(self):
        opened_sessions.append(self.sid)
        return self

      async def __aexit__(self, *args):
        self.closed = True

      async def close(self):
        self.closed = True

      def receive(self):
        async def _gen():
          if False:
            yield None
        return _gen()

    def make_vertex_svc():
      svc = CustomGeminiLiveVertexLLMService.__new__(
          CustomGeminiLiveVertexLLMService
      )
      svc._uses_adc = True
      svc._credentials = SimpleNamespace(token="tok-1", valid=True)
      svc._session = None
      svc._connection_task = None
      svc._transcription_timeout_task = None
      svc._disconnecting = False
      svc._bot_is_responding = False
      svc._ready_for_realtime_input = False
      svc._session_resumption_handle = "h-1"
      svc._completed_tool_calls = set()
      svc._tool_call_id_to_name = {}
      svc._end_frame_pending_bot_turn_finished = None
      svc._context = None
      svc._tools_from_init = None
      svc._settings = SimpleNamespace(
          model="models/gemini-live-1",
          modalities=SimpleNamespace(value="AUDIO"),
          media_resolution=SimpleNamespace(value="MEDIA_RESOLUTION_MEDIUM"),
          language="en-US",
          frequency_penalty=None,
          max_tokens=None,
          presence_penalty=None,
          seed=None,
          temperature=None,
          top_k=None,
          top_p=None,
          voice="Aoede",
          context_window_compression=None,
          enable_affective_dialog=None,
          proactivity=None,
          vad=None,
          turn_coverage=None,
          system_instruction="sys",
      )
      svc.create_client = mock.MagicMock()
      svc.stop_all_metrics = mock.AsyncMock()
      svc._cancel_end_frame_deferral_timeout = mock.MagicMock()
      svc._discard_deferred_turn = mock.MagicMock()
      svc.push_error = mock.AsyncMock()
      svc._warn_if_interaction_status_unsupported = mock.MagicMock()
      svc._get_history_config = mock.MagicMock(return_value=None)
      svc._resolved_thinking_config = mock.MagicMock(return_value=None)
      svc.get_llm_adapter = mock.MagicMock(
          return_value=SimpleNamespace(from_standard_tools=lambda _: None)
      )
      svc.create_task = lambda coro: asyncio.create_task(coro)
      async def _cancel_task(task, timeout=None):
        if task is not None and task is not asyncio.current_task() and not task.done():
          task.cancel()
          try:
            await task
          except asyncio.CancelledError:
            pass
      svc.cancel_task = _cancel_task
      svc._client = SimpleNamespace(
          aio=SimpleNamespace(
              live=SimpleNamespace(
                  connect=lambda **kwargs: FakeCtx(f"s{len(opened_sessions) + 1}")
              )
          )
      )
      return svc

    # Case A: teardown fires while Vertex _connect is blocked in to_thread(_ensure_valid_adc).
    svc = make_vertex_svc()
    def slow_adc():
      adc_started.set()
      adc_release.wait(timeout=2.0)
      return SimpleNamespace(token="tok-2", valid=True)

    with mock.patch("runtime_compat._ensure_valid_adc", side_effect=slow_adc):
      reconnect_task = asyncio.create_task(svc._reconnect())
      # Mirror Pipecat's self-reconnect path where _connection_task itself
      # invokes _reconnect() and _disconnect() sets _connection_task = None
      # without cancelling current_task().
      svc._connection_task = reconnect_task
      self.assertTrue(await asyncio.to_thread(adc_started.wait, 2.0))
      # Pipeline teardown runs while reconnect is parked inside ADC refresh.
      await svc._disconnect()
      adc_release.set()
      await reconnect_task

    self.assertEqual(opened_sessions, [])
    self.assertIsNone(svc._session)
    self.assertIsNone(svc._connection_task)
    self.assertFalse(getattr(svc, "_awaiting_session_ready", False))

    # Case B: teardown fires concurrently while _reconnect() is inside _disconnect().
    svc2 = make_vertex_svc()
    disconnect_entered = asyncio.Event()
    disconnect_release = asyncio.Event()
    orig_stop_metrics = svc2.stop_all_metrics

    async def slow_stop_metrics():
      if not disconnect_entered.is_set():
        disconnect_entered.set()
        await disconnect_release.wait()
      return await orig_stop_metrics()

    svc2.stop_all_metrics = slow_stop_metrics
    svc2._completed_tool_calls = {"old-tc"}
    with mock.patch(
        "runtime_compat._ensure_valid_adc",
        return_value=SimpleNamespace(token="tok-2", valid=True),
    ):
      rc_task = asyncio.create_task(svc2._reconnect())
      await asyncio.wait_for(disconnect_entered.wait(), timeout=1.0)
      # Concurrent external teardown runs in a different task.
      teardown_task = asyncio.create_task(svc2._disconnect())
      await asyncio.sleep(0.01)
      disconnect_release.set()
      await asyncio.gather(rc_task, teardown_task)

    self.assertEqual(opened_sessions, [])
    self.assertIsNone(svc2._connection_task)
    self.assertEqual(svc2._completed_tool_calls, set())

    # Case C: vetoed run_function_calls does not leak in-flight tool tracking.
    svc3 = self._make_real_live_service()
    svc3._output_gate = SimpleNamespace(allow_function_calls=lambda: False)
    svc3._in_flight_tool_calls = {"g1": "vetoed_tool"}
    svc3._tool_call_epoch = {"g1": 0}
    await svc3.run_function_calls(
        [SimpleNamespace(tool_call_id="g1", function_name="vetoed_tool")]
    )
    self.assertEqual(svc3._in_flight_tool_calls, {})
    self.assertNotIn("g1", svc3._tool_call_epoch)


if __name__ == "__main__":
  unittest.main()

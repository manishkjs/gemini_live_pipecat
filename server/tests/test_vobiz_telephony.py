"""Unit and integration tests for Vobiz.ai India telephony backend."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse
import xml.etree.ElementTree as ET

import httpx
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import server
import session_access
import vobiz_telephony
from vobiz_telephony import (
    VOBIZ_AUDIO_ENCODING_L16,
    VOBIZ_AUDIO_ENCODING_MULAW,
    VOBIZ_SIGNUP_URL,
    VobizAPIError,
    VobizCallCreationResult,
    VobizClient,
    VobizConfig,
    build_vobiz_stream_xml,
    get_call_store,
    normalize_phone_number,
    normalize_telephony_denoiser,
    normalize_telephony_engine,
    normalize_telephony_noise_lane,
)


def _sine_pcm16(sample_rate: int, duration_secs: float = 0.04, freq_hz: float = 440.0) -> bytes:
    """Generate signed 16-bit LE mono PCM sine wave bytes."""
    count = int(sample_rate * duration_secs)
    samples = [
        int(12000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        for i in range(count)
    ]
    return struct.pack(f"<{count}h", *samples)


def _vobiz_env(**overrides: str) -> dict[str, str]:
    base = {
        "VOBIZ_AUTH_ID": "MA_TEST_AUTH_ID_SECRET",
        "VOBIZ_AUTH_TOKEN": "TOKEN_SUPER_SECRET_VALUE",
        "VOBIZ_FROM_NUMBER": "+918045678900",
        "VOBIZ_PUBLIC_BASE_URL": "https://voice.example.in",
        "VOBIZ_DIAL_PIN": "TEST_DIAL_PIN_99",
        "VOBIZ_ALLOWED_PREFIXES": "+91",
        "VOBIZ_MAX_CONCURRENT_CALLS": "3",
        "VOBIZ_RATE_LIMIT_PER_IP": "10",
        "VOBIZ_RATE_LIMIT_PER_NUMBER": "10",
        "VOBIZ_ALLOW_INBOUND": "false",
        "VOBIZ_WEBHOOK_TOKEN": "",
        "VOBIZ_AUDIO_OUT_ENCODING": "audio/x-l16",
        "VOBIZ_AUDIO_OUT_SAMPLE_RATE": "24000",
    }
    base.update(overrides)
    return base


_TEST_PIN_HEADERS = {"X-Vobiz-Pin": "TEST_DIAL_PIN_99"}


class TestVobizNormalizationAndXml(unittest.TestCase):
    def test_phone_normalization_indian_and_e164(self):
        self.assertEqual(normalize_phone_number("9876543210"), "+919876543210")
        self.assertEqual(normalize_phone_number("61234 56789"), "+916123456789")
        self.assertEqual(normalize_phone_number("98765-43210"), "+919876543210")
        self.assertEqual(normalize_phone_number("+91 98765-43210"), "+919876543210")
        self.assertEqual(normalize_phone_number("+1 (415) 555-0199"), "+14155550199")

        for invalid in (
            "",
            "   ",
            "5876543210",  # Indian mobile numbers start with 6-9
            "12345",
            "+0123456789",
            "+12345",  # fewer than 7 digits
            "+1234567890123456",  # more than 15 digits
            "not-a-phone",
            1234567890,
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    normalize_phone_number(invalid)

    def test_engine_noise_lane_and_denoiser_normalization(self):
        self.assertEqual(normalize_telephony_engine(None), "live")
        self.assertEqual(normalize_telephony_engine("live"), "live")
        self.assertEqual(normalize_telephony_engine("cascade"), "cascade")
        with self.assertRaises(ValueError):
            normalize_telephony_engine("unknown")

        self.assertEqual(normalize_telephony_noise_lane("split_lane"), ("split_lane", "split"))
        self.assertEqual(normalize_telephony_noise_lane("split"), ("split_lane", "split"))
        self.assertEqual(
            normalize_telephony_noise_lane("single_denoised"), ("single_denoised", "inline")
        )
        self.assertEqual(normalize_telephony_noise_lane("inline"), ("single_denoised", "inline"))
        self.assertEqual(normalize_telephony_noise_lane("raw"), ("raw", "off"))
        self.assertEqual(normalize_telephony_noise_lane("off"), ("raw", "off"))
        with self.assertRaises(ValueError):
            normalize_telephony_noise_lane("magic_lane")

        self.assertEqual(normalize_telephony_denoiser("dpdfnet"), "dpdfnet")
        self.assertEqual(normalize_telephony_denoiser("auto"), "auto")
        with self.assertRaises(ValueError):
            normalize_telephony_denoiser("rnnoise")

    def test_vobiz_xml_escapes_url_and_sets_hd_stream_attributes(self):
        ws_url = "wss://voice.example.in/ws/vobiz?session_id=abc123&token=tok_xyz<>&\"'"
        xml_text = build_vobiz_stream_xml(ws_url)
        self.assertIn("&amp;token=", xml_text)
        root = ET.fromstring(xml_text)
        self.assertEqual(root.tag, "Response")
        stream = root.find("Stream")
        self.assertIsNotNone(stream)
        self.assertEqual(stream.attrib["bidirectional"], "true")
        self.assertEqual(stream.attrib["audioTrack"], "inbound")
        self.assertEqual(stream.attrib["contentType"], "audio/x-l16;rate=16000")
        self.assertEqual(stream.attrib["keepCallAlive"], "true")
        self.assertEqual(stream.text, ws_url)

    def test_vobiz_module_import_does_not_eagerly_load_pipecat(self):
        server_dir = str(Path(__file__).resolve().parents[1])
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys, vobiz_telephony; "
                    "cfg = vobiz_telephony.VobizConfig.from_env(); "
                    "assert 'pipecat' not in sys.modules, 'Eager pipecat import!'"
                ),
            ],
            env={**os.environ, "PYTHONPATH": server_dir},
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class TestVobizRestClient(unittest.IsolatedAsyncioTestCase):
    async def test_create_and_hangup_call_use_vobiz_x_auth_headers_and_urls(self):
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            if request.method == "POST":
                return httpx.Response(201, json={"request_uuid": "call-uuid-789"})
            if request.method == "DELETE":
                return httpx.Response(204)
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as http_client:
            client = VobizClient(
                "AUTH123",
                "SECRET456",
                http_client=http_client,
            )
            created = await client.create_call(
                to_number="+919876543210",
                from_number="+918045678900",
                answer_url="https://voice.example.in/api/telephony/vobiz/answer?session_id=s1&token=t1",
                hangup_url="https://voice.example.in/api/telephony/vobiz/hangup?session_id=s1&token=t1",
            )
            hung_up = await client.hangup_call("call-uuid-789")

        self.assertEqual(created.call_uuid, "call-uuid-789")
        self.assertTrue(hung_up)
        self.assertEqual(len(captured), 2)

        post_req, del_req = captured
        self.assertEqual(str(post_req.url), "https://api.vobiz.ai/api/v1/Account/AUTH123/Call/")
        self.assertEqual(post_req.headers["X-Auth-ID"], "AUTH123")
        self.assertEqual(post_req.headers["X-Auth-Token"], "SECRET456")
        self.assertNotIn("authorization", {k.lower() for k in post_req.headers})
        body = json.loads(post_req.content.decode("utf-8"))
        self.assertEqual(body["to"], "+919876543210")
        self.assertEqual(body["from"], "+918045678900")
        self.assertEqual(body["answer_method"], "POST")
        self.assertEqual(body["hangup_method"], "POST")

        self.assertEqual(
            str(del_req.url),
            "https://api.vobiz.ai/api/v1/Account/AUTH123/Call/call-uuid-789/",
        )
        self.assertEqual(del_req.headers["X-Auth-ID"], "AUTH123")
        self.assertEqual(del_req.headers["X-Auth-Token"], "SECRET456")
        self.assertNotIn("authorization", {k.lower() for k in del_req.headers})

    async def test_create_call_raises_vobiz_api_error_on_failure(self):
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "Invalid credentials for SECRET456"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = VobizClient("AUTH123", "SECRET456", http_client=http_client)
            with self.assertRaises(VobizAPIError) as ctx:
                await client.create_call(
                    to_number="+919876543210",
                    from_number="+918045678900",
                    answer_url="https://voice.example.in/a",
                    hangup_url="https://voice.example.in/h",
                )
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertNotIn("SECRET456", str(ctx.exception))
        self.assertIn("[redacted]", str(ctx.exception))


class TestVobizFrameSerializer(unittest.IsolatedAsyncioTestCase):
    async def test_inbound_l16_16k_8k_24k_and_mulaw_8k_decoding(self):
        from types import SimpleNamespace
        from pipecat.audio import g711
        from pipecat.frames.frames import InputAudioRawFrame
        from pipecat.serializers.base_serializer import FrameSerializer
        from vobiz_telephony import VobizFrameSerializer

        self.assertTrue(issubclass(VobizFrameSerializer, FrameSerializer))
        serializer = VobizFrameSerializer(
            stream_id="stream-1",
            call_id="call-1",
            params=VobizFrameSerializer.InputParams(auto_hang_up=False),
        )
        await serializer.setup(SimpleNamespace(audio_in_sample_rate=16000))

        # 1. Native 16 kHz audio/x-l16 passes through losslessly
        pcm16k = _sine_pcm16(16000, 0.04)
        frame = await serializer.deserialize(
            json.dumps({
                "event": "media",
                "media": {"payload": base64.b64encode(pcm16k).decode("ascii")},
            })
        )
        self.assertIsInstance(frame, InputAudioRawFrame)
        self.assertEqual(frame.sample_rate, 16000)
        self.assertEqual(frame.audio, pcm16k)

        # 2. Dynamic start event switching to 8 kHz audio/x-l16 -> resamples to 16 kHz
        start_res = await serializer.deserialize(
            json.dumps({
                "event": "start",
                "streamId": "stream-8k",
                "callId": "call-8k",
                "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 8000, "channels": 1},
            })
        )
        self.assertIsNone(start_res)
        self.assertEqual(serializer.stream_id, "stream-8k")
        self.assertEqual(serializer.inbound_sample_rate, 8000)
        pcm8k = _sine_pcm16(8000, 0.04)
        frame_8k = await serializer.deserialize(
            json.dumps({
                "event": "media",
                "media": {"payload": base64.b64encode(pcm8k).decode("ascii")},
            })
        )
        self.assertIsInstance(frame_8k, InputAudioRawFrame)
        self.assertEqual(frame_8k.sample_rate, 16000)
        self.assertGreater(len(frame_8k.audio), len(pcm8k))

        # 3. Dynamic start event switching to 24 kHz audio/x-l16 -> resamples to 16 kHz
        await serializer.deserialize(
            json.dumps({
                "event": "start",
                "streamId": "stream-24k",
                "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 24000, "channels": 1},
            })
        )
        pcm24k = _sine_pcm16(24000, 0.04)
        frame_24k = await serializer.deserialize(
            json.dumps({
                "event": "media",
                "media": {"payload": base64.b64encode(pcm24k).decode("ascii")},
            })
        )
        self.assertIsInstance(frame_24k, InputAudioRawFrame)
        self.assertEqual(frame_24k.sample_rate, 16000)
        self.assertLess(len(frame_24k.audio), len(pcm24k))

        # 4. Dynamic start event switching to 8 kHz G.711 μ-law -> decodes + resamples to 16 kHz
        await serializer.deserialize(
            json.dumps({
                "event": "start",
                "streamId": "stream-ulaw",
                "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1},
            })
        )
        self.assertEqual(serializer.inbound_encoding, VOBIZ_AUDIO_ENCODING_MULAW)
        ulaw8k = g711.pcm_to_ulaw(pcm8k)
        frame_ulaw = await serializer.deserialize(
            json.dumps({
                "event": "media",
                "media": {"payload": base64.b64encode(ulaw8k).decode("ascii")},
            })
        )
        self.assertIsInstance(frame_ulaw, InputAudioRawFrame)
        self.assertEqual(frame_ulaw.sample_rate, 16000)
        self.assertGreater(len(frame_ulaw.audio), len(ulaw8k) * 2)

        # 5. Outbound track echo and malformed payloads are dropped cleanly
        self.assertIsNone(
            await serializer.deserialize(
                json.dumps({
                    "event": "media",
                    "media": {"track": "outbound", "payload": base64.b64encode(ulaw8k).decode("ascii")},
                })
            )
        )
        self.assertIsNone(await serializer.deserialize("{not valid json"))
        self.assertIsNone(await serializer.deserialize(b"\xff\xfe"))

    async def test_outbound_play_audio_clear_audio_dtmf_hangup_and_browser_frame_filtering(self):
        from pipecat.audio.dtmf.types import KeypadEntry
        from pipecat.frames.frames import (
            CancelFrame,
            EndFrame,
            InputAudioRawFrame,
            InputDTMFFrame,
            InterruptionFrame,
            OutputAudioRawFrame,
            OutputTransportMessageFrame,
            OutputTransportMessageUrgentFrame,
            TextFrame,
        )
        from vobiz_telephony import VobizFrameSerializer

        hangup_calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "DELETE":
                hangup_calls.append(str(request.url))
                return httpx.Response(204)
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            vobiz_client = VobizClient("AUTH_H", "TOK_H", http_client=http_client)
            serializer = VobizFrameSerializer(
                stream_id="stream-out-1",
                call_id="call-out-1",
                auth_id="AUTH_H",
                auth_token="TOK_H",
                client=vobiz_client,
            )

            # HD 24 kHz audio/x-l16 playAudio
            pcm24k = _sine_pcm16(24000, 0.02)
            out_json = await serializer.serialize(
                OutputAudioRawFrame(audio=pcm24k, sample_rate=24000, num_channels=1)
            )
            out_msg = json.loads(out_json)
            self.assertEqual(out_msg["event"], "playAudio")
            self.assertEqual(out_msg["streamId"], "stream-out-1")
            self.assertEqual(out_msg["media"]["contentType"], VOBIZ_AUDIO_ENCODING_L16)
            self.assertEqual(out_msg["media"]["sampleRate"], 24000)
            self.assertEqual(base64.b64decode(out_msg["media"]["payload"]), pcm24k)

            # InterruptionFrame -> clearAudio
            clear_json = await serializer.serialize(InterruptionFrame())
            self.assertEqual(
                json.loads(clear_json),
                {"event": "clearAudio", "streamId": "stream-out-1"},
            )

            # Inbound DTMF valid & invalid
            dtmf_frame = await serializer.deserialize(
                json.dumps({"event": "dtmf", "dtmf": {"digit": "#"}})
            )
            self.assertIsInstance(dtmf_frame, InputDTMFFrame)
            self.assertEqual(dtmf_frame.button, KeypadEntry.POUND)
            self.assertIsNone(
                await serializer.deserialize(json.dumps({"event": "dtmf", "dtmf": {"digit": "Z"}}))
            )

            # Non-audio / browser-only frames return None cleanly
            for ignored in (
                OutputTransportMessageFrame(message={"label": "rtvi-ai", "type": "server-message", "data": {}}),
                OutputTransportMessageUrgentFrame(message={"type": "noise_lane_rms", "samples": []}),
                TextFrame(text="hello"),
                InputAudioRawFrame(audio=b"\x00\x00", sample_rate=16000, num_channels=1),
            ):
                self.assertIsNone(await serializer.serialize(ignored))

            # EndFrame / CancelFrame triggers DELETE hangup once (idempotent)
            self.assertIsNone(await serializer.serialize(EndFrame()))
            self.assertIsNone(await serializer.serialize(CancelFrame()))

        self.assertEqual(
            hangup_calls,
            ["https://api.vobiz.ai/api/v1/Account/AUTH_H/Call/call-out-1/"],
        )

    async def test_outbound_mulaw_8k_serialization(self):
        from pipecat.frames.frames import OutputAudioRawFrame
        from vobiz_telephony import VobizFrameSerializer

        serializer = VobizFrameSerializer(
            stream_id="stream-ulaw-out",
            params=VobizFrameSerializer.InputParams(
                outbound_encoding=VOBIZ_AUDIO_ENCODING_MULAW,
                auto_hang_up=False,
            ),
        )
        self.assertEqual(serializer.audio_out_sample_rate, 8000)
        pcm24k = _sine_pcm16(24000, 0.04)
        out_json = await serializer.serialize(
            OutputAudioRawFrame(audio=pcm24k, sample_rate=24000, num_channels=1)
        )
        msg = json.loads(out_json)
        self.assertEqual(msg["event"], "playAudio")
        self.assertEqual(msg["media"]["contentType"], VOBIZ_AUDIO_ENCODING_MULAW)
        self.assertEqual(msg["media"]["sampleRate"], 8000)
        raw_ulaw = base64.b64decode(msg["media"]["payload"])
        self.assertGreater(len(raw_ulaw), 0)
        # 24 kHz PCM16 (2 bytes/sample) -> 8 kHz μ-law (1 byte/sample) is ~1/6th size
        self.assertLess(len(raw_ulaw), len(pcm24k) // 3)

    async def test_auto_hang_up_without_credentials_is_graceful_noop(self):
        from pipecat.frames.frames import EndFrame
        from vobiz_telephony import VobizFrameSerializer

        # Unlike PlivoFrameSerializer, missing call_id/auth credentials must not crash.
        serializer = VobizFrameSerializer(stream_id="stream-inbound-only")
        self.assertIsNone(await serializer.serialize(EndFrame()))


class TestVobizEndpointsAndWebSocket(unittest.TestCase):
    def setUp(self):
        get_call_store().clear()
        session_access._sessions.clear()
        self.client = TestClient(server.app)

    def tearDown(self):
        get_call_store().clear()
        session_access._sessions.clear()

    def test_status_unconfigured_partial_and_configured_never_leaks_secrets(self):
        with patch.dict(
            os.environ,
            {
                "VOBIZ_AUTH_ID": "",
                "VOBIZ_AUTH_TOKEN": "",
                "VOBIZ_FROM_NUMBER": "",
                "VOBIZ_PUBLIC_BASE_URL": "",
                "VOBIZ_DIAL_PIN": "",
            },
            clear=False,
        ):
            resp = self.client.get("/api/telephony/vobiz/status")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertFalse(data["configured"])
            self.assertFalse(data["ready_for_outbound"])
            self.assertEqual(
                data["missing"],
                [
                    "VOBIZ_AUTH_ID",
                    "VOBIZ_AUTH_TOKEN",
                    "VOBIZ_FROM_NUMBER",
                    "VOBIZ_PUBLIC_BASE_URL",
                ],
            )
            self.assertEqual(
                data["audio_format"],
                {
                    "inbound": "audio/x-l16;rate=16000",
                    "outbound": "audio/x-l16;rate=24000",
                    "fallback": "audio/x-mulaw;rate=8000",
                },
            )
            self.assertEqual(data["active_calls"], 0)
            self.assertEqual(data["signup_url"], VOBIZ_SIGNUP_URL)

        with patch.dict(os.environ, _vobiz_env(VOBIZ_PUBLIC_BASE_URL=""), clear=False):
            partial = self.client.get("/api/telephony/vobiz/status").json()
            self.assertTrue(partial["configured"])
            self.assertFalse(partial["ready_for_outbound"])
            self.assertEqual(partial["missing"], ["VOBIZ_PUBLIC_BASE_URL"])

        with patch.dict(os.environ, _vobiz_env(), clear=False):
            resp = self.client.get("/api/telephony/vobiz/status")
            self.assertEqual(resp.status_code, 200)
            raw_text = resp.text
            self.assertNotIn("MA_TEST_AUTH_ID_SECRET", raw_text)
            self.assertNotIn("TOKEN_SUPER_SECRET_VALUE", raw_text)
            self.assertNotIn("TEST_DIAL_PIN_99", raw_text)
            data = resp.json()
            self.assertTrue(data["configured"])
            self.assertTrue(data["ready_for_outbound"])
            self.assertTrue(data["dial_pin_required"])
            self.assertEqual(data["allowed_prefixes"], ["+91"])
            self.assertEqual(data["max_concurrent_calls"], 3)
            self.assertEqual(data["from_number"], "+918045678900")
            self.assertEqual(data["public_base_url"], "https://voice.example.in")
            self.assertEqual(data["missing"], [])

    def test_outbound_call_validation_missing_env_lifecycle_and_hangup(self):
        # 1. Invalid phone returns 400 even before env check
        with patch.dict(os.environ, _vobiz_env(VOBIZ_AUTH_ID=""), clear=False):
            bad_phone = self.client.post("/api/telephony/vobiz/call", json={"to": "12345"})
            self.assertEqual(bad_phone.status_code, 400)

            bad_lane = self.client.post(
                "/api/telephony/vobiz/call",
                json={"to": "9876543210", "noise_lane": "bogus"},
            )
            self.assertEqual(bad_lane.status_code, 400)

            # 2. Valid phone with missing env returns 503 with missing list + signup_url
            unconf = self.client.post(
                "/api/telephony/vobiz/call",
                json={"to": "98765 43210", "persona": "travel-concierge"},
            )
            self.assertEqual(unconf.status_code, 503)
            unconf_data = unconf.json()
            self.assertIn("VOBIZ_AUTH_ID", unconf_data["missing"])
            self.assertEqual(unconf_data["signup_url"], VOBIZ_SIGNUP_URL)

        # 3. Configured outbound call lifecycle: POST /call -> GET /calls/{id} -> POST/GET /answer -> DELETE /calls/{id}
        mock_vobiz_client = AsyncMock()
        mock_vobiz_client.create_call.return_value = VobizCallCreationResult(
            call_uuid="vobiz-call-001", raw_response={"request_uuid": "vobiz-call-001"}
        )
        mock_vobiz_client.hangup_call.return_value = True

        with patch.dict(os.environ, _vobiz_env(), clear=False), patch.object(
            server, "_create_vobiz_client", return_value=mock_vobiz_client
        ):
            created = self.client.post(
                "/api/telephony/vobiz/call",
                headers=_TEST_PIN_HEADERS,
                json={
                    "to": "98765-43210",
                    "persona": "lamborghini-concierge",
                    "engine": "live",
                    "model": "gemini-3.8-live",
                    "voice": "Puck",
                    "noise_lane": "split_lane",
                    "denoiser": "dpdfnet",
                    "caller_name": "Aarav",
                },
            )
            self.assertEqual(created.status_code, 200)
            cdata = created.json()
            sid = cdata["session_id"]
            self.assertEqual(cdata["call_uuid"], "vobiz-call-001")
            self.assertEqual(cdata["status"], "ringing")
            self.assertEqual(cdata["to"], "+919876543210")
            self.assertEqual(cdata["from"], "+918045678900")
            self.assertEqual(cdata["persona"], "lamborghini-concierge")
            self.assertEqual(cdata["engine"], "live")
            self.assertEqual(cdata["noise_lane"], "split_lane")

            # Active call count incremented
            self.assertEqual(self.client.get("/api/telephony/vobiz/status").json()["active_calls"], 1)

            # GET /calls/{session_id} returns state and does NOT expose token
            state_resp = self.client.get(
                f"/api/telephony/vobiz/calls/{sid}", headers=_TEST_PIN_HEADERS
            )
            self.assertEqual(state_resp.status_code, 200)
            sdata = state_resp.json()
            self.assertEqual(sdata["status"], "ringing")
            self.assertNotIn("token", sdata)
            self.assertIsNotNone(sdata["started_at"])
            self.assertIsNone(sdata["ended_at"])
            self.assertEqual(
                self.client.get(
                    "/api/telephony/vobiz/calls/does-not-exist", headers=_TEST_PIN_HEADERS
                ).status_code,
                404,
            )

            # Extract signed answer_url passed to VobizClient.create_call()
            call_kwargs = mock_vobiz_client.create_call.call_args.kwargs
            parsed_ans = urlparse(call_kwargs["answer_url"])
            ans_qs = parse_qs(parsed_ans.query)
            token = ans_qs["token"][0]

            # Invalid token on /answer rejected with 403
            self.assertEqual(
                self.client.post(f"/api/telephony/vobiz/answer?session_id={sid}&token=wrong").status_code,
                403,
            )
            self.assertEqual(
                self.client.get(f"/api/telephony/vobiz/answer?session_id={sid}").status_code,
                403,
            )

            # Valid POST & GET /answer return properly escaped VobizXML
            for method in ("post", "get"):
                ans_resp = getattr(self.client, method)(
                    f"/api/telephony/vobiz/answer?session_id={sid}&token={token}"
                )
                self.assertEqual(ans_resp.status_code, 200)
                self.assertIn("application/xml", ans_resp.headers["content-type"])
                self.assertIn("&amp;token=", ans_resp.text)
                xml_root = ET.fromstring(ans_resp.text)
                stream_el = xml_root.find("Stream")
                self.assertEqual(stream_el.attrib["contentType"], "audio/x-l16;rate=16000")
                self.assertTrue(stream_el.text.startswith("wss://voice.example.in/ws/vobiz?"))

            # DELETE /calls/{session_id} calls VobizClient.hangup_call and marks ended
            del_resp = self.client.delete(
                f"/api/telephony/vobiz/calls/{sid}", headers=_TEST_PIN_HEADERS
            )
            self.assertEqual(del_resp.status_code, 200)
            self.assertEqual(del_resp.json()["status"], "ended")
            self.assertIsNotNone(del_resp.json()["ended_at"])
            mock_vobiz_client.hangup_call.assert_awaited_once_with("vobiz-call-001")
            self.assertEqual(self.client.get("/api/telephony/vobiz/status").json()["active_calls"], 0)
            self.assertEqual(
                self.client.delete(
                    "/api/telephony/vobiz/calls/missing", headers=_TEST_PIN_HEADERS
                ).status_code,
                404,
            )

    def test_outbound_security_pin_allowlist_rate_limit_concurrency_and_cross_instance_hint(self):
        mock_vobiz_client = AsyncMock()
        mock_vobiz_client.create_call.return_value = VobizCallCreationResult(
            call_uuid="vobiz-sec-001", raw_response={"request_uuid": "vobiz-sec-001"}
        )

        # 1. Public base URL without VOBIZ_DIAL_PIN or with short (<12 char) PIN fails closed (503)
        for weak_pin in ("", "1234", "short-pin"):
            with patch.dict(os.environ, _vobiz_env(VOBIZ_DIAL_PIN=weak_pin), clear=False):
                status = self.client.get("/api/telephony/vobiz/status").json()
                self.assertFalse(status["ready_for_outbound"])
                self.assertIn("VOBIZ_DIAL_PIN", status["missing"])
                resp = self.client.post("/api/telephony/vobiz/call", json={"to": "+919876543210"})
                self.assertEqual(resp.status_code, 503)

        # 1b. Repeated wrong-PIN attempts trigger 429 lockout even if leftmost X-Forwarded-For is spoofed
        with patch.dict(os.environ, _vobiz_env(), clear=False), patch.object(
            server, "_create_vobiz_client", return_value=mock_vobiz_client
        ):
            codes = []
            for idx in range(12):
                r = self.client.post(
                    "/api/telephony/vobiz/call",
                    headers={
                        "X-Vobiz-Pin": f"wrong-guess-{idx}",
                        "X-Forwarded-For": f"10.0.0.{idx}, 203.0.113.55",
                    },
                    json={"to": "+919876543210"},
                )
                codes.append(r.status_code)
            self.assertIn(429, codes)
            self.assertEqual(codes[-1], 429)
            # Even right PIN from locked-out IP returns 429 until window clears
            self.assertEqual(
                self.client.post(
                    "/api/telephony/vobiz/call",
                    headers={
                        "X-Vobiz-Pin": "TEST_DIAL_PIN_99",
                        "X-Forwarded-For": "198.51.100.9, 203.0.113.55",
                    },
                    json={"to": "+919876543210"},
                ).status_code,
                429,
            )
            get_call_store().clear()

        # 2. Missing/wrong X-Vobiz-Pin -> 403; non-+91 international/premium -> 403
        with patch.dict(
            os.environ,
            _vobiz_env(
                VOBIZ_MAX_CONCURRENT_CALLS="2",
                VOBIZ_RATE_LIMIT_PER_IP="3",
                VOBIZ_RATE_LIMIT_PER_NUMBER="2",
            ),
            clear=False,
        ), patch.object(server, "_create_vobiz_client", return_value=mock_vobiz_client):
            self.assertEqual(
                self.client.post("/api/telephony/vobiz/call", json={"to": "+919876543210"}).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    "/api/telephony/vobiz/call",
                    headers={"X-Vobiz-Pin": "wrong-pin"},
                    json={"to": "+919876543210"},
                ).status_code,
                403,
            )
            for blocked in ("+19005550100", "+447700900000", "+882123456789"):
                r = self.client.post(
                    "/api/telephony/vobiz/call",
                    headers=_TEST_PIN_HEADERS,
                    json={"to": blocked},
                )
                self.assertEqual(r.status_code, 403)
            mock_vobiz_client.create_call.assert_not_awaited()

            # 3. Concurrency cap (2) enforced with 429 on 3rd concurrent call
            r1 = self.client.post(
                "/api/telephony/vobiz/call",
                headers=_TEST_PIN_HEADERS,
                json={
                    "to": "+919876543210",
                    "persona": "debt-collector",
                    "tone": "signature",
                    "language": "hi-IN",
                    "voice": "Gemini-Clone-Female",
                    "ambient_sound": "office",
                    "ambient_volume": 0.15,
                    "ambient_typing_on_tools": True,
                    "expressive": False,
                },
            )
            r2 = self.client.post(
                "/api/telephony/vobiz/call",
                headers=_TEST_PIN_HEADERS,
                json={"to": "+919876543211"},
            )
            r3 = self.client.post(
                "/api/telephony/vobiz/call",
                headers=_TEST_PIN_HEADERS,
                json={"to": "+919876543212"},
            )
            self.assertEqual((r1.status_code, r2.status_code, r3.status_code), (200, 200, 429))
            self.assertIs(get_call_store().get(r1.json()["session_id"]).expressive, False)
            self.assertIs(get_call_store().get(r2.json()["session_id"]).expressive, True)

            # GET/DELETE also enforce X-Vobiz-Pin
            sid1 = r1.json()["session_id"]
            self.assertEqual(self.client.get(f"/api/telephony/vobiz/calls/{sid1}").status_code, 403)
            self.assertEqual(self.client.delete(f"/api/telephony/vobiz/calls/{sid1}").status_code, 403)

            # 4. Cross-instance simulation: clear in-memory store (simulating a second Cloud Run container!)
            # and verify /answer + /ws/vobiz still hydrate seamlessly from the signed HMAC hint.
            answer_url = mock_vobiz_client.create_call.call_args_list[0].kwargs["answer_url"]
            parsed_ans = urlparse(answer_url)
            get_call_store().clear()
            self.assertIsNone(get_call_store().get(sid1))

            ans = self.client.post(f"{parsed_ans.path}?{parsed_ans.query}")
            self.assertEqual(ans.status_code, 200)
            ws_url = ET.fromstring(ans.text).find("Stream").text
            self.assertIn("hint=", ws_url)
            hydrated = get_call_store().get(sid1)
            self.assertIsNotNone(hydrated)
            self.assertEqual(hydrated.persona, "debt-collector")
            self.assertEqual(hydrated.tone, "signature")
            self.assertEqual(hydrated.language, "hi-IN")
            self.assertEqual(hydrated.voice, "Gemini-Clone-Female")
            self.assertEqual(hydrated.ambient_sound, "office")
            self.assertAlmostEqual(hydrated.ambient_volume, 0.15)
            self.assertTrue(hydrated.ambient_typing_on_tools)
            self.assertIs(hydrated.expressive, False)
            self.assertEqual(hydrated.noise_lane, "split_lane")

            # Tampered hint is rejected when store is empty
            get_call_store().clear()
            bad_ans = self.client.post(
                f"{parsed_ans.path}?{parsed_ans.query[:-4]}AAAA"
            )
            self.assertEqual(bad_ans.status_code, 403)

            # 5. Stale ringing session expires automatically when older than ringing_ttl_secs
            get_call_store().clear()
            cfg = VobizConfig.from_env()
            stale = get_call_store().create(
                signing_secret=cfg.signing_secret,
                direction="outbound",
                to_number="+919876543210",
                from_number=cfg.from_number,
                persona="ai-companion",
                engine="live",
                noise_lane="split_lane",
                pipeline_noise_lane="split",
                denoiser="dpdfnet",
            )
            stale.created_monotonic -= 500.0
            self.assertEqual(get_call_store().active_count(), 0)
            self.assertEqual(get_call_store().get(stale.session_id).status, "ended")

    def test_inbound_answer_auth_and_hangup_webhook(self):
        # Inbound rejected by default
        with patch.dict(os.environ, _vobiz_env(VOBIZ_ALLOW_INBOUND="false", VOBIZ_WEBHOOK_TOKEN=""), clear=False):
            self.assertEqual(self.client.post("/api/telephony/vobiz/answer").status_code, 403)

        # Inbound rejected on public URL even with VOBIZ_ALLOW_INBOUND=true unless VOBIZ_WEBHOOK_TOKEN matches
        with patch.dict(
            os.environ,
            _vobiz_env(VOBIZ_ALLOW_INBOUND="true", VOBIZ_WEBHOOK_TOKEN=""),
            clear=False,
        ):
            self.assertEqual(self.client.get("/api/telephony/vobiz/answer").status_code, 403)

        # Inbound allowed on localhost loopback when VOBIZ_ALLOW_INBOUND=true
        with patch.dict(
            os.environ,
            _vobiz_env(
                VOBIZ_PUBLIC_BASE_URL="http://127.0.0.1:7862",
                VOBIZ_ALLOW_INBOUND="true",
                VOBIZ_WEBHOOK_TOKEN="",
            ),
            clear=False,
        ):
            open_in = self.client.get("/api/telephony/vobiz/answer")
            self.assertEqual(open_in.status_code, 200)
            self.assertIn("application/xml", open_in.headers["content-type"])
            open_stream_url = ET.fromstring(open_in.text).find("Stream").text
            open_sid = parse_qs(urlparse(open_stream_url).query)["session_id"][0]
            self.assertEqual(get_call_store().get(open_sid).noise_lane, "split_lane")

        # Inbound allowed with matching VOBIZ_WEBHOOK_TOKEN
        with patch.dict(
            os.environ,
            _vobiz_env(VOBIZ_ALLOW_INBOUND="false", VOBIZ_WEBHOOK_TOKEN="wh-secret-99"),
            clear=False,
        ):
            self.assertEqual(
                self.client.get("/api/telephony/vobiz/answer?token=wrong").status_code, 403
            )
            ok = self.client.post(
                "/api/telephony/vobiz/answer?token=wh-secret-99",
                content="CallUUID=in-uuid-1&From=%2B919800000001&To=%2B918045678900",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(ok.status_code, 200)
            stream_url = ET.fromstring(ok.text).find("Stream").text
            qs = parse_qs(urlparse(stream_url).query)
            sid = qs["session_id"][0]
            tok = qs["token"][0]
            session = get_call_store().get(sid)
            self.assertIsNotNone(session)
            self.assertEqual(session.engine, "live")
            self.assertEqual(session.noise_lane, "split_lane")
            self.assertEqual(session.pipeline_noise_lane, "split")
            self.assertEqual(session.call_uuid, "in-uuid-1")

            # Hangup rejects wrong token, accepts valid token (POST & GET)
            self.assertEqual(
                self.client.post(f"/api/telephony/vobiz/hangup?session_id={sid}&token=bad").status_code,
                403,
            )
            hg = self.client.get(f"/api/telephony/vobiz/hangup?session_id={sid}&token={tok}")
            self.assertEqual(hg.status_code, 200)
            self.assertEqual(get_call_store().get(sid).status, "ended")

    def test_ws_vobiz_auth_timeout_and_pipeline_dispatch_live_and_cascade(self):
        # 1. Invalid token -> rejected with close code 1008
        with self.assertRaises(WebSocketDisconnect) as exc_info:
            with self.client.websocket_connect("/ws/vobiz?session_id=nope&token=bad") as ws:
                ws.receive_text()
        self.assertEqual(exc_info.exception.code, 1008)

        # 2. Timeout waiting for start event marks session failed and closes 1008
        with patch.dict(os.environ, _vobiz_env(VOBIZ_START_EVENT_TIMEOUT_SECS="0.15"), clear=False):
            cfg = VobizConfig.from_env()
            sess = get_call_store().create(
                signing_secret=cfg.signing_secret,
                direction="outbound",
                to_number="+919876543210",
                from_number=cfg.from_number,
                persona="ai-companion",
                engine="live",
                noise_lane="split_lane",
                pipeline_noise_lane="split",
                denoiser="dpdfnet",
            )
            with self.assertRaises(WebSocketDisconnect) as timeout_exc:
                with self.client.websocket_connect(
                    f"/ws/vobiz?session_id={sess.session_id}&token={sess.token}"
                ) as ws:
                    ws.receive_text()
            self.assertEqual(timeout_exc.exception.code, 1008)
            failed_sess = get_call_store().get(sess.session_id)
            self.assertEqual(failed_sess.status, "failed")
            self.assertIn("start event", failed_sess.error)

        # 3. Valid Live & Cascade sessions receive VobizFrameSerializer + Split-Lane DPDFNet + telephony_mode=True
        for engine, expected_bot_type in (("live", "gemini-live"), ("cascade", "tts-llm-stt")):
            with self.subTest(engine=engine):
                with patch.dict(os.environ, _vobiz_env(), clear=False):
                    cfg = VobizConfig.from_env()
                    sess = get_call_store().create(
                        signing_secret=cfg.signing_secret,
                        direction="outbound",
                        to_number="+919876543210",
                        from_number=cfg.from_number,
                        persona="travel-concierge",
                        engine=engine,
                        noise_lane="split_lane",
                        pipeline_noise_lane="split",
                        denoiser="dpdfnet",
                        model="gemini-3.8-live" if engine == "live" else "gemini-3.5-flash-lite",
                        voice="Puck",
                    )
                    captured_call: dict = {}

                    async def fake_runner(websocket, **kwargs):
                        captured_call["kwargs"] = kwargs
                        captured_call["status_during_call"] = get_call_store().get(sess.session_id).status

                    with patch.object(server, "load_pipeline", return_value=fake_runner) as mock_load:
                        with self.client.websocket_connect(
                            f"/ws/vobiz?session_id={sess.session_id}&token={sess.token}"
                        ) as ws:
                            # Harmless pre-start handshake event is skipped cleanly before start
                            ws.send_text(json.dumps({"event": "connected"}))
                            ws.send_text(
                                json.dumps({
                                    "event": "start",
                                    "streamId": f"stream-{engine}",
                                    "callId": f"call-{engine}",
                                    "mediaFormat": {
                                        "encoding": "audio/x-l16",
                                        "sampleRate": 16000,
                                        "channels": 1,
                                    },
                                })
                            )

                    mock_load.assert_called_once_with(expected_bot_type)
                    self.assertEqual(captured_call["status_during_call"], "connected")
                    kw = captured_call["kwargs"]
                    self.assertTrue(kw["telephony_mode"])
                    self.assertEqual(kw["noise_lane"], "split")
                    self.assertEqual(kw["denoiser"], "dpdfnet")
                    serializer = kw["transport_serializer"]
                    self.assertEqual(serializer.stream_id, f"stream-{engine}")
                    self.assertEqual(serializer.call_id, f"call-{engine}")
                    self.assertEqual(serializer.inbound_encoding, VOBIZ_AUDIO_ENCODING_L16)
                    self.assertEqual(serializer.inbound_sample_rate, 16000)
                    self.assertEqual(serializer.outbound_sample_rate, 24000)
                    self.assertEqual(get_call_store().get(sess.session_id).status, "ended")

                    # Reconnecting with an ended session token is rejected with 1008
                    with self.assertRaises(WebSocketDisconnect) as reuse_exc:
                        with self.client.websocket_connect(
                            f"/ws/vobiz?session_id={sess.session_id}&token={sess.token}"
                        ) as ws:
                            ws.receive_text()
                    self.assertEqual(reuse_exc.exception.code, 1008)

    def test_pipeline_signatures_and_transport_wire_roundtrip(self):
        import agent
        import agent_live
        from pipecat.frames.frames import (
            EndFrame,
            OutputAudioRawFrame,
            OutputTransportMessageFrame,
        )
        from pipecat.pipeline.pipeline import Pipeline
        from pipecat.pipeline.runner import PipelineRunner
        from pipecat.pipeline.task import PipelineParams, PipelineTask
        from pipecat.transports.websocket.fastapi import (
            FastAPIWebsocketParams,
            FastAPIWebsocketTransport,
        )
        from vobiz_telephony import VobizFrameSerializer

        for fn in (agent_live.run_agent_live, agent.run_agent):
            sig = inspect.signature(fn)
            self.assertIn("transport_serializer", sig.parameters)
            self.assertIsNone(sig.parameters["transport_serializer"].default)
            self.assertIn("telephony_mode", sig.parameters)
            self.assertIs(sig.parameters["telephony_mode"].default, False)

        # End-to-end Pipecat FastAPIWebsocketTransport + VobizFrameSerializer wire check
        from pipecat.frames.frames import Frame, InputAudioRawFrame
        from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

        mini_app = FastAPI()
        pcm16k = _sine_pcm16(16000, 0.04)
        pcm24k = _sine_pcm16(24000, 0.04)
        captured_inbound: list[InputAudioRawFrame] = []

        class _InboundTap(FrameProcessor):
            async def process_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
                await super().process_frame(frame, direction)
                if isinstance(frame, InputAudioRawFrame):
                    captured_inbound.append(frame)
                    # Browser-only RTVI frame must NOT reach Vobiz WS
                    await self.push_frame(
                        OutputTransportMessageFrame(
                            message={"label": "rtvi-ai", "type": "server-message", "data": {"x": 1}}
                        )
                    )
                    # Audio frame MUST reach Vobiz WS as playAudio JSON
                    await self.push_frame(
                        OutputAudioRawFrame(audio=pcm24k, sample_rate=24000, num_channels=1)
                    )
                    return
                await self.push_frame(frame, direction)

        @mini_app.websocket("/ws-vobiz-probe")
        async def ws_probe(websocket: WebSocket):
            await websocket.accept()
            serializer = VobizFrameSerializer(
                stream_id="probe-stream",
                params=VobizFrameSerializer.InputParams(auto_hang_up=False),
            )
            transport = FastAPIWebsocketTransport(
                websocket,
                params=FastAPIWebsocketParams(
                    audio_in_enabled=True,
                    audio_out_enabled=True,
                    audio_in_sample_rate=16000,
                    audio_out_sample_rate=24000,
                    add_wav_header=False,
                    serializer=serializer,
                    allowed_origins=[],
                ),
            )
            pipeline = Pipeline([transport.input(), _InboundTap(), transport.output()])
            task = PipelineTask(
                pipeline,
                params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=24000),
            )

            @transport.event_handler("on_client_disconnected")
            async def on_disconnected(_t, _c):
                await task.cancel()

            await PipelineRunner(handle_sigint=False).run(task)

        with TestClient(mini_app) as mini_client:
            with mini_client.websocket_connect("/ws-vobiz-probe") as ws:
                ws.send_text(
                    json.dumps({
                        "event": "media",
                        "media": {"payload": base64.b64encode(pcm16k).decode("ascii")},
                    })
                )
                raw_msg = ws.receive_text()
                payload = json.loads(raw_msg)
                self.assertEqual(payload["event"], "playAudio")
                self.assertEqual(payload["streamId"], "probe-stream")
                self.assertEqual(payload["media"]["contentType"], "audio/x-l16")
                self.assertEqual(payload["media"]["sampleRate"], 24000)
                self.assertEqual(base64.b64decode(payload["media"]["payload"]), pcm24k)

        self.assertEqual(len(captured_inbound), 1)
        self.assertEqual(captured_inbound[0].sample_rate, 16000)
        self.assertEqual(captured_inbound[0].audio, pcm16k)

    def test_telephony_pipeline_task_delivers_start_trigger_without_rtvi_drop(self):
        """Regression: PipelineTask(enable_rtvi=False) must deliver start_trigger to StartTriggerProcessor.

        With enable_rtvi=True (Pipecat default), RTVIProcessor intercepts non-rtvi-ai
        InputTransportMessageFrame(message={'type': 'start_trigger'}) and drops it,
        leaving GeminiLiveLLMService._ready_for_realtime_input=False and causing silent calls.
        """
        from pipecat.frames.frames import (
            EndFrame,
            InputTransportMessageFrame,
            LLMMessagesAppendFrame,
            LLMRunFrame,
        )
        from pipecat.pipeline.pipeline import Pipeline
        from pipecat.pipeline.runner import PipelineRunner
        from pipecat.pipeline.task import PipelineParams, PipelineTask
        from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

        import agent
        import agent_live

        # Verify source wiring in both Live and Cascade pipelines passes enable_rtvi=not telephony_mode
        self.assertIn("enable_rtvi=not telephony_mode", inspect.getsource(agent_live._run_agent_live_session))
        self.assertIn("enable_rtvi=not telephony_mode", inspect.getsource(agent.run_agent))

        async def _run_probe(processor_factory):
            seen: list[object] = []

            class _Sink(FrameProcessor):
                async def process_frame(self, frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
                    await super().process_frame(frame, direction)
                    seen.append(frame)
                    await self.push_frame(frame, direction)

            proc = processor_factory()
            pipeline = Pipeline([proc, _Sink()])
            task = PipelineTask(
                pipeline,
                enable_rtvi=False,
                params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=24000),
            )

            async def _drive():
                await task.queue_frame(InputTransportMessageFrame(message={"type": "start_trigger"}))
                await asyncio.sleep(0.05)
                await task.queue_frame(EndFrame())

            await asyncio.gather(PipelineRunner(handle_sigint=False).run(task), _drive())
            return seen, proc

        live_frames, live_proc = asyncio.run(
            _run_probe(lambda: agent_live.StartTriggerProcessor(language="en-US", gate_mic_on_greeting=False))
        )
        self.assertTrue(live_proc.triggered)
        self.assertTrue(any(isinstance(f, LLMMessagesAppendFrame) for f in live_frames))
        self.assertTrue(any(isinstance(f, LLMRunFrame) for f in live_frames))

        cascade_frames, cascade_proc = asyncio.run(
            _run_probe(lambda: agent.StartTriggerProcessor(context=None, context_aggregator=None, skip_stt=False))
        )
        self.assertTrue(cascade_proc.triggered)
        self.assertTrue(any(isinstance(f, LLMRunFrame) for f in cascade_frames))


if __name__ == "__main__":
    unittest.main()

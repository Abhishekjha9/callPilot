import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlsplit
from uuid import uuid4
from xml.etree.ElementTree import fromstring

import httpx
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.app import vobiz_gateway, vobiz_voice
from backend.tests.test_tenancy import TenancyBase, agent_body


class VobizVoiceTests(TenancyBase):
    def setUp(self):
        super().setUp()
        self.browser = self.client()
        self.org = self.signup(self.browser, "voice@a.test", "Voice A")["organization"]["id"]
        self.agent = self.browser.post("/api/agents", json=agent_body("Phone test")).raise_for_status().json()["id"]
        self.contact = self.browser.post("/api/outbound/contacts", json={"extension": "3001"}).raise_for_status().json()["id"]
        env = patch.dict("os.environ", {
            "CALLPILOT_VOBIZ_VOICE_ENABLED": "1", "CALLPILOT_VOBIZ_VOICE_NETWORK_VERIFIED": "1",
            "CALLPILOT_VOBIZ_VOICE_ORGANIZATION_ID": self.org, "CALLPILOT_MAX_CONCURRENT_CALLS": "1",
            "VOBIZ_AUTH_ID": "MA_test", "VOBIZ_AUTH_TOKEN": "test",
            "VOBIZ_SIP_CALLER_ID": "+919999000001", "VOBIZ_SIP_TEST_RECIPIENT": "+919999000002",
            "VOBIZ_VOICE_PUBLIC_URL": "https://voice.example.test", "VOBIZ_VOICE_CALLBACK_SECRET": "a" * 32,
            "VOBIZ_VOICE_LIVEKIT_URL": "ws://127.0.0.1:17901", "VOBIZ_VOICE_LIVEKIT_API_KEY": "test",
            "VOBIZ_VOICE_LIVEKIT_API_SECRET": "b" * 32,
        })
        env.start()
        self.addCleanup(env.stop)
        self.cfg = vobiz_voice.configuration(self.org)
        self.carrier_id, self.stream_id = str(uuid4()), str(uuid4())
        self.http = MagicMock()
        self.http.__aenter__.return_value = self.http
        self.http.post = AsyncMock(return_value=SimpleNamespace(
            status_code=200, raise_for_status=lambda: None, json=lambda: {"request_uuid": self.carrier_id}))
        for target, replacement in (("client", MagicMock(return_value=self.http)), ("check_gateway", AsyncMock())):
            patched = patch.object(vobiz_voice, target, replacement)
            patched.start()
            self.addCleanup(patched.stop)
        self.payload = {"contact_id": self.contact, "agent_id": self.agent, "request_id": str(uuid4()),
                        "confirm_real_call": True, "recipient": "+919999000003"}

    def start_call(self):
        return self.browser.post("/api/outbound/voice/start", json=self.payload).raise_for_status().json()["call_id"]

    def path(self, kind, call_id):
        return urlsplit(vobiz_voice.callback_url(self.cfg, kind, call_id)).path

    def test_manual_dial_is_allowlisted_bounded_and_idempotent(self):
        call_id = self.start_call()
        self.assertEqual(self.start_call(), call_id)
        self.http.post.assert_awaited_once()
        body = self.http.post.await_args.kwargs["json"]
        self.assertEqual((body["to"], body["time_limit"], body["ring_timeout"]), ("+919999000002", 45, 25))
        self.assertFalse(any("record" in key for key in body))
        other = self.client()
        self.signup(other, "voice@b.test", "Voice B")
        self.assertIsNone(other.get("/api/outbound/voice/current").json())
        self.assertEqual(other.post(f"/api/outbound/voice/calls/{call_id}/hangup").status_code, 403)
        with patch.dict("os.environ", {"CALLPILOT_VOBIZ_VOICE_NETWORK_VERIFIED": "0"}):
            self.assertEqual(self.start_call(), call_id)  # legacy SIP flag is irrelevant to direct Voice API
        self.http.post.assert_awaited_once()

    def test_uncertain_origination_does_not_retry_and_blocks_another_call(self):
        self.http.post.side_effect = httpx.ReadTimeout("synthetic")
        next_contact = self.browser.post("/api/outbound/contacts", json={"extension": "3002"}).raise_for_status().json()
        call_id = self.start_call()
        self.assertEqual(self.start_call(), call_id)
        self.assertEqual(self.browser.get("/api/outbound/voice/current").json()["reason"], "voice_uncertain")
        self.assertEqual(self.browser.post("/api/outbound/voice/start", json={
            **self.payload, "request_id": str(uuid4()), "contact_id": next_contact["id"]}).status_code, 409)
        self.http.post.assert_awaited_once()

    def test_callback_and_websocket_authentication_and_cleanup(self):
        call_id = self.start_call()
        fields = {"CallUUID": self.carrier_id, "From": self.cfg.caller.lstrip("+"), "To": self.cfg.recipient.lstrip("+")}
        begin = {"event": "start", "start": {"callId": self.carrier_id, "streamId": self.stream_id,
                 "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000}}}

        async def mocked_bridge(socket, cfg, call, stream_id, deadline):
            self.assertLessEqual(deadline, 45)
            inbound = await socket.receive_json()
            self.assertEqual(len(vobiz_gateway.decode_media(inbound, stream_id)), 320)

        # These endpoints intentionally do not exist on the private dashboard API.
        self.assertEqual(self.browser.post(self.path("answer", call_id), data=fields).status_code, 404)
        with TestClient(vobiz_gateway.app) as gateway, \
                patch.object(vobiz_gateway, "bridge", side_effect=mocked_bridge) as bridge, \
                patch.object(vobiz_gateway, "hangup_carrier", new_callable=AsyncMock) as hangup:
            self.assertEqual(gateway.post(self.path("answer", call_id) + "x", data=fields).status_code, 404)
            self.assertEqual(gateway.post(self.path("answer", call_id), data={**fields, "To": "wrong"}).status_code, 403)
            self.assertEqual(gateway.post(self.path("ring", call_id), data=fields).status_code, 204)
            xml = gateway.post(self.path("answer", call_id), data=fields).raise_for_status().content
            stream = fromstring(xml).find("Stream")
            self.assertEqual((stream.attrib["maxRetries"], stream.attrib["streamTimeout"]), ("0", "45"))
            self.assertEqual(stream.text, vobiz_voice.callback_url(self.cfg, "media", call_id))
            with self.assertRaises(WebSocketDisconnect):
                with gateway.websocket_connect(self.path("media", call_id) + "x"):
                    pass
            with gateway.websocket_connect(self.path("media", call_id)) as socket:
                socket.send_json(begin)
                socket.send_json({"event": "media", "streamId": self.stream_id,
                                  "media": {"payload": base64.b64encode(b"\xff" * 160).decode()}})
                self.assertEqual(gateway.post(self.path("hangup", call_id), data=fields).status_code, 204)
                self.assertEqual(socket.receive()["code"], 1000)
            bridge.assert_awaited_once()
            hangup.assert_not_awaited()
        self.assertEqual(self.browser.get("/api/outbound/voice/current").json()["status"], "completed")
        self.assertEqual(self.browser.get("/api/outbound").json()["contacts"][0]["status"], "completed")

    def test_media_bridge_publishes_phone_pcm_dispatches_and_plays_mulaw(self):
        import asyncio
        from livekit import rtc

        async def exercise():
            room = MagicMock()
            callbacks = {}
            room.on.side_effect = lambda event: lambda handler: callbacks.setdefault(event, handler)
            room.connect, room.disconnect = AsyncMock(), AsyncMock()
            room.local_participant.publish_track = AsyncMock()
            source = MagicMock()
            source.capture_frame, source.aclose = AsyncMock(), AsyncMock()
            frame = rtc.AudioFrame(b"\x11\x01" * 160, 8000, 1, 160)
            output = MagicMock()
            output.__aiter__.return_value = [SimpleNamespace(frame=frame)]
            output.aclose = AsyncMock()
            carrier = MagicMock()
            carrier.__aenter__.return_value = carrier

            async def dispatch(_):
                callbacks["track_subscribed"](SimpleNamespace(kind=rtc.TrackKind.KIND_AUDIO), None, None)

            carrier.agent_dispatch.create_dispatch = AsyncMock(side_effect=dispatch)
            socket = MagicMock()
            socket.send_json = AsyncMock()
            delivered = asyncio.Event()
            receiving = False

            async def receive():
                nonlocal receiving
                if not receiving:
                    receiving = True
                    return {"event": "media", "streamId": self.stream_id,
                            "media": {"payload": base64.b64encode(b"\xff" * 160).decode()}}
                await delivered.wait()
                raise WebSocketDisconnect()

            async def send(_):
                delivered.set()
                await asyncio.sleep(0)

            socket.receive_json = AsyncMock(side_effect=receive)
            socket.send_json = AsyncMock(side_effect=send)
            call = SimpleNamespace(participant_identity="caller-synthetic", livekit_room_name="synthetic")
            with patch.object(vobiz_gateway.rtc, "Room", return_value=room), \
                    patch.object(vobiz_gateway.rtc, "AudioSource", return_value=source), \
                    patch.object(vobiz_gateway.rtc, "AudioStream", return_value=output), \
                    patch.object(vobiz_gateway.rtc.LocalAudioTrack, "create_audio_track"), \
                    patch.object(vobiz_gateway, "provider", return_value=carrier):
                try:
                    await vobiz_gateway.bridge(socket, self.cfg, call, self.stream_id, 5)
                except WebSocketDisconnect:
                    pass
            carrier.agent_dispatch.create_dispatch.assert_awaited_once()
            source.capture_frame.assert_awaited_once()
            self.assertEqual(source.capture_frame.await_args.args[0].sample_rate, 8000)
            packet = socket.send_json.await_args.args[0]
            self.assertEqual(packet["event"], "playAudio")
            self.assertEqual(packet["media"]["contentType"], "audio/x-mulaw")
            self.assertEqual(len(base64.b64decode(packet["media"]["payload"])), 160)
            room.disconnect.assert_awaited_once()
            source.aclose.assert_awaited_once()

        asyncio.run(exercise())

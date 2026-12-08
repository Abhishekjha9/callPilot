"""One sandbox Teler call through the private CallPilot voice node."""
import asyncio
import audioop
import base64
import hashlib
import hmac
import os
import time
from dataclasses import dataclass
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from livekit import api, rtc
from sqlalchemy import select

from .agents import snapshot
from .call_sessions import AGENT_NAME, admit, save_call
from .models import ALEX_ID, DEFAULT_ORG_ID, Call, Transcript
from .lifecycle import close_call, OPEN
from .sip_outbound import provider
from .vobiz_voice import gateway_settings

router = APIRouter()
API = "https://api.frejun.ai/api/v1"
MAX_SECONDS = 45
active_call = None
call_lock = asyncio.Lock()


@dataclass
class SandboxCall:
    id: str | None
    nonce: str
    started: float
    media_claimed: bool = False
    inbound_frames: int = 0
    outbound_frames: int = 0
    state: str = "pending"
    reason: str = ""
    local_id: str | None = None
    flow_response: dict | None = None
    websocket_connected: bool = False


def settings():
    key = os.getenv("TELER_API_KEY", "")
    caller = os.getenv("TELER_FROM_NUMBER", "")
    recipient = os.getenv("TELER_TO_NUMBER", "")
    secret = os.getenv("TELER_WEBHOOK_SECRET", "")
    public = os.getenv("VOBIZ_VOICE_PUBLIC_URL", "").rstrip("/")
    if not all((key, caller, recipient, secret, public.startswith("https://"))):
        raise HTTPException(503, "Teler sandbox configuration is incomplete.")
    return key, caller, recipient, secret, public


def proof(secret, nonce, kind):
    return hmac.new(secret.encode(), f"{nonce}:{kind}".encode(), hashlib.sha256).hexdigest()


def verify_webhook(request, body, secret):
    timestamp = request.headers.get("x-teler-timestamp", "")
    signature = request.headers.get("x-teler-signature", "")
    try:
        fresh = abs(time.time() - int(timestamp)) <= 300
    except ValueError:
        fresh = False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    if not fresh or not hmac.compare_digest(signature, expected):
        raise HTTPException(401, "Invalid Teler signature.")


@router.post("/teler/incoming")
async def incoming(request: Request):
    _, _, _, secret, _ = settings()
    verify_webhook(request, await request.body(), secret)
    return {"action": "hangup"}


async def carrier_hangup(call_id, reason):
    key, *_ = settings()
    async with httpx.AsyncClient(timeout=8) as client:
        await client.post(f"{API}/voice/calls/{call_id}/hangup",
                          headers={"x-api-key": key, "Idempotency-Key": f"callpilot-{call_id}-{reason}"},
                          json={"reason": reason})


async def hard_limit(call):
    await asyncio.sleep(MAX_SECONDS)
    if call.id and call.state not in {"call.completed", "call.failed"}:
        call.reason = "MAX_DURATION"
        try:
            await carrier_hangup(call.id, "MAX_DURATION")
        except httpx.HTTPError:
            pass


def telephone_test_config(config):
    config["max_duration_seconds"] = min(config["max_duration_seconds"], MAX_SECONDS)
    config["greeting"] = "Hi, I'm Alex, your voice assistant. How can I help?"
    config["system_prompt"] = (
        "You are Alex, Vertexx Studio's English-speaking telephone voice assistant. "
        "Vertexx Studio offers websites, UI/UX design, and business automation. "
        "Respond in plain speech, with at most 15 words per reply. "
        "Answer directly, then ask at most one short, natural question. "
        "If asked whether you are there, say yes. "
        "Avoid long business pitches and do not invent prices or commitments."
    )
    config["tools"] = []
    config["knowledge"] = {}
    config["scheduling"] = None
    return config


@router.post("/api/internal/teler/start")
async def start(request: Request):
    from .security import service_required
    service_required(request)
    global active_call
    key, caller, recipient, secret, public = settings()
    if os.getenv("CALLPILOT_TELER_ENABLED") != "1":
        raise HTTPException(503, "Teler calling is disabled.")
    async with call_lock:
        if active_call is not None:
            raise HTTPException(409, "The single Teler call has already been used.")
        call = SandboxCall(None, uuid4().hex, time.monotonic())
        active_call = call
    room_name = "callpilot-sip-voice-teler-" + call.nonce
    async with request.app.state.sessions.begin() as db:
        await admit(db, DEFAULT_ORG_ID)
        config = telephone_test_config(await snapshot(db, ALEX_ID, organization_id=DEFAULT_ORG_ID))
        local, _ = await save_call(db, DEFAULT_ORG_ID, ALEX_ID, config, room_name,
                                   "caller-teler-" + call.nonce, False)
        call.local_id = str(local.id)
    callback = f"{public}/teler/status/{call.nonce}/{proof(secret, call.nonce, 'status')}"
    flow = f"{public}/teler/flow/{call.nonce}/{proof(secret, call.nonce, 'flow')}"
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            response = await client.post(f"{API}/voice/calls/initiate",
                headers={"x-api-key": key, "Idempotency-Key": call.nonce},
                json={"from_number": caller, "to_number": recipient, "flow_url": flow,
                      "status_callback_url": callback, "record": False})
        call.state = "accepted" if response.status_code == 202 else "rejected"
        if response.status_code != 202:
            return {"status": "rejected", "provider_status": response.status_code, "provider_body": response.text[:1200]}
        call.id = response.json()["data"]["id"]
        asyncio.create_task(hard_limit(call))
        return {"status": "accepted", "call_id": call.id, "local_call_id": call.local_id}
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        call.state = "uncertain"
        raise HTTPException(502, f"Teler initiation outcome uncertain: {type(exc).__name__}") from None


@router.get("/api/internal/teler/current")
async def current(request: Request):
    from .security import service_required
    service_required(request)
    call = active_call
    if call is None:
        return None
    transcript = []
    if call.local_id:
        async with request.app.state.sessions() as db:
            rows = (await db.scalars(select(Transcript).where(Transcript.call_id == UUID(call.local_id))
                                     .order_by(Transcript.sequence_number))).all()
            transcript = [{"speaker": row.speaker, "text": row.content} for row in rows]
    return {"call_id": call.id, "state": call.state, "reason": call.reason,
            "flow_response": call.flow_response, "websocket_connected": call.websocket_connected,
            "incoming_audio_events": call.inbound_frames, "outgoing_audio_events": call.outbound_frames,
            "transcript": transcript}


@router.post("/teler/flow/{nonce}/{signature}")
async def flow(nonce: str, signature: str, request: Request):
    _, caller, recipient, secret, public = settings()
    call = active_call
    if not call or nonce != call.nonce or not hmac.compare_digest(signature, proof(secret, nonce, "flow")):
        raise HTTPException(404)
    payload = await request.json()
    if (payload.get("call_id") != call.id or payload.get("from_number") != caller
            or payload.get("to_number") != recipient or payload.get("direction") != "outbound"):
        raise HTTPException(403, "Call correlation failed.")
    call.flow_response = {"action": "stream", "ws_url": f"{public.replace('https://', 'wss://', 1)}/teler/media/{nonce}/{proof(secret, nonce, 'media')}",
                          "chunk_size": 40, "sample_rate": "8k"}
    return call.flow_response


@router.post("/teler/status/{nonce}/{signature}")
async def status(nonce: str, signature: str, request: Request):
    _, _, _, secret, _ = settings()
    call = active_call
    if not call or nonce != call.nonce or not hmac.compare_digest(signature, proof(secret, nonce, "status")):
        raise HTTPException(404)
    body = await request.body()
    verify_webhook(request, body, secret)
    payload = await request.json()
    if payload.get("call_id") == call.id:
        call.state = payload.get("type", call.state)
        call.reason = str(payload.get("data", {}).get("reason", call.reason))
        if call.state in {"call.completed", "call.failed"} and call.local_id:
            async with request.app.state.sessions.begin() as db:
                local = await db.get(Call, UUID(call.local_id), with_for_update=True)
                if local and local.status in OPEN:
                    await close_call(db, local, "completed" if call.state == "call.completed" else "failed",
                                     call.reason or "teler_ended")
    return {"ok": True}


@router.websocket("/teler/media/{nonce}/{signature}")
async def media(socket: WebSocket, nonce: str, signature: str):
    _, _, _, secret, _ = settings()
    call = active_call
    if (not call or nonce != call.nonce or call.media_claimed
            or not hmac.compare_digest(signature, proof(secret, nonce, "media"))):
        await socket.close(code=1008)
        return
    call.media_claimed = True
    await socket.accept()
    call.websocket_connected = True
    room = rtc.Room()
    source = rtc.AudioSource(8000, 1, queue_size_ms=100)
    track_queue = asyncio.Queue(maxsize=1)
    room_name = "callpilot-sip-voice-teler-" + nonce

    @room.on("track_subscribed")
    def subscribed(track, publication, participant):
        if track.kind == rtc.TrackKind.KIND_AUDIO and track_queue.empty():
            track_queue.put_nowait(track)

    rtc_settings, _ = gateway_settings()
    token = api.AccessToken(rtc_settings.key, rtc_settings.secret).with_identity("caller-teler-" + nonce).with_grants(
        api.VideoGrants(room_join=True, room=room_name, can_publish=True, can_subscribe=True)).to_jwt()
    try:
        async with asyncio.timeout(MAX_SECONDS):
            start = await socket.receive_json()
            if (start.get("type") != "start" or start.get("call_id") != call.id
                    or start.get("data") != {"encoding": "audio/l16", "sample_rate": 8000, "channels": 1}):
                raise ValueError("Unexpected Teler stream")
            stream_id = start["stream_id"]
            await room.connect(rtc_settings.url, token)
            await room.local_participant.publish_track(
                rtc.LocalAudioTrack.create_audio_track("phone", source),
                rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE),
            )
            async with provider(rtc_settings, failover=False) as client:
                await client.agent_dispatch.create_dispatch(
                    api.CreateAgentDispatchRequest(agent_name=AGENT_NAME, room=room_name))

            async def inbound():
                async for message in socket.iter_json():
                    if message.get("type") != "audio" or message.get("stream_id") != stream_id:
                        continue
                    pcm = base64.b64decode(message["data"]["audio_b64"], validate=True)
                    if not pcm or len(pcm) > 32000 or len(pcm) % 2:
                        raise ValueError("Invalid Teler audio")
                    call.inbound_frames += 1
                    await source.capture_frame(rtc.AudioFrame(pcm, 8000, 1, len(pcm) // 2))

            async def outbound():
                track = await asyncio.wait_for(track_queue.get(), 15)
                stream = rtc.AudioStream(track, sample_rate=8000, num_channels=1)
                packet = bytearray()
                preroll = bytearray()
                speaking = False
                primed = False
                quiet_samples = 0

                async def send_packet(pcm):
                    call.outbound_frames += 1
                    await socket.send_json({"type": "audio",
                        "audio_b64": base64.b64encode(pcm).decode("ascii"),
                        "chunk_id": str(call.outbound_frames)})

                try:
                    async for event in stream:
                        frame = event.frame
                        if frame.sample_rate != 8000 or frame.num_channels != 1:
                            raise ValueError("Unexpected LiveKit audio format")
                        pcm = bytes(frame.data)
                        if len(pcm) % 2:
                            raise ValueError("Misaligned LiveKit PCM")
                        loud = audioop.rms(pcm, 2) > 20
                        if not speaking:
                            preroll.extend(pcm)
                            del preroll[:-1600]  # retain 100 ms before speech starts
                            if not loud:
                                continue
                            packet.extend(preroll)
                            preroll.clear()
                            speaking = True
                        else:
                            packet.extend(pcm)
                        quiet_samples = 0 if loud else quiet_samples + len(pcm) // 2

                        # Match FreJun's 8,000-byte packets. Queue a second packet with
                        # the first to give playback 500 ms of headroom for WebSocket jitter.
                        if not primed and len(packet) >= 16000:
                            for _ in range(2):
                                await send_packet(bytes(packet[:8000]))
                                del packet[:8000]
                            primed = True
                        elif primed:
                            while len(packet) >= 8000:
                                await send_packet(bytes(packet[:8000]))
                                del packet[:8000]

                        if quiet_samples >= 4000:  # 500 ms of trailing silence
                            while packet:
                                await send_packet(bytes(packet[:8000]))
                                del packet[:8000]
                            speaking = primed = False
                            quiet_samples = 0
                            preroll.clear()
                    if packet:
                        await send_packet(bytes(packet))
                finally:
                    await stream.aclose()

            tasks = [asyncio.create_task(inbound()), asyncio.create_task(outbound())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except (TimeoutError, ValueError, WebSocketDisconnect):
        pass
    finally:
        await room.disconnect()
        await source.aclose()
        if call.id and call.state not in {"call.completed", "call.failed"}:
            try:
                await carrier_hangup(call.id, "AGENT_DONE")
            except httpx.HTTPError:
                pass
        await socket.close()

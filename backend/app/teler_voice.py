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
from pydantic import BaseModel
from livekit import api, rtc
from sqlalchemy import func, select

from .agents import snapshot
from .call_sessions import AGENT_NAME, admit, save_call
from .models import DEFAULT_ORG_ID, Call, Transcript, SandboxCampaign, SandboxCampaignTarget, SandboxDestination
from .sandbox_capabilities import eligible, normalize_e164, require_sandbox_key
from .lifecycle import close_call, OPEN
from .database import now
from .sip_outbound import provider
from .vobiz_voice import gateway_settings

router = APIRouter()
API = "https://api.frejun.ai/api/v1"
DEFAULT_MAX_SECONDS = 120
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
    max_duration_seconds: int = DEFAULT_MAX_SECONDS
    recipient: str = ""
    target_id: UUID | None = None
    media_closed: bool = False


class StartInput(BaseModel):
    target_id: UUID


def settings():
    key = os.getenv("TELER_API_KEY", "")
    caller = os.getenv("TELER_FROM_NUMBER", "")
    recipient = os.getenv("TELER_TO_NUMBER", "")
    secret = os.getenv("TELER_WEBHOOK_SECRET", "")
    public = os.getenv("VOBIZ_VOICE_PUBLIC_URL", "").rstrip("/")
    if not all((key, caller, secret, public.startswith("https://"))):
        raise HTTPException(503, "Teler sandbox configuration is incomplete.")
    try:
        caller = normalize_e164(caller)
    except ValueError:
        raise HTTPException(503, "Sandbox reference number must use E.164 format.") from None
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


async def hard_limit(call, max_seconds):
    await asyncio.sleep(max_seconds)
    if call.id and call.state not in {"call.completed", "call.failed"}:
        call.reason = "MAX_DURATION"
        try:
            await carrier_hangup(call.id, "MAX_DURATION")
        except httpx.HTTPError:
            pass


def telephone_test_config(config):
    try:
        configured_limit = int(os.getenv("CALLPILOT_TELER_MAX_DURATION_SECONDS", DEFAULT_MAX_SECONDS))
    except ValueError:
        configured_limit = DEFAULT_MAX_SECONDS
    max_seconds = min(600, max(30, configured_limit))
    config["max_duration_seconds"] = min(config["max_duration_seconds"], max_seconds)
    # The saved greeting is used as-is. Only the system-level telephone guidance below is added; it never replaces
    # the agent's own identity, greeting, instructions, objective or knowledge.
    config["system_prompt"] += (
        " This is a telephone conversation. Speak naturally and concisely, acknowledge that you are a voice assistant, "
        "answer directly, and ask one short question at a time. When the objective is complete or the recipient "
        "wants to stop, briefly say goodbye and end the conversation."
    )
    return config


async def invalidate_destination(factory, target_id):
    async with factory.begin() as db:
        target = await db.get(SandboxCampaignTarget, target_id)
        if target:
            destination = await db.get(SandboxDestination, target.destination_id, with_for_update=True)
            if destination:
                destination.verification = "unverified"
                destination.verified_at = None
                destination.provider_rejected_at = now()


@router.post("/api/internal/teler/start")
async def start(request: Request, payload: StartInput):
    from .security import service_required
    service_required(request)
    global active_call
    key, caller, _, secret, public = settings()
    require_sandbox_key()
    async with request.app.state.sessions.begin() as db:
        target = await db.get(SandboxCampaignTarget, payload.target_id, with_for_update=True)
        if not target or target.state != "claimed" or target.attempt_count != 1:
            raise HTTPException(409, "No single-attempt campaign target is claimed.")
        campaign = await db.get(SandboxCampaign, target.campaign_id)
        destination = await db.get(SandboxDestination, target.destination_id)
        if (not campaign or campaign.organization_id != DEFAULT_ORG_ID or campaign.state not in ("running", "paused")
                or not destination or destination.organization_id != DEFAULT_ORG_ID or not eligible(destination)):
            raise HTTPException(409, "The destination is no longer eligible for this sandbox campaign.")
        recipient = destination.phone_e164
        used = await db.scalar(select(func.coalesce(func.sum(Call.duration_seconds), 0)).select_from(
            SandboxCampaignTarget).join(Call, Call.id == SandboxCampaignTarget.call_id).where(
                SandboxCampaignTarget.campaign_id == campaign.id))
        remaining = campaign.max_usage_seconds - used
        if remaining < 30:
            raise HTTPException(409, "Campaign usage limit leaves less than one minimum-duration call.")
        config = telephone_test_config(await snapshot(db, campaign.agent_id, organization_id=DEFAULT_ORG_ID))
        config["max_duration_seconds"] = min(config["max_duration_seconds"], campaign.max_duration_seconds, remaining)
    async with call_lock:
        if active_call is not None:
            raise HTTPException(409, "Another Teler call owns the gateway slot.")
        call = SandboxCall(None, uuid4().hex, time.monotonic(), recipient=recipient, target_id=payload.target_id)
        room_name = "callpilot-sip-voice-teler-" + call.nonce
        async with request.app.state.sessions.begin() as db:
            await admit(db, DEFAULT_ORG_ID)
            call.max_duration_seconds = config["max_duration_seconds"]
            local, _ = await save_call(db, DEFAULT_ORG_ID, campaign.agent_id, config, room_name,
                                       "caller-teler-" + call.nonce, False)
            call.local_id = str(local.id)
        active_call = call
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
            if "number_not_verified" in response.text or '"code":1018' in response.text.replace(" ", ""):
                await invalidate_destination(request.app.state.sessions, payload.target_id)
            async with request.app.state.sessions.begin() as db:
                local = await db.get(Call, UUID(call.local_id), with_for_update=True)
                if local and local.status in OPEN:
                    await close_call(db, local, "failed", "teler_rejected")
            async with call_lock:
                if active_call is call:
                    active_call = None
            return {"status": "rejected", "provider_status": response.status_code, "provider_body": response.text[:1200]}
        call.id = response.json()["data"]["id"]
        asyncio.create_task(hard_limit(call, config["max_duration_seconds"]))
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
            "target_id": call.target_id, "local_call_id": call.local_id,
            "media_claimed": call.media_claimed, "media_closed": call.media_closed,
            "flow_response": call.flow_response, "websocket_connected": call.websocket_connected,
            "incoming_audio_events": call.inbound_frames, "outgoing_audio_events": call.outbound_frames,
            "transcript": transcript}


@router.post("/api/internal/teler/release")
async def release(request: Request, payload: StartInput):
    from .security import service_required
    service_required(request)
    global active_call
    async with call_lock:
        call = active_call
        if call is None:
            return {"released": True}
        if call.target_id != payload.target_id:
            raise HTTPException(409, "The requested target does not own the gateway slot.")
        if call.state not in {"rejected", "call.completed", "call.failed"}:
            raise HTTPException(409, "Provider termination has not been observed.")
        if call.media_claimed and not call.media_closed:
            raise HTTPException(409, "Media is still connected.")
        active_call = None
    return {"released": True}


@router.post("/api/internal/teler/hangup")
async def stop_target(request: Request, payload: StartInput):
    from .security import service_required
    service_required(request)
    call = active_call
    if not call or call.target_id != payload.target_id or not call.id:
        raise HTTPException(409, "Target has no active provider call.")
    if call.state in {"call.completed", "call.failed"}:
        return {"status": "already_ended"}
    try:
        await carrier_hangup(call.id, "CAMPAIGN_STOPPED")
    except httpx.HTTPError:
        raise HTTPException(502, "Provider hangup outcome uncertain; await status callback.") from None
    return {"status": "hangup_requested"}


@router.post("/teler/flow/{nonce}/{signature}")
async def flow(nonce: str, signature: str, request: Request):
    _, caller, _, secret, public = settings()
    call = active_call
    if not call or nonce != call.nonce or not hmac.compare_digest(signature, proof(secret, nonce, "flow")):
        raise HTTPException(404)
    payload = await request.json()
    if (payload.get("call_id") != call.id or payload.get("from_number") != caller
            or payload.get("to_number") != call.recipient or payload.get("direction") != "outbound"):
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
        if payload.get("mode") not in (None, "sandbox"):
            raise HTTPException(403, "Unexpected Teler mode.")
        call.state = payload.get("type", call.state)
        call.reason = str(payload.get("data", {}).get("reason", call.reason))
        failure = payload.get("data", {}).get("failure") or {}
        if call.state == "call.failed" and (failure.get("code") == 1018 or failure.get("reason") == "number_not_verified"):
            await invalidate_destination(request.app.state.sessions, call.target_id)
        if call.state in {"call.completed", "call.failed"} and call.local_id:
            async with request.app.state.sessions.begin() as db:
                local = await db.get(Call, UUID(call.local_id), with_for_update=True)
                if local:
                    local.agent_snapshot = {**(local.agent_snapshot or {}), "_teler_provider_terminated": True}
                    if local.status in OPEN:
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
        async with asyncio.timeout(call.max_duration_seconds):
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
        call.media_closed = True
        if call.id and call.state not in {"call.completed", "call.failed"}:
            try:
                await carrier_hangup(call.id, "AGENT_DONE")
            except httpx.HTTPError:
                pass
        try:
            await socket.close()
        except WebSocketDisconnect:
            pass  # The carrier may already have closed its side of the stream.

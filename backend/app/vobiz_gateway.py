"""Carrier-facing endpoints only. Run separately from CallPilot's main API."""
import asyncio
import audioop
import base64
import binascii
import hmac
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qs
from uuid import UUID
from xml.etree.ElementTree import Element, SubElement, tostring

import httpx
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from livekit import api, rtc
from sqlalchemy import text

from .call_sessions import AGENT_NAME
from .database import now, open_database
from .inference import Inference
from .lifecycle import OPEN
from .models import Call
from .sip_outbound import GUARD, VOICE_MAX_SECONDS, VOICE_PREFIX, provider
from .storage_guard import enforce_environment
from .vobiz_voice import (HANGUP, callback_url, configuration, finish, hangup_carrier,
                          gateway_proof, gateway_settings, signature, valid_carrier_id)

log = logging.getLogger(__name__)
CODEC = "audio/x-mulaw"
RATE = 8000


@asynccontextmanager
async def lifespan(app):
    enforce_environment()
    engine, app.state.sessions = open_database()
    if engine is None:
        raise RuntimeError("Set DATABASE_URL for the VoIP gateway.")
    try:
        yield
    finally:
        await engine.dispose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
from .teler_voice import router as teler_router
app.include_router(teler_router)


def authenticated(kind, call_id, proof):
    try:
        cfg = configuration(os.getenv("CALLPILOT_VOBIZ_VOICE_ORGANIZATION_ID", ""))
    except HTTPException:
        raise HTTPException(404, "Unavailable.") from None
    if not hmac.compare_digest(signature(cfg, kind, call_id), proof):
        raise HTTPException(404, "Unavailable.")
    return cfg


async def locked_call(db, call_id):
    call = await db.get(Call, call_id, with_for_update=True)
    if (not call or not call.livekit_room_name.startswith(VOICE_PREFIX)
            or str(call.organization_id) != os.getenv("CALLPILOT_VOBIZ_VOICE_ORGANIZATION_ID")
            or now() > call.created_at + GUARD):
        raise HTTPException(404, "Unavailable.")
    return call


def authorize_event(cfg, call, fields):
    carrier = valid_carrier_id(fields.get("CallUUID"))
    previous = call.agent_snapshot.get("_voice_carrier_id")
    if (not carrier or (previous and previous != carrier)
            or fields.get("From", "").lstrip("+") != cfg.caller.lstrip("+")
            or fields.get("To", "").lstrip("+") != cfg.recipient.lstrip("+")):
        raise HTTPException(403, "Call correlation failed.")
    call.agent_snapshot = {**call.agent_snapshot, "_voice_carrier_id": carrier}


def answer_xml(cfg, call_id):
    root = Element("Response")
    SubElement(root, "Stream", bidirectional="true", keepCallAlive="true", audioTrack="inbound",
               contentType=f"{CODEC};rate={RATE}", streamTimeout=str(VOICE_MAX_SECONDS), maxRetries="0").text = (
        callback_url(cfg, "media", call_id))
    SubElement(root, "Hangup")
    return tostring(root, encoding="utf-8", xml_declaration=True)


@app.get("/ready")
async def ready(request: Request):
    try:
        if not hmac.compare_digest(request.headers.get("authorization", ""),
                                   "Bearer " + gateway_proof("ready")):
            raise HTTPException(404, "Unavailable.")
        inference = Inference.from_env()
        if inference.mode != "cloud":
            raise HTTPException(503, "Select Cloud inference for the direct Voice agent.")
        inference.require_cloud_keys()
        rtc_settings, _ = gateway_settings()
        async with asyncio.timeout(3):
            async with request.app.state.sessions() as db:
                await db.execute(text("SELECT 1"))
            async with provider(rtc_settings, failover=False) as rtc_api:
                await rtc_api.room.list_rooms(api.ListRoomsRequest())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Gateway or private RTC unavailable.") from None
    return {"ok": True}


@app.websocket("/vobiz/probe")
async def probe(socket: WebSocket):
    try:
        authorized = hmac.compare_digest(socket.headers.get("authorization", ""),
                                         "Bearer " + gateway_proof("probe"))
    except HTTPException:
        authorized = False
    if not authorized:
        await socket.close(code=1008)
        return
    await socket.accept()
    await socket.send_json({"ok": True})
    await socket.close()


@app.post("/vobiz/{kind}/{call_id}/{proof}")
async def event(kind: str, call_id: UUID, proof: str, request: Request):
    if kind not in {"answer", "ring", "hangup"}:
        raise HTTPException(404)
    cfg = authenticated(kind, call_id, proof)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 8192:
            raise HTTPException(413)
    try:
        fields = dict(parse_qs(raw.decode("utf-8"), max_num_fields=80))
        if any(len(values) != 1 for values in fields.values()):
            raise ValueError("Duplicate webhook fields")
        fields = {key: values[0] for key, values in fields.items()}
    except ValueError:
        raise HTTPException(400, "Invalid carrier callback.") from None

    async with request.app.state.sessions.begin() as db:
        call = await locked_call(db, call_id)
        authorize_event(cfg, call, fields)
        if call.status not in OPEN:
            if kind == "answer":
                return Response("<Response><Hangup/></Response>", media_type="application/xml")
            return Response(status_code=204)
        if kind == "ring" and not call.started_at:
            call.disconnect_reason = "sip_ringing"
        if kind == "answer":
            if not call.started_at:
                call.started_at = now()
            return Response(answer_xml(cfg, call_id), media_type="application/xml",
                            headers={"Cache-Control": "no-store"})
        if kind == "hangup":
            failure = HANGUP.get(fields.get("HangupCause", "").upper(), "voice_carrier_ended")
            await finish(db, call, "completed" if call.started_at else "failed", failure)
    return Response(status_code=204)


def decode_media(event, stream_id):
    media = event.get("media", {})
    if (event.get("streamId", stream_id) != stream_id or media.get("track", "inbound") != "inbound"
            or not isinstance(media.get("payload"), str) or len(media["payload"]) > 2048):
        raise ValueError("Invalid inbound media")
    data = base64.b64decode(media["payload"], validate=True)
    if not data or len(data) > 800:
        raise ValueError("Invalid audio frame")
    return audioop.ulaw2lin(data, 2)


async def bridge(socket, cfg, call, stream_id, deadline):
    room = rtc.Room()
    source = rtc.AudioSource(RATE, 1, queue_size_ms=100)
    agent_audio = asyncio.Queue(maxsize=1)
    disconnected = asyncio.Event()
    last_output = 0.0
    loud_frames = 0
    muted_until = 0.0

    @room.on("track_subscribed")
    def subscribed(track, publication, participant):
        if track.kind == rtc.TrackKind.KIND_AUDIO and agent_audio.empty():
            agent_audio.put_nowait(track)

    @room.on("disconnected")
    def on_disconnect(_reason):
        disconnected.set()

    token = api.AccessToken(cfg.rtc.key, cfg.rtc.secret).with_identity(call.participant_identity).with_grants(
        api.VideoGrants(room_join=True, room=call.livekit_room_name, can_publish=True, can_subscribe=True)).to_jwt()
    try:
        async with asyncio.timeout(max(0.01, deadline)):
            await room.connect(cfg.rtc.url, token)
            track = rtc.LocalAudioTrack.create_audio_track("phone", source)
            await room.local_participant.publish_track(track,
                rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
            async with provider(cfg.rtc, failover=False) as rtc_api:
                await asyncio.wait_for(rtc_api.agent_dispatch.create_dispatch(
                    api.CreateAgentDispatchRequest(agent_name=AGENT_NAME, room=call.livekit_room_name)), 5)

            async def inbound():
                nonlocal loud_frames, muted_until
                while True:
                    message = await socket.receive_json()
                    if message.get("event") != "media":
                        continue
                    pcm = decode_media(message, stream_id)
                    loud_frames = loud_frames + 1 if audioop.rms(pcm, 2) > 650 else 0
                    if loud_frames >= 3:
                        stamp = time.monotonic()
                        if stamp > muted_until and stamp - last_output < 0.25:
                            await socket.send_json({"event": "clearAudio", "streamId": stream_id})
                        muted_until = stamp + 0.25
                    await source.capture_frame(rtc.AudioFrame(pcm, RATE, 1, len(pcm) // 2))

            async def outbound():
                nonlocal last_output
                track = await asyncio.wait_for(agent_audio.get(), 25)
                stream = rtc.AudioStream(track, sample_rate=RATE, num_channels=1, capacity=10)
                try:
                    async for event in stream:
                        if time.monotonic() < muted_until:
                            continue
                        payload = audioop.lin2ulaw(bytes(event.frame.data), 2)
                        await socket.send_json({"event": "playAudio", "streamId": stream_id, "media": {
                            "contentType": CODEC, "sampleRate": RATE,
                            "payload": base64.b64encode(payload).decode("ascii")}})
                        last_output = time.monotonic()
                finally:
                    await stream.aclose()

            tasks = [asyncio.create_task(coro) for coro in (inbound(), outbound(), disconnected.wait())]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        try:
            await room.disconnect()
        finally:
            await source.aclose()


@app.websocket("/vobiz/media/{call_id}/{proof}")
async def media(socket: WebSocket, call_id: UUID, proof: str):
    try:
        cfg = authenticated("media", call_id, proof)
    except HTTPException:
        await socket.close(code=1008)
        return
    await socket.accept()
    factory = socket.app.state.sessions
    claimed = False
    try:
        async with asyncio.timeout(5):
            start = await socket.receive_json()
        details = start.get("start", {})
        carrier = valid_carrier_id(details.get("callId"))
        stream_id = valid_carrier_id(details.get("streamId"))
        fmt = details.get("mediaFormat", {})
        if (start.get("event") != "start" or not carrier or not stream_id
                or fmt.get("encoding") != CODEC or fmt.get("sampleRate") != RATE):
            raise ValueError("Invalid carrier media format")
        async with factory.begin() as db:
            call = await locked_call(db, call_id)
            if (call.status not in OPEN or not call.started_at or call.agent_snapshot.get("_voice_media_claimed")
                    or call.agent_snapshot.get("_voice_carrier_id") != carrier):
                raise ValueError("Invalid carrier media session")
            call.agent_snapshot = {**call.agent_snapshot, "_voice_media_claimed": True}
            seconds_left = VOICE_MAX_SECONDS - (now() - call.started_at).total_seconds()
        claimed = True
        await bridge(socket, cfg, call, stream_id, seconds_left)
    except WebSocketDisconnect:
        pass
    except (HTTPException, ValueError, TypeError, AttributeError, binascii.Error, json.JSONDecodeError, TimeoutError):
        log.info("Carrier media ended or was rejected.")
    except Exception as exc:
        log.warning("Carrier media failed (%s).", type(exc).__name__)
    finally:
        if claimed:
            # Vobiz can deliver the final status slightly after closing the media socket.
            await asyncio.sleep(0.75)
            async with factory.begin() as db:
                active = await db.get(Call, call_id, with_for_update=True)
                should_hangup = active.status in OPEN
                if should_hangup:
                    # Claim cleanup before issuing DELETE so a manual hangup cannot send a second DELETE.
                    await finish(db, active, "interrupted", "voice_uncertain")
            if should_hangup:
                try:
                    await hangup_carrier(cfg, carrier)
                except httpx.HTTPError:
                    log.warning("Carrier hangup unconfirmed. Provider duration limit remains active.")
        try:
            await socket.close(code=1000 if claimed else 1008)
        except (RuntimeError, WebSocketDisconnect):
            pass

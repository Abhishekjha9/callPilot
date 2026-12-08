"""Opt-in, single-recipient Vobiz test calls. Each dial requires a new manual request."""
import asyncio
import logging
import os
import re
import socket
from dataclasses import dataclass, replace
from datetime import timedelta
from uuid import UUID, uuid4
from urllib.parse import urlsplit

from aiohttp import ClientTimeout
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from google.protobuf.duration_pb2 import Duration
from livekit import api
from pydantic import BaseModel, StrictBool
from sqlalchemy import or_, select, text

from .agents import snapshot
from .auth import admin_required, tenant
from .call_sessions import AGENT_NAME, admit, max_concurrent_calls, save_call
from .database import now
from .lifecycle import OPEN, close_call, sessions
from .models import Call, OutboundCampaign, OutboundContact
from .outbound import ACTIVE, contacts_for, lock_campaign

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/outbound/sip", dependencies=[Depends(admin_required)])
PREFIX = "callpilot-sip-"
VOICE_PREFIX = PREFIX + "voice-"
RING_SECONDS = 25
MAX_SECONDS = 120
VOICE_MAX_SECONDS = 45
# Cover a lost dial response and the maximum lifetime of its possible provider leg.
UNCERTAIN = ("sip_cancelled", "sip_provider_unavailable", "sip_timeout", "voice_uncertain")
GUARD = timedelta(seconds=RING_SECONDS + MAX_SECONDS + 15)


@dataclass(frozen=True)
class SipConfig:
    domain: str
    username: str
    password: str
    caller: str
    recipient: str
    transport: int
    encryption: int
    trunk_id: str = ""


def is_cloud(settings):
    target = urlsplit(settings.url) if settings else None
    return bool(target and target.scheme == "wss" and target.username is None
                and re.fullmatch(r"[a-z0-9-]+\.livekit\.cloud", target.hostname or "")
                and not target.path.rstrip("/") and not target.query and not target.fragment
                and target.netloc.lower() in {target.hostname, f"{target.hostname}:443"})


def configuration(org, settings):
    if os.getenv("CALLPILOT_SIP_ENABLED") != "1":
        raise HTTPException(503, "SIP is disabled. Mock calling is available.")
    if os.getenv("CALLPILOT_SIP_ORGANIZATION_ID") != str(org):
        raise HTTPException(403, "SIP is not enabled for this business.")
    if os.getenv("CALLPILOT_SIP_NETWORK_VERIFIED") != "1":
        raise HTTPException(503, "Confirm Vobiz caller ID authorization and India signaling and media first.")
    return provider_configuration(settings)


def provider_configuration(settings):
    target = urlsplit(settings.url) if settings else None
    cloud = is_cloud(settings)
    if ((not cloud and (target is None or target.scheme not in {"ws", "wss"} or target.username is not None
            or target.hostname not in {"localhost", "127.0.0.1", "::1"})) or max_concurrent_calls() != 1):
        raise HTTPException(503, "SIP requires loopback LiveKit or a LiveKit Cloud project URL, and CALLPILOT_MAX_CONCURRENT_CALLS=1.")
    caller = os.getenv("VOBIZ_SIP_CALLER_ID", "").strip()
    recipient = os.getenv("VOBIZ_SIP_TEST_RECIPIENT", "").strip()
    if (not re.fullmatch(r"\+91[1-9][0-9]{9}", caller)
            or not re.fullmatch(r"\+91[6-9][0-9]{9}", recipient) or caller == recipient):
        raise HTTPException(503, "Configure a Vobiz caller ID and a distinct Indian test mobile.")
    if cloud:
        trunk_id = os.getenv("CALLPILOT_SIP_OUTBOUND_TRUNK_ID", "").strip()
        if not re.fullmatch(r"ST_[A-Za-z0-9]+", trunk_id):
            raise HTTPException(503, "Set CALLPILOT_SIP_OUTBOUND_TRUNK_ID to the existing Cloud trunk ID.")
        return SipConfig("", "", "", caller, recipient, 0, 0, trunk_id)
    transport = os.getenv("VOBIZ_SIP_TRANSPORT", "auto").strip().upper()
    encryption = os.getenv("VOBIZ_SIP_MEDIA_ENCRYPTION", "disable").strip().upper()
    if transport not in {"AUTO", "UDP", "TCP", "TLS"} or encryption not in {"DISABLE", "ALLOW", "REQUIRE"}:
        raise HTTPException(503, "Configure a supported Vobiz SIP transport and media encryption setting.")
    cfg = SipConfig(*(os.getenv(key, "").strip() for key in (
        "VOBIZ_SIP_DOMAIN", "VOBIZ_SIP_USERNAME", "VOBIZ_SIP_PASSWORD",
        "VOBIZ_SIP_CALLER_ID", "VOBIZ_SIP_TEST_RECIPIENT",
    )), api.SIPTransport.Value("SIP_TRANSPORT_" + transport),
        api.SIPMediaEncryption.Value("SIP_MEDIA_ENCRYPT_" + encryption))
    if (not re.fullmatch(r"[A-Za-z0-9-]+\.sip\.vobiz\.ai", cfg.domain)
            or not cfg.username or not cfg.password):
        raise HTTPException(503, "Configure the Vobiz trunk domain, credentials, caller ID and one Indian test mobile.")
    return cfg


def provider(settings, *, failover=True):
    return api.LiveKitAPI(settings.url, settings.key, settings.secret,
                          timeout=ClientTimeout(total=38), failover=failover)


def sip_options():
    token = uuid4().hex
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        probe.connect(("127.0.0.1", 5060))
        probe.settimeout(2)
        port = probe.getsockname()[1]
        request = "\r\n".join((
            "OPTIONS sip:127.0.0.1:5060 SIP/2.0",
            f"Via: SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK{token};rport",
            "Max-Forwards: 1",
            f"From: <sip:preflight@127.0.0.1>;tag={token}",
            "To: <sip:127.0.0.1>",
            f"Call-ID: {token}@localhost",
            "CSeq: 1 OPTIONS",
            "Content-Length: 0",
            "", "",
        ))
        probe.send(request.encode("ascii"))
        response = probe.recv(4096)
    if response.split(b"\r\n", 1)[0].split()[:2] != [b"SIP/2.0", b"200"] or token.encode() not in response:
        raise OSError("Unexpected SIP OPTIONS response.")


async def check_bridge():
    try:
        await asyncio.to_thread(sip_options)
    except OSError as exc:
        raise HTTPException(503, "The local LiveKit SIP bridge did not answer SIP OPTIONS on UDP 5060.") from exc


async def cloud_trunk(client, cfg):
    response = await asyncio.wait_for(client.sip.list_outbound_trunk(
        api.ListSIPOutboundTrunkRequest(trunk_ids=[cfg.trunk_id])), 5)
    trunk = next((item for item in response.items if item.sip_trunk_id == cfg.trunk_id), None)
    if not trunk:
        raise HTTPException(503, "The configured outbound trunk was not found in this LiveKit Cloud project.")
    if trunk.destination_country.upper() != "IN":
        raise HTTPException(503, "Set the Cloud outbound trunk destination_country to IN.")
    if not re.fullmatch(r"[A-Za-z0-9-]+\.sip\.vobiz\.ai", trunk.address):
        raise HTTPException(503, "The Cloud outbound trunk must point to the full Vobiz trunk domain.")
    if cfg.caller not in trunk.numbers:
        raise HTTPException(503, "The configured caller ID must be listed on the Cloud outbound trunk.")
    return replace(cfg, encryption=trunk.media_encryption)


async def verify_cloud(settings, cfg):
    try:
        async with provider(settings) as client:
            return await cloud_trunk(client, cfg)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, "LiveKit Cloud could not verify the outbound trunk. Check project credentials and connectivity.") from exc


@router.get("/readiness")
async def readiness(request: Request):
    settings = request.app.state.livekit
    try:
        cfg = configuration(tenant(request), settings)
        if cfg.trunk_id:
            await verify_cloud(settings, cfg)
            return {"ready": True, "message": "Cloud trunk and India destination verified. Caller authorization and two-way media require separate verification."}
        await check_bridge()
        async with provider(settings) as client:
            await asyncio.wait_for(client.sip.list_sip_outbound_trunk(api.ListSIPOutboundTrunkRequest()), 4)
    except HTTPException as exc:
        return {"ready": False, "message": exc.detail}
    except Exception:
        return {"ready": False, "message": "The loopback LiveKit SIP control API is unavailable."}
    return {"ready": True, "message": "Local bridge and control API are reachable. Caller ID and two-way media are unverified."}


class DialInput(BaseModel):
    contact_id: UUID
    agent_id: UUID
    request_id: UUID
    confirm_real_call: StrictBool


def result(call):
    stage = ("answered" if call.started_at else "ringing" if call.disconnect_reason == "sip_ringing" else "dialing") if call.status in OPEN else {
        "sip_busy": "busy", "sip_no_answer": "no_answer", "sip_cancelled": "cancelled",
    }.get(call.disconnect_reason, call.status)
    return {"call_id": call.id, "status": stage, "reason": call.disconnect_reason}


@router.post("/start", status_code=202)
async def start(request: Request, payload: DialInput, tasks: BackgroundTasks):
    if not payload.confirm_real_call:
        raise HTTPException(422, "Confirm the manual call to the configured test mobile.")
    org, settings = tenant(request), request.app.state.livekit
    cfg = configuration(org, settings)
    if cfg.trunk_id:
        cfg = await verify_cloud(settings, cfg)
    else:
        await check_bridge()
    factory = sessions(request)
    response, call = await reserve_real_call(factory, org, payload, PREFIX)
    if call:
        tasks.add_task(dial, factory, settings, cfg, call.id, call.livekit_room_name, call.participant_identity)
    return response


async def reserve_real_call(factory, org, payload, prefix):
    room = prefix + payload.request_id.hex
    async with factory.begin() as db:
        campaign = await lock_campaign(db, org)
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('callpilot:sip-manual', 0))"))
        existing = await db.scalar(select(Call).where(Call.livekit_room_name == room))
        if existing:
            if existing.organization_id != org:
                raise HTTPException(409, "This dial request ID is already in use.")
            return result(existing), None
        if campaign.state in {"running", "paused"}:
            raise HTTPException(409, "Stop the simulated campaign before a SIP test.")
        recent = await db.scalar(select(Call.id).where(Call.livekit_room_name.startswith(PREFIX),
            or_(Call.status.in_(OPEN), (Call.disconnect_reason.in_(UNCERTAIN) & (Call.created_at > now() - GUARD))))
            .limit(1))
        pending_cleanup = await db.scalar(select(Call.id).join(OutboundContact, OutboundContact.call_id == Call.id)
            .where(Call.livekit_room_name.startswith(PREFIX), OutboundContact.state == "in_progress").limit(1))
        if recent or pending_cleanup:
            raise HTTPException(409, "A SIP call or its cleanup window is still active.")
        if await db.scalar(contacts_for(org).where(OutboundContact.state.in_(ACTIVE))):
            raise HTTPException(409, "Finish the current queue item first.")
        contact = await db.scalar(contacts_for(org).where(OutboundContact.state == "queued")
                                  .order_by(OutboundContact.created_at, OutboundContact.id).limit(1))
        if not contact or contact.id != payload.contact_id:
            raise HTTPException(404, "Choose a queued test contact.")
        config = await snapshot(db, payload.agent_id, organization_id=org)
        config["max_duration_seconds"] = min(config["max_duration_seconds"],
                                             VOICE_MAX_SECONDS if prefix == VOICE_PREFIX else MAX_SECONDS)
        await admit(db, org)
        call, _ = await save_call(db, org, payload.agent_id, config, room, "caller-sip-" + payload.request_id.hex, None)
        contact.state, contact.call_id, contact.attempts = "in_progress", call.id, contact.attempts + 1
        response = result(call)
    return response, call


def provider_reason(error):
    code = getattr(error, "sip_status_code", None)
    if str(code) in {"486", "600"}:
        return "sip_busy"
    if str(code) in {"408", "480"}:
        return "sip_no_answer"
    if str(code) in {"401", "403", "407"}:
        return "sip_caller_or_credentials_rejected"
    if str(code) == "404":
        return "sip_trunk_domain_or_destination_rejected"
    return "sip_provider_unavailable"


async def delete_room(client, room):
    try:
        await asyncio.wait_for(client.room.delete_room(api.DeleteRoomRequest(room=room)), 4)
        return True
    except api.TwirpError as exc:
        if exc.code == "not_found":
            return True
    except Exception:
        pass
    log.warning("SIP room cleanup could not be confirmed.")
    return False


async def delete_trunk(factory, client, call_id, trunk_id):
    try:
        await asyncio.wait_for(client.sip.delete_sip_trunk(api.DeleteSIPTrunkRequest(sip_trunk_id=trunk_id)), 4)
    except api.TwirpError as exc:
        if exc.code != "not_found":
            log.warning("Temporary SIP trunk cleanup could not be confirmed.")
            return False
    except Exception:
        log.warning("Temporary SIP trunk cleanup could not be confirmed.")
        return False
    async with factory.begin() as db:
        call = await db.get(Call, call_id, with_for_update=True)
        if call and call.agent_snapshot.get("_sip_trunk_id") == trunk_id:
            call.agent_snapshot = {key: val for key, val in call.agent_snapshot.items() if key != "_sip_trunk_id"}
    return True


async def dial(factory, settings, cfg, call_id, room, identity):
    async with provider(settings) as client:
        trunk_id = None
        dispatched = False
        try:
            async with factory() as db:
                call = await db.get(Call, call_id)
                if call.status not in OPEN:
                    return
            if not cfg.trunk_id:
                trunk = await asyncio.wait_for(client.sip.create_sip_outbound_trunk(api.CreateSIPOutboundTrunkRequest(
                    trunk=api.SIPOutboundTrunkInfo(name="CallPilot manual test", address=cfg.domain, numbers=[cfg.caller],
                        auth_username=cfg.username, auth_password=cfg.password, transport=cfg.transport,
                        media_encryption=cfg.encryption))), 5)
                trunk_id = trunk.sip_trunk_id
                async with factory.begin() as db:
                    call = await db.get(Call, call_id, with_for_update=True)
                    call.agent_snapshot = {**call.agent_snapshot, "_sip_trunk_id": trunk_id}
                    if call.status not in OPEN:
                        return
            await asyncio.wait_for(client.room.create_room(api.CreateRoomRequest(
                name=room, max_participants=2, empty_timeout=55, departure_timeout=10)), 5)
            async with factory() as db:
                if (await db.get(Call, call_id)).status not in OPEN:
                    return
            # A lost response can leave a live carrier leg. Reconcile it without replaying the dial.
            async with provider(settings, failover=False) as dial_client:
                await dial_client.sip.create_sip_participant(api.CreateSIPParticipantRequest(
                    sip_trunk_id=cfg.trunk_id or trunk_id, sip_call_to=cfg.recipient, sip_number=cfg.caller,
                    participant_identity=identity, room_name=room, hide_phone_number=True,
                    wait_until_answered=True, ringing_timeout=Duration(seconds=RING_SECONDS),
                    max_call_duration=Duration(seconds=MAX_SECONDS), media_encryption=cfg.encryption))
            async with factory.begin() as db:
                call = await db.get(Call, call_id, with_for_update=True)
                if call.status not in OPEN:
                    return
                call.started_at, call.last_seen_at = now(), now()
            await client.agent_dispatch.create_dispatch(api.CreateAgentDispatchRequest(agent_name=AGENT_NAME, room=room))
            dispatched = True
        except Exception as exc:
            async with factory.begin() as db:
                call = await db.get(Call, call_id, with_for_update=True)
                await close_call(db, call, "failed", provider_reason(exc))
        finally:
            if not dispatched:
                await delete_room(client, room)
                if trunk_id:
                    await delete_trunk(factory, client, call_id, trunk_id)


@router.get("/current")
async def current(request: Request):
    async with sessions(request)() as db:
        call = await db.scalar(select(Call).where(Call.organization_id == tenant(request),
                                                   Call.livekit_room_name.startswith(PREFIX),
                                                   ~Call.livekit_room_name.startswith(VOICE_PREFIX))
                               .order_by(Call.created_at.desc()).limit(1))
        return result(call) if call else None


@router.get("/calls/{call_id}")
async def status(request: Request, call_id: UUID):
    async with sessions(request)() as db:
        return result(await own_call(db, tenant(request), call_id))


async def own_call(db, org, call_id, lock=False):
    query = select(Call).where(Call.id == call_id, Call.organization_id == org, Call.livekit_room_name.startswith(PREFIX),
                   ~Call.livekit_room_name.startswith(VOICE_PREFIX))
    call = await db.scalar(query.with_for_update() if lock else query)
    if not call:
        raise HTTPException(404, "SIP test call not found.")
    return call


@router.post("/calls/{call_id}/hangup")
async def hangup(request: Request, call_id: UUID):
    async with sessions(request).begin() as db:
        call = await own_call(db, tenant(request), call_id, lock=True)
        was_open = call.status in OPEN
        await close_call(db, call, "interrupted", "sip_cancelled")
        response = result(call)
    if was_open:
        async with provider(request.app.state.livekit) as client:
            await delete_room(client, call.livekit_room_name)
    return response


async def reconcile_sip(factory, client, *, cloud=False):
    async with factory() as db:
        candidates = list(await db.scalars(select(Call).where(Call.livekit_room_name.startswith(PREFIX),
                                                               ~Call.livekit_room_name.startswith(VOICE_PREFIX),
                                                               Call.status.in_(OPEN))))
    for candidate in candidates:
        try:
            participant = await asyncio.wait_for(client.room.get_participant(api.RoomParticipantIdentity(
                room=candidate.livekit_room_name, identity=candidate.participant_identity)), 3)
        except api.TwirpError as exc:
            if exc.code != "not_found":
                raise
            participant = None
        stage = participant.attributes.get("sip.callStatus") if participant else None
        cleanup = False
        async with factory.begin() as db:
            call = await db.get(Call, candidate.id, with_for_update=True)
            if call.status not in OPEN:
                continue
            stamp = now()
            if stage == "ringing" and not call.started_at:
                call.disconnect_reason = "sip_ringing"
            if stage == "active" and call.started_at:
                call.last_seen_at = stamp
            if call.started_at and stamp >= call.started_at + timedelta(seconds=MAX_SECONDS):
                await close_call(db, call, "completed", "sip_duration_limit")
                cleanup = True
            elif call.started_at and call.status == "connecting" and stamp >= call.started_at + timedelta(seconds=25):
                await close_call(db, call, "failed", "sip_agent_unavailable")
                cleanup = True
            elif call.started_at and not participant and stamp - (call.last_seen_at or call.started_at) > timedelta(seconds=5):
                await close_call(db, call, "completed", "sip_remote_hangup")
            elif not call.started_at and stamp - call.created_at >= timedelta(seconds=45):
                await close_call(db, call, "failed", "sip_timeout")
                cleanup = True
        if cleanup:
            await delete_room(client, candidate.livekit_room_name)
    async with factory() as db:
        rows = (await db.execute(select(OutboundContact, Call).join(Call, (Call.id == OutboundContact.call_id)
            & (Call.organization_id == OutboundContact.organization_id)).where(
                OutboundContact.state == "in_progress", Call.livekit_room_name.startswith(PREFIX),
                ~Call.livekit_room_name.startswith(VOICE_PREFIX), Call.status.not_in(OPEN)))).all()
    for contact, call in rows:
        room_clean = await delete_room(client, call.livekit_room_name)
        trunk_id = (call.agent_snapshot or {}).get("_sip_trunk_id")
        trunk_clean = not trunk_id or (not cloud and await delete_trunk(factory, client, call.id, trunk_id))
        if (not room_clean or not trunk_clean) and call.created_at > now() - GUARD:
            continue
        async with factory.begin() as db:
            row = await db.get(OutboundContact, contact.id, with_for_update=True)
            if row.state == "in_progress" and row.call_id == call.id:
                row.state = "completed" if call.status == "completed" else "cancelled" if call.disconnect_reason == "sip_cancelled" else "failed"

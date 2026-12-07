"""Mock-only inbound telephony. The transport can offer and disconnect a local media room."""
import logging
import os
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Annotated, Literal, Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from aiohttp import ClientTimeout
from fastapi import APIRouter, Depends, HTTPException, Request
from livekit import api
from pydantic import BaseModel, StrictBool, StringConstraints
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .agents import snapshot
from .auth import admin_required, member_required, tenant
from .call_sessions import admit, room_token, save_call
from .config import Settings
from .database import now
from .lifecycle import OPEN, close_call, sessions
from .models import Agent, Call, MockNumber, Transcript
from .tools import LeadInput, capture_lead

log = logging.getLogger(__name__)
Number = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}$")]
Scenario = Literal["voice", "guided", "failure"]


class TelephonyAdapter(Protocol):
    def offer(self, room: str, identity: str) -> dict[str, str]: ...
    async def disconnect(self, room: str) -> None: ...


class MockTelephony:
    def __init__(self, settings: Settings | None):
        target = urlsplit(settings.url) if settings else None
        if (target is None or target.scheme not in {"ws", "wss"} or target.username is not None
                or target.hostname not in {"127.0.0.1", "localhost", "::1"}):
            raise HTTPException(503, "Mock voice requires a loopback LiveKit server.")
        self.settings = settings

    def offer(self, room: str, identity: str) -> dict[str, str]:
        return {"serverUrl": self.settings.url, "participantToken": room_token(self.settings, room, identity)}

    async def disconnect(self, room: str) -> None:
        # Termination is already committed when transport cleanup runs.
        try:
            async with api.LiveKitAPI(self.settings.url, self.settings.key, self.settings.secret,
                                      timeout=ClientTimeout(total=2)) as livekit:
                await livekit.room.delete_room(api.DeleteRoomRequest(room=room))
        except Exception:
            log.info("Mock media room already closed or could not be reached.")


def adapter(request: Request) -> TelephonyAdapter:
    if os.getenv("CALLPILOT_MOCK_VOICE_DISABLED") == "1":
        raise HTTPException(503, "This demo is running scripted calls only.")
    return MockTelephony(request.app.state.livekit)


def enabled():
    if os.getenv("CALLPILOT_MOCK_TELEPHONY") != "1":
        raise HTTPException(404, "Mock telephony is disabled.")


router = APIRouter(prefix="/api/mock-telephony", dependencies=[Depends(enabled), Depends(member_required)])


def simulation_rate() -> Decimal:
    try:
        rate = Decimal(os.getenv("CALLPILOT_MOCK_INR_PER_MINUTE", "0.38"))
        if rate.is_finite() and Decimal(0) <= rate <= Decimal("9999.9999"):
            return rate.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        pass
    raise HTTPException(503, "Configure a valid non-negative mock INR rate.")


class NumberRoute(BaseModel):
    agent_id: UUID


@router.get("/numbers")
async def numbers(request: Request):
    async with sessions(request)() as db:
        rows = await db.execute(select(MockNumber, Agent).join(
            Agent, (Agent.id == MockNumber.agent_id) & (Agent.organization_id == MockNumber.organization_id)
        ).where(MockNumber.organization_id == tenant(request), Agent.active.is_(True), Agent.archived_at.is_(None))
            .order_by(MockNumber.number))
        return {"rate": str(simulation_rate()), "routes": [
            {"number": route.number, "agent_id": agent.id, "name": agent.name, "organization": agent.organization}
            for route, agent in rows
        ]}


@router.put("/numbers/{number}", dependencies=[Depends(admin_required)])
async def route_number(request: Request, number: Number, payload: NumberRoute):
    org = tenant(request)
    async with sessions(request).begin() as db:
        await snapshot(db, payload.agent_id, organization_id=org)
        await db.execute(insert(MockNumber).values(organization_id=org, number=number, agent_id=payload.agent_id)
                         .on_conflict_do_update(index_elements=["organization_id", "number"],
                                                set_={"agent_id": payload.agent_id}))
    return {"number": number, "agent_id": payload.agent_id}


class Incoming(BaseModel):
    number: Number
    recording_consent: StrictBool = False
    scenario: Scenario = "voice"


def call_status(call: Call):
    rate = call.mock_rate
    seconds = call.duration_seconds
    if call.status == "active" and call.started_at:
        seconds = max(0, int((now() - call.started_at).total_seconds()))
    cost = (rate * seconds / 60).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {"call_id": str(call.id), "number": call.mock_number, "status": call.status,
            "reason": call.disconnect_reason, "duration_seconds": seconds, "inr_per_minute": str(rate),
            "simulated_inr": str(cost), "recording_status": call.recording_status,
            "agent_name": (call.agent_snapshot or {}).get("name"), "created_at": call.created_at}


async def guided_call(db, call, config):
    end = now()
    stamp = end - timedelta(seconds=45)
    call.started_at = call.created_at = stamp
    call.status = "active"
    phrase = "My name is Jamie Demo and my email is jamie@example.test."
    messages = (
        ("agent", f"Hello, this is {config['name']} calling from {config['organization']}."
         if call.mock_outbound else config["greeting"]),
        ("caller", phrase),
        ("agent", "Thanks, Jamie. I’ll pass your details to the team."),
    )
    for sequence, (speaker, content) in enumerate(messages, 1):
        db.add(Transcript(call_id=call.id, sequence_number=sequence, event_id=f"guided-{sequence}",
                          speaker=speaker, content=content, timestamp=stamp + timedelta(seconds=sequence * 8)))
    await db.flush()
    if "capture_lead" in config["tools"]:
        await capture_lead(db, call, LeadInput(name="Jamie Demo", email="jamie@example.test", evidence=phrase))
    await close_call(db, call, "completed", "mock_outbound_answered" if call.mock_outbound else "mock_guided", end)


@router.post("/calls", status_code=201)
async def incoming(request: Request, payload: Incoming):
    org = tenant(request)
    room, identity = f"callpilot-mock-{uuid4().hex}", f"caller-mock-{uuid4().hex}"
    rate = simulation_rate()
    async with sessions(request).begin() as db:
        route = await db.scalar(select(MockNumber).where(MockNumber.organization_id == org,
                                                          MockNumber.number == payload.number))
        if route is None:
            raise HTTPException(404, "This mock number is not routed in the active organization.")
        config = await snapshot(db, route.agent_id, organization_id=org)
        media = adapter(request).offer(room, identity) if payload.scenario == "voice" else {}
        await admit(db, org)
        call, capability = await save_call(
            db, org, route.agent_id, config, room, identity, payload.recording_consent and payload.scenario == "voice",
            mock_number=route.number, mock_rate=rate,
        )
        if payload.scenario == "failure":
            await close_call(db, call, "failed", "mock_no_answer")
        elif payload.scenario == "guided":
            await guided_call(db, call, config)
        return {**call_status(call), **media, "callId": str(call.id), "recordingToken": capability,
                "agentName": config["name"], "organization": config["organization"]}


@router.get("/calls")
async def recent_calls(request: Request):
    async with sessions(request)() as db:
        rows = await db.scalars(select(Call).where(Call.organization_id == tenant(request), Call.mock_rate.is_not(None), Call.mock_outbound.is_(False))
                                .order_by(Call.created_at.desc(), Call.id).limit(25))
        return [call_status(row) for row in rows]


@router.post("/calls/{call_id}/hangup")
async def hangup(request: Request, call_id: UUID, failed: bool = False):
    room = None
    async with sessions(request).begin() as db:
        call = await db.scalar(select(Call).where(Call.id == call_id, Call.organization_id == tenant(request),
                                                   Call.mock_rate.is_not(None), Call.mock_outbound.is_(False)).with_for_update())
        if call is None:
            raise HTTPException(404, "Mock call not found.")
        if call.status in OPEN:
            status = "failed" if failed else "completed" if call.started_at else "interrupted"
            await close_call(db, call, status, "mock_media_failed" if failed else "mock_hangup")
            room = call.livekit_room_name
        result = call_status(call)
    if room:
        try:
            await adapter(request).disconnect(room)
        except HTTPException:
            pass  # Terminal state still holds if the local media server was removed.
    return result

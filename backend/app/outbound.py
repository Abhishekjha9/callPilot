"""Persistent campaigns for synthetic extensions. Only the local mock transport can join a room."""
from datetime import timedelta
import csv
import io
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StrictBool, StringConstraints
from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from .agents import snapshot
from .auth import member_required, tenant
from .call_sessions import admit, save_call
from .database import now
from .lifecycle import OPEN, close_call, sessions
from .models import Call, OutboundCampaign, OutboundContact
from .telephony import Number, adapter, guided_call, simulation_rate

router = APIRouter(prefix="/api/outbound", dependencies=[Depends(member_required)])
PENDING = ("queued",)
ACTIVE = ("waiting", "in_progress")
RETRY_DELAY = timedelta(seconds=4)
ROOM_TIMEOUT = timedelta(minutes=6)


class ContactInput(BaseModel):
    extension: Number
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""
    scenario: Literal["answer", "no_answer", "retry_once"] = "answer"


class CampaignInput(BaseModel):
    agent_id: UUID
    mode: Literal["scripted", "voice"] = "scripted"
    max_attempts: int = Field(1, ge=1, le=1)


class JoinInput(BaseModel):
    recording_consent: StrictBool = False


def contacts_for(org):
    return select(OutboundContact).where(OutboundContact.organization_id == org,
                                         OutboundContact.removed_at.is_(None))


def contact_view(contact):
    return {"id": contact.id, "extension": contact.extension, "name": contact.name, "scenario": contact.scenario,
            "status": contact.state, "attempts": contact.attempts, "available_at": contact.available_at,
            "call_id": contact.call_id}


async def lock_campaign(db, org):
    # All claim and control transitions serialize on the same tenant row.
    await db.execute(insert(OutboundCampaign).values(organization_id=org).on_conflict_do_nothing())
    return await db.get(OutboundCampaign, org, with_for_update=True)


async def active_contact(db, org):
    return await db.scalar(contacts_for(org).where(OutboundContact.state.in_(ACTIVE)))


async def get_room_call(db, contact):
    return await db.scalar(select(Call).where(Call.id == contact.call_id,
                                             Call.organization_id == contact.organization_id).with_for_update())


async def view(db, org):
    campaign = await db.get(OutboundCampaign, org)
    contacts = list(await db.scalars(contacts_for(org).order_by(OutboundContact.created_at, OutboundContact.id)))
    return {"status": campaign.state if campaign else "draft", "mode": campaign.mode if campaign else "scripted",
            "agent_id": campaign.agent_id if campaign else None, "max_attempts": campaign.max_attempts if campaign else 1,
            "contacts": [contact_view(contact) for contact in contacts]}


@router.get("")
async def status(request: Request):
    async with sessions(request)() as db:
        return await view(db, tenant(request))


@router.post("/contacts", status_code=201)
async def add_contact(request: Request, payload: ContactInput):
    org = tenant(request)
    async with sessions(request).begin() as db:
        await lock_campaign(db, org)
        row = await db.scalar(select(OutboundContact).where(OutboundContact.organization_id == org,
                                                            OutboundContact.extension == payload.extension))
        if row is None:
            row = OutboundContact(organization_id=org, **payload.model_dump())
            db.add(row)
            await db.flush()
        elif row.removed_at is not None:
            # Restore visibility without resetting the extension's retry counter or completed history.
            row.removed_at, row.name, row.scenario = None, payload.name, payload.scenario
            if row.state == "cancelled" and row.attempts == 0:
                row.state = "queued"
        return contact_view(row)


class ContactImport(BaseModel):
    csv_text: str = Field(min_length=1, max_length=1_000_000)


@router.post("/contacts/import", status_code=201)
async def import_contacts(request: Request, payload: ContactImport):
    org = tenant(request)
    try:
        reader = csv.DictReader(io.StringIO(payload.csv_text))
        if not reader.fieldnames or not ({"extension", "phone"} & set(reader.fieldnames)):
            raise ValueError("CSV must include an extension column for mock campaign contacts.")
        field = "extension" if "extension" in reader.fieldnames else "phone"
        rows = []
        for row in reader:
            number = (row.get(field) or "").strip()
            if not number:
                continue
            rows.append(ContactInput(extension=number, name=(row.get("name") or "").strip(),
                                     scenario=(row.get("scenario") or "answer").strip()))
            if len(rows) > 5000:
                raise ValueError("A CSV import is limited to 5,000 contacts.")
        if not rows:
            raise ValueError("CSV contains no contacts.")
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from None
    result = []
    async with sessions(request).begin() as db:
        await lock_campaign(db, org)
        for item in rows:
            existing = await db.scalar(select(OutboundContact).where(
                OutboundContact.organization_id == org, OutboundContact.extension == item.extension))
            if existing:
                if existing.removed_at is not None:
                    existing.removed_at, existing.name = None, item.name
                    if existing.state == "cancelled" and existing.attempts == 0:
                        existing.state = "queued"
                result.append(existing)
            else:
                contact = OutboundContact(organization_id=org, **item.model_dump())
                db.add(contact)
                result.append(contact)
        await db.flush()
        return {"imported": len(result), "contacts": [contact_view(row) for row in result]}


@router.delete("/contacts/{contact_id}")
async def remove_contact(request: Request, contact_id: UUID):
    org = tenant(request)
    async with sessions(request).begin() as db:
        await lock_campaign(db, org)
        row = await db.scalar(select(OutboundContact).where(OutboundContact.organization_id == org,
                                                            OutboundContact.id == contact_id))
        if row is None:
            raise HTTPException(404, "Mock contact not found.")
        if row.state in ACTIVE:
            raise HTTPException(409, "Stop the campaign or finish this call before removing the contact.")
        if row.state in PENDING:
            row.state = "cancelled"
        row.removed_at = row.removed_at or now()
    return {"status": "removed"}


@router.post("/start")
async def start(request: Request, payload: CampaignInput):
    org = tenant(request)
    async with sessions(request).begin() as db:
        campaign = await lock_campaign(db, org)
        active = await active_contact(db, org)
        if active and active.call_id:
            call = await get_room_call(db, active)
            if call.livekit_room_name.startswith("callpilot-sip-"):
                raise HTTPException(409, "Finish the SIP test before starting a simulated campaign.")
        if campaign.state == "running":
            return await view(db, org)
        if campaign.state != "paused":
            await snapshot(db, payload.agent_id, organization_id=org)
            campaign.agent_id, campaign.mode, campaign.max_attempts = payload.agent_id, payload.mode, payload.max_attempts
        campaign.state = "running"
        await db.flush()
        return await view(db, org)


@router.post("/pause")
async def pause(request: Request):
    org = tenant(request)
    async with sessions(request).begin() as db:
        campaign = await lock_campaign(db, org)
        if campaign.state == "running":
            campaign.state = "paused"
        return {"status": campaign.state}


def finish_attempt(campaign, contact, call):
    if call.status == "completed":
        contact.state = "completed"
    else:
        contact.state = "failed"


async def disconnect(request, room):
    if room:
        try:
            await adapter(request).disconnect(room)
        except HTTPException:
            pass  # The database transition is authoritative if local media is unavailable.


@router.post("/stop")
async def stop(request: Request):
    org = tenant(request)
    room = None
    async with sessions(request).begin() as db:
        campaign = await lock_campaign(db, org)
        campaign.state = "stopped"
        active = await active_contact(db, org)
        if active and active.call_id and active.state == "in_progress":
            call = await get_room_call(db, active)
            if call.livekit_room_name.startswith("callpilot-sip-"):
                raise HTTPException(409, "Use Hang up in SIP mode.")
            if call.status in OPEN:
                await close_call(db, call, "interrupted", "mock_campaign_stopped")
                room = call.livekit_room_name
            active.state = "completed" if call.status == "completed" else "cancelled"
        await db.execute(update(OutboundContact).where(OutboundContact.organization_id == org,
                                                        OutboundContact.state.in_((*PENDING, "waiting")))
                         .values(state="cancelled"))
    await disconnect(request, room)
    return {"status": "stopped"}


async def create_attempt(db, campaign, contact, config, room, identity, consent):
    call, capability = await save_call(db, campaign.organization_id, campaign.agent_id, config, room, identity,
                                       consent, mock_number=contact.extension, mock_rate=simulation_rate(),
                                       mock_outbound=True)
    contact.attempts += 1
    contact.call_id = call.id
    return call, capability


@router.post("/contacts/{contact_id}/join", status_code=201)
async def join(request: Request, contact_id: UUID, payload: JoinInput):
    org = tenant(request)
    async with sessions(request).begin() as db:
        campaign = await lock_campaign(db, org)
        contact = await db.scalar(contacts_for(org).where(OutboundContact.id == contact_id))
        if contact is None:
            raise HTTPException(404, "Mock contact not found.")
        if campaign.state != "running" or campaign.mode != "voice" or contact.state != "waiting":
            raise HTTPException(409, "This simulated call is not waiting for a browser.")
        config = await snapshot(db, campaign.agent_id, organization_id=org)
        room, identity = mock_room()
        media = adapter(request).offer(room, identity)
        await admit(db, org)
        call, capability = await create_attempt(db, campaign, contact, config, room, identity, payload.recording_consent)
        contact.state = "in_progress"
        return {**media, "callId": str(call.id), "recordingToken": capability,
                "agentName": config["name"], "organization": config["organization"]}


@router.post("/calls/{call_id}/hangup")
async def hangup(request: Request, call_id: UUID, failed: bool = False):
    org = tenant(request)
    room = None
    async with sessions(request).begin() as db:
        campaign = await lock_campaign(db, org)
        contact = await db.scalar(contacts_for(org).where(OutboundContact.call_id == call_id,
                                                          OutboundContact.state == "in_progress"))
        if contact is None:
            call = await db.scalar(select(Call).where(Call.id == call_id, Call.organization_id == org, Call.mock_outbound))
            if not call or call.status in OPEN:
                raise HTTPException(404, "Simulated outbound call not found.")
            return {"status": call.status}
        call = await get_room_call(db, contact)
        if call.livekit_room_name.startswith("callpilot-sip-"):
            raise HTTPException(404, "Simulated outbound call not found.")
        if call.status in OPEN:
            terminal = "failed" if failed else "completed" if call.started_at else "interrupted"
            await close_call(db, call, terminal, "mock_outbound_hangup")
            room = call.livekit_room_name
        finish_attempt(campaign, contact, call)
        result = call.status
    await disconnect(request, room)
    return {"status": result}


def mock_room():
    return f"callpilot-mock-out-{uuid4().hex}", f"caller-mock-{uuid4().hex}"


async def tick(db, campaign):
    active = await active_contact(db, campaign.organization_id)
    if active:
        if active.state == "in_progress":
            call = await get_room_call(db, active)
            if call.status == "connecting" and not call.started_at and call.created_at <= now() - ROOM_TIMEOUT:
                await close_call(db, call, "failed", "mock_outbound_timeout")
            if call.status not in OPEN:
                finish_attempt(campaign, active, call)
        return
    if campaign.state != "running":
        return

    queued = contacts_for(campaign.organization_id).where(OutboundContact.state.in_(PENDING))
    contact = await db.scalar(queued.order_by(OutboundContact.created_at, OutboundContact.id).limit(1))
    if contact is None:
        campaign.state = "completed"
        return
    if contact.available_at > now():
        return

    try:
        config = await snapshot(db, campaign.agent_id, organization_id=campaign.organization_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        # Stop advancing if the selected agent was archived after campaign start.
        campaign.state = "stopped"
        return
    no_answer = contact.scenario == "no_answer" or (contact.scenario == "retry_once" and contact.attempts == 0)
    if campaign.mode == "voice" and not no_answer:
        contact.state = "waiting"
        return
    try:
        await admit(db, campaign.organization_id)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        return  # Busy is not a call attempt and cannot consume a retry.
    call, _ = await create_attempt(db, campaign, contact, config, *mock_room(), False)
    if no_answer:
        await close_call(db, call, "failed", "mock_outbound_no_answer")
    else:
        await guided_call(db, call, config)
    finish_attempt(campaign, contact, call)


async def process_outbound(factory):
    async with factory() as db:
        orgs = list(await db.scalars(select(OutboundCampaign.organization_id).where(
            or_(OutboundCampaign.state == "running", and_(
                OutboundCampaign.state == "paused",
                select(OutboundContact.id).where(OutboundContact.organization_id == OutboundCampaign.organization_id,
                                                 OutboundContact.state == "in_progress").exists()
            )))))
    for org in orgs:
        async with factory.begin() as db:
            campaign = await db.scalar(select(OutboundCampaign).where(OutboundCampaign.organization_id == org)
                                       .with_for_update(skip_locked=True))
            if campaign:
                await tick(db, campaign)
    from .sandbox_worker import process_sandbox
    await process_sandbox(factory)

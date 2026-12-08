"""Persistent FreJun sandbox destinations and one-attempt campaigns."""
from typing import Annotated
from uuid import UUID
import os
import csv
import io

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import func, select, text, update

from .agents import snapshot
from .auth import admin_required, member_required, tenant
from .database import now
from .models import Call, DEFAULT_ORG_ID, SandboxCampaign, SandboxCampaignTarget, SandboxDestination
from .sandbox_capabilities import (CONSOLE_URL, MAX_CONCURRENT_CALLS, MAX_VERIFIED_DESTINATIONS,
                                   eligible, normalize_e164, require_sandbox_key)
from .storage_guard import is_test_environment

router = APIRouter(prefix="/api/sandbox", dependencies=[Depends(member_required)])
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class DestinationInput(BaseModel):
    phone: str
    name: str = Field(default="", max_length=100)


class DestinationUpdate(BaseModel):
    name: str = Field(default="", max_length=100)


class Toggle(BaseModel):
    enabled: bool


class CsvImport(BaseModel):
    csv_text: str = Field(min_length=1, max_length=20000)


class CampaignInput(BaseModel):
    name: Name
    agent_id: UUID
    destination_ids: list[UUID] = Field(min_length=1, max_length=MAX_VERIFIED_DESTINATIONS)
    max_duration_seconds: int = Field(default=120, ge=30, le=600)
    max_calls: int = Field(default=MAX_VERIFIED_DESTINATIONS, ge=1, le=MAX_VERIFIED_DESTINATIONS)
    max_usage_seconds: int = Field(default=600, ge=30, le=3600)
    transport: str = "teler"


def mock_available() -> bool:
    return is_test_environment() or os.getenv("CALLPILOT_SANDBOX_MOCK_MODE") == "1"


def configured_destination() -> str | None:
    """The single test recipient used by the early Teler checkpoint (TELER_TO_NUMBER), if configured and valid."""
    try:
        return normalize_e164(os.getenv("TELER_TO_NUMBER", "")) if os.getenv("TELER_TO_NUMBER") else None
    except ValueError:
        return None


def masked(phone: str) -> str:
    return phone[:3] + "•" * max(0, len(phone) - 7) + phone[-4:]


def destination_view(row, history=None):
    calls, last_call_id = history or (0, None)
    if row.do_not_call_at or row.provider_rejected_at:
        state = "blocked"
    elif row.verification == "unverified":
        state = "unverified"
    else:
        state = "verified"
    return {"id": row.id, "phone": row.phone_e164, "name": row.name, "state": state,
            "verification_source": row.verification, "consent": row.consent_at is not None,
            "do_not_call": row.do_not_call_at is not None,
            "provider_rejected": row.provider_rejected_at is not None,
            "verified_at": row.verified_at, "consent_at": row.consent_at, "created_at": row.created_at,
            "configured": row.phone_e164 == configured_destination(),
            "campaign_calls": calls, "last_call_id": last_call_id,
            "eligible": eligible(row)}


async def histories(db, destination_ids):
    """Campaign calls per destination (only calls actually created, never queued targets), newest last."""
    if not destination_ids:
        return {}
    result = {}
    for destination_id, call_id in await db.execute(
            select(SandboxCampaignTarget.destination_id, SandboxCampaignTarget.call_id)
            .where(SandboxCampaignTarget.destination_id.in_(destination_ids), SandboxCampaignTarget.call_id.is_not(None))
            .order_by(SandboxCampaignTarget.created_at)):
        count, _ = result.get(destination_id, (0, None))
        result[destination_id] = (count + 1, call_id)
    return result


async def contact(db, org, destination_id, lock=False):
    query = select(SandboxDestination).where(SandboxDestination.id == destination_id,
                                             SandboxDestination.organization_id == org)
    row = await db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise HTTPException(404, "Destination not found.")
    return row


async def campaign(db, org, campaign_id, lock=False):
    query = select(SandboxCampaign).where(SandboxCampaign.id == campaign_id,
                                          SandboxCampaign.organization_id == org)
    row = await db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise HTTPException(404, "Campaign not found.")
    return row


async def campaign_view(db, row):
    entries = (await db.execute(select(SandboxCampaignTarget, SandboxDestination)
                .join(SandboxDestination, SandboxDestination.id == SandboxCampaignTarget.destination_id)
                .where(SandboxCampaignTarget.campaign_id == row.id)
                .order_by(SandboxCampaignTarget.created_at, SandboxCampaignTarget.id))).all()
    used = await db.scalar(select(func.coalesce(func.sum(Call.duration_seconds), 0))
                           .select_from(SandboxCampaignTarget)
                           .join(Call, Call.id == SandboxCampaignTarget.call_id)
                           .where(SandboxCampaignTarget.campaign_id == row.id))
    return {"id": row.id, "name": row.name, "agent_id": row.agent_id, "status": row.state,
            "transport": row.transport,
            "max_duration_seconds": row.max_duration_seconds, "max_calls": row.max_calls,
            "max_usage_seconds": row.max_usage_seconds,
            "usage_seconds": used,
            "targets": [{"id": target.id, "destination": destination_view(dest), "status": target.state,
                         "attempts": target.attempt_count, "call_id": target.call_id,
                         "error": target.error} for target, dest in entries]}


@router.get("/capabilities")
async def capabilities(request: Request):
    org = tenant(request)
    configured = configured_destination()
    async with request.app.state.sessions() as db:
        # The five-number limit belongs to the FreJun account, so verified numbers are counted account-wide.
        count = await db.scalar(select(func.count(func.distinct(SandboxDestination.phone_e164))).where(
            SandboxDestination.verification.in_(("manual", "provider")),
            SandboxDestination.provider_rejected_at.is_(None)))
        mine = list(await db.scalars(select(SandboxDestination).where(SandboxDestination.organization_id == org)))
        teler_calls = await db.scalar(select(func.count()).select_from(Call).where(
            Call.organization_id == org, Call.livekit_room_name.like("callpilot-sip-voice-teler-%")))
    return {"mode": "sandbox", "production_enabled": False, "max_verified_destinations": MAX_VERIFIED_DESTINATIONS,
            "verified_destinations": count or 0, "max_concurrent_calls": MAX_CONCURRENT_CALLS,
            "contacts": len(mine), "eligible_destinations": sum(eligible(row) for row in mine),
            "configured_destination": masked(configured) if configured else None,
            "configured_destination_imported": any(row.phone_e164 == configured for row in mine) if configured else None,
            "historical_teler_calls": teler_calls or 0,
            "calling_enabled": os.getenv("CALLPILOT_TELER_ENABLED") == "1",
            "teler_available": org == DEFAULT_ORG_ID, "mock_available": mock_available(),
            "verification_sync": "administrator_console_confirmation", "credit_api_available": False,
            "console_url": CONSOLE_URL, "reference_number": os.getenv("TELER_FROM_NUMBER") or None,
            "caller_id": os.getenv("TELER_SANDBOX_VIRTUAL_NUMBER") or None}


@router.get("/contacts")
async def contacts(request: Request):
    async with request.app.state.sessions() as db:
        rows = list(await db.scalars(select(SandboxDestination).where(SandboxDestination.organization_id == tenant(request))
                                     .order_by(SandboxDestination.created_at, SandboxDestination.id)))
        history = await histories(db, [row.id for row in rows])
        return [destination_view(row, history.get(row.id)) for row in rows]


@router.post("/contacts", status_code=201, dependencies=[Depends(admin_required)])
async def add_contact(request: Request, payload: DestinationInput):
    try:
        number = normalize_e164(payload.phone)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    org = tenant(request)
    async with request.app.state.sessions.begin() as db:
        row = await db.scalar(select(SandboxDestination).where(
            SandboxDestination.organization_id == org, SandboxDestination.phone_e164 == number).with_for_update())
        if row is None:
            row = SandboxDestination(organization_id=org, phone_e164=number, name=payload.name.strip())
            db.add(row)
            await db.flush()
        else:
            row.name = payload.name.strip()
        return destination_view(row)


@router.post("/contacts/import-configured", dependencies=[Depends(admin_required)])
async def import_configured(request: Request):
    """Add the environment's TELER_TO_NUMBER as an unverified contact if it is missing. Never infers consent."""
    org = tenant(request)
    number = configured_destination()
    if not number:
        raise HTTPException(404, "No valid TELER_TO_NUMBER is configured.")
    if org != DEFAULT_ORG_ID:
        raise HTTPException(403, "The configured FreJun test number belongs to the default organization.")
    async with request.app.state.sessions.begin() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(720005)"))
        row = await db.scalar(select(SandboxDestination).where(
            SandboxDestination.organization_id == org, SandboxDestination.phone_e164 == number))
        created = row is None
        if created:
            row = SandboxDestination(organization_id=org, phone_e164=number, name="Configured test number")
            db.add(row)
            await db.flush()
        return {"created": created, "contact": destination_view(row)}


@router.patch("/contacts/{destination_id}", dependencies=[Depends(admin_required)])
async def update_contact(request: Request, destination_id: UUID, payload: DestinationUpdate):
    async with request.app.state.sessions.begin() as db:
        row = await contact(db, tenant(request), destination_id, lock=True)
        row.name = payload.name.strip()
        return destination_view(row)


@router.delete("/contacts/{destination_id}", dependencies=[Depends(admin_required)])
async def delete_contact(request: Request, destination_id: UUID):
    async with request.app.state.sessions.begin() as db:
        row = await contact(db, tenant(request), destination_id, lock=True)
        used = await db.scalar(select(func.count()).select_from(SandboxCampaignTarget).where(
            SandboxCampaignTarget.destination_id == row.id))
        if used:
            # Campaign targets keep their destination for audit; the number can be blocked instead.
            raise HTTPException(409, "This contact is part of campaign history. Mark it do-not-call instead.")
        await db.delete(row)
    return {"deleted": True}


@router.post("/contacts/import", status_code=201, dependencies=[Depends(admin_required)])
async def import_contacts(request: Request, payload: CsvImport):
    try:
        reader = csv.DictReader(io.StringIO(payload.csv_text))
        if not reader.fieldnames or "phone" not in reader.fieldnames:
            raise ValueError("CSV needs a phone column; name is optional.")
        rows = [(normalize_e164(item.get("phone") or ""), (item.get("name") or "").strip()[:100])
                for item in reader if item.get("phone")]
        if not rows or len(rows) > 50:
            raise ValueError("Import between one and 50 contacts.")
    except (csv.Error, ValueError) as exc:
        raise HTTPException(422, str(exc)) from None
    async with request.app.state.sessions.begin() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(720005)"))
        existing = {row.phone_e164: row for row in await db.scalars(select(SandboxDestination).where(
            SandboxDestination.organization_id == tenant(request)))}
        for phone, name in rows:
            if phone not in existing:
                row = SandboxDestination(organization_id=tenant(request), phone_e164=phone, name=name)
                db.add(row)
                existing[phone] = row
        await db.flush()
    return {"imported": len(set(phone for phone, _ in rows)), "verification": "unverified",
            "message": "Confirm each number in the FreJun console and record recipient consent separately."}


@router.post("/contacts/{destination_id}/confirm", dependencies=[Depends(admin_required)])
async def confirm(request: Request, destination_id: UUID, payload: Toggle):
    org = tenant(request)
    async with request.app.state.sessions.begin() as db:
        # The single FreJun account is shared by this installation; serialize all confirmations.
        await db.execute(text("SELECT pg_advisory_xact_lock(720005)"))
        row = await contact(db, org, destination_id, lock=True)
        if payload.enabled:
            count = await db.scalar(select(func.count(func.distinct(SandboxDestination.phone_e164))).where(
                SandboxDestination.verification.in_(("manual", "provider")),
                SandboxDestination.provider_rejected_at.is_(None),
                SandboxDestination.phone_e164 != row.phone_e164))
            if count >= MAX_VERIFIED_DESTINATIONS:
                raise HTTPException(409, "The FreJun sandbox allows five unique verified destinations.")
            row.verification, row.verified_at, row.provider_rejected_at = "manual", now(), None
        else:
            row.verification, row.verified_at = "unverified", None
        return destination_view(row)


@router.post("/contacts/{destination_id}/consent", dependencies=[Depends(admin_required)])
async def consent(request: Request, destination_id: UUID, payload: Toggle):
    async with request.app.state.sessions.begin() as db:
        row = await contact(db, tenant(request), destination_id, lock=True)
        row.consent_at = now() if payload.enabled else None
        return destination_view(row)


@router.post("/contacts/{destination_id}/do-not-call", dependencies=[Depends(admin_required)])
async def do_not_call(request: Request, destination_id: UUID, payload: Toggle):
    async with request.app.state.sessions.begin() as db:
        row = await contact(db, tenant(request), destination_id, lock=True)
        row.do_not_call_at = now() if payload.enabled else None
        return destination_view(row)


@router.get("/campaigns")
async def campaigns(request: Request):
    async with request.app.state.sessions() as db:
        rows = (await db.scalars(select(SandboxCampaign).where(SandboxCampaign.organization_id == tenant(request))
                                 .order_by(SandboxCampaign.created_at.desc()))).all()
        return [await campaign_view(db, row) for row in rows]


@router.post("/campaigns", status_code=201, dependencies=[Depends(admin_required)])
async def create_campaign(request: Request, payload: CampaignInput):
    org = tenant(request)
    if payload.transport not in ("teler", "mock"):
        raise HTTPException(422, "Unknown transport.")
    if payload.transport == "mock" and not mock_available():
        raise HTTPException(403, "Mock sandbox campaigns are available in test mode only.")
    if len(set(payload.destination_ids)) != len(payload.destination_ids):
        raise HTTPException(422, "Select each destination only once.")
    async with request.app.state.sessions.begin() as db:
        await snapshot(db, payload.agent_id, organization_id=org)
        destinations = (await db.scalars(select(SandboxDestination).where(
            SandboxDestination.organization_id == org,
            SandboxDestination.id.in_(payload.destination_ids)))).all()
        if len(destinations) != len(payload.destination_ids):
            raise HTTPException(404, "Destination not found.")
        if any(not eligible(row) for row in destinations):
            raise HTTPException(409, "Every selected destination needs console confirmation and consent, with no do-not-call block.")
        row = SandboxCampaign(organization_id=org, **payload.model_dump(exclude={"destination_ids"}))
        db.add(row)
        await db.flush()
        for destination_id in payload.destination_ids:
            db.add(SandboxCampaignTarget(campaign_id=row.id, destination_id=destination_id))
        await db.flush()
        return await campaign_view(db, row)


@router.post("/campaigns/{campaign_id}/{action}", dependencies=[Depends(admin_required)])
async def control(request: Request, campaign_id: UUID, action: str):
    if action not in ("start", "pause", "resume", "stop"):
        raise HTTPException(404)
    org = tenant(request)
    active_id = None
    async with request.app.state.sessions.begin() as db:
        row = await campaign(db, org, campaign_id, lock=True)
        if row.transport == "teler" and org != DEFAULT_ORG_ID:
            raise HTTPException(403, "This FreJun sandbox key is assigned to the default organization.")
        if action in ("start", "resume") and row.transport == "teler":
            require_sandbox_key()
        if action == "start":
            if row.state != "draft":
                raise HTTPException(409, "A campaign can only start once; it never redials completed targets.")
            targets = (await db.execute(select(SandboxCampaignTarget, SandboxDestination)
                       .join(SandboxDestination, SandboxDestination.id == SandboxCampaignTarget.destination_id)
                       .where(SandboxCampaignTarget.campaign_id == row.id))).all()
            if any(not eligible(dest) for _, dest in targets):
                raise HTTPException(409, "A selected destination is no longer eligible.")
            row.state = "running"
        elif action == "pause" and row.state == "running":
            row.state = "paused"
        elif action == "resume" and row.state == "paused":
            row.state = "running"
        elif action == "stop" and row.state in ("draft", "running", "paused"):
            row.state = "stopped"
            active_id = await db.scalar(select(SandboxCampaignTarget.id).where(
                SandboxCampaignTarget.campaign_id == row.id,
                SandboxCampaignTarget.state == "accepted"))
            await db.execute(update(SandboxCampaignTarget).where(
                SandboxCampaignTarget.campaign_id == row.id,
                SandboxCampaignTarget.state == "queued").values(state="cancelled"))
        else:
            raise HTTPException(409, "This campaign cannot make that transition.")
        await db.flush()
        result = await campaign_view(db, row)
    if active_id:
        from .sandbox_worker import gateway
        try:
            await gateway("POST", "/api/internal/teler/hangup", {"target_id": str(active_id)})
        except Exception:
            result["hangup"] = "Provider hangup is uncertain; wait for callback and reconcile in FreJun console."
    return result

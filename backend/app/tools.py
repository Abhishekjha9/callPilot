"""Server-side execution of agent tools during live calls.

Every tool request is authenticated twice (the service key and a per-call token that the voice worker claims once),
then checked for an active call, per-agent permission from the immutable call snapshot, rate limits and an
idempotency key. Inputs are validated with strict schemas. Handlers run inside a savepoint so a rejected or failed
request never leaves partial writes, and every request (including rejections) is recorded in tool_executions.
"""
import hmac
import logging
import re
import time as clock
from datetime import date, datetime, time, timedelta
from secrets import token_urlsafe
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from .confirmation import classify
from .integrations import emit
from .database import now
from .leads import normalize, supported
from .lifecycle import OPEN, sessions
from .models import (Appointment, AppointmentEvent, AvailabilityException, AvailabilityRule, Call, Lead, LeadCall,
                     PendingAction, SchedulingSettings, ToolExecution, Transcript)
from . import scheduling
from .security import digest, service_required

log = logging.getLogger("callpilot.tools")
router = APIRouter(prefix="/api/internal/calls", dependencies=[Depends(service_required)])

RATE_PER_MINUTE = 30
PROPOSALS_PER_CALL = 12
AMBIGUOUS_LIMIT = 3
SCHEDULING_TOOLS = {"check_availability", "propose_appointment", "confirm_appointment"}
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9_.:\-]{8,120}$")]
CallToken = Annotated[str, Header(alias="X-Call-Token", min_length=20, max_length=200)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Evidence = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]


class ToolError(Exception):
    def __init__(self, status, code, message, **data):
        super().__init__(message)
        self.status, self.code, self.message, self.data = status, code, message, data


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AvailabilityInput(Strict):
    date: date


class ContactFields(Strict):
    name: Text | None = None
    phone: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40, pattern=r"^[+()\d\s.\-]{7,40}$")] | None = None
    email: Annotated[str, StringConstraints(strip_whitespace=True, max_length=254,
                                            pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")] | None = None


class ProposeInput(ContactFields):
    date: date
    time: time
    notes: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""
    evidence: Evidence = ""


class ConfirmInput(Strict):
    action_id: UUID
    utterance: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
    event_id: Annotated[str, StringConstraints(max_length=120)] | None = None


class LeadInput(ContactFields):
    company: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=140)] | None = None
    service: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)] | None = None
    evidence: Evidence


def redact(values: dict) -> dict:
    """Audit copies keep structure but mask contact details and free text."""
    masked = {}
    for key, value in values.items():
        if value is None:
            masked[key] = None
        elif key == "email" and isinstance(value, str):
            name, _, domain = value.partition("@")
            masked[key] = (name[:1] + "***@" + domain) if domain else "***"
        elif key == "phone" and isinstance(value, str):
            masked[key] = "***" + re.sub(r"\D", "", value)[-2:]
        elif key in {"evidence", "utterance", "notes"} and isinstance(value, str):
            masked[key] = f"<{len(value)} characters>"
        else:
            masked[key] = value if isinstance(value, (bool, int, float)) else str(value)
    return masked


async def load_settings(db, agent_id):
    row = await db.get(SchedulingSettings, agent_id)
    if row is None:
        raise ToolError(409, "scheduling_not_configured", "Scheduling is not configured for this agent.")
    settings = scheduling.Settings(row.timezone, row.duration_minutes, row.min_notice_minutes, row.horizon_days)
    rules = [scheduling.Window(r.weekday, r.start_time, r.end_time) for r in await db.scalars(
        select(AvailabilityRule).where(AvailabilityRule.agent_id == agent_id))]
    exceptions = [scheduling.Exception_(e.day, e.kind, e.start_time, e.end_time) for e in await db.scalars(
        select(AvailabilityException).where(AvailabilityException.agent_id == agent_id))]
    return row, settings, rules, exceptions


async def busy_intervals(db, agent_id, start, end, *, exclude_call=None, exclude_appointment=None):
    """Confirmed appointments and unexpired holds from pending proposals overlapping [start, end)."""
    booked = select(Appointment.starts_at, Appointment.ends_at).where(
        Appointment.agent_id == agent_id, Appointment.status == "confirmed",
        Appointment.starts_at < end, Appointment.ends_at > start)
    if exclude_appointment:
        booked = booked.where(Appointment.id != exclude_appointment)
    held = select(PendingAction.starts_at, PendingAction.ends_at).where(
        PendingAction.agent_id == agent_id, PendingAction.status == "pending", PendingAction.expires_at > now(),
        PendingAction.starts_at < end, PendingAction.ends_at > start)
    if exclude_call:
        held = held.where(PendingAction.call_id != exclude_call)  # a caller's own proposal never blocks them
    return [tuple(row) for row in (await db.execute(booked)).all()] + [tuple(row) for row in (await db.execute(held)).all()]


async def lock_schedule(db, agent_id):
    """Serialize slot checks and writes for one agent until the transaction ends (bookings, holds, reschedules)."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"schedule:{agent_id}"})


async def release_expired_holds(db, agent_id=None):
    """Mark lapsed holds expired so the hold exclusion constraint only ever covers live holds."""
    query = update(PendingAction).where(PendingAction.status == "pending", PendingAction.expires_at <= now())
    if agent_id is not None:
        query = query.where(PendingAction.agent_id == agent_id)
    result = await db.execute(query.values(status="expired", resolved_at=now()))
    return result.rowcount or 0


async def expire_holds(factory):
    async with factory.begin() as db:
        return await release_expired_holds(db)


async def free_slots(db, agent_id, day, settings, rules, exceptions, **exclude):
    start, end = scheduling.day_bounds(day, settings)
    busy = await busy_intervals(db, agent_id, start, end, **exclude)
    return scheduling.slots(day, settings, rules, exceptions, busy, now())


def slot_view(slots, settings, limit=12):
    return [{"start": start.isoformat(), "end": end.isoformat(), "label": scheduling.local_label(start, settings)}
            for start, end in slots[:limit]]


async def caller_text(db, call, evidence=""):
    spoken = await db.scalars(select(Transcript.content).where(
        Transcript.call_id == call.id, Transcript.speaker == "caller"))
    return " ".join([*spoken, evidence])


def grounded(values: dict, source: str) -> dict:
    """Keep only values the caller actually said (normalized substring match), never model inventions."""
    kept = {}
    for key, value in values.items():
        if not value:
            continue
        if key == "phone":
            digits = re.sub(r"\D", "", value)
            if len(digits) >= 7 and digits in re.sub(r"\D", "", source):
                kept[key] = value
        elif key == "email":
            if value.casefold() in normalize(source).replace(" at ", "@").replace(" dot ", ".") or value.casefold() in source.casefold():
                kept[key] = value
        elif supported(value, source):
            kept[key] = value
    return kept


async def upsert_lead(db, call, fields):
    associated = await db.get(LeadCall, call.id)
    lead = await db.get(Lead, associated.lead_id, with_for_update=True) if associated else None
    if lead and lead.manually_edited:
        return lead, False
    if lead is None:
        lead = Lead(organization_id=call.organization_id, agent_id=call.agent_id, summary="", notes="")
        db.add(lead)
    for key, value in fields.items():
        setattr(lead, key, value)
    lead.updated_at = now()
    await db.flush()
    if not associated:
        db.add(LeadCall(organization_id=call.organization_id, call_id=call.id, lead_id=lead.id))
    return lead, True


# --- Handlers -----------------------------------------------------------------------------------------------

async def check_availability(db, call, payload: AvailabilityInput):
    _, settings, rules, exceptions = await load_settings(db, call.agent_id)
    today = scheduling.today_in(settings, now())
    if payload.date < today or payload.date > today + timedelta(days=settings.horizon_days):
        raise ToolError(422, "date_out_of_range", "That date is outside the booking window.",
                        timezone=settings.timezone, today=today.isoformat())
    found = await free_slots(db, call.agent_id, payload.date, settings, rules, exceptions, exclude_call=call.id)
    suggestions = []
    if not found:
        probe = max(payload.date, today)
        for offset in range(1, 15):
            day = probe + timedelta(days=offset)
            if day > today + timedelta(days=settings.horizon_days):
                break
            if await free_slots(db, call.agent_id, day, settings, rules, exceptions, exclude_call=call.id):
                suggestions.append(day.isoformat())
            if len(suggestions) == 3:
                break
    return {"timezone": settings.timezone, "date": payload.date.isoformat(), "slots": slot_view(found, settings),
            "duration_minutes": settings.duration_minutes, "next_available_dates": suggestions}


async def propose_appointment(db, call, payload: ProposeInput, key):
    row, settings, rules, exceptions = await load_settings(db, call.agent_id)
    proposals = await db.scalar(select(func.count()).select_from(PendingAction).where(PendingAction.call_id == call.id))
    if proposals >= PROPOSALS_PER_CALL:
        raise ToolError(429, "proposal_limit", "Too many booking proposals in this call.")
    start = scheduling.local_to_utc(payload.date, payload.time, scheduling.zone(settings.timezone))
    if start is None:
        raise ToolError(422, "nonexistent_local_time", "That time does not exist on that date because of a clock change.")
    await lock_schedule(db, call.agent_id)
    await release_expired_holds(db, call.agent_id)
    available = await free_slots(db, call.agent_id, payload.date, settings, rules, exceptions, exclude_call=call.id)
    match = next((slot for slot in available if slot[0] == start), None)
    if match is None:
        raise ToolError(409, "slot_unavailable", "That time is not available.",
                        timezone=settings.timezone, alternatives=slot_view(available, settings, 6))
    contact = grounded(payload.model_dump(include={"name", "phone", "email"}),
                       await caller_text(db, call, payload.evidence))
    for previous in await db.scalars(select(PendingAction).where(
            PendingAction.call_id == call.id, PendingAction.status == "pending").with_for_update()):
        previous.status, previous.resolved_at = "superseded", now()
    await db.flush()  # release this caller's earlier hold before the new one is checked by the hold constraint
    when = scheduling.describe(start, settings)
    who = f" for {contact['name']}" if contact.get("name") else ""
    summary = f"a {settings.duration_minutes}-minute appointment on {when}{who}"
    action = PendingAction(
        organization_id=call.organization_id, call_id=call.id, agent_id=call.agent_id, idempotency_key=key, summary=summary, starts_at=start, ends_at=match[1],
        expires_at=now() + timedelta(seconds=row.pending_ttl_seconds),
        payload={"timezone": settings.timezone, "local_date": payload.date.isoformat(),
                 "local_time": payload.time.strftime("%H:%M"), "notes": payload.notes, **contact},
    )
    try:
        async with db.begin_nested():
            db.add(action)
            await db.flush()
    except IntegrityError as error:
        if "ex_pending_actions_no_overlap" not in str(error.orig):
            raise
        raise ToolError(409, "slot_unavailable", "That time is not available.", timezone=settings.timezone,
                        alternatives=[]) from None
    return {"action_id": str(action.id), "summary": summary, "expires_at": action.expires_at.isoformat(),
            "read_back": f"Just to confirm, I can book {summary}. Should I book it? Please say yes or no.",
            "contact": sorted(contact)}


async def present_action(db, call, action_id):
    action = await db.scalar(select(PendingAction).where(
        PendingAction.id == action_id, PendingAction.call_id == call.id).with_for_update())
    if action is None:
        raise ToolError(404, "unknown_action", "Unknown proposal.")
    if action.status != "pending" or action.expires_at <= now():
        raise ToolError(409, "action_closed", "This proposal is no longer pending.", action_status=action.status)
    action.presented_at = action.presented_at or now()
    return {"action_id": str(action.id), "presented_at": action.presented_at.isoformat()}


async def confirm_appointment(db, call, payload: ConfirmInput, tools):
    action = await db.scalar(select(PendingAction).where(
        PendingAction.id == payload.action_id, PendingAction.call_id == call.id).with_for_update())
    if action is None:
        raise ToolError(404, "unknown_action", "Unknown proposal.")
    if action.status == "confirmed":
        return {"result": "confirmed", "appointment_id": str(action.appointment_id), "summary": action.summary}
    if action.status != "pending":
        raise ToolError(409, "action_closed", "This proposal is no longer pending.", action_status=action.status)
    if action.expires_at <= now():
        action.status, action.resolved_at = "expired", now()
        return {"result": "expired", "summary": action.summary}
    if action.presented_at is None:
        raise ToolError(409, "not_presented", "The proposal must be read back before it can be confirmed.")
    if payload.event_id:
        spoken = await db.scalar(select(Transcript).where(
            Transcript.call_id == call.id, Transcript.event_id == payload.event_id))
        if spoken is not None and (spoken.speaker != "caller" or normalize(spoken.content) != normalize(payload.utterance)):
            raise ToolError(422, "utterance_mismatch", "The reply does not match the caller transcript.")
    decision = classify(payload.utterance)
    if decision == "negative":
        action.status, action.resolved_at = "declined", now()
        return {"result": "declined", "summary": action.summary}
    if decision == "ambiguous":
        action.ambiguous_replies += 1
        if action.ambiguous_replies >= AMBIGUOUS_LIMIT:
            action.status, action.resolved_at = "declined", now()
            return {"result": "unclear_limit", "summary": action.summary}
        return {"result": "ambiguous", "summary": action.summary,
                "read_back": f"Sorry, I need a clear yes or no. Should I book {action.summary}?"}

    _, settings, rules, exceptions = await load_settings(db, call.agent_id)
    await lock_schedule(db, call.agent_id)
    day = date.fromisoformat(action.payload["local_date"])
    available = await free_slots(db, call.agent_id, day, settings, rules, exceptions, exclude_call=call.id)
    if not any(start == action.starts_at for start, _ in available):
        action.status, action.resolved_at = "failed", now()
        return {"result": "unavailable", "summary": action.summary}
    contact = {key: action.payload.get(key) for key in ("name", "phone", "email")}
    lead_id = None
    if "capture_lead" in tools and any(contact.values()):
        lead, _ = await upsert_lead(db, call, {key: value for key, value in contact.items() if value})
        lead_id = lead.id
    appointment = Appointment(
        organization_id=call.organization_id, agent_id=call.agent_id, call_id=call.id, lead_id=lead_id, starts_at=action.starts_at, ends_at=action.ends_at,
        timezone=action.payload["timezone"], source="voice", caller_name=contact["name"], caller_phone=contact["phone"],
        caller_email=contact["email"], notes=action.payload.get("notes", ""), idempotency_key=f"action:{action.id}")
    try:
        async with db.begin_nested():
            db.add(appointment)
            await db.flush()
    except IntegrityError:
        action.status, action.resolved_at = "failed", now()
        return {"result": "unavailable", "summary": action.summary}
    db.add(AppointmentEvent(appointment_id=appointment.id, kind="booked", actor="voice_agent",
                            detail={"call_id": str(call.id), "action_id": str(action.id)}))
    action.status, action.resolved_at, action.appointment_id = "confirmed", now(), appointment.id
    await emit(db, call.organization_id, "appointment.booked", appointment_payload(appointment))
    return {"result": "confirmed", "appointment_id": str(appointment.id), "summary": action.summary}


def appointment_payload(appointment):
    return {"appointment_id": str(appointment.id), "agent_id": str(appointment.agent_id),
            "call_id": str(appointment.call_id) if appointment.call_id else None,
            "starts_at": appointment.starts_at.isoformat(), "ends_at": appointment.ends_at.isoformat(),
            "timezone": appointment.timezone, "status": appointment.status,
            "caller_name": appointment.caller_name, "caller_phone": appointment.caller_phone,
            "caller_email": appointment.caller_email}


async def capture_lead(db, call, payload: LeadInput):
    fields = grounded(payload.model_dump(include={"name", "phone", "email", "company", "service"}),
                      await caller_text(db, call, payload.evidence))
    if not fields:
        raise ToolError(422, "no_grounded_fields", "No lead details were found in the caller's words.")
    lead, changed = await upsert_lead(db, call, fields)
    if changed:
        await emit(db, call.organization_id, "lead.captured", {"lead_id": str(lead.id), "call_id": str(call.id), "agent_id": str(call.agent_id),
                                         **{key: getattr(lead, key) for key in ("name", "email", "phone", "company", "service")}})
    return {"lead_id": str(lead.id), "updated": changed, "fields": sorted(fields)}


# --- Request pipeline ---------------------------------------------------------------------------------------

async def execute(request, room, tool, token, key, body, handler, *, permission=None):
    started = clock.monotonic()
    async with sessions(request).begin() as db:
        await db.execute(text("SET LOCAL statement_timeout = '3000ms'"))
        call = await db.scalar(select(Call).where(Call.livekit_room_name == room).with_for_update())
        if call is None:
            return JSONResponse({"ok": False, "code": "unknown_call", "message": "Unknown call."}, 404)
        if not call.tool_token_hash or not hmac.compare_digest(digest(token), call.tool_token_hash):
            # Never replay or reserve the supplied key for an unauthenticated request.
            return await audit(db, call, tool, f"unauthorized:{uuid4().hex}", body, started,
                               ToolError(401, "invalid_call_token", "Call authorization failed."))
        previous = await db.scalar(select(ToolExecution).where(
            ToolExecution.call_id == call.id, ToolExecution.tool == tool, ToolExecution.idempotency_key == key))
        if previous is not None:
            return JSONResponse(previous.response, previous.http_status, headers={"Idempotent-Replay": "true"})
        tools = set((call.agent_snapshot or {}).get("tools", []))
        try:
            if call.status not in OPEN or call.ended_at is not None:
                raise ToolError(409, "call_not_active", "This call is no longer active.")
            if (permission or tool) not in tools:
                raise ToolError(403, "tool_not_enabled", "This tool is not enabled for the agent.")
            recent = await db.scalar(select(func.count()).select_from(ToolExecution).where(
                ToolExecution.call_id == call.id, ToolExecution.created_at > now() - timedelta(minutes=1)))
            if recent >= RATE_PER_MINUTE:
                raise ToolError(429, "rate_limited", "Too many tool requests. Try again shortly.")
            try:
                async with db.begin_nested():  # any failure rolls back the handler's writes only
                    result = await handler(db, call, tools)
            except ValidationError as exc:
                raise ToolError(422, "invalid_input", "The tool input is invalid.",
                                fields=sorted({".".join(map(str, e["loc"])) for e in exc.errors()})) from None
            except DBAPIError as exc:
                log.warning("Tool %s database error: %s", tool, type(exc.orig).__name__)
                raise ToolError(503, "temporarily_unavailable", "The tool is temporarily unavailable. Nothing was changed.") from None
        except ToolError as error:
            return await audit(db, call, tool, key, body, started, error)
        except Exception:
            log.exception("Tool %s failed.", tool)
            return await audit(db, call, tool, key, body, started,
                               ToolError(500, "internal_error", "The tool failed. Nothing was changed."))
        return await audit(db, call, tool, key, body, started, result=result)


async def audit(db, call, tool, key, body, started, error=None, result=None):
    """Record the request. Successful and deterministic outcomes are stored under the caller's idempotency key so
    retries replay them; transient outcomes (429, 5xx) get a unique audit key so the same request can be retried."""
    if error is None:
        status, response = 200, {"ok": True, **result}
    else:
        status, response = error.status, {"ok": False, "code": error.code, "message": error.message, **error.data}
    if status == 429 or status >= 500:
        key = f"{key[:80]}:retryable:{uuid4().hex}"
    db.add(ToolExecution(
        organization_id=call.organization_id, call_id=call.id, agent_id=call.agent_id, tool=tool, idempotency_key=key, http_status=status,
        status="succeeded" if error is None else "failed" if status >= 500 else "rejected",
        error_code=error.code if error else None, request=redact(body), response=response,
        duration_ms=int((clock.monotonic() - started) * 1000)))
    if error is None:
        from .organizations import record_usage
        await record_usage(db, call.organization_id, "tool_call", 1, f"tool:{call.id}:{tool}:{key}", call_id=call.id)
    return JSONResponse(response, status)


def parse(model, body):
    return model.model_validate(body)


# --- Routes -------------------------------------------------------------------------------------------------

@router.post("/{room}/tool-session")
async def claim(request: Request, room: str):
    """Issue the per-call tool token once. The browser never sees it; only the authenticated voice worker can claim it."""
    async with sessions(request).begin() as db:
        call = await db.scalar(select(Call).where(Call.livekit_room_name == room).with_for_update())
        if call is None:
            raise HTTPException(404, "Unknown call.")
        if call.status not in OPEN:
            raise HTTPException(409, "This call is no longer active.")
        if call.tool_token_hash:
            raise HTTPException(409, "The tool session was already claimed.")
        token = token_urlsafe(32)
        call.tool_token_hash = digest(token)
        snapshot = call.agent_snapshot or {}
        return {"token": token, "tools": snapshot.get("tools", []), "scheduling": snapshot.get("scheduling")}


@router.post("/{room}/tools/check_availability")
async def tool_check(request: Request, room: str, body: dict, token: CallToken, key: IdempotencyKey):
    return await execute(request, room, "check_availability", token, key, body,
                         lambda db, call, tools: check_availability(db, call, parse(AvailabilityInput, body)))


@router.post("/{room}/tools/propose_appointment")
async def tool_propose(request: Request, room: str, body: dict, token: CallToken, key: IdempotencyKey):
    return await execute(request, room, "propose_appointment", token, key, body,
                         lambda db, call, tools: propose_appointment(db, call, parse(ProposeInput, body), key))


@router.post("/{room}/actions/{action_id}/presented")
async def tool_presented(request: Request, room: str, action_id: UUID, token: CallToken, key: IdempotencyKey):
    body = {"action_id": str(action_id)}
    return await execute(request, room, "present_proposal", token, key, body,
                         lambda db, call, tools: present_action(db, call, action_id), permission="propose_appointment")


@router.post("/{room}/tools/confirm_appointment")
async def tool_confirm(request: Request, room: str, body: dict, token: CallToken, key: IdempotencyKey):
    return await execute(request, room, "confirm_appointment", token, key, body,
                         lambda db, call, tools: confirm_appointment(db, call, parse(ConfirmInput, body), tools))


@router.post("/{room}/tools/capture_lead")
async def tool_lead(request: Request, room: str, body: dict, token: CallToken, key: IdempotencyKey):
    return await execute(request, room, "capture_lead", token, key, body,
                         lambda db, call, tools: capture_lead(db, call, parse(LeadInput, body)))

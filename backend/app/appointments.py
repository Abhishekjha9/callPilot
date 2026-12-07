"""Dashboard APIs for scheduling configuration, appointments and per-call tool history."""
from datetime import date, datetime, time, timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from .database import now
from .lifecycle import outbound_metadata, sessions
from .models import (Agent, Appointment, AppointmentEvent, AvailabilityException, AvailabilityRule, Call,
                     PendingAction, SchedulingSettings, ToolExecution)
from . import scheduling
from .integrations import emit
from .auth import admin_required, dashboard_required, tenant
from .security import check_origin
from .tools import appointment_payload, free_slots, load_settings, lock_schedule, slot_view, ToolError

router = APIRouter(prefix="/api", dependencies=[Depends(dashboard_required)])


async def own_agent(db, request, agent_id, lock=False):
    query = select(Agent).where(Agent.id == agent_id, Agent.organization_id == tenant(request))
    agent = await db.scalar(query.with_for_update() if lock else query)
    if not agent:
        raise HTTPException(404, "Agent not found.")
    return agent


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    weekday: int = Field(ge=0, le=6)
    start_time: time
    end_time: time

    @model_validator(mode="after")
    def ordered(self):
        if self.start_time >= self.end_time:
            raise ValueError("Working hours must end after they start.")
        return self


class ExceptionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    day: date
    kind: Literal["closed", "open"]
    start_time: time | None = None
    end_time: time | None = None
    note: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def window(self):
        if (self.start_time is None) != (self.end_time is None):
            raise ValueError("Give both a start and end time, or neither.")
        if self.start_time is None and self.kind == "open":
            raise ValueError("Extra open hours need a start and end time.")
        if self.start_time is not None and self.start_time >= self.end_time:
            raise ValueError("An exception window must end after it starts.")
        return self


class SchedulingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timezone: str = Field(max_length=64)
    duration_minutes: int = Field(ge=5, le=480)
    min_notice_minutes: int = Field(ge=0, le=10080)
    horizon_days: int = Field(ge=1, le=365)
    pending_ttl_seconds: int = Field(ge=30, le=900)
    rules: list[Rule] = Field(default_factory=list, max_length=70)
    exceptions: list[ExceptionInput] = Field(default_factory=list, max_length=366)

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value):
        scheduling.zone(value)
        return value

    @model_validator(mode="after")
    def no_overlaps(self):
        for weekday in range(7):
            windows = sorted((r.start_time, r.end_time) for r in self.rules if r.weekday == weekday)
            if any(windows[i][1] > windows[i + 1][0] for i in range(len(windows) - 1)):
                raise ValueError("Working hours on the same weekday must not overlap.")
        return self


class SchedulingResult(SchedulingInput):
    agent_id: UUID
    configured: bool


@router.get("/agents/{agent_id}/scheduling")
async def get_scheduling(request: Request, agent_id: UUID) -> SchedulingResult:
    async with sessions(request)() as db:
        await own_agent(db, request, agent_id)
        row = await db.get(SchedulingSettings, agent_id)
        rules = await db.scalars(select(AvailabilityRule).where(AvailabilityRule.agent_id == agent_id)
                                 .order_by(AvailabilityRule.weekday, AvailabilityRule.start_time))
        exceptions = await db.scalars(select(AvailabilityException).where(AvailabilityException.agent_id == agent_id)
                                      .order_by(AvailabilityException.day, AvailabilityException.start_time))
        return SchedulingResult(
            agent_id=agent_id, configured=row is not None,
            timezone=row.timezone if row else "UTC", duration_minutes=row.duration_minutes if row else 30,
            min_notice_minutes=row.min_notice_minutes if row else 60, horizon_days=row.horizon_days if row else 30,
            pending_ttl_seconds=row.pending_ttl_seconds if row else 120,
            rules=[Rule(weekday=r.weekday, start_time=r.start_time, end_time=r.end_time) for r in rules],
            exceptions=[ExceptionInput(day=e.day, kind=e.kind, start_time=e.start_time, end_time=e.end_time, note=e.note)
                        for e in exceptions])


@router.put("/agents/{agent_id}/scheduling", dependencies=[Depends(admin_required)])
async def put_scheduling(request: Request, agent_id: UUID, payload: SchedulingInput) -> SchedulingResult:
    check_origin(request)
    async with sessions(request).begin() as db:
        agent = await own_agent(db, request, agent_id, lock=True)
        if agent.archived_at:
            raise HTTPException(409, "Archived agents are read-only.")
        row = await db.get(SchedulingSettings, agent_id)
        if row is None:
            row = SchedulingSettings(agent_id=agent_id)
            db.add(row)
        for key in ("timezone", "duration_minutes", "min_notice_minutes", "horizon_days", "pending_ttl_seconds"):
            setattr(row, key, getattr(payload, key))
        row.updated_at = now()
        await db.execute(delete(AvailabilityRule).where(AvailabilityRule.agent_id == agent_id))
        await db.execute(delete(AvailabilityException).where(AvailabilityException.agent_id == agent_id))
        db.add_all([AvailabilityRule(agent_id=agent_id, **rule.model_dump()) for rule in payload.rules])
        db.add_all([AvailabilityException(agent_id=agent_id, **item.model_dump()) for item in payload.exceptions])
    return await get_scheduling(request, agent_id)


@router.get("/agents/{agent_id}/availability")
async def availability(request: Request, agent_id: UUID, day: date = Query(alias="date")):
    async with sessions(request)() as db:
        await own_agent(db, request, agent_id)
        try:
            _, settings, rules, exceptions = await load_settings(db, agent_id)
        except ToolError as error:
            raise HTTPException(409, error.message) from None
        found = await free_slots(db, agent_id, day, settings, rules, exceptions)
        return {"timezone": settings.timezone, "date": day.isoformat(), "slots": slot_view(found, settings, 48)}


class AppointmentRow(BaseModel):
    id: UUID
    agent_id: UUID
    agent_name: str
    call_id: UUID | None
    lead_id: UUID | None
    rescheduled_from_id: UUID | None
    starts_at: datetime
    ends_at: datetime
    timezone: str
    local_start: str
    status: str
    source: str
    caller_name: str | None
    caller_phone: str | None
    caller_email: str | None
    notes: str
    cancelled_at: datetime | None
    cancel_reason: str | None
    created_at: datetime


class AppointmentPage(BaseModel):
    items: list[AppointmentRow]
    total: int
    page: int
    page_size: int


class EventRow(BaseModel):
    id: UUID
    kind: str
    actor: str
    detail: dict
    created_at: datetime


class AppointmentDetail(AppointmentRow):
    events: list[EventRow]


def local_start(appointment):
    tz = scheduling.zone(appointment.timezone)
    local = appointment.starts_at.astimezone(tz)
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local:%a} {local:%b} {local.day}, {local.year} · {hour}:{local:%M} {local:%p} {local.tzname()}"


def serialize(appointment, agent_name):
    return AppointmentRow(
        id=appointment.id, agent_id=appointment.agent_id, agent_name=agent_name, call_id=appointment.call_id,
        lead_id=appointment.lead_id, rescheduled_from_id=appointment.rescheduled_from_id,
        starts_at=appointment.starts_at, ends_at=appointment.ends_at, timezone=appointment.timezone,
        local_start=local_start(appointment), status=appointment.status, source=appointment.source,
        caller_name=appointment.caller_name, caller_phone=appointment.caller_phone,
        caller_email=appointment.caller_email, notes=appointment.notes, cancelled_at=appointment.cancelled_at,
        cancel_reason=appointment.cancel_reason, created_at=appointment.created_at)


@router.get("/appointments")
async def list_appointments(request: Request, scope: Literal["upcoming", "past", "all"] = "upcoming",
                            status: Literal["confirmed", "cancelled", "rescheduled"] | None = None,
                            agent_id: UUID | None = None, page: int = Query(1, ge=1, le=100000),
                            page_size: int = Query(20, ge=1, le=100)) -> AppointmentPage:
    filters = [Appointment.organization_id == tenant(request)]
    if scope == "upcoming":
        filters.append(Appointment.ends_at >= now())
    elif scope == "past":
        filters.append(Appointment.ends_at < now())
    if status:
        filters.append(Appointment.status == status)
    if agent_id:
        filters.append(Appointment.agent_id == agent_id)
    order = Appointment.starts_at if scope == "upcoming" else Appointment.starts_at.desc()
    async with sessions(request)() as db:
        total = await db.scalar(select(func.count()).select_from(Appointment).where(*filters))
        result = await db.execute(select(Appointment, Agent.name).join(Agent, Agent.id == Appointment.agent_id)
                                  .where(*filters).order_by(order, Appointment.id)
                                  .offset((page - 1) * page_size).limit(page_size))
        return AppointmentPage(items=[serialize(a, name) for a, name in result], total=total, page=page,
                               page_size=page_size)


async def detail_of(db, appointment_id, organization_id):
    row = (await db.execute(select(Appointment, Agent.name).join(Agent, Agent.id == Appointment.agent_id)
                            .where(Appointment.id == appointment_id, Appointment.organization_id == organization_id))).first()
    if row is None:
        raise HTTPException(404, "Appointment not found.")
    events = await db.scalars(select(AppointmentEvent).where(AppointmentEvent.appointment_id == appointment_id)
                              .order_by(AppointmentEvent.created_at))
    return AppointmentDetail(**serialize(*row).model_dump(), events=[
        EventRow(id=e.id, kind=e.kind, actor=e.actor, detail=e.detail, created_at=e.created_at) for e in events])


@router.get("/appointments/{appointment_id}")
async def appointment_detail(request: Request, appointment_id: UUID) -> AppointmentDetail:
    async with sessions(request)() as db:
        return await detail_of(db, appointment_id, tenant(request))


class CancelInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] = ""


@router.post("/appointments/{appointment_id}/cancel")
async def cancel(request: Request, appointment_id: UUID, payload: CancelInput) -> AppointmentDetail:
    check_origin(request)
    async with sessions(request).begin() as db:
        appointment = await db.scalar(select(Appointment).where(
            Appointment.id == appointment_id, Appointment.organization_id == tenant(request)).with_for_update())
        if appointment is None:
            raise HTTPException(404, "Appointment not found.")
        if appointment.status != "confirmed":
            raise HTTPException(409, "Only confirmed appointments can be cancelled.")
        appointment.status, appointment.cancelled_at = "cancelled", now()
        appointment.cancel_reason = payload.reason or None
        appointment.updated_at = now()
        db.add(AppointmentEvent(appointment_id=appointment.id, kind="cancelled", actor="dashboard",
                                detail={"reason": payload.reason} if payload.reason else {}))
        call = await db.get(Call, appointment.call_id) if appointment.call_id else None
        await emit(db, appointment.organization_id, "appointment.cancelled",
                   appointment_payload(appointment) | {"reason": payload.reason or None} | outbound_metadata(call))
        await db.flush()
        return await detail_of(db, appointment_id, tenant(request))


class RescheduleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: date
    time: time


@router.post("/appointments/{appointment_id}/reschedule", status_code=201)
async def reschedule(request: Request, appointment_id: UUID, payload: RescheduleInput,
                     idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key",
                                                                   pattern=r"^[A-Za-z0-9_.:\-]{8,120}$")] = None
                     ) -> AppointmentDetail:
    """Move a confirmed appointment: the original becomes 'rescheduled' and links to its replacement."""
    check_origin(request)
    key = f"reschedule:{idempotency_key or uuid4().hex}"
    async with sessions(request).begin() as db:
        existing = await db.scalar(select(Appointment).where(Appointment.idempotency_key == key,
                                                             Appointment.organization_id == tenant(request)))
        if existing is not None:
            return await detail_of(db, existing.id, tenant(request))
        original = await db.scalar(select(Appointment).where(
            Appointment.id == appointment_id, Appointment.organization_id == tenant(request)).with_for_update())
        if original is None:
            raise HTTPException(404, "Appointment not found.")
        if original.status != "confirmed":
            raise HTTPException(409, "Only confirmed appointments can be rescheduled.")
        try:
            _, settings, rules, exceptions = await load_settings(db, original.agent_id)
        except ToolError as error:
            raise HTTPException(409, error.message) from None
        start = scheduling.local_to_utc(payload.date, payload.time, scheduling.zone(settings.timezone))
        if start is None:
            raise HTTPException(422, "That time does not exist on that date because of a clock change.")
        await lock_schedule(db, original.agent_id)
        available = await free_slots(db, original.agent_id, payload.date, settings, rules, exceptions,
                                     exclude_appointment=original.id)
        match = next((slot for slot in available if slot[0] == start), None)
        if match is None:
            raise HTTPException(409, "That time is not available.")
        original.status, original.updated_at = "rescheduled", now()
        await db.flush()
        replacement = Appointment(
            organization_id=original.organization_id, agent_id=original.agent_id, call_id=original.call_id, lead_id=original.lead_id,
            rescheduled_from_id=original.id, starts_at=match[0], ends_at=match[1], timezone=settings.timezone,
            source="dashboard", caller_name=original.caller_name, caller_phone=original.caller_phone,
            caller_email=original.caller_email, notes=original.notes, idempotency_key=key)
        try:
            async with db.begin_nested():
                db.add(replacement)
                await db.flush()
        except IntegrityError:
            raise HTTPException(409, "That time was just booked.") from None
        db.add(AppointmentEvent(appointment_id=original.id, kind="rescheduled", actor="dashboard",
                                detail={"replacement_id": str(replacement.id)}))
        db.add(AppointmentEvent(appointment_id=replacement.id, kind="booked", actor="dashboard",
                                detail={"rescheduled_from_id": str(original.id)}))
        call = await db.get(Call, original.call_id) if original.call_id else None
        await emit(db, original.organization_id, "appointment.rescheduled", appointment_payload(replacement) | {
            "rescheduled_from_id": str(original.id), **outbound_metadata(call)})
        await db.flush()
        return await detail_of(db, replacement.id, tenant(request))


class ToolRow(BaseModel):
    id: UUID
    tool: str
    status: str
    http_status: int
    error_code: str | None
    request: dict
    response: dict
    duration_ms: int
    created_at: datetime


class ActionRow(BaseModel):
    id: UUID
    summary: str
    status: str
    ambiguous_replies: int
    expires_at: datetime
    presented_at: datetime | None
    resolved_at: datetime | None
    appointment_id: UUID | None
    created_at: datetime


class CallTools(BaseModel):
    executions: list[ToolRow]
    actions: list[ActionRow]


@router.get("/calls/{call_id}/tools")
async def call_tools(request: Request, call_id: UUID) -> CallTools:
    async with sessions(request)() as db:
        if not await db.scalar(select(Call.id).where(Call.id == call_id, Call.organization_id == tenant(request))):
            raise HTTPException(404, "Call not found.")
        executions = await db.scalars(select(ToolExecution).where(ToolExecution.call_id == call_id)
                                      .order_by(ToolExecution.created_at))
        actions = await db.scalars(select(PendingAction).where(PendingAction.call_id == call_id)
                                   .order_by(PendingAction.created_at))
        return CallTools(
            executions=[ToolRow.model_validate(e, from_attributes=True) for e in executions],
            actions=[ActionRow.model_validate(a, from_attributes=True) for a in actions])

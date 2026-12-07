import re
import unicodedata
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select

from .dashboard import CallRow, rows, serialize
from .database import now
from .integrations import emit
from .lifecycle import outbound_metadata, sessions
from .models import Agent, Call, Lead, LeadCall
from .auth import dashboard_required, tenant
from .security import check_origin

router = APIRouter(prefix="/api/leads", dependencies=[Depends(dashboard_required)])
LeadStatus = Literal["new", "qualified", "interested", "follow_up", "converted", "not_interested"]


class LeadFields(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    name: str | None = Field(default=None, max_length=120)
    email: str | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=60)
    company: str | None = Field(default=None, max_length=140)
    service: str | None = Field(default=None, max_length=240)
    requirements: str | None = Field(default=None, max_length=3000)
    budget: str | None = Field(default=None, max_length=160)
    timeline: str | None = Field(default=None, max_length=160)


class LeadEdit(LeadFields):
    status: LeadStatus = "new"
    follow_up_required: bool = False
    summary: str = Field(default="", max_length=1500)
    notes: str = Field(default="", max_length=8000)

    @field_validator("email", "phone")
    @classmethod
    def valid_contact(cls, value, info):
        if not value:
            return None
        value = value.strip()
        if info.field_name == "email" and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
            raise ValueError("Enter a valid email address.")
        if info.field_name == "phone" and (not re.fullmatch(r"[+()\d\s.\-]+", value) or len(re.sub(r"\D", "", value)) < 7):
            raise ValueError("Enter a valid phone number.")
        return value


class LeadDraft(LeadFields):
    evidence: str = Field(min_length=5, max_length=500)


class LeadResult(LeadEdit):
    id: UUID
    agent_id: UUID
    agent_name: str
    created_at: datetime
    updated_at: datetime
    manually_edited: bool


class LeadPage(BaseModel):
    items: list[LeadResult]
    total: int
    page: int
    page_size: int


def serialize_lead(lead, name):
    return LeadResult(**LeadEdit.model_validate(lead).model_dump(), id=lead.id, agent_id=lead.agent_id,
                      agent_name=name, created_at=lead.created_at, updated_at=lead.updated_at,
                      manually_edited=lead.manually_edited)


def normalize(text):
    return re.sub(r"[^\w@+$]+", " ", unicodedata.normalize("NFKC", text).casefold()).strip()


def supported(value, text):
    term = normalize(value) if value else ""
    return bool(term and f" {term} " in f" {normalize(text)} ")


async def emit_captured_lead(db, call, lead):
    await emit(db, call.organization_id, "lead.captured", {
        **outbound_metadata(call),
        "lead_id": str(lead.id), "call_id": str(call.id), "agent_id": str(call.agent_id),
        **{key: getattr(lead, key) for key in ("name", "email", "phone", "company", "service")},
    })


async def save_extracted_lead(db, call, analysis, messages):
    draft = analysis.lead
    if not draft or call.status != "completed":
        return
    caller = " ".join(message.content for message in messages if message.speaker == "caller")
    if not supported(draft.evidence, caller):
        return
    data = draft.model_dump(exclude={"evidence"})
    for field in ("name", "email", "phone", "company", "budget", "timeline", "service"):
        if not supported(data[field], caller):
            data[field] = None
    if data["email"] and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", data["email"]):
        data["email"] = None
    if data["phone"] and (not re.fullmatch(r"[+()\d\s.\-]+", data["phone"]) or len(re.sub(r"\D", "", data["phone"])) < 7):
        data["phone"] = None
    # Only retain a requirement grounded in the caller's words; keep the quoted evidence as a fallback.
    if not supported(data["requirements"], caller):
        data["requirements"] = draft.evidence
    associated = await db.get(LeadCall, call.id)
    lead = await db.get(Lead, associated.lead_id, with_for_update=True) if associated else None
    if lead and lead.manually_edited:
        return
    if lead is None:
        lead = Lead(organization_id=call.organization_id, agent_id=call.agent_id)
        db.add(lead)
    for field, value in data.items():
        # Never erase a known detail (for example one captured by a live tool) with a missing extraction value.
        if value is not None or getattr(lead, field) is None:
            setattr(lead, field, value)
    lead.status = analysis.outcome if analysis.outcome in {"interested", "follow_up", "not_interested"} else "new"
    lead.summary, lead.follow_up_required = analysis.summary, analysis.follow_up_required
    if not associated:
        await db.flush()
        db.add(LeadCall(organization_id=call.organization_id, call_id=call.id, lead_id=lead.id))
        await emit_captured_lead(db, call, lead)


@router.get("")
async def index(request: Request, q: str = Query("", max_length=120), status: LeadStatus | None = None,
                agent_id: UUID | None = None, sort: Literal["newest", "oldest", "updated"] = "newest",
                page: int = Query(1, ge=1, le=100000), page_size: int = Query(20, ge=1, le=100)) -> LeadPage:
    filters = [Lead.organization_id == tenant(request)]
    if q := q.strip():
        filters.append(or_(*(field.icontains(q, autoescape=True) for field in
                             (Lead.name, Lead.email, Lead.phone, Lead.company, Lead.service, Lead.requirements))))
    if status:
        filters.append(Lead.status == status)
    if agent_id:
        filters.append(Lead.agent_id == agent_id)
    order = {"newest": Lead.created_at.desc(), "oldest": Lead.created_at, "updated": Lead.updated_at.desc()}[sort]
    async with sessions(request)() as db:
        total = await db.scalar(select(func.count()).select_from(Lead).where(*filters))
        result = await db.execute(select(Lead, Agent.name).join(Agent, Agent.id == Lead.agent_id).where(
            *filters
        ).order_by(order, Lead.id).offset((page - 1) * page_size).limit(page_size))
        return LeadPage(items=[serialize_lead(lead, name) for lead, name in result],
                        total=total, page=page, page_size=page_size)


async def get_lead(db, lead_id, organization_id, lock=False):
    query = select(Lead).where(Lead.id == lead_id, Lead.organization_id == organization_id)
    lead = await db.scalar(query.with_for_update() if lock else query)
    if not lead:
        raise HTTPException(404, "Lead not found.")
    return lead


@router.get("/{lead_id}")
async def detail(request: Request, lead_id: UUID) -> LeadResult:
    async with sessions(request)() as db:
        lead = await get_lead(db, lead_id, tenant(request))
        return serialize_lead(lead, (await db.get(Agent, lead.agent_id)).name)


@router.put("/{lead_id}")
async def edit(request: Request, lead_id: UUID, payload: LeadEdit) -> LeadResult:
    check_origin(request)
    async with sessions(request).begin() as db:
        lead = await get_lead(db, lead_id, tenant(request), lock=True)
        for key, value in payload.model_dump().items():
            setattr(lead, key, value)
        lead.manually_edited = True
        lead.updated_at = now()
        return serialize_lead(lead, (await db.get(Agent, lead.agent_id)).name)


@router.get("/{lead_id}/calls")
async def lead_calls(request: Request, lead_id: UUID) -> list[CallRow]:
    async with sessions(request)() as db:
        await get_lead(db, lead_id, tenant(request))
        result = await db.execute(rows().join(LeadCall, LeadCall.call_id == Call.id).where(
            LeadCall.lead_id == lead_id, Call.organization_id == tenant(request)
        ).order_by(Call.created_at.desc(), Call.id))
        return [serialize(row) for row in result]

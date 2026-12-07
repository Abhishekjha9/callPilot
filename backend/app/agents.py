from datetime import datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import delete, select
from typing import Annotated, Literal

from .config import ROOT
from .database import now
from .lifecycle import sessions
from .models import (ALEX_ID, Agent, AgentKnowledge, AgentTool, AvailabilityException, AvailabilityRule, Call,
                     KnowledgeSource, SchedulingSettings)
from .auth import admin_required, dashboard_required, tenant
from .security import check_origin, service_required

router = APIRouter(prefix="/api/agents", dependencies=[Depends(dashboard_required)])
internal = APIRouter(prefix="/api/internal/calls", dependencies=[Depends(service_required)])
VOICE_ROOT = ROOT.parent / "voice-agent" / "models"
ShortName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
ToolName = Literal["check_availability", "propose_appointment", "confirm_appointment", "capture_lead"]
SCHEDULING_TOOLS = {"check_availability", "propose_appointment", "confirm_appointment"}
# A tool may only be enabled together with the tools it depends on.
TOOL_REQUIRES = {"propose_appointment": "check_availability", "confirm_appointment": "propose_appointment"}


class AgentInput(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    name: ShortName
    description: str = Field(default="", max_length=2000)
    organization: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    system_prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    greeting: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    language: Literal["en"] = "en"
    voice: str = Field(pattern=r"^en[_-][A-Za-z0-9_-]{1,94}$")
    objectives: str = Field(default="", max_length=3000)
    tone: str = Field(default="", max_length=120)
    max_duration_seconds: int = Field(default=900, ge=30, le=7200)
    active: bool = True
    knowledge_ids: list[UUID] = Field(default_factory=list, max_length=50)
    tools: list[ToolName] = Field(default_factory=list, max_length=4)

    @field_validator("tools")
    @classmethod
    def tool_dependencies(cls, value):
        chosen = set(value)
        for tool, required in TOOL_REQUIRES.items():
            if tool in chosen and required not in chosen:
                raise ValueError(f"{tool.replace('_', ' ')} requires {required.replace('_', ' ')}.")
        return sorted(chosen)


class AgentResult(AgentInput):
    id: UUID
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None
    is_default: bool


def voices():
    return sorted(path.stem for path in VOICE_ROOT.glob("en*.onnx")
                  if path.is_file() and path.with_suffix(".onnx.json").is_file())


async def associations(db, agent_id):
    return list(await db.scalars(select(AgentKnowledge.source_id).where(AgentKnowledge.agent_id == agent_id)))


async def enabled_tools(db, agent_id):
    return sorted(await db.scalars(select(AgentTool.tool).where(AgentTool.agent_id == agent_id)))


def serialize_agent(agent, ids, tools=()):
    values = AgentInput.model_validate(agent).model_dump()
    values["knowledge_ids"] = ids
    values["tools"] = sorted(tools)
    return AgentResult(**values, id=agent.id, created_at=agent.created_at, updated_at=agent.updated_at,
                       archived_at=agent.archived_at, is_default=agent.id == ALEX_ID)


async def get_agent(db, agent_id, organization_id, lock=False):
    query = select(Agent).where(Agent.id == agent_id, Agent.organization_id == organization_id)
    agent = await db.scalar(query.with_for_update() if lock else query)
    if not agent:
        raise HTTPException(404, "Agent not found.")
    return agent


async def save(db, agent, payload):
    if payload.voice not in voices():
        raise HTTPException(422, "Select an installed English Piper voice.")
    ids = set(payload.knowledge_ids)
    installed = set(await db.scalars(select(KnowledgeSource.id).where(
        KnowledgeSource.id.in_(ids), KnowledgeSource.organization_id == agent.organization_id)))
    if ids != installed:
        raise HTTPException(422, "One or more knowledge sources are unavailable.")
    if agent.id == ALEX_ID and not payload.active:
        raise HTTPException(409, "The default agent must stay active.")
    for key, value in payload.model_dump(exclude={"knowledge_ids", "tools"}).items():
        setattr(agent, key, value)
    agent.updated_at = now()
    await db.flush()
    await db.execute(delete(AgentKnowledge).where(AgentKnowledge.agent_id == agent.id))
    db.add_all([AgentKnowledge(organization_id=agent.organization_id, agent_id=agent.id, source_id=source_id)
                for source_id in ids])
    await db.execute(delete(AgentTool).where(AgentTool.agent_id == agent.id))
    db.add_all([AgentTool(agent_id=agent.id, tool=tool) for tool in payload.tools])
    if SCHEDULING_TOOLS & set(payload.tools) and await db.get(SchedulingSettings, agent.id) is None:
        db.add(SchedulingSettings(agent_id=agent.id))  # UTC with no working hours until configured
    return serialize_agent(agent, sorted(ids), payload.tools)


@router.get("/voices")
def voice_options() -> list[str]:
    return voices()


@router.get("")
async def list_agents(request: Request) -> list[AgentResult]:
    async with sessions(request)() as db:
        organization_id = tenant(request)
        agents = (await db.scalars(select(Agent).where(Agent.organization_id == organization_id).order_by(
            Agent.archived_at.is_not(None), Agent.name, Agent.id))).all()
        links, tools = {}, {}
        for item in await db.scalars(select(AgentKnowledge).where(AgentKnowledge.organization_id == organization_id)):
            links.setdefault(item.agent_id, []).append(item.source_id)
        for item in await db.scalars(select(AgentTool).join(Agent, Agent.id == AgentTool.agent_id).where(
                Agent.organization_id == organization_id)):
            tools.setdefault(item.agent_id, []).append(item.tool)
        return [serialize_agent(agent, links.get(agent.id, []), tools.get(agent.id, [])) for agent in agents]


@router.post("", status_code=201, dependencies=[Depends(admin_required)])
async def create(request: Request, payload: AgentInput) -> AgentResult:
    check_origin(request)
    async with sessions(request).begin() as db:
        agent = Agent(id=uuid4(), organization_id=tenant(request))
        db.add(agent)
        with db.no_autoflush:
            return await save(db, agent, payload)


@router.get("/{agent_id}")
async def detail(request: Request, agent_id: UUID) -> AgentResult:
    async with sessions(request)() as db:
        return serialize_agent(await get_agent(db, agent_id, tenant(request)), await associations(db, agent_id),
                               await enabled_tools(db, agent_id))


@router.put("/{agent_id}", dependencies=[Depends(admin_required)])
async def update(request: Request, agent_id: UUID, payload: AgentInput) -> AgentResult:
    check_origin(request)
    async with sessions(request).begin() as db:
        agent = await get_agent(db, agent_id, tenant(request), lock=True)
        if agent.archived_at:
            raise HTTPException(409, "Archived agents are read-only. Duplicate this agent to edit it.")
        return await save(db, agent, payload)


@router.post("/{agent_id}/duplicate", status_code=201, dependencies=[Depends(admin_required)])
async def duplicate(request: Request, agent_id: UUID) -> AgentResult:
    check_origin(request)
    async with sessions(request).begin() as db:
        agent = await get_agent(db, agent_id, tenant(request), lock=True)
        values = serialize_agent(agent, await associations(db, agent_id), await enabled_tools(db, agent_id)).model_dump(
            include=set(AgentInput.model_fields))
        payload = AgentInput(**(values | {"name": agent.name[:73] + " (copy)", "active": False}))
        clone = Agent(id=uuid4(), organization_id=agent.organization_id)
        db.add(clone)
        with db.no_autoflush:
            result = await save(db, clone, payload)
        await copy_schedule(db, agent_id, clone.id)
        return result


async def copy_schedule(db, source_id, target_id):
    settings = await db.get(SchedulingSettings, source_id)
    if settings is None:
        return
    existing = await db.get(SchedulingSettings, target_id)
    if existing is not None:
        await db.delete(existing)
        await db.flush()
    db.add(SchedulingSettings(agent_id=target_id, timezone=settings.timezone, duration_minutes=settings.duration_minutes,
                              min_notice_minutes=settings.min_notice_minutes, horizon_days=settings.horizon_days,
                              pending_ttl_seconds=settings.pending_ttl_seconds))
    for rule in await db.scalars(select(AvailabilityRule).where(AvailabilityRule.agent_id == source_id)):
        db.add(AvailabilityRule(agent_id=target_id, weekday=rule.weekday, start_time=rule.start_time, end_time=rule.end_time))
    for item in await db.scalars(select(AvailabilityException).where(AvailabilityException.agent_id == source_id)):
        db.add(AvailabilityException(agent_id=target_id, day=item.day, kind=item.kind, start_time=item.start_time,
                                     end_time=item.end_time, note=item.note))


@router.post("/{agent_id}/archive", dependencies=[Depends(admin_required)])
async def archive(request: Request, agent_id: UUID) -> AgentResult:
    check_origin(request)
    async with sessions(request).begin() as db:
        agent = await get_agent(db, agent_id, tenant(request), lock=True)
        if agent_id == ALEX_ID:
            raise HTTPException(409, "The default agent cannot be archived.")
        agent.archived_at = agent.archived_at or now()
        agent.active = False
        agent.updated_at = now()
        return serialize_agent(agent, await associations(db, agent_id), await enabled_tools(db, agent_id))


async def snapshot(db, agent_id, *, organization_id=None, testing=False):
    """The frozen configuration for a new call. organization_id, when given, must own the agent."""
    agent = await db.get(Agent, agent_id, with_for_update={"read": True})
    if (not agent or agent.archived_at or (not agent.active and not testing)
            or (organization_id is not None and agent.organization_id != organization_id)):
        raise HTTPException(404, "This agent is unavailable.")
    config = AgentInput.model_validate(agent).model_dump(exclude={"knowledge_ids", "active", "tools"})
    sources = await db.execute(select(KnowledgeSource.id, KnowledgeSource.revision).join(
        AgentKnowledge, AgentKnowledge.source_id == KnowledgeSource.id
    ).where(AgentKnowledge.agent_id == agent.id))
    config["knowledge"] = {str(source_id): revision for source_id, revision in sources}
    config["agent_id"] = str(agent.id)
    # Tool permissions are frozen per call. Availability itself is evaluated live when a tool runs.
    config["tools"] = await enabled_tools(db, agent.id)
    settings = await db.get(SchedulingSettings, agent.id) if SCHEDULING_TOOLS & set(config["tools"]) else None
    config["scheduling"] = {"timezone": settings.timezone, "duration_minutes": settings.duration_minutes,
                            "pending_ttl_seconds": settings.pending_ttl_seconds} if settings else None
    return config


@internal.get("/{room}/configuration")
async def configuration(request: Request, room: str):
    async with sessions(request)() as db:
        call = await db.scalar(select(Call).where(Call.livekit_room_name == room))
        if not call or (call.mock_number is not None and call.ended_at is not None):
            raise HTTPException(404, "Unknown call.")
        return call.agent_snapshot or await snapshot(db, call.agent_id, testing=True)

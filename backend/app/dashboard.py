import os
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Date, and_, cast, func, not_, or_, select

from .database import now
from .inference import Inference
from .lifecycle import sessions
from .models import Agent, Call, Recording, Summary, SummaryJob, Transcript
from .recordings import LocalRecordingStorage, retention_days
from .auth import dashboard_required, tenant
from .security import check_origin

router = APIRouter(prefix="/api")
ADMIN = [Depends(dashboard_required)]
Status = Literal["connecting", "active", "completed", "failed", "interrupted"]
Channel = Literal["telephone", "browser", "simulated_outbound", "simulated_inbound"]
Outcome = Literal["ai_conversation", "no_conversation", "failed", "interrupted", "in_progress"]

# A call only counts as a successful AI conversation when it completed and both sides actually spoke: a call that
# merely connected (or ended before anyone answered the agent) is reported separately.
TELEPHONE = Call.livekit_room_name.like("callpilot-sip-%")
SIMULATED = or_(Call.mock_outbound.is_(True), Call.mock_number.is_not(None))
turns = (select(Transcript.call_id.label("call_id"),
                func.count().filter(Transcript.speaker == "caller").label("caller_turns"),
                func.count().filter(Transcript.speaker == "agent").label("agent_turns"))
         .where(Transcript.is_final.is_(True)).group_by(Transcript.call_id).subquery())
CALLER_TURNS = func.coalesce(turns.c.caller_turns, 0)
AGENT_TURNS = func.coalesce(turns.c.agent_turns, 0)
AI_CONVERSATION = and_(Call.status == "completed", CALLER_TURNS > 0, AGENT_TURNS > 0)
CHANNELS = {
    "telephone": TELEPHONE,
    "browser": and_(not_(TELEPHONE), not_(SIMULATED)),
    "simulated_outbound": Call.mock_outbound.is_(True),
    "simulated_inbound": and_(Call.mock_number.is_not(None), Call.mock_outbound.is_(False)),
}
OUTCOMES = {
    "ai_conversation": AI_CONVERSATION,
    "no_conversation": and_(Call.status == "completed", not_(AI_CONVERSATION)),
    "failed": Call.status == "failed",
    "interrupted": Call.status == "interrupted",
    "in_progress": Call.status.in_(("connecting", "active")),
}


def channel_of(call) -> str:
    if call.livekit_room_name.startswith("callpilot-sip-"):
        return "telephone"
    if call.mock_outbound:
        return "simulated_outbound"
    return "simulated_inbound" if call.mock_number else "browser"


def provider_of(call) -> str | None:
    room = call.livekit_room_name
    if room.startswith("callpilot-sip-voice-teler-"):
        return "FreJun Teler sandbox"
    if room.startswith("callpilot-sip-voice-"):
        return "Vobiz"
    return "SIP" if room.startswith("callpilot-sip-") else None


def outcome_of(call, caller_turns, agent_turns) -> str:
    if call.status in ("connecting", "active"):
        return "in_progress"
    if call.status in ("failed", "interrupted"):
        return call.status
    return "ai_conversation" if caller_turns and agent_turns else "no_conversation"


@router.get("/dashboard/settings", dependencies=ADMIN)
def settings():
    try:
        config = Inference.from_env()
    except ValueError:
        mode, providers = "invalid", []
        summary_model = "Unavailable"
    else:
        mode = config.mode
        if mode == "cloud":
            providers = [
                {"name": "Deepgram STT", "model": config.stt_model, "configured": bool(config.deepgram_key)},
                {"name": "Groq LLM", "model": config.groq_model, "configured": bool(config.groq_key)},
                {"name": "Deepgram TTS", "model": config.tts_model, "configured": bool(config.deepgram_key)},
            ]
            summary_model = config.groq_model
        else:
            providers = [
                {"name": "Whisper STT", "model": os.getenv("WHISPER_MODEL", "base.en"), "configured": True},
                {"name": "Ollama LLM", "model": os.getenv("OLLAMA_MODEL", "llama3.2:3b"), "configured": True},
                {"name": "Piper TTS", "model": os.getenv("PIPER_VOICE", "en_US-lessac-medium"), "configured": True},
            ]
            summary_model = providers[1]["model"]
    return {"recording_retention_days": retention_days(), "reporting_timezone": "UTC",
            "summary_model": summary_model, "maximum_recording_mib": 32, "inference_mode": mode,
            "inference_providers": providers}


class CallRow(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    agent_id: UUID
    agent_name: str
    agent_description: str
    started_at: datetime | None
    ended_at: datetime | None
    created_at: datetime
    duration_seconds: int
    status: Status
    disconnect_reason: str | None
    mock_outbound: bool = False
    sip_outbound: bool = False
    mock_number: str | None = None
    channel: Channel = "browser"
    provider: str | None = None
    outcome: Outcome = "in_progress"
    caller_turns: int = 0
    agent_turns: int = 0
    recording_status: str
    recording_consent: str
    recording_stopped_at: datetime | None
    # Checked on every read and never written back: a "ready" recording whose file is missing stays "ready" in
    # the database (for recovery) and is reported here as unavailable.
    recording_file_available: bool | None = None
    recording_unavailable_reason: str | None = None
    summary_status: str | None


class CallPage(BaseModel):
    items: list[CallRow]
    total: int
    page: int
    page_size: int


class TranscriptRow(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    speaker: Literal["caller", "agent"]
    content: str
    timestamp: datetime
    sequence_number: int
    is_final: bool


class SummaryRow(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    summary: str
    outcome: str
    customer_requirements: list[str]
    key_points: list[str]
    follow_up_required: bool
    generated_at: datetime


class SummaryResult(BaseModel):
    status: str
    error: str | None = None
    result: SummaryRow | None = None


class DayCount(BaseModel):
    date: date
    calls: int


class Overview(BaseModel):
    total: int
    completed: int
    ai_conversations: int
    connected_without_conversation: int
    telephone_calls: int
    browser_calls: int
    simulated_calls: int
    success_rate: float | None
    unsuccessful: int
    average_duration_seconds: float
    conversation_seconds: int
    today: int
    daily: list[DayCount]
    recent: list[CallRow]


def rows():
    return select(Call, Agent, SummaryJob.status, Recording.storage_path, Recording.unavailable_reason,
                  CALLER_TURNS, AGENT_TURNS).join(Agent, Agent.id == Call.agent_id).outerjoin(
        SummaryJob, SummaryJob.call_id == Call.id
    ).outerjoin(Recording, Recording.call_id == Call.id).outerjoin(turns, turns.c.call_id == Call.id)


def file_available(status, storage_path):
    if status != "ready":
        return None
    try:
        return bool(storage_path) and LocalRecordingStorage().path(storage_path).is_file()
    except (ValueError, OSError):
        return False


def serialize(row):
    call, agent, summary_status, storage_path, unavailable_reason, caller_turns, agent_turns = row
    return CallRow(
        channel=channel_of(call), provider=provider_of(call), outcome=outcome_of(call, caller_turns, agent_turns),
        caller_turns=caller_turns, agent_turns=agent_turns,
        id=call.id, agent_id=agent.id, agent_name=(call.agent_snapshot or {}).get("name", agent.name),
        agent_description=(call.agent_snapshot or {}).get("description", agent.description),
        started_at=call.started_at, ended_at=call.ended_at, created_at=call.created_at,
        duration_seconds=call.duration_seconds, status=call.status,
        disconnect_reason=call.disconnect_reason, mock_outbound=call.mock_outbound, sip_outbound=call.livekit_room_name.startswith("callpilot-sip-"), mock_number=call.mock_number, recording_status=call.recording_status, recording_consent=call.recording_consent,
        recording_stopped_at=call.recording_stopped_at, summary_status=summary_status,
        recording_file_available=file_available(call.recording_status, storage_path),
        recording_unavailable_reason=unavailable_reason if call.recording_status == "unavailable" else None,
    )


def midnight(day):
    return datetime.combine(day, time.min, timezone.utc)


@router.get("/calls", dependencies=ADMIN)
async def calls(request: Request, q: str = Query("", max_length=120), status: Status | None = None,
                start: date | None = None, end: date | None = None, agent_id: UUID | None = None,
                channel: Channel | None = None, outcome: Outcome | None = None,
                sort: Literal["newest", "oldest", "longest"] = "newest",
                page: int = Query(1, ge=1, le=100000), page_size: int = Query(20, ge=1, le=100)):
    if start and end and start > end:
        raise HTTPException(422, "Start date must be on or before end date.")
    clauses = [Call.organization_id == tenant(request)]
    if agent_id:
        clauses.append(Call.agent_id == agent_id)
    if q := q.strip():
        clauses.append(or_(cast(Call.id, Agent.name.type).icontains(q, autoescape=True),
                           Agent.name.icontains(q, autoescape=True)))
    if status:
        clauses.append(Call.status == status)
    if channel:
        clauses.append(CHANNELS[channel])
    if outcome:
        clauses.append(OUTCOMES[outcome])
    if start:
        clauses.append(Call.created_at >= midnight(start))
    if end:
        if end == date.max:
            raise HTTPException(422, "End date is outside the supported range.")
        clauses.append(Call.created_at < midnight(end + timedelta(days=1)))
    order = {"newest": [Call.created_at.desc()], "oldest": [Call.created_at],
             "longest": [Call.duration_seconds.desc(), Call.created_at.desc()]}[sort]
    async with sessions(request)() as db:
        total = await db.scalar(select(func.count()).select_from(Call).join(Agent, Agent.id == Call.agent_id)
                                .outerjoin(turns, turns.c.call_id == Call.id).where(*clauses))
        result = await db.execute(rows().where(*clauses).order_by(*order, Call.id)
                                  .offset((page - 1) * page_size).limit(page_size))
        return CallPage(items=[serialize(row) for row in result], total=total, page=page, page_size=page_size)


@router.get("/calls/{call_id}", dependencies=ADMIN)
async def detail(request: Request, call_id: UUID) -> CallRow:
    async with sessions(request)() as db:
        row = (await db.execute(rows().where(Call.id == call_id, Call.organization_id == tenant(request)))).one_or_none()
        if row is None:
            raise HTTPException(404, "Call not found.")
        return serialize(row)


async def require_call(db, call_id, organization_id):
    if not await db.scalar(select(Call.id).where(Call.id == call_id, Call.organization_id == organization_id)):
        raise HTTPException(404, "Call not found.")


@router.get("/calls/{call_id}/transcript", dependencies=ADMIN)
async def transcript(request: Request, call_id: UUID) -> list[TranscriptRow]:
    async with sessions(request)() as db:
        await require_call(db, call_id, tenant(request))
        return [TranscriptRow.model_validate(row) for row in await db.scalars(
            select(Transcript).where(Transcript.call_id == call_id, Transcript.is_final.is_(True))
            .order_by(Transcript.timestamp, Transcript.sequence_number)
        )]


@router.get("/calls/{call_id}/summary", dependencies=ADMIN)
async def summary(request: Request, call_id: UUID) -> SummaryResult:
    async with sessions(request)() as db:
        await require_call(db, call_id, tenant(request))
        job = await db.get(SummaryJob, call_id)
        if not job:
            return SummaryResult(status="waiting")
        result = await db.scalar(select(Summary).where(Summary.call_id == call_id))
        return SummaryResult(status=job.status, error=job.error, result=SummaryRow.model_validate(result) if result else None)


@router.post("/calls/{call_id}/summary/retry", dependencies=ADMIN)
async def retry_summary(request: Request, call_id: UUID):
    check_origin(request)
    async with sessions(request).begin() as db:
        job = await db.scalar(select(SummaryJob).where(
            SummaryJob.call_id == call_id, SummaryJob.organization_id == tenant(request)).with_for_update())
        if not job or job.status != "failed":
            raise HTTPException(409, "Only failed summaries can be retried.")
        job.status, job.error, job.attempts, job.available_at = "queued", None, 0, now()
    return {"status": "queued"}


async def recent(db, organization_id):
    return [serialize(row) for row in await db.execute(rows().where(Call.organization_id == organization_id)
                                                        .order_by(Call.created_at.desc(), Call.id).limit(8))]


@router.get("/dashboard/activity", dependencies=ADMIN)
async def activity(request: Request) -> list[CallRow]:
    async with sessions(request)() as db:
        return await recent(db, tenant(request))


@router.get("/dashboard/overview", dependencies=ADMIN)
async def overview(request: Request, days: int = Query(14, ge=1, le=90)) -> Overview:
    today = now().date()
    first = today - timedelta(days=days - 1)
    terminal = Call.ended_at.is_not(None) & Call.started_at.is_not(None)
    mine = Call.organization_id == tenant(request)
    async with sessions(request)() as db:
        (total, completed, ai, telephone, browser, simulated, bad, finished, avg, seconds,
         today_count) = (await db.execute(select(
            func.count(), func.count().filter(Call.status == "completed"), func.count().filter(AI_CONVERSATION),
            func.count().filter(CHANNELS["telephone"]), func.count().filter(CHANNELS["browser"]),
            func.count().filter(SIMULATED), func.count().filter(Call.status.in_(("failed", "interrupted"))),
            func.count().filter(Call.status.in_(("completed", "failed", "interrupted"))),
            func.avg(Call.duration_seconds).filter(terminal), func.sum(Call.duration_seconds).filter(terminal),
            func.count().filter(Call.created_at >= midnight(today)),
        ).select_from(Call).outerjoin(turns, turns.c.call_id == Call.id).where(mine))).one()
        day = cast(func.timezone("UTC", Call.created_at), Date)
        volume = dict((await db.execute(select(day, func.count()).where(
            mine, Call.created_at >= midnight(first)
        ).group_by(day))).all())
        daily = [DayCount(date=d, calls=volume.get(d, 0)) for d in
                 (first + timedelta(days=i) for i in range(days))]
        return Overview(total=total, completed=completed, ai_conversations=ai,
                        connected_without_conversation=completed - ai, telephone_calls=telephone, browser_calls=browser,
                        simulated_calls=simulated, success_rate=round(ai / finished, 4) if finished else None,
                        unsuccessful=bad, average_duration_seconds=float(avg or 0),
                        conversation_seconds=seconds or 0, today=today_count, daily=daily, recent=await recent(db, tenant(request)))

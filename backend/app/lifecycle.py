from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from .database import now
from .models import Call, Summary, SummaryJob, Transcript
from .security import service_required

router = APIRouter(prefix="/api/internal", dependencies=[Depends(service_required)])
OPEN = ("connecting", "active")


def sessions(request: Request):
    factory = request.app.state.sessions
    if factory is None:
        raise HTTPException(503, "PostgreSQL is not configured.")
    return factory


def outbound_metadata(call):
    if call and call.livekit_room_name.startswith("callpilot-sip-"):
        return {"sip_outbound": True}
    return {"mock_outbound": True, "mock_extension": call.mock_number} if call and call.mock_outbound else {}


async def close_call(db, call, status, reason, ended=None):
    if call.status not in OPEN:
        return
    call.ended_at = max(ended or now(), call.started_at or call.created_at)
    call.duration_seconds = int((call.ended_at - call.started_at).total_seconds()) if call.started_at else 0
    call.status, call.disconnect_reason = status, reason
    from .integrations import emit  # deferred: integrations imports this module
    from .organizations import record_usage
    await record_usage(db, call.organization_id, "call_seconds", call.duration_seconds, f"call:{call.id}:seconds",
                       call_id=call.id, at=call.ended_at)
    await emit(db, call.organization_id, "call.ended", {"call_id": str(call.id), "agent_id": str(call.agent_id), "status": status,
                                  "reason": reason, "duration_seconds": call.duration_seconds,
                                  "ended_at": call.ended_at.isoformat(), **outbound_metadata(call)})
    await db.execute(insert(SummaryJob).values(
        call_id=call.id, organization_id=call.organization_id, available_at=now() + timedelta(seconds=8)
    ).on_conflict_do_nothing())


class CallEvent(BaseModel):
    kind: Literal["started", "agent_ready", "message", "ended"]
    timestamp: AwareDatetime
    event_id: str | None = Field(default=None, max_length=120)
    speaker: Literal["caller", "agent"] | None = None
    content: str | None = Field(default=None, max_length=20000)
    status: Literal["completed", "failed", "interrupted"] | None = None
    reason: str | None = Field(default=None, max_length=80)


@router.post("/calls/{room}/events")
async def event(request: Request, room: str, payload: CallEvent):
    async with sessions(request).begin() as db:
        call = await db.scalar(select(Call).where(Call.livekit_room_name == room).with_for_update())
        if call is None:
            raise HTTPException(404, "Unknown call.")
        stamp = max(call.created_at, min(payload.timestamp, now()))
        if payload.kind in ("started", "agent_ready") and call.status in OPEN:
            call.started_at = min(call.started_at or stamp, stamp)
            call.last_seen_at = now()
            if payload.kind == "agent_ready":
                call.status = "active"
        elif payload.kind == "ended":
            if not payload.status:
                raise HTTPException(422, "A terminal status is required.")
            await close_call(db, call, payload.status, payload.reason, stamp)
        elif payload.kind == "message":
            if not payload.event_id or not payload.speaker or not payload.content or not payload.content.strip():
                raise HTTPException(422, "Event ID, speaker and message are required.")
            count = await db.scalar(select(func.max(Transcript.sequence_number)).where(Transcript.call_id == call.id))
            inserted = await db.scalar(insert(Transcript).values(
                call_id=call.id, event_id=payload.event_id, speaker=payload.speaker,
                content=payload.content.strip(), timestamp=stamp, sequence_number=(count or 0) + 1,
            ).on_conflict_do_nothing(index_elements=["call_id", "event_id"]).returning(Transcript.id))
            if inserted and call.ended_at:
                job = await db.get(SummaryJob, call.id, with_for_update=True)
                if job:
                    await db.execute(delete(Summary).where(Summary.call_id == call.id))
                    job.status, job.lease_id, job.error = "queued", None, None
                    job.attempts, job.available_at = 0, now() + timedelta(seconds=8)
        return {"status": call.status}

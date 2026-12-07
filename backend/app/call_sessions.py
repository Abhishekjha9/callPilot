"""Shared admission and LiveKit room credentials for browser and mock calls."""
import os
from datetime import timedelta
from secrets import token_urlsafe

from fastapi import HTTPException
from livekit import api
from sqlalchemy import func, select, text

from .database import now
from .lifecycle import OPEN
from .models import Call, Organization, Recording
from .security import digest

AGENT_NAME = "callpilot-alex"


BUSY = "All lines are busy right now. Please try again in a few minutes."
OPEN_CALL_WINDOW = timedelta(minutes=30)  # an unreconciled call stops counting against capacity after this


def max_concurrent_calls() -> int:
    """How many calls this machine runs at once (CALLPILOT_MAX_CONCURRENT_CALLS, default 1).

    Every call runs speech-to-text, the language model and text-to-speech locally. On an 8 GB M1 a second
    simultaneous call roughly doubles response latency, so the default admits one call and tells the next caller
    the line is busy, instead of letting LiveKit drop the job silently. The voice worker reads the same setting.
    """
    try:
        return max(1, int(os.getenv("CALLPILOT_MAX_CONCURRENT_CALLS", "1")))
    except ValueError:
        return 1


async def admit(db, organization_id=None):
    """Admit a call if this machine has a free line and the organization is under its own limit (if it has one)."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('callpilot:admission', 0))"))
    recent = (Call.status.in_(OPEN), Call.created_at > now() - OPEN_CALL_WINDOW)
    open_calls = await db.scalar(select(func.count()).select_from(Call).where(*recent))
    busy = HTTPException(503, BUSY, headers={"Retry-After": "60", "Cache-Control": "no-store"})
    if open_calls >= max_concurrent_calls():
        raise busy
    organization = await db.get(Organization, organization_id) if organization_id else None
    if organization is not None and organization.max_concurrent_calls is not None:
        mine = await db.scalar(select(func.count()).select_from(Call).where(
            *recent, Call.organization_id == organization_id))
        if mine >= organization.max_concurrent_calls:
            raise busy


def room_token(settings, room: str, identity: str):
    return (
        api.AccessToken(settings.key, settings.secret)
        .with_identity(identity)
        .with_name("You")
        .with_ttl(timedelta(minutes=5))
        .with_grants(api.VideoGrants(
            room_join=True, room=room, can_subscribe=True, can_publish=True,
            can_publish_data=False, can_publish_sources=["microphone"],
        ))
        .with_room_config(api.RoomConfiguration(
            agents=[api.RoomAgentDispatch(agent_name=AGENT_NAME)],
            max_participants=2, empty_timeout=30, departure_timeout=10,
        ))
        .to_jwt()
    )


async def save_call(db, organization_id, agent_id, config, room, identity, consent, **metadata):
    capability = token_urlsafe(32) if consent else None
    call = Call(organization_id=organization_id, agent_id=agent_id, agent_snapshot=config,
                livekit_room_name=room, participant_identity=identity,
                recording_status="pending" if consent else "disabled",
                recording_consent="granted" if consent else "declined" if consent is False else "undecided",
                recording_token_hash=digest(capability) if capability else None, **metadata)
    db.add(call)
    await db.flush()
    if consent:
        db.add(Recording(organization_id=organization_id, call_id=call.id))
    return call, capability

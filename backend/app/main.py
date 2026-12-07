import logging
import os
from contextlib import asynccontextmanager
from secrets import token_urlsafe
from datetime import timedelta
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from livekit import api
from pydantic import BaseModel, StrictBool
from sqlalchemy import func, select, text

from .agents import router as agent_router, internal as agent_internal, snapshot
from .config import Settings
from .dashboard import router as dashboard_router
from .database import now, open_database
from .leads import router as lead_router
from .lifecycle import OPEN, router as lifecycle_router
from .knowledge import router as knowledge_router
from .models import ALEX_ID, Agent, Call, Recording
from .recordings import router as recording_router
from .appointments import router as appointment_router
from .tools import router as tool_router
from .integrations import inbound as inbound_router, router as integration_router
from .secretbox import KeyUnavailable, SecretCorrupted
from .storage_guard import enforce_environment, is_test_environment
from .security import ORIGIN, check_origin, dashboard_required, digest

AGENT_NAME = "callpilot-alex"


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        app.state.livekit = Settings.from_env()
    except ValueError as exc:
        logging.getLogger(__name__).warning("%s Token issuance is unavailable.", exc)
        app.state.livekit = None
    enforce_environment()  # refuse to serve a test database with production storage (and vice versa)
    engine, app.state.sessions = open_database()
    try:
        yield
    finally:
        if engine is not None:
            await engine.dispose()


app = FastAPI(title="CallPilot AI", lifespan=lifespan)


@app.exception_handler(KeyUnavailable)
@app.exception_handler(SecretCorrupted)
async def secrets_unavailable(request: Request, error: Exception):
    logging.getLogger("callpilot.secrets").error("Integration secrets are unavailable: %s", error)
    return JSONResponse({"detail": "Integration secrets are unavailable. Check the secrets key configuration."}, 503)
app.add_middleware(CORSMiddleware, allow_origins=[ORIGIN], allow_methods=["GET", "POST", "PUT", "DELETE"],
                   allow_headers=["Authorization", "Content-Type", "X-Recording-Duration", "Idempotency-Key"], allow_credentials=True)

app.include_router(lifecycle_router)
app.include_router(dashboard_router)
app.include_router(recording_router)
app.include_router(agent_router)
app.include_router(agent_internal)
app.include_router(knowledge_router)
app.include_router(lead_router)
app.include_router(appointment_router)
app.include_router(tool_router)
app.include_router(integration_router)
app.include_router(inbound_router)


@app.middleware("http")
async def private_api(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "private, no-store")
    return response


@app.get("/health")
def health(request: Request):
    # testEnvironment lets local end-to-end harnesses refuse to run against a production backend.
    return {"status": "ok", "livekitConfigured": request.app.state.livekit is not None,
            "testEnvironment": is_test_environment()}


@app.get("/api/config")
async def config(request: Request):
    factory = request.app.state.sessions
    if factory is not None:
        async with factory() as db:
            agent = await db.get(Agent, ALEX_ID)
            if agent:
                return {"agentName": agent.name, "organization": agent.organization, "language": "English"}
    return {"agentName": "Alex", "organization": "Vertexx Studio", "language": "English"}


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


async def admit(db):
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('callpilot:admission', 0))"))
    open_calls = await db.scalar(select(func.count()).select_from(Call).where(
        Call.status.in_(OPEN), Call.created_at > now() - OPEN_CALL_WINDOW))
    if open_calls >= max_concurrent_calls():
        raise HTTPException(503, BUSY, headers={"Retry-After": "60", "Cache-Control": "no-store"})


class CallInput(BaseModel):
    recording_consent: StrictBool | None = None
    agent_id: UUID | None = None
    test: StrictBool = False


@app.post("/api/livekit/token")
async def create_session(request: Request, response: Response, payload: CallInput | None = None):
    check_origin(request)
    settings = request.app.state.livekit
    if settings is None:
        raise HTTPException(503, "LiveKit credentials are missing from the backend.")
    room = f"callpilot-{uuid4().hex}"
    identity = f"caller-{uuid4().hex}"
    consent = bool(payload and payload.recording_consent)
    selected = (payload.agent_id if payload else None) or ALEX_ID
    testing = bool(payload and payload.test)
    if selected != ALEX_ID or testing:
        dashboard_required(request)
    factory = request.app.state.sessions
    if (consent or testing or selected != ALEX_ID) and factory is None:
        raise HTTPException(503, "Recording requires PostgreSQL.")
    token = (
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
    response.headers["Cache-Control"] = "no-store"
    result = {"serverUrl": settings.url, "participantToken": token}
    if factory is not None:
        capability = token_urlsafe(32) if consent else None
        async with factory.begin() as db:
            await admit(db)  # serialized, so simultaneous requests cannot both take the last line
            config = await snapshot(db, selected, testing=testing)
            call = Call(agent_id=selected, agent_snapshot=config, livekit_room_name=room, participant_identity=identity,
                        recording_status="pending" if consent else "disabled",
                        recording_consent="granted" if consent else "declined" if payload and payload.recording_consent is False else "undecided",
                        recording_token_hash=digest(capability) if capability else None)
            db.add(call)
            await db.flush()
            if consent:
                db.add(Recording(call_id=call.id))
            result.update(callId=str(call.id), recordingToken=capability, agentName=config["name"], organization=config["organization"])
    return result

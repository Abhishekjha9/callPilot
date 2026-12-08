import logging
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, StrictBool
from sqlalchemy import select

from .agents import router as agent_router, internal as agent_internal, snapshot
from .config import Settings
from .dashboard import router as dashboard_router
from .database import open_database
from .leads import router as lead_router
from .lifecycle import router as lifecycle_router
from .knowledge import router as knowledge_router
from .models import ALEX_ID, DEFAULT_ORG_ID, Agent
from .recordings import router as recording_router
from .appointments import router as appointment_router
from .tools import router as tool_router
from .integrations import inbound as inbound_router, router as integration_router
from .automations import router as automation_router, receiver as automation_receiver

from .secretbox import KeyUnavailable, SecretCorrupted
from .storage_guard import enforce_environment, is_test_environment
from .auth import router as auth_router, require
from .organizations import router as organization_router
from .security import ORIGIN, check_origin
from .call_sessions import AGENT_NAME, admit, room_token, save_call
from .telephony import router as telephony_router
from .outbound import router as outbound_router
from .sandbox import router as sandbox_router
from .vobiz_voice import router as voice_router
from .sip_outbound import router as sip_router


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
                   allow_headers=["Authorization", "Content-Type", "X-Recording-Duration", "Idempotency-Key", "X-CallPilot-Organization"], allow_credentials=True)

app.include_router(auth_router)
app.include_router(organization_router)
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
app.include_router(automation_router)
app.include_router(automation_receiver)
app.include_router(telephony_router)
app.include_router(outbound_router)
app.include_router(sandbox_router)
app.include_router(sip_router)
app.include_router(voice_router)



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
async def config():
    return {"agentName": "Alex", "organization": "Vertexx Studio", "language": "English"}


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
    consent = payload.recording_consent if payload else None
    selected = payload.agent_id if payload else None
    testing = bool(payload and payload.test)
    factory = request.app.state.sessions
    organization_id = (await require("member")(request)).organization_id if factory is not None else None
    if (consent or testing or selected is not None) and factory is None:
        raise HTTPException(503, "Recording requires PostgreSQL.")
    token = room_token(settings, room, identity)
    response.headers["Cache-Control"] = "no-store"
    result = {"serverUrl": settings.url, "participantToken": token}
    if factory is not None:
        async with factory.begin() as db:
            if selected is None:
                if organization_id == DEFAULT_ORG_ID:
                    selected = ALEX_ID
                else:
                    selected = await db.scalar(select(Agent.id).where(
                        Agent.organization_id == organization_id, Agent.active.is_(True), Agent.archived_at.is_(None)
                    ).order_by(Agent.name, Agent.id).limit(1))
                    if selected is None:
                        raise HTTPException(404, "This organization has no active agent.")
            config = await snapshot(db, selected, organization_id=organization_id, testing=testing)
            await admit(db, organization_id)  # serialized, so simultaneous requests cannot both take the last line
            call, capability = await save_call(db, organization_id, selected, config, room, identity, consent)
            result.update(callId=str(call.id), recordingToken=capability, agentName=config["name"], organization=config["organization"])
    return result

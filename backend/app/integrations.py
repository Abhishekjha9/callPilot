"""Phase 4B: transactional event outbox, durable signed webhook delivery, and inbound webhook verification.

Domain code calls ``emit`` inside its own database transaction, so an event exists exactly when the change it
describes was committed. Each subscribed integration gets a delivery row that the background worker sends with
HMAC signatures, a stable idempotency key, exponential backoff and a dead-letter state. Delivery never runs in the
voice pipeline. Destinations are limited to an allow-list of hosts (loopback only by default), so no data can leave
the machine unless the operator explicitly allows a host.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import time as clock
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .secretbox import KeyUnavailable, SecretCorrupted, SecretStore
from .database import now
from .lifecycle import sessions
from .models import Delivery, DeliveryAttempt, InboundReceipt, Integration, IntegrationEvent
from .auth import admin_required, tenant
from .security import check_origin
from .workflow_templates import TEMPLATES

log = logging.getLogger("callpilot.integrations")
EVENT_KINDS = ("appointment.booked", "appointment.cancelled", "appointment.rescheduled", "lead.captured", "call.ended", "summary.ready")
MAX_ATTEMPTS = 8
BASE_DELAY = 10
MAX_DELAY = 3600
LEASE_SECONDS = 60
REQUEST_TIMEOUT = 5
SIGNATURE_TOLERANCE = 300
INBOUND_LIMIT = 64 * 1024

# Integrations hold delivery secrets, so the whole API is limited to admins of the active organization.
router = APIRouter(prefix="/api/integrations", dependencies=[Depends(admin_required)])
inbound = APIRouter(prefix="/api/webhooks")


# --- Credentials ---------------------------------------------------------------------------------------------

# Secrets are sealed with AES-256-GCM. The keys are kept apart from the ciphertext (see secretbox.py).
CredentialStore = SecretStore


def hint(secret: str | None) -> str | None:
    return ("…" + secret[-4:]) if secret else None


def allowed_hosts() -> set[str]:
    return {h.strip().lower() for h in os.getenv("INTEGRATION_ALLOWED_HOSTS", "127.0.0.1,localhost,::1").split(",") if h.strip()}


def mock_destination_allowed(url: str, payload: dict) -> bool:
    return not payload.get("mock_outbound") or urlsplit(url).hostname in {"127.0.0.1", "::1", "localhost"}


def host_allowed(url: str) -> bool:
    return (urlsplit(url).hostname or "").lower() in allowed_hosts()


# --- Signing -------------------------------------------------------------------------------------------------

def sign(secret: str, timestamp: int, body: bytes) -> str:
    return "v1=" + hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def verify(secret: str, timestamp: str, body: bytes, signature: str, *, current: float | None = None) -> str | None:
    """Return None when valid, otherwise a reason code."""
    try:
        stamp = int(timestamp)
    except (TypeError, ValueError):
        return "invalid_timestamp"
    if abs((current or clock.time()) - stamp) > SIGNATURE_TOLERANCE:
        return "stale_timestamp"
    expected = sign(secret, stamp, body)
    if not hmac.compare_digest(expected.encode(), (signature or "").encode()):
        return "invalid_signature"
    return None


# --- Outbox --------------------------------------------------------------------------------------------------

async def emit(db, organization_id: UUID, kind: str, payload: dict, *, only: UUID | None = None):
    """Record an event and its deliveries in the caller's transaction (transactional outbox).

    Events fan out only to integrations of the organization that owns the change."""
    event = IntegrationEvent(organization_id=organization_id, kind=kind, payload=payload)
    db.add(event)
    await db.flush()
    query = select(Integration).where(Integration.organization_id == organization_id, Integration.active.is_(True))
    if only is not None:
        query = select(Integration).where(Integration.organization_id == organization_id, Integration.id == only)
    for integration in await db.scalars(query):
        if not mock_destination_allowed(integration.url, payload):
            continue
        if only is None and integration.workflow_template == "call-completed" and payload.get("status") != "completed":
            continue
        if only is not None or kind in integration.events:
            db.add(Delivery(organization_id=organization_id, event_id=event.id, integration_id=integration.id,
                            next_attempt_at=now()))
    return event


def envelope(integration, event) -> dict:
    if integration.kind == "n8n":
        # n8n Webhook nodes expose top-level JSON fields directly to downstream nodes.
        return {"event": event.kind, "event_id": str(event.id), "occurred_at": event.created_at.isoformat(), **event.payload}
    return {"id": str(event.id), "type": event.kind, "created_at": event.created_at.isoformat(), "data": event.payload}


def signed_body(integration, event) -> bytes:
    return json.dumps(envelope(integration, event), separators=(",", ":"), default=str, sort_keys=True).encode()


def backoff(attempt: int) -> timedelta:
    delay = min(MAX_DELAY, BASE_DELAY * 2 ** (attempt - 1))
    return timedelta(seconds=delay * random.uniform(0.8, 1.2))


async def lease_due(factory, limit=10):
    async with factory.begin() as db:
        rows = list(await db.scalars(select(Delivery).where(
            Delivery.status.in_(("pending", "delivering")), Delivery.next_attempt_at <= now(),
        ).order_by(Delivery.next_attempt_at).limit(limit).with_for_update(skip_locked=True)))
        leased = []
        for delivery in rows:
            delivery.status, delivery.lease_id = "delivering", uuid4()
            delivery.next_attempt_at = now() + timedelta(seconds=LEASE_SECONDS)  # an abandoned lease becomes due again
            delivery.attempts += 1
            integration = await db.get(Integration, delivery.integration_id)
            event = await db.get(IntegrationEvent, delivery.event_id)
            leased.append((delivery.id, delivery.lease_id, delivery.attempts, integration, event))
        return leased


async def send(client, store, integration, event, attempt) -> tuple[int | None, str | None, bool]:
    """Return (status code, error, retryable)."""
    if not integration.active:
        return None, "integration_inactive", False
    if not host_allowed(integration.url) or not mock_destination_allowed(integration.url, event.payload):
        return None, "host_not_allowed", False
    try:
        secrets = store.get(integration.id)
    except KeyUnavailable:
        return None, "credential_key_unavailable", True  # an operator can restore the key; do not dead-letter
    except SecretCorrupted:
        return None, "credential_invalid", False
    if not secrets.get("signing"):
        return None, "credential_missing", False
    body = signed_body(integration, event)
    stamp = int(clock.time())
    headers = {
        "Content-Type": "application/json", "User-Agent": "CallPilot-Webhooks/1",
        "X-CallPilot-Event": event.kind, "X-CallPilot-Event-Id": str(event.id), "X-CallPilot-Attempt": str(attempt),
        "X-CallPilot-Timestamp": str(stamp), "X-CallPilot-Signature": sign(secrets["signing"], stamp, body),
        "Idempotency-Key": f"{event.id}:{integration.id}",
    }
    if secrets.get("auth"):
        headers[integration.auth_header or "Authorization"] = secrets["auth"]
    try:
        response = await client.post(integration.url, content=body, headers=headers)
    except httpx.TimeoutException:
        return None, "timeout", True
    except httpx.HTTPError as exc:
        return None, type(exc).__name__, True
    if 200 <= response.status_code < 300:
        return response.status_code, None, False
    retryable = response.status_code in (408, 409, 425, 429) or response.status_code >= 500
    return response.status_code, f"HTTP {response.status_code}", retryable


async def deliver_due(factory, store: CredentialStore | None = None, client: httpx.AsyncClient | None = None):
    store = store or CredentialStore()
    leased = await lease_due(factory)
    if not leased:
        return 0
    owned = client is None
    client = client or httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=False, trust_env=False)
    try:
        for delivery_id, lease, attempt, integration, event in leased:
            started = clock.monotonic()
            code, error, retryable = await send(client, store, integration, event, attempt)
            async with factory.begin() as db:
                delivery = await db.get(Delivery, delivery_id, with_for_update=True)
                if delivery is None or delivery.lease_id != lease:
                    continue
                if error is None and integration.workflow_template and delivery.workflow_receipt is None:
                    error, retryable = "workflow_receipt_missing", True
                delivery.lease_id, delivery.last_status_code, delivery.last_error = None, code, error
                if error is None:
                    outcome, delivery.status, delivery.delivered_at = "succeeded", "succeeded", now()
                elif retryable and attempt < MAX_ATTEMPTS:
                    outcome, delivery.status = "retry", "pending"
                    delivery.next_attempt_at = now() + backoff(attempt)
                else:
                    outcome, delivery.status = "dead", "dead"
                db.add(DeliveryAttempt(delivery_id=delivery.id, attempt=attempt, status_code=code, outcome=outcome,
                                       error=error, duration_ms=int((clock.monotonic() - started) * 1000)))
    finally:
        if owned:
            await client.aclose()
    return len(leased)


# --- Dashboard API -------------------------------------------------------------------------------------------

EventKind = Literal["appointment.booked", "appointment.cancelled", "appointment.rescheduled", "lead.captured",
                    "call.ended", "summary.ready"]
Secret = Annotated[str, StringConstraints(strip_whitespace=True, min_length=8, max_length=500)]


class IntegrationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    kind: Literal["webhook", "n8n"] = "webhook"
    url: AnyHttpUrl
    events: list[EventKind] = Field(min_length=1, max_length=len(EVENT_KINDS))
    active: bool = True
    inbound_enabled: bool = False
    auth_header: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]{1,60}$")] | None = None
    auth_token: Secret | None = None  # write-only; an empty string clears it on update

    @field_validator("url")
    @classmethod
    def local_only(cls, value):
        if not host_allowed(str(value)):
            raise ValueError("This host is not allowed. Only hosts in INTEGRATION_ALLOWED_HOSTS can receive events.")
        return value

    @field_validator("events")
    @classmethod
    def unique(cls, value):
        return sorted(set(value))


class IntegrationResult(BaseModel):
    id: UUID
    name: str
    kind: str
    url: str
    events: list[str]
    active: bool
    inbound_enabled: bool
    auth_header: str | None
    workflow_template: str | None
    signing_secret_hint: str | None
    inbound_secret_hint: str | None
    auth_token_hint: str | None
    created_at: datetime
    updated_at: datetime


class IntegrationCreated(IntegrationResult):
    signing_secret: str
    inbound_secret: str


def serialize(integration, store):
    secrets = store.get(integration.id)
    return IntegrationResult(
        id=integration.id, name=integration.name, kind=integration.kind, url=integration.url, events=integration.events,
        active=integration.active, inbound_enabled=integration.inbound_enabled, auth_header=integration.auth_header,
        workflow_template=integration.workflow_template,
        signing_secret_hint=hint(secrets.get("signing")), inbound_secret_hint=hint(secrets.get("inbound")),
        auth_token_hint="configured" if secrets.get("auth") else None,
        created_at=integration.created_at, updated_at=integration.updated_at)


@router.get("")
async def list_integrations(request: Request) -> list[IntegrationResult]:
    store = CredentialStore()
    async with sessions(request)() as db:
        return [serialize(i, store) for i in await db.scalars(select(Integration).where(
            Integration.organization_id == tenant(request)).order_by(Integration.name, Integration.id))]


@router.post("", status_code=201)
async def create_integration(request: Request, payload: IntegrationInput) -> IntegrationCreated:
    check_origin(request)
    store = CredentialStore()
    signing, inbound_secret = token_urlsafe(32), token_urlsafe(32)
    async with sessions(request).begin() as db:
        integration = Integration(organization_id=tenant(request), name=payload.name, kind=payload.kind, url=str(payload.url), events=payload.events,
                                  active=payload.active, inbound_enabled=payload.inbound_enabled,
                                  auth_header=payload.auth_header)
        db.add(integration)
        await db.flush()
        store.put(integration.id, signing=signing, inbound=inbound_secret, auth=payload.auth_token)
        result = serialize(integration, store)
    # Secrets are returned exactly once so the receiver can be configured; afterwards only hints are shown.
    return IntegrationCreated(**result.model_dump(), signing_secret=signing, inbound_secret=inbound_secret)


async def get_integration(db, integration_id, organization_id, lock=False):
    query = select(Integration).where(Integration.id == integration_id, Integration.organization_id == organization_id)
    integration = await db.scalar(query.with_for_update() if lock else query)
    if integration is None:
        raise HTTPException(404, "Integration not found.")
    return integration


@router.put("/{integration_id}")
async def update_integration(request: Request, integration_id: UUID, payload: IntegrationInput) -> IntegrationResult:
    check_origin(request)
    store = CredentialStore()
    async with sessions(request).begin() as db:
        integration = await get_integration(db, integration_id, tenant(request), lock=True)
        if integration.workflow_template:
            raise HTTPException(409, "Manage this endpoint through the workflow settings.")
        for key in ("name", "kind", "events", "active", "inbound_enabled", "auth_header"):
            setattr(integration, key, getattr(payload, key))
        integration.url, integration.updated_at = str(payload.url), now()
        if payload.auth_token is not None:
            store.put(integration.id, auth=payload.auth_token)
        return serialize(integration, store)


@router.post("/{integration_id}/rotate-secrets")
async def rotate(request: Request, integration_id: UUID) -> IntegrationCreated:
    check_origin(request)
    store = CredentialStore()
    signing, inbound_secret = token_urlsafe(32), token_urlsafe(32)
    async with sessions(request).begin() as db:
        integration = await get_integration(db, integration_id, tenant(request), lock=True)
        if integration.workflow_template:
            raise HTTPException(409, "Managed workflow credentials stay inside CallPilot.")
        store.put(integration.id, signing=signing, inbound=inbound_secret)
        integration.updated_at = now()
        return IntegrationCreated(**serialize(integration, store).model_dump(), signing_secret=signing,
                                  inbound_secret=inbound_secret)


@router.post("/{integration_id}/test", status_code=202)
async def send_test(request: Request, integration_id: UUID):
    check_origin(request)
    async with sessions(request).begin() as db:
        integration = await get_integration(db, integration_id, tenant(request))
        if integration.workflow_template and not integration.active:
            raise HTTPException(409, "Resume this workflow before sending a test.")
        template = TEMPLATES.get(integration.workflow_template)
        payload = {"message": "CallPilot test event", "synthetic": True}
        if template and template.event == "call.ended":
            payload["status"] = "completed"
        event = await emit(db, tenant(request), template.event if template else "integration.test", payload,
                           only=integration_id)
        return {"event_id": str(event.id)}


class DeliveryRow(BaseModel):
    id: UUID
    event_id: UUID
    event_kind: str
    integration_id: UUID
    integration_name: str
    status: str
    attempts: int
    next_attempt_at: datetime
    last_status_code: int | None
    last_error: str | None
    created_at: datetime
    delivered_at: datetime | None


class AttemptRow(BaseModel):
    attempt: int
    status_code: int | None
    outcome: str
    error: str | None
    duration_ms: int
    created_at: datetime


class DeliveryDetail(DeliveryRow):
    attempts_history: list[AttemptRow]
    payload: dict
    workflow_receipt: dict | None


class DeliveryPage(BaseModel):
    items: list[DeliveryRow]
    total: int
    page: int
    page_size: int


def delivery_query():
    return select(Delivery, IntegrationEvent.kind, Integration.name).join(
        IntegrationEvent, IntegrationEvent.id == Delivery.event_id).join(Integration, Integration.id == Delivery.integration_id)


def delivery_row(delivery, kind, name):
    return DeliveryRow(id=delivery.id, event_id=delivery.event_id, event_kind=kind, integration_id=delivery.integration_id,
                       integration_name=name, status=delivery.status, attempts=delivery.attempts,
                       next_attempt_at=delivery.next_attempt_at, last_status_code=delivery.last_status_code,
                       last_error=delivery.last_error, created_at=delivery.created_at, delivered_at=delivery.delivered_at)


@router.get("/deliveries")
async def deliveries(request: Request, status: Literal["pending", "delivering", "succeeded", "dead"] | None = None,
                     integration_id: UUID | None = None, page: int = Query(1, ge=1, le=100000),
                     page_size: int = Query(25, ge=1, le=100)) -> DeliveryPage:
    filters = [Delivery.organization_id == tenant(request)]
    if status:
        filters.append(Delivery.status == status)
    if integration_id:
        filters.append(Delivery.integration_id == integration_id)
    async with sessions(request)() as db:
        total = await db.scalar(select(func.count()).select_from(Delivery).where(*filters))
        rows = await db.execute(delivery_query().where(*filters).order_by(Delivery.created_at.desc(), Delivery.id)
                                .offset((page - 1) * page_size).limit(page_size))
        return DeliveryPage(items=[delivery_row(*row) for row in rows], total=total, page=page, page_size=page_size)


@router.get("/deliveries/{delivery_id}")
async def delivery_detail(request: Request, delivery_id: UUID) -> DeliveryDetail:
    async with sessions(request)() as db:
        row = (await db.execute(delivery_query().where(Delivery.id == delivery_id,
                                                       Delivery.organization_id == tenant(request)))).first()
        if row is None:
            raise HTTPException(404, "Delivery not found.")
        attempts = await db.scalars(select(DeliveryAttempt).where(DeliveryAttempt.delivery_id == delivery_id)
                                    .order_by(DeliveryAttempt.attempt, DeliveryAttempt.created_at))
        event = await db.get(IntegrationEvent, row[0].event_id)
        return DeliveryDetail(**delivery_row(*row).model_dump(), payload=event.payload,
                              workflow_receipt=row[0].workflow_receipt, attempts_history=[
            AttemptRow.model_validate(a, from_attributes=True) for a in attempts])


@router.post("/deliveries/{delivery_id}/retry")
async def retry_delivery(request: Request, delivery_id: UUID) -> DeliveryRow:
    """Requeue a dead-lettered delivery. The receiver de-duplicates with the unchanged idempotency key."""
    check_origin(request)
    async with sessions(request).begin() as db:
        delivery = await db.scalar(select(Delivery).where(
            Delivery.id == delivery_id, Delivery.organization_id == tenant(request)).with_for_update())
        if delivery is None:
            raise HTTPException(404, "Delivery not found.")
        if delivery.status != "dead":
            raise HTTPException(409, "Only dead-lettered deliveries can be retried.")
        delivery.status, delivery.attempts, delivery.next_attempt_at, delivery.last_error = "pending", 0, now(), None
        await db.flush()
        return delivery_row(*(await db.execute(delivery_query().where(Delivery.id == delivery_id))).first())


# --- Inbound webhooks ----------------------------------------------------------------------------------------

@inbound.post("/inbound/{integration_id}", status_code=202)
async def receive(request: Request, integration_id: UUID,
                  timestamp: Annotated[str, Header(alias="X-CallPilot-Timestamp")],
                  signature: Annotated[str, Header(alias="X-CallPilot-Signature", max_length=100)],
                  event_id: Annotated[str, Header(alias="X-CallPilot-Event-Id", pattern=r"^[A-Za-z0-9_.:\-]{8,120}$")]):
    """Accept a signed callback (for example from n8n). Rejects stale timestamps, bad signatures and replays."""
    body = await request.body()
    if len(body) > INBOUND_LIMIT:
        raise HTTPException(413, "Payload too large.")
    async with sessions(request).begin() as db:
        integration = await db.get(Integration, integration_id)
        secret = CredentialStore().get(integration_id).get("inbound") if integration else None
        if integration is None or not integration.active or not integration.inbound_enabled or not secret:
            raise HTTPException(404, "Unknown webhook.")
        if (reason := verify(secret, timestamp, body, signature)) is not None:
            log.warning("Inbound webhook rejected: %s", reason)
            raise HTTPException(401, "Webhook verification failed.")
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            raise HTTPException(422, "The body must be JSON.") from None
        try:
            async with db.begin_nested():
                db.add(InboundReceipt(integration_id=integration_id, event_id=event_id, signed_at=datetime.fromtimestamp(
                    int(timestamp), timezone.utc), payload=payload if isinstance(payload, dict) else {"value": payload}))
                await db.flush()
        except IntegrityError:
            raise HTTPException(409, "This webhook was already received.") from None
        return {"status": "accepted"}


async def run_forever(factory, interval=2):
    while True:
        try:
            await deliver_due(factory)
        except Exception:
            log.exception("Webhook delivery failed.")
        await asyncio.sleep(interval)

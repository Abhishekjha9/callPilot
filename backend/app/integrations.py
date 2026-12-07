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
import stat
import time as clock
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import token_urlsafe
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .config import ROOT
from .database import now
from .lifecycle import sessions
from .models import Delivery, DeliveryAttempt, InboundReceipt, Integration, IntegrationEvent
from .security import check_origin, dashboard_required

log = logging.getLogger("callpilot.integrations")
EVENT_KINDS = ("appointment.booked", "appointment.cancelled", "appointment.rescheduled", "lead.captured", "call.ended")
MAX_ATTEMPTS = 8
BASE_DELAY = 10
MAX_DELAY = 3600
LEASE_SECONDS = 60
REQUEST_TIMEOUT = 5
SIGNATURE_TOLERANCE = 300
INBOUND_LIMIT = 64 * 1024

router = APIRouter(prefix="/api/integrations", dependencies=[Depends(dashboard_required)])
inbound = APIRouter(prefix="/api/webhooks")


# --- Credentials ---------------------------------------------------------------------------------------------

class CredentialStore:
    """Integration secrets kept outside PostgreSQL in an owner-only file (mode 0600) under .callpilot/.

    The database and API only ever hold short hints. This store is the single place to swap in encrypted storage
    (for example the macOS Keychain or Fernet) without touching callers.
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path or os.getenv("CALLPILOT_SECRET_FILE") or ROOT.parent / ".callpilot" / "integration-secrets.json")

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}

    def get(self, integration_id) -> dict:
        return self._read().get(str(integration_id), {})

    def put(self, integration_id, **values):
        data = self._read()
        record = data.get(str(integration_id), {})
        record.update({key: value for key, value in values.items() if value is not None})
        for key in [key for key, value in values.items() if value == ""]:
            record.pop(key, None)
        data[str(integration_id)] = record
        self._write(data)

    def delete(self, integration_id):
        data = self._read()
        if data.pop(str(integration_id), None) is not None:
            self._write(data)

    def _write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(data, handle)
        os.replace(temporary, self.path)
        os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)


def hint(secret: str | None) -> str | None:
    return ("…" + secret[-4:]) if secret else None


def allowed_hosts() -> set[str]:
    return {h.strip().lower() for h in os.getenv("INTEGRATION_ALLOWED_HOSTS", "127.0.0.1,localhost,::1").split(",") if h.strip()}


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
    if not hmac.compare_digest(expected, signature or ""):
        return "invalid_signature"
    return None


# --- Outbox --------------------------------------------------------------------------------------------------

async def emit(db, kind: str, payload: dict, *, only: UUID | None = None):
    """Record an event and its deliveries in the caller's transaction (transactional outbox)."""
    event = IntegrationEvent(kind=kind, payload=payload)
    db.add(event)
    await db.flush()
    query = select(Integration).where(Integration.active.is_(True))
    if only is not None:
        query = select(Integration).where(Integration.id == only)
    for integration in await db.scalars(query):
        if only is not None or kind in integration.events:
            db.add(Delivery(event_id=event.id, integration_id=integration.id, next_attempt_at=now()))
    return event


def envelope(integration, event) -> dict:
    if integration.kind == "n8n":
        # n8n Webhook nodes expose top-level JSON fields directly to downstream nodes.
        return {"event": event.kind, "event_id": str(event.id), "occurred_at": event.created_at.isoformat(), **event.payload}
    return {"id": str(event.id), "type": event.kind, "created_at": event.created_at.isoformat(), "data": event.payload}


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
    if not host_allowed(integration.url):
        return None, "host_not_allowed", False
    secrets = store.get(integration.id)
    if not secrets.get("signing"):
        return None, "credential_missing", False
    body = json.dumps(envelope(integration, event), separators=(",", ":"), default=str).encode()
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
    client = client or httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=False)
    try:
        for delivery_id, lease, attempt, integration, event in leased:
            started = clock.monotonic()
            code, error, retryable = await send(client, store, integration, event, attempt)
            async with factory.begin() as db:
                delivery = await db.get(Delivery, delivery_id, with_for_update=True)
                if delivery is None or delivery.lease_id != lease:
                    continue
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

EventKind = Literal["appointment.booked", "appointment.cancelled", "appointment.rescheduled", "lead.captured", "call.ended"]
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
        signing_secret_hint=hint(secrets.get("signing")), inbound_secret_hint=hint(secrets.get("inbound")),
        auth_token_hint="configured" if secrets.get("auth") else None,
        created_at=integration.created_at, updated_at=integration.updated_at)


@router.get("")
async def list_integrations(request: Request) -> list[IntegrationResult]:
    store = CredentialStore()
    async with sessions(request)() as db:
        return [serialize(i, store) for i in await db.scalars(select(Integration).order_by(Integration.name, Integration.id))]


@router.post("", status_code=201)
async def create_integration(request: Request, payload: IntegrationInput) -> IntegrationCreated:
    check_origin(request)
    store = CredentialStore()
    signing, inbound_secret = token_urlsafe(32), token_urlsafe(32)
    async with sessions(request).begin() as db:
        integration = Integration(name=payload.name, kind=payload.kind, url=str(payload.url), events=payload.events,
                                  active=payload.active, inbound_enabled=payload.inbound_enabled,
                                  auth_header=payload.auth_header)
        db.add(integration)
        await db.flush()
        store.put(integration.id, signing=signing, inbound=inbound_secret, auth=payload.auth_token)
        result = serialize(integration, store)
    # Secrets are returned exactly once so the receiver can be configured; afterwards only hints are shown.
    return IntegrationCreated(**result.model_dump(), signing_secret=signing, inbound_secret=inbound_secret)


async def get_integration(db, integration_id, lock=False):
    integration = await db.get(Integration, integration_id, with_for_update=lock)
    if integration is None:
        raise HTTPException(404, "Integration not found.")
    return integration


@router.put("/{integration_id}")
async def update_integration(request: Request, integration_id: UUID, payload: IntegrationInput) -> IntegrationResult:
    check_origin(request)
    store = CredentialStore()
    async with sessions(request).begin() as db:
        integration = await get_integration(db, integration_id, lock=True)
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
        integration = await get_integration(db, integration_id, lock=True)
        store.put(integration.id, signing=signing, inbound=inbound_secret)
        integration.updated_at = now()
        return IntegrationCreated(**serialize(integration, store).model_dump(), signing_secret=signing,
                                  inbound_secret=inbound_secret)


@router.post("/{integration_id}/test", status_code=202)
async def send_test(request: Request, integration_id: UUID):
    check_origin(request)
    async with sessions(request).begin() as db:
        await get_integration(db, integration_id)
        event = await emit(db, "integration.test", {"message": "CallPilot test event", "synthetic": True}, only=integration_id)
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
    filters = []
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
        row = (await db.execute(delivery_query().where(Delivery.id == delivery_id))).first()
        if row is None:
            raise HTTPException(404, "Delivery not found.")
        attempts = await db.scalars(select(DeliveryAttempt).where(DeliveryAttempt.delivery_id == delivery_id)
                                    .order_by(DeliveryAttempt.attempt, DeliveryAttempt.created_at))
        event = await db.get(IntegrationEvent, row[0].event_id)
        return DeliveryDetail(**delivery_row(*row).model_dump(), payload=event.payload, attempts_history=[
            AttemptRow.model_validate(a, from_attributes=True) for a in attempts])


@router.post("/deliveries/{delivery_id}/retry")
async def retry_delivery(request: Request, delivery_id: UUID) -> DeliveryRow:
    """Requeue a dead-lettered delivery. The receiver de-duplicates with the unchanged idempotency key."""
    check_origin(request)
    async with sessions(request).begin() as db:
        delivery = await db.get(Delivery, delivery_id, with_for_update=True)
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

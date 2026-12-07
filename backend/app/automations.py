"""Tenant-owned workflow definitions and signed, idempotent mock destinations."""
import json
import os
from secrets import token_urlsafe
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, StringConstraints
from sqlalchemy import select

from .auth import admin_required, tenant
from .database import now
from .integrations import CredentialStore, IntegrationResult, get_integration, host_allowed, serialize, signed_body, verify
from .lifecycle import sessions
from .models import Delivery, Integration, IntegrationEvent
from .workflow_templates import TEMPLATES, n8n_workflow, workflow_path

router = APIRouter(prefix="/api/workflows", dependencies=[Depends(admin_required)])
receiver = APIRouter(prefix="/api/webhooks/workflows")
MAX_BODY = 64 * 1024
LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def base_url(variable: str, default: str, hosts: set[str]) -> str:
    value = os.getenv(variable, default).rstrip("/")
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        url, port = None, None
    if (url is None or url.scheme not in {"http", "https"} or url.hostname not in hosts
            or url.username is not None or url.path or url.query or url.fragment or port == 0):
        raise HTTPException(503, f"{variable} must be a local HTTP origin.")
    return value


@router.get("/templates")
async def templates():
    return [{"id": key, "name": template.name, "event": template.event, "destination": template.destination}
            for key, template in TEMPLATES.items()]


class CreateWorkflow(BaseModel):
    template: str
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


@router.post("", status_code=201)
async def create_workflow(request: Request, payload: CreateWorkflow) -> IntegrationResult:
    template = TEMPLATES.get(payload.template)
    if template is None:
        raise HTTPException(422, "Unknown workflow template.")
    integration_id = uuid4()
    base = base_url("CALLPILOT_N8N_ORIGIN", "http://127.0.0.1:5678", LOOPBACK)
    url = f"{base}/webhook/{workflow_path(integration_id)}"
    if not host_allowed(url):
        raise HTTPException(503, "The n8n origin must be in the integration host allow-list.")
    store = CredentialStore()
    async with sessions(request).begin() as db:
        workflow = Integration(id=integration_id, organization_id=tenant(request), name=payload.name, kind="n8n",
                               workflow_template=payload.template, url=url, events=[template.event], active=False)
        db.add(workflow)
        await db.flush()
        store.put(workflow.id, signing=token_urlsafe(32))
        return serialize(workflow, store)


async def managed_workflow(db, integration_id, organization_id, *, lock=False):
    workflow = await get_integration(db, integration_id, organization_id, lock=lock)
    if workflow.workflow_template not in TEMPLATES:
        raise HTTPException(404, "Workflow not found.")
    return workflow


@router.get("/{integration_id}/template")
async def export_workflow(request: Request, integration_id: UUID):
    async with sessions(request)() as db:
        workflow = await managed_workflow(db, integration_id, tenant(request))
        base = base_url("CALLPILOT_N8N_RECEIVER_ORIGIN", "http://host.docker.internal:8000",
                        LOOPBACK | {"host.docker.internal"})
        spec = n8n_workflow(workflow.id, workflow.name, TEMPLATES[workflow.workflow_template], base)
        return Response(json.dumps(spec, indent=2) + "\n", media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="callpilot-{workflow.id}.json"'})


class WorkflowEdit(BaseModel):
    active: bool


@router.put("/{integration_id}")
async def edit_workflow(request: Request, integration_id: UUID, payload: WorkflowEdit) -> IntegrationResult:
    async with sessions(request).begin() as db:
        workflow = await managed_workflow(db, integration_id, tenant(request), lock=True)
        workflow.active = payload.active
        workflow.updated_at = now()
        await db.flush()
        return serialize(workflow, CredentialStore())


@receiver.post("/{integration_id}")
async def record_execution(
    request: Request, integration_id: UUID,
    timestamp: Annotated[str, Header(alias="X-CallPilot-Timestamp", max_length=20)],
    signature: Annotated[str, Header(alias="X-CallPilot-Signature", max_length=100)],
    key: Annotated[str, Header(alias="Idempotency-Key", max_length=80)],
    execution_id: Annotated[str, Header(alias="X-CallPilot-Execution-Id", pattern=r"^[a-zA-Z0-9_-]{1,64}$")],
):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY:
            raise HTTPException(413, "Payload too large.")
    raw = bytes(body)
    event_id, _, _ = key.partition(":")
    try:
        event_uuid = UUID(event_id)
    except ValueError:
        raise HTTPException(400, "Invalid idempotency key.") from None
    if key != f"{event_uuid}:{integration_id}":
        raise HTTPException(400, "Invalid idempotency key.")

    async with sessions(request).begin() as db:
        workflow = await db.get(Integration, integration_id)
        if workflow is None or not workflow.active or workflow.workflow_template not in TEMPLATES:
            raise HTTPException(404, "Workflow not found.")
        secret = CredentialStore().get(workflow.id).get("signing")
        if not secret or verify(secret, timestamp, raw, signature) is not None:
            raise HTTPException(401, "Webhook verification failed.")

        row = (await db.execute(select(Delivery, IntegrationEvent).join(
            IntegrationEvent, (IntegrationEvent.id == Delivery.event_id)
            & (IntegrationEvent.organization_id == Delivery.organization_id)
        ).where(Delivery.integration_id == workflow.id, Delivery.organization_id == workflow.organization_id,
                Delivery.event_id == event_uuid).with_for_update(of=Delivery))).first()
        if row is None:
            raise HTTPException(404, "Delivery not found.")
        delivery, event = row
        template = TEMPLATES[workflow.workflow_template]
        if event.kind != template.event or raw != signed_body(workflow, event):
            raise HTTPException(403, "Payload does not match the queued workflow event.")
        if delivery.workflow_receipt is None:
            if delivery.status != "delivering":
                raise HTTPException(409, "This delivery has no active attempt.")
            delivery.workflow_receipt = {
                "id": str(delivery.id), "destination": template.destination, "execution_id": execution_id,
                "recorded_at": now().isoformat(), "event": event.kind, "data": event.payload,
            }
        return {"status": "recorded", "receipt_id": str(delivery.id)}

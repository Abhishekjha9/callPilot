import time
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx
from sqlalchemy import update


from backend.app.database import now
from backend.app.integrations import CredentialStore, deliver_due, emit, sign
from backend.app.leads import LeadDraft
from backend.app.models import Call, Delivery, SummaryJob
from backend.app.worker import Analysis, process_job
from backend.app.workflow_templates import TEMPLATES

from backend.tests.test_tenancy import SERVICE, TenancyBase, agent_body, run_db


class WorkflowTests(TenancyBase):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.client(), self.client()
        self.org_a = UUID(self.signup(self.a, "workflows@a.test", "Workflow A")["organization"]["id"])
        self.org_b = UUID(self.signup(self.b, "workflows@b.test", "Workflow B")["organization"]["id"])

    def create(self, owner, template):
        response = owner.post("/api/workflows", json={"name": template, "template": template})
        response.raise_for_status()
        workflow = response.json()
        self.assertFalse(workflow["active"])
        self.assertNotIn("signing_secret", workflow)
        owner.put("/api/workflows/" + workflow["id"], json={"active": True}).raise_for_status()
        return workflow

    def send_through_receiver(self, request):
        workflow_id = request.url.path.removeprefix("/webhook/callpilot-")
        response = self.a.post("/api/webhooks/workflows/" + workflow_id, content=request.content, headers={
            **dict(request.headers), "X-CallPilot-Execution-Id": "test-execution",
        })
        return httpx.Response(response.status_code)

    def run_delivery(self, handler):
        async def dispatch(factory):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await deliver_due(factory, client=client)
        return run_db(dispatch)

    def deliveries(self, owner):
        return owner.get("/api/integrations/deliveries").json()["items"]

    def test_all_templates_and_cross_tenant_access(self):
        a_workflows = {key: self.create(self.a, key) for key in TEMPLATES}
        b_workflow = self.create(self.b, "lead-capture")
        for workflow in a_workflows.values():
            path = "/api/workflows/" + workflow["id"]
            self.assertEqual(self.b.get(path + "/template").status_code, 404)
            self.assertEqual(self.b.put(path, json={"active": False}).status_code, 404)
            self.assertEqual(self.b.post("/api/integrations/" + workflow["id"] + "/test").status_code, 404)
            definition = self.a.get(path + "/template").json()
            self.assertTrue(definition["nodes"][0]["parameters"]["options"]["rawBody"])
            self.assertIn(workflow["id"], definition["nodes"][1]["parameters"]["url"])
            self.assertNotIn(CredentialStore().get(workflow["id"])["signing"], str(definition))

        async def queue(factory):
            async with factory.begin() as db:
                for template in TEMPLATES.values():
                    await emit(db, self.org_a, template.event, {"status": "completed", "marker": "Customer A ✓"})
                await emit(db, self.org_a, "call.ended", {"status": "failed"})
                await emit(db, self.org_b, "lead.captured", {"marker": "Customer B"})
        run_db(queue)
        self.assertEqual(self.run_delivery(self.send_through_receiver), 6)
        mine, theirs = self.deliveries(self.a), self.deliveries(self.b)
        self.assertEqual({d["integration_id"] for d in mine}, {w["id"] for w in a_workflows.values()})
        self.assertEqual(len(mine), 5)
        self.assertEqual([d["integration_id"] for d in theirs], [b_workflow["id"]])
        self.assertEqual({d["status"] for d in mine + theirs}, {"succeeded"})
        for row in mine:
            path = "/api/integrations/deliveries/" + row["id"]
            detail = self.a.get(path).json()
            self.assertEqual(detail["workflow_receipt"]["data"]["marker"], "Customer A ✓")
            self.assertEqual(detail["workflow_receipt"]["destination"],
                             next(t.destination for t in TEMPLATES.values() if t.event == row["event_kind"]))
            self.assertEqual(self.b.get(path).status_code, 404)
            self.assertEqual(self.b.post(path + "/retry").status_code, 404)

    def test_retry_reuses_receipt_and_invalid_callbacks_are_rejected(self):
        workflow = self.create(self.a, "lead-capture")
        other = self.create(self.b, "lead-capture")
        path = "/api/webhooks/workflows/" + workflow["id"]
        self.a.post("/api/integrations/" + workflow["id"] + "/test").raise_for_status()
        first = {}

        def lose_ack(request):
            first.update(body=request.content, headers={**dict(request.headers), "X-CallPilot-Execution-Id": "original"})
            for headers, body in (
                (first["headers"], request.content + b" "),
                ({**first["headers"], "x-callpilot-timestamp": str(int(time.time()) - 500)}, request.content),
            ):
                self.assertEqual(self.a.post(path, headers=headers, content=body).status_code, 401)
            wrong_org = "/api/webhooks/workflows/" + other["id"]
            token = first["headers"]["idempotency-key"].split(":")[0]
            self.assertEqual(self.b.post(wrong_org, content=request.content, headers={
                **first["headers"], "idempotency-key": f"{token}:{other['id']}",
            }).status_code, 401)
            body = request.content + b" "
            stamp = int(first["headers"]["x-callpilot-timestamp"])
            modified = sign(CredentialStore().get(workflow["id"])["signing"], stamp, body)
            self.assertEqual(self.a.post(path, content=body, headers={
                **first["headers"], "x-callpilot-signature": modified,
            }).status_code, 403)
            self.a.post(path, content=first["body"], headers=first["headers"]).raise_for_status()
            return httpx.Response(503)

        self.assertEqual(self.run_delivery(lose_ack), 1)
        row = self.deliveries(self.a)[0]
        self.assertEqual(row["status"], "pending")

        async def due(factory):
            async with factory.begin() as db:
                await db.execute(update(Delivery).values(next_attempt_at=now() - timedelta(seconds=1)))
        run_db(due)

        def retry(request):
            self.assertEqual(request.headers["idempotency-key"], first["headers"]["idempotency-key"])
            return self.send_through_receiver(request)

        self.assertEqual(self.run_delivery(retry), 1)
        detail = self.a.get("/api/integrations/deliveries/" + row["id"]).json()
        self.assertEqual(detail["status"], "succeeded")
        self.assertEqual(detail["workflow_receipt"]["execution_id"], "original")
        self.assertEqual([a["outcome"] for a in detail["attempts_history"]], ["retry", "succeeded"])

    def test_ok_response_without_a_verified_receipt_is_retried(self):
        workflow = self.create(self.a, "summary-ready")
        self.a.post("/api/integrations/" + workflow["id"] + "/test").raise_for_status()
        self.assertEqual(self.run_delivery(lambda request: httpx.Response(200)), 1)
        row = self.deliveries(self.a)[0]
        self.assertEqual((row["status"], row["last_error"]), ("pending", "workflow_receipt_missing"))

    def test_call_and_summary_commit_with_n8n_offline(self):
        completed = self.create(self.a, "call-completed")
        summary = self.create(self.a, "summary-ready")
        lead = self.create(self.a, "lead-capture")
        agent = self.a.post("/api/agents", json=agent_body("Offline workflow agent")).json()["id"]
        call = self.a.post("/api/livekit/token", json={"agent_id": agent}).raise_for_status().json()

        async def room(factory):
            async with factory() as db:
                return (await db.get(Call, UUID(call["callId"]))).livekit_room_name

        events = "/api/internal/calls/" + run_db(room) + "/events"
        self.a.post(events, headers=SERVICE, json={
            "kind": "message", "timestamp": now().isoformat(), "event_id": "synthetic-message",
            "speaker": "caller", "content": "My name is Synthetic Caller",
        }).raise_for_status()
        self.a.post(events, headers=SERVICE, json={"kind": "ended", "status": "completed",
                                                  "timestamp": now().isoformat()}).raise_for_status()
        self.assertEqual(self.a.get("/api/calls/" + call["callId"]).json()["status"], "completed")

        async def summarize(factory):
            async with factory.begin() as db:
                await db.execute(update(SummaryJob).values(available_at=now()))
            await process_job(factory)

        data = Analysis(summary="Synthetic summary", outcome="unknown", customer_requirements=[],
                        key_points=[], follow_up_required=False,
                        lead=LeadDraft(evidence="My name is Synthetic Caller", name="Synthetic Caller"))
        with patch("backend.app.worker.summarize", AsyncMock(return_value=data)):
            run_db(summarize)

        self.assertEqual(self.run_delivery(lambda request: httpx.Response(503)), 3)
        deliveries = self.deliveries(self.a)
        self.assertEqual({d["integration_id"] for d in deliveries}, {completed["id"], summary["id"], lead["id"]})
        self.assertEqual({d["status"] for d in deliveries}, {"pending"})
        self.assertEqual(self.deliveries(self.b), [])

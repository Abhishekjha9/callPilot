import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID

import jwt
from sqlalchemy import func, select, update

from backend.app.database import now
from backend.app.models import Call, DEFAULT_ORG_ID, OutboundContact
from backend.app.outbound import ROOM_TIMEOUT, process_outbound
from backend.app.telephony import MockTelephony
from backend.tests.support import TEST_PASSWORD, create_user
from backend.tests.test_tenancy import SERVICE, TenancyBase, agent_body, run_db


class OutboundTests(TenancyBase):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.client(), self.client()
        self.org_a = self.signup(self.a, "owner@outbound-a.test", "Outbound A")["organization"]["id"]
        self.org_b = self.signup(self.b, "owner@outbound-b.test", "Outbound B")["organization"]["id"]
        self.agent_a = self.a.post("/api/agents", json=agent_body("Campaign A", tools=["capture_lead"])).raise_for_status().json()["id"]
        self.agent_b = self.b.post("/api/agents", json=agent_body("Campaign B")).raise_for_status().json()["id"]

    def add(self, client, extension, scenario="answer"):
        return client.post("/api/outbound/contacts", json={"extension": extension, "scenario": scenario}).raise_for_status().json()

    def start(self, client, agent_id, mode="scripted"):
        return client.post("/api/outbound/start", json={"agent_id": agent_id, "mode": mode, "max_attempts": 2})

    def queue(self, client):
        return client.get("/api/outbound").raise_for_status().json()

    def advance(self):
        async def drain(factory):
            for _ in range(3):
                await process_outbound(factory)
        run_db(drain)

    def test_fifo_retries_pause_and_idempotency_across_organizations(self):
        first = self.add(self.a, "4101", "retry_once")["id"]
        self.assertEqual(first, self.add(self.a, "4101")["id"])
        second = self.add(self.a, "4102", "no_answer")["id"]
        self.add(self.b, "4101")
        self.assertEqual(self.a.post("/api/outbound/contacts", json={"extension": "+12025550123"}).status_code, 422)
        self.assertEqual(self.b.delete("/api/outbound/contacts/" + first).status_code, 404)
        self.assertEqual(self.start(self.b, self.agent_a).status_code, 404)
        self.start(self.a, self.agent_a).raise_for_status()
        self.start(self.a, self.agent_a).raise_for_status()
        self.start(self.b, self.agent_b).raise_for_status()

        async def race(factory):
            await asyncio.gather(*(process_outbound(factory) for _ in range(4)))
        run_db(race)
        a = self.queue(self.a)["contacts"]
        self.assertEqual([(row["id"], row["status"], row["attempts"]) for row in a],
                         [(first, "retry", 1), (second, "queued", 0)])
        self.assertEqual(self.queue(self.b)["contacts"][0]["attempts"], 1)
        self.a.post("/api/outbound/pause").raise_for_status()

        async def due(factory):
            async with factory.begin() as db:
                await db.execute(update(OutboundContact).where(OutboundContact.state == "retry")
                                 .values(available_at=now()))
        run_db(due)
        self.advance()
        self.assertEqual(self.queue(self.a)["contacts"][0]["attempts"], 1)
        self.start(self.a, self.agent_a).raise_for_status()
        self.advance()
        run_db(due)
        self.advance()
        a = self.queue(self.a)
        self.assertEqual(a["status"], "completed")
        self.assertEqual([(row["status"], row["attempts"]) for row in a["contacts"]],
                         [("completed", 2), ("failed", 2)])
        call = a["contacts"][0]["call_id"]
        detail = self.a.get("/api/calls/" + call).json()
        self.assertTrue(detail["mock_outbound"])
        self.assertEqual(detail["mock_number"], "4101")
        self.assertEqual(len(self.a.get("/api/calls/" + call + "/transcript").json()), 3)
        self.assertEqual(self.b.get("/api/calls/" + call).status_code, 404)
        self.a.delete("/api/outbound/contacts/" + first).raise_for_status()
        self.assertEqual(self.add(self.a, "4101")["status"], "completed")

    def test_simulated_workflow_delivery_stays_on_loopback(self):
        self.add(self.a, "4201")
        with patch.dict("os.environ", {"INTEGRATION_ALLOWED_HOSTS": "127.0.0.1,external.example.test"}):
            for host in ("127.0.0.1", "external.example.test"):
                self.a.post("/api/integrations", json={
                    "name": host, "url": f"http://{host}/hook", "events": ["call.ended", "lead.captured"],
                }).raise_for_status()
            self.start(self.a, self.agent_a).raise_for_status()
            self.advance()
        items = self.a.get("/api/integrations/deliveries").raise_for_status().json()["items"]
        self.assertEqual({row["event_kind"] for row in items}, {"call.ended", "lead.captured"})
        self.assertEqual({row["integration_name"] for row in items}, {"127.0.0.1"})
        for item in items:
            detail = self.a.get("/api/integrations/deliveries/" + item["id"]).json()
            self.assertEqual(detail["payload"]["mock_extension"], "4201")
            self.assertTrue(detail["payload"]["mock_outbound"])

    def test_default_business_is_selected_only_for_its_members(self):
        email = "default@outbound.test"
        create_user(email, organization_id=DEFAULT_ORG_ID)
        create_user(email, organization_id=UUID(self.org_b))
        browser = self.client()
        credentials = {"email": email, "password": TEST_PASSWORD}
        first = browser.post("/api/auth/login", json=credentials).raise_for_status().json()
        self.assertEqual(first["organization"]["id"], str(DEFAULT_ORG_ID))
        browser.post("/api/auth/organization", json={"organization_id": self.org_b}).raise_for_status()
        browser.post("/api/auth/logout").raise_for_status()
        next_session = browser.post("/api/auth/login", json=credentials).raise_for_status().json()
        self.assertEqual(next_session["organization"]["id"], str(DEFAULT_ORG_ID))
        self.assertEqual(self.queue(self.b)["contacts"], [])

    def test_voice_claim_crash_recovery_and_stop(self):
        contact = self.add(self.a, "4101")
        next_contact = self.add(self.a, "4102")
        self.start(self.a, self.agent_a, "voice").raise_for_status()
        self.advance()
        join = f"/api/outbound/contacts/{contact['id']}/join"
        self.assertEqual(self.b.post(join, json={}).status_code, 404)
        offer = self.a.post(join, json={"recording_consent": True}).raise_for_status().json()
        self.assertTrue(offer["recordingToken"])
        self.assertTrue(offer["serverUrl"].startswith("ws://127.0.0.1"))
        self.assertEqual(self.a.post(join, json={}).status_code, 409)
        self.advance()
        self.assertEqual(self.queue(self.a)["contacts"][1]["attempts"], 0)

        async def expire(factory):
            async with factory.begin() as db:
                call = await db.get(Call, UUID(offer["callId"]))
                call.created_at = now() - ROOM_TIMEOUT - timedelta(seconds=1)
        run_db(expire)
        self.advance()
        expired = self.a.get("/api/calls/" + offer["callId"]).json()
        self.assertEqual(expired["disconnect_reason"], "mock_outbound_timeout")
        self.assertEqual(self.queue(self.a)["contacts"][0]["status"], "retry")

        async def release(factory):
            async with factory.begin() as db:
                await db.execute(update(OutboundContact).where(OutboundContact.id == UUID(contact["id"]))
                                 .values(available_at=now()))
        run_db(release)
        self.advance()
        second = self.a.post(join, json={}).raise_for_status().json()
        room = jwt.decode(second["participantToken"], options={"verify_signature": False})["video"]["room"]
        self.a.post(f"/api/internal/calls/{room}/events", headers=SERVICE, json={
            "kind": "agent_ready", "timestamp": now().isoformat(),
        }).raise_for_status()
        with patch.object(MockTelephony, "disconnect", new_callable=AsyncMock) as disconnect:
            self.a.post("/api/outbound/stop").raise_for_status()
            self.a.post("/api/outbound/stop").raise_for_status()
            disconnect.assert_awaited_once_with(room)
        self.advance()
        rows = {row["id"]: row for row in self.queue(self.a)["contacts"]}
        self.assertEqual(rows[next_contact["id"]]["status"], "cancelled")
        self.assertEqual(rows[contact["id"]]["attempts"], 2)
        self.assertEqual(self.a.get("/api/calls/" + second["callId"]).json()["status"], "interrupted")

        async def count(factory):
            async with factory() as db:
                return await db.scalar(select(func.count()).select_from(Call).where(Call.mock_outbound))
        self.assertEqual(run_db(count), 2)

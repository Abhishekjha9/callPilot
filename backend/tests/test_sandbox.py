"""FreJun sandbox policy and queue tests. No carrier requests are made."""
import asyncio
import hashlib
import hmac
import json
import time
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.models import SandboxCampaign, SandboxCampaignTarget, SandboxDestination
from backend.app.agents import snapshot
from backend.app.call_sessions import save_call
from backend.app.telephony import guided_call
from backend.app.outbound import process_outbound
from backend.app.teler_voice import invalidate_destination
from backend.app import teler_voice, vobiz_gateway
from backend.app.database import now
from backend.app.sandbox_capabilities import require_sandbox_key
from backend.tests.test_tenancy import TenancyBase, agent_body, run_db


class SandboxTests(TenancyBase):
    def setUp(self):
        super().setUp()
        self.client_a = self.client()
        self.org = self.signup(self.client_a, "owner@sandbox.test", "Sandbox Tests")["organization"]["id"]
        self.agent = self.client_a.post("/api/agents", json=agent_body("Sandbox Agent")).raise_for_status().json()["id"]

    def add(self, index, consent=True, confirm=True):
        response = self.client_a.post("/api/sandbox/contacts", json={
            "phone": f"+91 90000 000{index:02d}", "name": f"Test {index}"}).raise_for_status().json()
        ident = response["id"]
        if confirm:
            self.client_a.post(f"/api/sandbox/contacts/{ident}/confirm", json={"enabled": True}).raise_for_status()
        if consent:
            self.client_a.post(f"/api/sandbox/contacts/{ident}/consent", json={"enabled": True}).raise_for_status()
        return ident

    def create(self, ids, **settings):
        return self.client_a.post("/api/sandbox/campaigns", json={
            "name": "Sandbox interview", "agent_id": self.agent, "destination_ids": ids,
            "transport": "mock", **settings})

    def advance(self, times=1):
        async def work(factory):
            for _ in range(times):
                await process_outbound(factory)
        run_db(work)

    def test_five_unique_destinations_and_eligibility(self):
        ids = [self.add(i) for i in range(1, 6)]
        duplicate = self.client_a.post("/api/sandbox/contacts", json={"phone": "+919000000001"}).raise_for_status().json()
        self.assertEqual(duplicate["id"], ids[0])
        capabilities = self.client_a.get("/api/sandbox/capabilities").raise_for_status().json()
        self.assertEqual((capabilities["verified_destinations"], capabilities["max_verified_destinations"]), (5, 5))
        self.assertEqual(self.client_a.get("/api/sandbox/contacts").json()[0]["verification_source"], "manual")
        sixth = self.add(6, confirm=False)
        self.assertEqual(self.client_a.post(f"/api/sandbox/contacts/{sixth}/confirm",
                                            json={"enabled": True}).status_code, 409)
        self.assertEqual(self.create([sixth]).status_code, 409)
        self.assertEqual(self.create([ids[0], ids[0]]).status_code, 422)
        self.client_a.post(f"/api/sandbox/contacts/{ids[0]}/consent", json={"enabled": False}).raise_for_status()
        self.assertEqual(self.create([ids[0]]).status_code, 409)
        self.client_a.post(f"/api/sandbox/contacts/{ids[0]}/consent", json={"enabled": True}).raise_for_status()
        self.client_a.post(f"/api/sandbox/contacts/{ids[0]}/do-not-call", json={"enabled": True}).raise_for_status()
        self.assertEqual(self.create([ids[0]]).status_code, 409)
        self.client_a.post(f"/api/sandbox/contacts/{ids[0]}/do-not-call", json={"enabled": False}).raise_for_status()
        self.client_a.post(f"/api/sandbox/contacts/{ids[0]}/confirm", json={"enabled": False}).raise_for_status()
        self.assertEqual(self.create([ids[0]]).status_code, 409)
        self.assertEqual(self.create(ids[1:]).status_code, 201)

    def test_live_key_replacement_is_blocked_even_if_mode_flag_says_sandbox(self):
        fingerprint = hashlib.sha256(b"synthetic-test-key").hexdigest()
        with patch.dict("os.environ", {"CALLPILOT_TELER_ENABLED": "1", "CALLPILOT_TELER_KEY_MODE": "sandbox",
                                    "CALLPILOT_TELER_SANDBOX_KEY_SHA256": fingerprint,
                                    "TELER_API_KEY": "synthetic-test-key"}):
            require_sandbox_key()
            with patch.dict("os.environ", {"TELER_API_KEY": "different-live-key"}):
                with self.assertRaises(HTTPException):
                    require_sandbox_key()

    def test_provider_rejection_revokes_local_eligibility(self):
        destination_id = self.add(1)
        created = self.create([destination_id]).raise_for_status().json()
        target_id = UUID(created["targets"][0]["id"])

        async def reject(factory):
            await invalidate_destination(factory, target_id)
        run_db(reject)
        contact = self.client_a.get("/api/sandbox/contacts").raise_for_status().json()[0]
        self.assertEqual((contact["state"], contact["verification_source"], contact["eligible"]),
                         ("blocked", "unverified", False))
        self.assertEqual(self.client_a.post(f"/api/sandbox/campaigns/{created['id']}/start").status_code, 409)

    def test_signed_provider_1018_callback_invalidates_verification(self):
        destination_id = self.add(1)
        created = self.create([destination_id]).raise_for_status().json()
        target_id = UUID(created["targets"][0]["id"])
        nonce, secret = "synthetic-sandbox-nonce", "s" * 32
        call = teler_voice.SandboxCall("cs_synthetic", nonce, time.monotonic(), target_id=target_id)
        body = json.dumps({"call_id": call.id, "mode": "sandbox", "type": "call.failed",
                           "data": {"reason": "rejected", "failure": {
                               "code": 1018, "reason": "number_not_verified"}}}).encode()
        stamp = str(int(time.time()))
        signature = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        path = f"/teler/status/{nonce}/{teler_voice.proof(secret, nonce, 'status')}"
        with patch.dict("os.environ", {"TELER_API_KEY": "test-key", "TELER_FROM_NUMBER": "+919999999999",
                                    "TELER_WEBHOOK_SECRET": secret,
                                    "VOBIZ_VOICE_PUBLIC_URL": "https://sandbox.example.test"}):
            teler_voice.active_call = call
            try:
                with TestClient(vobiz_gateway.app) as gateway:
                    self.assertEqual(gateway.post(path, content=body).status_code, 401)
                    response = gateway.post(path, content=body, headers={
                        "x-teler-timestamp": stamp, "x-teler-signature": signature})
                    self.assertEqual(response.status_code, 200, response.text)
            finally:
                teler_voice.active_call = None
        contact = self.client_a.get("/api/sandbox/contacts").raise_for_status().json()[0]
        self.assertEqual((contact["state"], contact["eligible"]), ("blocked", False))

    def test_claimed_attempt_after_worker_restart_is_not_dialed(self):
        created = self.create([self.add(1)]).raise_for_status().json()
        ident = created["id"]
        self.client_a.post(f"/api/sandbox/campaigns/{ident}/start").raise_for_status()

        async def strand(factory):
            async with factory.begin() as db:
                target = await db.get(SandboxCampaignTarget, UUID(created["targets"][0]["id"]))
                target.state, target.attempt_count, target.claimed_at = "claimed", 1, now() - timedelta(minutes=2)
        run_db(strand)
        with patch("backend.app.sandbox_worker.gateway") as gateway:
            self.advance(3)
            gateway.assert_not_called()
        item = next(c for c in self.client_a.get("/api/sandbox/campaigns").json() if c["id"] == ident)
        self.assertEqual((item["status"], item["targets"][0]["status"], item["targets"][0]["attempts"]),
                         ("paused", "failed", 1))

    def test_accepted_attempt_waits_for_media_cleanup_after_worker_restart(self):
        created = self.create([self.add(1), self.add(2)]).raise_for_status().json()
        ident = created["id"]
        first = UUID(created["targets"][0]["id"])
        self.client_a.post(f"/api/sandbox/campaigns/{ident}/start").raise_for_status()

        async def accepted(factory):
            async with factory.begin() as db:
                target = await db.get(SandboxCampaignTarget, first)
                target.state, target.attempt_count = "accepted", 1
        run_db(accepted)
        pending = {"target_id": str(first), "state": "call.completed", "media_claimed": True,
                   "media_closed": False, "reason": "normal", "local_call_id": None}
        finished = {**pending, "media_closed": True}
        with patch("backend.app.sandbox_worker.gateway", new_callable=AsyncMock,
                   side_effect=[pending, finished, {"released": True}]) as gateway:
            self.advance(2)
            self.assertEqual(gateway.await_count, 3)
        result = next(c for c in self.client_a.get("/api/sandbox/campaigns").json() if c["id"] == ident)
        self.assertEqual([t["status"] for t in result["targets"]], ["completed", "queued"])

    def test_released_gateway_slot_recovers_only_with_durable_provider_termination(self):
        created = self.create([self.add(1)]).raise_for_status().json()
        ident = created["id"]
        self.client_a.post(f"/api/sandbox/campaigns/{ident}/start").raise_for_status()

        async def accepted(factory):
            async with factory.begin() as db:
                target = await db.get(SandboxCampaignTarget, UUID(created["targets"][0]["id"]))
                config = await snapshot(db, UUID(self.agent), organization_id=UUID(self.org))
                call, _ = await save_call(db, UUID(self.org), UUID(self.agent), config,
                                          "callpilot-mock-recovery", "caller-mock-recovery", False,
                                          mock_outbound=True)
                await guided_call(db, call, config)
                call.agent_snapshot = {**call.agent_snapshot, "_teler_provider_terminated": True}
                target.state, target.attempt_count, target.call_id = "accepted", 1, call.id
        run_db(accepted)
        with patch("backend.app.sandbox_worker.gateway", new_callable=AsyncMock, return_value=None) as gateway:
            self.advance()
            gateway.assert_awaited_once()
        result = next(c for c in self.client_a.get("/api/sandbox/campaigns").json() if c["id"] == ident)
        self.assertEqual(result["targets"][0]["status"], "completed")

    def test_mock_campaigns_one_through_five_contacts(self):
        ids = [self.add(i) for i in range(1, 6)]
        for count in range(1, 6):
            result = self.create(ids[:count], max_calls=count).raise_for_status().json()
            ident = result["id"]
            self.client_a.post(f"/api/sandbox/campaigns/{ident}/start").raise_for_status()
            self.advance(count + 2)
            row = self.client_a.get("/api/sandbox/campaigns").raise_for_status().json()
            item = next(c for c in row if c["id"] == ident)
            self.assertEqual(item["status"], "completed")
            self.assertEqual([t["attempts"] for t in item["targets"]], [1] * count)
            self.assertEqual([t["status"] for t in item["targets"]], ["completed"] * count)

    def test_pause_resume_stop_and_revoked_consent(self):
        ids = [self.add(i) for i in range(1, 4)]
        ident = self.create(ids).raise_for_status().json()["id"]
        self.client_a.post(f"/api/sandbox/campaigns/{ident}/start").raise_for_status()
        self.advance()
        self.client_a.post(f"/api/sandbox/campaigns/{ident}/pause").raise_for_status()
        self.advance(3)
        paused = next(c for c in self.client_a.get("/api/sandbox/campaigns").json() if c["id"] == ident)
        self.assertEqual([t["attempts"] for t in paused["targets"]], [1, 0, 0])
        self.client_a.post(f"/api/sandbox/contacts/{ids[1]}/consent", json={"enabled": False}).raise_for_status()
        self.client_a.post(f"/api/sandbox/campaigns/{ident}/resume").raise_for_status()
        self.advance()
        progressed = next(c for c in self.client_a.get("/api/sandbox/campaigns").json() if c["id"] == ident)
        self.assertEqual([t["attempts"] for t in progressed["targets"]], [1, 0, 1])
        self.assertEqual([t["status"] for t in progressed["targets"]], ["completed", "blocked", "completed"])
        # Reconfirm eligibility for a fresh campaign, then stop before it can dial.
        self.client_a.post(f"/api/sandbox/contacts/{ids[1]}/consent", json={"enabled": True}).raise_for_status()
        second = self.create(ids).raise_for_status().json()["id"]
        self.client_a.post(f"/api/sandbox/campaigns/{second}/start").raise_for_status()
        self.client_a.post(f"/api/sandbox/campaigns/{second}/stop").raise_for_status()
        self.advance(2)
        stopped = next(c for c in self.client_a.get("/api/sandbox/campaigns").json() if c["id"] == second)
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual([t["attempts"] for t in stopped["targets"]], [0, 0, 0])
        self.assertEqual([t["status"] for t in stopped["targets"]], ["cancelled"] * 3)

    def test_ambiguous_initiation_is_not_retried(self):
        ident = self.create([self.add(1)]).raise_for_status().json()["id"]
        self.client_a.post(f"/api/sandbox/campaigns/{ident}/start").raise_for_status()

        async def change(factory):
            async with factory.begin() as db:
                row = await db.get(SandboxCampaign, UUID(ident))
                row.transport = "teler"
        run_db(change)
        with patch("backend.app.sandbox_worker.is_test_environment", return_value=False), \
             patch("backend.app.sandbox_worker.require_sandbox_key"), \
             patch("backend.app.sandbox_worker.gateway", side_effect=httpx.ConnectError("ambiguous")) as sent:
            self.advance(3)
            self.assertEqual(sent.call_count, 1)
        item = next(c for c in self.client_a.get("/api/sandbox/campaigns").json() if c["id"] == ident)
        self.assertEqual(item["status"], "paused")
        self.assertEqual((item["targets"][0]["status"], item["targets"][0]["attempts"]), ("failed", 1))

    def test_start_calls_teler_gateway_once_when_worker_claims_target(self):
        destination_id = self.add(1)
        created = self.client_a.post("/api/sandbox/campaigns", json={
            "name": "Teler workflow", "agent_id": self.agent,
            "destination_ids": [destination_id], "transport": "teler",
        }).raise_for_status().json()
        with patch("backend.app.sandbox.DEFAULT_ORG_ID", UUID(self.org)), \
             patch("backend.app.sandbox.require_sandbox_key"), \
             patch("backend.app.sandbox_worker.require_sandbox_key"), \
             patch("backend.app.sandbox_worker.is_test_environment", return_value=False), \
             patch("backend.app.sandbox_worker.gateway", new_callable=AsyncMock,
                   return_value={"status": "accepted", "call_id": "synthetic-provider-id"}) as gateway:
            started = self.client_a.post(f"/api/sandbox/campaigns/{created['id']}/start").raise_for_status().json()
            self.assertEqual(started["status"], "running")
            self.advance()
            gateway.assert_awaited_once_with("POST", "/api/internal/teler/start", {
                "target_id": created["targets"][0]["id"],
            })
        saved = next(row for row in self.client_a.get("/api/sandbox/campaigns").json()
                     if row["id"] == created["id"])
        self.assertEqual((saved["targets"][0]["status"], saved["targets"][0]["attempts"]), ("accepted", 1))

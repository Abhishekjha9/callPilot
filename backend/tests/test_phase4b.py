import asyncio
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import jwt
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update

from backend.app import integrations
from backend.app.database import now, open_database
from backend.app.integrations import CredentialStore, backoff, deliver_due, emit, sign, verify
from backend.app.main import app
from backend.app.models import Delivery, IntegrationEvent
from backend.tests.support import reset_test_database

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from mock_webhook_receiver import Receiver  # noqa: E402


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class SigningTests(unittest.TestCase):
    def test_signature_timestamp_and_backoff(self):
        body, stamp = b'{"a":1}', int(time.time())
        signature = sign("secret-value", stamp, body)
        self.assertIsNone(verify("secret-value", str(stamp), body, signature))
        self.assertEqual(verify("secret-value", str(stamp), body + b" ", signature), "invalid_signature")
        self.assertEqual(verify("other-secret", str(stamp), body, signature), "invalid_signature")
        self.assertEqual(verify("secret-value", str(stamp - 3600), body, sign("secret-value", stamp - 3600, body)),
                         "stale_timestamp")
        self.assertEqual(verify("secret-value", "soon", body, signature), "invalid_timestamp")
        delays = [backoff(attempt).total_seconds() for attempt in range(1, 12)]
        self.assertTrue(8 <= delays[0] <= 12)
        self.assertTrue(all(delay <= 3600 * 1.2 for delay in delays))
        self.assertGreater(delays[5], delays[1])


@unittest.skipUnless(os.getenv("CALLPILOT_TEST_DATABASE_URL"), "Set a dedicated PostgreSQL test URL.")
class WorkflowTests(unittest.TestCase):
    def setUp(self):
        url = reset_test_database()
        self.secrets_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.secrets_dir.cleanup)
        self.secret_file = Path(self.secrets_dir.name) / "integration-secrets.json"
        env = patch.dict(os.environ, {
            "DATABASE_URL": url, "LIVEKIT_URL": "ws://127.0.0.1:7880", "LIVEKIT_API_KEY": "flow-key",
            "LIVEKIT_API_SECRET": "flow-secret-with-sufficient-length", "CALLPILOT_SERVICE_KEY": "flow-service",
            "DASHBOARD_KEY": "flow-dashboard", "CALLPILOT_SECRET_FILE": str(self.secret_file),
            "CALLPILOT_SECRETS_KEY_FILE": str(Path(self.secrets_dir.name) / "keys" / "secrets.key"),
            "INTEGRATION_ALLOWED_HOSTS": "127.0.0.1,localhost",
        })
        env.start()
        self.addCleanup(env.stop)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.body(self.client.post("/api/dashboard/login", json={"key": "flow-dashboard"}))

    def body(self, response, status=200):
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def receiver(self, secret, fail_first=0):
        receiver = Receiver(secret, fail_first)
        port = free_port()
        server = receiver.serve(port)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return receiver, f"http://127.0.0.1:{port}/hooks/callpilot"

    def integration(self, url, events=("call.ended",), **extra):
        return self.body(self.client.post("/api/integrations", json={
            "name": "Local test hook", "url": url, "events": list(events), **extra}), 201)

    def run_db(self, operation):
        async def run():
            engine, factory = open_database()
            try:
                return await operation(factory)
            finally:
                await engine.dispose()
        return asyncio.run(run())

    def deliver(self):
        return self.run_db(lambda factory: deliver_due(factory))

    def make_due(self):
        async def due(factory):
            async with factory.begin() as db:
                await db.execute(update(Delivery).where(Delivery.status == "pending").values(next_attempt_at=now()))
        self.run_db(due)

    def end_call(self):
        token = self.body(self.client.post("/api/livekit/token", json={}))
        room = jwt.decode(token["participantToken"], options={"verify_signature": False})["video"]["room"]
        self.body(self.client.post(f"/api/internal/calls/{room}/events", headers={"Authorization": "Bearer flow-service"},
                                   json={"kind": "ended", "timestamp": now().isoformat(), "status": "completed"}))
        return token["callId"]

    def test_signed_delivery_retries_idempotency_and_redaction(self):
        self.assertEqual(self.client.post("/api/integrations", json={
            "name": "Remote", "url": "https://hooks.example.com/x", "events": ["call.ended"]}).status_code, 422)
        created = self.integration("http://127.0.0.1:9/placeholder", auth_token="synthetic-bearer-token")
        receiver, url = self.receiver(created["signing_secret"], fail_first=2)
        self.body(self.client.put("/api/integrations/" + created["id"], json={
            "name": "Local test hook", "url": url, "events": ["call.ended", "lead.captured"]}))
        listed = self.body(self.client.get("/api/integrations"))
        serialized = json.dumps(listed)
        for secret in (created["signing_secret"], created["inbound_secret"], "synthetic-bearer-token"):
            self.assertNotIn(secret, serialized)
        self.assertEqual(listed[0]["auth_token_hint"], "configured")
        self.assertEqual(stat.S_IMODE(self.secret_file.stat().st_mode), 0o600)
        stored = self.run_db(lambda factory: self._raw_rows(factory))
        self.assertNotIn(created["signing_secret"], stored)
        at_rest = self.secret_file.read_text()  # sealed: no secret appears in the store file
        for secret in (created["signing_secret"], created["inbound_secret"], "synthetic-bearer-token"):
            self.assertNotIn(secret, at_rest)

        call_id = self.end_call()
        self.assertEqual(self.deliver(), 1)
        page = self.body(self.client.get("/api/integrations/deliveries"))
        first = page["items"][0]
        self.assertEqual((first["status"], first["attempts"], first["last_status_code"]), ("pending", 1, 503))
        self.assertEqual(self.deliver(), 0)  # backoff: not due yet
        self.make_due()
        self.deliver()
        self.make_due()
        self.deliver()
        detail = self.body(self.client.get("/api/integrations/deliveries/" + first["id"]))
        self.assertEqual(detail["status"], "succeeded")
        self.assertEqual([a["outcome"] for a in detail["attempts_history"]], ["retry", "retry", "succeeded"])
        self.assertEqual(detail["payload"]["call_id"], call_id)
        self.assertEqual(len(receiver.received), 1)
        received = receiver.received[0]
        self.assertEqual((received["event"], received["attempt"]), ("call.ended", "3"))
        self.assertEqual(received["key"], f"{detail['event_id']}:{created['id']}")
        self.assertEqual(received["body"]["data"]["status"], "completed")

        # A dead-lettered delivery can be requeued; the receiver de-duplicates by the unchanged idempotency key.
        async def kill(factory):
            async with factory.begin() as db:
                await db.execute(update(Delivery).where(Delivery.id == UUID(first["id"])).values(status="dead"))
        self.run_db(kill)
        self.body(self.client.post(f"/api/integrations/deliveries/{first['id']}/retry"))
        self.assertEqual(self.client.post(f"/api/integrations/deliveries/{first['id']}/retry").status_code, 409)
        self.deliver()
        self.assertEqual(len(receiver.received), 1)
        self.assertEqual(len(receiver.seen), 1)

    def _raw_rows(self, factory):
        async def dump():
            async with factory() as db:
                rows = (await db.execute(text("SELECT row_to_json(i)::text FROM integrations i"))).scalars().all()
                return " ".join(rows)
        return dump()

    def test_dead_letters_allow_list_and_transactional_outbox(self):
        created = self.integration("http://127.0.0.1:9/closed")  # nothing listens on port 9
        with patch.object(integrations, "MAX_ATTEMPTS", 2):
            self.end_call()
            self.deliver()
            self.make_due()
            self.deliver()
        row = self.body(self.client.get("/api/integrations/deliveries"))["items"][0]
        self.assertEqual((row["status"], row["attempts"]), ("dead", 2))

        receiver, url = self.receiver("wrong-secret")
        self.body(self.client.put("/api/integrations/" + created["id"], json={
            "name": "Local test hook", "url": url, "events": ["call.ended"]}))
        self.end_call()
        self.deliver()
        rejected = self.body(self.client.get("/api/integrations/deliveries?status=dead"))["items"]
        self.assertIn("HTTP 401", {item["last_error"] for item in rejected})  # permanent 4xx: no retries

        with patch.dict(os.environ, {"INTEGRATION_ALLOWED_HOSTS": "localhost"}):
            self.end_call()
            self.deliver()
        blocked = self.body(self.client.get("/api/integrations/deliveries"))["items"][0]
        self.assertEqual((blocked["status"], blocked["last_error"]), ("dead", "host_not_allowed"))
        self.assertEqual(receiver.received, [])

        async def rolled_back(factory):
            try:
                async with factory.begin() as db:
                    await emit(db, "call.ended", {"synthetic": True})
                    raise RuntimeError("abort the domain change")
            except RuntimeError:
                pass
            async with factory() as db:
                return await db.scalar(select(IntegrationEvent).where(IntegrationEvent.payload["synthetic"].as_boolean()))
        self.assertIsNone(self.run_db(rolled_back))

    def test_inbound_signature_timestamp_and_replay(self):
        created = self.integration("http://127.0.0.1:9/x", inbound_enabled=True)
        route = "/api/webhooks/inbound/" + created["id"]
        body = json.dumps({"lead": "synthetic"}).encode()

        def post(event_id, secret=created["inbound_secret"], stamp=None, payload=body):
            stamp = stamp or int(time.time())
            return self.client.post(route, content=payload, headers={
                "Content-Type": "application/json", "X-CallPilot-Timestamp": str(stamp), "X-CallPilot-Event-Id": event_id,
                "X-CallPilot-Signature": sign(secret, stamp, payload)})

        self.client.post("/api/dashboard/logout")  # inbound webhooks authenticate by signature, not dashboard session
        event_id = "evt-" + uuid4().hex
        self.assertEqual(post(event_id).status_code, 202)
        self.assertEqual(post(event_id).status_code, 409)
        self.assertEqual(post("evt-" + uuid4().hex, secret="forged-secret").status_code, 401)
        self.assertEqual(post("evt-" + uuid4().hex, stamp=int(time.time()) - 3600).status_code, 401)
        self.assertEqual(self.client.post("/api/webhooks/inbound/" + str(uuid4()), content=body, headers={
            "X-CallPilot-Timestamp": "1", "X-CallPilot-Event-Id": "evt-unknown-1", "X-CallPilot-Signature": "v1=x"}).status_code, 404)
        self.body(self.client.post("/api/dashboard/login", json={"key": "flow-dashboard"}))
        rotated = self.body(self.client.post(f"/api/integrations/{created['id']}/rotate-secrets"))
        self.assertNotEqual(rotated["inbound_secret"], created["inbound_secret"])
        self.assertEqual(post("evt-" + uuid4().hex).status_code, 401)  # the old secret stops working
        self.assertEqual(post("evt-" + uuid4().hex, secret=rotated["inbound_secret"]).status_code, 202)

    def test_tool_events_reach_the_outbox(self):
        receiver_secret = self.integration("http://127.0.0.1:9/x", events=["lead.captured", "appointment.booked"])
        agent = self.body(self.client.post("/api/agents", json={
            "name": "Lead taker", "organization": "Synthetic", "system_prompt": "x", "greeting": "x",
            "voice": "en_US-lessac-medium", "tools": ["capture_lead"]}), 201)
        token = self.body(self.client.post("/api/livekit/token", json={"agent_id": agent["id"]}))
        room = jwt.decode(token["participantToken"], options={"verify_signature": False})["video"]["room"]
        base = f"/api/internal/calls/{room}"
        claim = self.body(self.client.post(base + "/tool-session", headers={"Authorization": "Bearer flow-service"}))
        self.body(self.client.post(base + "/tools/capture_lead", json={"name": "Nia", "evidence": "This is Nia"}, headers={
            "Authorization": "Bearer flow-service", "X-Call-Token": claim["token"], "Idempotency-Key": "lead-" + uuid4().hex}))
        rows = self.body(self.client.get(f"/api/integrations/deliveries?integration_id={receiver_secret['id']}"))["items"]
        self.assertEqual([row["event_kind"] for row in rows], ["lead.captured"])
        detail = self.body(self.client.get("/api/integrations/deliveries/" + rows[0]["id"]))
        self.assertEqual((detail["payload"]["name"], detail["payload"]["call_id"]), ("Nia", token["callId"]))

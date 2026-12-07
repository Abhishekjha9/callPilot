import asyncio
import os
import unittest
from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import patch
from uuid import UUID, uuid4

import jwt
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from backend.app import scheduling
from backend.app.confirmation import classify
from backend.app.database import now, open_database
from backend.app.main import app
from backend.app.models import Appointment, PendingAction, ToolExecution
from backend.tests.support import TEST_PASSWORD, create_user, reset_test_database, sign_in

UTC = timezone.utc
NY = scheduling.Settings("America/New_York", 30, 0, 365)


class SchedulingTests(unittest.TestCase):
    def rules(self, start=time(9), end=time(17)):
        return [scheduling.Window(day, start, end) for day in range(7)]

    def test_spring_forward_skips_nonexistent_times(self):
        day = date(2027, 3, 14)  # US clocks jump from 02:00 to 03:00
        found = scheduling.slots(day, NY, self.rules(time(1), time(4)), [], [], datetime(2027, 1, 1, tzinfo=UTC))
        local = [start.astimezone(scheduling.zone(NY.timezone)).strftime("%H:%M") for start, _ in found]
        self.assertEqual(local, ["01:00", "01:30", "03:00", "03:30"])
        self.assertTrue(all(end - start == timedelta(minutes=30) for start, end in found))
        self.assertIsNone(scheduling.local_to_utc(day, time(2, 30), scheduling.zone(NY.timezone)))

    def test_fall_back_uses_first_occurrence_without_overlap(self):
        day = date(2027, 11, 7)  # US clocks repeat 01:00-02:00
        found = scheduling.slots(day, NY, self.rules(time(0, 30), time(3)), [], [], datetime(2027, 1, 1, tzinfo=UTC))
        self.assertEqual(found[1][0], datetime(2027, 11, 7, 5, 0, tzinfo=UTC))  # 01:00 EDT (first occurrence)
        for (s1, e1), (s2, _) in zip(found, found[1:]):
            self.assertLessEqual(e1, s2)
        self.assertTrue(all(end - start == timedelta(minutes=30) for start, end in found))

    def test_exceptions_notice_horizon_and_busy(self):
        settings = scheduling.Settings("Asia/Kolkata", 60, 120, 10)
        current = datetime(2026, 12, 7, 4, 0, tzinfo=UTC)  # 09:30 in Kolkata
        today = date(2026, 12, 7)
        found = scheduling.slots(today, settings, self.rules(), [], [], current)
        self.assertEqual(scheduling.local_label(found[0][0], settings), "12:00 PM")  # two hours of notice
        closed = [scheduling.Exception_(date(2026, 12, 8), "closed")]
        self.assertEqual(scheduling.slots(date(2026, 12, 8), settings, self.rules(), closed, [], current), [])
        window = [scheduling.Exception_(date(2026, 12, 9), "closed", time(12), time(14)),
                  scheduling.Exception_(date(2026, 12, 9), "open", time(18), time(19))]
        labels = [scheduling.local_label(s, settings) for s, _ in
                  scheduling.slots(date(2026, 12, 9), settings, self.rules(), window, [], current)]
        self.assertEqual(labels, ["9:00 AM", "10:00 AM", "11:00 AM", "2:00 PM", "3:00 PM", "4:00 PM", "6:00 PM"])
        self.assertEqual(scheduling.slots(date(2026, 12, 30), settings, self.rules(), [], [], current), [])
        busy = [(datetime(2026, 12, 10, 4, 0, tzinfo=UTC), datetime(2026, 12, 10, 4, 30, tzinfo=UTC))]
        labels = [scheduling.local_label(s, settings) for s, _ in
                  scheduling.slots(date(2026, 12, 10), settings, self.rules(), [], busy, current)]
        self.assertNotIn("9:00 AM", labels)
        self.assertIn("10:00 AM", labels)
        self.assertIn("IST", scheduling.describe(found[0][0], settings))
        with self.assertRaises(ValueError):
            scheduling.zone("Mars/Olympus")


class ConfirmationTests(unittest.TestCase):
    def test_affirmative_negative_and_ambiguous(self):
        for text in ("Yes.", "Yes, that's correct.", "yeah, go ahead", "Sure", "Please book it", "That's right"):
            self.assertEqual(classify(text), "affirmative", text)
        for text in ("No.", "Nope, wrong day", "Don't book it", "Cancel that"):
            self.assertEqual(classify(text), "negative", text)
        for text in ("", "Maybe", "okay", "Yes? what time", "hmm yes", "Sure, but make it 4 pm", "Yes at 3 pm",
                     "not sure", "no problem", "I said yes but actually no", "yes " * 13):
            self.assertEqual(classify(text), "ambiguous", text)


@unittest.skipUnless(os.getenv("CALLPILOT_TEST_DATABASE_URL"), "Set a dedicated PostgreSQL test URL.")
class ToolFlowTests(unittest.TestCase):
    TOOLS = ["capture_lead", "check_availability", "confirm_appointment", "propose_appointment"]

    def setUp(self):
        url = reset_test_database()
        env = patch.dict(os.environ, {
            "DATABASE_URL": url, "LIVEKIT_URL": "ws://127.0.0.1:7880", "LIVEKIT_API_KEY": "tools-test-key",
            "LIVEKIT_API_SECRET": "tools-test-secret-with-sufficient-length",
            "CALLPILOT_SERVICE_KEY": "tools-test-service", "DASHBOARD_KEY": "tools-test-dashboard",
        })
        env.start()
        self.addCleanup(env.stop)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.service = {"Authorization": "Bearer tools-test-service"}
        sign_in(self.client)
        self.agent = self.create_agent("Scheduler", self.TOOLS)
        self.configure(self.agent["id"])
        self.day = (datetime.now(scheduling.zone("Asia/Kolkata")) + timedelta(days=2)).date()

    def body(self, response, status=200):
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def create_agent(self, name, tools):
        return self.body(self.client.post("/api/agents", json={
            "name": name, "organization": "Synthetic Test Co", "system_prompt": "Help callers book.",
            "greeting": "Hello.", "voice": "en_US-lessac-medium", "knowledge_ids": [], "tools": tools}), 201)

    def configure(self, agent_id, **overrides):
        payload = {"timezone": "Asia/Kolkata", "duration_minutes": 30, "min_notice_minutes": 0, "horizon_days": 30,
                   "pending_ttl_seconds": 120, "exceptions": [],
                   "rules": [{"weekday": d, "start_time": "09:00", "end_time": "17:00"} for d in range(7)]} | overrides
        return self.body(self.client.put(f"/api/agents/{agent_id}/scheduling", json=payload))

    def start_call(self, agent_id=None):
        token = self.body(self.client.post("/api/livekit/token", json={"agent_id": agent_id or self.agent["id"]}))
        room = jwt.decode(token["participantToken"], options={"verify_signature": False})["video"]["room"]
        base = f"/api/internal/calls/{room}"
        claim = self.body(self.client.post(base + "/tool-session", headers=self.service))
        return token["callId"], base, claim

    def tool(self, base, token, name, payload, key=None, status=200):
        headers = self.service | {"X-Call-Token": token, "Idempotency-Key": key or "k-" + uuid4().hex}
        response = self.client.post(f"{base}/tools/{name}", json=payload, headers=headers)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def present(self, base, token, action_id, status=200):
        response = self.client.post(f"{base}/actions/{action_id}/presented",
                                    headers=self.service | {"X-Call-Token": token, "Idempotency-Key": "p-" + uuid4().hex})
        self.assertEqual(response.status_code, status, response.text)

    def propose(self, base, token, at="10:00", status=200, **extra):
        return self.tool(base, token, "propose_appointment", {"date": self.day.isoformat(), "time": at, **extra}, status=status)

    def run_db(self, operation):
        async def run():
            engine, factory = open_database()
            try:
                async with factory.begin() as db:
                    return await operation(db)
            finally:
                await engine.dispose()
        return asyncio.run(run())

    def test_authorization_permissions_and_snapshot(self):
        call_id, base, claim = self.start_call()
        self.assertEqual(claim["tools"], self.TOOLS)
        self.assertEqual(claim["scheduling"]["timezone"], "Asia/Kolkata")
        self.assertEqual(self.client.post(base + "/tool-session", headers=self.service).status_code, 409)
        payload = {"date": self.day.isoformat()}
        self.assertEqual(self.client.post(base + "/tools/check_availability", json=payload, headers={
            "X-Call-Token": claim["token"], "Idempotency-Key": "k-unauthenticated"}).status_code, 401)
        self.tool(base, "x" * 43, "check_availability", payload, status=401)
        self.assertEqual(self.client.post(base + "/tools/check_availability", json=payload,
                                          headers=self.service | {"Idempotency-Key": "k-missing-token"}).status_code, 422)
        self.tool(base, claim["token"], "check_availability", {"date": "not-a-date"}, status=422)
        self.tool(base, claim["token"], "check_availability", {"date": self.day.isoformat(), "sql": "drop"}, status=422)
        # Permissions are frozen in the snapshot: disabling tools affects only new calls.
        self.body(self.client.put("/api/agents/" + self.agent["id"], json={**{k: self.agent[k] for k in (
            "name", "organization", "system_prompt", "greeting", "voice", "knowledge_ids")}, "tools": []}))
        self.assertTrue(self.tool(base, claim["token"], "check_availability", payload)["slots"])
        _, other, other_claim = self.start_call()
        self.assertEqual(other_claim["tools"], [])
        self.assertEqual(self.tool(other, other_claim["token"], "check_availability", payload, status=403)["code"],
                         "tool_not_enabled")
        limited = self.create_agent("Availability only", ["check_availability"])
        self.configure(limited["id"])
        _, base3, claim3 = self.start_call(limited["id"])
        self.tool(base3, claim3["token"], "check_availability", payload)
        self.propose(base3, claim3["token"], status=403)
        self.tool(base3, claim3["token"], "capture_lead", {"name": "Asha", "evidence": "I am Asha"}, status=403)
        bad = self.client.post("/api/agents", json={"name": "Bad", "organization": "X", "system_prompt": "x",
                                                     "greeting": "x", "voice": "en_US-lessac-medium",
                                                     "tools": ["confirm_appointment"]})
        self.assertEqual(bad.status_code, 422)
        # A tool token is useless once the call has ended.
        self.body(self.client.post(base + "/events", headers=self.service, json={
            "kind": "ended", "timestamp": now().isoformat(), "status": "completed"}))
        self.assertEqual(self.tool(base, claim["token"], "check_availability", payload, status=409)["code"], "call_not_active")
        audit = self.body(self.client.get(f"/api/calls/{call_id}/tools"))["executions"]
        self.assertEqual({row["error_code"] for row in audit if row["status"] == "rejected"},
                         {"invalid_call_token", "invalid_input", "call_not_active"})

    def test_two_stage_booking_confirmation_and_idempotency(self):
        call_id, base, claim = self.start_call()
        token = claim["token"]
        slots = self.tool(base, token, "check_availability", {"date": self.day.isoformat()})["slots"]
        self.assertEqual(slots[0]["label"], "9:00 AM")
        evidence = "My name is Asha Rao and my number is 98450 12345"
        proposal = self.propose(base, token, name="Asha Rao", phone="98450 12345", email="asha@example.com",
                                evidence=evidence)
        self.assertEqual(proposal["contact"], ["name", "phone"])  # the email was never said, so it is dropped
        self.assertIn("10:00 AM IST", proposal["read_back"])
        confirm = {"action_id": proposal["action_id"], "utterance": "Yes"}
        self.assertEqual(self.tool(base, token, "confirm_appointment", confirm, status=409)["code"], "not_presented")
        self.present(base, token, proposal["action_id"])
        self.assertEqual(self.tool(base, token, "confirm_appointment", confirm | {"utterance": "maybe"})["result"], "ambiguous")
        self.assertEqual(self.tool(base, token, "confirm_appointment", confirm | {"utterance": "Sure, but make it 4"})["result"],
                         "ambiguous")
        key = "confirm-" + uuid4().hex
        booked = self.tool(base, token, "confirm_appointment", confirm, key=key)
        self.assertEqual(booked["result"], "confirmed")
        replay = self.client.post(base + "/tools/confirm_appointment", json=confirm,
                                  headers=self.service | {"X-Call-Token": token, "Idempotency-Key": key})
        self.assertEqual((replay.json(), replay.headers.get("Idempotent-Replay")), (booked, "true"))
        self.assertEqual(self.tool(base, token, "confirm_appointment", confirm)["appointment_id"], booked["appointment_id"])
        appointment = self.body(self.client.get("/api/appointments/" + booked["appointment_id"]))
        self.assertEqual(datetime.fromisoformat(appointment["starts_at"]).astimezone(UTC).time(), time(4, 30))  # 10:00 IST
        self.assertEqual((appointment["caller_name"], appointment["caller_email"]), ("Asha Rao", None))
        self.assertEqual([e["kind"] for e in appointment["events"]], ["booked"])
        self.assertIsNotNone(appointment["lead_id"])
        self.assertEqual(self.body(self.client.get("/api/leads/" + appointment["lead_id"]))["phone"], "98450 12345")
        self.assertEqual(self.run_db(lambda db: db.scalar(select(Appointment.id).where(Appointment.call_id == UUID(call_id)))),
                         UUID(booked["appointment_id"]))
        listed = self.body(self.client.get("/api/appointments?scope=upcoming"))
        self.assertEqual([item["id"] for item in listed["items"]], [booked["appointment_id"]])
        # A declined proposal books nothing.
        declined = self.propose(base, token, at="11:00")
        self.present(base, token, declined["action_id"])
        self.assertEqual(self.tool(base, token, "confirm_appointment", {
            "action_id": declined["action_id"], "utterance": "No, that's wrong"})["result"], "declined")
        self.assertEqual(self.body(self.client.get("/api/appointments?scope=all"))["total"], 1)
        tools = self.body(self.client.get(f"/api/calls/{call_id}/tools"))
        self.assertEqual([a["status"] for a in tools["actions"]], ["confirmed", "declined"])
        propose_row = next(e for e in tools["executions"] if e["tool"] == "propose_appointment")
        self.assertEqual(propose_row["request"]["phone"], "***45")
        self.assertEqual(propose_row["request"]["evidence"], f"<{len(evidence)} characters>")

    def test_double_booking_holds_expiry_and_cancellation(self):
        _, base_a, claim_a = self.start_call()
        _, base_b, claim_b = self.start_call()
        held = self.propose(base_a, claim_a["token"], at="12:00")
        labels = [s["label"] for s in self.tool(base_b, claim_b["token"], "check_availability",
                                                {"date": self.day.isoformat()})["slots"]]
        self.assertNotIn("12:00 PM", labels)  # another caller's pending proposal holds the slot
        self.assertEqual(self.propose(base_b, claim_b["token"], at="12:00", status=409)["code"], "slot_unavailable")
        self.present(base_a, claim_a["token"], held["action_id"])
        booked = self.tool(base_a, claim_a["token"], "confirm_appointment",
                           {"action_id": held["action_id"], "utterance": "yes please"})
        self.assertEqual(booked["result"], "confirmed")
        self.assertEqual(self.propose(base_b, claim_b["token"], at="12:00", status=409)["code"], "slot_unavailable")

        async def overlap(db):
            existing = await db.get(Appointment, UUID(booked["appointment_id"]))
            db.add(Appointment(organization_id=existing.organization_id, agent_id=existing.agent_id, starts_at=existing.starts_at + timedelta(minutes=15),
                               ends_at=existing.ends_at + timedelta(minutes=15), timezone="Asia/Kolkata",
                               idempotency_key="direct-" + uuid4().hex))
            await db.flush()
        with self.assertRaises(IntegrityError):  # enforced by PostgreSQL, not only by application checks
            self.run_db(overlap)

        expiring = self.propose(base_b, claim_b["token"], at="13:00")
        self.present(base_b, claim_b["token"], expiring["action_id"])
        self.run_db(lambda db: db.execute(update(PendingAction).where(PendingAction.id == UUID(expiring["action_id"]))
                                          .values(expires_at=now() - timedelta(seconds=1))))
        self.assertEqual(self.tool(base_b, claim_b["token"], "confirm_appointment", {
            "action_id": expiring["action_id"], "utterance": "Yes"})["result"], "expired")
        self.assertEqual(self.tool(base_b, claim_b["token"], "confirm_appointment", {
            "action_id": expiring["action_id"], "utterance": "Yes"}, status=409)["code"], "action_closed")

        cancelled = self.body(self.client.post(f"/api/appointments/{booked['appointment_id']}/cancel",
                                               json={"reason": "Synthetic test"}))
        self.assertEqual((cancelled["status"], [e["kind"] for e in cancelled["events"]]), ("cancelled", ["booked", "cancelled"]))
        self.assertEqual(self.client.post(f"/api/appointments/{booked['appointment_id']}/cancel", json={}).status_code, 409)
        retry = self.propose(base_b, claim_b["token"], at="12:00")  # the cancelled slot is free again
        self.present(base_b, claim_b["token"], retry["action_id"])
        rebooked = self.tool(base_b, claim_b["token"], "confirm_appointment", {"action_id": retry["action_id"], "utterance": "Yes"})
        moved = self.body(self.client.post(f"/api/appointments/{rebooked['appointment_id']}/reschedule",
                                           json={"date": self.day.isoformat(), "time": "15:00"}), 201)
        self.assertEqual((moved["rescheduled_from_id"], moved["local_start"].split("· ")[1]),
                         (rebooked["appointment_id"], "3:00 PM IST"))
        self.assertEqual(self.body(self.client.get("/api/appointments/" + rebooked["appointment_id"]))["status"], "rescheduled")

    def test_lead_capture_grounding_rate_limits_and_closed_days(self):
        call_id, base, claim = self.start_call()
        token = claim["token"]
        self.assertEqual(self.tool(base, token, "capture_lead", {"name": "Invented Person", "evidence": "I want a website"},
                                   status=422)["code"], "no_grounded_fields")
        lead = self.tool(base, token, "capture_lead", {"name": "Ravi", "company": "Ravi Foods",
                                                       "evidence": "This is Ravi from Ravi Foods"})
        self.assertEqual(lead["fields"], ["company", "name"])
        self.configure(self.agent["id"], exceptions=[{"day": self.day.isoformat(), "kind": "closed"}])
        closed = self.tool(base, token, "check_availability", {"date": self.day.isoformat()})
        self.assertEqual(closed["slots"], [])
        self.assertTrue(closed["next_available_dates"])
        self.tool(base, token, "check_availability", {"date": "2020-01-01"}, status=422)
        statuses = [self.client.post(base + "/tools/check_availability", json={"date": self.day.isoformat()}, headers=self.service | {
            "X-Call-Token": token, "Idempotency-Key": "burst-" + uuid4().hex}).status_code for _ in range(32)]
        self.assertIn(429, statuses)
        limited = self.run_db(lambda db: db.scalar(select(ToolExecution).where(
            ToolExecution.call_id == UUID(call_id), ToolExecution.error_code == "rate_limited").limit(1)))
        self.assertIn(":retryable:", limited.idempotency_key)  # a throttled key can be retried later

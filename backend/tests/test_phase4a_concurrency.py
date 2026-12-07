"""Concurrency tests for slot holds and bookings against a real local server (separate connections, real races)."""
import asyncio
import os
import socket
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import jwt
import uvicorn
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from backend.app import scheduling
from backend.app.database import now, open_database
from backend.app.main import app
from backend.app.models import Appointment, Call, PendingAction
from backend.app.tools import expire_holds
from backend.tests.support import reset_test_database

ZONE = "Asia/Kolkata"


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@unittest.skipUnless(os.getenv("CALLPILOT_TEST_DATABASE_URL"), "Set a dedicated PostgreSQL test URL.")
class SlotConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = reset_test_database()
        cls.port = free_port()
        cls.env = patch.dict(os.environ, {
            "DATABASE_URL": cls.url, "LIVEKIT_URL": "ws://127.0.0.1:7880", "LIVEKIT_API_KEY": "concurrency-key",
            "LIVEKIT_API_SECRET": "concurrency-secret-with-sufficient-length",
            "CALLPILOT_SERVICE_KEY": "concurrency-service", "DASHBOARD_KEY": "concurrency-dashboard",
        })
        cls.env.start()
        cls.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=cls.port, log_level="warning"))
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        deadline = time.monotonic() + 10
        while not cls.server.started and time.monotonic() < deadline:
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(10)
        cls.env.stop()

    def setUp(self):
        reset_test_database()
        self.base = f"http://127.0.0.1:{self.port}"
        self.dashboard = httpx.Client(base_url=self.base, timeout=15)
        self.addCleanup(self.dashboard.close)
        self.dashboard.post("/api/dashboard/login", json={"key": "concurrency-dashboard"}).raise_for_status()
        agent = self.dashboard.post("/api/agents", json={
            "name": "Race", "organization": "Synthetic Clinic", "system_prompt": "Book visits.", "greeting": "Hi.",
            "voice": "en_US-lessac-medium",
            "tools": ["check_availability", "confirm_appointment", "propose_appointment"]})
        self.assertEqual(agent.status_code, 201, agent.text)
        self.agent_id = agent.json()["id"]
        self.dashboard.put(f"/api/agents/{self.agent_id}/scheduling", json={
            "timezone": ZONE, "duration_minutes": 30, "min_notice_minutes": 0, "horizon_days": 30,
            "pending_ttl_seconds": 120, "exceptions": [],
            "rules": [{"weekday": d, "start_time": "09:00", "end_time": "17:00"} for d in range(7)]}).raise_for_status()
        self.day = (datetime.now(scheduling.zone(ZONE)) + timedelta(days=2)).date().isoformat()

    def start_call(self):
        token = self.dashboard.post("/api/livekit/token", json={"agent_id": self.agent_id}).json()
        room = jwt.decode(token["participantToken"], options={"verify_signature": False})["video"]["room"]
        path = f"/api/internal/calls/{room}"
        claim = self.dashboard.post(path + "/tool-session", headers={"Authorization": "Bearer concurrency-service"})
        claim.raise_for_status()
        return {"call_id": token["callId"], "path": path, "token": claim.json()["token"]}

    def post(self, call, path, payload=None, key=None):
        headers = {"Authorization": "Bearer concurrency-service", "X-Call-Token": call["token"],
                   "Idempotency-Key": key or "k-" + uuid4().hex}
        with httpx.Client(base_url=self.base, timeout=15) as client:
            return client.post(call["path"] + path, json=payload, headers=headers)

    def race(self, jobs):
        """Run callables at the same instant on separate threads and connections."""
        barrier = threading.Barrier(len(jobs))

        def run(job):
            barrier.wait()
            return job()
        with ThreadPoolExecutor(len(jobs)) as pool:
            return list(pool.map(run, jobs))

    def propose(self, call, at):
        return self.post(call, "/tools/propose_appointment", {"date": self.day, "time": at})

    def book(self, call, at):
        proposal = self.propose(call, at)
        self.assertEqual(proposal.status_code, 200, proposal.text)
        action = proposal.json()["action_id"]
        self.assertEqual(self.post(call, f"/actions/{action}/presented").status_code, 200)
        return action

    def db(self, operation):
        async def run():
            engine, factory = open_database()
            try:
                async with factory.begin() as session:
                    return await operation(session)
            finally:
                await engine.dispose()
        return asyncio.run(run())

    def live_holds(self):
        return self.db(lambda db: db.scalar(select(func.count()).select_from(PendingAction).where(
            PendingAction.status == "pending")))

    def test_simultaneous_proposals_hold_a_slot_once(self):
        calls = [self.start_call() for _ in range(8)]
        winners = set()
        for attempt in range(3):  # repeat the race to make an interleaving bug likely to surface
            at = f"{10 + attempt}:00"
            results = self.race([lambda call=call: self.propose(call, at) for call in calls])
            statuses = sorted(r.status_code for r in results)
            self.assertEqual(statuses, [200] + [409] * 7, [r.text for r in results])
            self.assertTrue(all(r.json()["code"] == "slot_unavailable" for r in results if r.status_code == 409))
            winners |= {call["call_id"] for call, r in zip(calls, results) if r.status_code == 200}
        # A call keeps one live hold at a time, so a call that wins twice supersedes its earlier hold.
        self.assertEqual(self.live_holds(), len(winners))

    def test_overlapping_holds_are_rejected_by_postgresql(self):
        call = self.start_call()
        self.book(call, "12:00")

        async def overlap(db):
            held = await db.scalar(select(PendingAction).where(PendingAction.status == "pending"))
            other = await db.scalar(select(Call).where(Call.id != held.call_id).limit(1)) or await db.get(Call, held.call_id)
            db.add(PendingAction(call_id=other.id, agent_id=held.agent_id, idempotency_key="direct-" + uuid4().hex,
                                 payload={}, summary="direct", starts_at=held.starts_at + timedelta(minutes=10),
                                 ends_at=held.ends_at + timedelta(minutes=10), expires_at=now() + timedelta(minutes=2)))
            await db.flush()
        with self.assertRaises(IntegrityError) as caught:  # even code that skips the application lock cannot overlap
            self.db(overlap)
        self.assertIn("ex_pending_actions_no_overlap", str(caught.exception))

    def test_expired_holds_release_automatically(self):
        first, second = self.start_call(), self.start_call()
        self.book(first, "13:00")
        self.assertEqual(self.propose(second, "13:00").status_code, 409)
        self.db(lambda db: db.execute(update(PendingAction).values(expires_at=now() - timedelta(seconds=1))))
        self.assertEqual(self.propose(second, "13:00").status_code, 200)  # the lapsed hold no longer blocks
        statuses = self.db(lambda db: db.scalars(select(PendingAction.status).order_by(PendingAction.created_at)))
        self.assertEqual(list(statuses), ["expired", "pending"])

        self.db(lambda db: db.execute(update(PendingAction).values(expires_at=now() - timedelta(seconds=1))))

        async def sweep():
            engine, factory = open_database()
            try:
                return await expire_holds(factory)
            finally:
                await engine.dispose()
        self.assertEqual(asyncio.run(sweep()), 1)  # the worker sweep expires holds nobody touched
        self.assertEqual(self.live_holds(), 0)

    def test_duplicate_confirmations_create_one_appointment(self):
        call = self.start_call()
        action = self.book(call, "14:00")
        results = self.race([lambda: self.post(call, "/tools/confirm_appointment",
                                               {"action_id": action, "utterance": "Yes, please book it"})
                             for _ in range(4)])  # distinct idempotency keys, e.g. a retried request
        self.assertTrue(all(r.status_code == 200 and r.json()["result"] == "confirmed" for r in results),
                        [r.text for r in results])
        self.assertEqual(len({r.json()["appointment_id"] for r in results}), 1)
        count = self.db(lambda db: db.scalar(select(func.count()).select_from(Appointment)))
        self.assertEqual(count, 1)

    def test_confirmation_racing_a_dashboard_reschedule(self):
        caller, other = self.start_call(), self.start_call()
        existing = self.book(other, "09:00")
        moved = self.post(other, "/tools/confirm_appointment", {"action_id": existing, "utterance": "Yes"}).json()
        action = self.book(caller, "15:00")
        confirm, reschedule = self.race([
            lambda: self.post(caller, "/tools/confirm_appointment", {"action_id": action, "utterance": "Yes"}),
            lambda: self.dashboard.post(f"/api/appointments/{moved['appointment_id']}/reschedule",
                                        json={"date": self.day, "time": "15:00"}),
        ])
        self.assertEqual((confirm.status_code, confirm.json()["result"]), (200, "confirmed"))
        self.assertEqual(reschedule.status_code, 409, reschedule.text)  # the caller's hold protected the slot

        async def at_three(db):
            return await db.scalar(select(func.count()).select_from(Appointment).where(
                Appointment.status == "confirmed", Appointment.starts_at == select(PendingAction.starts_at).where(
                    PendingAction.id == UUID(action)).scalar_subquery()))
        self.assertEqual(self.db(at_three), 1)
        ok = self.dashboard.post(f"/api/appointments/{moved['appointment_id']}/reschedule",
                                 json={"date": self.day, "time": "16:00"})
        self.assertEqual(ok.status_code, 201, ok.text)  # rescheduling into a free slot still works
        cancelled = self.dashboard.post(f"/api/appointments/{ok.json()['id']}/cancel", json={})
        self.assertEqual((cancelled.status_code, cancelled.json()["status"]), (200, "cancelled"))

    def test_racing_bookings_through_two_calls(self):
        first, second = self.start_call(), self.start_call()
        a = self.book(first, "11:00")
        b = self.book(second, "11:30")
        results = self.race([
            lambda: self.post(first, "/tools/confirm_appointment", {"action_id": a, "utterance": "Yes"}),
            lambda: self.post(second, "/tools/confirm_appointment", {"action_id": b, "utterance": "Yes"}),
        ])
        self.assertEqual([r.json()["result"] for r in results], ["confirmed", "confirmed"])  # adjacent, not overlapping


    def test_capacity_admits_one_call_and_tells_others_the_line_is_busy(self):
        def token():
            with httpx.Client(base_url=self.base, timeout=15, cookies=self.dashboard.cookies) as client:
                return client.post("/api/livekit/token", json={"agent_id": self.agent_id})
        with patch.dict(os.environ, {"CALLPILOT_MAX_CONCURRENT_CALLS": "1"}):
            results = self.race([token for _ in range(5)])
            self.assertEqual(sorted(r.status_code for r in results), [200, 503, 503, 503, 503])
            busy = next(r for r in results if r.status_code == 503)
            self.assertEqual((busy.json()["detail"], busy.headers["Retry-After"]),
                             ("All lines are busy right now. Please try again in a few minutes.", "60"))
            self.assertEqual(self.db(lambda db: db.scalar(select(func.count()).select_from(Call))), 1)  # no orphan rows

            self.db(lambda db: db.execute(update(Call).values(status="completed", ended_at=now())))
            self.assertEqual(token().status_code, 200)  # a finished call frees the line
            self.db(lambda db: db.execute(update(Call).values(created_at=now() - timedelta(hours=1))))
            self.assertEqual(token().status_code, 200)  # a stale, unreconciled call does not block forever
        with patch.dict(os.environ, {"CALLPILOT_MAX_CONCURRENT_CALLS": "2"}):
            self.db(lambda db: db.execute(update(Call).values(status="completed")))
            self.assertEqual(sorted(r.status_code for r in self.race([token for _ in range(4)])), [200, 200, 503, 503])


if __name__ == "__main__":
    unittest.main()

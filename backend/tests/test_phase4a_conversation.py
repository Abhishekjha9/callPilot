"""Drive the voice agent's scheduling orchestration against a real local backend (no LiveKit audio or LLM)."""
import asyncio
import os
import socket
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import jwt
import uvicorn

from backend.app import scheduling
from backend.app.main import app
from backend.tests.support import reset_test_database

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "voice-agent"))
from toolkit import Scheduler, ToolSession  # noqa: E402


class Playback:
    interrupted = False

    async def wait_for_playout(self):
        return None


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@unittest.skipUnless(os.getenv("CALLPILOT_TEST_DATABASE_URL"), "Set a dedicated PostgreSQL test URL.")
class ConversationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        url = reset_test_database()
        cls.port = free_port()
        cls.env = patch.dict(os.environ, {
            "DATABASE_URL": url, "LIVEKIT_URL": "ws://127.0.0.1:7880", "LIVEKIT_API_KEY": "conversation-key",
            "LIVEKIT_API_SECRET": "conversation-secret-with-sufficient-length",
            "CALLPILOT_SERVICE_KEY": "conversation-service", "DASHBOARD_KEY": "conversation-dashboard",
            "CALLPILOT_API_URL": f"http://127.0.0.1:{cls.port}",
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
        # One server process owns the app's lifespan and database engine; the test talks to it over HTTP.
        self.client = httpx.Client(base_url=f"http://127.0.0.1:{self.port}", timeout=10)
        self.addCleanup(self.client.close)
        self.client.post("/api/dashboard/login", json={"key": "conversation-dashboard"}).raise_for_status()
        agent = self.client.post("/api/agents", json={
            "name": "Booker", "organization": "Synthetic Clinic", "system_prompt": "Book visits.", "greeting": "Hi.",
            "voice": "en_US-lessac-medium", "tools": ["capture_lead", "check_availability", "confirm_appointment",
                                                      "propose_appointment"]}).json()
        self.client.put(f"/api/agents/{agent['id']}/scheduling", json={
            "timezone": "America/New_York", "duration_minutes": 30, "min_notice_minutes": 0, "horizon_days": 60,
            "pending_ttl_seconds": 120, "exceptions": [],
            "rules": [{"weekday": d, "start_time": "09:00", "end_time": "17:00"} for d in range(7)]}).raise_for_status()
        token = self.client.post("/api/livekit/token", json={"agent_id": agent["id"]}).json()
        self.call_id = token["callId"]
        self.room = jwt.decode(token["participantToken"], options={"verify_signature": False})["video"]["room"]
        tomorrow = datetime.now(scheduling.zone("America/New_York")).date() + timedelta(days=1)
        self.tomorrow = f"{tomorrow:%B} {tomorrow.day}"

    def converse(self, turns):
        async def run():
            session = ToolSession(self.room)
            self.assertTrue(await session.claim())
            scheduler = Scheduler(session)
            results = []
            for index, text in enumerate(turns):
                turn = await scheduler.handle(text, f"item_{index:04d}")
                if turn.present:
                    scheduler.presented(Playback(), turn.present)
                    await scheduler.presenting
                results.append(turn)
            return results
        return asyncio.run(run())

    def test_availability_proposal_clarification_and_booking(self):
        turns = self.converse([
            "Hi, what services do you offer?",
            "My name is Maya Chen. Do you have any openings tomorrow?",
            "I'd like 10:30 am please",
            "hmm maybe",
            "Yes, that's correct.",
        ])
        self.assertIsNone(turns[0].speak)
        self.assertIn("I have 9 AM, 9:30 AM or 10 AM free, New York time", turns[1].speak)
        self.assertTrue(turns[2].speak.startswith("Just to confirm, I can book a 30-minute appointment on"))
        self.assertIn(f"{self.tomorrow} at 10:30 AM", turns[2].speak)
        self.assertIn("for Maya Chen", turns[2].speak)
        self.assertTrue(turns[3].speak.startswith("Sorry, I need a clear yes or no."))
        self.assertTrue(turns[4].speak.startswith("You're booked: a 30-minute appointment on"))
        self.assertIsNone(turns[4].present)
        listed = self.client.get("/api/appointments?scope=upcoming").json()["items"]
        self.assertEqual([(a["caller_name"], a["call_id"]) for a in listed], [("Maya Chen", self.call_id)])

    def test_declined_then_new_time_and_unreachable_backend(self):
        turns = self.converse([
            "Can I book tomorrow at 2 pm?",
            "No, make it 3 pm instead",
            "No.",
        ])
        self.assertIn(" at 2 PM E", turns[0].speak)
        self.assertIn(" at 3 PM E", turns[1].speak)  # an unclear reply that names a new time becomes a new proposal
        self.assertTrue(turns[2].speak.startswith("No problem, I haven't booked that."))
        booked = [a for a in self.client.get("/api/appointments?scope=all").json()["items"] if a["call_id"] == self.call_id]
        self.assertEqual(booked, [])
        actions = self.client.get(f"/api/calls/{self.call_id}/tools").json()["actions"]
        self.assertEqual([a["status"] for a in actions], ["superseded", "declined"])

        async def offline():
            session = ToolSession(self.room)
            session.url = "http://127.0.0.1:9/api/internal/calls/" + self.room  # nothing listens here
            session.token, session.tools = "x" * 43, {"check_availability", "propose_appointment"}
            return await Scheduler(session).handle("Any openings tomorrow?", "item_offline")
        failed = asyncio.run(offline())
        self.assertIn("nothing has been booked", failed.speak)

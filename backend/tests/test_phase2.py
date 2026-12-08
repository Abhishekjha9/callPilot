import asyncio
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import jwt
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from backend.app.database import now, open_database
from backend.app.main import ORIGIN, app
from backend.app.models import Call, Recording, SummaryJob
from backend.app.worker import Analysis, maintain_recordings, process_job, reconcile, summarize
from backend.tests.support import TEST_PASSWORD, create_user, reset_test_database, sign_in


class SummaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_insufficient_transcript_skips_inference(self):
        result = await summarize([])
        self.assertEqual(result.outcome, "unknown")
        self.assertFalse(result.follow_up_required)

    async def test_schema_rejects_invalid_outcome_and_coerced_flags(self):
        with self.assertRaises(ValidationError):
            Analysis.model_validate({"summary": "Text", "outcome": "booked", "follow_up_required": "yes",
                                     "key_points": [], "customer_requirements": []})

    async def test_cloud_summary_uses_groq_and_keeps_schema_validation(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        response = MagicMock()
        response.json.return_value = {"choices": [{"message": {"content": (
            '{"summary":"Caller asked about hours.","outcome":"information_requested",'
            '"customer_requirements":[],"key_points":[],"follow_up_required":false,"lead":null}'
        )}}]}
        with patch.dict("os.environ", {"CALLPILOT_INFERENCE_MODE": "cloud",
                                       "DEEPGRAM_API_KEY": "test", "GROQ_API_KEY": "test"}), \
                patch("backend.app.worker.httpx.AsyncClient") as client:
            post = client.return_value.__aenter__.return_value.post
            post.return_value = response
            result = await summarize([SimpleNamespace(speaker="caller", content="What are your hours?")])
            self.assertEqual(result.outcome, "information_requested")
            self.assertEqual(post.call_args.args[0], "https://api.groq.com/openai/v1/chat/completions")
            payload = post.call_args.kwargs["json"]
            self.assertEqual(payload["model"], "openai/gpt-oss-20b")
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            self.assertFalse(payload["stream"])

@unittest.skipUnless(os.getenv("CALLPILOT_TEST_DATABASE_URL"), "Set CALLPILOT_TEST_DATABASE_URL to a dedicated test database.")
class PostgresTests(unittest.TestCase):
    def setUp(self):
        reset_test_database()

    def test_migration_history_summary_and_recording_access(self):
        with tempfile.TemporaryDirectory() as recordings, patch.dict(os.environ, {
            "DATABASE_URL": os.environ["CALLPILOT_TEST_DATABASE_URL"],
            "LIVEKIT_URL": "ws://127.0.0.1:7880",
            "LIVEKIT_API_KEY": "test-key", "LIVEKIT_API_SECRET": "test-secret-for-persistent-integration",
            "DASHBOARD_KEY": "integration-dashboard-key", "CALLPILOT_SERVICE_KEY": "integration-worker-key",
            "RECORDING_DIR": recordings, "RECORDING_RETENTION_ENABLED": "1",  # retention is off in tests by default
        }):
            migration = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            command.upgrade(migration, "head")
            command.check(migration)
            service = {"Authorization": "Bearer integration-worker-key"}
            with TestClient(app) as browser:
                self.assertEqual(browser.get("/api/calls").status_code, 401)
                create_user("owner@example.test")
                self.assertEqual(browser.post("/api/auth/login", json={
                    "email": "owner@example.test", "password": "wrong-password-123"}).status_code, 401)
                self.assertEqual(browser.post("/api/auth/login", json={"email": "owner@example.test", "password": TEST_PASSWORD},
                                              headers={"origin": ORIGIN}).status_code, 200)
                baseline = browser.get("/api/dashboard/overview").json()["total"]
                disabled = browser.post("/api/livekit/token", json={}).json()
                denied = browser.put(f"/api/calls/{disabled['callId']}/recording", headers={
                    "Authorization": "Bearer anything", "Content-Type": "audio/webm", "X-Recording-Duration": "1",
                }, content=b"fake")
                self.assertEqual(denied.status_code, 403)
                self.assertEqual(browser.post("/api/livekit/token", json={"recording_consent": "true"}).status_code, 422)
                data = browser.post("/api/livekit/token", json={"recording_consent": True}).json()
                base = f"/api/calls/{data['callId']}"
                self.assertEqual(browser.get(base).json()["status"], "connecting")
                room = jwt.decode(data["participantToken"], options={"verify_signature": False})["video"]["room"]
                events = f"/api/internal/calls/{room}/events"
                started = now()
                send = lambda kind, **payload: browser.post(events, headers=service, json={
                    "kind": kind, "timestamp": now().isoformat(), **payload,
                })
                self.assertEqual(browser.post(events, json={"kind": "started", "timestamp": started.isoformat()}).status_code, 401)
                self.assertEqual(send("agent_ready").json()["status"], "active")
                for _ in range(2):
                    self.assertEqual(send("message", event_id="utterance-1", speaker="caller",
                                          content="I need a website.").status_code, 200)
                self.assertEqual(send("message", event_id="utterance-2", speaker="agent", content="What kind?").status_code, 200)
                self.assertEqual(send("ended", status="completed", reason="client_initiated").status_code, 200)
                self.assertEqual(send("ended", status="failed").json()["status"], "completed")
                self.assertEqual([message["sequence_number"] for message in browser.get(base + "/transcript").json()], [1, 2])
                self.assertEqual(browser.get("/api/dashboard/overview").json()["total"], baseline + 2)
                listing = browser.get("/api/calls", params={"q": data["callId"][:8], "status": "completed", "page_size": 1}).json()
                self.assertEqual(listing["total"], 1)
                self.assertEqual(listing["items"][0]["id"], data["callId"])
                self.assertEqual(browser.get("/api/calls?page=2&page_size=1").json()["page"], 2)

                headers = {"Authorization": "Bearer " + data["recordingToken"],
                           "Content-Type": "audio/webm", "X-Recording-Duration": "1"}
                self.assertEqual(browser.put(base + "/recording", headers=headers, content=b"wrong file").status_code, 422)
                fixture = b"\x1aE\xdf\xa3test storage lifecycle"
                self.assertEqual(browser.put(base + "/recording", headers=headers, content=fixture).status_code, 200)
                self.assertEqual(browser.put(base + "/recording", headers=headers, content=fixture).status_code, 200)
                self.assertEqual(browser.get(base + "/recording").content, fixture)
                self.assertIn("attachment", browser.get(base + "/recording/download").headers["content-disposition"])
                self.assertEqual(browser.get(base + "/recording", headers={"Range": "bytes=0-3"}).status_code, 206)
                self.assertEqual(browser.delete(base + "/recording", headers={"origin": "https://example.com"}).status_code, 403)
                self.assertEqual(browser.delete(base + "/recording", headers={"origin": ORIGIN}).status_code, 200)
                self.assertFalse(list(Path(recordings).iterdir()))
                self.assertEqual(browser.get(base + "/recording").status_code, 404)
                self.assertEqual(browser.post("/api/auth/logout").status_code, 200)
                self.assertEqual(browser.get(base + "/recording/download").status_code, 401)

                async def complete_job():
                    engine, factory = open_database()
                    try:
                        async with factory.begin() as db:
                            disabled_call = await db.get(Call, UUID(disabled["callId"]))
                            disabled_call.created_at = now() - timedelta(minutes=2)
                            job = await db.scalar(select(SummaryJob).where(SummaryJob.call_id == UUID(data["callId"])))
                            job.available_at = now() - timedelta(hours=1)
                        outcome = Analysis(summary="The caller needs a website.", outcome="information_requested",
                                           customer_requirements=["Website"], key_points=[], follow_up_required=False)
                        with patch("backend.app.worker.summarize", AsyncMock(return_value=outcome)):
                            await process_job(factory)
                    finally:
                        await engine.dispose()

                asyncio.run(complete_job())
                sign_in(browser)
                self.assertEqual(browser.get(base + "/summary").json()["status"], "ready")
                send("message", event_id="utterance-2", speaker="agent", content="Duplicate")
                self.assertEqual(browser.get(base + "/summary").json()["status"], "ready")
                send("message", event_id="utterance-3", speaker="caller", content="A small business site.")
                self.assertEqual(browser.get(base + "/summary").json()["status"], "queued")
                self.assertEqual(len(browser.get(base + "/transcript").json()), 3)

                expiring = browser.post("/api/livekit/token", json={"recording_consent": True}).json()
                expiring_id = UUID(expiring["callId"])
                expiring_route = f"/api/calls/{expiring_id}/recording"
                self.assertEqual(browser.put(expiring_route, headers={
                    **headers, "Authorization": "Bearer " + expiring["recordingToken"],
                }, content=fixture).status_code, 200)

                async def expire_recording():
                    engine, factory = open_database()
                    try:
                        async with factory.begin() as db:
                            row = await db.scalar(select(Recording).where(Recording.call_id == expiring_id))
                            row.created_at = now() - timedelta(days=100)
                            call = await db.get(Call, expiring_id)
                            call.created_at = now() - timedelta(minutes=2)
                            call.started_at = call.created_at
                            call.last_seen_at = now() - timedelta(seconds=30)
                            call.status = "active"
                        await maintain_recordings(factory)
                        empty_livekit = SimpleNamespace(room=SimpleNamespace(
                            list_rooms=AsyncMock(return_value=SimpleNamespace(rooms=[]))))
                        await reconcile(factory, empty_livekit)
                    finally:
                        await engine.dispose()

                asyncio.run(expire_recording())
                self.assertEqual(browser.get(expiring_route).status_code, 404)
                self.assertEqual(browser.get(f"/api/calls/{expiring_id}").json()["status"], "interrupted")
                self.assertFalse(list(Path(recordings).iterdir()))

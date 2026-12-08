import asyncio
import os
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import jwt
import httpx
from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.app.database import now, open_database
from backend.app import agents as agent_routes
from backend.app.knowledge import parse_document
from backend.app.leads import LeadDraft, save_extracted_lead, supported
from backend.app.main import app
from backend.app.models import ALEX_ID, Call, LeadCall
from backend.app.worker import Analysis
from backend.tests.support import TEST_PASSWORD, create_user, reset_test_database, sign_in


class KnowledgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_processing_and_invalid_binary(self):
        kind, pieces = await parse_document(b"# Current catalog\nWebsite plans and onboarding.", "catalog.md")
        self.assertEqual(kind, "md")
        self.assertIn("onboarding", pieces[0])
        with self.assertRaises(HTTPException):
            await parse_document(b"binary\x00", "broken.txt")
        with self.assertRaises(HTTPException):
            await parse_document(b"not a PDF", "bad.pdf")

    async def test_caller_grounding(self):
        self.assertTrue(supported("A website project", "I need a website project."))
        self.assertFalse(supported("Ann", "I work with Joanna."))


@unittest.skipUnless(os.getenv("CALLPILOT_TEST_DATABASE_URL"), "Set a dedicated PostgreSQL test URL.")
class StudioTests(unittest.TestCase):
    def setUp(self):
        reset_test_database()
        env = patch.dict(os.environ, {
            "DATABASE_URL": os.environ["CALLPILOT_TEST_DATABASE_URL"],
            "LIVEKIT_URL": "ws://127.0.0.1:7880", "LIVEKIT_API_KEY": "studio-test-key",
            "LIVEKIT_API_SECRET": "studio-test-secret-with-sufficient-length",
            "CALLPILOT_SERVICE_KEY": "studio-test-service", "DASHBOARD_KEY": "studio-test-dashboard",
        })
        env.start()
        self.addCleanup(env.stop)
        command.upgrade(Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), "head")
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.service = {"Authorization": "Bearer studio-test-service"}

    def body(self, response, status=200):
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def login(self):
        sign_in(self.client)

    def token(self, **payload):
        token = self.body(self.client.post("/api/livekit/token", json=payload))
        claims = jwt.decode(token["participantToken"], options={"verify_signature": False})
        return token, "/api/internal/calls/" + claims["video"]["room"]

    def create_agent(self, name, source_ids=()):
        payload = {"name": name, "organization": "Test Studio", "system_prompt": f"Follow the {name} workflow.",
                   "greeting": f"Hello from {name}.", "voice": "en_US-lessac-medium", "knowledge_ids": list(source_ids)}
        return self.body(self.client.post("/api/agents", json=payload), 201), payload

    def test_consent_authorization_and_stop(self):
        self.login()
        undecided, _ = self.token()
        declined, _ = self.token(recording_consent=False)
        granted, _ = self.token(recording_consent=True)
        self.assertIsNone(undecided["recordingToken"])
        self.assertIsNone(declined["recordingToken"])
        route = f"/api/calls/{granted['callId']}/recording"
        self.assertEqual(self.client.post(route + "/stopped").status_code, 403)
        headers = {"Authorization": "Bearer " + granted["recordingToken"]}
        self.body(self.client.post(route + "/stopped", headers=headers))
        for value, token in (("undecided", undecided), ("declined", declined), ("granted", granted)):
            call = self.body(self.client.get("/api/calls/" + token["callId"]))
            self.assertEqual(call["recording_consent"], value)
        self.assertIsNotNone(call["recording_stopped_at"])

    def test_agent_snapshot_knowledge_scope_and_archive(self):
        self.assertEqual(self.client.get("/api/agents").status_code, 401)
        self.login()
        self.assertEqual(self.body(self.client.get(f"/api/agents/{ALEX_ID}"))["organization"], "Vertexx Studio")
        a = self.body(self.client.post("/api/knowledge?name=Alpha&filename=a.txt", content=b"Project onboarding phrase: silver lantern."), 201)
        b = self.body(self.client.post("/api/knowledge?name=Beta&filename=b.txt", content=b"Project onboarding phrase: garden rocket."), 201)
        first, payload = self.create_agent("Test Alpha", [a["id"]])
        second, _ = self.create_agent("Test Beta", [b["id"]])
        call, internal = self.token(agent_id=first["id"])
        _, other = self.token(agent_id=second["id"])
        self.assertEqual(self.client.get(internal + "/configuration").status_code, 401)
        self.body(self.client.put("/api/agents/" + first["id"], json=payload | {"greeting": "Changed", "knowledge_ids": [b["id"]]}))
        self.body(self.client.put("/api/knowledge/" + a["id"] + "?name=Alpha&filename=a.txt",
                                  content=b"Project onboarding phrase: replaced." ))
        configuration = self.body(self.client.get(internal + "/configuration", headers=self.service))
        self.assertEqual(configuration["greeting"], "Hello from Test Alpha.")
        for url, expected, excluded in [(internal, "silver lantern", "garden rocket"), (other, "garden rocket", "silver lantern")]:
            matches = self.body(self.client.post(url + "/knowledge", json={"query": "What is the onboarding phrase?"},
                                                 headers=self.service))
            text = " ".join(match["text"] for match in matches)
            self.assertIn(expected, text)
            self.assertNotIn(excluded, text)
        self.assertEqual(self.body(self.client.get("/api/calls/" + call["callId"]))["agent_id"], first["id"])
        clone = self.body(self.client.post("/api/agents/" + first["id"] + "/duplicate"), 201)
        self.assertFalse(clone["active"])
        self.assertEqual(self.client.post("/api/livekit/token", json={"agent_id": clone["id"]}).status_code, 404)
        self.token(agent_id=clone["id"], test=True)
        self.body(self.client.post("/api/agents/" + first["id"] + "/archive"))
        self.assertEqual(self.client.post("/api/livekit/token", json={"agent_id": first["id"]}).status_code, 404)
        self.body(self.client.delete("/api/knowledge/" + a["id"]))
        self.assertEqual(self.body(self.client.post(internal + "/knowledge", headers=self.service,
                                                  json={"query": "onboarding phrase"})), [])
        self.body(self.client.post("/api/auth/logout"))
        self.assertEqual(self.client.post("/api/livekit/token", json={"agent_id": second["id"]}).status_code, 401)

    def test_editable_knowledge_and_voice_snapshot(self):
        self.login()
        draft = {"name": "Service notes", "category": "Sales", "content": "The silver lantern plan includes design.",
                 "enabled": True}
        source = self.body(self.client.post("/api/knowledge/entries", json=draft), 201)
        self.assertEqual(source["category"], "Sales")
        self.assertEqual(self.body(self.client.get("/api/knowledge/" + source["id"]))["content"], draft["content"])
        found = lambda q: [row["id"] for row in self.body(self.client.get("/api/knowledge", params={"q": q}))]
        self.assertIn(source["id"], found("lanterns"))  # stemmed full-text match on content
        self.assertIn(source["id"], found("Sales"))
        self.assertNotIn(source["id"], found("zebra"))
        self.assertNotIn(source["id"], found("100%_"))
        agent, payload = self.create_agent("Voice Test", [source["id"]])
        payload.update(voice="aura-2-apollo-en", knowledge_ids=[source["id"]])
        self.body(self.client.put("/api/agents/" + agent["id"], json=payload))
        _, room = self.token(agent_id=agent["id"])
        config = self.body(self.client.get(room + "/configuration", headers=self.service))
        self.assertEqual(config["voice"], "aura-2-apollo-en")
        self.assertIn("silver lantern", str(self.body(self.client.post(room + "/knowledge", headers=self.service,
            json={"query": "silver lantern plan"}))))
        edited = draft | {"content": "The coral meadow plan includes hosting.", "category": "Operations"}
        self.body(self.client.put("/api/knowledge/" + source["id"] + "/entry", json=edited))
        _, new_room = self.token(agent_id=agent["id"])
        self.assertIn("coral meadow", str(self.body(self.client.post(new_room + "/knowledge", headers=self.service,
            json={"query": "coral meadow plan"}))))
        self.body(self.client.put("/api/knowledge/" + source["id"] + "/entry", json=edited | {"enabled": False}))
        self.assertEqual(self.body(self.client.post(new_room + "/knowledge", headers=self.service,
            json={"query": "coral meadow plan"})), [])
        self.body(self.client.delete("/api/knowledge/" + source["id"]))
        self.assertEqual(self.client.get("/api/knowledge/" + source["id"]).status_code, 404)

    def test_voice_preview_uses_server_key_and_cache(self):
        self.login()
        agent_routes._preview_cache.clear()
        calls = []
        def handle(request):
            calls.append(request)
            self.assertEqual(request.headers["authorization"], "Token synthetic-preview-key")
            return httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=b"synthetic-mp3")
        client_class = httpx.AsyncClient
        with patch.dict(os.environ, {"CALLPILOT_INFERENCE_MODE": "cloud", "DEEPGRAM_API_KEY": "synthetic-preview-key",
                                  "GROQ_API_KEY": "synthetic-groq-key"}), patch(
                "backend.app.agents.httpx.AsyncClient", side_effect=lambda **kwargs: client_class(
                    transport=httpx.MockTransport(handle), **kwargs)):
            for voice in ("aura-2-apollo-en", "aura-2-thalia-en", "aura-2-apollo-en"):
                result = self.client.post("/api/agents/voice-preview", json={"voice": voice})
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.headers["content-type"], "audio/mpeg")
                self.assertEqual(result.content, b"synthetic-mp3")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.client.post("/api/agents/voice-preview", json={"voice": "invalid"}).status_code, 422)

    def test_identical_caller_evidence_stays_separate_and_manual_edit_wins(self):
        self.login()
        a, _ = self.token()
        b, _ = self.token()

        async def extract(call_id):
            engine, factory = open_database()
            try:
                async with factory.begin() as db:
                    call = await db.get(Call, UUID(call_id))
                    call.status, call.ended_at = "completed", now()
                    analysis = Analysis(summary="Caller needs a website.", outcome="interested",
                                        customer_requirements=["website"], key_points=[], follow_up_required=False,
                                        lead=LeadDraft(evidence="I need a website", service="website", name="Invented Person"))
                    utterance = type("Message", (), {"content": "I need a website", "speaker": "caller"})()
                    await save_extracted_lead(db, call, analysis, [utterance])
                    await db.flush()
                    return str((await db.get(LeadCall, call.id)).lead_id)
            finally:
                await engine.dispose()

        left = asyncio.run(extract(a["callId"]))
        right = asyncio.run(extract(b["callId"]))
        self.assertNotEqual(left, right)
        lead = self.body(self.client.get("/api/leads/" + left))
        self.assertIsNone(lead["name"])
        self.body(self.client.put("/api/leads/" + left, json=lead | {"notes": "Reviewed", "status": "qualified"}))
        self.assertEqual(asyncio.run(extract(a["callId"])), left)
        edited = self.body(self.client.get("/api/leads/" + left))
        self.assertEqual((edited["notes"], edited["status"]), ("Reviewed", "qualified"))
        self.assertEqual(self.body(self.client.get("/api/leads/" + left + "/calls"))[0]["id"], a["callId"])

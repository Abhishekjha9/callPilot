import os
from unittest.mock import AsyncMock, patch
from uuid import UUID

import jwt

from backend.app.telephony import MockTelephony
from backend.tests.test_tenancy import SERVICE, TenancyBase, agent_body


class MockTelephonyTests(TenancyBase):
    def setUp(self):
        super().setUp()
        flag = patch.dict(os.environ, {"CALLPILOT_MOCK_TELEPHONY": "1", "CALLPILOT_MAX_CONCURRENT_CALLS": "1",
                                       "CALLPILOT_MOCK_INR_PER_MINUTE": "0.38"})
        flag.start()
        self.addCleanup(flag.stop)
        self.a, self.b = self.client(), self.client()
        self.signup(self.a, "phones@alpha.test", "Alpha")
        self.signup(self.b, "phones@beta.test", "Beta")
        self.agent_a = self.a.post("/api/agents", json=agent_body("Alpha", tools=["capture_lead"])).raise_for_status().json()["id"]
        self.agent_b = self.b.post("/api/agents", json=agent_body("Beta")).raise_for_status().json()["id"]
        for client, agent in [(self.a, self.agent_a), (self.b, self.agent_b)]:
            client.put("/api/mock-telephony/numbers/4101", json={"agent_id": agent}).raise_for_status()
        self.a.put("/api/mock-telephony/numbers/4102", json={"agent_id": self.agent_a}).raise_for_status()

    def incoming(self, client, **data):
        return client.post("/api/mock-telephony/calls", json={"number": "4101", **data})

    def test_routing_busy_hangup_and_recording(self):
        self.assertEqual(self.b.put("/api/mock-telephony/numbers/4102", json={"agent_id": self.agent_a}).status_code, 404)
        self.assertEqual(self.incoming(self.b, number="4102").status_code, 404)
        result = self.incoming(self.a, recording_consent=True).raise_for_status().json()
        call_id = result["callId"]
        token = jwt.decode(result["participantToken"], options={"verify_signature": False})
        room = token["video"]["room"]
        self.assertTrue(room.startswith("callpilot-mock-"))
        self.assertTrue(token["sub"].startswith("caller-"))
        self.assertTrue(result["recordingToken"])
        self.assertEqual(self.incoming(self.b).status_code, 503)
        self.assertEqual(self.b.get("/api/mock-telephony/calls").json(), [])
        hangup = f"/api/mock-telephony/calls/{call_id}/hangup"
        self.assertEqual(self.b.post(hangup).status_code, 404)
        with patch.object(MockTelephony, "disconnect", new_callable=AsyncMock) as disconnect:
            self.assertEqual(self.a.post(hangup).json()["status"], "interrupted")
            self.assertEqual(self.a.post(hangup).json()["status"], "interrupted")
            disconnect.assert_awaited_once_with(room)
        self.assertEqual(self.a.get(f"/api/internal/calls/{room}/configuration", headers=SERVICE).status_code, 404)
        self.assertEqual(self.incoming(self.b, scenario="failure").raise_for_status().json()["agentName"], "Beta")

    def test_scripted_call_lifecycle_cost_and_tenant_results(self):
        result = self.incoming(self.a, scenario="guided").raise_for_status().json()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["simulated_inr"], "0.29")
        self.assertNotIn("participantToken", result)
        call_id = result["callId"]
        UUID(call_id)
        transcript = self.a.get(f"/api/calls/{call_id}/transcript").raise_for_status().json()
        self.assertEqual([m["speaker"] for m in transcript], ["agent", "caller", "agent"])
        self.assertEqual(self.a.get("/api/leads").json()["total"], 1)
        self.assertEqual(self.b.get(f"/api/calls/{call_id}/transcript").status_code, 404)
        self.assertEqual(self.b.get("/api/leads").json()["total"], 0)
        failure = self.incoming(self.a, scenario="failure").raise_for_status().json()
        self.assertEqual((failure["status"], failure["simulated_inr"]), ("failed", "0.00"))

    def test_disabled_api_and_cloud_media_refusal(self):
        from backend.app.config import Settings
        from backend.app.main import app
        with patch.dict(os.environ, {"CALLPILOT_MOCK_TELEPHONY": "0"}):
            self.assertEqual(self.incoming(self.a).status_code, 404)
        with patch.object(app.state, "livekit", Settings("wss://example.test", "fake-key", "fake-secret")):
            self.assertEqual(self.incoming(self.a).status_code, 503)
            self.assertEqual(self.a.get("/api/mock-telephony/calls").json(), [])

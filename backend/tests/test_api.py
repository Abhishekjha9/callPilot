import os
import unittest
from unittest.mock import patch

import jwt
from fastapi.testclient import TestClient

from backend.app.main import AGENT_NAME, ORIGIN, app


class TokenTests(unittest.TestCase):
    def test_missing_credentials(self):
        with patch.dict(os.environ, {"DATABASE_URL": "", "LIVEKIT_URL": "", "LIVEKIT_API_KEY": "", "LIVEKIT_API_SECRET": ""}):
            with TestClient(app) as client:
                self.assertEqual(client.get("/health").json(), {"status": "ok", "livekitConfigured": False, "testEnvironment": False})
                self.assertEqual(client.get("/api/config").json()["agentName"], "Alex")
                self.assertEqual(client.post("/api/livekit/token").status_code, 503)

    def test_token_scope_and_cors(self):
        secret = "test-secret-for-isolated-token-validation"
        with patch.dict(os.environ, {"DATABASE_URL": "", "LIVEKIT_URL": "wss://test.example", "LIVEKIT_API_KEY": "test-key", "LIVEKIT_API_SECRET": secret}):
            with TestClient(app) as client:
                response = client.post("/api/livekit/token", headers={"origin": ORIGIN}, json={"room": "privileged"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["access-control-allow-origin"], ORIGIN)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.json()["serverUrl"], "wss://test.example")
                claim = jwt.decode(response.json()["participantToken"], secret, algorithms=["HS256"])
                self.assertEqual(claim["iss"], "test-key")
                self.assertEqual(claim["exp"] - claim["nbf"], 300)
                self.assertTrue(claim["sub"].startswith("caller-"))
                self.assertTrue(claim["video"]["room"].startswith("callpilot-"))
                self.assertEqual(claim["video"]["canPublishSources"], ["microphone"])
                self.assertFalse(claim["video"]["canPublishData"])
                self.assertEqual(claim["roomConfig"]["agents"][0]["agentName"], AGENT_NAME)
                second = client.post("/api/livekit/token").json()["participantToken"]
                other = jwt.decode(second, secret, algorithms=["HS256"])
                self.assertNotEqual(claim["sub"], other["sub"])
                self.assertNotEqual(claim["video"]["room"], other["video"]["room"])
                self.assertEqual(client.post("/api/livekit/token", headers={"origin": "https://example.com"}).status_code, 403)
                preflight = client.options("/api/livekit/token", headers={
                    "origin": ORIGIN, "access-control-request-method": "POST"
                })
                self.assertEqual(preflight.status_code, 200)

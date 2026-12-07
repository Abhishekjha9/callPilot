"""End-to-end harnesses refuse to run anywhere but the isolated test environment."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import e2e_guard  # noqa: E402


class GuardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.safe = {"DATABASE_URL": "postgresql+asyncpg://u@127.0.0.1:55432/callpilot_test",
                     "RECORDING_DIR": str(self.root / "recordings"),
                     "CALLPILOT_SECRET_FILE": str(self.root / "secrets.json"),
                     "CALLPILOT_SECRETS_KEY_FILE": str(self.root / "secrets.key"),
                     "CALLPILOT_MAIL_DIR": str(self.root / "mail")}

    def problems(self, env, *urls):
        with patch.dict(os.environ, env, clear=True):
            return e2e_guard.local_problems(*(urls or ("http://127.0.0.1:8000",)))

    def test_isolated_settings_pass(self):
        self.assertEqual(self.problems(self.safe, "http://127.0.0.1:8000", "http://localhost:3000"), [])

    def test_production_database_is_refused(self):
        env = dict(self.safe, DATABASE_URL="postgresql+asyncpg://u@127.0.0.1:55432/callpilot")
        self.assertTrue(any("test database" in p for p in self.problems(env)))

    def test_default_storage_is_refused(self):
        env = {k: v for k, v in self.safe.items() if k != "RECORDING_DIR"}
        self.assertTrue(any("RECORDING_DIR" in p for p in self.problems(env)))

    def test_remote_hosts_are_refused(self):
        self.assertTrue(self.problems(self.safe, "https://api.example.com"))

    def test_running_backend_must_report_a_test_database(self):
        class Response:
            def __init__(self, body):
                self.body = body

            def json(self):
                return self.body
        with patch.dict(os.environ, self.safe, clear=True):
            with patch("httpx.get", return_value=Response({"status": "ok", "testEnvironment": False})):
                with self.assertRaises(SystemExit):
                    e2e_guard.require_isolated("http://127.0.0.1:8000")
            with patch("httpx.get", return_value=Response({"status": "ok", "testEnvironment": True})):
                e2e_guard.require_isolated("http://127.0.0.1:8000")

    def test_init_env_writes_private_file_without_printing_keys(self):
        path = e2e_guard.init_env(self.root / "e2e")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        text = path.read_text()
        self.assertIn("CALLPILOT_MAX_CONCURRENT_CALLS=\"1\"", text)
        self.assertIn(str(self.root / "e2e" / "recordings"), text)


class HealthTests(unittest.TestCase):
    def test_health_reports_test_environment(self):
        from backend.app.main import health

        class Request:
            class app:
                class state:
                    livekit = None
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql+asyncpg://u@h/callpilot_test"}):
            self.assertTrue(health(Request())["testEnvironment"])
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql+asyncpg://u@h/callpilot", "CALLPILOT_ENV": ""}):
            self.assertFalse(health(Request())["testEnvironment"])


if __name__ == "__main__":
    unittest.main()

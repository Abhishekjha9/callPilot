"""The local launcher must keep telephone and browser workers on separate RTCs."""
import os
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from scripts import agents


class AgentStartupTests(TestCase):
    def test_teler_mode_starts_both_workers(self):
        cloud = MagicMock()
        private = MagicMock()
        cloud.poll.return_value = 1  # A child exit makes the supervisor stop both.
        private.poll.return_value = None
        with patch.dict(os.environ, {"CALLPILOT_TELER_ENABLED": "1", "LIVEKIT_URL": "wss://cloud.example.test"}), \
             patch.object(agents, "load_dotenv"), \
             patch.object(agents, "gateway_settings", return_value=(SimpleNamespace(url="ws://127.0.0.1:17901"), "secret")), \
             patch.object(agents.subprocess, "Popen", side_effect=[cloud, private]) as spawn:
            self.assertEqual(agents.main(), 1)
        self.assertEqual(spawn.call_count, 2)
        self.assertIn("voice-agent/agent.py", spawn.call_args_list[0].args[0][1])
        self.assertEqual(spawn.call_args_list[1].args[0][-1], "scripts.vobiz_agent")
        private.terminate.assert_called_once()

    def test_matching_livekit_urls_fail_before_starting_workers(self):
        with patch.dict(os.environ, {"CALLPILOT_TELER_ENABLED": "1", "LIVEKIT_URL": "ws://127.0.0.1:17901"}), \
             patch.object(agents, "load_dotenv"), \
             patch.object(agents, "gateway_settings", return_value=(SimpleNamespace(url="ws://127.0.0.1:17901"), "secret")), \
             patch.object(agents.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(SystemExit, "different LiveKit URLs"):
                agents.main()
        spawn.assert_not_called()

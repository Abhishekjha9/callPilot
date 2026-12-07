"""The agent server must accept as many simultaneous calls as CALLPILOT_MAX_CONCURRENT_CALLS, and no more."""
import math
import os
import unittest
from unittest.mock import patch


def effective_load(worker_load, active, reserved, threshold, idle):
    """LiveKit Agents' AgentServer._get_effective_load (1.8.x), used to answer job availability."""
    if active:
        estimate = worker_load / active
    elif math.isinf(threshold):
        estimate = 0.0
    else:
        estimate = threshold / max(idle, 1)
    return worker_load + reserved * estimate


def accepted_simultaneously(slots):
    """How many job requests arriving together (before any job starts) the server says yes to."""
    with patch.dict(os.environ, {"CALLPILOT_MAX_CONCURRENT_CALLS": str(slots)}):
        import agent
        idle = agent.max_concurrent_calls()  # the agent uses one warm process per slot
    reserved = 0
    while effective_load(0.0, 0, reserved, 0.99, idle) < 0.99:
        reserved += 1
    return reserved


class CapacityTests(unittest.TestCase):
    def test_server_matches_the_estimate_we_model(self):
        import inspect
        from livekit.agents import AgentServer
        source = inspect.getsource(AgentServer._get_effective_load)
        self.assertIn("load_threshold / max(default_idle, 1)", source)

    def test_simultaneous_calls_up_to_the_slot_count(self):
        for slots in (1, 2, 3):
            self.assertEqual(accepted_simultaneously(slots), slots)

    def test_running_calls_fill_the_slots(self):
        with patch.dict(os.environ, {"CALLPILOT_MAX_CONCURRENT_CALLS": "2"}):
            import agent

            class Server:
                active_jobs = [object()]
            self.assertEqual(agent.call_load(Server()), 0.5)
            Server.active_jobs = [object(), object()]
            self.assertGreaterEqual(agent.call_load(Server()), 0.99)


if __name__ == "__main__":
    unittest.main()

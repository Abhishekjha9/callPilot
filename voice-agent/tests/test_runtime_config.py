"""Every saved agent setting reaches the live agent's instructions; system guards stay separate."""
from unittest import TestCase

from studio import SAFETY_WITHOUT_TOOLS, StudioAgent

CONFIG = {"name": "Riya", "organization": "Acme Dental", "tone": "Warm and brisk",
          "objectives": "Book a cleaning visit", "system_prompt": "Ask about the last dental visit.",
          "greeting": "Hello from Acme.", "knowledge": {"source": 2}}


class RuntimeConfigTests(TestCase):
    def test_saved_identity_instructions_objective_and_tone_reach_the_agent(self):
        agent = StudioAgent(None, CONFIG)
        text = agent.instructions
        for value in ("Riya", "Acme Dental", "Warm and brisk", "Book a cleaning visit", "Ask about the last dental visit."):
            self.assertIn(value, text)
        self.assertIn(SAFETY_WITHOUT_TOOLS, text)
        self.assertTrue(agent.has_knowledge)

    def test_tool_agents_get_tool_rules_instead_of_the_no_tools_guard(self):
        agent = StudioAgent(None, CONFIG | {"knowledge": {}}, scheduler=object())
        self.assertNotIn(SAFETY_WITHOUT_TOOLS, agent.instructions)
        self.assertFalse(agent.has_knowledge)

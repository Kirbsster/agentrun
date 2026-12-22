import json
import unittest

import test_escalation


class RoutingSettingsTests(unittest.TestCase):
    git = test_escalation.EscalationTests.git
    cli = test_escalation.EscalationTests.cli
    configure = test_escalation.EscalationTests.configure
    prepare_job = test_escalation.EscalationTests.prepare_job

    def setUp(self):
        test_escalation.EscalationTests.setUp(self)
        self.args = ("--repo", str(self.repo))

    def test_ladders_and_gates_are_agreed_then_updated(self):
        self.cli("routing", *self.args, "ladder", "claude", "opus/low", "opus/medium", "opus/high")
        self.cli("routing", *self.args, "approval", "--efforts", "high", "--models", "astra")
        shown = self.cli("routing", *self.args, "show")
        self.assertEqual([tier["effort"] for tier in shown["ladders"]["claude"]], ["low", "medium", "high"])
        self.assertEqual(shown["require_approval"], {"efforts": ["high"], "models": ["astra"]})
        self.assertTrue(shown["prefer_expiring_quota"])
        self.cli("routing", *self.args, "quota-order", "off")
        self.assertFalse(self.cli("routing", *self.args, "show")["prefer_expiring_quota"])
        config = json.loads((self.repo / ".agentrun/config.json").read_text())
        self.assertEqual(config["routing"]["require_approval"]["models"], ["astra"])
        self.cli("routing", *self.args, "ladder", "agy", "gemini-4-neon-medium/low", code=1)

    def test_gated_tier_needs_recorded_approval(self):
        self.cli("routing", *self.args, "approval", "--efforts", "high")
        self.prepare_job("A")
        self.cli("route", *self.args, "A", "--provider", "agy", "--model", "gemini-4-neon-high",
                 "--effort", "high", "--reason", "Hard job", code=1)
        result = self.cli("route", *self.args, "A", "--provider", "agy", "--model", "gemini-4-neon-high",
                          "--effort", "high", "--reason", "Hard job", "--approved", "Human agreed in chat")
        self.assertIn("approved: Human agreed in chat", result["reason"])


if __name__ == "__main__":
    unittest.main()

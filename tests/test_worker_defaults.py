import json
import unittest
from pathlib import Path

from agentrun import adapters, policy


def settings_arg(argv):
    return json.loads(argv[argv.index("--settings") + 1])


class WorkerDefaultsTests(unittest.TestCase):
    def test_defaults_apply_to_every_provider_and_provider_keys_win(self):
        workers = {
            "defaults": {"network": True, "deny_commands": ["git push"]},
            "codex": {"subscription_only": True},
            "agy": {"subscription_only": True, "network": False},
        }
        profiles = policy.worker_profiles(workers)
        self.assertNotIn("defaults", profiles)
        self.assertIs(profiles["codex"]["network"], True)
        self.assertIs(profiles["agy"]["network"], False)
        self.assertEqual(profiles["agy"]["deny_commands"], ["git push"])
        entry, _ = policy.worker_config({"workers": workers}, "codex")
        self.assertIs(entry["network"], True)

    def test_push_and_merge_are_denied_by_default(self):
        profiles = policy.worker_profiles({"agy": {}, "claude": {}})
        self.assertEqual(profiles["agy"]["deny_commands"], policy.DEFAULT_DENY_COMMANDS)
        for provider, model, rule in (("agy", "gemini-4-neon-low", "command(git push*)"),
                                      ("claude", "opus", "Bash(git push*)")):
            route = {"provider": provider, "model": model, "effort": "low"}
            argv = adapters.command(route, Path("/worktree"), Path("/logs"), "prompt", "code",
                                    profiles[provider] | {"allowed_tools": []})
            self.assertIn(rule, settings_arg(argv)["permissions"]["deny"])

    def test_deny_commands_must_be_plain_prefixes(self):
        with self.assertRaises(ValueError):
            policy.worker_profiles({"defaults": {"deny_commands": ["git push*"]}, "agy": {}})


if __name__ == "__main__":
    unittest.main()

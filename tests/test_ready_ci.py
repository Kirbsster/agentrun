import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agentrun import lifecycle


class ReadyCiTests(unittest.TestCase):
    record = {"github_repo": "o/r", "pr": {"number": 7}}

    def runs(self, *payloads):
        replies = iter(SimpleNamespace(returncode=0, stdout=json.dumps(p)) for p in payloads)
        return patch.object(lifecycle.processes, "run", side_effect=lambda *a, **k: next(replies))

    def test_waits_for_latest_completed_run(self):
        pending = [{"status": "in_progress", "conclusion": None, "url": "u1", "id": 1}]
        done = [{"status": "completed", "conclusion": "failure", "url": "u1", "id": 1},
                {"status": "completed", "conclusion": "success", "url": "u2", "id": 2}]
        with self.runs(pending, done), patch.object(lifecycle.time, "sleep"):
            self.assertEqual(lifecycle.ci_check(".", self.record, "abc", "verify", timeout=60), ("success", "u2"))

    def test_times_out_without_a_run(self):
        with self.runs([]):
            self.assertEqual(lifecycle.ci_check(".", self.record, "abc", "verify", timeout=0), ("timed_out", None))


if __name__ == "__main__":
    unittest.main()

import io
import json
import os
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import test_dispatch_queue
from agentrun import attempts, cli, quota, supervisor

REAL_LINE = (
    '{"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1796854200, '
    '"rateLimitType": "five_hour", "overageStatus": "rejected", "isUsingOverage": false, '
    '"unifiedWindows": {"five_hour": {"utilization": 0.16, "resetsAt": 1796854200, "status": "allowed"}, '
    '"seven_day": {"utilization": 0.15, "resetsAt": 1797368400, "status": "allowed"}}}}'
)
NOW = 1796850000


def event(five=None, seven=None, status="allowed"):
    """A rate_limit_event line with resets relative to the real clock."""
    now = int(time.time())
    windows = {}
    if five is not None:
        windows["five_hour"] = {"utilization": five, "resetsAt": now + 3600, "status": "allowed"}
    if seven is not None:
        windows["seven_day"] = {"utilization": seven, "resetsAt": now + 86400, "status": "allowed"}
    return json.dumps({"type": "rate_limit_event",
                       "rate_limit_info": {"status": status, "unifiedWindows": windows}})


class StreamParsingTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state")}))

    def test_real_example_is_stored_and_shown_as_observed(self):
        self.assertIsNotNone(quota.capture_stream_event(REAL_LINE, "pilot", now=NOW))
        windows = {w["window"]: w for w in quota.status("pilot", 1800, now=NOW)["windows"]}
        self.assertEqual((windows["five_hour"]["used_percentage"], windows["five_hour"]["resets_at"]),
                         (16, 1796854200))
        self.assertEqual((windows["seven_day"]["used_percentage"], windows["seven_day"]["resets_at"]),
                         (15, 1797368400))
        self.assertEqual({w["status"] for w in windows.values()}, {"observed"})
        with patch.object(quota, "time", Mock(time=lambda: NOW)), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["quota", "--provider", "claude", "--account", "pilot"]), 0)
        self.assertIn("five_hour: observed · 16% used · reset at Unix 1796854200", out.getvalue())
        self.assertIn("seven_day: observed · 15% used · reset at Unix 1797368400", out.getvalue())

    def test_later_line_changing_one_window_renews_the_other(self):
        quota.capture_stream_event(REAL_LINE, "pilot", now=NOW)
        later = json.loads(REAL_LINE)
        later["rate_limit_info"]["unifiedWindows"]["five_hour"]["utilization"] = 0.2
        quota.capture_stream_event(json.dumps(later), "pilot", now=NOW + 1700)
        windows = {w["window"]: w for w in quota.status("pilot", 1800, now=NOW + 2000)["windows"]}
        self.assertEqual(windows["five_hour"]["used_percentage"], 20)
        self.assertEqual(windows["seven_day"]["status"], "observed")
        self.assertEqual(windows["seven_day"]["age_seconds"], 300)

    def test_malformed_and_out_of_range_values_are_ignored(self):
        def mutated(**changes):
            data = json.loads(REAL_LINE)
            data["rate_limit_info"]["unifiedWindows"]["five_hour"].update(changes)
            del data["rate_limit_info"]["unifiedWindows"]["seven_day"]
            return json.dumps(data)

        for line in ("not json", "[]", '{"type": "assistant"}', '{"type": "rate_limit_event"}',
                     '{"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": []}}',
                     mutated(utilization=1.5), mutated(utilization=-0.1), mutated(utilization="0.5"),
                     mutated(utilization=True), mutated(resetsAt=NOW - 1), mutated(resetsAt=NOW + 40 * 86400),
                     mutated(resetsAt="1796854200"), mutated(resetsAt=1796854200.5)):
            self.assertIsNone(quota.capture_stream_event(line, "pilot", now=NOW), line)
        self.assertEqual({w["status"] for w in quota.status("pilot", 1800, now=NOW)["windows"]}, {"unknown"})
        with self.assertRaises(ValueError):
            quota.capture_stream_event(REAL_LINE, "pilot", now=NOW, source="other")


class ProvisionalAdmissionTests(test_dispatch_queue.DispatchQueueTests):
    def setUp(self):
        super().setUp()
        (self.repo / ".agentrun/config.json").write_text(
            '{"workers":{"claude":{"account":"pilot","subscription_only":true},'
            '"codex":{"subscription_only":true,"refresh_quota":false}}}')

    def provisional(self, job="A"):
        self.claim_job(job, provider="claude")
        result = self.send(job)
        with closing(attempts.connect()) as db:
            return result, attempts.item(db, result["id"])

    def watch(self, row, lines, **kwargs):
        with closing(attempts.connect()) as db, db:
            db.execute("UPDATE attempts SET state = 'running' WHERE id = ?", (row["id"],))
        stdout = attempts.private_directory(self.repo, row["id"]) / "stdout.jsonl"
        stdout.write_text("".join(line + "\n" for line in lines))
        with closing(attempts.connect()) as db:
            supervisor.StreamQuota(self.repo, db, attempts.item(db, row["id"])).poll(**kwargs)
            return attempts.item(db, row["id"])

    def test_unknown_reading_is_admitted_provisionally_and_first_event_can_pass(self):
        result, row = self.provisional()
        self.assertTrue(json.loads(row["profile"])["quota_provisional"])
        after = self.watch(row, [event(0.1, 0.2)])
        self.assertEqual(after["cancel_requested"], 0)
        windows = {w["window"]: w for w in quota.status("pilot", 1800)["windows"]}
        self.assertEqual(windows["five_hour"]["used_percentage"], 10)

    def test_stale_reading_is_admitted_provisionally(self):
        self.claim_job(provider="claude")
        quota.capture({"rate_limits": {"five_hour": {"used_percentage": 10, "resets_at": self.now + 9000},
                                       "seven_day": {"used_percentage": 10, "resets_at": self.now + 9000}}},
                      "pilot", now=self.now - 5000)
        result = self.send()
        with closing(attempts.connect()) as db:
            self.assertTrue(json.loads(attempts.item(db, result["id"])["profile"])["quota_provisional"])

    def refused(self, line, pattern):
        result, row = self.provisional()
        after = self.watch(row, [line])
        self.assertEqual(after["cancel_requested"], 1)
        self.assertRegex(json.loads(after["profile"])["quota_refusal"], pattern)
        self.assertRegex(attempts.summary(after)["quota_refusal"], pattern)
        with closing(attempts.connect()) as db:
            # The supervisor's cancel path finishes the attempt.
            attempts.finish(db, row["id"], "cancelled", -15)
        collected = attempts.collect(self.repo, "A")
        self.assertEqual(collected["state"], "quota_refused")
        self.assertEqual(self.inspect()["state"], "claimed")

    def test_hard_threshold_refuses_and_leaves_attempt_limit_unconsumed(self):
        self.refused(event(0.97, 0.1), r"five_hour 97% used.*hard threshold")
        # The test clock runs ahead of the real clock that stamped the reading, so drop it.
        with closing(quota.connect(quota.quota_db())) as db, db:
            db.execute("DELETE FROM claude_windows")
        self.assertEqual(self.send()["state"], "queued")

    def test_manager_reserve_ceiling_refuses(self):
        self.refused(event(0.1, 0.9), r"seven_day 90% used.*85% hard threshold or manager reserve")

    def test_soft_threshold_refuses_without_override(self):
        (quota.quota_db().parent / "policy.json").write_text(
            '{"soft_used_percentage": 50, "claude_manager_reserve_percentage": 0}')
        self.refused(event(0.6, 0.1), r"five_hour 60% used.*50% soft threshold")

    def test_status_other_than_allowed_refuses(self):
        self.refused(event(0.1, 0.1, status="rejected"), r"event status rejected")

    def test_drained_event_does_not_stop_the_attempt(self):
        result, row = self.provisional()
        self.assertEqual(self.watch(row, [event(0.99, 0.99)], enforce=False)["cancel_requested"], 0)

    def test_fresh_reading_over_soft_is_still_refused(self):
        self.claim_job(provider="claude")
        quota.capture({"rate_limits": {"five_hour": {"used_percentage": 90, "resets_at": self.now + 600},
                                       "seven_day": {"used_percentage": 10, "resets_at": self.now + 600}}},
                      "pilot", now=self.now)
        with self.assertRaises(attempts.QuotaRefusal):
            self.send()

    def run_supervisor(self, provider):
        self.claim_job(provider=provider)
        if provider == "codex":
            self.reading(("primary", 10, self.now + 60))
        result = self.send()
        stdout = attempts.private_directory(self.repo, result["id"]) / "stdout.jsonl"
        stdout.write_text(event(0.3, 0.4) + "\n" + event(0.35, None))
        finished = Mock(poll=Mock(return_value=0), returncode=0)
        with patch.object(supervisor.processes, "worker", return_value=finished), \
                patch.object(supervisor, "refresh_workspace"):
            supervisor.supervise(self.repo, result["id"])
        account = "pilot" if provider == "claude" else "default"
        return {w["window"]: w for w in quota.status(account, 1800)["windows"]}

    def test_claude_stream_is_captured_by_the_supervisor_at_exit(self):
        windows = self.run_supervisor("claude")
        self.assertEqual((windows["five_hour"]["used_percentage"], windows["seven_day"]["used_percentage"]),
                         (35, 40))

    def test_codex_attempts_never_write_claude_quota(self):
        windows = self.run_supervisor("codex")
        self.assertEqual({w["status"] for w in windows.values()}, {"unknown"})


# The inherited queue tests already run in their own module.
for _name in [name for name in vars(test_dispatch_queue.DispatchQueueTests) if name.startswith("test_")]:
    setattr(ProvisionalAdmissionTests, _name, None)

if __name__ == "__main__":
    unittest.main()

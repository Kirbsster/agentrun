import json
import os
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from agentrun import adapters, attempts, handoffs, project, verify


JOB_C_REPLY = (
    "I've updated MANAGER.md and started the unit test suite. Waiting for the test run to finish.\n"
    "COMMITS|PR: 5f88109\n"
    "STATUS: done\n"
    "TESTS: unittest 28 passed 1 skipped\n"
    "UNSURE: none"
)


class ReplyContractTests(unittest.TestCase):
    def test_narrative_before_four_fields_job_c_reply_parses(self):
        parsed = adapters.reply_fields(JOB_C_REPLY)
        self.assertEqual(parsed, {
            "COMMITS|PR": "5f88109",
            "STATUS": "done",
            "TESTS": "unittest 28 passed 1 skipped",
            "UNSURE": "none",
        })

    def test_trailing_prose_after_fields_parses(self):
        reply = (
            "COMMITS|PR: abc1234\n"
            "STATUS: done\n"
            "TESTS: none\n"
            "UNSURE: none\n"
            "\n"
            "All requested edits are committed and verified.\n"
        )
        parsed = adapters.reply_fields(reply)
        self.assertEqual(parsed["COMMITS|PR"], "abc1234")
        self.assertEqual(parsed["UNSURE"], "none")

    def test_markdown_decorated_fields_parse(self):
        reply = (
            "* __COMMITS|PR:__ 5f88109\n"
            "- **STATUS:** done\n"
            "`TESTS: none`\n"
            "+ **UNSURE**: none\n"
        )
        parsed = adapters.reply_fields(reply)
        self.assertEqual(parsed, {
            "COMMITS|PR": "5f88109",
            "STATUS": "done",
            "TESTS": "none",
            "UNSURE": "none",
        })

    def test_whole_line_markdown_and_lowercase_keys_parse(self):
        reply = (
            "**commits|pr: 5f88109**\n"
            "__status: done__\n"
            "tests: unittest 5 passed\n"
            "`unsure`: none\n"
        )
        parsed = adapters.reply_fields(reply)
        self.assertEqual(parsed, {
            "COMMITS|PR": "5f88109",
            "STATUS": "done",
            "TESTS": "unittest 5 passed",
            "UNSURE": "none",
        })

    def test_repeated_field_uses_last_value(self):
        reply = (
            "COMMITS|PR: none\n"
            "STATUS: blocked\n"
            "TESTS: none\n"
            "UNSURE: waiting on tests\n"
            "COMMITS|PR: 5f88109\n"
            "STATUS: done\n"
            "UNSURE: none\n"
        )
        parsed = adapters.reply_fields(reply)
        self.assertEqual(parsed["COMMITS|PR"], "5f88109")
        self.assertEqual(parsed["STATUS"], "done")
        self.assertEqual(parsed["UNSURE"], "none")

    def test_missing_field_fails_with_four_contract_lines_and_field_name(self):
        reply = "COMMITS|PR: 5f88109\nSTATUS: done\nUNSURE: none\n"
        with self.assertRaises(ValueError) as ctx:
            adapters.reply_fields(reply)
        message = str(ctx.exception)
        self.assertIn("four contract lines", message)
        self.assertIn("TESTS", message)

    def test_empty_response_and_invalid_values_fail(self):
        for empty in ("", "   \n  ", None):
            with self.assertRaises(ValueError) as ctx:
                adapters.reply_fields(empty)
            self.assertIn("four contract lines", str(ctx.exception))

        empty_value = "COMMITS|PR: 5f88109\nSTATUS: \nTESTS: none\nUNSURE: none\n"
        with self.assertRaises(ValueError):
            adapters.reply_fields(empty_value)

        too_long = f"COMMITS|PR: 5f88109\nSTATUS: done\nTESTS: none\nUNSURE: {'x' * 2001}\n"
        with self.assertRaises(ValueError):
            adapters.reply_fields(too_long)

    def test_verify_worker_succeeded_statuses(self):
        successes = ["done", "complete", "completed", "success", "passed", "ok"]
        for status in ("Done.", "done - all checks pass", "**ok**", "**Done.**", "`completed`", "success: all green"):
            with self.subTest(status=status):
                self.assertTrue(verify.worker_succeeded(status, successes))
        for status in ("blocked", "failed: tests error", "not done", "", "doneness"):
            with self.subTest(status=status):
                self.assertFalse(verify.worker_succeeded(status, successes))

    def test_collect_tolerates_unparseable_tests_and_keeps_valid_counts(self):
        unparseable = (
            "COMMITS|PR: 5f88109\n"
            "STATUS: done\n"
            "TESTS: ran pytest and all green\n"
            "UNSURE: none"
        )
        valid = (
            "COMMITS|PR: 5f88109\n"
            "STATUS: done\n"
            "TESTS: unittest 28 passed 1 skipped\n"
            "UNSURE: none"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            event = {"event": "result", "result": {"status": "SUCCESS", "response": unparseable,
                                                   "conversation_id": "agy-session"}}
            (path / "stdout.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
            result = adapters.collect("agy", path)
            self.assertIsNotNone(result["reply"])
            self.assertEqual(result["reply"]["TESTS"], "ran pytest and all green")
            self.assertNotIn("reply_error", result)
            self.assertIsNone(result["test_counts"])
            self.assertIn("test_counts_error", result)
            self.assertTrue(result["test_counts_error"])

            event["result"]["response"] = valid
            (path / "stdout.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
            good = adapters.collect("agy", path)
            self.assertNotIn("reply_error", good)
            self.assertNotIn("test_counts_error", good)
            self.assertEqual(good["test_counts"], {"unittest": {"passed": 28, "failed": 0, "skipped": 1}})

    def test_collect_agy_stdout_jsonl_with_job_c_reply(self):
        events = [
            {"event": "init", "init": {"conversation_id": "agy-job-c", "model": "gemini-4-neon-medium"}},
            {"event": "result", "result": {"status": "SUCCESS", "response": JOB_C_REPLY,
                                           "usage": {"input_tokens": 10, "output_tokens": 5}}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "stdout.jsonl").write_text("\n".join(map(json.dumps, events)) + "\n", encoding="utf-8")
            result = adapters.collect("agy", path)
        self.assertIsNotNone(result["reply"])
        self.assertNotIn("reply_error", result)
        self.assertEqual(result["reply"]["COMMITS|PR"], "5f88109")
        self.assertEqual(result["reply"]["STATUS"], "done")
        self.assertEqual(result["test_counts"], {"unittest": {"passed": 28, "failed": 0, "skipped": 1}})
        self.assertIsNone(result["provider_error"])

    def test_reparse_recovers_saved_job_c_reply_and_handoff_tolerates_unparseable_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            old_xdg = os.environ.get("XDG_STATE_HOME")
            os.environ["XDG_STATE_HOME"] = str(root / "state")
            try:
                project.init(repo, "Demo")
                spec = {
                    "id": "C", "title": "Update docs", "type": "code", "goal": "Update MANAGER.md",
                    "milestone": "M1", "scope": "MANAGER.md", "may_touch": ["MANAGER.md"],
                    "leave_alone": [], "acceptance": ["Unit tests pass"],
                }
                with closing(project.open_state(repo)) as db:
                    project.save_job(db, spec)
                    project.route(db, "C", "agy", "gemini-4-neon-medium", "medium", "Test")
                    brief = project.brief(db, "C", show=True)
                    self.assertIn("End your reply with these four field lines:", brief["content"])
                    self.assertIn("done, complete, completed, success, passed, or ok", brief["content"])
                    with db:
                        db.execute("UPDATE jobs SET state = 'failed' WHERE id = 'C'")

                attempt_id = "attempt-job-c"
                log_dir = attempts.private_directory(repo, attempt_id)
                event = {"event": "result", "result": {"status": "SUCCESS", "response": JOB_C_REPLY,
                                                       "conversation_id": "agy-c"}}
                (log_dir / "stdout.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
                prior_result = {
                    "attempt": attempt_id, "job": "C", "state": "failed",
                    "reply": None, "reply_error": "Worker reply must contain four contract lines",
                    "provider_error": None,
                }
                now = time.time()
                with closing(attempts.connect()) as db, db:
                    db.execute("""
                        INSERT INTO attempts (id, repo, job, provider, account, route, profile, brief_version,
                                              state, created, deadline, reserve, exit_code, finished, result)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (attempt_id, str(repo.resolve()), "C", "agy", "agy",
                          json.dumps({"provider": "agy", "model": "gemini-4-neon-medium", "effort": "medium"}),
                          json.dumps({"mode": "dispatch"}), 1, "exited", now - 5, now + 60, 0, 0, now,
                          json.dumps(prior_result)))

                reparsed = attempts.collect(repo.resolve(), "C", reparse=True)
                self.assertEqual(reparsed["state"], "returned")
                self.assertEqual(reparsed["reply"]["COMMITS|PR"], "5f88109")
                self.assertEqual(reparsed["previous_collection"], prior_result)

                # Handoff finish also tolerates an unparseable TESTS value.
                handoff_id = "attempt-handoff"
                handoff_dir = attempts.private_directory(repo, handoff_id)
                receipt = root / "receipt.json"
                receipt.write_text(json.dumps({
                    "session_id": "claude-session-1",
                    "reply": "COMMITS|PR: none\nSTATUS: done\nTESTS: custom runner ok\nUNSURE: none",
                }), encoding="utf-8")
                with closing(attempts.connect()) as db, db:
                    db.execute("""
                        INSERT INTO attempts (id, repo, job, provider, account, route, profile, brief_version,
                                              state, created, deadline, reserve)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (handoff_id, str(repo.resolve()), "H", "claude", "manager",
                          json.dumps({"provider": "claude", "model": "haiku", "effort": "low"}),
                          json.dumps({"mode": "handoff", "handoff": {"kind": "interactive", "session": "claude-session-1"}}),
                          1, "external", now, now + 60, 0))
                summary = handoffs.finish(repo.resolve(), "H", receipt, stopped=False)
                self.assertEqual(summary["state"], "exited")
                collected = adapters.collect("claude", handoff_dir)
                self.assertEqual(collected["reply"]["TESTS"], "custom runner ok")
                self.assertIsNone(collected["test_counts"])
                self.assertIn("test_counts_error", collected)
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_STATE_HOME", None)
                else:
                    os.environ["XDG_STATE_HOME"] = old_xdg


if __name__ == "__main__":
    unittest.main()

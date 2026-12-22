"""agy attempts that exit without a reply: detection, one resume, reporting and override."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import test_escalation
from agentrun import adapters, attempts, project, workspace

FIXTURE = Path(__file__).parent / "fixtures" / "agy_background_no_reply.jsonl"
REASON = "agy exited without reply; backgrounded command"
REPLY = "COMMITS|PR: local\nSTATUS: done\nTESTS: unit 1 passed\nUNSURE: none\n"

FAKE_AGY = """
import json
import os
import pathlib
import signal
import subprocess
import sys

args = sys.argv[1:]
if args == ["--version"]:
    print("agy 1.0.0")
    sys.exit(0)
root = pathlib.Path(__file__).resolve().parent.parent
mode = (root / "mode").read_text()
resumed = args[args.index("--conversation") + 1] if "--conversation" in args else None
with (root / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps({"conversation": resumed, "prompt": args[args.index("-p") + 1]}) + "\\n")
print(json.dumps({"event": "init", "init": {"conversation_id": resumed or "agy-conversation"}}), flush=True)


def commit(path):
    target = pathlib.Path(path)
    target.parent.mkdir(exist_ok=True)
    with target.open("a") as stream:
        stream.write("value = 1\\n")
    subprocess.run(["git", "add", path], check=True)
    subprocess.run(["git", "commit", "-qm", "work"], check=True)


if mode == "killed":
    pathlib.Path("src").mkdir(exist_ok=True)
    pathlib.Path("src/a.py").write_text("value = 2\\n")
    os.kill(os.getpid(), signal.SIGKILL)
if not resumed:
    if mode == "recover":
        pathlib.Path("src").mkdir(exist_ok=True)
        pathlib.Path("src/a.py").write_text("value = 1\\n")
    elif mode != "nothing":
        commit("src/a.py")
        if mode == "violation":
            commit("other.py")
response = "The tests are running in the background."
if resumed and mode == "recover":
    subprocess.run(["git", "add", "src/a.py"], check=True)
    subprocess.run(["git", "commit", "-qm", "work"], check=True)
    response = "COMMITS|PR: local\\nSTATUS: done\\nTESTS: unit 1 passed\\nUNSURE: none\\n"
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": response}}), flush=True)
"""


class DetectionTests(unittest.TestCase):
    def collect(self, *events):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "stdout.jsonl").write_text("\n".join(map(json.dumps, events)) + "\n")
            return adapters.collect("agy", tmp)

    def test_backgrounded_stream_without_reply_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(FIXTURE, Path(tmp) / "stdout.jsonl")
            result = adapters.collect("agy", tmp)
        self.assertTrue(result["agy_incomplete"])
        self.assertEqual(result["failure_reason"], REASON)
        self.assertEqual(result["session_id"], "agy-background-fixture")

    def test_unfinished_command_is_incomplete_even_with_a_reply(self):
        step = {"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE", "tool_name": "run_command"}}
        done = {"event": "result", "result": {"status": "SUCCESS", "response": REPLY}}
        self.assertTrue(self.collect(step, done)["agy_incomplete"])
        finished = {"event": "step_update", "step_update": step["step_update"] | {"state": "DONE"}}
        self.assertNotIn("agy_incomplete", self.collect(step, finished, done))

    def test_provider_errors_are_not_resumed_and_plain_no_reply_is_named(self):
        error = {"event": "result", "result": {"status": "ERROR", "error": "quota exceeded"}}
        self.assertNotIn("agy_incomplete", self.collect(error))
        silent = {"event": "result", "result": {"status": "SUCCESS", "response": ""}}
        self.assertEqual(self.collect(silent)["failure_reason"], "agy exited without reply")

    def test_later_result_without_reply_keeps_earlier_reply(self):
        first = {"event": "result", "result": {"status": "SUCCESS", "response": REPLY}}
        second = {"event": "result", "result": {"status": "SUCCESS", "response": "waiting"}}
        self.assertEqual(self.collect(first, second)["reply"]["STATUS"], "done")


class AgyResumeTests(unittest.TestCase):
    git = test_escalation.EscalationTests.git
    cli = test_escalation.EscalationTests.cli
    configure = test_escalation.EscalationTests.configure
    prepare_job = test_escalation.EscalationTests.prepare_job

    def setUp(self):
        test_escalation.EscalationTests.setUp(self)
        self.root = self.repo.parent
        fake = self.root / "bin" / "agy"
        fake.write_text(f"#!{sys.executable}\n" + FAKE_AGY)
        self.args = ("--repo", str(self.repo))

    def run_job(self, mode, job="A", **options):
        (self.root / "mode").write_text(mode)
        self.prepare_job(job, **options)
        self.cli("dispatch", *self.args, job, "--override-quota", "Fixture")
        return self.cli("wait", *self.args, job, "--timeout", "60")

    def calls(self):
        return [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]

    def job(self, job="A"):
        return self.cli("inspect", *self.args, job)

    def test_resume_once_in_same_conversation_recovers_uncommitted_work(self):
        finished = self.run_job("recover")
        self.assertEqual((finished["state"], finished["agy_resumed"]), ("exited", True))
        first, second = self.calls()
        self.assertEqual((first["conversation"], second["conversation"]), (None, "agy-conversation"))
        self.assertIn(attempts.AGY_FOREGROUND, first["prompt"])
        self.assertIn("commit completed in-scope work", second["prompt"])
        collected = self.cli("collect", *self.args, "A")
        self.assertEqual(collected["state"], "returned")
        self.assertNotIn("failure_reason", collected)
        self.assertEqual(len(self.cli("workers", *self.args)), 1)

    def test_failed_resume_is_bounded_reported_and_consumes_no_limit(self):
        self.run_job("silent", escalation_limit=1)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.job()["failure_reason"], REASON)  # before collection
        self.assertEqual(self.cli("collect", *self.args, "A")["failure_reason"], REASON)

        entry = self.job()
        self.assertEqual(entry["failure_reason"], REASON)
        self.assertEqual(entry["result"]["failure_reason"], REASON)
        self.assertEqual(self.cli("status", *self.args)["jobs"][0]["failure_reason"], REASON)
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.env["XDG_STATE_HOME"]}):
            data = workspace.state(self.repo.resolve(), {})
            page = workspace.render_job(workspace.job_page_data(self.repo.resolve(), "A"))
        self.assertEqual(data["jobs"][0]["failure_reason"], REASON)
        self.assertIn(REASON, workspace.render(data))
        self.assertIn(REASON, page)

        # The one configured escalation is still available and gets its own single resume.
        self.cli("escalate", *self.args, "A", "--reason", "No reply", "--override-quota", "Fixture")
        self.cli("wait", *self.args, "A", "--timeout", "60")
        self.assertEqual(len(self.calls()), 4)

    def test_override_accepts_committed_work_and_runs_tests(self):
        self.run_job("silent")
        self.cli("collect", *self.args, "A")
        self.assertIn("valid worker reply", self.cli("verify", *self.args, "A", code=1)["error"])
        report = self.cli("verify", *self.args, "A", "--override-worker-status", "work is committed")
        self.assertEqual((report["status"], report["worker_status_overridden"]), ("pass", True))
        self.assertNotIn("failure_reason", self.job())

    def test_outside_may_touch_is_reported_not_blocking(self):
        self.run_job("violation")
        self.cli("collect", *self.args, "A")
        report = self.cli("verify", *self.args, "A", "--override-worker-status", "reason")
        self.assertEqual(report["scope_violations"], [])
        self.assertEqual(report["scope_notes"], ["other.py"])
        again = self.cli("verify", *self.args, "A", "--override-worker-status", "reason")
        self.assertTrue(again["reused"])
        self.assertEqual(again["head"], report["head"])

    def test_killed_worker_keeps_its_work_and_does_not_use_an_attempt(self):
        self.run_job("killed")
        result = self.cli("collect", *self.args, "A")
        self.assertTrue(result["resource_stop"])
        self.assertTrue(result["salvaged_commit"])
        with closing(project.open_state(self.repo)) as db:
            worktree = Path(json.loads(db.execute("SELECT details FROM job_claims").fetchone()[0])["worktree"])
        self.assertEqual(self.git("show", "HEAD:src/a.py", cwd=worktree), "value = 2")
        self.assertIn("salvage", self.git("log", "-1", "--format=%s", cwd=worktree))
        # attempt_limit is 1, but the killed attempt does not count, and the route may change.
        self.cli("route", *self.args, "A", "--provider", "agy", "--model", "gemini-4-neon-medium",
                 "--effort", "medium", "--reason", "Try a higher tier after the kill")
        (self.root / "mode").write_text("recover")
        self.cli("retry", *self.args, "A", "--reason", "Worker was killed", "--override-quota", "Fixture")
        self.cli("wait", *self.args, "A", "--timeout", "60")

    def test_claimed_job_spec_can_be_amended_between_attempts(self):
        self.run_job("silent")
        self.cli("collect", *self.args, "A")
        spec_path = self.repo.parent / "A.json"
        spec = json.loads(spec_path.read_text())
        spec["goal"] = "Amended goal with the missing detail"
        spec["may_touch"] = ["src/a.py", "tests/fixtures/a/*"]
        spec_path.write_text(json.dumps(spec))
        result = self.cli("plan", *self.args, "edit", str(spec_path))
        self.assertTrue(result["amended"])
        self.assertIn(result["state"], ("returned", "failed"))
        brief = self.cli("inspect", *self.args, "A")
        self.assertIn("Amended goal", json.dumps(brief))
        spec["depends_on"] = ["Z"]
        spec_path.write_text(json.dumps(spec))
        self.cli("plan", *self.args, "edit", str(spec_path), code=1)

    def test_route_refuses_a_model_effort_pair_the_provider_rejects(self):
        self.prepare_job("A")
        self.cli("route", *self.args, "A", "--provider", "agy", "--model", "gemini-4-neon-medium",
                 "--effort", "low", "--reason", "Mismatch", code=1)

    def test_override_still_enforces_leave_alone(self):
        self.run_job("violation", leave_alone=["other.py"])
        self.cli("collect", *self.args, "A")
        report = self.cli("verify", *self.args, "A", "--override-worker-status", "reason", code=1)
        self.assertEqual(report["scope_violations"], ["other.py"])

    def test_override_still_enforces_tests_and_clean_worktree(self):
        config_path = self.repo / ".agentrun/config.json"
        config = json.loads(config_path.read_text())
        config["verification"] = {"profiles": {"standard": [{"id": "unit", "argv": ["false"]}]}}
        config_path.write_text(json.dumps(config))
        self.run_job("silent")
        self.cli("collect", *self.args, "A")
        args = ("verify", *self.args, "A", "--override-worker-status", "reason")
        report = self.cli(*args, code=1)
        self.assertEqual([suite["id"] for suite in report["tests"]], ["unit"])
        with closing(project.open_state(self.repo)) as db:
            worktree = json.loads(db.execute("SELECT details FROM job_claims").fetchone()[0])["worktree"]
        (Path(worktree) / "stray.txt").write_text("uncommitted")
        self.assertFalse(self.cli(*args, code=1)["clean"])

    def test_override_without_committed_work_is_refused(self):
        self.run_job("nothing")
        self.cli("collect", *self.args, "A")
        error = self.cli("verify", *self.args, "A", "--override-worker-status", "reason", code=1)["error"]
        self.assertIn("no committed work", error)
        self.assertEqual(self.job()["state"], "failed")

    def test_other_providers_briefs_are_unchanged(self):
        (self.root / "mode").write_text("silent")
        self.prepare_job("C", provider="codex", model="gpt-6.2-sol")
        attempt = self.cli("dispatch", *self.args, "C", "--override-quota", "Fixture")
        self.cli("wait", *self.args, "C", "--timeout", "60")
        directory = self.repo / ".agentrun/logs" / attempt["id"]
        with closing(project.open_state(self.repo)) as db:
            saved = db.execute("SELECT content FROM briefs WHERE job_id = 'C'").fetchone()[0]
        self.assertEqual((directory / "brief.md").read_text(), saved)


if __name__ == "__main__":
    unittest.main()

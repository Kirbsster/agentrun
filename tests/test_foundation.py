import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from agentrun import adapters, lifecycle, quota, verify
from agentrun.provider_quota import agy_windows, codex_windows


class CliTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        self.env = dict(os.environ, XDG_STATE_HOME=str(self.workspace / "state"))

    def run_cli(self, *args, data=None, code=0):
        result = subprocess.run(
            [sys.executable, "-m", "agentrun", *args],
            input=data,
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )
        self.assertEqual(result.returncode, code, result.stderr or result.stdout)
        return json.loads(result.stdout) if result.stdout else None

    def test_create_plan_route_and_brief(self):
        repo = self.workspace
        self.run_cli("init", "--repo", str(repo), "--project", "Demo", "--json")
        self.run_cli("init", "--repo", str(repo), "--json")
        spec = {
            "id": "A1", "title": "Fix parser", "type": "code", "goal": "Handle empty input",
            "milestone": "M1", "scope": "Parser", "may_touch": ["src/parser.py"],
            "leave_alone": ["CHANGELOG.md"], "acceptance": ["Parser tests pass"],
        }
        path = repo / "job.json"
        path.write_text(json.dumps(spec))
        self.run_cli("plan", "--repo", str(repo), "add", str(path), "--json")
        unrouted = self.run_cli("brief", "A1", "--repo", str(repo), "--show", "--json")
        self.assertEqual(unrouted["version"], 1)
        self.assertIn("Worker: chosen at dispatch", unrouted["content"])
        self.run_cli("route", "A1", "--repo", str(repo), "--provider", "claude", "--model", "haiku",
                     "--effort", "low", "--reason", "Bounded fix", "--json")
        result = self.run_cli("brief", "A1", "--repo", str(repo), "--show", "--json")
        self.assertEqual(result["version"], 2)
        self.assertIn("Update every call site", result["content"])
        self.assertIn("CHANGELOG.md", result["content"])
        self.assertEqual(self.run_cli("brief", "A1", "--repo", str(repo), "--json")["version"], 2)

        second = repo / "second.json"
        second.write_text(json.dumps(dict(spec, id="A2", depends_on=["A1"])))
        self.run_cli("plan", "--repo", str(repo), "add", str(second), "--json")
        path.write_text(json.dumps(dict(spec, depends_on=["A2"])))
        rejected = self.run_cli("plan", "--repo", str(repo), "edit", str(path), "--json", code=1)
        self.assertIn("cycle", rejected["error"])
        status = self.run_cli("status", "--repo", str(repo), "--json")
        self.assertEqual(status["project"], "Demo")
        self.assertEqual([job["state"] for job in status["jobs"]], ["briefed", "planned"])

    def test_statusline_quota_cross_project_and_data_minimization(self):
        now = int(time.time())
        capture = ("quota", "--account", "manager", "--capture-claude-statusline")
        report = ("quota", "--account", "manager", "--json")
        self.assertEqual(self.run_cli(*report)["windows"][0]["status"], "unknown")
        frame = {
            "session_id": "synthetic-private-session",
            "transcript_path": "synthetic-private-path",
            "rate_limits": {
                "five_hour": {"used_percentage": 20.5, "resets_at": now + 300},
                "seven_day": {"used_percentage": True, "resets_at": now + 500},
                "spend_limit": {"used_percentage": 50, "resets_at": now + 500},
            },
        }
        self.assertEqual(self.run_cli(*capture, "--json", data=json.dumps(frame)), {"updated": 1})
        self.assertEqual(self.run_cli(*capture, "--json", data=json.dumps(frame)), {"updated": 0})
        frame["rate_limits"]["five_hour"]["used_percentage"] = 5
        self.assertEqual(self.run_cli(*capture, "--json", data=json.dumps(frame)), {"updated": 0})
        windows = self.run_cli(*report)["windows"]
        self.assertEqual(windows[0]["remaining_percentage"], 79.5)
        self.assertEqual(windows[1]["status"], "unknown")
        db = self.workspace / "state" / "agentrun" / "quota.sqlite3"
        self.assertEqual(db.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b"synthetic-private", db.read_bytes())

        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE claude_windows SET first_seen_at = ?", (now - 60,))
        self.assertEqual(self.run_cli(*report, "--max-age", "30")["windows"][0]["status"], "stale")
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE claude_windows SET resets_at = ?", (now - 1,))
        self.assertEqual(self.run_cli(*report)["windows"][0]["status"], "expired")

    def test_quota_lists_configured_worker_accounts(self):
        self.run_cli("init", "--repo", str(self.workspace), "--json")
        (self.workspace / ".agentrun/config.json").write_text(json.dumps({"workers": {
            "claude": {"account": "pilot"},
            "codex": {"account": "chat"},
            "agy": {"account": "gemini"},
        }}))
        results = self.run_cli("quota", "--repo", str(self.workspace), "--json")
        self.assertEqual([(row["provider"], row["account"]) for row in results],
                         [("claude", "pilot"), ("codex", "chat"), ("agy", "gemini")])
        self.assertEqual(self.run_cli("quota", "--repo", str(self.workspace), "--provider", "claude",
                                      "--json")["account"], "pilot")
        self.assertEqual(self.run_cli("quota", "--repo", str(self.workspace), "--provider", "claude",
                                      "--account", "default", "--json")["account"], "default")

    def test_feedback_tracks_a_published_anchor_without_rendering_comment_text(self):
        repo = self.workspace
        self.run_cli("init", "--repo", str(repo), "--json")
        path = repo / "plan.json"
        path.write_text(json.dumps({"id": "A1", "title": "Job", "type": "review", "goal": "Review", "milestone": "M1",
                                    "scope": "Fixture", "acceptance": ["Checked"]}))
        self.run_cli("plan", "--repo", str(repo), "add", str(path), "--json")
        workspace = ("workspace", "--repo", str(repo))
        published = self.run_cli(*workspace, "publish", "--json")
        self.run_cli(*workspace, "publish", "--record-slug", "artifact-fixture", "--record-version", "v1",
                     "--record-hash", published["sha256"], "--private-confirmed", "--json")
        content = {"artifact_slug": "artifact-fixture", "artifact_version": "v1", "comments": [
            {"thread_id": "thread", "comment_id": "comment", "anchor": "job-A1", "body": "private fixture comment"}
        ]}
        export = repo / "export.json"
        export.write_text(json.dumps(content))
        feedback = ("feedback", "--repo", str(repo))
        self.assertEqual(self.run_cli(*feedback, "import", str(export), "--json")["imported"], 1)
        self.assertEqual(self.run_cli(*feedback, "import", str(export), "--json")["duplicates"], 1)
        row = self.run_cli(*feedback, "list", "--json")[0]
        self.assertEqual(row["anchor"], "job-A1")
        page = self.run_cli(*workspace, "build", "--json")
        self.assertNotIn("private fixture comment", Path(page["file"]).read_text())
        self.run_cli(*feedback, "resolve", row["id"], "--note", "Addressed locally", "--json")
        self.assertEqual(self.run_cli(*feedback, "list", "--json"), [])


class ClaudeQuotaTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "quota.sqlite3"

    def test_advancing_frame_confirms_an_unchanged_window_but_replay_does_not(self):
        frame = {"rate_limits": {
            "five_hour": {"used_percentage": 10, "resets_at": 15000},
            "seven_day": {"used_percentage": 14, "resets_at": 50000},
        }}
        quota.capture(frame, "pilot", now=10000, path=self.path)
        frame["rate_limits"]["five_hour"]["used_percentage"] = 11
        quota.capture(frame, "pilot", now=13000, path=self.path)
        weekly = quota.status("pilot", 1800, now=13016, path=self.path)["windows"][1]
        self.assertEqual((weekly["status"], weekly["age_seconds"], weekly["first_seen_at"]),
                         ("observed", 16, 10000))
        self.assertEqual(quota.capture(frame, "pilot", now=14000, path=self.path), 0)
        windows = quota.status("pilot", 1800, now=14801, path=self.path)["windows"]
        self.assertEqual([(row["status"], row["age_seconds"]) for row in windows],
                         [("stale", 1801), ("stale", 1801)])

    def weekly_after(self, *frames, live=False):
        for now, five, seven in frames:
            quota.capture({"rate_limits": {
                "five_hour": {"used_percentage": five[0], "resets_at": five[1]},
                "seven_day": {"used_percentage": seven, "resets_at": 90000},
            }}, "pilot", now=now, path=self.path, live=live)
        weekly = quota.status("pilot", 1800, now=now, path=self.path)["windows"][1]
        return weekly["used_percentage"], weekly["status"]

    def test_early_reset_lowers_the_weekly_reading_and_old_frames_cannot_restore_it(self):
        old = (10000, (18, 15000), 70)
        new = (30000, (4, 40000), 12)
        self.assertEqual(self.weekly_after(old, new), (12, "observed"))
        # Idle sessions replay frames from the old window, and from earlier in this one.
        self.assertEqual(self.weekly_after((30100, (18, 15000), 70), (30200, (3, 40000), 70)), (12, "observed"))
        self.assertEqual(self.weekly_after((30300, (4, 40000), 13)), (13, "observed"))

    def test_lower_weekly_reading_needs_a_newer_five_hour_window(self):
        self.assertEqual(self.weekly_after((10000, (18, 15000), 70), (10100, (18, 15000), 12)), (70, "observed"))
        self.assertEqual(self.weekly_after((10200, (19, 15000), 12)), (12, "observed"))

    def test_live_frame_lowers_the_weekly_reading_at_once(self):
        self.weekly_after((10000, (18, 15000), 70))
        self.assertEqual(self.weekly_after((10100, (2, 15000), 12), live=True), (12, "observed"))

    def test_legacy_database_migrates_and_preserves_observations(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE claude_windows (
                    account TEXT NOT NULL, window TEXT NOT NULL, used_percentage REAL NOT NULL,
                    resets_at INTEGER NOT NULL, first_seen_at INTEGER NOT NULL,
                    PRIMARY KEY (account, window)
                )
            """)
            db.execute("INSERT INTO claude_windows VALUES ('pilot', 'seven_day', 14, 50000, 10000)")
        weekly = quota.status("pilot", 1800, now=10030, path=self.path)["windows"][1]
        self.assertEqual((weekly["used_percentage"], weekly["status"], weekly["age_seconds"]),
                         (14, "observed", 30))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute("SELECT confirmed_at FROM claude_windows").fetchone()[0])


class ProviderQuotaTests(unittest.TestCase):
    def test_antigravity_native_model_uses_its_own_quota_family(self):
        gemini = {"pool": "gemini-weekly", "status": "observed", "used_percentage": 0}
        partner = {"pool": "3p-weekly", "status": "observed", "used_percentage": 100}
        windows = [gemini, partner]
        with patch("agentrun.provider_quota.status", return_value={"windows": windows}):
            from agentrun.attempts import headroom
            policy = {"quota_max_age_seconds": 1800}
            self.assertEqual(headroom("agy", "test", policy, "gemini-4-neon-low"), (0, True))
            self.assertEqual(headroom("agy", "test", policy, "claude-sonnet-5-5-low"), (100, True))
            self.assertEqual(headroom("agy", "test", policy, "gemini-pro-orchestrator"), (100, True))

    def test_codex_prefers_per_pool_windows(self):
        response = {
            "accountId": "not retained",
            "rateLimits": {"primary": {"usedPercent": 99}},
            "rateLimitsByLimitId": {
                "codex": {"primary": {"usedPercent": 30, "windowDurationMins": 300, "resetsAt": 1796500000}},
                "other": {"secondary": {"usedPercent": False}},
            },
        }
        self.assertEqual(codex_windows(response), [{
            "pool": "codex", "window": "primary", "used_percentage": 30,
            "remaining_percentage": 70, "window_minutes": 300, "resets_at": 1796500000,
        }])

    def test_antigravity_distinguishes_disabled_and_missing_reset(self):
        result = agy_windows({
            "status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [
                {"id": "pool-1", "window": "weekly", "remaining_fraction": 0.75,
                 "reset_time": "2026-12-06T00:00:00Z"},
                {"id": "pool-2", "window": "5h", "disabled": True, "remaining_fraction": 0},
                {"id": "pool-3", "window": "5h", "remaining_fraction": 0.5},
            ]}]}},
        })
        self.assertEqual(result[0]["remaining_percentage"], 75)
        self.assertEqual(result[0]["resets_at"], 1796515200)
        self.assertEqual(result[1], {"pool": "pool-2", "window": "5h", "disabled": True})
        self.assertIsNone(result[2]["resets_at"])


class WorkerContractTests(unittest.TestCase):
    def test_antigravity_report_grants_read_only_access_to_snapshot(self):
        source = Path("/tmp/agentrun-snapshot")
        destination = Path("/tmp/agentrun-artifact")
        command = adapters.command({"provider": "agy", "model": "gemini-4-neon-low", "effort": "low"},
                                   destination, destination, "fixture", "review", {}, source_root=source)
        self.assertIn("--sandbox", command)
        permissions = json.loads(command[command.index("--settings") + 1])["permissions"]
        self.assertEqual(permissions["allow"], ["read_file(/tmp/agentrun-snapshot)"])
        self.assertIn("write_file(/tmp/agentrun-snapshot)", permissions["deny"])
        self.assertIn("command(*)", permissions["deny"])

    def test_antigravity_code_runs_full_auto_with_terminal_sandbox_enabled(self):
        route = {"provider": "agy", "model": "gemini-4-neon-low", "effort": "low"}
        worktree = Path("/tmp/agentrun-code")
        rules = ["command(git add -- pilot.py)", "command(git commit -m pilot-commit)"]
        command = adapters.command(route, worktree, worktree, "fixture", "code", {"allowed_tools": rules})
        self.assertIn("--sandbox", command)
        self.assertIn("--dangerously-skip-permissions", command)
        self.assertEqual(json.loads(command[command.index("--settings") + 1]), {"permissions": {"allow": rules}})
        self.assertNotIn("--settings", adapters.command(route, worktree, worktree, "fixture", "code", {}))
        with self.assertRaises(ValueError):
            adapters.command(route, worktree, worktree, "fixture", "code", {"allowed_tools": ["unsandboxed(*)"]})

    def test_antigravity_collect_classifies_permission_denials_with_the_command(self):
        command = "python3 -c \"print('test')\""
        denied = {"event": "step_update", "step_update": {"state": "ERROR", "tool_name": "run_command",
                   "tool_info": {"parameters": {"CommandLine": command}, "error": {
                       "type": "TOOL_ERROR", "message": "permission check failed: user denied permission"}}}}
        runtime_error = {"event": "step_update", "step_update": {"state": "ERROR", "tool_name": "run_command",
                          "tool_info": {"parameters": {"CommandLine": "python3 missing.py"}, "error": {
                              "type": "TOOL_ERROR", "message": "Process exited with status 2"}}}}
        terminal = {"event": "result", "result": {"status": "SUCCESS", "response": "",
                    "denied_actions": [{"action": "command", "display_name": "Bash"}],
                    "conversation_id": "test-session"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            stream = path / "stdout.jsonl"
            stream.write_text("\n".join(map(json.dumps, (runtime_error, denied, denied, terminal))))
            result = adapters.collect("agy", path)
            terminal["result"]["response"] = "COMMITS|PR: abc123\nSTATUS: done\nTESTS: none\nUNSURE: none"
            stream.write_text("\n".join(map(json.dumps, (denied, terminal))))
            recovered = adapters.collect("agy", path)
        self.assertEqual(result["provider_error"], "permission_or_auth")
        self.assertEqual(result["permission_denials"], ["Bash"])
        self.assertEqual(result["denied_commands"], [command])
        self.assertIn("four contract lines", result["reply_error"])
        self.assertIsNone(recovered["provider_error"])
        self.assertEqual(recovered["denied_commands"], [command])

    def test_ready_waits_for_github_to_report_the_verified_head(self):
        initial = {"state": "OPEN", "headRefOid": "old"}
        propagated = {"state": "OPEN", "headRefOid": "new"}
        with patch.object(lifecycle, "pr_view", side_effect=[initial, propagated]) as read:
            with patch.object(lifecycle.time, "sleep"):
                self.assertEqual(lifecycle.confirmed_pr_head(Path("/repo"), {}, "new"), propagated)
        self.assertEqual(read.call_count, 2)

    def test_claude_code_rules_preserve_exact_git_commands(self):
        worktree = Path("/tmp/agentrun-code")
        rules = ["Edit(./pilot.py)", "Bash(git add -- pilot.py)", "Bash(git commit -m pilot-commit)"]
        command = adapters.command({"provider": "claude", "model": "haiku", "effort": "low"},
                                   worktree, worktree, "fixture", "code", {"allowed_tools": rules, "commit_trailer": ""})
        settings = json.loads(command[command.index("--settings") + 1])
        self.assertEqual(settings["permissions"]["allow"], rules)
        self.assertEqual(settings["attribution"]["commit"], "")

    def test_claude_report_profile_opens_snapshot_for_reads_and_limits_writes(self):
        source = Path("/tmp/agentrun-source[1]")
        destination = Path("/tmp/agentrun-artifact")
        command = adapters.command({"provider": "claude", "model": "haiku", "effort": "low"},
                                   destination, destination, "fixture", "review", {}, source_root=source)
        self.assertEqual(command[command.index("--add-dir") + 1], str(source))
        self.assertEqual(command[command.index("--tools") + 1], "Read,Glob,Grep,Write")
        permissions = json.loads(command[command.index("--settings") + 1])["permissions"]
        self.assertEqual(permissions["allow"], ["Edit(./report.md)"])
        self.assertTrue(permissions["blockReadsOutsideWorkingDirectories"])
        self.assertIn(r"Edit(//tmp/agentrun-source\[1\]/**)", permissions["deny"])

    def test_claude_tool_denial_survives_a_successful_process_exit(self):
        event = {"type": "result", "is_error": False, "session_id": "test-session",
                 "result": "COMMITS|PR: none\nSTATUS: blocked (could not read)\nTESTS: none\nUNSURE: permissions",
                 "permission_denials": [{"tool_name": "Read", "tool_input": {"file_path": "private"}},
                                        {"tool_name": "Glob"}, {"tool_name": "Read"}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "stdout.jsonl").write_text(json.dumps(event) + "\n")
            result = adapters.collect("claude", path)
        self.assertEqual(result["permission_denials"], ["Glob", "Read"])
        self.assertEqual(result["provider_error"], "permission_or_auth")
        self.assertNotIn("private", json.dumps(result))

    def test_claude_and_antigravity_usage_is_taken_from_terminal_events(self):
        reply = "COMMITS|PR: none\nSTATUS: done\nTESTS: review 1 passed\nUNSURE: none"
        fixtures = {
            "claude": [
                {"type": "system", "subtype": "init", "session_id": "claude-one", "model": "resolved"},
                {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
                {"type": "result", "result": reply, "is_error": False, "usage": {"input_tokens": 3}},
            ],
            "agy": [
                {"event": "init", "init": {"conversation_id": "agy-one", "model": "resolved"}},
                {"event": "step_update", "step_update": {"usage": {"input_tokens": 2}}},
                {"event": "result", "result": {"status": "SUCCESS", "response": reply, "usage": {"input_tokens": 3}}},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            for provider, events in fixtures.items():
                with self.subTest(provider=provider):
                    (path / "stdout.jsonl").write_text("\n".join(map(json.dumps, events)))
                    result = adapters.collect(provider, path)
                    self.assertEqual(result["session_id"], f"{provider}-one")
                    self.assertEqual(result["usage"], {"input_tokens": 3})
                    self.assertEqual(result["reply"]["STATUS"], "done")
                    self.assertIsNone(result["provider_error"])
        self.assertEqual(adapters.reply_fields(reply + "\nan unrelated fifth line")["STATUS"], "done")

    def test_a_failure_that_passes_on_clean_reruns_is_a_flake(self):
        command = {"id": "suite", "argv": ["test"], "rerun_argv": ["isolated"]}
        outcomes = [{"status": "fail"}, {"status": "pass"}, {"status": "pass"}]
        for flaky, expected in ((["suite"], "flake"), ([], "flake")):
            with patch.object(verify, "test_once", side_effect=outcomes) as run:
                result = verify.test_suite(Path("/repo"), "head", "main", command, {"known_flaky": flaky}, Path("/logs"))
                self.assertEqual(result["status"], expected)
                self.assertEqual(run.call_args_list[1].args[3], ["isolated"])

    def test_no_worker_tests_permits_a_parenthetical_note(self):
        self.assertEqual(adapters.test_counts("none (the runner executes the independent tests)"), {})
        self.assertEqual(adapters.test_counts("None"), {})
        with self.assertRaises(ValueError):
            adapters.test_counts("none; unit tests failed")


if __name__ == "__main__":
    unittest.main()

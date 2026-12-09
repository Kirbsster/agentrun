import contextlib
import http.client
import io
import json
import os
import re
import selectors
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agentrun import attempts, cli, project, quota, verify, workspace


AGY_USAGE = {
    "input_tokens": 64158, "output_tokens": 10834, "thinking_tokens": 7341,
    "cache_read_tokens": 492713, "total_tokens": 74992,
}
CODEX_USAGE = {
    "input_tokens": 1100433, "cached_input_tokens": 1049472, "cache_write_input_tokens": 0,
    "output_tokens": 17505, "reasoning_output_tokens": 6123,
}


class WorkspaceServerCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.state_home = self.tmp / "state"
        self.state_home.mkdir()
        env_patch = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state_home)})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        project.init(self.repo, "Demo")

    def _start_server(self, *, stack=None):
        servers = []
        ready = threading.Event()
        errors = []
        original_server = workspace.ThreadingHTTPServer

        class CapturingServer(original_server):
            def serve_forever(self, poll_interval=0.05):
                servers.append(self)
                ready.set()
                return super().serve_forever(poll_interval=poll_interval)

        def run():
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    with patch.object(workspace, "ThreadingHTTPServer", CapturingServer):
                        workspace.serve(self.repo, 0)
            except BaseException as exc:
                errors.append(exc)
                ready.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(ready.wait(timeout=5), "workspace.serve did not start")
        if errors:
            raise errors[0]
        server = servers[0]

        def stop():
            server.shutdown()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive(), "workspace.serve thread did not stop cleanly")

        if stack is None:
            self.addCleanup(stop)
        else:
            stack.callback(stop)
        return server.server_port

    def _get(self, port, path="/", host=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            headers = {"Host": host} if host is not None else {}
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            body = response.read().decode("utf-8", errors="replace")
            return response.status, body
        finally:
            conn.close()

    def _update_config(self, workspace_settings, *, workers=None):
        config_path = self.repo / ".agentrun/config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["workspace"] = workspace_settings
        if workers is not None:
            config["workers"] = workers
        config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


class WorkspaceTests(WorkspaceServerCase):
    def test_serve_refreshes_configured_worker_accounts_until_shutdown(self):
        self._update_config({"quota_refresh_seconds": 30}, workers={
            "codex": {"account": "codex-team"},
            "agy": {"account": "agy-team"},
            "claude": {"account": "claude-team"},
        })
        calls = []
        repeated = threading.Event()

        def refresh(provider, account, stopped):
            calls.append((provider, account, threading.current_thread()))
            if len(calls) == 4:
                repeated.set()

        with patch.object(workspace, "quota_refresh_interval", return_value=0.02), \
                patch.object(workspace, "refresh_worker_quota", side_effect=refresh):
            with contextlib.ExitStack() as stack:
                self._start_server(stack=stack)
                self.assertTrue(repeated.wait(5))
        self.assertEqual([(provider, account) for provider, account, _ in calls[:4]],
                         [("codex", "codex-team"), ("agy", "agy-team")] * 2)
        refresher = calls[0][2]
        self.assertTrue(refresher.daemon)
        self.assertFalse(refresher.is_alive())
        self.assertTrue(all(thread is refresher for _, _, thread in calls))

    def test_serve_validates_quota_refresh_interval_and_accepts_disabled(self):
        for invalid in (-1, 1, 29, True, 30.0, "60", None):
            with self.subTest(interval=invalid):
                self._update_config({"quota_refresh_seconds": invalid})
                with self.assertRaisesRegex(ValueError, r"workspace\.quota_refresh_seconds"):
                    workspace.serve(self.repo, 0)
        self.assertEqual(workspace.quota_refresh_interval({}), 60)
        self.assertEqual(workspace.quota_refresh_interval({"quota_refresh_seconds": 30}), 30)
        self._update_config({"quota_refresh_seconds": 0}, workers={"codex": {"account": "team"}})
        with patch.object(workspace, "refresh_workspace_quota") as refresh:
            with contextlib.ExitStack() as stack:
                port = self._start_server(stack=stack)
                self.assertEqual(self._get(port)[0], 200)
            refresh.assert_not_called()

    def test_hanging_quota_command_times_out_off_the_request_path(self):
        self._update_config({"quota_refresh_seconds": 30}, workers={"agy": {"account": "team"}})
        cli_path = self.tmp / "agy"
        marker = self.tmp / "running"
        cli_path.write_text('#!/bin/sh\ntouch "$QUOTA_TEST_MARKER"\nexec sleep 60\n')
        cli_path.chmod(0o700)
        with patch.dict(os.environ, {"PATH": f"{self.tmp}:{os.environ['PATH']}",
                                     "QUOTA_TEST_MARKER": str(marker)}), \
                patch.object(workspace, "QUOTA_REFRESH_TIMEOUT", 2), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            with contextlib.ExitStack() as stack:
                port = self._start_server(stack=stack)
                deadline = time.monotonic() + 5
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.exists())
                self.assertEqual(self._get(port)[0], 200)
                self.assertEqual(stderr.getvalue(), "")
                while not stderr.getvalue() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(stderr.getvalue(), "Workspace agy quota refresh timed out\n")
                self.assertEqual(self._get(port)[0], 200)

    def test_quota_refresh_failure_is_logged_once_without_error_details(self):
        self._update_config({"quota_refresh_seconds": 30}, workers={"agy": {"account": "team"}})
        repeatedly_failed = threading.Event()
        failures = []

        def refresh(provider, account, stopped):
            failures.append((provider, account))
            if len(failures) >= 2:
                repeatedly_failed.set()
            raise OSError(2, "secret detail")

        with patch.object(workspace, "quota_refresh_interval", return_value=0.02), \
                patch.object(workspace, "refresh_worker_quota", side_effect=refresh), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            with contextlib.ExitStack() as stack:
                port = self._start_server(stack=stack)
                self.assertTrue(repeatedly_failed.wait(5))
                self.assertEqual(self._get(port)[0], 200)
            self.assertEqual(stderr.getvalue(),
                             "Workspace agy quota refresh could not start or read the quota command\n")

    def test_quota_command_caches_snapshot_under_worker_alias_and_keeps_it_on_error(self):
        cli_path = self.tmp / "agy"
        response = {
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [{"buckets": [
                {"id": "gemini-test", "window": "daily", "remaining_fraction": 0.7},
            ]}]}},
        }
        cli_path.write_text(f"#!/bin/sh\nprintf '%s\\n' '{json.dumps(response)}'\n")
        cli_path.chmod(0o700)
        stopped = threading.Event()
        with patch.dict(os.environ, {"PATH": f"{self.tmp}:{os.environ['PATH']}"}):
            self.assertIsNone(workspace.refresh_worker_quota("agy", "team", stopped))
            cli_path.write_text("#!/bin/sh\necho secret >&2\nexit 9\n")
            self.assertEqual(workspace.refresh_worker_quota("agy", "team", stopped)[0], "failed")
        report = workspace.provider_quota.status("agy", "team", 1800)
        self.assertEqual(report["status"], "observed")
        self.assertEqual(report["windows"][0]["remaining_percentage"], 70)

    def test_serve_reports_bound_port_and_stops_on_lifetime_eof(self):
        self._update_config({}, workers={"agy": {"account": "team"}})
        with contextlib.ExitStack() as stack:
            ready_read, ready_write = os.pipe()
            ready = stack.enter_context(os.fdopen(ready_read, "rb"))
            ready_writer = stack.enter_context(os.fdopen(ready_write, "wb"))
            lifetime_read, lifetime_write = os.pipe()
            lifetime_reader = stack.enter_context(os.fdopen(lifetime_read, "rb"))
            lifetime = stack.enter_context(os.fdopen(lifetime_write, "wb"))
            child = subprocess.Popen(
                [sys.executable, "-B", "-c",
                 "import sys, threading; from agentrun import workspace; "
                 "workspace.refresh_worker_quota = lambda provider, account, stopped: "
                 "stopped.wait() and None; "
                 "workspace.serve(sys.argv[1], 0, ready_fd=int(sys.argv[2]), lifetime_fd=int(sys.argv[3])); "
                 "assert not any(t.name == 'workspace-quota-refresh' for t in threading.enumerate())",
                 str(self.repo), str(ready_write), str(lifetime_read)],
                pass_fds=(ready_write, lifetime_read),
                stdout=subprocess.DEVNULL,
            )
            try:
                ready_writer.close()
                lifetime_reader.close()
                with selectors.PollSelector() as selector:
                    selector.register(ready, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=5), "workspace did not signal readiness")
                    message = ready.read1()
                    self.assertRegex(message, rb"\Aready [1-9][0-9]*\n\Z")
                    self.assertTrue(selector.select(timeout=5), "workspace did not close readiness pipe")
                    self.assertEqual(ready.read1(), b"")
                port = int(message.split()[1])
                lifetime.write(b"still alive")
                lifetime.flush()
                self.assertEqual(self._get(port)[0], 200)
                lifetime.close()
                self.assertEqual(child.wait(timeout=5), 0)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)

    def test_serve_reflects_live_project_changes_without_rebuild(self):
        port = self._start_server()
        self.assertTrue((self.repo / ".agentrun/workspace/index.html").is_file())
        self.assertTrue((self.repo / ".agentrun/workspace/state.json").is_file())

        status, body = self._get(port)
        self.assertEqual(status, 200)
        self.assertIn("0 of 0 jobs complete", body)
        self.assertIn("No jobs planned", body)

        spec = {
            "id": "A1",
            "title": "Serve live state",
            "type": "code",
            "goal": "Render current state on every request",
            "milestone": "M1",
            "scope": "Workspace server",
            "may_touch": ["agentrun/workspace.py"],
            "acceptance": ["Workspace tests pass"],
        }
        with contextlib.closing(project.open_state(self.repo)) as db:
            project.save_job(db, spec)
            project.route(db, "A1", "claude", "haiku", "low", "Bounded change")

        status, body = self._get(port)
        self.assertEqual(status, 200)
        self.assertIn("0 of 1 jobs complete", body)
        self.assertIn('id="job-A1"', body)
        self.assertIn("claude / haiku", body)

    def test_serve_allowed_hosts_enforces_allowlist_and_validates_config(self):
        self._update_config({"allowed_hosts": ["status.example.test"]})
        port = self._start_server()

        status, _ = self._get(port, host="status.example.test:8765")
        self.assertEqual(status, 200)
        status, _ = self._get(port, host="127.0.0.1")
        self.assertEqual(status, 200)
        status, _ = self._get(port, host="localhost")
        self.assertEqual(status, 200)
        status, _ = self._get(port, host="unlisted.example.test")
        self.assertEqual(status, 403)

        for invalid in ([""], [123], "status.example.test"):
            self._update_config({"allowed_hosts": invalid})
            with self.assertRaises(ValueError):
                workspace.serve(self.repo, 0)

    def test_serve_returns_500_without_traceback_or_local_paths_on_state_error(self):
        port = self._start_server()
        secret_error = f"database failure at {self.repo}/.agentrun/state.sqlite3"
        with patch.object(workspace, "state", side_effect=RuntimeError(secret_error)):
            status, body = self._get(port)
        self.assertEqual(status, 500)
        self.assertNotIn("Traceback", body)
        self.assertNotIn("RuntimeError", body)
        self.assertNotIn(str(self.repo), body)
        self.assertNotIn("state.sqlite3", body)

    def test_state_includes_quota_policy_and_cached_window_duration(self):
        path = quota.quota_db()
        thresholds = {
            "soft_used_percentage": 60,
            "hard_used_percentage": 90,
            "claude_manager_reserve_percentage": 25,
        }
        (path.parent / "policy.json").write_text(json.dumps(thresholds))
        config_path = self.repo / ".agentrun/config.json"
        config = json.loads(config_path.read_text())
        config["workers"] = {"codex": {"account": "test"}}
        config_path.write_text(json.dumps(config))
        now = int(time.time())
        window = {
            "pool": "codex", "window": "secondary", "window_minutes": 300,
            "used_percentage": 65, "resets_at": now + 3600,
        }
        with contextlib.closing(quota.connect(path)) as db, db:
            db.execute("INSERT INTO provider_quota VALUES (?, ?, ?, ?)",
                       ("codex", "test", json.dumps([window]), now))
        with patch.object(workspace.provider_quota, "refresh") as refresh:
            snapshot = workspace.state(self.repo, workspace.read_settings(self.repo))
            with patch.object(workspace.policy, "shared", side_effect=AssertionError("render read policy")):
                rendered = workspace.render(snapshot)
        refresh.assert_not_called()
        self.assertEqual(snapshot["quota_thresholds"], thresholds)
        self.assertEqual(snapshot["quota"]["codex"], [window | {"status": "observed"}])
        self.assertIn('class="quota-track observed soft"', rendered)

    def test_state_normalizes_each_attempt_and_preserves_existing_fields(self):
        spec = {
            "id": "A1", "title": "Private title", "type": "code", "goal": "Render usage",
            "milestone": "M1", "scope": "Workspace", "acceptance": ["Usage is visible"],
            "may_touch": ["agentrun/workspace.py"],
        }
        with contextlib.closing(project.open_state(self.repo)) as db:
            project.save_job(db, spec)
            project.route(db, "A1", "agy", "gemini-pro", "low", "Fixture")
        with contextlib.closing(attempts.connect()) as db, db:
            db.executemany(
                "INSERT INTO attempts (id, repo, job, provider, account, route, profile, brief_version, "
                "state, created, deadline, reserve, finished, result) "
                "VALUES (?, ?, 'A1', 'agy', 'test', ?, ?, 1, 'exited', ?, 600, 0, ?, ?)",
                [(str(index), str(self.repo), json.dumps({"model": "gemini-pro", "effort": "low"}),
                  json.dumps({"mode": mode}), index * 100, index * 100 + 80, json.dumps(result))
                 for index, (mode, result) in enumerate([
                     ("dispatch", {"usage": AGY_USAGE, "model": "gemini-pro-preview", "private": "private result"}),
                     ("retry", {"usage": {}}),
                 ], 1)],
            )
        snapshot = workspace.state(self.repo, {"public_jobs": {"A1": {"title": "Public title"}}})
        job = snapshot["jobs"][0]
        self.assertEqual(job["usage"], {})
        self.assertEqual(job["model"], "gemini-pro")
        first, second = job["attempt_measurements"]
        self.assertEqual(first, {
            "mode": "dispatch", "elapsed_seconds": 80, "reported_tokens": 74992,
            "provider": "agy", "model": "gemini-pro-preview", "normalized_usage": {
                "fresh_input": 64158, "cached_input": 492713, "output": 3493, "reasoning": 7341,
                "total": 567705, "reported_total": 74992,
            },
        })
        self.assertEqual(second, {
            "mode": "retry", "elapsed_seconds": 80, "reported_tokens": None,
            "provider": "agy", "model": "gemini-pro", "normalized_usage": {},
        })
        rendered = workspace.render(snapshot)
        self.assertIn("Public title", rendered)
        self.assertNotIn("Private title", rendered)
        self.assertNotIn("private result", json.dumps(snapshot))

    def test_job_specs_are_opt_in_and_public_entries_take_precedence(self):
        goal = " ".join(f"word{index:02}" for index in range(60))
        spec = {
            "id": "A1", "title": "<Internal title>", "summary": "Internal <description>",
            "type": "code", "goal": goal, "milestone": "M1", "scope": "Workspace",
            "may_touch": ["agentrun/workspace.py"], "acceptance": ["Workspace tests pass"],
        }
        with contextlib.closing(project.open_state(self.repo)) as db:
            project.save_job(db, spec)
            project.save_job(db, {key: value for key, value in spec.items() if key != "summary"}
                             | {"id": "A2", "title": "Goal-only title"})
            project.save_job(db, spec | {"id": "A3", "title": "Overridden title"})
        settings = {"public_jobs": {"A3": {"title": "Public title", "summary": "Public summary"}}}
        for opt_out in ({}, {"show_job_specs": False}, {"show_job_specs": "true"}):
            snapshot = workspace.state(self.repo, settings | opt_out)
            rendered = workspace.render(snapshot)
            self.assertEqual([(job["title"], job["summary"]) for job in snapshot["jobs"][:2]],
                             [("A1", ""), ("A2", "")])
            for private in ("Internal title", "Internal &lt;description&gt;", "Goal-only title", "word00"):
                self.assertNotIn(private, rendered)

        snapshot = workspace.state(self.repo, settings | {"show_job_specs": True})
        rendered = workspace.render(snapshot)
        tab, body = rendered.split('id="job-A1">', 1)[1].split("</summary>", 1)
        self.assertIn("&lt;Internal title&gt;", tab)
        self.assertIn('<p class="job-description">Internal &lt;description&gt;</p>', body)
        shortened = snapshot["jobs"][1]["summary"]
        self.assertLessEqual(len(shortened), 320)
        self.assertGreater(len(shortened), 310)
        self.assertTrue(shortened.endswith("…"))
        self.assertTrue(goal.startswith(shortened[:-1] + " "))
        self.assertIn(shortened, rendered)
        self.assertEqual((snapshot["jobs"][2]["title"], snapshot["jobs"][2]["summary"]),
                         ("Public title", "Public summary"))
        self.assertNotIn("Overridden title", rendered)

    def test_state_exposes_handoff_confirmation_and_verification_failure(self):
        spec = {
            "id": "A1", "title": "Internal title", "type": "code", "goal": "Run checks",
            "milestone": "M1", "scope": "Workspace", "acceptance": ["Workspace tests pass"],
            "may_touch": ["agentrun/workspace.py"],
        }
        with contextlib.closing(project.open_state(self.repo)) as db, db:
            project.save_job(db, spec)
            project.save_job(db, spec | {"id": "A2"})
            db.execute("UPDATE jobs SET state = 'running' WHERE id = 'A1'")
            db.execute("UPDATE jobs SET state = 'returned' WHERE id = 'A2'")
            db.execute("CREATE TABLE verification (job TEXT, report TEXT)")
            db.execute("INSERT INTO verification VALUES ('A2', ?)",
                       (json.dumps({"status": "fail", "tests": []}),))
        with contextlib.closing(attempts.connect()) as db, db:
            db.execute(
                "INSERT INTO attempts (id, repo, job, provider, account, route, profile, brief_version, "
                "state, created, deadline, reserve, cancel_requested) "
                "VALUES ('external', ?, 'A1', 'claude', 'test', ?, '{}', 1, 'external', 100, 200, 0, 1)",
                (str(self.repo), json.dumps({"model": "haiku", "effort": "low"})),
            )
        snapshot = workspace.state(self.repo, {})
        self.assertTrue(snapshot["jobs"][0]["needs_external_confirmation"])
        self.assertTrue(snapshot["jobs"][1]["verification_failed"])
        rendered = workspace.render(snapshot)
        for text in ('<strong>Confirm the external session</strong>', '<strong>Review failure</strong>',
                     'id="issue-A1-handoff"', 'id="issue-A2-verification"'):
            self.assertIn(text, rendered)


class JobPageTests(WorkspaceServerCase):
    """Live /jobs/<ID> pages on a fixture with a planned, a running and a merged job."""

    PR = "https://github.com/example/repo/pull/7"
    HOSTILE = "<script>alert(\"x\")</script> it's <b>bold</b>"

    def setUp(self):
        super().setUp()
        base = {"type": "code", "milestone": "M1", "may_touch": ["agentrun/workspace.py"]}
        repo = str(self.repo.resolve())
        with contextlib.closing(project.open_state(self.repo)) as db:
            project.save_job(db, base | {
                "id": "M1", "title": "Merged " + self.HOSTILE, "goal": "Goal " + self.HOSTILE,
                "scope": "Scope " + self.HOSTILE, "acceptance": ["Check " + self.HOSTILE, "Second check"],
                "docs": ["README.md"], "leave_alone": ["agentrun/project.py"], "complexity": 4, "risk": 2,
                "token_budget": 5000, "escalation_limit": 1,
            })
            project.save_job(db, base | {"id": "R1", "title": "Running job", "goal": "Run", "scope": "Small",
                                         "acceptance": ["Runs"], "depends_on": ["M1"]})
            project.save_job(db, base | {"id": "P1", "title": "Planned job", "goal": "Plan", "scope": "Small",
                                         "acceptance": ["Planned"], "depends_on": ["R1"]})
            project.route(db, "M1", "codex", "gpt-6.2-astra", "low", "First choice")
            project.route(db, "M1", "codex", "gpt-6.2-sol", "high", "Reason " + self.HOSTILE)
            project.route(db, "R1", "claude", "haiku", "low", "Bounded change")
            project.brief(db, "M1")
            project.brief(db, "R1")
        with contextlib.closing(project.open_state(self.repo)) as db, db:
            verify.init_schema(db)
            db.execute("CREATE TABLE IF NOT EXISTS job_claims (job_id TEXT PRIMARY KEY, details TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS completions (job TEXT PRIMARY KEY, details TEXT NOT NULL, "
                       "cleanup_context TEXT)")
            db.execute("UPDATE jobs SET state = 'merged' WHERE id = 'M1'")
            db.execute("UPDATE jobs SET state = 'running' WHERE id = 'R1'")
            for job, pr in (("M1", {"url": self.PR, "number": 7}), ("R1", None)):
                db.execute("INSERT INTO job_claims VALUES (?, ?)", (job, json.dumps({
                    "job": job, "worktree": f"/tmp/wt-{job}", "branch": f"claude/{job}", "base": "main",
                    "head": "abc123", "pr": pr})))
            db.execute("INSERT INTO completions VALUES ('M1', ?, '{}')", (json.dumps({
                "job": "M1", "state": "merged", "merged_at": "2026-12-01T10:00:00Z"}),))
            db.execute("INSERT INTO verification VALUES ('M1', ?)", (json.dumps({
                "job": "M1", "status": "pass", "head": "abc123", "scope_violations": [],
                "tests": [{"id": "unit", "status": "pass", "first": {"status": "pass", "exit_code": 0}}],
            }),))
        reply = [f"reply-line-{index:04}:" for index in range(1, 251)]
        reply[-5] = "Worker said " + self.HOSTILE
        log = self.repo / ".agentrun/logs/attempt-m1"
        log.mkdir(parents=True)
        (log / "reply.txt").write_text("\n".join(reply) + "\n", encoding="utf-8")
        now = time.time()
        result = {"usage": CODEX_USAGE, "model": "gpt-6.2-sol", "provider_error": None,
                  "reply": {"COMMITS|PR": "abc123", "STATUS": "done " + self.HOSTILE,
                            "TESTS": "unit 3 passed", "UNSURE": "none"}}
        with contextlib.closing(attempts.connect()) as db, db:
            insert = ("INSERT INTO attempts (id, repo, job, provider, account, route, profile, brief_version, "
                      "state, created, deadline, reserve, finished, exit_code, result) "
                      "VALUES (?, ?, ?, ?, 'test', ?, ?, 1, ?, ?, ?, 0, ?, ?, ?)")
            db.execute(insert, ("attempt-m1", repo, "M1", "codex",
                                json.dumps({"model": "gpt-6.2-sol", "effort": "high"}), json.dumps({"mode": "dispatch"}),
                                "exited", now - 500, now + 7200, now - 418, 0, json.dumps(result)))
            db.execute(insert, ("attempt-r1", repo, "R1", "claude",
                                json.dumps({"model": "haiku", "effort": "low"}), json.dumps({"mode": "dispatch"}),
                                "running", now - 30, now + 7200, None, None, None))

    def _response(self, port, path, host="127.0.0.1"):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", path, headers={"Host": host})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode("utf-8")
        finally:
            conn.close()

    def test_job_pages_cover_planned_running_and_merged_jobs(self):
        port = self._start_server()
        pages = {}
        for job in ("P1", "R1", "M1"):
            status, headers, body = self._response(port, f"/jobs/{job}")
            self.assertEqual(status, 200, job)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertTrue(headers["Content-Type"].startswith("text/html"))
            self.assertIn('<a class="back-link" href="/">', body)
            pages[job] = body

        planned = pages["P1"]
        self.assertIn("No route selected", planned)
        self.assertIn('<a href="/jobs/R1">R1</a> · running', planned)
        self.assertIn("Not claimed", planned)
        self.assertIn("No attempts", planned)
        self.assertIn("No brief", planned)
        self.assertIn("Prepare the brief", planned)

        running = pages["R1"]
        self.assertIn('<a href="/jobs/M1">M1</a> · merged', running.split("<h3>Depends on</h3>", 1)[1])
        self.assertIn('<a href="/jobs/P1">P1</a> · planned', running.split("<h3>Depended on by</h3>", 1)[1])
        self.assertIn("claude / haiku", running)
        self.assertIn("Bounded change", running)
        self.assertIn("Not collected", running)
        self.assertIn("> Working</span>", running)

        merged = pages["M1"]
        spec_panel = merged.split("<h2>Specification</h2>", 1)[1].split("</section>", 1)[0]
        for heading in ("Goal", "Scope", "Acceptance checks", "Docs", "May touch", "Leave alone"):
            self.assertIn(f"<h3>{heading}</h3>", spec_panel)
        self.assertIn("<li>Second check</li>", spec_panel)
        self.assertIn("<li><code>README.md</code></li>", spec_panel)
        self.assertIn("<li><code>agentrun/project.py</code></li>", spec_panel)
        self.assertIn('<a href="/jobs/R1">R1</a>', merged.split("<h3>Depended on by</h3>", 1)[1])
        self.assertIn("<dt>Complexity</dt><dd>4</dd>", merged)
        self.assertIn("<dt>Risk</dt><dd>2</dd>", merged)
        self.assertIn("<dt>Token budget</dt><dd>5000</dd>", merged)
        self.assertIn("<dt>Attempt limit</dt><dd>1</dd>", merged)
        route = merged.split("<h2>Route</h2>", 1)[1].split("</section>", 1)[0]
        self.assertIn("<dt>Effort</dt><dd>high</dd>", route)
        history = route.split("<h3>Route history</h3>", 1)[1]
        self.assertEqual(history.count("<li>"), 2)
        self.assertIn("First choice", history)
        self.assertIn("codex / gpt-6.2-astra", history)
        self.assertIn("<dt>branch</dt><dd>claude/M1</dd>", merged)
        self.assertIn(f'<a href="{self.PR}">Pull request #7</a>', merged)
        self.assertIn("Merged 2026-12-01T10:00:00Z", merged)
        attempt = merged.split('aria-label="Attempts">', 1)[1].split("</ul>\n", 1)[0]
        self.assertIn("Attempt 1 · dispatch", attempt)
        self.assertIn("1m 22s elapsed", attempt)
        self.assertIn('Normalized total <span class="token-count">1,117,938</span>', attempt)
        self.assertIn("<dt>TESTS</dt><dd>unit 3 passed</dd>", attempt)
        self.assertIn("<time datetime=", attempt)
        verification = merged.split("<h2>Verification</h2>", 1)[1].split("</section>", 1)[0]
        self.assertIn("<dt>status</dt><dd>pass</dd>", verification)
        self.assertIn("<strong>unit</strong> · pass", verification)
        brief = merged.split("<h2>Latest brief</h2>", 1)[1].split("</section>", 1)[0]
        self.assertIn("<details><summary>Brief version 1</summary>", brief)
        self.assertNotIn("<details open", merged)
        self.assertIn("## Acceptance checks", brief)

    def test_reply_tail_is_limited_and_collapsed(self):
        page = workspace.render_job(workspace.job_page_data(self.repo.resolve(), "M1"))
        block = page.split("<summary>Worker reply · last 200 lines</summary>", 1)[1].split("</details>", 1)[0]
        self.assertTrue(block.startswith('<pre class="text-block">'))
        self.assertIn("reply-line-0051:", block)
        self.assertIn("reply-line-0250:", block)
        self.assertNotIn("reply-line-0050:", block)

    def test_untrusted_text_is_escaped(self):
        page = workspace.render_job(workspace.job_page_data(self.repo.resolve(), "M1"))
        self.assertNotIn("<script", page)
        self.assertNotIn("<b>bold", page)
        escaped = "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; it&#x27;s &lt;b&gt;bold&lt;/b&gt;"
        for context in ("Merged ", "Goal ", "Scope ", "Check ", "Reason ", "Worker said ", "done "):
            self.assertIn(context + escaped, page)

    def test_unknown_malformed_and_traversal_paths_return_404(self):
        port = self._start_server()
        for path in ("/jobs/ZZ9", "/jobs/ZZ9.json", "/jobs/", "/jobs", "/jobs/-M1", "/jobs/M1/", "/jobs/M1/x",
                     "/jobs/M1.html", "/jobs/M1.json/x", "/jobs/../config.json", "/jobs/..%2fconfig.json",
                     "/jobs/%2e%2e", "/jobs/M1%00", "/../.agentrun/state.sqlite3", "/state.json",
                     "/.agentrun/config.json", "/logs/attempt-m1/reply.txt", "/index.html?x=1", "/jobs/M1?x",
                     "/workspace/index.html", "/jobs/M1/../../state.json"):
            with self.subTest(path=path):
                self.assertEqual(self._response(port, path)[0], 404)

    def test_unlisted_host_is_refused_for_job_pages(self):
        port = self._start_server()
        for path in ("/jobs/M1", "/jobs/M1.json", "/"):
            with self.subTest(path=path):
                self.assertEqual(self._response(port, path, host="evil.example.test")[0], 403)
                self.assertEqual(self._response(port, path, host="localhost:8765")[0], 200)

    def test_tokens_page_is_live_escaped_and_host_restricted(self):
        port = self._start_server()
        status, headers, body = self._response(port, "/tokens")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("default-src 'none'", body)
        self.assertNotIn("<script", body)
        self.assertIn('href="/"', body)
        overview = self._get(port)[1]
        self.assertNotIn('class="comparison"', overview)
        self.assertIn('<a href="/tokens">Token usage</a>', overview)
        self.assertEqual(self._response(port, "/tokens", host="evil.example.test")[0], 403)
        self.assertEqual(self._response(port, "/tokens", host="localhost:8765")[0], 200)
        self.assertEqual(self._response(port, "/tokens/")[0], 404)

    def test_job_json_matches_inspect(self):
        port = self._start_server()
        for job in ("P1", "R1", "M1"):
            with self.subTest(job=job):
                status, headers, body = self._response(port, f"/jobs/{job}.json")
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertEqual(headers["Cache-Control"], "no-store")
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main(["inspect", job, "--json", "--repo", str(self.repo)]), 0)
                self.assertEqual(body, output.getvalue().rstrip("\n"))
                self.assertEqual(json.loads(body)["id"], job)

    def test_overview_links_each_dropdown_and_static_build_does_not(self):
        port = self._start_server()
        status, body = self._get(port)
        self.assertEqual(status, 200)
        for job in ("M1", "P1", "R1"):
            with self.subTest(job=job):
                summary, rest = body.split(f'id="job-{job}"><summary>', 1)[1].split("</summary>", 1)
                self.assertNotIn("/jobs/", summary)
                self.assertTrue(rest.startswith(
                    f'<div class="details-body"><p class="job-page-link"><a href="/jobs/{job}">Open job page</a></p>'))
        snapshot = workspace.state(self.repo, workspace.read_settings(self.repo))
        linked, plain = workspace.render(snapshot, job_pages=True), workspace.render(snapshot)
        stripped = re.sub(r'<p class="job-page-link"><a href="/jobs/[^"]+">Open job page</a></p>', "", linked)
        self.assertEqual(stripped.replace('<a href="/tokens">Token usage</a>', ""), plain)
        self.assertIn('<a href="/tokens">Token usage</a>', linked)
        built = workspace.build(self.repo)
        static = Path(built["file"]).read_text(encoding="utf-8")
        self.assertNotIn("/jobs/", static)
        self.assertNotIn("/tokens", static)
        self.assertNotIn('class="comparison"', static)
        self.assertIn('id="job-M1"', static)
        self.assertFalse((self.repo / ".agentrun/workspace/jobs").exists())


class WorkspaceRenderTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = {
            "title": "Demo",
            "jobs": [],
            "workers": {},
            "issues": [],
            "quota": {},
            "designs": [],
            "milestones": [],
            "complete": 0,
            "metrics": {
                "verified_on_first_check": 0,
                "jobs_checked": 0,
                "attempts_with_reported_usage": 0,
                "lessons": 0,
            },
            "feedback_open": 0,
        }

    def _panel(self, rendered, provider):
        return rendered.split(f'id="quota-{provider}">', 1)[1].split("</article>", 1)[0]

    def _bars(self, panel):
        return panel.split('<div class="quota-key">', 1)[0].split('<div class="quota-window">')[1:]

    def test_normalization_preserves_reported_zero_and_handles_provider_aliases(self):
        self.assertEqual(workspace.normalized_usage(CODEX_USAGE), {
            "fresh_input": 50961, "cached_input": 1049472, "cache_write": 0,
            "output": 11382, "reasoning": 6123, "total": 1117938,
        })
        self.assertEqual(workspace.normalized_usage({
            "input_tokens": 80, "cache_read_input_tokens": 70, "cache_creation_input_tokens": 9,
        }), {"fresh_input": 80, "cached_input": 70, "cache_write": 9, "total": 159})
        self.assertEqual(workspace.normalized_usage({
            "cached_input_tokens": 0, "cache_read_tokens": 18, "thinking_tokens": 8,
            "reasoning_output_tokens": 0, "output_tokens": 10,
        }), {"cached_input": 0, "output": 10, "reasoning": 0, "total": 10})
        self.assertEqual(workspace.normalized_usage({}), {})

    def test_cards_comparison_and_quota_share_model_colours(self):
        pr = "https://github.com/example/repo/pull/42"
        base = {"title": "Example job", "summary": "", "state": "ready", "pr": pr, "depends_on": [],
                "attempt_state": "exited", "provider": "codex", "model": "gpt-6.2-sol"}
        self.snapshot["jobs"] = [
            base | {"id": "A1", "usage": CODEX_USAGE, "attempt_measurements": [
                {"mode": "dispatch", "elapsed_seconds": 82, "normalized_usage": workspace.normalized_usage(CODEX_USAGE)},
                {"mode": "retry", "elapsed_seconds": 10, "normalized_usage": {}},
            ]},
            base | {"id": "A2", "pr": None, "model": "gpt-6.2-astra", "usage": {"input_tokens": 558969}},
            base | {"id": "A3", "pr": None, "provider": "agy", "model": "gemini-pro", "usage": AGY_USAGE},
            base | {"id": "A4", "pr": None, "usage": {}},
        ]
        rendered = workspace.render(self.snapshot)
        card = rendered.split('id="job-A1">', 1)[1].split("</details>", 1)[0]
        summary, body = card.split("</summary>", 1)
        for fragment in ('>A1</strong>', 'Example job', 'Waiting for you', 'Merge PR #42',
                         'codex / gpt-6.2-sol', '1.1M tokens', '1m 32s elapsed', f'href="{pr}"'):
            self.assertIn(fragment, summary)
        self.assertEqual(re.findall(r'class="token-segment (\w+)"', body),
                         ["fresh_input", "cached_input", "cache_write", "output", "reasoning"])
        for name, count in (("Fresh input", "50,961"), ("Cached input", "1,049,472"), ("Cache write", "0"),
                            ("Output excluding reasoning", "11,382"), ("Reasoning / thinking", "6,123")):
            self.assertIn(f'{name} <span class="token-count">{count}</span>', body)
        self.assertIn('>usage unknown</p>', body)
        agy_card = rendered.split('id="job-A3">', 1)[1].split("</details>", 1)[0]
        self.assertNotIn('class="token-key cache_write"', agy_card)
        self.assertIn('Provider-reported total <span class="token-count">74,992</span>', agy_card)
        self.assertIn('>usage unknown</span>', rendered.split('id="job-A4">', 1)[1])

        self.assertNotIn('class="comparison"', rendered)
        tokens_page = workspace.render_tokens(self.snapshot)
        chart = tokens_page.split('class="comparison"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Shared scale from 0 to 1,117,938 tokens", chart)
        rows = chart.split('<li>')[1:]
        self.assertEqual(len(rows), 3)
        for row, job_id, amount in zip(rows, ("A1", "A2", "A3"), ("1,117,938", "558,969", "567,705")):
            self.assertIn(f'href="/#job-{job_id}"', row)
            self.assertIn(f'>{amount}</span>', row)
        self.assertIn("--width:100%", rows[0])
        self.assertIn("--width:50%", rows[1])
        panel = self._panel(rendered, "codex")
        self.assertIn('class="model-legend" aria-label="Workspace models"', panel)
        styles = {name: style for style, name in re.findall(
            r'class="badge model-colour provider-codex" style="([^"]+)">([^<]+)</span>', panel)}
        sol, astra = styles["codex / gpt-6.2-sol"], styles["codex / gpt-6.2-astra"]
        self.assertNotEqual(sol, astra)
        self.assertIn(f'provider-codex" style="{sol}"', summary)
        self.assertIn(f'<li class="model-colour provider-codex" style="{sol}"', body)
        self.assertIn(f'class="token-segment model-colour provider-codex" style="{sol};', rows[0])
        self.assertIn(f'class="token-segment model-colour provider-codex" style="{astra};', rows[1])

    def test_older_snapshot_keeps_reported_totals_and_latest_breakdown(self):
        self.snapshot["jobs"] = [{
            "id": "A1", "title": "Example job", "summary": "", "state": "running", "pr": None,
            "depends_on": [], "attempt_state": "running", "provider": "agy", "model": "gemini-pro",
            "usage": AGY_USAGE, "attempt_measurements": [
                {"mode": "dispatch", "elapsed_seconds": 90, "reported_tokens": 1000},
                {"mode": "followup", "elapsed_seconds": 30, "reported_tokens": 74992},
            ],
        }]
        self.snapshot["workers"] = {"A1": {"started_at": 7200, "state": "running", "provider": "agy"}}
        rendered = workspace.render(self.snapshot)
        self.assertIn('Started <time datetime="1970-01-01T02:00:00+00:00">02:00 UTC</time>', rendered)
        self.assertIn("2m 0s elapsed in earlier attempts", rendered)
        self.assertIn(">568.7k tokens</span>", rendered)
        self.assertIn("Includes provider-reported totals where a breakdown was unavailable.",
                      workspace.render_tokens(self.snapshot))
        self.assertIn('Provider-reported total <span class="token-count">1,000</span>', rendered)
        self.assertIn('Normalized total <span class="token-count">567,705</span>', rendered)

    def test_render_omits_empty_milestone_placeholder_and_renders_milestones(self):
        rendered = workspace.render(self.snapshot)
        progress_index = rendered.index("<p>0 of 0 jobs complete · 0%</p>")
        jobs_index = rendered.index("<h2>Jobs</h2>")
        between = rendered[progress_index:jobs_index]
        self.assertNotIn("<p>None</p>", between)
        self.assertIn("<h2>Active workers</h2><p>None</p>", rendered)
        self.assertIn("<h2>Issues</h2><p>None</p>", rendered)

        self.snapshot["milestones"] = [
            {
                "title": "Phase 1",
                "complete": 1,
                "total": 2,
                "burndown": [],
                "undated_completions": 0,
            }
        ]
        rendered_with_milestones = workspace.render(self.snapshot)
        progress_index = rendered_with_milestones.index("<p>0 of 0 jobs complete · 0%</p>")
        jobs_index = rendered_with_milestones.index("<h2>Jobs</h2>")
        between = rendered_with_milestones[progress_index:jobs_index]
        self.assertIn("<ul><li>Phase 1 · 1 / 2</li></ul>", between)

    def test_quota_panels_show_provider_windows_in_order(self):
        observed = {"status": "observed", "resets_at": 1_800_000_000}
        self.snapshot["quota"] = {
            "claude": [
                observed | {"window": "seven_day", "used_percentage": 42},
                observed | {"window": "five_hour", "used_percentage": 17},
            ],
            "agy": [
                observed | {"pool": "3p-5h", "used_percentage": 77},
                {"pool": "3p-weekly", "status": "disabled"},
                observed | {"pool": "gemini-weekly", "used_percentage": 9},
                observed | {"pool": "gemini-5h", "used_percentage": 3},
            ],
            "codex": [
                observed | {"window": "primary", "used_percentage": 66},
                observed | {"window": "primary", "window_minutes": 10080, "used_percentage": 80},
                observed | {"window": "secondary", "window_minutes": 300, "used_percentage": 70},
            ],
        }
        rendered = workspace.render(self.snapshot)
        ids = ("codex", "claude", "agy")
        positions = [rendered.index(f'id="quota-{provider}"') for provider in ids]
        self.assertEqual(positions, sorted(positions))
        self.assertGreater(positions[0], rendered.index("<h1>Demo</h1>"))
        self.assertLess(positions[-1], rendered.index("<h2>Jobs</h2>"))
        for provider, amounts in zip(ids, ((70, 80), (17, 42), (3, 9))):
            with self.subTest(provider=provider):
                short, weekly = self._bars(self._panel(rendered, provider))
                for bar, name, amount in zip((short, weekly), ("5-hour", "Weekly"), amounts):
                    self.assertIn(f"<h3>{name}</h3>", bar)
                    self.assertIn(f"<strong>{amount}% used</strong>", bar)
                    self.assertIn("2027-01-15 08:00 UTC", bar)
                    self.assertIn(">Observed</span>", bar)
        agy = self._panel(rendered, "agy")
        extra = agy.split('<ul class="quota-extra"', 1)[1]
        self.assertIn("3p-5h</strong> · 77% used", extra)
        self.assertIn("3p-weekly</strong> · Disabled", extra)
        self.assertNotIn("gemini-", extra)

    def test_codex_falls_back_by_name_and_missing_provider_is_unknown(self):
        self.snapshot["quota"]["codex"] = [
            {"window": "secondary", "status": "observed", "used_percentage": 40},
            {"window": "primary", "window_minutes": 60, "status": "observed", "used_percentage": 8},
        ]
        rendered = workspace.render(self.snapshot)
        short, weekly = self._bars(self._panel(rendered, "codex"))
        self.assertIn("<strong>8% used</strong>", short)
        self.assertIn("<strong>40% used</strong>", weekly)
        for bar in self._bars(self._panel(rendered, "claude")):
            self.assertIn('class="quota-track unknown"', bar)
            self.assertIn(">Unknown</span> Reset unknown", bar)
            self.assertNotIn('class="quota-fill"', bar)

    def test_quota_markers_and_threshold_states(self):
        self.snapshot["quota_thresholds"] = {
            "soft_used_percentage": 70,
            "hard_used_percentage": 90,
            "claude_manager_reserve_percentage": 20,
        }
        self.snapshot["quota"] = {
            "codex": [
                {"window": "primary", "status": "observed", "used_percentage": 69},
                {"window": "secondary", "status": "observed", "used_percentage": 70},
            ],
            "claude": [{"window": "five_hour", "status": "observed", "used_percentage": 90}],
        }
        rendered = workspace.render(self.snapshot)
        for provider in ("codex", "claude", "agy"):
            bars = self._bars(self._panel(rendered, provider))
            self.assertEqual(len(bars), 2)
            for bar in bars:
                self.assertIn('marker-soft" style="--position:70%"', bar)
                self.assertIn('marker-hard" style="--position:90%"', bar)
                self.assertEqual('marker-reserve" style="--position:80%"' in bar, provider == "claude")
        for state, caption in (("below-soft", "Below soft limit"), ("soft", "Soft limit"), ("hard", "Hard limit")):
            self.assertIn(f'class="quota-track observed {state}"', rendered)
            self.assertIn(f'class="quota-level">{caption}', rendered)
        self.assertIn("Manager reserve reached", rendered)

    def test_quota_reading_status_is_visible_and_changes_track_style(self):
        self.snapshot["quota"] = {
            "codex": [
                {"window": "primary", "status": "observed", "used_percentage": 51},
                {"window": "secondary", "status": "stale", "used_percentage": 52},
            ],
            "claude": [
                {"window": "five_hour", "status": "expired", "used_percentage": 53},
                {"window": "seven_day", "status": "unknown"},
            ],
            "agy": [{"pool": "gemini-5h", "status": "disabled"}],
        }
        rendered = workspace.render(self.snapshot)
        for status in ("observed", "stale", "expired", "disabled", "unknown"):
            with self.subTest(status=status):
                self.assertIn(f'class="quota-status {status}">{status.title()}</span>', rendered)
                self.assertRegex(rendered, fr'class="quota-track {status}[ "]')
        self.assertIn("repeating-linear-gradient", rendered)
        self.assertIn(".quota-track.disabled { border-style: dashed; }", rendered)
        self.assertIn(".quota-track.unknown { border-style: dotted; }", rendered)

    def test_workspace_keeps_feedback_anchors_and_allows_only_github_pr_links(self):
        pr = "https://github.com/example/repo/pull/42"
        job = {
            "id": "A1", "title": "<script>job</script>", "summary": "", "state": "ready",
            "pr": pr, "provider": None, "model": None, "depends_on": [], "usage": None,
            "attempt_state": None, "raw_output": "private worker output", "prompt": "private prompt",
        }
        self.snapshot["jobs"] = [job, job | {"id": "A2", "pr": "https://example.test/pull/1"}]
        self.snapshot["issues"] = [{"id": "issue-A1-merge", "job": "A1", "state": "ready", "attempt_state": None}]
        self.snapshot["designs"] = [{"id": "design-D1", "title": "Design", "summary": "Approved summary"}]
        rendered = workspace.render(self.snapshot)
        self.assertIn('<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
                      'style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">', rendered)
        self.assertEqual(re.findall(r"https?://[^\s\"]+", rendered), [pr])
        self.assertIn(f'href="{pr}"', rendered)
        for anchor in ("job-A1", "job-A2", "issue-A1-merge", "design-D1"):
            self.assertIn(f'id="{anchor}"', rendered)
        for text in ("<script", "private worker output", "private prompt"):
            self.assertNotIn(text, rendered)

    def _groups(self, rendered):
        found = {}
        for key in ("needs", "working", "next", "done"):
            if f'id="group-{key}"' in rendered:
                part = rendered.split(f'id="group-{key}"', 1)[1]
                part = re.split(r'<(?:section|details) class="job-group"|</section>\n<div class="workspace-sidebar">',
                                part, maxsplit=1)[0]
                found[key] = re.findall(r'<details class="job-card" id="job-([^"]+)"', part)
        return found

    def test_groups_order_counts_natural_sort_and_done_recency(self):
        base = {"title": "T", "summary": "", "pr": None, "depends_on": [], "attempt_state": None}
        states = {"N10": "ready", "N2": "returned", "AB": "failed", "C": "blocked", "N1": "verified",
                  "N11": "claimed", "N3": "queued", "W1": "running",
                  "P2": "planned", "P10": "briefed", "P1": "routed",
                  "D1": "merged", "D2": "accepted", "D3": "merged"}
        for job_id, status in states.items():
            self.snapshot["jobs"].append(base | {"id": job_id, "state": status})
        for job in self.snapshot["jobs"]:
            if job["id"] == "N3":
                job["dispatch_queue"] = {"state": "queued", "reason": "later", "start_at": None}
        self.snapshot["jobs"][-3]["completed_at"] = 100
        self.snapshot["jobs"][-2]["completed_at"] = 300
        self.snapshot["jobs"][-1]["completed_at"] = 200
        self.snapshot["workers"]["W1"] = {"started_at": 1, "state": "running", "provider": "codex"}
        self.snapshot["jobs"][7] = self.snapshot["jobs"][7] | {"attempt_state": "running"}
        rendered = workspace.render(self.snapshot)
        self.assertEqual(self._groups(rendered), {
            "needs": ["AB", "C", "N1", "N2", "N10"],
            "working": ["N3", "N11", "W1"],
            "next": ["P1", "P2", "P10"],
            "done": ["D2", "D3", "D1"],
        })
        positions = [rendered.index(f'id="group-{key}"') for key in ("needs", "working", "next", "done")]
        self.assertEqual(positions, sorted(positions))
        for heading in ("Needs you · 5", "Working · 3", "Up next · 3"):
            self.assertIn(f"<h3>{heading}</h3>", rendered)
        self.assertIn('<details class="job-group" id="group-done"><summary>Done · 3</summary>', rendered)
        self.assertNotIn('id="group-done" open', rendered)

    def test_empty_groups_are_omitted_and_needs_shows_placeholder(self):
        self.snapshot["jobs"] = [{"id": "A1", "title": "T", "summary": "", "pr": None, "depends_on": [],
                                  "attempt_state": None, "state": "planned"}]
        rendered = workspace.render(self.snapshot)
        self.assertIn("<p class=\"job-group-empty\">Nothing needs you</p>", rendered)
        for key in ("working", "done"):
            self.assertNotIn(f'id="group-{key}"', rendered)
        self.assertIn('id="group-next"', rendered)

    def test_quota_is_one_closed_details_with_summary_bars(self):
        self.snapshot["quota"] = {"codex": [
            {"window": "primary", "pool": "codex", "status": "observed", "used_percentage": 40,
             "window_minutes": 300},
            {"window": "secondary", "pool": "codex", "status": "observed", "used_percentage": 90,
             "window_minutes": 10080},
        ]}
        rendered = workspace.render(self.snapshot)
        self.assertEqual(rendered.count('<details class="quota-details"'), 1)
        self.assertNotIn('<details class="quota-details" open', rendered)
        summary, rest = rendered.split('<details class="quota-details">', 1)[1].split("</summary>", 1)
        for name in ("Codex", "Claude", "Antigravity"):
            self.assertIn(f">{name}</strong>", summary)
        codex = summary.split("provider-claude", 1)[0]
        self.assertIn("<strong>40%</strong>", codex)
        self.assertIn(">ok</span>", codex)
        self.assertIn("<strong>90%</strong>", codex)
        self.assertIn(">soft</span>", codex)
        self.assertEqual(summary.count("5-hour"), 3)
        self.assertEqual(summary.count("Weekly"), 3)
        self.assertIn(">unknown</span>", summary)
        self.assertIn('id="quota-codex"', rest)

    def test_status_badges_and_attention_panel(self):
        pr = "https://github.com/example/repo/pull/21"
        cases = [
            ({"state": "ready", "pr": pr}, "Waiting for you", "Merge PR #21"),
            ({"state": "briefed"}, "Waiting for you", "Approve dispatch"),
            ({"state": "running", "attempt_state": "external", "needs_external_confirmation": True},
             "Waiting for you", "Confirm the external session"),
            ({"state": "returned"}, "Manager action", "Collect and verify"),
            ({"state": "verified"}, "Manager action", "Mark ready"),
            ({"state": "failed"}, "Manager action", "Review failure"),
            ({"state": "returned", "verification_failed": True}, "Manager action", "Review failure"),
            ({"state": "claiming"}, "Working", "Elapsed unknown"),
            ({"state": "claimed", "attempt_state": "running"}, "Working", "2m 5s elapsed"),
            ({"state": "merged"}, "Done", "PR merged"),
            ({"state": "accepted"}, "Done", "Report accepted"),
            ({"state": "planned"}, "Planned", "Prepare the brief"),
        ]
        for index, (fields, _, _) in enumerate(cases):
            self.snapshot["jobs"].append({
                "id": f"A{index}", "title": f"Job title {index:02}", "summary": "",
                "pr": None, "depends_on": [], "attempt_state": None,
            } | fields)
        self.snapshot["workers"]["A8"] = {"started_at": 100, "state": "running", "provider": "codex"}
        with patch.object(workspace.time, "time", return_value=225):
            rendered = workspace.render(self.snapshot)
        self.assertNotIn("attention-heading", rendered)
        self.assertLess(rendered.index('id="quota-agy"'), rendered.index('id="group-needs"'))
        for index, (_, group, step) in enumerate(cases):
            with self.subTest(index=index):
                tab = rendered.split(f'id="job-A{index}">', 1)[1].split("</summary>", 1)[0]
                self.assertIn(f"</span> {group}</span>", tab)
                self.assertIn(f"<strong>{step}</strong>", tab)
        self.assertEqual(self._groups(rendered), {
            "needs": ["A0", "A2", "A3", "A4", "A5", "A6"], "working": ["A7", "A8"],
            "next": ["A1", "A11"], "done": ["A9", "A10"],
        })
        self.snapshot["jobs"] = self.snapshot["jobs"][7:]
        self.assertIn('<p class="job-group-empty">Nothing needs you</p>', workspace.render(self.snapshot))


if __name__ == "__main__":
    unittest.main()

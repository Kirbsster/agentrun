import contextlib
import http.client
import io
import json
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agentrun import project, quota, workspace


class WorkspaceTests(unittest.TestCase):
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

    def _start_server(self):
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

        self.addCleanup(stop)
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

    def _update_config(self, workspace_settings):
        config_path = self.repo / ".agentrun/config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["workspace"] = workspace_settings
        config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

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


if __name__ == "__main__":
    unittest.main()

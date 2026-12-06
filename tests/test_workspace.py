import contextlib
import http.client
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agentrun import project, workspace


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

    def test_render_omits_empty_milestone_placeholder_and_renders_milestones(self):
        snapshot = {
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
        rendered = workspace.render(snapshot)
        progress_index = rendered.index("<p>0 of 0 jobs complete · 0%</p>")
        jobs_index = rendered.index("<h2>Jobs</h2>")
        between = rendered[progress_index:jobs_index]
        self.assertNotIn("<p>None</p>", between)
        self.assertIn("<h2>Active workers</h2><p>None</p>", rendered)
        self.assertIn("<h2>Issues</h2><p>None</p>", rendered)
        self.assertIn("<h2>Quota</h2><p>None</p>", rendered)

        snapshot["milestones"] = [
            {
                "title": "Phase 1",
                "complete": 1,
                "total": 2,
                "burndown": [],
                "undated_completions": 0,
            }
        ]
        rendered_with_milestones = workspace.render(snapshot)
        progress_index = rendered_with_milestones.index("<p>0 of 0 jobs complete · 0%</p>")
        jobs_index = rendered_with_milestones.index("<h2>Jobs</h2>")
        between = rendered_with_milestones[progress_index:jobs_index]
        self.assertIn("<ul><li>Phase 1 · 1 / 2</li></ul>", between)


if __name__ == "__main__":
    unittest.main()

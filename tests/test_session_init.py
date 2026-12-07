import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agentrun import policy, project, workspace


class SessionInitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        state_home = self.base / "user-state"
        env = patch.dict(os.environ, {"XDG_STATE_HOME": str(state_home)})
        env.start()
        self.addCleanup(env.stop)
        self.policy_path = state_home / "agentrun/policy.json"
        self.policy_path.parent.mkdir(parents=True)
        self.config = self.repo / ".agentrun/config.json"

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def defaults(self, defaults):
        self.policy_path.write_text(json.dumps({"project_defaults": defaults}), encoding="utf-8")

    def test_fresh_project_seeds_only_allowed_keys(self):
        workers = {"claude": {"account": "pilot"}, "codex": {"subscription_only": True}}
        ladders = {"codex": [{"model": "gpt-6.2-sol", "effort": effort} for effort in ("low", "medium")]}
        self.defaults({
            "workspace": {"allowed_hosts": ["manager.example"], "port_range": [9000, 9010], "port": 8765},
            "workers": workers,
            "routing": {"ladders": ladders, "profile": "unseeded"},
            "verification": {"profiles": {"standard": [{"argv": ["ignored"]}]}},
        })
        self.assertEqual(project.ensure_initialized(self.repo, "My project"),
                         {"repo": str(self.repo), "project": "My project"})
        config = policy.settings(self.repo)
        self.assertEqual(config["workspace"], policy.DEFAULT_PROJECT["workspace"] | {
            "allowed_hosts": ["manager.example"],
            "port_range": [9000, 9010],
        })
        self.assertEqual(config["routing"], {"ladders": ladders})
        self.assertEqual(config["workers"], workers)
        self.assertEqual(config["verification"], policy.DEFAULT_PROJECT["verification"])
        self.assertNotIn("verification_suggestion", config)

    def test_fresh_project_seeds_port_range_without_allowed_hosts(self):
        self.defaults({"workspace": {"port_range": [9000, 9010]}})
        project.ensure_initialized(self.repo)
        config = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(config["workspace"], policy.DEFAULT_PROJECT["workspace"] | {
            "port_range": [9000, 9010],
        })

    def test_project_defaults_omit_workspace_without_seedable_keys(self):
        self.defaults({"workspace": {"port": 9000}})
        self.assertNotIn("workspace", policy.project_defaults())
        project.ensure_initialized(self.repo)
        self.assertEqual(policy.settings(self.repo)["workspace"], policy.DEFAULT_PROJECT["workspace"])

    def test_reuse_preserves_project_name_and_config_even_if_policy_changes(self):
        project.init(self.repo, "Original")
        original = self.config.read_bytes()
        before = self.config.stat()
        self.defaults({"workspace": {"allowed_hosts": ["another.example"]}})
        self.assertEqual(project.ensure_initialized(self.repo, "New")["project"], "Original")
        self.assertEqual(self.config.read_bytes(), original)
        after = self.config.stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))

    def test_invalid_project_defaults(self):
        for defaults, field in (
            (None, r"project_defaults"),
            ({"workspace": {"allowed_hosts": "example"}}, r"project_defaults\.workspace\.allowed_hosts"),
            ({"workspace": {"port_range": [9000, 8000]}}, r"project_defaults\.workspace\.port_range"),
            ({"workers": {"codex": []}}, r"project_defaults\.workers\.codex"),
            ({"routing": {"ladders": {"claude": []}}}, r"project_defaults\.routing\.ladders"),
        ):
            with self.subTest(defaults=defaults):
                self.defaults(defaults)
                with self.assertRaisesRegex(ValueError, field):
                    project.ensure_initialized(self.repo)
                self.assertFalse(self.config.exists())
                self.assertFalse(self.config.with_name("state.sqlite3").exists())

    def test_retry_after_config_write_failure(self):
        self.defaults({"workers": {"claude": {"account": "pilot"}}})
        with patch.object(workspace, "atomic", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                project.ensure_initialized(self.repo)
        self.assertTrue(self.config.with_name("state.sqlite3").is_file())
        self.assertFalse(self.config.exists())
        self.assertEqual(project.ensure_initialized(self.repo)["project"], "repo")
        self.assertEqual(policy.settings(self.repo)["workers"], {"claude": {"account": "pilot"}})

    def test_retry_with_initialized_state_and_missing_config(self):
        project.init(self.repo, "Original")
        self.config.unlink()
        self.defaults({"workers": {"claude": {"account": "pilot"}}})
        self.assertEqual(project.ensure_initialized(self.repo, "New")["project"], "Original")
        self.assertEqual(policy.settings(self.repo)["workers"], {"claude": {"account": "pilot"}})

    def test_retry_with_existing_config_and_missing_state(self):
        self.config.parent.mkdir()
        explicit = {"workspace": {"allowed_hosts": []}, "verification": {"profiles": {}}}
        self.config.write_text(json.dumps(explicit), encoding="utf-8")
        self.defaults({"workspace": {"allowed_hosts": ["manager.example"]}, "workers": {"agy": {"account": "agy"}}})
        project.ensure_initialized(self.repo)
        config = policy.settings(self.repo)
        self.assertEqual(config["workspace"]["allowed_hosts"], [])
        self.assertEqual(config["verification"], explicit["verification"])
        self.assertEqual(config["workers"], {"agy": {"account": "agy"}})

    def test_concurrent_initializers_write_config_once(self):
        with patch.object(workspace, "atomic", wraps=workspace.atomic) as write:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda name: project.ensure_initialized(self.repo, name), ("First", "Second")))
            write.assert_called_once()
        self.assertEqual(results[0], results[1])

    def test_linked_worktree_points_to_manager_checkout(self):
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "--allow-empty", "-qm", "initial")
        worker = self.base / "worker"
        self.git("worktree", "add", "--detach", str(worker))
        with self.assertRaisesRegex(ValueError, "linked worktree.*manager checkout") as error:
            project.ensure_initialized(worker)
        self.assertIn(str(self.repo), str(error.exception))
        self.assertFalse((worker / ".agentrun").exists())

    def test_python_verification_is_only_suggested(self):
        (self.repo / "pyproject.toml").touch()
        tests = self.repo / "tests"
        tests.mkdir()
        (tests / "test_unapproved.py").write_text("raise RuntimeError('unapproved')\n", encoding="utf-8")
        self.assertEqual(project.ensure_initialized(tests)["repo"], str(self.repo))
        config = policy.settings(self.repo)
        self.assertEqual(config["verification_suggestion"]["argv"],
                         ["python3", "-m", "unittest", "discover", "-s", "tests", "-v"])
        self.assertEqual(config["verification"]["profiles"], {"standard": []})

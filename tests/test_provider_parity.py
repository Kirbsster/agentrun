"""Unit and opt-in live tests for cross-provider sandbox parity, reply parsing, and lifecycle teardown."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from agentrun import adapters, attempts, claim, lifecycle, project, routing


FAKE_GH = """
import json
import os
import pathlib
import subprocess
import sys

args = sys.argv[1:]
path = pathlib.Path(os.environ["FAKE_PR_FILE"])
prs = json.loads(path.read_text()) if path.exists() else {}
if args[:2] == ["pr", "list"]:
    branch = args[args.index("--head") + 1]
    print(json.dumps([prs[branch]] if branch in prs else []))
elif args[:2] == ["pr", "create"]:
    branch = args[args.index("--head") + 1]
    remote = os.environ["FAKE_REPO"]
    head = subprocess.check_output(["git", "-C", remote, "rev-parse", "refs/heads/" + branch], text=True).strip()
    body = pathlib.Path(args[args.index("--body-file") + 1]).read_text()
    prs[branch] = {
        "number": len(prs) + 1, "url": f"https://github.com/example/project/pull/{len(prs) + 1}",
        "body": body, "state": "OPEN", "isDraft": True,
        "headRefOid": head, "isCrossRepository": False,
        "headRefName": branch, "baseRefName": "main", "mergedAt": None,
    }
    path.write_text(json.dumps(prs))
    print(prs[branch]["url"])
elif args[:2] in (["pr", "view"], ["pr", "edit"], ["pr", "ready"], ["pr", "close"]):
    branch, pr = next((b, row) for b, row in prs.items() if row["number"] == int(args[2]))
    if args[1] == "view" and pr["state"] == "OPEN":
        remote = os.environ["FAKE_REPO"]
        ref = subprocess.run(["git", "-C", remote, "rev-parse", "refs/heads/" + branch],
                             capture_output=True, text=True)
        if ref.returncode == 0:
            pr["headRefOid"] = ref.stdout.strip()
    if args[1] == "view":
        print(json.dumps(pr))
    elif args[1] == "edit":
        pr["body"] = pathlib.Path(args[args.index("--body-file") + 1]).read_text()
    elif args[1] == "ready":
        pr["isDraft"] = False
    elif args[1] == "close":
        pr["state"] = "CLOSED"
    path.write_text(json.dumps(prs))
else:
    sys.exit(2)
"""


class ClaudeSandboxAndReportParityTests(unittest.TestCase):
    def test_claude_code_sandbox_settings_and_notebook_tool(self):
        route = {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "medium"}
        worktree = Path("/tmp/wt")
        cmd = adapters.command(
            route, worktree, Path("/tmp/logs"), "prompt", "code",
            {"sandbox": True, "allowed_tools": ["Bash(custom*)"]},
            common="/repo/.git", git_dir="/repo/.git/worktrees/wt",
        )
        tools = cmd[cmd.index("--tools") + 1]
        self.assertIn("NotebookEdit", tools)
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        sb = settings["sandbox"]
        self.assertTrue(sb["enabled"])
        self.assertTrue(sb["autoAllowBashIfSandboxed"])
        self.assertFalse(sb["allowUnsandboxedCommands"])
        self.assertTrue(sb["failIfUnavailable"])
        self.assertEqual(sb["filesystem"]["allowWrite"], ["/repo/.git/worktrees/wt", "/repo/.git"])
        self.assertTrue(sb["network"]["allowLocalBinding"])
        self.assertTrue(sb["network"]["allowAllUnixSockets"])
        self.assertIn("Edit(./**)", settings["permissions"]["allow"])
        self.assertIn("NotebookEdit", settings["permissions"]["allow"])
        self.assertIn("Bash(custom*)", settings["permissions"]["allow"])
        self.assertIn("Bash(git push*)", settings["permissions"]["deny"])
        self.assertIn("Bash(gh pr merge*)", settings["permissions"]["deny"])

    def test_claude_sandbox_preflight_and_validation(self):
        route = {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "medium"}
        with self.assertRaisesRegex(ValueError, r"workers\.claude\.sandbox"):
            adapters.command(route, Path("/tmp/wt"), Path("/tmp/logs"), "p", "code", {"sandbox": "yes"})
        with patch.object(adapters.shutil, "which", side_effect=lambda name: "/usr/bin/bwrap" if name == "bwrap" else None):
            with self.assertRaisesRegex(ValueError, r"socat"):
                adapters.preflight("claude", Path("/tmp"), profile={"sandbox": True})
            adapters.preflight("claude", Path("/tmp"), profile={"sandbox": False})
        with patch.object(adapters.shutil, "which", return_value="/usr/bin/ok"):
            adapters.preflight("claude", Path("/tmp"), profile={"sandbox": True})

    def test_report_probes_across_all_three_providers(self):
        snap = Path("/tmp/snapshot")
        art = Path("/tmp/artifact")

        # Codex: read-only snapshot + network enabled when report_probes=True
        codex_cmd = adapters.command(
            {"provider": "codex", "model": "gpt-6.2-sol", "effort": "medium"},
            art, art, "probe", "design", {"network": True, "report_probes": True}, source_root=snap,
        )
        self.assertIn(f'default_permissions="{adapters.CODEX_REPORT_PROFILE}"', codex_cmd)
        self.assertIn(f"permissions.{adapters.CODEX_REPORT_PROFILE}.network.enabled=true", codex_cmd)
        self.assertTrue(any('"/tmp/snapshot" = "read"' in arg for arg in codex_cmd))

        # Agy: command(*) allowed inside --sandbox with snapshot write denied
        agy_cmd = adapters.command(
            {"provider": "agy", "model": "gemini-4-neon-medium", "effort": "medium"},
            art, art, "probe", "review", {"report_probes": True}, source_root=snap,
        )
        self.assertIn("--sandbox", agy_cmd)
        self.assertIn("--dangerously-skip-permissions", agy_cmd)
        agy_perms = json.loads(agy_cmd[agy_cmd.index("--settings") + 1])["permissions"]
        self.assertNotIn("command(*)", agy_perms["deny"])
        self.assertIn("write_file(/tmp/snapshot)", agy_perms["deny"])
        self.assertEqual(agy_perms["allow"], ["read_file(/tmp/snapshot)"])

        # Claude: sandboxed Bash with denyWrite on snapshot
        claude_cmd = adapters.command(
            {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "medium"},
            art, art, "probe", "design", {"sandbox": True, "report_probes": True}, source_root=snap,
        )
        self.assertIn("Bash", claude_cmd[claude_cmd.index("--tools") + 1])
        self.assertEqual(claude_cmd[claude_cmd.index("--add-dir") + 1], "/tmp/snapshot")
        c_settings = json.loads(claude_cmd[claude_cmd.index("--settings") + 1])
        self.assertTrue(c_settings["sandbox"]["enabled"])
        self.assertEqual(c_settings["sandbox"]["filesystem"]["denyWrite"], ["/tmp/snapshot"])
        self.assertTrue(c_settings["sandbox"]["network"]["allowLocalBinding"])

    def test_routing_dispatch_options_for_report_probes(self):
        spec = {
            "id": "D1", "title": "Design with browser probe", "type": "design",
            "goal": "Probe UI", "milestone": "M1", "scope": "UI",
            "may_touch": [], "leave_alone": [], "docs": [], "depends_on": [],
            "acceptance": ["Run browser screenshot probe"], "required_tools": [],
            "complexity": 3, "allow_probes": True, "verification_profile": "report",
        }
        base_config = {
            "workers": {
                "codex": {"subscription_only": True, "network": True},
                "agy": {"subscription_only": True},
                "claude": {"subscription_only": True, "sandbox": False},
            },
            "verification": {"profiles": {"report": []}, "mandatory": []},
            "routing": {"ladders": {
                "codex": [{"model": "gpt-6.2-sol", "effort": "low"}, {"model": "gpt-6.2-sol", "effort": "medium"}],
                "agy": [{"model": "gemini-4-neon-low", "effort": "low"}, {"model": "gemini-4-neon-medium", "effort": "medium"}],
                "claude": [{"model": "claude-sonnet-5-5", "effort": "medium"}, {"model": "claude-opus-5-5", "effort": "medium"}],
            }},
        }
        evidence = {"eligible": [], "profile": None}
        checks, network = routing.dispatch_options(base_config, spec, None, False, evidence)
        self.assertTrue(network)
        by_provider = {c["route"]["provider"]: c["capability_error"] for c in checks}
        self.assertIsNone(by_provider["codex"])
        self.assertIsNone(by_provider["agy"])
        self.assertIn("Claude sandbox", by_provider["claude"])

        base_config["workers"]["claude"]["sandbox"] = True
        checks2, _ = routing.dispatch_options(base_config, spec, None, False, evidence)
        by_provider2 = {c["route"]["provider"]: c["capability_error"] for c in checks2}
        self.assertIsNone(by_provider2["claude"])


class ReplyAndScopeParityTests(unittest.TestCase):
    def test_multiline_unsure_bullets_parse_without_absorbing_trailing_prose(self):
        reply = (
            "COMMITS|PR: abc1234\n"
            "STATUS: done\n"
            "TESTS: fast 4032 passed, 0 failed, 1 skipped; browser skipped in sandbox\n"
            "UNSURE:\n"
            "- Loopback tests need runner verify\n"
            "- Optional docstring cleanup out of scope\n"
            "\n"
            "Trailing prose paragraph should not be captured.\n"
        )
        parsed = adapters.reply_fields(reply)
        self.assertEqual(parsed["UNSURE"], "Loopback tests need runner verify; Optional docstring cleanup out of scope")
        counts = adapters.test_counts(parsed["TESTS"])
        self.assertEqual(counts, {"fast": {"passed": 4032, "failed": 0, "skipped": 1}})

    def test_empty_unsure_still_fails(self):
        reply = "COMMITS|PR: abc1234\nSTATUS: done\nTESTS: none\nUNSURE:\n\nJust prose.\n"
        with self.assertRaisesRegex(ValueError, "Invalid worker reply field UNSURE"):
            adapters.reply_fields(reply)

    def test_glob_scope_intersection_avoids_false_directory_collisions(self):
        self.assertFalse(claim.scopes_intersect(["tests/*_browser.py"], ["tests/test_kinds.py"]))
        self.assertTrue(claim.scopes_intersect(["tests/*_browser.py"], ["tests/test_ui_browser.py"]))
        self.assertTrue(claim.scopes_intersect(["tests/*_browser.py"], ["tests/"]))
        self.assertTrue(claim.scopes_intersect(["tests/*_browser.py"], ["tests"]))
        self.assertFalse(claim.scopes_intersect(["tests/*_browser.py"], ["tests/*_unit.py"]))
        self.assertTrue(claim.scopes_intersect(["tests/*.py"], ["tests/*_browser.py"]))
        self.assertTrue(claim.scopes_intersect(["src/**"], ["src/pkg/mod.py"]))


class LifecycleAndWorkflowTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name)
        self.repo = root / "project"
        self.origin = root / "origin.git"
        self.pull_requests = root / "pull-requests.json"
        self.repo.mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        fake_gh = bin_dir / "gh"
        fake_gh.write_text(f"#!{sys.executable}\n{FAKE_GH}")
        fake_gh.chmod(0o700)
        self.env = dict(
            os.environ,
            PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            FAKE_PR_FILE=str(self.pull_requests),
            FAKE_REPO=str(self.origin),
            XDG_STATE_HOME=str(root / "global"),
            PYTHONDONTWRITEBYTECODE="1",
        )
        self.git("init", "-q", "--bare", str(self.origin))
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Parity Test")
        self.git("config", "user.email", "parity@example.invalid")
        self.git("commit", "-qm", "initial", "--allow-empty")
        origin_url = "https://github.com/example/project.git"
        self.git("config", f"url.{self.origin}.insteadOf", origin_url)
        self.git("remote", "add", "origin", origin_url)
        self.git("push", "-q", "origin", "main")
        self.cli("init", "--repo", str(self.repo))
        (self.repo / ".agentrun/config.json").write_text(json.dumps({
            "workers": {
                "agy": {"account": "agy-acct", "subscription_only": True},
                "codex": {"account": "codex-acct", "subscription_only": True},
                "claude": {"account": "pilot", "subscription_only": True},
            },
            "routing": {"ladders": {
                "agy": [
                    {"model": "gemini-4-neon-low", "effort": "low"},
                    {"model": "gemini-4-neon-medium", "effort": "medium"},
                ],
            }},
            "verification": {
                "profiles": {"standard": [{"id": "unit", "argv": [sys.executable, "-c", "pass"]}]},
            },
        }))

    def git(self, *args, cwd=None):
        return subprocess.check_output(("git", *args), cwd=cwd or self.repo, env=self.env, text=True).strip()

    def cli(self, *args, code=0):
        run = subprocess.run(
            [sys.executable, "-B", "-m", "agentrun", *args, "--json"],
            env=self.env, text=True, capture_output=True, check=False,
        )
        self.assertEqual(run.returncode, code, run.stderr or run.stdout)
        return json.loads(run.stdout)

    def add_job(self, job, *, kind="code", may_touch=None, depends_on=None):
        spec = {
            "id": job, "title": f"Job {job}", "type": kind, "goal": "Goal",
            "milestone": "M1", "scope": "Scope",
            "may_touch": may_touch if may_touch is not None else (["src/a.py"] if kind == "code" else []),
            "depends_on": depends_on or [],
            "acceptance": ["Tests pass"],
        }
        path = self.repo.parent / f"{job}.json"
        path.write_text(json.dumps(spec))
        self.cli("plan", "--repo", str(self.repo), "add", str(path))
        return path, spec

    def test_plan_edit_preserves_route_and_pin_and_off_ladder_warns(self):
        path, spec = self.add_job("P1")
        routed = self.cli(
            "route", "--repo", str(self.repo), "P1",
            "--provider", "agy", "--model", "neon-typo", "--effort", "low",
            "--reason", "Typo test", "--pin",
        )
        self.assertFalse(routed["on_ladder"])
        self.assertIn("not on routing.ladders.agy", routed["warning"])

        spec["goal"] = "Updated goal"
        path.write_text(json.dumps(spec))
        self.cli("plan", "--repo", str(self.repo), "edit", str(path))
        status = self.cli("status", "--repo", str(self.repo))
        job = status["jobs"][0]
        self.assertEqual(job["state"], "planned")
        self.assertEqual(job["route"]["model"], "neon-typo")
        self.assertTrue(job["route"]["pinned"])

    def test_unclaim_and_plan_remove_lifecycle(self):
        self.add_job("U1", may_touch=["src/a.py"])
        self.add_job("U2", may_touch=["src/a.py"], depends_on=["U1"])
        self.cli("brief", "--repo", str(self.repo), "U1")
        claimed = self.cli("claim", "--repo", str(self.repo), "U1")
        worktree = Path(claimed["worktree"])
        self.assertTrue(worktree.is_dir())

        # plan remove refuses claimed job and job with dependents.
        self.assertIn("Unclaim", self.cli("plan", "--repo", str(self.repo), "remove", "U1", code=1)["error"])

        # Add a local commit; unclaim refuses without --force.
        (worktree / "src").mkdir()
        (worktree / "src/a.py").write_text("x = 1\n")
        self.git("add", "src/a.py", cwd=worktree)
        self.git("commit", "-qm", "local work", cwd=worktree)
        self.assertIn("--force", self.cli("unclaim", "--repo", str(self.repo), "U1", code=1)["error"])

        # unclaim --force discards worktree, local/remote branches, closes PR, clears claim.
        unclaimed = self.cli("unclaim", "--repo", str(self.repo), "U1", "--force")
        self.assertEqual(unclaimed["state"], "planned")
        self.assertFalse(worktree.exists())
        self.assertEqual(unclaimed["cleanup"]["pr"]["status"], "closed")
        self.assertEqual(unclaimed["cleanup"]["remote_branch"]["status"], "removed")

        # Still refuses plan remove while U2 depends on U1.
        self.assertIn("U2", self.cli("plan", "--repo", str(self.repo), "remove", "U1", code=1)["error"])
        self.cli("plan", "--repo", str(self.repo), "remove", "U2")
        self.cli("plan", "--repo", str(self.repo), "remove", "U1")
        self.assertEqual(self.cli("status", "--repo", str(self.repo))["jobs"], [])

    def test_verify_override_rescues_failed_blocked_attempt_with_commit(self):
        self.add_job("B1", may_touch=["src/a.py"])
        self.cli("route", "--repo", str(self.repo), "B1",
                 "--provider", "claude", "--model", "claude-sonnet-5-5", "--effort", "medium", "--reason", "Test")
        self.cli("brief", "--repo", str(self.repo), "B1")
        claimed = self.cli("claim", "--repo", str(self.repo), "B1")
        worktree = Path(claimed["worktree"])
        (worktree / "src").mkdir()
        (worktree / "src/a.py").write_text("ok = True\n")
        self.git("add", "src/a.py", cwd=worktree)
        self.git("commit", "-qm", "committed before blocked", cwd=worktree)

        old_xdg = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = self.env["XDG_STATE_HOME"]
        try:
            now = time.time()
            attempt_id = "attempt-blocked-b1"
            result = {
                "attempt": attempt_id, "job": "B1", "state": "failed", "execution_state": "exited",
                "provider_error": "permission_or_auth", "permission_denials": ["Bash"],
                "reply": {"COMMITS|PR": "local", "STATUS": "blocked", "TESTS": "none", "UNSURE": "bash denied"},
            }
            with closing(attempts.connect(self.repo)) as db, db:
                db.execute("""
                    INSERT INTO attempts (id, repo, job, provider, account, route, profile, brief_version,
                                          state, created, deadline, reserve, exit_code, finished, result)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    attempt_id, str(self.repo.resolve()), "B1", "claude", "pilot",
                    json.dumps({"provider": "claude", "model": "claude-sonnet-5-5", "effort": "medium"}),
                    json.dumps({"mode": "dispatch"}), 1, "exited", now - 2, now + 60, 0, 0, now,
                    json.dumps(result),
                ))
                db.execute("UPDATE project.jobs SET state = 'failed' WHERE id = 'B1'")
        finally:
            if old_xdg is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = old_xdg

        verified = self.cli("verify", "--repo", str(self.repo), "B1",
                            "--override-worker-status", "work committed before bash denial")
        self.assertEqual(verified["status"], "pass")
        self.assertTrue(verified["worker_status_overridden"])

    def test_quota_defaults_to_configured_provider_account(self):
        report = self.cli("quota", "--repo", str(self.repo), "--provider", "agy")
        self.assertEqual(report["account"], "agy-acct")


class LiveProviderParityTests(unittest.TestCase):
    def test_live_codex_report_probe_sandbox(self):
        if os.environ.get("AGENTRUN_LIVE_CODEX_SANDBOX") != "1":
            self.skipTest("requires AGENTRUN_LIVE_CODEX_SANDBOX=1")
        if shutil.which("codex") is None:
            self.skipTest("requires codex CLI on PATH")
        with tempfile.TemporaryDirectory(prefix="agentrun-live-codex-rep-") as tmp:
            root = Path(tmp)
            snap = root / "snap"
            art = root / "art"
            codex_home = root / "codex-home"
            snap.mkdir()
            art.mkdir()
            codex_home.mkdir()
            (snap / "README.txt").write_text("snap-content\n", encoding="utf-8")
            overrides = adapters.codex_report_permission_overrides(snap, network=True)
            script = (
                "import socket\n"
                "from pathlib import Path\n"
                f"assert Path({str(snap)!r}, 'README.txt').read_text().strip() == 'snap-content'\n"
                "Path('report.md').write_text('ok\\n')\n"
                "s = socket.socket()\n"
                "s.bind(('127.0.0.1', 0))\n"
                "s.close()\n"
                "try:\n"
                f"    Path({str(snap)!r}, 'bad.txt').write_text('x')\n"
                "    raise SystemExit(1)\n"
                "except OSError:\n"
                "    pass\n"
            )
            cmd = [
                "codex", "sandbox", "-C", str(art), "-P", adapters.CODEX_REPORT_PROFILE,
                *overrides, "--", "python3", "-B", "-c", script,
            ]
            res = subprocess.run(cmd, cwd=art, env=dict(os.environ, CODEX_HOME=str(codex_home)),
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual((art / "report.md").read_text(encoding="utf-8"), "ok\n")
            self.assertFalse((snap / "bad.txt").exists())


if __name__ == "__main__":
    unittest.main()

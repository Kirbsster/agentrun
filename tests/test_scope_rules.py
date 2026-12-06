import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from agentrun import attempts, project


FAKE_GH = """
import json
import os
import pathlib
import subprocess
import sys

args = sys.argv[1:]
path = pathlib.Path(os.environ["FAKE_PR_FILE"])
prs = json.loads(path.read_text()) if path.exists() else {}
assert args[args.index("--repo") + 1] == "example/project"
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
elif args[:2] in (["pr", "view"], ["pr", "edit"], ["pr", "ready"]):
    branch, pr = next((branch, row) for branch, row in prs.items() if row["number"] == int(args[2]))
    if args[1] == "view" and pr["state"] == "OPEN":
        remote = os.environ["FAKE_REPO"]
        pr["headRefOid"] = subprocess.check_output(["git", "-C", remote, "rev-parse", "refs/heads/" + branch], text=True).strip()
    if args[1] == "view":
        print(json.dumps(pr))
    if args[1] == "edit":
        pr["body"] = pathlib.Path(args[args.index("--body-file") + 1]).read_text()
    if args[1] == "ready":
        pr["isDraft"] = False
    path.write_text(json.dumps(prs))
else:
    sys.exit(2)
"""


class ScopeRulesAndOverrideTests(unittest.TestCase):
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
        self.git("config", "user.name", "Scope Test")
        self.git("config", "user.email", "scope@example.invalid")
        self.git("commit", "-qm", "initial", "--allow-empty")
        origin_url = "https://github.com/example/project.git"
        self.git("config", f"url.{self.origin}.insteadOf", origin_url)
        self.git("remote", "add", "origin", origin_url)
        self.git("push", "-q", "origin", "main")
        self.cli("init", "--repo", str(self.repo))

    def git(self, *args, cwd=None):
        return subprocess.check_output(("git", *args), cwd=cwd or self.repo, env=self.env, text=True).strip()

    def cli(self, *args, code=0):
        run = subprocess.run(
            [sys.executable, "-B", "-m", "agentrun", *args, "--json"],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(run.returncode, code, run.stderr or run.stdout)
        return json.loads(run.stdout)

    def plan_route_brief(self, job, *, kind="code", may_touch=None, leave_alone=None):
        spec = self.repo.parent / f"{job}.json"
        spec.write_text(json.dumps({
            "id": job, "title": f"Job {job}", "type": kind, "goal": "Implement scoped change",
            "milestone": "M1", "scope": "Scoped module",
            "may_touch": may_touch if may_touch is not None else (["src/a.py"] if kind == "code" else []),
            "leave_alone": leave_alone if leave_alone is not None else ["README.md"],
            "acceptance": ["Unit tests pass"],
        }))
        args = ("--repo", str(self.repo))
        self.cli("plan", *args, "add", str(spec))
        self.cli("route", *args, job, "--provider", "codex", "--model", "gpt-6.2-sol",
                 "--effort", "low", "--reason", "Test")
        return self.cli("brief", *args, job, "--show")

    def configure_verification(self, argv):
        (self.repo / ".agentrun/config.json").write_text(json.dumps({
            "workers": {"codex": {"subscription_only": True, "refresh_quota": False}},
            "verification": {"profiles": {"standard": [{"id": "unit", "argv": argv}]}},
        }))

    def record_returned_attempt(self, job, status_text):
        old_xdg = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = self.env["XDG_STATE_HOME"]
        try:
            now = time.time()
            attempt_id = f"attempt-{job}-{int(now * 1000)}"
            result = {
                "attempt": attempt_id, "job": job, "state": "returned", "execution_state": "exited",
                "provider_error": None, "usage": None, "elapsed_seconds": 1.0,
                "reply": {
                    "COMMITS|PR": "local",
                    "STATUS": status_text,
                    "TESTS": "none",
                    "UNSURE": "sandbox blocked socket tests",
                },
            }
            with closing(attempts.connect(self.repo)) as db, db:
                db.execute("""
                    INSERT INTO attempts (id, repo, job, provider, account, route, profile, brief_version,
                                          state, created, deadline, reserve, exit_code, finished, result)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    attempt_id, str(self.repo.resolve()), job, "codex", "codex",
                    json.dumps({"provider": "codex", "model": "gpt-6.2-sol", "effort": "low"}),
                    json.dumps({"mode": "dispatch"}), 1, "exited", now - 2, now + 60, 0, 0, now,
                    json.dumps(result),
                ))
                db.execute("UPDATE project.jobs SET state = 'returned' WHERE id = ?", (job,))
        finally:
            if old_xdg is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = old_xdg

    def test_code_and_report_briefs_include_scope_rules(self):
        code_brief = self.plan_route_brief("CODE1", kind="code")["content"]
        leave_idx = code_brief.index("## Leave alone")
        scope_idx = code_brief.index("## Scope rules")
        accept_idx = code_brief.index("## Acceptance checks")
        self.assertLess(leave_idx, scope_idx)
        self.assertLess(scope_idx, accept_idx)

        section = code_brief[scope_idx:accept_idx]
        self.assertIn("read any file", section.lower())
        self.assertIn("May touch", section)
        self.assertIn("Never edit", section)
        self.assertIn("Leave alone", section)
        self.assertIn("UNSURE", section)
        self.assertIn("sandbox", section.lower())
        self.assertIn("not blockers", section.lower())
        self.assertIn("outside the sandbox", section.lower())
        self.assertIn("Always commit completed in-scope work before replying", section)
        self.assertIn("STATUS blocked or failed only when the acceptance checks cannot be met inside scope at all", section)

        report_brief = self.plan_route_brief("REP1", kind="investigation")["content"]
        r_leave = report_brief.index("## Leave alone")
        r_scope = report_brief.index("## Scope rules")
        r_accept = report_brief.index("## Acceptance checks")
        self.assertLess(r_leave, r_scope)
        self.assertLess(r_scope, r_accept)

        r_section = report_brief[r_scope:r_accept]
        self.assertIn("read any file", r_section.lower())
        self.assertIn("Never edit", r_section)
        self.assertIn("Leave alone", r_section)
        self.assertIn("UNSURE", r_section)
        self.assertIn("sandbox", r_section.lower())
        self.assertIn("STATUS blocked or failed only when the acceptance checks cannot be met inside scope at all", r_section)
        self.assertNotIn("commit", r_section.lower())

    def test_followup_reminder_matches_scope_rules(self):
        self.plan_route_brief("F1", kind="code")
        claimed = self.cli("claim", "--repo", str(self.repo), "F1")
        self.plan_route_brief("R1", kind="review")
        r_claimed = self.cli("claim", "--repo", str(self.repo), "R1")

        old_xdg = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = self.env["XDG_STATE_HOME"]
        try:
            now = time.time()
            with closing(attempts.connect(self.repo)) as db, db:
                for job, claim_info, aid in (("F1", claimed, "follow-code"), ("R1", r_claimed, "follow-report")):
                    db.execute("""
                        INSERT INTO attempts (id, repo, job, provider, account, route, profile, brief_version,
                                              state, created, deadline, reserve)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        aid, str(self.repo.resolve()), job, "codex", "codex",
                        json.dumps({"provider": "codex", "model": "gpt-6.2-sol", "effort": "low"}),
                        json.dumps({
                            "mode": "followup", "note": "Fix edge case", "session": "sess-1",
                            "start_head": claim_info["head"],
                        }),
                        1, "queued", now, now + 60, 0,
                    ))
                    row = attempts.item(db, aid)
                    attempts.payload(self.repo.resolve(), db, row)
            code_prompt = (attempts.private_directory(self.repo.resolve(), "follow-code") / "brief.md").read_text()
            report_prompt = (attempts.private_directory(self.repo.resolve(), "follow-report") / "brief.md").read_text()
            self.assertIn("Commit completed in-scope work before replying", code_prompt)
            self.assertIn("UNSURE", code_prompt)
            self.assertIn("Finish report.md", report_prompt)
            self.assertNotIn("Commit completed in-scope work", report_prompt)
        finally:
            if old_xdg is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = old_xdg

    def test_verify_override_passes_blocked_worker_and_ready_accepts_it(self):
        self.plan_route_brief("OVR1", kind="code", may_touch=["src/a.py"], leave_alone=["README.md"])
        args = ("--repo", str(self.repo), "OVR1")
        claimed = self.cli("claim", *args)
        worktree = Path(claimed["worktree"])
        (worktree / "src").mkdir()
        (worktree / "src/a.py").write_text("value = 42\n")
        self.git("add", "src/a.py", cwd=worktree)
        self.git("commit", "-qm", "in-scope change", cwd=worktree)
        self.configure_verification([
            sys.executable, "-c",
            "from pathlib import Path; assert Path('src/a.py').read_text() == 'value = 42\\n'",
        ])
        self.record_returned_attempt("OVR1", "blocked")

        # Without override, verify fails and does not run tests.
        failed = self.cli("verify", *args, code=1)
        self.assertEqual(failed["status"], "fail")
        self.assertFalse(failed["worker_reported_success"])
        self.assertFalse(failed["worker_status_overridden"])
        self.assertIsNone(failed["worker_status_override_reason"])
        self.assertEqual(failed["tests"], [])

        # Empty override reason is rejected.
        empty = self.cli("verify", *args, "--override-worker-status", "   ", code=1)
        self.assertIn("empty", empty["error"].lower())

        # With override, verify runs tests and passes, recording the override details.
        passed = self.cli("verify", *args, "--override-worker-status", "sandbox blocked socket tests")
        self.assertEqual(passed["status"], "pass")
        self.assertFalse(passed["worker_reported_success"])
        self.assertTrue(passed["worker_status_overridden"])
        self.assertEqual(passed["worker_status_override_reason"], "sandbox blocked socket tests")
        self.assertEqual(len(passed["tests"]), 1)
        self.assertEqual(passed["tests"][0]["status"], "pass")

        # ready() accepts the passing overridden report unchanged.
        ready = self.cli("ready", *args)
        self.assertEqual(ready["state"], "ready")
        self.assertEqual(ready["head"], passed["head"])

    def test_verify_override_does_not_bypass_failing_test_scope_or_dirty_worktree(self):
        # 1. Failing test
        self.plan_route_brief("FAILTEST", kind="code", may_touch=["src/a.py"], leave_alone=["README.md"])
        args = ("--repo", str(self.repo), "FAILTEST")
        claimed = self.cli("claim", *args)
        worktree = Path(claimed["worktree"])
        (worktree / "src").mkdir()
        (worktree / "src/a.py").write_text("value = 1\n")
        self.git("add", "src/a.py", cwd=worktree)
        self.git("commit", "-qm", "broken change", cwd=worktree)
        self.configure_verification([
            sys.executable, "-c",
            "from pathlib import Path; assert not Path('src/a.py').exists()",
        ])
        self.record_returned_attempt("FAILTEST", "blocked")

        report = self.cli("verify", *args, "--override-worker-status", "override reason", code=1)
        self.assertEqual(report["status"], "fail")
        self.assertFalse(report["worker_reported_success"])
        self.assertTrue(report["worker_status_overridden"])
        self.assertEqual(report["worker_status_override_reason"], "override reason")
        self.assertEqual(report["tests"][0]["status"], "fail")

        # 2. Dirty worktree (on same job, now with passing test command)
        self.configure_verification([sys.executable, "-c", "pass"])
        (worktree / "untracked.txt").write_text("dirty\n")
        dirty_report = self.cli("verify", *args, "--override-worker-status", "override reason", code=1)
        self.assertEqual(dirty_report["status"], "fail")
        self.assertFalse(dirty_report["clean"])
        self.assertEqual(dirty_report["tests"], [])
        (worktree / "untracked.txt").unlink()

        # 3. Scope violation (edit leave_alone / outside may_touch)
        (worktree / "README.md").write_text("out of scope edit\n")
        self.git("add", "README.md", cwd=worktree)
        self.git("commit", "-qm", "scope violation", cwd=worktree)
        scope_report = self.cli("verify", *args, "--override-worker-status", "override reason", code=1)
        self.assertEqual(scope_report["status"], "fail")
        self.assertIn("README.md", scope_report["scope_violations"])
        self.assertEqual(scope_report["tests"], [])


if __name__ == "__main__":
    unittest.main()

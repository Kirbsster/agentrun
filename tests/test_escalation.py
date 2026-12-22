import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agentrun import routing


AGY_LADDER = [
    {"model": "gemini-4-neon-low", "effort": "low"},
    {"model": "gemini-4-neon-medium", "effort": "medium"},
    {"model": "gemini-4-neon-high", "effort": "high"},
]
CODEX_LADDER = [
    {"model": "gpt-6.2-sol", "effort": "low"},
    {"model": "gpt-6.2-sol", "effort": "medium"},
    {"model": "gpt-6.2-sol", "effort": "high"},
]


class EscalationTests(unittest.TestCase):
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
        fake_gh.write_text(f"#!{sys.executable}\n" + """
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
    prs[branch] = {"number": len(prs) + 1, "url": f"https://github.com/example/project/pull/{len(prs) + 1}",
                   "body": body, "state": "OPEN", "isDraft": True,
                   "headRefOid": head, "isCrossRepository": False,
                   "headRefName": branch, "baseRefName": "main", "mergedAt": None}
    path.write_text(json.dumps(prs))
    print(prs[branch]["url"])
elif args[:2] in (["pr", "view"], ["pr", "edit"], ["pr", "ready"]):
    branch, pr = next((b, row) for b, row in prs.items() if row["number"] == int(args[2]))
    if args[1] == "view":
        print(json.dumps(pr))
    if args[1] == "edit":
        pr["body"] = pathlib.Path(args[args.index("--body-file") + 1]).read_text()
    if args[1] == "ready":
        pr["isDraft"] = False
    path.write_text(json.dumps(prs))
else:
    sys.exit(2)
""")
        fake_gh.chmod(0o700)

        fake_agy = bin_dir / "agy"
        fake_agy.write_text(f"#!{sys.executable}\n" + """
import json
import os
import pathlib
import subprocess
import sys

args = sys.argv[1:]
if args == ["--version"]:
    print("agy 1.0.0")
    sys.exit(0)
model = args[args.index("--model") + 1] if "--model" in args else "unknown"
effort = args[args.index("--effort") + 1] if "--effort" in args else "unknown"
conversation = args[args.index("--conversation") + 1] if "--conversation" in args else None
session_id = conversation or f"agy-{os.getpid()}"
print(json.dumps({
    "type": "init",
    "init": {"conversation_id": session_id, "model": model, "resumed": conversation},
}), flush=True)

target = pathlib.Path("src/a.py")
target.parent.mkdir(exist_ok=True)
if model == "gemini-4-neon-low":
    target.write_text("stage = 'low-partial'\\n")
    if subprocess.check_output(["git", "status", "--porcelain"]):
        subprocess.run(["git", "add", str(target)], check=True)
        subprocess.run(["git", "commit", "-qm", "low-tier partial commit"], check=True)
    print(json.dumps({
        "type": "result",
        "result": {
            "conversation_id": session_id,
            "model": model,
            "status": "ERROR",
            "error": "low tier failed",
            "response": "COMMITS|PR: local\\nSTATUS: failed\\nTESTS: unit 0 passed 1 failed\\nUNSURE: needs higher tier\\n",
            "usage": {"input_tokens": 100, "output_tokens": 20},
        },
    }), flush=True)
    sys.exit(1)

existing = target.read_text() if target.exists() else ""
target.write_text(existing + f"resolved_by = '{model}/{effort}'\\n")
if subprocess.check_output(["git", "status", "--porcelain"]):
    subprocess.run(["git", "add", str(target)], check=True)
    subprocess.run(["git", "commit", "-qm", f"completed by {model}"], check=True)
print(json.dumps({
    "type": "result",
    "result": {
        "conversation_id": session_id,
        "model": model,
        "status": "SUCCESS",
        "response": "COMMITS|PR: local\\nSTATUS: done\\nTESTS: unit 1 passed\\nUNSURE: none\\n",
        "usage": {"input_tokens": 200, "output_tokens": 40},
    },
}), flush=True)
""")
        fake_agy.chmod(0o700)

        fake_codex = bin_dir / "codex"
        fake_codex.write_text(f"#!{sys.executable}\n" + """
import json
import os
import pathlib
import subprocess
import sys

args = sys.argv[1:]
if args == ["login", "status"]:
    print("Logged in using ChatGPT")
    sys.exit(0)
if args == ["--version"]:
    print("codex-cli 1.2.3")
    sys.exit(0)
if args == ["sandbox", "--", "/bin/true"]:
    sys.exit(0)
resume = args[args.index("resume") + 1] if "resume" in args[:-1] else None
print(json.dumps({"type": "thread.started", "thread_id": resume or f"codex-{os.getpid()}"}), flush=True)
target = pathlib.Path("src/a.py")
target.parent.mkdir(exist_ok=True)
target.write_text("value = 1\\n")
if subprocess.check_output(["git", "status", "--porcelain"]):
    subprocess.run(["git", "add", str(target)], check=True)
    subprocess.run(["git", "commit", "-qm", "codex commit"], check=True)
pathlib.Path(args[args.index("-o") + 1]).write_text("COMMITS|PR: local\\nSTATUS: done\\nTESTS: unit 1 passed\\nUNSURE: none\\n")
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}))
""")
        fake_codex.chmod(0o700)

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
        self.git("config", "user.name", "Escalation Test")
        self.git("config", "user.email", "escalation@example.invalid")
        self.git("commit", "-qm", "initial", "--allow-empty")
        origin_url = "https://github.com/example/project.git"
        self.git("config", f"url.{self.origin}.insteadOf", origin_url)
        self.git("remote", "add", "origin", origin_url)
        self.git("push", "-q", "origin", "main")
        self.cli("init", "--repo", str(self.repo))
        self.configure()

    def git(self, *args, cwd=None):
        return subprocess.check_output(("git", *args), cwd=cwd or self.repo, env=self.env, text=True).strip()

    def cli(self, *args, code=0):
        run = subprocess.run(
            [sys.executable, "-B", "-m", "agentrun", *args, "--json"],
            env=self.env, text=True, capture_output=True, check=False,
        )
        self.assertEqual(run.returncode, code, run.stderr or run.stdout)
        return json.loads(run.stdout)

    def configure(self, *, ladders=None, candidates=None):
        config = {
            "workers": {
                "agy": {"subscription_only": True, "refresh_quota": False},
                "codex": {"subscription_only": True, "refresh_quota": False},
            },
            "verification": {"profiles": {"standard": []}, "allow_empty": True},
        }
        routing_cfg = {}
        if ladders is not None:
            routing_cfg["ladders"] = ladders
        else:
            routing_cfg["ladders"] = {"agy": AGY_LADDER, "codex": CODEX_LADDER}
        if candidates is not None:
            routing_cfg["candidates"] = candidates
        config["routing"] = routing_cfg
        (self.repo / ".agentrun/config.json").write_text(json.dumps(config))

    def prepare_job(self, job, *, provider="agy", model="gemini-4-neon-low", effort="low",
                    attempt_limit=1, escalation_limit=None, scope=None, leave_alone=None):
        spec = {
            "id": job, "title": "Escalation test job", "type": "code",
            "goal": "Implement and verify escalation", "milestone": "M1",
            "scope": "src/a.py", "may_touch": scope or ["src/a.py"],
            "acceptance": ["Tests pass"], "attempt_limit": attempt_limit,
        }
        if escalation_limit is not None:
            spec["escalation_limit"] = escalation_limit
        if leave_alone is not None:
            spec["leave_alone"] = leave_alone
        spec_path = self.repo.parent / f"{job}.json"
        spec_path.write_text(json.dumps(spec))
        args = ("--repo", str(self.repo))
        self.cli("plan", *args, "add", str(spec_path))
        self.cli("route", *args, job, "--provider", provider, "--model", model,
                 "--effort", effort, "--reason", "Start low")
        self.cli("brief", *args, job)
        return self.cli("claim", *args, job)

    def test_ladders_validation_rejects_invalid_configurations(self):
        self.assertEqual(routing.ladders({"routing": {"ladders": {"agy": AGY_LADDER}}}), {"agy": AGY_LADDER})
        self.assertEqual(routing.ladders({"routing": {}}), {})

        invalid_cases = [
            ({"routing": {"ladders": []}}, "must be an object"),
            ({"routing": {"ladders": {"unknown": AGY_LADDER}}}, "Unknown provider"),
            ({"routing": {"ladders": {"agy": [{"model": "gemini-4-neon-low", "effort": "low"}]}}}, "at least two tiers"),
            ({"routing": {"ladders": {"agy": [
                {"model": "bad model", "effort": "low"},
                {"model": "gemini-4-neon-medium", "effort": "medium"},
            ]}}}, "valid model and effort"),
            ({"routing": {"ladders": {"agy": [
                {"model": "gemini-4-neon-low", "effort": "bad.effort"},
                {"model": "gemini-4-neon-medium", "effort": "medium"},
            ]}}}, "valid model and effort"),
            ({"routing": {"ladders": {"codex": [
                {"model": "gpt-6.2-sol", "effort": "low"},
                {"model": "gpt-6.2-sol", "effort": "low"},
            ]}}}, "Duplicate tier"),
        ]
        for config, expected in invalid_cases:
            with self.subTest(expected=expected, config=config):
                with self.assertRaisesRegex(ValueError, expected):
                    routing.ladders(config)

    def test_escalate_from_failed_low_tier_keeps_commit_and_updates_brief(self):
        claimed = self.prepare_job("E1", attempt_limit=1)
        worktree = Path(claimed["worktree"])
        args = ("--repo", str(self.repo), "E1")

        first_attempt = self.cli("dispatch", *args, "--override-quota", "Fixture")
        self.assertEqual(first_attempt["brief_version"], 1)
        self.cli("wait", *args, "--timeout", "10")
        first_collected = self.cli("collect", *args)
        self.assertEqual(first_collected["state"], "failed")
        low_commit = self.git("rev-parse", "HEAD", cwd=worktree)
        self.assertIn("low-tier partial commit", self.git("log", "-1", "--pretty=%s", cwd=worktree))

        # Ordinary retry is blocked by attempt_limit=1.
        blocked_retry = self.cli("retry", *args, "--reason", "Try again", "--override-quota", "Fixture", code=1)
        self.assertIn("attempt limit", blocked_retry["error"])

        # Escalation succeeds on neon-medium using escalation_limit (default 1).
        reason = "Low tier failed after partial commit"
        escalated = self.cli("escalate", *args, "--reason", reason, "--override-quota", "Fixture")
        self.assertEqual(escalated["requested_model"], "gemini-4-neon-medium")
        self.assertEqual(escalated["effort"], "medium")
        self.assertEqual(escalated["mode"], "escalate")
        self.assertEqual(escalated["brief_version"], 2)
        self.assertEqual(escalated["prior_attempt"], first_attempt["id"])

        self.cli("wait", *args, "--timeout", "10")
        second_collected = self.cli("collect", *args)
        self.assertEqual(second_collected["state"], "returned")
        self.assertNotEqual(second_collected["session_id"], first_collected["session_id"])

        # Fresh session: agy did not receive --conversation.
        stdout_lines = self.cli("logs", *args, "--stream", "stdout.jsonl")
        self.assertIsNone(json.loads(stdout_lines[0])["init"]["resumed"])

        # Prior commit is preserved in the same claim worktree.
        log_hashes = self.git("rev-list", "HEAD", cwd=worktree).splitlines()
        self.assertIn(low_commit, log_hashes)
        self.assertIn("stage = 'low-partial'", (worktree / "src/a.py").read_text())
        self.assertIn("resolved_by = 'gemini-4-neon-medium/medium'", (worktree / "src/a.py").read_text())

        # Brief version incremented in DB and names the new tier.
        with sqlite3.connect(self.repo / ".agentrun/state.sqlite3") as db:
            brief_row = db.execute(
                "SELECT version, content FROM briefs WHERE job_id = 'E1' ORDER BY version DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(brief_row[0], 2)
        self.assertIn("Worker: agy / gemini-4-neon-medium / medium", brief_row[1])

        # Attempt brief includes the new tier, lower-tier note, reason, and inspect-prior-changes instruction.
        attempt_brief = (self.repo / ".agentrun/logs" / escalated["id"] / "brief.md").read_text()
        self.assertIn("Worker: agy / gemini-4-neon-medium / medium", attempt_brief)
        self.assertIn("lower tier", attempt_brief.lower())
        self.assertIn(reason, attempt_brief)
        self.assertIn("Inspect all prior changes before editing", attempt_brief)

    def test_escalation_refusals_and_separate_budgets(self):
        # 1. Refuses before previous attempt is collected.
        self.prepare_job("UNCOL", attempt_limit=1, scope=["src/a.py"])
        args = ("--repo", str(self.repo), "UNCOL")
        self.cli("dispatch", *args, "--override-quota", "Fixture")
        self.cli("wait", *args, "--timeout", "10")
        # The supervisor collects on exit; reset that to test the uncollected refusal.
        shared = Path(self.env["XDG_STATE_HOME"]) / "agentrun/quota.sqlite3"
        with sqlite3.connect(shared) as db:
            db.execute("UPDATE attempts SET result = NULL WHERE job = 'UNCOL'")
        with sqlite3.connect(self.repo / ".agentrun/state.sqlite3") as db:
            db.execute("UPDATE jobs SET state = 'running' WHERE id = 'UNCOL'")
        uncollected = self.cli("escalate", *args, "--reason", "Too early", "--override-quota", "Fixture", code=1)
        self.assertIn("Collect", uncollected["error"])
        self.cli("collect", *args)

        # 2. Refuses when route is not on a ladder.
        self.prepare_job("OFF", provider="agy", model="gemini-4-other", effort="low", scope=["src/b.py"])
        off_args = ("--repo", str(self.repo), "OFF")
        self.cli("dispatch", *off_args, "--override-quota", "Fixture")
        self.cli("wait", *off_args, "--timeout", "10")
        self.cli("collect", *off_args)
        off_err = self.cli("escalate", *off_args, "--reason", "Not on ladder", "--override-quota", "Fixture", code=1)
        self.assertIn("not on the agy ladder", off_err["error"])

        # 3. Refuses at the top tier.
        self.prepare_job("TOP", provider="agy", model="gemini-4-neon-high", effort="high", scope=["src/c.py"])
        top_args = ("--repo", str(self.repo), "TOP")
        self.cli("dispatch", *top_args, "--override-quota", "Fixture")
        self.cli("wait", *top_args, "--timeout", "10")
        self.cli("collect", *top_args)
        top_err = self.cli("escalate", *top_args, "--reason", "Already top", "--override-quota", "Fixture", code=1)
        self.assertIn("top tier", top_err["error"])

        # 4. Refuses when escalation_limit is 0.
        self.prepare_job("ZERO", escalation_limit=0, scope=["src/d.py"])
        zero_args = ("--repo", str(self.repo), "ZERO")
        self.cli("dispatch", *zero_args, "--override-quota", "Fixture")
        self.cli("wait", *zero_args, "--timeout", "10")
        self.cli("collect", *zero_args)
        zero_err = self.cli("escalate", *zero_args, "--reason", "Forbidden", "--override-quota", "Fixture", code=1)
        self.assertIn("escalation limit", zero_err["error"])

        # 5. Null escalation_limit counts as 1, and escalation does NOT consume attempt_limit.
        self.prepare_job("BUDGET", attempt_limit=2, escalation_limit=None, scope=["src/e.py"])
        b_args = ("--repo", str(self.repo), "BUDGET")
        self.cli("dispatch", *b_args, "--override-quota", "Fixture")
        self.cli("wait", *b_args, "--timeout", "10")
        self.cli("collect", *b_args)

        # First escalation succeeds (uses escalation_limit 1, leaves 1 ordinary attempt remaining).
        self.cli("escalate", *b_args, "--reason", "First escalation", "--override-quota", "Fixture")
        self.cli("wait", *b_args, "--timeout", "10")
        self.cli("collect", *b_args)

        # Second escalation is refused because null escalation_limit defaults to 1.
        second_esc = self.cli("escalate", *b_args, "--reason", "Second escalation", "--override-quota", "Fixture", code=1)
        self.assertIn("escalation limit", second_esc["error"])

        # Ordinary retry still works (ordinary count is 1 < attempt_limit 2).
        self.cli("retry", *b_args, "--reason", "Retry at escalated tier", "--override-quota", "Fixture")
        self.cli("wait", *b_args, "--timeout", "10")
        self.cli("collect", *b_args)

        # Next ordinary retry is now refused (ordinary count is 2 == attempt_limit 2).
        third_ord = self.cli("retry", *b_args, "--reason", "Over ordinary limit", "--override-quota", "Fixture", code=1)
        self.assertIn("attempt limit", third_ord["error"])

    def test_escalate_explicit_model_effort_and_routing_report_history(self):
        self.prepare_job("JUMP", attempt_limit=1, escalation_limit=2)
        args = ("--repo", str(self.repo), "JUMP")
        self.cli("dispatch", *args, "--override-quota", "Fixture")
        self.cli("wait", *args, "--timeout", "10")
        self.cli("collect", *args)

        # Off-ladder target is rejected.
        off = self.cli("escalate", *args, "--model", "gemini-4-unknown", "--effort", "high",
                       "--reason", "Off ladder", "--override-quota", "Fixture", code=1)
        self.assertIn("not on the agy ladder", off["error"])

        # Same or lower tier is rejected.
        same = self.cli("escalate", *args, "--model", "gemini-4-neon-low", "--effort", "low",
                        "--reason", "Same tier", "--override-quota", "Fixture", code=1)
        self.assertIn("not higher", same["error"])

        # Jump directly from low to high.
        jump_reason = "Jump straight to high tier"
        jumped = self.cli("escalate", *args, "--model", "gemini-4-neon-high", "--effort", "high",
                          "--reason", jump_reason, "--override-quota", "Fixture")
        self.assertEqual(jumped["requested_model"], "gemini-4-neon-high")
        self.assertEqual(jumped["effort"], "high")
        self.cli("wait", *args, "--timeout", "10")
        self.cli("collect", *args)

        # Trying to move down to medium is rejected.
        lower = self.cli("escalate", *args, "--model", "gemini-4-neon-medium", "--effort", "medium",
                         "--reason", "Downgrade", "--override-quota", "Fixture", code=1)
        self.assertIn("not higher", lower["error"])

        # Routing report shows the full route history including escalation source, previous_route, and reason.
        report = self.cli("routing", "--repo", str(self.repo), "report")
        entry = next(item for item in report["jobs"] if item["job"] == "JUMP")
        self.assertEqual(entry["selection"]["source"], "escalation")
        self.assertEqual(entry["selection"]["model"], "gemini-4-neon-high")
        self.assertEqual(entry["selection"]["reason"], jump_reason)
        self.assertEqual(entry["selection"]["previous_route"]["model"], "gemini-4-neon-low")
        self.assertEqual(len(entry["history"]), 3)
        self.assertEqual(entry["history"][0]["source"], "manager_selection")
        self.assertEqual(entry["history"][0]["model"], "gemini-4-neon-low")
        self.assertEqual(entry["history"][1]["source"], "runtime_confirmation")
        self.assertEqual(entry["history"][1]["model"], "gemini-4-neon-low")
        self.assertEqual(entry["history"][2]["source"], "escalation")
        self.assertEqual(entry["history"][2]["model"], "gemini-4-neon-high")
        self.assertEqual(entry["history"][2]["reason"], jump_reason)

    def test_route_preview_shows_ladder_starting_and_next_escalation_tier(self):
        self.configure(
            ladders={"agy": AGY_LADDER, "codex": CODEX_LADDER},
            candidates=[
                {"provider": "agy", "model": "gemini-4-neon-medium", "effort": "medium", "cost_rank": 3},
                {"provider": "codex", "model": "gpt-6.2-sol", "effort": "medium", "cost_rank": 4},
            ],
        )
        spec_path = self.repo.parent / "PREV.json"
        spec_path.write_text(json.dumps({
            "id": "PREV", "title": "Preview job", "type": "code",
            "goal": "Check ladder preview", "milestone": "M1",
            "scope": "src/a.py", "may_touch": ["src/a.py"],
            "acceptance": ["Tests pass"],
        }))
        args = ("--repo", str(self.repo))
        self.cli("plan", *args, "add", str(spec_path))

        preview = self.cli("route", *args, "PREV")
        self.assertIsNotNone(preview["recommended"])
        self.assertEqual(preview["recommended"]["provider"], "agy")
        self.assertEqual(preview["recommended"]["ladder"]["starting_tier"],
                         {"model": "gemini-4-neon-low", "effort": "low"})
        self.assertEqual(preview["recommended"]["ladder"]["next_escalation_tier"],
                         {"model": "gemini-4-neon-medium", "effort": "medium"})
        self.assertEqual(preview["ladders"]["codex"]["starting_tier"],
                         {"model": "gpt-6.2-sol", "effort": "low"})
        self.assertEqual(preview["ladders"]["codex"]["next_escalation_tier"],
                         {"model": "gpt-6.2-sol", "effort": "medium"})

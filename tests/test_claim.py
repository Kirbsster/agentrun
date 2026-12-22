import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

from agentrun import claim, project, quota, verify


class GitHubOriginTests(unittest.TestCase):
    def test_literal_urls_and_non_github_https_do_not_resolve_ssh(self):
        resolver = Mock()
        for url in ("https://github.com/Kirbsster/sketch.git",
                    "git@github.com:Kirbsster/sketch.git",
                    "ssh://git@github.com/Kirbsster/sketch.git/"):
            with self.subTest(url=url):
                self.assertEqual(claim.github_repo(url, resolve_ssh=resolver), "Kirbsster/sketch")
        with self.assertRaisesRegex(ValueError, claim.GITHUB_ORIGIN_ERROR):
            claim.github_repo("https://gitlab.example/owner/repo", resolve_ssh=resolver)
        resolver.assert_not_called()

    def test_ssh_aliases(self):
        for url in ("git@github-sketch:Kirbsster/sketch.git",
                    "ssh://git@github-sketch/Kirbsster/sketch.git",
                    "github-sketch:Kirbsster/sketch",
                    "ssh://github-sketch:22/Kirbsster/sketch"):
            with self.subTest(url=url):
                run = Mock(return_value=subprocess.CompletedProcess(
                    [], 0, "user git\n\nhostname GitHub.COM\n", ""))
                resolver = partial(claim.ssh_hostname, run=run)
                self.assertEqual(claim.github_repo(url, resolve_ssh=resolver), "Kirbsster/sketch")
                run.assert_called_once_with(
                    ["ssh", "-G", "github-sketch"], capture_output=True, text=True, timeout=2, check=True)

    def test_ssh_alias_rejects_other_hosts_and_invalid_repository_paths(self):
        for url, hostname in (("git@github-sketch:Kirbsster/sketch.git", "gitlab.example"),
                              ("git@github-sketch:../sketch.git", "github.com"),
                              ("ssh://github-sketch/Kirbsster/...git", "github.com"),
                              ("ssh://github-sketch/Kirbsster/sketch+extra", "github.com")):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, claim.GITHUB_ORIGIN_ERROR):
                claim.github_repo(url, resolve_ssh=Mock(return_value=hostname))

    def test_invalid_ssh_aliases_never_run_ssh(self):
        resolver = Mock()
        for url in ("git@-alias:owner/repo", "ssh://git@bad alias/owner/repo",
                    "git@:owner/repo", "ssh://bad+alias/owner/repo"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "invalid SSH alias"):
                claim.github_repo(url, resolve_ssh=resolver)
        resolver.assert_not_called()

    def test_ssh_errors_name_the_alias(self):
        argv = ["ssh", "-G", "github-sketch"]
        for failure in (FileNotFoundError(), subprocess.TimeoutExpired(argv, 2),
                        subprocess.CalledProcessError(1, argv)):
            with self.subTest(failure=failure), self.assertRaisesRegex(
                ValueError, claim.GITHUB_ORIGIN_ERROR + r".*github-sketch"
            ):
                resolver = partial(claim.ssh_hostname, run=Mock(side_effect=failure))
                claim.github_repo("git@github-sketch:owner/repo", resolve_ssh=resolver)

    def test_publication_target_resolves_each_alias_once_per_call(self):
        resolver = Mock(return_value="github.com")
        configured = "git@github-sketch:Kirbsster/sketch.git"
        push = "ssh://git@github-sketch/Kirbsster/sketch"
        for _ in range(2):
            with patch.object(claim, "git", side_effect=[configured, configured, push]):
                self.assertEqual(claim.publication_target(None, resolve_ssh=resolver)[0], "Kirbsster/sketch")
            resolver.assert_called_once_with("github-sketch")
            resolver.reset_mock()

    def test_publication_target_rejects_alias_rewrites_to_different_repositories(self):
        resolver = Mock(return_value="github.com")
        configured = "git@github-fetch:Kirbsster/sketch.git"
        wrong = "ssh://git@github-push/Kirbsster/other.git"
        for fetch, push in ((configured, wrong), (wrong, wrong)):
            with self.subTest(fetch=fetch, push=push), patch.object(
                claim, "git", side_effect=[configured, fetch, push]
            ), self.assertRaisesRegex(ValueError, "GitHub repository"):
                claim.publication_target(None, resolve_ssh=resolver)


class ClaimTests(unittest.TestCase):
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
import time

args = sys.argv[1:]
path = pathlib.Path(os.environ["FAKE_PR_FILE"])
prs = json.loads(path.read_text()) if path.exists() else {}
remote = os.environ["FAKE_REPO"]
def git(*args):
    return subprocess.check_output(["git", "-C", remote, *args], text=True).strip()

if args[0] == "pr":
    assert args[args.index("--repo") + 1] == "example/project"
if args[:2] == ["pr", "list"]:
    branch = args[args.index("--head") + 1]
    print(json.dumps([prs[branch]] if branch in prs else []))
elif args[:2] == ["pr", "create"]:
    branch = args[args.index("--head") + 1]
    assert branch not in prs
    assert "--draft" in args
    assert args[args.index("--base") + 1] == "main"
    head = git("rev-parse", "refs/heads/" + branch)
    body = pathlib.Path(args[args.index("--body-file") + 1]).read_text()
    prs[branch] = {"number": len(prs) + 1, "url": "https://github.com/example/project/pull/1",
                   "body": body, "state": "OPEN", "isDraft": True,
                   "headRefOid": head, "isCrossRepository": False,
                   "headRefName": branch, "baseRefName": "main", "mergedAt": None,
                   "reviewDecision": "", "latestReviews": []}
    path.write_text(json.dumps(prs))
    # Simulate the request succeeding before the CLI loses the response.
    sys.exit(1)
elif args[:2] in (["pr", "view"], ["pr", "edit"], ["pr", "ready"]):
    branch, pr = next((branch, row) for branch, row in prs.items() if row["number"] == int(args[2]))
    if args[1] == "view" and pr["state"] == "OPEN":
        head = git("rev-parse", "refs/heads/" + branch)
        move = os.environ.get("FAKE_MAIN_MOVE")
        if move and pathlib.Path(move).exists() and "reviewDecision" in args[-1] and head != pr["headRefOid"]:
            git("update-ref", "refs/heads/main", pathlib.Path(move).read_text().strip())
            pathlib.Path(move).unlink()
        pr["headRefOid"] = head
    if args[1] == "view":
        print(json.dumps(pr))
    if args[1] == "edit":
        pr["body"] = pathlib.Path(args[args.index("--body-file") + 1]).read_text()
    if args[1] == "ready":
        pr["isDraft"] = False
    path.write_text(json.dumps(prs))
elif args[:5] == ["api", "--hostname", "github.com", "--method", "PUT"]:
    number = int(args[5].split("/")[-2])
    assert args[5] == f"repos/example/project/pulls/{number}/merge"
    branch, pr = next((branch, row) for branch, row in prs.items() if row["number"] == number)
    parent = git("rev-parse", "refs/heads/main")
    head = git("rev-parse", "refs/heads/" + branch)
    assert args[6:9] == ["-f", "sha=" + head, "-f"]
    method = args[9].removeprefix("merge_method=")
    assert len(args) == 10 and method in ("merge", "squash", "rebase")
    assert pr["state"] == "OPEN" and not pr["isDraft"] and pr["reviewDecision"] != "CHANGES_REQUESTED"
    assert not any(review["state"] == "CHANGES_REQUESTED" for review in pr["latestReviews"])
    assert git("merge-base", head, parent) == parent
    gate = os.environ.get("FAKE_MERGE_GATE")
    if gate:
        gate = pathlib.Path(gate)
        gate.with_suffix(".pid").write_text(str(os.getppid()))
        deadline = time.monotonic() + 15
        while not gate.exists() and time.monotonic() < deadline:
            time.sleep(0.025)
        assert gate.exists()
    tree = git("rev-parse", head + "^{tree}")
    identity = dict(os.environ, GIT_AUTHOR_NAME="GitHub", GIT_AUTHOR_EMAIL="gh@example.invalid",
                    GIT_COMMITTER_NAME="GitHub", GIT_COMMITTER_EMAIL="gh@example.invalid")
    parents = ["-p", parent, "-p", head] if method == "merge" else ["-p", parent]
    tip = head if method == "rebase" else subprocess.check_output(
        ["git", "-C", remote, "commit-tree", tree, *parents, "-m", "Merge " + branch],
        env=identity, text=True).strip()
    git("update-ref", "refs/heads/main", tip, parent)
    pr.update(state="MERGED", mergedAt="2026-12-05T20:00:00Z", headRefOid=head)
    path.write_text(json.dumps(prs))
    with path.with_suffix(".merges").open("a") as log:
        print(json.dumps({"branch": branch, "base": parent, "head": head, "tip": tip, "method": method}), file=log)
    print(json.dumps({"merged": True, "sha": tip}))
else:
    sys.exit(2)
""")
        fake_gh.chmod(0o700)
        fake_codex = bin_dir / "codex"
        fake_codex.write_text(f"#!{sys.executable}\n" + """
import json
import os
import pathlib
import subprocess
import sys
import time

args = sys.argv[1:]
if args == ['login', 'status']:
    print('Logged in using ChatGPT')
    sys.exit(0)
if args == ['--version']:
    print('codex-cli 1.2.3')
    sys.exit(0)
if args == ['sandbox', '--', '/bin/true']:
    sys.exit(0)
resume = args[args.index('resume') + 1] if 'resume' in args[:-1] else None
print(json.dumps({'type': 'thread.started', 'thread_id': resume or f'fake-{os.getpid()}', 'resume': resume}), flush=True)
if '# SLOW ' in args[-1]:
    time.sleep(30)
file = pathlib.Path('src/b.py' if '# RIGHT ' in args[-1] else 'src/a.py')
if pathlib.Path.cwd().name == 'artifacts':
    pathlib.Path('report.md').write_text('# Investigation\\nUseful result.\\n')
elif ('-s' in args and args[args.index('-s') + 1] == 'workspace-write') or any(arg.startswith('default_permissions=') for arg in args):
    file.parent.mkdir(exist_ok=True)
    file.write_text('value = 42\\n')
    if subprocess.check_output(['git', 'status', '--porcelain']):
        subprocess.run(['git', 'add', str(file)], check=True)
        subprocess.run(['git', 'commit', '-qm', 'implemented'], check=True)
pathlib.Path(args[args.index('-o') + 1]).write_text('COMMITS|PR: local\\nSTATUS: done\\nTESTS: unit 1 passed\\nUNSURE: none\\n')
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 17, 'output_tokens': 2}}))
""")
        fake_codex.chmod(0o700)
        self.env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                        FAKE_PR_FILE=str(self.pull_requests), FAKE_REPO=str(self.origin),
                        XDG_STATE_HOME=str(root / "global"), PYTHONDONTWRITEBYTECODE="1")
        self.git("init", "-q", "--bare", str(self.origin))
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Claim Test")
        self.git("config", "user.email", "claim@example.invalid")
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
            [sys.executable, "-m", "agentrun", *args, "--json"], env=self.env, text=True,
            capture_output=True, check=False,
        )
        self.assertEqual(run.returncode, code, run.stderr or run.stdout)
        return json.loads(run.stdout)

    def brief(self, job, *, kind="code", scope=None, dependencies=None, attempt_limit=1, provider="codex", merge=None):
        spec = self.repo.parent / f"{job}.json"
        spec.write_text(json.dumps({
            "id": job, "title": "Test claim", "type": kind, "goal": "Check claim storage",
            "milestone": "first", "scope": "tests", "may_touch": scope or [],
            "depends_on": dependencies or [], "acceptance": ["Worktree created"],
            "attempt_limit": attempt_limit,
        } | ({"merge": merge} if merge else {})))
        args = ("--repo", str(self.repo))
        self.cli("plan", *args, "add", str(spec))
        if provider is not None:
            self.cli("route", *args, job, "--provider", provider,
                     "--model", "haiku" if provider == "claude" else "gpt-6.2-sol",
                     "--effort", "low", "--reason", "Test")
        return self.cli("brief", *args, job, "--show")

    def reserve_legacy_claim(self, job):
        common = self.git("rev-parse", "--path-format=absolute", "--git-common-dir")
        with patch.dict(os.environ, self.env), closing(project.open_state(self.repo)) as db, \
                claim.repository_lock(common) as directory:
            row = project.get_job(db, job)
            path, record = claim.reserve(self.repo, directory, job, row, json.loads(row["spec"]))
            record["branch"] = f"codex/{job}"
            record["worktree"] = str(Path(record["worktree"]).with_name(f"codex-{job}-{path.stem[:10]}"))
            claim.store_record(path, record)

    def test_code_claim_recovers_after_draft_was_created(self):
        self.brief("A1", scope=["src/a.py"])
        args = ("--repo", str(self.repo), "A1")
        failed = self.cli("claim", *args, code=1)
        self.assertIn("gh pr create", failed["error"])
        claimed = self.cli("claim", *args)
        self.assertEqual(claimed["state"], "claimed")
        self.assertEqual(claimed["branch"], "agentrun/A1")
        self.assertRegex(Path(claimed["worktree"]).name, r"^agentrun-A1-[0-9a-f]{10}$")
        self.assertEqual(claimed["pr"]["number"], 1)
        self.assertEqual(claimed, self.cli("claim", *args))
        self.assertEqual(self.git("diff", "--name-only", claimed["base"], claimed["head"]), "")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=claimed["worktree"]), claimed["head"])
        self.assertEqual(list(json.loads(self.pull_requests.read_text())), ["agentrun/A1"])
        status = self.cli("status", "--repo", str(self.repo))
        self.assertEqual(status["jobs"][0]["claim"]["pr"], claimed["pr"])

        self.brief("A2", scope=["src/*"])
        rejected = self.cli("claim", "--repo", str(self.repo), "A2", code=1)
        self.assertIn("conflicts", rejected["error"])
        self.brief("A3", scope=["other.py"], dependencies=["A1"])
        dependency = self.cli("claim", "--repo", str(self.repo), "A3", code=1)
        self.assertIn("must be merged", dependency["error"])

    def test_report_claim_uses_a_detached_snapshot(self):
        self.brief("REPORT", kind="investigation")
        claimed = self.cli("claim", "--repo", str(self.repo), "REPORT")
        self.assertIsNone(claimed["branch"])
        self.assertIsNone(claimed["pr"])
        self.assertEqual(claimed["head"], self.git("rev-parse", "origin/main"))
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=claimed["worktree"]), "HEAD")
        self.assertFalse(self.pull_requests.exists())

    def test_git_scope_keeps_rename_endpoints_and_reverted_edits(self):
        (self.repo / "outside").write_text("original\n")
        self.git("add", "outside")
        self.git("commit", "-qm", "base")
        base = self.git("rev-parse", "HEAD")
        self.git("mv", "outside", "inside")
        self.git("commit", "-qm", "rename")
        (self.repo / "temporary").write_text("unapproved temporary change\n")
        self.git("add", "temporary")
        self.git("commit", "-qm", "temporary")
        self.git("rm", "temporary")
        self.git("commit", "-qm", "revert temporary change")
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(verify.paths(self.repo, base, head), ["inside", "outside"])
        self.assertEqual(verify.history(self.repo, base, head), (["inside", "outside", "temporary"], []))

    def test_claim_preserves_a_preexisting_remote_branch(self):
        expected = self.git("rev-parse", "main")
        self.git("push", "-q", "origin", "main:refs/heads/agentrun/A1")
        self.brief("A1", scope=["src/a.py"])
        rejected = self.cli("claim", "--repo", str(self.repo), "A1", code=1)
        self.assertIn("remote claim branch already exists", rejected["error"])
        self.assertEqual(self.git("rev-parse", "refs/heads/agentrun/A1", cwd=self.origin), expected)
        self.assertFalse(self.pull_requests.exists())

    def test_dispatch_and_collect_a_local_worker_on_a_legacy_claim(self):
        self.brief("RUN", scope=["src/a.py"])
        args = ("--repo", str(self.repo), "RUN")
        self.reserve_legacy_claim("RUN")
        self.cli("claim", *args, code=1)
        owned = self.cli("claim", *args)
        self.assertEqual(owned["branch"], "codex/RUN")
        self.assertRegex(Path(owned["worktree"]).name, r"^codex-RUN-[0-9a-f]{10}$")
        (self.repo / ".agentrun/config.json").write_text(json.dumps({
            "workers": {"codex": {"subscription_only": True, "refresh_quota": False}},
            "verification": {"profiles": {"standard": [{"id": "test", "argv": [sys.executable, "-c",
                "from pathlib import Path; assert Path('src/a.py').read_text() == 'value = 42\\n'"]}]}},
        }))
        blocked = self.cli("dispatch", *args, code=1)
        self.assertIn("Quota unknown", blocked["error"])
        sent = self.cli("dispatch", *args, "--override-quota", "Fake account fixture")
        self.assertEqual(self.cli("dispatch", *args)["id"], sent["id"])
        done = self.cli("wait", *args, "--timeout", "10")
        self.assertEqual(done["state"], "exited", self.cli("logs", *args, "--stream", "supervisor.log"))
        # The supervisor collects on exit, so the job no longer reads as running.
        job = self.cli("status", "--repo", str(self.repo))["jobs"][0]
        self.assertEqual(job["state"], "returned", job)
        collected = self.cli("collect", *args)
        self.assertEqual(collected["state"], "returned", self.cli("logs", *args))
        self.assertEqual(collected["usage"], {"input_tokens": 17, "output_tokens": 2})
        self.assertEqual(self.cli("collect", *args), collected)
        shared = Path(self.env["XDG_STATE_HOME"]) / "agentrun/quota.sqlite3"
        prior = collected | {"state": "failed", "reply": None, "reply_error": "prior parser rejected the reply"}
        with sqlite3.connect(shared) as db:
            db.execute("UPDATE attempts SET result = ? WHERE id = ?", (json.dumps(prior), collected["attempt"]))
        with sqlite3.connect(self.repo / ".agentrun/state.sqlite3") as db:
            db.execute("UPDATE jobs SET state = 'failed' WHERE id = 'RUN'")
        reparsed = self.cli("collect", *args, "--reparse")
        self.assertEqual(reparsed["previous_collection"], prior)
        self.assertEqual(reparsed["state"], "returned")
        self.assertEqual(self.cli("collect", *args, "--reparse"), reparsed)
        report = self.cli("verify", *args)
        self.assertEqual(report["status"], "pass", report)
        self.assertEqual(report["tests"][0]["status"], "pass")
        self.git("commit", "--allow-empty", "-qm", "main moved")
        self.git("push", "-q", "origin", "main")
        self.assertIn("stale", self.cli("ready", *args, code=1)["error"])
        self.cli("verify", *args)
        ready = self.cli("ready", *args)
        self.assertEqual(ready["state"], "ready")
        ref = f"refs/heads/{owned['branch']}"
        self.assertEqual(self.git("rev-parse", ref, cwd=self.origin), ready["head"])
        self.assertIn("has not confirmed", self.cli("merged", *args, code=1)["error"])
        prs = json.loads(self.pull_requests.read_text())
        prs[owned["branch"]] |= {"state": "MERGED", "mergedAt": "2026-12-05T20:00:00Z"}
        self.pull_requests.write_text(json.dumps(prs))
        claimed = self.cli("status", "--repo", str(self.repo))["jobs"][0]["claim"]
        done = self.cli("merged", *args)
        self.assertEqual(done["state"], "merged")
        self.assertEqual(done["cleanup"], self.removed_cleanup())
        self.assertFalse(Path(claimed["worktree"]).exists())
        self.assert_branch_absent(ref, cwd=self.repo)
        self.assert_branch_absent(ref, cwd=self.origin)
        page = self.cli("workspace", "--repo", str(self.repo), "build")
        html = Path(page["file"]).read_text()
        self.assertIn('id="job-RUN"', html)
        self.assertNotIn("Test claim", html)

    def configure_test_workers(self):
        (self.repo / ".agentrun/config.json").write_text(json.dumps({"workers": {"codex": {
            "subscription_only": True, "refresh_quota": False,
        }}}))

    def dispatch_with_confirmed_codex_route(self, placeholder):
        self.configure_test_workers()
        config_path = self.repo / ".agentrun/config.json"
        config = json.loads(config_path.read_text())
        config["routing"] = {"ladders": {
            "claude": [{"model": model, "effort": "low"} for model in ("haiku", "sonnet")],
            "codex": [{"model": "gpt-6.2-sol", "effort": effort} for effort in ("low", "medium")],
        }}
        config_path.write_text(json.dumps(config))
        now = int(time.time())
        with patch.dict(os.environ, self.env), closing(quota.connect(quota.quota_db())) as db, db:
            windows = [{"window": "primary", "used_percentage": 10, "resets_at": now + 300}]
            db.execute("INSERT INTO provider_quota VALUES ('codex', 'default', ?, ?)", (json.dumps(windows), now))

        brief = self.brief("A1", scope=["src/a.py"], provider=placeholder)
        if placeholder is None:
            self.assertIn("Worker: chosen at dispatch", brief["content"])
        args = ("--repo", str(self.repo), "A1")
        self.cli("claim", *args, code=1)
        owned = self.cli("claim", *args)
        self.assertEqual(owned["branch"], "agentrun/A1")
        self.assertRegex(Path(owned["worktree"]).name, r"^agentrun-A1-[0-9a-f]{10}$")
        sent = self.cli("dispatch", *args)
        self.assertEqual((sent["provider"], sent["effort"], sent["brief_version"]), ("codex", "low", 2))
        self.assertEqual(self.cli("wait", *args, "--timeout", "10")["state"], "exited")
        self.assertEqual(self.cli("collect", *args)["state"], "returned")
        with closing(project.open_state(self.repo)) as db:
            content = db.execute("SELECT content FROM briefs WHERE job_id = 'A1' AND version = 2").fetchone()[0]
        self.assertIn("Worker: codex / gpt-6.2-sol / low", content)
        status = self.cli("status", "--repo", str(self.repo))["jobs"][0]
        self.assertEqual(status["claim"], {key: value for key, value in owned.items() if key != "state"})
        self.assertEqual(status["placeholder_route"]["provider"] if status["placeholder_route"] else None, placeholder)
        self.assertEqual(list(json.loads(self.pull_requests.read_text())), ["agentrun/A1"])

    def test_dispatch_selects_a_starting_tier_after_claim_without_route(self):
        self.dispatch_with_confirmed_codex_route(None)

    def test_dispatch_replaces_placeholder_without_changing_claim(self):
        self.dispatch_with_confirmed_codex_route("claude")

    def test_tests_in_ci_runs_job_checks_but_no_suites(self):
        config_path = self.repo / ".agentrun/config.json"
        config = json.loads(config_path.read_text())
        config["verification"] = {"profiles": {"standard": [{"id": "boom", "argv": ["false"]}]},
                                  "tests_in_ci": "verify"}
        config_path.write_text(json.dumps(config))
        spec = {"verification_profile": "standard", "type": "code"}
        settings, commands = verify.verification_config(self.repo, spec)
        self.assertEqual((settings["tests_in_ci"], commands), ("verify", []))
        config["verification"]["tests_in_ci"] = " "
        config_path.write_text(json.dumps(config))
        with self.assertRaises(ValueError):
            verify.verification_config(self.repo, spec)

    def ready_for_cleanup(self, *, generated=()):
        args = ("--repo", str(self.repo), "CLEAN")
        (self.repo / ".gitignore").write_text("__pycache__/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "Ignore Python caches")
        self.git("push", "-q", "origin", "main")
        self.configure_test_workers()
        config_path = self.repo / ".agentrun/config.json"
        config = json.loads(config_path.read_text())
        config["verification"] = {"profiles": {"standard": []}, "allow_empty": True,
                                  "generated": list(generated)}
        config_path.write_text(json.dumps(config))
        self.brief("CLEAN", scope=["src/a.py"])
        self.cli("claim", *args, code=1)
        owned = self.cli("claim", *args)
        self.cli("dispatch", *args, "--override-quota", "Fixture")
        self.cli("wait", *args, "--timeout", "10")
        self.cli("collect", *args)
        report = self.cli("verify", *args)
        self.assertEqual(report["status"], "pass", report)
        ready = self.cli("ready", *args)
        prs = json.loads(self.pull_requests.read_text())
        prs[owned["branch"]] |= {"state": "MERGED", "mergedAt": "2026-12-05T20:00:00Z"}
        self.pull_requests.write_text(json.dumps(prs))
        return args, Path(owned["worktree"]), f"refs/heads/{owned['branch']}", ready["head"]

    def removed_cleanup(self):
        return {part: {"status": "removed"} for part in ("worktree", "local_branch", "remote_branch")}

    def assert_branch_absent(self, ref, cwd):
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", ref, cwd=cwd), "")

    def test_merge_removes_ignored_cache_and_verification_ignores_it(self):
        args, worktree, ref, _ = self.ready_for_cleanup()
        cache = worktree / "agentrun/__pycache__"
        cache.mkdir(parents=True)
        (cache / "module.pyc").touch()
        self.assertTrue(verify.clean(worktree))
        (worktree / "forgotten.txt").write_text("not committed")
        self.assertFalse(verify.clean(worktree))
        (worktree / "forgotten.txt").unlink()
        self.assertEqual(self.cli("merged", *args)["cleanup"], self.removed_cleanup())
        self.assertFalse(worktree.exists())
        self.assert_branch_absent(ref, self.repo)
        self.assert_branch_absent(ref, self.origin)

    def test_merge_removes_untracked_generated_file(self):
        args, worktree, ref, _ = self.ready_for_cleanup(generated=["*.generated"])
        (worktree / "output\n[1].generated").write_text("generated")
        self.assertEqual(self.cli("merged", *args)["cleanup"], self.removed_cleanup())
        self.assertFalse(worktree.exists())
        self.assert_branch_absent(ref, self.repo)
        self.assert_branch_absent(ref, self.origin)

    def test_merge_preserves_unstaged_staged_and_untracked_changes(self):
        args, worktree, ref, head = self.ready_for_cleanup(generated=["*.generated"])
        tracked = worktree / "src/a.py"
        tracked.write_text("manual change\n")
        disposable = worktree / "output.generated"
        disposable.touch()
        for staged in (False, True):
            if staged:
                self.git("add", "src/a.py", cwd=worktree)
            result = self.cli("merged", *args)
            self.assertEqual(result["state"], "merged")
            self.assertEqual(result["cleanup"]["worktree"]["status"], "preserved")
            self.assertIn("tracked", result["cleanup"]["worktree"]["reason"])
            self.assertEqual(result["cleanup"]["local_branch"]["status"], "preserved")
            self.assertEqual(self.git("rev-parse", ref), head)
            self.assertEqual(tracked.read_text(), "manual change\n")
            self.assertTrue(disposable.exists())
        self.git("restore", "--staged", "--worktree", "src/a.py", cwd=worktree)
        manual = worktree / "notes"
        manual.touch()
        cleanup = self.cli("merged", *args)["cleanup"]
        self.assertEqual(cleanup["worktree"]["status"], "preserved")
        self.assertIn("untracked file", cleanup["worktree"]["reason"])
        self.assertEqual(cleanup["local_branch"]["status"], "preserved")
        self.assertEqual(self.git("rev-parse", ref), head)
        self.assertTrue(manual.exists())
        self.assertTrue(disposable.exists())

    def test_merge_preserves_worktree_with_moved_head_wrong_branch_or_symlink(self):
        args, worktree, ref, head = self.ready_for_cleanup()
        self.git("commit", "--allow-empty", "-qm", "Local follow-up", cwd=worktree)
        cleanup = self.cli("merged", *args)["cleanup"]
        self.assertEqual(cleanup["worktree"]["status"], "preserved")
        self.assertIn("HEAD", cleanup["worktree"]["reason"])
        self.assertNotEqual(self.git("rev-parse", ref), head)
        self.git("switch", "-qc", "manual", head, cwd=worktree)
        cleanup = self.cli("merged", *args)["cleanup"]
        self.assertEqual(cleanup["worktree"]["status"], "preserved")
        self.assertIn("runner-owned branch", cleanup["worktree"]["reason"])
        real_path = worktree.with_name("manual-worktree")
        worktree.rename(real_path)
        worktree.symlink_to(real_path, target_is_directory=True)
        cleanup = self.cli("merged", *args)["cleanup"]
        self.assertEqual(cleanup["worktree"]["status"], "preserved")
        self.assertIn("symlink", cleanup["worktree"]["reason"])
        self.assertTrue((real_path / "src/a.py").is_file())

    def test_merge_preserves_moved_branches_after_worktree_is_gone(self):
        args, worktree, ref, _ = self.ready_for_cleanup()
        self.git("worktree", "remove", str(worktree))
        moved = self.git("rev-parse", "main")
        self.git("update-ref", ref, moved)
        self.git("push", "--quiet", "--force", "origin", ref)
        cleanup = self.cli("merged", *args)["cleanup"]
        self.assertEqual(cleanup["worktree"], {"status": "absent"})
        for part in ("local_branch", "remote_branch"):
            self.assertEqual(cleanup[part]["status"], "preserved")
            self.assertIn("differs", cleanup[part]["reason"])
        self.assertEqual(self.git("rev-parse", ref), moved)
        self.assertEqual(self.git("rev-parse", ref, cwd=self.origin), moved)
        self.git("push", "--quiet", "origin", "--delete", ref)
        self.assertEqual(self.cli("merged", *args)["cleanup"]["remote_branch"], {"status": "absent"})

    def test_merge_lease_preserves_remote_ref_updated_before_push(self):
        args, worktree, ref, head = self.ready_for_cleanup()
        git = shutil.which("git", path=self.env["PATH"])
        moved = self.git("rev-parse", "main")
        wrapper = self.repo.parent / "bin/git"
        wrapper.write_text(f"#!{sys.executable}\n" + f"""
import os
import subprocess
import sys

git = {git!r}
args = sys.argv[1:]
if args[0] == "push" and "--delete" in args:
    subprocess.run([git, "-C", {str(self.origin)!r}, "update-ref", {ref!r}, {moved!r}, {head!r}], check=True)
os.execv(git, [git, *args])
""")
        wrapper.chmod(0o700)
        result = self.cli("merged", *args)
        self.assertEqual(result["state"], "merged")
        self.assertEqual(result["cleanup"]["remote_branch"],
                         {"status": "preserved", "reason": "Remote branch changed during deletion"})
        self.assertEqual(self.git("rev-parse", ref, cwd=self.origin), moved)
        wrapper.unlink()
        self.git("update-ref", ref, head, cwd=self.origin)
        self.git("worktree", "add", "-qb", ref.removeprefix("refs/heads/"), str(worktree), head)
        self.assertEqual(self.cli("merged", *args)["cleanup"], self.removed_cleanup())
        self.assertTrue(worktree.exists())
        self.assertEqual(self.git("rev-parse", ref), head)
        self.assert_branch_absent(ref, self.origin)

    def test_legacy_completion_preserves_remote_without_original_origin_identity(self):
        args, worktree, ref, head = self.ready_for_cleanup()
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        for registry in (common / "agentrun-claims").glob("*.json"):
            registry.unlink()
        completion = {"job": "CLEAN", "state": "merged", "merged_at": "2026-12-05T20:00:00Z",
                      "pr": {"number": 1, "url": "https://github.com/example/project/pull/1"},
                      "cleanup": "preserved because its identity or clean state could not be confirmed"}
        with sqlite3.connect(self.repo / ".agentrun/state.sqlite3") as db:
            db.execute("CREATE TABLE completions (job TEXT PRIMARY KEY, details TEXT NOT NULL)")
            db.execute("INSERT INTO completions VALUES (?, ?)", ("CLEAN", json.dumps(completion)))
            db.execute("UPDATE jobs SET state = 'merged' WHERE id = 'CLEAN'")
        result = self.cli("merged", *args)
        self.assertEqual(result["merged_at"], completion["merged_at"])
        self.assertEqual(result["cleanup"]["worktree"], {"status": "removed"})
        self.assertEqual(result["cleanup"]["local_branch"], {"status": "removed"})
        self.assertEqual(result["cleanup"]["remote_branch"]["status"], "preserved")
        self.assertIn("identity", result["cleanup"]["remote_branch"]["reason"])
        self.assertFalse(worktree.exists())
        self.assert_branch_absent(ref, self.repo)
        self.assertEqual(self.git("rev-parse", ref, cwd=self.origin), head)

    def test_merge_retries_only_unfinished_parts_and_returns_cached_cleanup(self):
        args, worktree, ref, head = self.ready_for_cleanup()
        note = worktree / "notes"
        note.touch()
        first = self.cli("merged", *args)
        self.assertEqual(first["cleanup"]["worktree"]["status"], "preserved")
        self.assertEqual(first["cleanup"]["local_branch"]["status"], "preserved")
        self.assertEqual(first["cleanup"]["remote_branch"], {"status": "removed"})
        self.git("update-ref", ref, head, cwd=self.origin)
        note.unlink()
        self.pull_requests.unlink()  # Any attempt to reconfirm the merge would fail.
        retried = self.cli("merged", *args)
        self.assertEqual(retried, first | {"cleanup": self.removed_cleanup()})
        self.assertEqual(self.git("rev-parse", ref, cwd=self.origin), head)
        self.assertFalse(worktree.exists())
        self.assert_branch_absent(ref, self.repo)

        calls = self.repo.parent / "calls"
        for command in ("git", "gh"):
            executable = self.repo.parent / "bin" / command
            executable.write_text(f"#!{sys.executable}\nfrom pathlib import Path\n"
                                  f"Path({str(calls)!r}).touch()\nraise SystemExit(99)\n")
            executable.chmod(0o700)
        self.assertEqual(self.cli("merged", *args), retried)
        self.assertFalse(calls.exists())

    def test_accept_report_retains_the_versioned_artifact(self):
        self.configure_test_workers()
        args = ("--repo", str(self.repo), "REPORT")
        self.brief("REPORT", kind="investigation")
        self.cli("claim", *args)
        self.cli("dispatch", *args, "--override-quota", "Fixture")
        self.cli("wait", *args, "--timeout", "10")
        self.cli("collect", *args)
        self.cli("verify", *args)
        accepted = self.cli("accept", *args)
        self.assertEqual(accepted["state"], "accepted")
        self.assertEqual(accepted["cleanup"], {"worktree": {"status": "removed"}})
        self.assertIn("Useful result", Path(accepted["artifact"]["path"]).read_text())
        self.assertEqual(self.cli("accept", *args), accepted)

    def test_cancel_releases_account_admission(self):
        self.configure_test_workers()
        global_state = Path(self.env["XDG_STATE_HOME"]) / "agentrun"
        (global_state / "policy.json").write_text('{"account_concurrency": 1}')
        args = ("--repo", str(self.repo))
        for name in ("SLOW", "NEXT"):
            self.brief(name, kind="investigation")
            self.cli("claim", *args, name)
        self.cli("dispatch", *args, "SLOW", "--override-quota", "Fixture")
        try:
            deadline = time.monotonic() + 5
            while self.cli("workers", *args)[0]["state"] != "running":
                if time.monotonic() >= deadline:
                    self.fail("Worker never reached the running state")
                time.sleep(0.05)
            blocked = self.cli("dispatch", *args, "NEXT", "--override-quota", "Fixture", code=1)
            self.assertIn("Account worker concurrency", blocked["error"])
        finally:
            self.cli("cancel", *args, "SLOW")
        cancelled = self.cli("wait", *args, "SLOW", "--timeout", "10")
        self.assertEqual(cancelled["state"], "cancelled")
        self.cli("dispatch", *args, "NEXT", "--override-quota", "Fixture")
        self.assertEqual(self.cli("wait", *args, "NEXT", "--timeout", "10")["state"], "exited")

    def test_recover_a_dead_supervisor_without_relaunching(self):
        self.configure_test_workers()
        self.brief("SLOW", kind="investigation")
        args = ("--repo", str(self.repo), "SLOW")
        self.cli("claim", *args)
        dispatched = self.cli("dispatch", *args, "--override-quota", "Fixture")
        db_path = Path(self.env["XDG_STATE_HOME"]) / "agentrun/quota.sqlite3"
        with sqlite3.connect(db_path) as db:
            stop = time.monotonic() + 5
            while time.monotonic() < stop:
                row = db.execute("SELECT supervisor_pid, worker_pid FROM attempts WHERE id=?", (dispatched["id"],)).fetchone()
                if row and row[1]:
                    break
                time.sleep(0.05)
            else:
                self.cli("cancel", *args)
                self.fail("Worker did not register")
        os.kill(row[0], signal.SIGKILL)
        deadline = time.monotonic() + 4
        recovered = []
        while time.monotonic() < deadline and not recovered:
            recovered = self.cli("recover", "--repo", str(self.repo))
            if not recovered:
                time.sleep(0.05)
        self.assertEqual([item["id"] for item in recovered], [dispatched["id"]])
        self.assertEqual(self.cli("wait", *args, "--timeout", "1")["state"], "interrupted")
        self.assertEqual(self.cli("collect", *args)["state"], "failed")

    def test_followup_and_retry_keep_history_and_apply_the_attempt_limit(self):
        self.configure_test_workers()
        args = ("--repo", str(self.repo), "REPORT")
        self.brief("REPORT", kind="investigation", attempt_limit=3)
        self.cli("claim", *args)
        initial = self.cli("dispatch", *args, "--override-quota", "Fixture")
        self.cli("wait", *args, "--timeout", "10")
        first = self.cli("collect", *args)
        followup = self.cli("followup", *args, "Add a conclusion", "--override-quota", "Fixture")
        self.assertEqual(followup["prior_attempt"], initial["id"])
        self.cli("wait", *args, "--timeout", "10")
        second = self.cli("collect", *args)
        self.assertEqual(second["session_id"], first["session_id"])
        reply = self.cli("logs", *args, "--stream", "stdout.jsonl")
        self.assertEqual(json.loads(reply[0])["resume"], first["session_id"])
        self.cli("retry", *args, "--reason", "Compare a fresh session", "--override-quota", "Fixture")
        self.cli("wait", *args, "--timeout", "10")
        third = self.cli("collect", *args)
        self.assertNotEqual(third["session_id"], first["session_id"])
        rejected = self.cli("retry", *args, "--reason", "One more", "--override-quota", "Fixture", code=1)
        self.assertIn("attempt limit", rejected["error"])

    def test_trial_merge_runs_the_joint_suite_without_moving_branches(self):
        self.configure_test_workers()
        config_path = self.repo / ".agentrun/config.json"
        config = json.loads(config_path.read_text())
        config["verification"] = {"profiles": {"fast": [{"id": "joint", "argv": [sys.executable, "-c",
            "from pathlib import Path; assert Path('src/a.py').exists() and Path('src/b.py').exists()"]}]}}
        config_path.write_text(json.dumps(config))
        args = ("--repo", str(self.repo))
        for job, path in (("LEFT", "src/a.py"), ("RIGHT", "src/b.py")):
            self.brief(job, scope=[path])
            self.cli("claim", *args, job, code=1)
            self.cli("claim", *args, job)
            self.cli("dispatch", *args, job, "--override-quota", "Fixture")
            self.cli("wait", *args, job, "--timeout", "10")
            self.cli("collect", *args, job)
        before = self.git("show-ref")
        result = self.cli("trial-merge", *args, "LEFT", "RIGHT")
        self.assertEqual(result["tests"][0]["status"], "pass")
        self.assertEqual(self.git("show-ref"), before)

    def test_interview_publication_drives_a_routing_recommendation(self):
        self.configure_test_workers()
        args = ("--repo", str(self.repo))
        self.brief("CANDIDATE", kind="investigation")
        bench = self.repo.parent / "bench"
        bench.mkdir()
        (bench / "input").mkdir()
        (bench / "input/README").write_text("Synthetic review fixture")
        manifest = bench / "manifest.json"
        selection = {"provider": "codex", "model": "gpt-6.2-sol", "effort": "low"}
        manifest.write_text(json.dumps({"suite": "screening", "models": [selection], "tasks": [
            {"id": "review", "fixture": "input", "complexity": 3, "kind": "review", "prompt": "Inspect the fixture"}
        ]}))
        plan = self.cli("interview", *args, "run", str(manifest))
        self.assertEqual(plan["state"], "planned")
        run = self.cli("interview", *args, "run", str(manifest), "--approved", "--override-quota", "Fake fixture")
        attempt = run["attempts"][0]
        self.assertEqual(attempt["exit_code"], 0)
        grades = bench / "grades.json"
        grades.write_text(json.dumps({"grades": {attempt["id"]: {"score": 0.9, "mandatory_pass": True}}}))
        self.cli("interview", *args, "grade", run["id"], str(grades))
        published = self.cli("interview", *args, "publish", run["id"], "--version", "reviewed-v1")
        self.assertEqual(published["rows"][0]["mandatory_passes"], 1)
        config_path = self.repo / ".agentrun/config.json"
        config = json.loads(config_path.read_text())
        config["routing"] = {"profile": "reviewed-v1", "candidates": [selection | {"cost_rank": 2}]}
        config_path.write_text(json.dumps(config))
        recommendation = self.cli("route", *args, "CANDIDATE")
        self.assertEqual(recommendation["recommended"]["sample_size"], 1)
        self.assertEqual(recommendation["recommended"]["model"], selection["model"])

    def test_cloud_handoff_imports_only_the_reserved_branch(self):
        args = ("--repo", str(self.repo))
        (self.repo / ".agentrun/config.json").write_text(json.dumps({"workers": {"claude": {
            "subscription_only": True, "handoffs": ["cloud"],
        }}}))
        self.brief("CLOUD", scope=["src/a.py"], provider="claude")
        self.cli("claim", *args, "CLOUD", code=1)
        owned = self.cli("claim", *args, "CLOUD")
        dispatched = self.cli("handoff", *args, "start", "CLOUD", "--kind", "cloud", "--session", "cloud-session",
                              "--override-quota", "Fake account fixture")
        self.assertEqual(dispatched["state"], "external")
        self.assertIn("reserved branch agentrun/CLOUD", Path(dispatched["brief_file"]).read_text())
        clone = self.repo.parent / "cloud-worker"
        self.git("clone", "-q", "--branch", "agentrun/CLOUD", str(self.origin), str(clone))
        self.git("config", "user.name", "Cloud Worker", cwd=clone)
        self.git("config", "user.email", "cloud@example.invalid", cwd=clone)
        (clone / "src").mkdir()
        (clone / "src/a.py").write_text("value = 42\n")
        self.git("add", "src/a.py", cwd=clone)
        self.git("commit", "-qm", "cloud result", cwd=clone)
        self.git("push", "-q", "origin", "agentrun/CLOUD", cwd=clone)
        head = self.git("rev-parse", "HEAD", cwd=clone)
        result = clone / "received.json"
        receipt = {"session_id": "wrong-session", "head": head, "model": "haiku",
                   "reply": "COMMITS|PR: local\nSTATUS: done\nTESTS: none\nUNSURE: none"}
        result.write_text(json.dumps(receipt))
        rejected = self.cli("handoff", *args, "finish", "CLOUD", "--result", str(result), code=1)
        self.assertIn("recorded Claude session", rejected["error"])
        result.write_text(json.dumps(receipt | {"session_id": "cloud-session"}))
        self.cli("handoff", *args, "finish", "CLOUD", "--result", str(result))
        returned = self.cli("collect", *args, "CLOUD")
        self.assertEqual(returned["state"], "returned")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=owned["worktree"]), head)

    def queue(self, action, *args):
        return self.cli("merge-queue", "--repo", str(self.repo), action, *args)

    def configure_merge_queue(self, *, mode="auto", method="merge", protected=()):
        self.verifications = self.repo.parent / "verification.jsonl"
        commands = []
        for name in ("mandatory", "standard"):
            script = (
                "import json, pathlib, subprocess, sys\n"
                "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
                "with open(sys.argv[1], 'a') as log:\n"
                "    print(json.dumps([sys.argv[2], head]), file=log)\n"
                "sys.exit(pathlib.Path('gate').exists() and pathlib.Path('src/FAIL.py').exists())\n"
            )
            commands.append({"id": name, "argv": [sys.executable, "-B", "-c", script,
                                                 str(self.verifications), name]})
        self.config = self.repo / ".agentrun/config.json"
        self.config.write_text(json.dumps({
            "merge": {"mode": mode, "method": method, "protected_paths": list(protected)},
            "verification": {"mandatory": commands[:1], "profiles": {"standard": commands[1:]}, "flake_repeats": 1},
        }))

    def queued_fixture(self, job, *, merge=None, legacy=False):
        name = f"src/{job}.py"
        args = ("--repo", str(self.repo), job)
        self.brief(job, scope=[name], merge=merge)
        if legacy:
            self.reserve_legacy_claim(job)
        self.cli("claim", *args, code=1)
        owned = self.cli("claim", *args)
        worktree = Path(owned["worktree"])
        (worktree / name).parent.mkdir(exist_ok=True)
        (worktree / name).write_text("value = 42\n")
        self.git("add", name, cwd=worktree)
        self.git("commit", "-qm", f"Implement {job}", cwd=worktree)
        with sqlite3.connect(self.repo / ".agentrun/state.sqlite3") as db:
            db.execute("UPDATE jobs SET state = 'returned' WHERE id = ?", (job,))
        checked = self.cli("verify", *args, "--override-worker-status", "Fixture")
        self.assertEqual(checked["status"], "pass", checked)
        ready = self.cli("ready", *args)
        return owned | {"ready": ready}

    def queue_merges(self):
        path = self.pull_requests.with_suffix(".merges")
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def main_commit(self, path, text, *, publish=True):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        self.git("add", path)
        self.git("commit", "-qm", f"Main changes {path}")
        head = self.git("rev-parse", "HEAD")
        if publish:
            self.git("push", "-q", "origin", "main")
        else:
            # Put the object in the bare fixture without moving main yet.
            self.git("push", "-q", "origin", "HEAD:refs/heads/fixture-later")
        return head

    def wait_until(self, predicate):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if value := predicate():
                return value
            time.sleep(0.05)
        self.fail("Timed out waiting for merge queue")

    def queue_states(self):
        return {row["job"]: row for row in self.queue("status")["entries"]}

    def project_states(self):
        return {row["id"]: row["state"] for row in self.cli("status", "--repo", str(self.repo))["jobs"]}

    def test_merge_queue_default_and_ready_opt_outs(self):
        self.configure_merge_queue(mode="manual")
        default = json.loads(self.config.read_text())
        del default["merge"]
        self.config.write_text(json.dumps(default))
        self.assertNotIn("merge_queue", self.queued_fixture("DEFAULT")["ready"])
        self.assertFalse(self.queue_states())
        self.configure_merge_queue(protected=["src/PROTECT*.py"])
        self.queued_fixture("PROTECTED")
        self.queued_fixture("OPT_OUT", merge="manual")
        entries = self.queue_states()
        self.assertEqual({job: row["state"] for job, row in entries.items()},
                         {"PROTECTED": "manual", "OPT_OUT": "manual"})
        self.assertIn("protected path", entries["PROTECTED"]["reason"])
        self.assertIn("opts out", entries["OPT_OUT"]["reason"])
        self.assertFalse(self.queue("run")["paused"])
        self.assertFalse(self.queue_merges())
        self.assertTrue(all(state == "ready" for state in self.project_states().values()))

    def test_merge_queue_pause_remove_resume_and_workspace(self):
        self.configure_merge_queue()
        self.assertTrue(self.queue("pause")["paused"])
        self.queued_fixture("REMOVE")
        self.queued_fixture("KEEP")
        paused = self.queue("run")
        self.assertEqual([row["job"] for row in paused["entries"]], ["REMOVE", "KEEP"])
        self.queue("remove", "REMOVE")
        page = Path(self.cli("workspace", "--repo", str(self.repo), "build")["file"]).read_text()
        for content in ("Merge queue", "paused", "KEEP · queued", "REMOVE · removed"):
            self.assertIn(content, page)
        self.assertFalse(self.queue("resume")["paused"])
        self.wait_until(lambda: self.project_states()["KEEP"] == "merged")
        self.assertEqual(self.project_states()["REMOVE"], "ready")
        self.assertEqual([row["branch"] for row in self.queue_merges()], ["agentrun/KEEP"])

    def test_merge_queue_retests_if_main_moves_after_publication(self):
        self.configure_merge_queue(method="squash")
        self.queue("pause")
        owned = self.queued_fixture("RACE")
        first = self.main_commit("main-first", "first\n")
        latest = self.main_commit("main-latest", "latest\n", publish=False)
        marker = self.repo.parent / "move-main"
        marker.write_text(latest)
        self.env["FAKE_MAIN_MOVE"] = str(marker)

        git_log = self.repo.parent / "git-argv.jsonl"
        wrapper = self.repo.parent / "bin/git"
        real_git = shutil.which("git")
        wrapper.write_text(f"#!{sys.executable}\n" + """
import json
import os
import sys
if log := os.environ.get("FAKE_GIT_LOG"):
    with open(log, "a") as stream:
        print(json.dumps([os.getcwd(), sys.argv[1:]]), file=stream)
os.execv(%r, ["git", *sys.argv[1:]])
""" % real_git)
        wrapper.chmod(0o700)
        self.env["FAKE_GIT_LOG"] = str(git_log)
        (self.repo / "main-first").write_text("dirty manager file\n")
        (self.repo / "untracked-manager").write_text("preserve\n")
        manager_state = self.git("status", "--porcelain=v1")
        self.verifications.write_text("")
        self.queue("resume")
        self.wait_until(lambda: not self.queue_states())
        self.assertEqual(self.project_states()["RACE"], "merged")
        self.assertEqual(self.git("rev-parse", "HEAD"), latest)
        self.assertEqual(self.git("status", "--porcelain=v1"), manager_state)
        self.assertEqual((self.repo / "main-first").read_text(), "dirty manager file\n")
        self.assertEqual((self.repo / "untracked-manager").read_text(), "preserve\n")
        self.assertFalse(Path(owned["worktree"]).exists())
        self.assert_branch_absent("refs/heads/agentrun/RACE", cwd=self.origin)
        self.assert_branch_absent("refs/heads/agentrun/RACE", cwd=self.repo)

        merges = self.queue_merges()
        self.assertEqual([(row["base"], row["method"]) for row in merges], [(latest, "squash")])
        checks = [json.loads(line) for line in self.verifications.read_text().splitlines()]
        self.assertEqual([check[0] for check in checks], ["mandatory", "standard"] * 2)
        self.assertEqual([self.git("rev-parse", f"{checks[i][1]}~2") for i in (0, 2)], [first, latest])
        self.assertEqual(checks[-1][1], merges[0]["head"])
        history = [json.loads(line) for line in git_log.read_text().splitlines()]
        pushes = [argv for _, argv in history if "push" in argv]
        ref = "refs/heads/agentrun/RACE"
        self.assertEqual(len(pushes), 3)
        self.assertIn(f"--force-with-lease={ref}:{owned['ready']['head']}", pushes[0])
        self.assertIn(f"--force-with-lease={ref}:{checks[0][1]}", pushes[1])
        self.assertTrue(all(any(arg.endswith(":" + ref) or arg == ref for arg in push) for push in pushes))
        self.assertFalse(any(cwd == str(self.repo) and set(argv) & {"checkout", "reset", "rebase", "switch"}
                             for cwd, argv in history))
        self.assertTrue(any("moved before merge" in row["reason"] for row in self.queue("status")["recent"]))

    def test_merge_queue_failures_do_not_stop_later_jobs(self):
        self.configure_merge_queue()
        self.main_commit("src/CONFLICT.py", "original\n")
        self.queue("pause")
        expected = {"CONFLICT": "Rebase failed", "FAIL": "Verification failed", "SCOPE": "Scope violation",
                    "DRAFT": "draft", "REVIEW": "requested changes"}
        jobs = {job: self.queued_fixture(job) for job in (*expected, "NEXT")}
        with sqlite3.connect(self.repo / ".agentrun/state.sqlite3") as db:
            spec = json.loads(db.execute("SELECT spec FROM jobs WHERE id = 'SCOPE'").fetchone()[0])
            spec["leave_alone"] = ["src/SCOPE.py"]
            db.execute("UPDATE jobs SET spec = ? WHERE id = 'SCOPE'", (json.dumps(spec),))
        prs = json.loads(self.pull_requests.read_text())
        prs["agentrun/DRAFT"]["isDraft"] = True
        prs["agentrun/REVIEW"]["latestReviews"] = [{"state": "CHANGES_REQUESTED"}]
        self.pull_requests.write_text(json.dumps(prs))
        self.main_commit("src/CONFLICT.py", "conflicting main\n")
        self.main_commit("gate", "fail this profile only for FAIL\n")
        self.queue("resume")
        self.wait_until(lambda: self.project_states()["NEXT"] == "merged")
        self.assertEqual([row["branch"] for row in self.queue_merges()], ["agentrun/NEXT"])
        states, entries = self.project_states(), self.queue_states()
        for job, reason in expected.items():
            with self.subTest(job=job):
                self.assertEqual(states[job], "needs-attention")
                self.assertEqual(entries[job]["state"], "needs-attention")
                self.assertIn(reason, entries[job]["reason"])
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=jobs[job]["worktree"]),
                                 jobs[job]["ready"]["head"])
        events = [json.loads(line) for line in (self.repo / ".agentrun/metrics/events.jsonl").read_text().splitlines()]
        self.assertEqual({event["job"] for event in events if event.get("decision") == "needs-attention"},
                         set(expected))

    def test_merge_queue_runners_serialize_and_use_previous_merge(self):
        self.configure_merge_queue()
        self.queue("pause")
        self.queued_fixture("FIRST")
        self.queued_fixture("SECOND")
        gate = self.repo.parent / "allow-merge"
        self.env["FAKE_MERGE_GATE"] = str(gate)
        self.queue("resume")
        self.wait_until(gate.with_suffix(".pid").exists)
        with subprocess.Popen(
            [sys.executable, "-B", "-m", "agentrun", "merge-queue", "--repo", str(self.repo), "run"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as contender:
            try:
                self.assertEqual(self.queue_states()["SECOND"]["state"], "queued")
                self.assertFalse(self.queue_merges())
            finally:
                gate.touch()
            _, error = contender.communicate(timeout=15)
            self.assertEqual(contender.returncode, 0, error)
        self.assertEqual(self.project_states(), {"FIRST": "merged", "SECOND": "merged"})
        first, second = self.queue_merges()
        self.assertEqual((first["branch"], second["branch"]), ("agentrun/FIRST", "agentrun/SECOND"))
        self.assertEqual(second["base"], first["tip"])

    def test_merge_queue_recover_reconciles_crash_after_starting_merge(self):
        self.configure_merge_queue()
        self.queue("pause")
        self.queued_fixture("CRASH", legacy=True)
        self.queued_fixture("AFTER")
        gate = self.repo.parent / "allow-merge"
        self.env["FAKE_MERGE_GATE"] = str(gate)
        self.queue("resume")
        pidfile = gate.with_suffix(".pid")
        self.wait_until(pidfile.exists)
        pid = int(pidfile.read_text())
        os.kill(pid, signal.SIGKILL)
        try:
            # The in-flight gh request still owns the lock after its parent dies.
            self.assertFalse(self.cli("recover", "--repo", str(self.repo)))
            self.assertEqual(self.queue_states()["AFTER"]["state"], "queued")
        finally:
            gate.touch()
        self.wait_until(self.queue_merges)
        def recovered():
            result = self.cli("recover", "--repo", str(self.repo))
            return next((row for row in result if row["job"] == "CRASH"), None)
        self.assertIn("recovered · merged", self.wait_until(recovered)["recovery"])
        self.wait_until(lambda: self.project_states()["AFTER"] == "merged")
        self.assertEqual([row["branch"] for row in self.queue_merges()], ["codex/CRASH", "agentrun/AFTER"])

    def test_merge_queue_ready_starts_runner_when_unpaused(self):
        self.configure_merge_queue(method="rebase")
        ready = self.queued_fixture("AUTOSTART")["ready"]
        self.assertEqual(ready["merge_queue"]["state"], "queued")
        self.wait_until(lambda: not self.queue_states())
        self.assertEqual(self.project_states()["AUTOSTART"], "merged")
        self.assertEqual([row["method"] for row in self.queue_merges()], ["rebase"])

    def test_merge_queue_checks_protected_paths_again_after_enqueue(self):
        self.configure_merge_queue()
        self.queue("pause")
        self.queued_fixture("LATE")
        self.configure_merge_queue(protected=["src/LATE.py"])
        self.queue("resume")
        entry = self.wait_until(lambda: (row if (row := self.queue_states()["LATE"])["state"] == "manual" else None))
        self.assertIn("protected path", entry["reason"])
        self.assertEqual(self.project_states()["LATE"], "ready")
        self.assertFalse(self.queue_merges())

"""Verify claimed work against fresh Git refs and trusted test configuration."""

import fnmatch
import hashlib
import json
import os
import platform
import re
import subprocess
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from . import attempts, claim, policy, processes, project

OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
VERIFIABLE_STATES = ("returned", "verified", "ready", "needs-attention")


def init_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS verification (
        job TEXT PRIMARY KEY REFERENCES jobs(id), report TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS merge_checks (
        head TEXT, other TEXT, base TEXT, status TEXT NOT NULL,
        PRIMARY KEY(head, other, base)
    )""")


def details(db, job):
    try:
        row = db.execute("SELECT details FROM job_claims WHERE job_id = ?", (job,)).fetchone()
    except sqlite3.OperationalError as error:
        raise ValueError("Job has no claim") from error
    if row is None:
        raise ValueError("Job has no claim")
    return json.loads(row["details"])


def matches(path, patterns):
    return any(path == pattern.rstrip("/") or path.startswith(pattern.rstrip("/") + "/")
               or fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def clean(repo, generated=()):
    result = processes.run(["git", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching"],
                           cwd=repo)
    if result.returncode:
        raise ValueError("Cannot read worktree cleanliness")
    records = os.fsdecode(result.stdout).split("\0")
    # Ignored files are outputs (caches, app logs); only tracked changes and untracked,
    # unignored files the worker may have forgotten to commit make a worktree unclean.
    return all(record[:2] == "!!" or (record[:2] == "??" and matches(record[3:], generated))
               for record in records if record)


def paths(repo, base, head):
    result = processes.run(["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"], cwd=repo)
    if result.returncode:
        raise ValueError("Cannot determine changed paths")
    return sorted(set(os.fsdecode(result.stdout).strip("\0").split("\0")) - {""})


def history(repo, base, head):
    touched = set()
    merge_commits = []
    lines = claim.git(repo, "rev-list", "--parents", f"{base}..{head}").splitlines()
    for line in lines:
        commit, *parents = line.split()
        if len(parents) != 1:
            merge_commits.append(commit)
            continue
        touched.update(paths(repo, parents[0], commit))
    return sorted(touched), merge_commits


def code_changes(repo, base, head, spec):
    changed = paths(repo, base, head)
    touched, merges = history(repo, base, head)
    every = sorted(set(changed) | set(touched))
    # leave_alone and runner metadata block; may_touch is advisory and only reported.
    violations = [path for path in every if matches(path, spec["leave_alone"])
                  or path.split("/", 1)[0] in (".git", ".agentrun")]
    notes = [path for path in every if path not in violations and not matches(path, spec["may_touch"])]
    return changed, touched, merges, violations, notes


def fetch_main(repo):
    claim.git(repo, "fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    return claim.git(repo, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")


def refs(repo, directory, info):
    relative = Path(info["worktree"])
    registration = claim.worktrees(repo).get(relative, set())
    branch = info["branch"]
    expected = f"branch refs/heads/{branch}" if branch else "detached"
    if relative.is_symlink() or expected not in registration:
        raise ValueError("Worktree no longer matches its claim")
    head = claim.git(relative, "rev-parse", "HEAD")
    main = fetch_main(repo)
    others = {}
    if branch:
        for path in sorted(directory.glob("*.json")):
            if path.is_symlink():
                raise ValueError("Unexpected symlink in claim registry")
            record = json.loads(path.read_text(encoding="utf-8"))
            name = record["branch"]
            if name and name != branch:
                ref = f"refs/heads/{name}"
                if "head" in record or claim.ref_exists(repo, ref):
                    others[name] = claim.git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    return relative, head, main, others


def merge_check(db, repo, head, other):
    try:
        base = claim.git(repo, "merge-base", head, other)
    except ValueError:
        return {"head": head, "other": other, "base": None, "status": "infrastructure"}
    cached = db.execute("SELECT status FROM merge_checks WHERE head = ? AND other = ? AND base = ?",
                        (head, other, base)).fetchone()
    if cached:
        status = cached["status"]
    else:
        result = processes.run(["git", "merge-tree", "--write-tree", "-z", head, other], cwd=repo)
        first = result.stdout.split(b"\0", 1)[0].decode(errors="replace")
        if OID.fullmatch(first) and result.returncode in (0, 1):
            status = "clean" if result.returncode == 0 else "conflict"
            with db:
                db.execute("INSERT OR IGNORE INTO merge_checks VALUES (?, ?, ?, ?)", (head, other, base, status))
        else:
            status = "infrastructure"
    return {"head": head, "other": other, "base": base, "status": status}


def digest(value):
    return hashlib.sha256(project.json_text(value).encode()).hexdigest()


def profile_commands(profiles, name, ancestors=()):
    if name in ancestors:
        raise ValueError("Verification profile inheritance contains a cycle")
    entry = profiles.get(name)
    if isinstance(entry, list):
        return entry
    if not isinstance(entry, dict) or not isinstance(entry.get("commands", []), list):
        raise ValueError(f"Configure verification profile {name}")
    inherits = entry.get("inherits", [])
    if not isinstance(inherits, list) or any(not isinstance(parent, str) or not project.JOB_ID.fullmatch(parent) for parent in inherits):
        raise ValueError(f"Verification profile {name} inherits must contain profile names")
    commands = []
    for parent in inherits:
        commands.extend(profile_commands(profiles, parent, (*ancestors, name)))
    return commands + entry.get("commands", [])


def verification_config(repo, spec):
    settings = policy.settings(repo)["verification"]
    if not isinstance(settings, dict):
        raise ValueError("verification must be an object")
    profile = spec["verification_profile"]
    profiles = settings.get("profiles", {})
    if not isinstance(profiles, dict) or profile not in profiles:
        raise ValueError(f"Configure verification profile {profile}")
    for key in ("mandatory", "generated", "known_flaky"):
        if not isinstance(settings.get(key, []), list):
            raise ValueError(f"verification.{key} must be an array")
    for key in ("generated", "known_flaky"):
        values = settings.get(key, [])
        if any(not isinstance(value, str) or not value for value in values):
            raise ValueError(f"verification.{key} must contain nonempty strings")
    commands = settings.get("mandatory", []) + profile_commands(profiles, profile)
    checked = {}
    for command in commands:
        if not isinstance(command, dict):
            raise ValueError("Verification commands must be objects")
        name = command.get("id")
        if not isinstance(name, str) or not project.JOB_ID.fullmatch(name):
            raise ValueError("Verification command ID must be a simple identifier")
        if name in checked and checked[name] != command:
            raise ValueError(f"Conflicting verification definitions for {name}")
        argv = command.get("argv")
        rerun = command.get("rerun_argv", argv)
        for args in (argv, rerun):
            if not isinstance(args, list) or not args or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in args):
                raise ValueError(f"Verification command {name} requires argument arrays")
        timeout = command.get("timeout_seconds", 300)
        if type(timeout) is not int or timeout < 1:
            raise ValueError(f"Verification command {name} requires a positive timeout")
        env = command.get("env", {})
        if not isinstance(env, dict) or any(not isinstance(value, str) or not key or "=" in key or "\0" in key + value
                                           for key, value in env.items()):
            raise ValueError(f"Verification command {name} environment must be a string map")
        checked[name] = command
    delegated = settings.get("tests_in_ci")
    if delegated is not None and (not isinstance(delegated, str) or not delegated.strip()):
        raise ValueError("verification.tests_in_ci must name the pull request check that runs the tests")
    if delegated:
        # Code compatibility is the repository's CI check; agentrun keeps only the job checks.
        return settings, []
    if not checked and spec["type"] == "code" and settings.get("allow_empty") is not True:
        raise ValueError("Code verification requires configured test commands or explicit verification.allow_empty")
    repeats = settings.get("flake_repeats", 2)
    if type(repeats) is not int or not 1 <= repeats <= 10:
        raise ValueError("flake_repeats must be an integer from 1 to 10")
    return settings, list(checked.values())


@contextmanager
def scratch(repo, commit):
    with tempfile.TemporaryDirectory(prefix="agentrun-verify-") as root:
        path = Path(root) / "checkout"
        claim.git(repo, "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", str(path), commit)
        try:
            yield path
        finally:
            claim.git(repo, "worktree", "remove", "--force", str(path))


def test_once(repo, commit, command, argv, logfile):
    started = time.monotonic()
    try:
        with scratch(repo, commit) as checkout:
            env = policy.worker_env("agy") | command.get("env", {})
            result = processes.run(argv, cwd=checkout, env=env, inherit=False, timeout=command.get("timeout_seconds", 300))
    except subprocess.TimeoutExpired:
        return {"status": "infrastructure", "reason": "timeout", "elapsed_seconds": time.monotonic() - started}
    except (ValueError, OSError):
        return {"status": "infrastructure", "reason": "command or checkout failed", "elapsed_seconds": time.monotonic() - started}
    with logfile.open("wb") as log:
        for heading, output in ((b"stdout", result.stdout), (b"stderr", result.stderr)):
            log.write(b"--- " + heading + b" ---\n")
            if len(output) > 65536:
                log.write(b"[showing the last 64 KiB]\n")
            log.write(output[-65536:] + b"\n")
    return {"status": "pass" if result.returncode == 0 else "fail", "exit_code": result.returncode,
            "elapsed_seconds": time.monotonic() - started}


def test_suite(repo, head, main, command, settings, directory):
    name = command["id"]
    first = test_once(repo, head, command, command["argv"], directory / f"{name}-first.log")
    report = {"id": command["id"], "status": first["status"], "first": first}
    if first["status"] != "fail":
        return report
    isolated = command.get("rerun_argv", command["argv"])
    reruns = [test_once(repo, head, command, isolated, directory / f"{name}-rerun-{number}.log")
              for number in range(settings.get("flake_repeats", 2))]
    report["reruns"] = reruns
    if any(item["status"] == "infrastructure" for item in reruns):
        report["status"] = "infrastructure"
    elif all(item["status"] == "pass" for item in reruns):
        # Passing on rerun is a flake: accepted, and named in the report for follow-up.
        report["status"] = "flake"
    else:
        baseline = test_once(repo, main, command, isolated, directory / f"{name}-baseline.log")
        report["baseline"] = baseline
        if baseline["status"] == "fail":
            report["status"] = "baseline_also_failed"
        elif baseline["status"] == "infrastructure":
            report["status"] = "infrastructure"
    return report


def run_profile(repo, head, main, settings, commands):
    directory = attempts.private_directory(repo, f"verify-{uuid.uuid4().hex}")
    suites = [test_suite(repo, head, main, command, settings, directory) for command in commands]
    return str(directory.relative_to(repo)), suites


def failing_suites(suites):
    return [suite for suite in suites if suite["status"] not in ("pass", "flake")]


def worker_succeeded(status, successes):
    if not isinstance(status, str):
        return False
    normalized = re.sub(r"^[\s*_`]+|[\s*_`]+$", "", status)
    normalized = re.sub(r"[\s.,;:!?*_`]+$", "", normalized).casefold()
    if not normalized:
        return False
    for item in successes:
        target = item.strip().casefold()
        if target and re.match(rf"{re.escape(target)}(?:$|\s|[^\w\s])", normalized):
            return True
    return False


def verify(db, repo, job, *, override_worker_status=None):
    if override_worker_status is not None:
        if not isinstance(override_worker_status, str) or not override_worker_status.strip():
            raise ValueError("Worker status override reason cannot be empty")
        override_worker_status = override_worker_status.strip()
    row = project.get_job(db, job)
    if row["state"] not in VERIFIABLE_STATES:
        raise ValueError("Collect a valid worker reply before verification")
    spec = json.loads(row["spec"])
    settings, commands = verification_config(repo, spec)
    successes = settings.get("successful_statuses", ["done", "complete", "completed", "success", "passed", "ok"])
    if not isinstance(successes, list) or any(not isinstance(status, str) for status in successes):
        raise ValueError("successful_statuses must contain strings")
    with closing(attempts.connect()) as shared:
        attempt = attempts.latest(shared, repo, job)
        collected = json.loads(attempt["result"]) if attempt is not None and attempt["result"] else {}
    reply = collected.get("reply") or {}
    worker_passed = worker_succeeded(reply.get("STATUS", ""), successes)
    override_used = override_worker_status is not None and not worker_passed
    override_reason = override_worker_status if override_used else None
    status_accepted = worker_passed or override_used
    info = details(db, job)
    common = claim.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with claim.repository_lock(common) as directory:
        init_schema(db)
        worktree, head, main, others = refs(repo, directory, info)
        previous = load_report(db, job)
        # An unchanged head on an unchanged main under the same policy has already passed:
        # running the suites again proves nothing new.
        if (previous and previous.get("status") == "pass" and previous.get("head") == head
                and previous.get("main") == main and previous.get("policy") == digest(settings)
                and status_accepted and clean(worktree, settings.get("generated", []) if info["branch"] else ())):
            previous["reused"] = True
            with db:
                db.execute("UPDATE jobs SET state = 'verified' WHERE id = ? AND state != 'ready'", (job,))
            return previous
        generated = settings.get("generated", [])
        base = claim.git(repo, "merge-base", head, main)
        changed, touched, merges_in_history, violations, scope_notes = (
            code_changes(repo, base, head, spec) if info["branch"] else ([], [], [], [], [])
        )
        pristine = clean(worktree, generated if info["branch"] else ())
        original_present = processes.run(["git", "merge-base", "--is-ancestor", info["base"], base], cwd=repo).returncode == 0
        merges = {name: merge_check(db, repo, head, commit) for name, commit in
                  ({"origin/main": main} | others).items()} if info["branch"] else {}
        # Only main must merge cleanly; other open branches are reported for information.
        mandatory_git = pristine and original_present and not violations and (
            bool(changed) and merges.get("origin/main", {}).get("status") == "clean"
            if info["branch"] else head == info["head"]
        )
    test_log, suites = (run_profile(repo, head, main, settings, commands)
                        if mandatory_git and status_accepted else (None, []))
    with claim.repository_lock(common) as directory:
        _, last_head, last_main, last_others = refs(repo, directory, info)
        stable = (head, main) == (last_head, last_main)
        final_clean = clean(worktree, generated if info["branch"] else ())
        good = stable and final_clean and mandatory_git and status_accepted and not failing_suites(suites)
        report = {
            "job": job, "status": "pass" if good else "fail", "head": head, "base": base, "main": main,
            "open_branches": others, "profile": spec["verification_profile"], "policy": digest(settings),
            "environment": {"system": platform.system(), "machine": platform.machine(), "python": platform.python_version(),
                            "commands": [command["id"] for command in commands]},
            "test_logs": test_log,
            "tests_in_ci": settings.get("tests_in_ci"),
            "clean": pristine and final_clean, "refs_stable": stable,
            "claim_base_preserved": original_present, "worker_reported_success": worker_passed,
            "worker_status_overridden": override_used, "worker_status_override_reason": override_reason,
            "changed_paths": changed, "paths_in_history": touched, "merge_commits": merges_in_history,
            "scope_violations": violations, "scope_notes": scope_notes, "merge_checks": merges, "tests": suites,
        }
        with db:
            db.execute("BEGIN IMMEDIATE")
            if project.get_job(db, job)["state"] not in VERIFIABLE_STATES:
                raise ValueError("Job state changed during verification")
            db.execute("INSERT INTO verification VALUES (?, ?) ON CONFLICT(job) DO UPDATE SET report = excluded.report",
                       (job, project.json_text(report)))
            db.execute("UPDATE jobs SET state = ? WHERE id = ?", ("verified" if good else "returned", job))
    return report


def load_report(db, job):
    init_schema(db)
    row = db.execute("SELECT report FROM verification WHERE job = ?", (job,)).fetchone()
    return json.loads(row["report"]) if row else None


def require_current(db, repo, directory, job, info):
    report = load_report(db, job)
    if not report or report["status"] != "pass":
        raise ValueError("A passing verification report is required")
    spec = json.loads(project.get_job(db, job)["spec"])
    settings, _ = verification_config(repo, spec)
    worktree, head, main, others = refs(repo, directory, info)
    if (head != report["head"] or main != report["main"]
            or report["policy"] != digest(settings)
            or not clean(worktree, settings.get("generated", []) if info["branch"] else ())):
        report["status"] = "stale"
        with db:
            db.execute("UPDATE verification SET report = ? WHERE job = ?", (project.json_text(report), job))
            db.execute("UPDATE jobs SET state = 'returned' WHERE id = ? AND state IN ('verified', 'ready')", (job,))
        raise ValueError("Verification is stale. Run verify again.")
    return report, worktree


def trial_tree(repo, left, right):
    result = processes.run(["git", "merge-tree", "--write-tree", "-z", left, right], cwd=repo)
    tree = result.stdout.partition(b"\0")[0].decode(errors="replace")
    if result.returncode == 0 and OID.fullmatch(tree):
        return {"status": "clean", "tree": tree}
    if result.returncode == 1 and OID.fullmatch(tree):
        return {"status": "conflict"}
    return {"status": "infrastructure"}


def trial_commit(repo, left, right, tree):
    git_args = ["git", "commit-tree", tree, "-p", left]
    if right != left:
        git_args.extend(("-p", right))
    identification = {
        "GIT_AUTHOR_NAME": "Agent Runner", "GIT_AUTHOR_EMAIL": "trial@agentrun.invalid",
        "GIT_COMMITTER_NAME": "Agent Runner", "GIT_COMMITTER_EMAIL": "trial@agentrun.invalid",
    }
    result = processes.run([*git_args, "-m", "Agent Runner trial merge"], cwd=repo, env=identification)
    commit = result.stdout.decode(errors="replace").strip()
    if result.returncode or not OID.fullmatch(commit):
        raise ValueError("Unable to create the temporary trial commit")
    return commit


def trial_merge(db, repo, left, right, profile):
    if left == right:
        raise ValueError("Select two different jobs for a trial merge")
    common = claim.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with claim.repository_lock(common):
        job_rows = [project.get_job(db, key) for key in (left, right)]
        claims = [details(db, key) for key in (left, right)]
        if any(not info["branch"] for info in claims):
            raise ValueError("Trial merges require two code claims")
        if any(row["state"] not in VERIFIABLE_STATES for row in job_rows):
            raise ValueError("Collect both jobs before testing their trial merge")
        settings, commands = verification_config(repo, {"type": "code", "verification_profile": profile})
        claim.git(repo, "fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
        main = claim.git(repo, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
        heads = [claim.git(repo, "rev-parse", "--verify", f"refs/heads/{info['branch']}^{{commit}}") for info in claims]
        trial = main
        merges = []
        for key, head in zip((left, right), heads):
            report = trial_tree(repo, trial, head)
            merges.append({"job": key, **report})
            if report["status"] != "clean":
                break
            trial = trial_commit(repo, trial, head, report["tree"])
        compatible = len(merges) == 2 and all(merge["status"] == "clean" for merge in merges)
    log = attempts.private_directory(repo, f"trial-{uuid.uuid4().hex}")
    suites = [test_suite(repo, trial, main, command, settings, log) for command in commands] if compatible else []
    passed = compatible and all(suite["status"] in ("pass", "flake") for suite in suites)
    report = {"status": "pass" if passed else "fail", "jobs": [left, right], "main": main,
              "heads": dict(zip((left, right), heads)), "profile": profile,
              "policy": digest(settings), "merges": merges, "tests": suites,
              "test_logs": str(log.relative_to(repo)) if suites else None}
    with (log / "trial.json").open("x", encoding="utf-8") as file:
        file.write(project.json_text(report) + "\n")
    return report

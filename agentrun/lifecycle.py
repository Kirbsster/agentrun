"""Publish verified branches, serialize auto-merges and reconcile completed jobs."""

import fcntl
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import attempts, claim, policy, processes, project, records, verify

QUEUE_ACTIVE = ("running", "merging", "confirming")
QUEUE_ERRORS = (OSError, ValueError, subprocess.TimeoutExpired)
AUTO_DISPATCH_ERRORS = (*QUEUE_ERRORS, sqlite3.Error)


def verify_job(db, repo, job, *, override_worker_status=None):
    """Run verification, also admitting a no-reply attempt under an explicit worker status override."""
    admitted = (override_worker_status is not None and override_worker_status.strip()
                and admit_no_reply(db, repo, job))
    try:
        return verify.verify(db, repo, job, override_worker_status=override_worker_status)
    except BaseException:
        if admitted:
            with db:
                db.execute("UPDATE jobs SET state = 'failed' WHERE id = ? AND state = 'returned'", (job,))
        raise


def admit_no_reply(db, repo, job):
    row = project.get_job(db, job)
    if row["state"] != "failed" or json.loads(row["spec"])["type"] != "code":
        return False
    with closing(attempts.connect()) as shared:
        attempt = attempts.latest(shared, repo, job)
    result = json.loads(attempt["result"]) if attempt is not None and attempt["result"] else None
    if result is None:
        return False
    info = verify.details(db, job)
    diff = processes.run(["git", "diff", "--quiet", info["head"], "HEAD", "--"], cwd=info["worktree"])
    if diff.returncode != 1:
        if result.get("reply") is None:
            raise ValueError("The attempt left no reply and no committed work to verify")
        raise ValueError("The failed attempt left no committed work to verify")
    with db:
        db.execute("UPDATE jobs SET state = 'returned' WHERE id = ? AND state = 'failed'", (job,))
    return True


def registry(repo, directory, job):
    path = claim.record_path(repo, directory, job)
    if not path.is_file() or path.is_symlink():
        raise ValueError("Claim registry entry is missing")
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("job") != job or record.get("repo") != str(repo):
        raise ValueError("Claim registry entry belongs to a different job")
    return path, record


def marker(record):
    return f"<!-- agentrun-claim:{record['token']} -->"


def pr_view(repo, record, *, review=False):
    target, digest = claim.publication_target(repo)
    if target != record["github_repo"] or digest != record["origin_digest"]:
        raise ValueError("Origin changed since this claim was reserved")
    number = str(record["pr"]["number"])
    fields = "number,body,isDraft,state,headRefOid,headRefName,baseRefName,isCrossRepository,mergedAt"
    if review:
        fields += ",reviewDecision,latestReviews"
    pr = claim.invoke(["gh", "pr", "view", number, "--repo", target, "--json", fields], repo, answer=True)
    if (pr.get("number") != record["pr"]["number"] or pr.get("headRefName") != record["branch"]
            or pr.get("baseRefName") != "main" or pr.get("isCrossRepository") is not False
            or marker(record) not in (pr.get("body") or "")):
        raise ValueError("PR no longer matches the original claim")
    return pr


def confirmed_pr_head(repo, record, head, **options):
    for attempt in range(6):
        pr = pr_view(repo, record, **options)
        if pr.get("state") != "OPEN":
            raise ValueError("The claim PR is no longer open")
        if pr.get("headRefOid") == head:
            return pr
        if attempt < 5:
            time.sleep(0.5)
    raise ValueError("GitHub has not confirmed the verified head. Retry ready after it updates.")


def ci_check(repo, record, head, name, *, timeout, interval=20):
    """Wait for the named CI check on this exact commit; return its conclusion."""
    deadline = time.monotonic() + timeout
    while True:
        result = processes.run(["gh", "api", f"repos/{record['github_repo']}/commits/{head}/check-runs",
                                "-f", f"check_name={name}", "-X", "GET",
                                "--jq", "[.check_runs[] | {status, conclusion, url: .html_url, id}]"], cwd=repo)
        runs = json.loads(result.stdout or "[]") if result.returncode == 0 else []
        latest = max(runs, key=lambda run: run["id"], default=None)
        if latest and latest["status"] == "completed":
            return latest["conclusion"], latest["url"]
        if time.monotonic() >= deadline:
            return "timed_out", latest["url"] if latest else None
        time.sleep(interval)


def ready(db, repo, job, *, wait_ci=True):
    result = mark_ready(db, repo, job)
    check = policy.settings(repo)["verification"].get("tests_in_ci")
    if not check or not wait_ci:
        return result
    common = claim.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with claim.repository_lock(common) as directory:
        _, record = registry(repo, directory, job)
    timeout = policy.settings(repo)["verification"].get("ci_timeout_seconds", 3600)
    conclusion, url = ci_check(repo, record, result["head"], check, timeout=timeout)
    result |= {"ci": {"check": check, "conclusion": conclusion, "url": url}}
    if conclusion != "success":
        # A red or missing check sends the job back: the human is only asked to merge green PRs.
        claim.invoke(["gh", "pr", "ready", str(record["pr"]["number"]),
                      "--undo", "--repo", record["github_repo"]], repo)
        with db:
            db.execute("UPDATE jobs SET state = 'returned' WHERE id = ? AND state = 'ready'", (job,))
        result["state"] = "returned"
    return result


def mark_ready(db, repo, job):
    row = project.get_job(db, job)
    if row["state"] not in ("verified", "ready"):
        raise ValueError("Verify the job before marking it ready")
    info = verify.details(db, job)
    if not info["branch"]:
        raise ValueError("Use accept for report-only jobs")
    config = policy.merge_settings(repo)
    common = claim.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with claim.repository_lock(common) as directory:
        row = project.get_job(db, job)
        if row["state"] not in ("verified", "ready"):
            raise ValueError("Verify the job before marking it ready")
        spec = json.loads(row["spec"])
        if config["mode"] == "auto" and "merge" in spec and spec["merge"] != "manual":
            raise ValueError('Job merge must be "manual" when specified')
        entry = queue_entry(db, job)
        if entry and entry["state"] in QUEUE_ACTIVE:
            raise ValueError("The merge queue is processing this job")
        path, record = registry(repo, directory, job)
        report, _ = verify.require_current(db, repo, directory, job, info)
        if entry and entry["state"] == "queued" and entry["head"] != report["head"]:
            raise ValueError("Remove the previous queue entry before marking a new head ready")
        pr = pr_view(repo, record)
        if pr.get("state") != "OPEN":
            raise ValueError("The claim PR is no longer open")
        head = report["head"]
        previous_head = record.get("published_head", record["head"])
        ref = f"refs/heads/{record['branch']}"
        remote = claim.git(repo, "ls-remote", "--heads", "origin", ref)
        if remote not in (f"{previous_head}\t{ref}", f"{head}\t{ref}"):
            raise ValueError("Remote branch does not match a runner-owned publication")
        if remote != f"{head}\t{ref}":
            claim.git(repo, "push", f"--force-with-lease={ref}:{previous_head}", "origin", f"{head}:{ref}")
        if record.get("published_head") != head:
            record["published_head"] = head
            claim.store_record(path, record)
        pr = confirmed_pr_head(repo, record, head)
        verify.require_current(db, repo, directory, job, info)

        number = str(record["pr"]["number"])
        # Render only runner-owned verification data into the external PR.
        lines = [f"Agent Runner job {job}", "", f"Verified commit `{head}` against `{report['main']}`.",
                 "", f"Verification profile `{report['profile']}`.", ""]
        lines += [f"- {suite['id']} · {suite['status']}" for suite in report["tests"]]
        provider = json.loads(row["route"])["provider"]
        workers = policy.settings(repo)["workers"]
        profile = workers.get(provider, {}) if isinstance(workers, dict) else {}
        footer = profile.get("pr_footer") if isinstance(profile, dict) else None
        if footer:
            if not isinstance(footer, str) or len(footer) > 240 or not footer.isprintable():
                raise ValueError("pr_footer must be a single printable line")
            lines += ["", footer]
        lines += ["", marker(record), ""]
        if row["state"] != "ready" or pr["isDraft"]:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as body:
                body.write("\n".join(lines))
                body.flush()
                claim.invoke(["gh", "pr", "edit", number, "--repo", record["github_repo"],
                              "--body-file", body.name], repo)
            if pr["isDraft"]:
                claim.invoke(["gh", "pr", "ready", number, "--repo", record["github_repo"]], repo)
        with db:
            db.execute("UPDATE jobs SET state = 'ready' WHERE id = ?", (job,))
            queued = queue_ready(db, repo, job, spec, report, config)
    result = {"job": job, "state": "ready", "pr": info["pr"], "head": head}
    return result | {"merge_queue": queued} if queued else result


def preserved(reason):
    return {"status": "preserved", "reason": reason}


def cleanup_done(part):
    return part is not None and part["status"] in ("removed", "absent")


def disposable_paths(path, generated):
    result = processes.run([
        "git", "status", "--porcelain=v1", "-z", "--no-renames", "--ignore-submodules=none",
        "--untracked-files=all", "--ignored=matching",
    ], cwd=path)
    if result.returncode:
        raise ValueError("Cannot read worktree cleanliness")
    generated_paths = []
    for entry in os.fsdecode(result.stdout).split("\0"):
        if not entry or entry.startswith("!! "):
            continue
        if not entry.startswith("?? "):
            raise ValueError("Worktree has modified or staged tracked files")
        name = entry[3:]
        if not verify.matches(name, generated):
            raise ValueError(f"Worktree has an untracked file outside verification.generated: {name!r}")
        generated_paths.append(name)
    return generated_paths


def cleanup_worktree(repo, record, head):
    path = Path(record["worktree"])
    branch = record["branch"]
    ref = f"refs/heads/{branch}" if branch else "HEAD"
    expected = f"branch {ref}" if branch else "detached"

    def registration():
        if path.resolve() != path:
            raise ValueError("Worktree path contains a symlink")
        listed = claim.worktrees(repo).get(path)
        if listed is None and not path.exists():
            return ()
        if not listed or expected not in listed:
            raise ValueError("Worktree is not registered on the runner-owned branch or detached snapshot")
        if not head or f"HEAD {head}" not in listed:
            raise ValueError("Worktree HEAD differs from the recorded head")
        if path.exists() and (
            claim.git(path, "rev-parse", "--show-toplevel") != str(path)
            or claim.git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
            != claim.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            or claim.git(path, "rev-parse", "--symbolic-full-name", "HEAD") != ref
            or claim.git(path, "rev-parse", "HEAD") != head
        ):
            raise ValueError("Worktree checkout does not match the recorded branch and head")
        return listed

    listed = registration()
    if not listed:
        return {"status": "absent"}
    generated_paths = []
    if path.exists() and branch:
        settings = policy.settings(repo)["verification"]
        generated = settings.get("generated", []) if isinstance(settings, dict) else None
        if not isinstance(generated, list) or any(not isinstance(value, str) or not value for value in generated):
            return preserved("verification.generated must be an array of nonempty strings")
        generated_paths = disposable_paths(path, generated)
    elif path.exists() and not verify.clean(path):
        return preserved("Detached worktree contains local files or changes")
    try:
        claim.git(repo, "worktree", "remove", str(path))
    except ValueError:
        if not generated_paths:
            raise
        listed = registration()
        if not listed:
            return {"status": "absent"}
        if any(field.split(" ", 1)[0] == "locked" for field in listed):
            raise
        # Recheck before cleaning and let Git protect tracked paths and nested repositories.
        generated_paths = disposable_paths(path, generated)
        for start in range(0, len(generated_paths), 100):
            claim.git(path, "--literal-pathspecs", "clean", "-fdx", "--", *generated_paths[start:start + 100])
        if not registration():
            return {"status": "absent"}
        claim.git(repo, "worktree", "remove", str(path))
    return {"status": "removed"}


def cleanup_local_branch(repo, branch, head):
    ref = f"refs/heads/{branch}"
    if not claim.ref_exists(repo, ref):
        return {"status": "absent"}
    if not head or claim.git(repo, "show-ref", "--verify", "--hash", ref) != head:
        return preserved("Local branch differs from the recorded head")
    claim.git(repo, "branch", "-D", "--", branch)
    return {"status": "removed"}


def cleanup_remote_branch(repo, record, published):
    ref = f"refs/heads/{record['branch']}"
    if not published:
        try:
            if not claim.git(repo, "ls-remote", "--heads", "origin", ref):
                return {"status": "absent"}
        except ValueError:
            pass
        return preserved("Original origin identity or published head was not recorded")
    target, digest = claim.publication_target(repo)
    if (target, digest) != (record["github_repo"], record["origin_digest"]):
        return preserved("Origin changed since this claim was reserved")
    expected = f"{published}\t{ref}"
    remote = claim.git(repo, "ls-remote", "--heads", "origin", ref)
    if not remote:
        return {"status": "absent"}
    if remote != expected:
        return preserved("Remote branch differs from the published head")
    try:
        claim.git(repo, "push", f"--force-with-lease={ref}:{published}", "origin", "--delete", ref)
    except ValueError:
        remote = claim.git(repo, "ls-remote", "--heads", "origin", ref)
        if not remote:
            return {"status": "absent"}
        if remote != expected:
            return preserved("Remote branch changed during deletion")
        raise
    return {"status": "removed"}


def cleanup(repo, record, previous, *, save):
    results = dict(previous) if isinstance(previous, dict) else {}
    head = record["cleanup_head"]
    branch = record["branch"]

    def run(part, operation, *args):
        if cleanup_done(results.get(part)):
            return
        try:
            results[part] = operation(*args)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            results[part] = preserved(str(error))
        save(results)

    run("worktree", cleanup_worktree, repo, record, head)
    if branch:
        if cleanup_done(results["worktree"]):
            run("local_branch", cleanup_local_branch, repo, branch, head)
        else:
            run("local_branch", preserved, "Worktree cleanup is pending")
        run("remote_branch", cleanup_remote_branch, repo, record, record.get("published_head"))
    return results


def accepted_artifact(repo, job):
    with closing(attempts.connect()) as db:
        attempt = attempts.latest(db, repo, job)
        if attempt is None:
            raise ValueError("There is no collected report attempt")
        artifact = attempts.private_directory(repo, attempt["id"]) / "artifacts" / "report.md"
        if not artifact.is_file() or artifact.is_symlink() or artifact.parent.is_symlink():
            raise ValueError("A report must provide the job-local artifacts/report.md file")
        with artifact.open("rb") as file:
            data = file.read(2 * 1024 * 1024 + 1)
        if not data.strip() or len(data) > 2 * 1024 * 1024:
            raise ValueError("Report artifact must be nonempty and at most 2 MiB")
        digest = hashlib.sha256(data).hexdigest()
        root = Path(repo) / ".agentrun/artifacts"
        destination = root / job
        for folder in (root, destination):
            folder.mkdir(mode=0o700, exist_ok=True)
            if folder.is_symlink():
                raise ValueError("Accepted artifact directory must not be a symlink")
        version = destination / f"{digest}.md"
        if version.is_symlink():
            raise ValueError("Accepted artifact version must not be a symlink")
        if version.is_file():
            if hashlib.sha256(version.read_bytes()).hexdigest() != digest:
                raise ValueError("An accepted artifact version has been modified")
        else:
            with tempfile.NamedTemporaryFile(dir=destination, delete=False) as copy:
                temporary = Path(copy.name)
                try:
                    copy.write(data)
                    copy.flush()
                    os.fsync(copy.fileno())
                    temporary.chmod(0o400)
                    temporary.replace(version)
                finally:
                    temporary.unlink(missing_ok=True)
        return {"attempt": attempt["id"], "path": str(version), "sha256": digest}


def finalize(db, repo, job, *, report_only):
    info = verify.details(db, job)
    if bool(info["branch"]) == report_only:
        raise ValueError("Use merged for code jobs and accept for reports")
    state = "accepted" if report_only else "merged"
    parts = ("worktree",) if report_only else ("worktree", "local_branch", "remote_branch")
    db.execute("""CREATE TABLE IF NOT EXISTS completions (
        job TEXT PRIMARY KEY REFERENCES jobs(id), details TEXT NOT NULL, cleanup_context TEXT
    )""")

    def completed():
        previous = db.execute("SELECT details FROM completions WHERE job = ?", (job,)).fetchone()
        if previous:
            result = json.loads(previous["details"])
            results = result["cleanup"]
            if isinstance(results, dict) and all(cleanup_done(results.get(part)) for part in parts):
                return result

    if (result := completed()) is not None:
        return result
    common = claim.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with claim.repository_lock(common) as directory:
        if (result := completed()) is not None:
            return result
        columns = {row["name"] for row in db.execute("PRAGMA table_info(completions)")}
        if "cleanup_context" not in columns:
            db.execute("ALTER TABLE completions ADD COLUMN cleanup_context TEXT")
        previous = db.execute("SELECT * FROM completions WHERE job = ?", (job,)).fetchone()
        if previous:
            result = json.loads(previous["details"])
            context = json.loads(previous["cleanup_context"]) if previous["cleanup_context"] else None
            if context is None:
                # Older releases discarded their registry even when cleanup was incomplete.
                report = verify.load_report(db, job) if not report_only else None
                head = report["head"] if report and report["status"] == "pass" else info["head"]
                context = {"cleanup_head": head}
                if report_only and result["cleanup"] is None:
                    result["cleanup"] = {"worktree": {"status": "absent"}}
        else:
            context = {"cleanup_head": info["head"]}
            if report_only:
                verify.require_current(db, repo, directory, job, info)
                result = {"job": job, "state": state, "artifact": accepted_artifact(repo, job),
                          "accepted_at": datetime.now(timezone.utc).isoformat()}
            else:
                _, record = registry(repo, directory, job)
                pr = pr_view(repo, record)
                if pr.get("state") != "MERGED" or not pr.get("mergedAt"):
                    raise ValueError("GitHub has not confirmed a merge")
                published = record.get("published_head", record["head"])
                context = {key: record[key] for key in ("github_repo", "origin_digest")}
                context.update(cleanup_head=published, published_head=published)
                result = {"job": job, "state": state, "pr": info["pr"], "merged_at": pr["mergedAt"]}
            result["cleanup"] = {}

        def save(results):
            result["cleanup"] = results
            with db:
                db.execute("""INSERT INTO completions (job, details, cleanup_context) VALUES (?, ?, ?)
                              ON CONFLICT(job) DO UPDATE SET
                              details = excluded.details, cleanup_context = excluded.cleanup_context""",
                           (job, project.json_text(result), project.json_text(context)))
                db.execute("UPDATE jobs SET state = ? WHERE id = ?", (state, job))

        save(result["cleanup"])
        claim.record_path(repo, directory, job).unlink(missing_ok=True)
        cleanup(repo, info | context, result["cleanup"], save=save)
    # Also runs when an interrupted clean-up is retried; dispatched dependents are no longer eligible.
    auto_dispatch_dependents(db, repo, job)
    return result


def unclaim(db, repo, job, *, force=False):
    repo = Path(repo).resolve()
    row = project.get_job(db, job)
    if row["state"] in ("planned", "briefed"):
        raise ValueError("Job is not claimed")
    if row["state"] in ("merged", "accepted"):
        raise ValueError("Completed jobs cannot be unclaimed")
    if row["state"] == "running":
        raise ValueError("Cancel and collect the running attempt before unclaiming")
    with closing(attempts.connect()) as shared:
        active = shared.execute(
            f"SELECT id FROM attempts WHERE repo = ? AND job = ? AND state IN {attempts.ACTIVE_SQL} LIMIT 1",
            (str(repo), job),
        ).fetchone()
        if active is not None:
            raise ValueError("Cancel the active attempt before unclaiming")
    entry = queue_entry(db, job)
    if entry and entry["state"] in QUEUE_ACTIVE:
        raise ValueError("The merge queue is processing this job")

    info = verify.details(db, job)
    branch = info.get("branch")
    worktree = Path(info["worktree"])
    if branch and worktree.exists() and not worktree.is_symlink():
        dirty = bool(claim.git(worktree, "status", "--porcelain", "--untracked-files=all"))
        head = claim.git(worktree, "rev-parse", "HEAD")
        if (dirty or head != info["head"]) and not force:
            raise ValueError("Claim worktree has local changes or commits; pass --force to discard them")

    common = claim.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    results = {}
    with claim.repository_lock(common) as directory:
        reg_path = claim.record_path(repo, directory, job)
        record = json.loads(reg_path.read_text(encoding="utf-8")) if reg_path.is_file() and not reg_path.is_symlink() else None

        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'dispatch_queue'").fetchone():
            queued = db.execute("SELECT * FROM dispatch_queue WHERE job = ?", (job,)).fetchone()
            if queued and attempts.queue_process_alive(queued):
                try:
                    os.killpg(queued["waiter_pid"], signal.SIGTERM)
                except ProcessLookupError:
                    pass

        if worktree in claim.worktrees(repo):
            claim.git(repo, "worktree", "remove", "--force", str(worktree))
            results["worktree"] = {"status": "removed"}
        elif worktree.exists():
            results["worktree"] = preserved("Worktree directory is not registered with Git")
        else:
            results["worktree"] = {"status": "absent"}

        if branch:
            ref = f"refs/heads/{branch}"
            if claim.ref_exists(repo, ref):
                claim.git(repo, "branch", "-D", "--", branch)
                results["local_branch"] = {"status": "removed"}
            else:
                results["local_branch"] = {"status": "absent"}

            pr_info = (record or info).get("pr")
            gh_repo = (record or info).get("github_repo")
            if pr_info and gh_repo:
                try:
                    if record is not None:
                        pr = pr_view(repo, record)
                        if pr.get("state") == "OPEN":
                            claim.invoke(["gh", "pr", "close", str(pr_info["number"]), "--repo", gh_repo], repo)
                            results["pr"] = {"status": "closed"}
                        else:
                            results["pr"] = {"status": pr.get("state", "closed").lower()}
                    else:
                        claim.invoke(["gh", "pr", "close", str(pr_info["number"]), "--repo", gh_repo], repo)
                        results["pr"] = {"status": "closed"}
                except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                    results["pr"] = preserved(str(error))

            try:
                remote = claim.git(repo, "ls-remote", "--heads", "origin", ref)
                if not remote:
                    results["remote_branch"] = {"status": "absent"}
                else:
                    expected_head = (record or {}).get("published_head", info["head"])
                    if force or remote == f"{expected_head}\t{ref}":
                        claim.git(repo, "push", "origin", "--delete", ref)
                        results["remote_branch"] = {"status": "removed"}
                    else:
                        results["remote_branch"] = preserved("Remote branch differs from the recorded claim head")
            except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                results["remote_branch"] = preserved(str(error))

        reg_path.unlink(missing_ok=True)
        tables = {
            item["name"]
            for item in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM job_claims WHERE job_id = ?", (job,))
            for table in ("verification", "dispatch_queue", "merge_queue", "auto_dispatch"):
                if table in tables:
                    db.execute(f"DELETE FROM {table} WHERE job = ?", (job,))
            db.execute("UPDATE jobs SET state = 'planned' WHERE id = ?", (job,))
    return {"id": job, "state": "planned", "cleanup": results}


def queue_initialized(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'merge_queue'"
    ).fetchone() is not None


def init_queue(db):
    db.execute("""CREATE TABLE IF NOT EXISTS merge_queue (
        position INTEGER PRIMARY KEY AUTOINCREMENT,
        job TEXT NOT NULL UNIQUE REFERENCES jobs(id),
        head TEXT NOT NULL,
        state TEXT NOT NULL,
        reason TEXT NOT NULL,
        merging_head TEXT
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS merge_queue_control (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1), paused INTEGER NOT NULL
    )""")


def queue_entry(db, job):
    if queue_initialized(db):
        return db.execute("SELECT * FROM merge_queue WHERE job = ?", (job,)).fetchone()


def queue_paused(db):
    row = db.execute("SELECT paused FROM merge_queue_control WHERE singleton = 1").fetchone()
    return bool(row and row["paused"])


def queue_event(repo, job, decision, reason, **fields):
    records.emit(repo, "merge_queue", uuid.uuid4().hex, job, decision=decision, reason=reason, **fields)


def manual_reason(spec, changed, config):
    if spec.get("merge") == "manual":
        return "Job spec opts out of auto-merge"
    if any(verify.matches(path, config["protected_paths"]) for path in changed):
        return "Job diff touches a protected path"


def queue_ready(db, repo, job, spec, report, config):
    if config["mode"] != "auto":
        return None
    entry = queue_entry(db, job)
    if entry and entry["state"] in ("queued", *QUEUE_ACTIVE):
        return {"state": entry["state"], "reason": entry["reason"]}
    init_queue(db)
    reason = manual_reason(spec, report["changed_paths"], config)
    state = "manual" if reason else "queued"
    reason = reason or "Ready for re-verification"
    db.execute("DELETE FROM merge_queue WHERE job = ?", (job,))
    db.execute("INSERT INTO merge_queue(job, head, state, reason) VALUES (?, ?, ?, ?)",
               (job, report["head"], state, reason))
    queue_event(repo, job, state, reason, head=report["head"])
    return {"state": state, "reason": reason}


def queue_status(db, repo):
    mode = policy.merge_settings(repo)["mode"]
    paused, entries = False, []
    if queue_initialized(db):
        paused = queue_paused(db)
        entries = [dict(row) for row in db.execute("""
            SELECT q.job, q.state, q.reason FROM merge_queue q JOIN jobs j ON j.id = q.job
            WHERE q.state != 'merged' AND (j.state != 'merged' OR q.state IN (?, ?, ?))
            ORDER BY q.position
        """, QUEUE_ACTIVE)]
    recent = deque(maxlen=10)
    path = Path(repo) / ".agentrun/metrics/events.jsonl"
    if path.is_file() and not path.is_symlink():
        with path.open("rb") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("event") == "merge_queue":
                    recent.append({key: event.get(key) for key in ("job", "decision", "reason", "at")})
    return {"mode": mode, "paused": paused, "entries": entries, "recent": list(reversed(recent))}


def describe_queue(status):
    state = "paused" if status["paused"] else status["mode"]
    lines = [f"Merge queue · {state}"]
    lines.extend(f"{row['job']} · {row['state']} · {row['reason']}" for row in status["entries"])
    lines.extend(f"{row['job'] or 'Queue'} · {row['decision']} · {row['reason']}" for row in status["recent"])
    return "\n".join(lines)


def change_queue(db, repo, action, job=None):
    with db:
        db.execute("BEGIN IMMEDIATE")
        init_queue(db)
        if action == "remove":
            entry = queue_entry(db, job)
            if not entry or entry["state"] != "queued":
                raise ValueError("Only a waiting job can be removed from the merge queue")
            db.execute("DELETE FROM merge_queue WHERE job = ?", (job,))
            queue_event(repo, job, "removed", "Removed from the queue")
        else:
            paused = action == "pause"
            if queue_paused(db) != paused:
                db.execute("INSERT OR REPLACE INTO merge_queue_control VALUES (1, ?)", (paused,))
                queue_event(repo, None, "paused" if paused else "resumed",
                            "Queue paused" if paused else "Queue resumed")
    return queue_status(db, repo)


@contextmanager
def queue_lock(common, *, wait):
    # The kernel releases the lock when the last holder exits. Merge and Git write
    # subprocesses inherit it so recover cannot race an orphaned mutation.
    fd = os.open(Path(common) / "agentrun-merge-queue.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield None
        else:
            yield fd
    finally:
        os.close(fd)


def update_queue(db, repo, job, state, reason, *, merging_head=None):
    with db:
        db.execute("UPDATE merge_queue SET state = ?, reason = ?, merging_head = ? WHERE job = ?",
                   (state, reason, merging_head, job))
        if state == "needs-attention":
            db.execute("UPDATE jobs SET state = ? WHERE id = ? AND state = 'ready'", (state, job))
        queue_event(repo, job, state, reason, **({"head": merging_head} if merging_head else {}))


def queue_checkout(repo, info, head, generated):
    worktree = Path(info["worktree"])
    registrations = claim.worktrees(repo)
    ref = f"refs/heads/{info['branch']}"
    if (not info["branch"] or ref == "refs/heads/main" or worktree in (repo, next(iter(registrations), None))
            or worktree.resolve() != worktree or f"branch {ref}" not in registrations.get(worktree, ())
            or claim.git(worktree, "rev-parse", "--show-toplevel") != str(worktree)
            or claim.git(worktree, "rev-parse", "--symbolic-full-name", "HEAD") != ref
            or claim.git(worktree, "rev-parse", "HEAD") != head):
        raise ValueError("Claim worktree or branch changed since readiness")
    if not verify.clean(worktree, generated):
        raise ValueError("Claim worktree contains local changes")
    return worktree, ref


def review_allows_merge(pr):
    if pr.get("state") != "OPEN":
        raise ValueError("Claim PR is no longer open")
    if pr.get("isDraft") is not False:
        raise ValueError("Claim PR is a draft")
    reviews = pr.get("latestReviews") or []
    if (pr.get("reviewDecision") == "CHANGES_REQUESTED"
            or any(review.get("state") == "CHANGES_REQUESTED" for review in reviews)):
        raise ValueError("Claim PR has requested changes")
    if pr.get("reviewDecision") not in ("", None, "APPROVED", "REVIEW_REQUIRED") or "reviewDecision" not in pr:
        raise ValueError("Could not confirm the PR review decision")


def verify_queue_scope(repo, base, head, spec):
    # The queue rebases with --no-rebase-merges, which flattens any merge commits.
    changed, _, _, violations, _ = verify.code_changes(repo, base, head, spec)
    if violations:
        raise ValueError(f"Scope violation (leave_alone or runner metadata) in {len(violations)} changed paths")
    return changed


def rebase_queue_head(repo, head, base, main, lock):
    if base == main:
        return head
    with verify.scratch(repo, head) as checkout:
        try:
            claim.invoke(["git", "-c", "core.hooksPath=/dev/null", "-c", "rebase.updateRefs=false",
                          "-c", "rerere.enabled=false", "-c", "commit.gpgSign=false", "rebase",
                          "--no-autostash", "--no-rebase-merges", "--no-fork-point", "--onto", main, base],
                         checkout, pass_fds=(lock,))
        except ValueError as error:
            raise ValueError("Rebase failed (conflict or Git error)") from error
        return claim.git(checkout, "rev-parse", "HEAD")


def current_main(repo):
    ref = "refs/heads/main"
    oid, _, returned_ref = claim.git(repo, "ls-remote", "--exit-code", "--heads", "origin", ref).partition("\t")
    if returned_ref != ref or not verify.OID.fullmatch(oid):
        raise ValueError("Could not confirm the current origin/main")
    return oid


def process_queue_job(db, repo, common, entry, lock):
    job, head = entry["job"], entry["head"]
    spec = json.loads(project.get_job(db, job)["spec"])
    info = verify.details(db, job)
    while True:
        config = policy.merge_settings(repo)
        if config["mode"] != "auto":
            raise ValueError("Auto-merge was disabled while processing the job")
        settings, commands = verify.verification_config(repo, spec)
        generated = settings.get("generated", [])
        with claim.repository_lock(common) as directory:
            if project.get_job(db, job)["state"] != "ready":
                raise ValueError("Job is no longer ready")
            _, record = registry(repo, directory, job)
            if record["branch"] != info["branch"] or record["worktree"] != info["worktree"]:
                raise ValueError("Claim worktree or branch does not match the registry")
            queue_checkout(repo, info, head, generated)
            main = verify.fetch_main(repo)
            base = claim.git(repo, "merge-base", head, main)
            changed = verify_queue_scope(repo, base, head, spec)
            if reason := manual_reason(spec, changed, config):
                update_queue(db, repo, job, "manual", reason)
                return
            review_allows_merge(pr_view(repo, record, review=True))
            if processes.run(["git", "merge-base", "--is-ancestor", info["base"], base], cwd=repo).returncode:
                raise ValueError("Job no longer descends from the original claim base")

        candidate = rebase_queue_head(repo, head, base, main, lock)
        changed = verify_queue_scope(repo, main, candidate, spec)
        if not changed:
            raise ValueError("Rebased job has no changes")
        if reason := manual_reason(spec, changed, config):
            update_queue(db, repo, job, "manual", reason)
            return
        logs, suites = verify.run_profile(repo, candidate, main, settings, commands)
        failures = verify.failing_suites(suites)
        queue_event(repo, job, "verification-failed" if failures else "verified",
                    "Re-ran the full verification profile", head=candidate, main=main, test_logs=logs,
                    tests=[{"id": suite["id"], "status": suite["status"]} for suite in suites])
        with claim.repository_lock(common) as directory:
            if project.get_job(db, job)["state"] != "ready":
                raise ValueError("Job is no longer ready")
            if current_main(repo) != main:
                queue_event(repo, job, "retry", "Origin/main moved during verification")
                continue
            if (policy.merge_settings(repo) != config or verify.verification_config(repo, spec)[0] != settings):
                queue_event(repo, job, "retry", "Merge or verification policy changed")
                continue
            if failures:
                checks = ", ".join(f"{suite['id']} ({suite['status']})" for suite in failures)
                raise ValueError(f"Verification failed: {checks}")
            path, record = registry(repo, directory, job)
            published = record.get("published_head", record["head"])
            if published != head:
                raise ValueError("Published head changed since readiness")
            review_allows_merge(pr_view(repo, record, review=True))
            worktree, ref = queue_checkout(repo, info, head, generated)
            if candidate != head:
                claim.invoke(["git", "-c", "core.hooksPath=/dev/null", "reset", "--keep", candidate],
                             worktree, pass_fds=(lock,))
            claim.invoke(["git", "-c", "core.hooksPath=/dev/null", "push", "--no-follow-tags",
                          "--recurse-submodules=no",
                          f"--force-with-lease={ref}:{published}", "origin", f"{candidate}:{ref}"],
                         repo, pass_fds=(lock,))
            if candidate != head:
                record["published_head"] = candidate
                claim.store_record(path, record)
                head = candidate
            review_allows_merge(confirmed_pr_head(repo, record, candidate, review=True))
            if (policy.merge_settings(repo) != config or verify.verification_config(repo, spec)[0] != settings):
                queue_event(repo, job, "retry", "Merge or verification policy changed before merge")
                continue
            update_queue(db, repo, job, "merging", "Confirmed the verified PR head", merging_head=candidate)
            if current_main(repo) != main:
                update_queue(db, repo, job, "running", "Origin/main moved before merge; re-verifying")
                continue

            # The synchronous merge endpoint respects GitHub protections and never
            # schedules a future merge. Its SHA condition is evaluated by GitHub.
            endpoint = f"repos/{record['github_repo']}/pulls/{record['pr']['number']}/merge"
            try:
                result = claim.invoke(["gh", "api", "--hostname", "github.com", "--method", "PUT", endpoint,
                                       "-f", f"sha={candidate}", "-f", f"merge_method={config['method']}"],
                                      repo, answer=True, pass_fds=(lock,))
            except ValueError as error:
                raise ValueError("GitHub merge request failed") from error
            if not isinstance(result, dict) or result.get("merged") is not True:
                raise ValueError("GitHub declined to merge the verified PR")
            update_queue(db, repo, job, "confirming", "GitHub accepted the merge request",
                         merging_head=candidate)
        complete_queue_job(db, repo, job)
        return


def complete_queue_job(db, repo, job):
    result = finalize(db, repo, job, report_only=False)
    row = project.get_job(db, job)
    route = json.loads(row["route"]) if row["route"] else {}
    records.emit(repo, "merge", verify.digest(result), job, status="merged",
                 **{key: route.get(key) for key in ("provider", "model", "effort")})
    update_queue(db, repo, job, "merged", "GitHub confirmed the merge and cleanup ran")


def reconcile_queue_job(db, repo, common, entry, reason):
    job = entry["job"]
    if entry["state"] in ("merging", "confirming"):
        if project.get_job(db, job)["state"] == "merged":
            complete_queue_job(db, repo, job)
            return
        with claim.repository_lock(common) as directory:
            _, record = registry(repo, directory, job)
            pr = pr_view(repo, record)
        if pr.get("state") == "MERGED" and pr.get("headRefOid") == entry["merging_head"]:
            complete_queue_job(db, repo, job)
            return
        if entry["state"] == "confirming":
            raise ValueError("GitHub accepted the merge but has not confirmed the merged head")
    update_queue(db, repo, job, "needs-attention", reason)


def launch_queue(db, repo):
    if (not queue_initialized(db) or queue_paused(db) or policy.merge_settings(repo)["mode"] != "auto"
            or db.execute("SELECT 1 FROM merge_queue WHERE state IN (?, ?, ?)", QUEUE_ACTIVE).fetchone()
            or db.execute("SELECT 1 FROM merge_queue WHERE state = 'queued'").fetchone() is None):
        return
    try:
        logs = attempts.private_directory(repo, "merge-queue")
        processes.detach(attempts.script("agentrun.supervisor", "merge-queue", repo), cwd=repo,
                         output=logs / "runner.log", env=attempts.module_env())
    except (OSError, ValueError):
        queue_event(repo, None, "launch-failed", "Could not start the detached queue runner")
        raise


def queue_failure_reason(error):
    if isinstance(error, subprocess.TimeoutExpired):
        return "Queue command timed out"
    if isinstance(error, OSError):
        return f"Queue operation failed ({error.strerror or type(error).__name__})"
    return str(error)


def recover_queue(repo):
    with closing(project.open_state(repo)) as db:
        if (not queue_initialized(db)
                or not db.execute("SELECT 1 FROM merge_queue WHERE state IN (?, ?, ?, ?)",
                                  ("queued", *QUEUE_ACTIVE)).fetchone()):
            return []
        common = claim.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        recovered = []
        with queue_lock(common, wait=False) as lock:
            if lock is None:
                return recovered
            for entry in db.execute("SELECT * FROM merge_queue WHERE state IN (?, ?, ?)", QUEUE_ACTIVE).fetchall():
                job = entry["job"]
                try:
                    reconcile_queue_job(db, repo, common, entry, "Queue runner was interrupted")
                except QUEUE_ERRORS as error:
                    queue_event(repo, job, "recovery-failed", "Could not reconcile the PR merge result")
                    recovered.append({"job": job, "recovery": "merge queue recovery failed", "error": str(error)})
                    return recovered
                state = queue_entry(db, job)["state"]
                recovered.append({"job": job, "recovery": f"merge queue recovered · {state}", "error": None})
        launch_queue(db, repo)
        return recovered


def run_queue(repo):
    with closing(project.open_state(repo)) as db:
        if not queue_initialized(db) or policy.merge_settings(repo)["mode"] != "auto":
            return queue_status(db, repo)
        common = claim.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        with queue_lock(common, wait=True) as lock:
            while policy.merge_settings(repo)["mode"] == "auto":
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if queue_paused(db):
                        break
                    if db.execute("SELECT 1 FROM merge_queue WHERE state IN (?, ?, ?)", QUEUE_ACTIVE).fetchone():
                        break
                    entry = db.execute("SELECT * FROM merge_queue WHERE state = 'queued' ORDER BY position LIMIT 1").fetchone()
                    if not entry:
                        break
                    job = entry["job"]
                    db.execute("UPDATE merge_queue SET state = 'running', reason = ? WHERE job = ?",
                               ("Re-verifying against origin/main", job))
                    queue_event(repo, job, "running", "Re-verifying against origin/main")
                try:
                    process_queue_job(db, repo, common, entry, lock)
                except QUEUE_ERRORS as error:
                    try:
                        reconcile_queue_job(db, repo, common, queue_entry(db, job), queue_failure_reason(error))
                    except QUEUE_ERRORS:
                        queue_event(repo, job, "recovery-required", "Could not reconcile the PR merge result")
                        break
        return queue_status(db, repo)


NO_ROUTE_MARKERS = (
    "Configure routing.ladders",
    "A pinned job needs a route",
    "Missing required tools",
    "Routing candidate is disabled",
    "exceeds the candidate's configured complexity",
    "Codex network access is unavailable",
    "CLI is unavailable",
    "subscription-only",
)


def _is_no_route_error(error):
    if isinstance(error, (attempts.QuotaRefusal, attempts.ConcurrencyRefusal)):
        return False
    message = str(error)
    return any(marker in message for marker in NO_ROUTE_MARKERS)


_AUTO_DISPATCH_ACTIVE = threading.local()


@contextmanager
def _auto_dispatch_lock(repo):
    active = getattr(_AUTO_DISPATCH_ACTIVE, "repos", None)
    if active is None:
        active = set()
        _AUTO_DISPATCH_ACTIVE.repos = active
    key = str(repo)
    active.add(key)
    try:
        with records.lock(repo / ".agentrun/auto-dispatch.lock"):
            yield
    finally:
        active.discard(key)


def _in_auto_dispatch(repo):
    return str(repo) in getattr(_AUTO_DISPATCH_ACTIVE, "repos", ())


def init_auto_dispatch(db):
    db.execute("""CREATE TABLE IF NOT EXISTS auto_dispatch (
        job TEXT PRIMARY KEY REFERENCES jobs(id),
        state TEXT NOT NULL,
        reason TEXT NOT NULL,
        trigger_job TEXT,
        updated_at REAL NOT NULL,
        wait_kind TEXT
    )""")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(auto_dispatch)")}
    if "wait_kind" not in columns:
        db.execute("ALTER TABLE auto_dispatch ADD COLUMN wait_kind TEXT")


def auto_dispatch_initialized(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'auto_dispatch'"
    ).fetchone() is not None


def record_auto_dispatch(db, repo, job, state, reason, trigger_job=None, *, wait_kind=None, **fields):
    init_auto_dispatch(db)
    with db:
        db.execute("""
            INSERT INTO auto_dispatch (job, state, reason, trigger_job, updated_at, wait_kind)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(job) DO UPDATE SET
                state = excluded.state,
                reason = excluded.reason,
                trigger_job = excluded.trigger_job,
                updated_at = excluded.updated_at,
                wait_kind = excluded.wait_kind
        """, (job, state, reason, trigger_job, time.time(), wait_kind))
    if wait_kind is not None:
        fields["wait_kind"] = wait_kind
    records.emit(repo, "auto_dispatch", uuid.uuid4().hex, job,
                 decision=state, reason=reason, trigger_job=trigger_job, **fields)
    entry = {"job": job, "state": state, "reason": reason, "trigger_job": trigger_job}
    if wait_kind is not None:
        entry["wait_kind"] = wait_kind
    return entry


def update_waiting_auto_dispatch(repo, job, state, reason, *, wait_kind=None, **fields):
    repo = Path(repo).resolve()
    if not (repo / ".agentrun/state.sqlite3").is_file():
        return None
    with closing(project.open_state(repo)) as db:
        if not auto_dispatch_initialized(db):
            return None
        row = db.execute("SELECT state, trigger_job FROM auto_dispatch WHERE job = ?", (job,)).fetchone()
        if row is None or row["state"] != "waiting":
            return None
        return record_auto_dispatch(
            db, repo, job, state, reason, trigger_job=row["trigger_job"], wait_kind=wait_kind, **fields,
        )


def awaiting_auto_dispatch(db, job):
    """Whether a queued dispatch belongs to auto-dispatch, on a connection with the project attached."""
    return bool(db.execute(
        "SELECT 1 FROM project.sqlite_master WHERE type = 'table' AND name = 'auto_dispatch'"
    ).fetchone() and db.execute(
        "SELECT 1 FROM project.auto_dispatch WHERE job = ? AND state = 'waiting'", (job,)
    ).fetchone())


def show_auto_dispatch(db, jobs):
    if not auto_dispatch_initialized(db):
        return
    columns = {row["name"] for row in db.execute("PRAGMA table_info(auto_dispatch)")}
    has_wait_kind = "wait_kind" in columns
    entries = {row["job"]: row for row in db.execute("SELECT * FROM auto_dispatch")}
    for job in jobs:
        if (row := entries.get(job["id"])) is not None:
            info = {
                "state": row["state"],
                "reason": row["reason"],
                "trigger_job": row["trigger_job"],
            }
            if has_wait_kind and row["wait_kind"] is not None:
                info["wait_kind"] = row["wait_kind"]
            job["auto_dispatch"] = info


def _dispatch_dependent(db, repo, job_id, trigger_job, *, retry=False):
    try:
        result = attempts.dispatch(repo, job_id, None, when_quota_allows=True)
    except attempts.ConcurrencyRefusal as error:
        return record_auto_dispatch(
            db, repo, job_id, "waiting", f"Waiting for concurrency: {error}",
            trigger_job=trigger_job, wait_kind="concurrency",
        )
    except AUTO_DISPATCH_ERRORS as error:
        state = "needs-route" if _is_no_route_error(error) else "refused"
        return record_auto_dispatch(db, repo, job_id, state, str(error), trigger_job=trigger_job)
    if "start_at" in result:
        return record_auto_dispatch(
            db, repo, job_id, "waiting", f"Waiting for quota reset ({result['start_at']})",
            trigger_job=trigger_job, wait_kind="quota", start_at=result["start_at"],
        )
    reason = ("Retried and dispatched after attempt finished" if retry
              else f"Auto-dispatched after {trigger_job}")
    return record_auto_dispatch(
        db, repo, job_id, "dispatched", reason,
        trigger_job=trigger_job, attempt=result["id"],
    )


def auto_dispatch_dependents(db, repo, trigger_job):
    repo = Path(repo).resolve()
    try:
        if policy.auto_dispatch_settings(repo)["mode"] != "on":
            return []
    except (OSError, ValueError):
        return []
    outcomes = []
    with _auto_dispatch_lock(repo):
        rows = db.execute(
            "SELECT id, spec FROM jobs WHERE state IN ('planned', 'briefed') ORDER BY id"
        ).fetchall()
        for row in rows:
            dep_id = row["id"]
            spec = json.loads(row["spec"])
            if trigger_job not in spec["depends_on"]:
                continue
            current = db.execute("SELECT state, spec FROM jobs WHERE id = ?", (dep_id,)).fetchone()
            if current is None or current["state"] not in ("planned", "briefed"):
                continue
            spec = json.loads(current["spec"])
            try:
                claim.check_dependencies(db, spec)
            except ValueError:
                continue
            if spec.get("auto_dispatch") is False:
                outcomes.append(record_auto_dispatch(
                    db, repo, dep_id, "opt-out", "Job spec disables auto_dispatch", trigger_job=trigger_job,
                ))
                continue
            try:
                project.brief(db, dep_id)
            except AUTO_DISPATCH_ERRORS as error:
                outcomes.append(record_auto_dispatch(
                    db, repo, dep_id, "refused", str(error), trigger_job=trigger_job,
                ))
                continue
            try:
                claim.claim(db, repo, dep_id)
            except AUTO_DISPATCH_ERRORS as error:
                outcomes.append(record_auto_dispatch(
                    db, repo, dep_id, "refused", str(error), trigger_job=trigger_job,
                ))
                continue
            outcomes.append(_dispatch_dependent(db, repo, dep_id, trigger_job))
    return outcomes


def retry_waiting_auto_dispatch(repo):
    repo = Path(repo).resolve()
    if _in_auto_dispatch(repo) or not (repo / ".agentrun/state.sqlite3").is_file():
        return []
    try:
        if policy.auto_dispatch_settings(repo)["mode"] != "on":
            return []
    except (OSError, ValueError):
        return []
    outcomes = []
    with _auto_dispatch_lock(repo):
        with closing(project.open_state(repo)) as db:
            if not auto_dispatch_initialized(db):
                return []
            columns = {row["name"] for row in db.execute("PRAGMA table_info(auto_dispatch)")}
            if "wait_kind" in columns:
                waiting = db.execute(
                    "SELECT job, trigger_job FROM auto_dispatch "
                    "WHERE state = 'waiting' AND wait_kind = 'concurrency' ORDER BY updated_at, job"
                ).fetchall()
            else:
                waiting = db.execute(
                    "SELECT job, trigger_job FROM auto_dispatch WHERE state = 'waiting' ORDER BY updated_at, job"
                ).fetchall()
            has_queue = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'dispatch_queue'"
            ).fetchone() is not None
            for row in waiting:
                job_id = row["job"]
                job_row = db.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()
                if job_row is None or job_row["state"] != "claimed":
                    continue
                if has_queue:
                    queued = db.execute(
                        "SELECT 1 FROM dispatch_queue WHERE job = ? AND error IS NULL", (job_id,)
                    ).fetchone()
                    if queued is not None:
                        continue
                outcomes.append(_dispatch_dependent(db, repo, job_id, row["trigger_job"], retry=True))
    return outcomes

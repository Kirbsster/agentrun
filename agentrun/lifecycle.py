"""Publish verified branches and reconcile human merge or report acceptance."""

import hashlib
import json
import os
import subprocess
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import attempts, claim, policy, processes, project, verify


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


def pr_view(repo, record):
    target, digest = claim.publication_target(repo)
    if target != record["github_repo"] or digest != record["origin_digest"]:
        raise ValueError("Origin changed since this claim was reserved")
    number = str(record["pr"]["number"])
    pr = claim.invoke([
        "gh", "pr", "view", number, "--repo", target, "--json",
        "number,body,isDraft,state,headRefOid,headRefName,baseRefName,isCrossRepository,mergedAt",
    ], repo, answer=True)
    if (pr.get("number") != record["pr"]["number"] or pr.get("headRefName") != record["branch"]
            or pr.get("baseRefName") != "main" or pr.get("isCrossRepository") is not False
            or marker(record) not in (pr.get("body") or "")):
        raise ValueError("PR no longer matches the original claim")
    return pr


def confirmed_pr_head(repo, record, head):
    for attempt in range(6):
        pr = pr_view(repo, record)
        if pr.get("state") != "OPEN":
            raise ValueError("The claim PR is no longer open")
        if pr.get("headRefOid") == head:
            return pr
        if attempt < 5:
            time.sleep(0.5)
    raise ValueError("GitHub has not confirmed the verified head. Retry ready after it updates.")


def ready(db, repo, job):
    row = project.get_job(db, job)
    if row["state"] not in ("verified", "ready"):
        raise ValueError("Verify the job before marking it ready")
    info = verify.details(db, job)
    if not info["branch"]:
        raise ValueError("Use accept for report-only jobs")
    common = claim.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with claim.repository_lock(common) as directory:
        path, record = registry(repo, directory, job)
        report, _ = verify.require_current(db, repo, directory, job, info)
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
    return {"job": job, "state": "ready", "pr": info["pr"], "head": head}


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
    if not published:
        return preserved("Original origin identity or published head was not recorded")
    target, digest = claim.publication_target(repo)
    if (target, digest) != (record["github_repo"], record["origin_digest"]):
        return preserved("Origin changed since this claim was reserved")
    ref = f"refs/heads/{record['branch']}"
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
                    raise ValueError("GitHub has not confirmed a human merge")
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
    return result

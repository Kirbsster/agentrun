"""Publish verified branches and reconcile human merge or report acceptance."""

import hashlib
import json
import os
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import attempts, claim, policy, project, verify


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


def cleanup(repo, record):
    path = Path(record["worktree"])
    listed = claim.worktrees(repo).get(path)
    if listed is None and not path.exists() and not path.is_symlink():
        return None
    branch = record["branch"]
    expected = f"branch refs/heads/{branch}" if branch else "detached"
    if path.is_symlink() or expected not in (listed or ()) or not verify.clean(path):
        return "preserved because its identity or clean state could not be confirmed"
    try:
        claim.git(repo, "worktree", "remove", str(path))
    except (OSError, ValueError):
        return "preserved because Git could not remove it"
    return None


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
    common = claim.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    state = "accepted" if report_only else "merged"
    with claim.repository_lock(common) as directory:
        db.execute("""CREATE TABLE IF NOT EXISTS completions (
            job TEXT PRIMARY KEY REFERENCES jobs(id), details TEXT NOT NULL
        )""")
        previous = db.execute("SELECT details FROM completions WHERE job = ?", (job,)).fetchone()
        if previous:
            result = json.loads(previous["details"])
            if result["cleanup"] is None:
                return result
        else:
            if report_only:
                verify.require_current(db, repo, directory, job, info)
                result = {"job": job, "state": state, "artifact": accepted_artifact(repo, job),
                          "accepted_at": datetime.now(timezone.utc).isoformat()}
            else:
                _, record = registry(repo, directory, job)
                pr = pr_view(repo, record)
                if pr.get("state") != "MERGED" or not pr.get("mergedAt"):
                    raise ValueError("GitHub has not confirmed a human merge")
                result = {"job": job, "state": state, "pr": info["pr"], "merged_at": pr["mergedAt"]}
        result["cleanup"] = cleanup(repo, info)
        with db:
            db.execute("INSERT INTO completions VALUES (?, ?) ON CONFLICT(job) DO UPDATE SET details = excluded.details",
                       (job, project.json_text(result)))
            db.execute("UPDATE jobs SET state = ? WHERE id = ?", (state, job))
        claim.record_path(repo, directory, job).unlink(missing_ok=True)
    return result

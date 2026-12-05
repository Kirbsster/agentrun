"""Manager-mediated Claude jobs. External actions remain with the manager."""

import json
from contextlib import closing
from pathlib import Path

from . import adapters, attempts, claim, project, records, verify, workspace


def start(repo, job, kind, session, override):
    if not adapters.session_identifier(session):
        raise ValueError("Provide the exact Claude session identifier")
    return attempts.dispatch(repo, job, override, mode="handoff", handoff={"kind": kind, "session": session})


def cloud_head(repo, job, submitted, request):
    if not isinstance(submitted, str) or not verify.OID.fullmatch(submitted):
        raise ValueError("Cloud returns must provide their published commit OID")
    with closing(project.open_state(repo)) as db:
        info = verify.details(db, job)
        spec = json.loads(project.get_job(db, job)["spec"])
    common = claim.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with claim.repository_lock(common) as directory:
        from .lifecycle import registry
        _, record = registry(repo, directory, job)
        github, fingerprint = claim.publication_target(repo)
        if github != record["github_repo"] or fingerprint != record["origin_digest"]:
            raise ValueError("Origin changed after the cloud handoff")
        target = f"refs/heads/{info['branch']}"
        if claim.git(repo, "ls-remote", "--heads", "origin", target) != f"{submitted}\t{target}":
            raise ValueError("Cloud result does not match the reserved remote branch")
        worktree, current = attempts.checked_worktree(repo, info)
        if current == submitted:
            return
        expected = request["start_head"]
        if current != expected:
            raise ValueError("The local claim has diverged from the cloud handoff")
        claim.git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "origin", submitted)
        if claim.git(repo, "merge-base", expected, submitted) != expected:
            raise ValueError("Cloud result is not a fast-forward of the handoff commit")
        paths, merges = verify.history(repo, expected, submitted)
        if merges or any(not verify.matches(path, spec["may_touch"]) or verify.matches(path, spec["leave_alone"])
                         or path.split("/", 1)[0] in (".git", ".agentrun") for path in paths):
            raise ValueError("Cloud result includes unapproved paths or merge commits")
        claim.git(worktree, "merge", "--ff-only", submitted)


def finish(repo, job, file, *, stopped):
    with closing(attempts.connect()) as db:
        row = attempts.latest(db, repo, job)
        if row is None:
            raise ValueError("Job has no attempt")
        directory = attempts.private_directory(repo, row["id"])
        with records.lock(directory / "handoff.lock"):
            return finish_attempt(repo, db, attempts.item(db, row["id"]), directory, file, stopped)


def finish_attempt(repo, db, row, directory, file, stopped):
    job = row["job"]
    request = json.loads(row["profile"])
    external = request.get("handoff")
    if not external:
        raise ValueError("Current attempt is not a Claude handoff")
    if row["state"] != "external":
        return attempts.summary(row)
    if stopped:
        attempts.finish(db, row["id"], "cancelled")
        return attempts.summary(attempts.item(db, row["id"]))
    with Path(file).open("rb") as handle:
        raw = handle.read(256 * 1024 + 1)
    if len(raw) > 256 * 1024:
        raise ValueError("Handoff return file exceeds 256 KiB")
    report = json.loads(raw)
    if not isinstance(report, dict) or report.get("session_id") != external["session"]:
        raise ValueError("Return must match the recorded Claude session")
    reply = adapters.reply_fields(report.get("reply"))
    adapters.test_counts(reply["TESTS"])
    if external["kind"] == "cloud":
        cloud_head(repo, job, report.get("head"), request)
    model = report.get("model")
    start = {"type": "system", "subtype": "init", "model": model if adapters.session_identifier(model) else None,
             "session_id": external["session"]}
    result = {"type": "result", "result": report["reply"], "is_error": False, "session_id": external["session"],
              "usage": adapters.tokens(report.get("usage"))}
    workspace.atomic(directory / "stdout.jsonl", project.json_text(start) + "\n" + project.json_text(result) + "\n")
    attempts.finish(db, row["id"], "exited", 0)
    return attempts.summary(attempts.item(db, row["id"]))

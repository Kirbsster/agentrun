"""Detached per-attempt supervisor and ownership-gated worker entry point."""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

from . import attempts, policy, processes


def wait_for_dispatch(repo, job, queue_id, *, clock=time.time, sleep=time.sleep):
    with closing(attempts.connect(repo)) as db:
        # The parent launches us before committing the schedule and our identity.
        with db:
            db.execute("BEGIN IMMEDIATE")
            waiter = attempts.queued_job(db, job)
            if (waiter is None or waiter["id"] != queue_id or waiter["waiter_pid"] != os.getpid()
                    or not attempts.queue_process_alive(waiter)):
                return 0
        while attempts.owns_queue(row := attempts.queued_job(db, job), waiter):
            delay = row["start_at"] - clock()
            if delay > 0:
                sleep(min(delay, 60))
                continue
            try:
                result = attempts.dispatch(repo, job, None, waiter=waiter, clock=clock,
                                           when_quota_allows=bool(row["when_quota_allows"]))
            except (ValueError, OSError, subprocess.TimeoutExpired) as error:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if attempts.owns_queue(attempts.queued_job(db, job), waiter):
                        result = attempts.fail_queue(db, job, str(error) or type(error).__name__)
                    else:
                        result = None
                if result is None:
                    refresh_workspace(repo)
                    raise
            if result is None:
                continue
            try:
                if "start_at" not in result:
                    route = attempts.item(db, result["id"])["route"]
                    attempts.record_dispatch(repo, result, json.loads(route))
            finally:
                refresh_workspace(repo)
            if "start_at" not in result or result["state"] == "failed":
                break
    return 0


def execute(repo, attempt):
    with closing(attempts.connect(repo)) as db:
        row = attempts.item(db, attempt)
        worktree, args = attempts.payload(repo, db, row)
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = attempts.item(db, attempt)
            if row["cancel_requested"] or row["state"] != "starting" or time.time() >= row["deadline"]:
                return 125
            if attempts.identity(row["supervisor_pid"], group=True) != row["supervisor_identity"]:
                return 125
            pid = os.getpid()
            owned = attempts.identity(pid, group=True)
            if owned is None:
                raise ValueError("Worker process group identity could not be recorded")
            db.execute("UPDATE attempts SET state = 'running', worker_pid = ?, worker_identity = ? WHERE id = ?",
                       (pid, owned, attempt))
        processes.exec_worker(args, cwd=worktree, env=policy.worker_env(row["provider"]))
    return 125


def supervise(repo, attempt):
    with closing(attempts.connect()) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = attempts.item(db, attempt)
            if row["state"] != "queued":
                return 0
            pid = os.getpid()
            owned = attempts.identity(pid, group=True)
            if owned is None:
                raise ValueError("Supervisor process group identity could not be recorded")
            db.execute("UPDATE attempts SET state = 'starting', supervisor_pid = ?, supervisor_identity = ? WHERE id = ?",
                       (pid, owned, attempt))
        directory = attempts.private_directory(repo, attempt)
        try:
            proc = processes.worker(
                attempts.script("agentrun.supervisor", "execute", repo, attempt),
                cwd=repo, env=attempts.module_env(),
                stdout=directory / "stdout.jsonl", stderr=directory / "stderr.log",
            )
        except OSError:
            attempts.finish(db, attempt, "launch_failed")
            raise

        outcome = None
        escalates = None
        while proc.poll() is None:
            row = attempts.item(db, attempt)
            if outcome is None:
                if row["cancel_requested"]:
                    outcome = "cancelled"
                elif time.time() >= row["deadline"]:
                    outcome = "timed_out"
                if outcome:
                    sig = signal.SIGTERM if row["provider"] == "claude" else signal.SIGINT
                    if not attempts.signal_worker(row, sig):
                        # The launch helper may still be validating the claim.
                        proc.terminate()
                    escalates = time.monotonic() + 3
            elif time.monotonic() >= escalates:
                if not attempts.signal_worker(row, signal.SIGKILL):
                    proc.kill()
            time.sleep(0.15)
        row = attempts.item(db, attempt)
        if outcome is None and row["cancel_requested"] and row["worker_pid"] is None:
            outcome = "cancelled"
        if outcome is None and time.time() >= row["deadline"] and row["worker_pid"] is None:
            outcome = "timed_out"
        attempts.finish(db, attempt, outcome or ("exited" if row["worker_pid"] else "launch_failed"), proc.returncode)
    refresh_workspace(repo)
    return 0


def refresh_workspace(repo):
    from . import workspace

    try:
        workspace.snapshot(repo)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"agentrun supervisor: state saved, workspace refresh failed: {error}", file=sys.stderr)


def main():
    operation, repo, *args = sys.argv[1:]
    try:
        return {"execute": execute, "supervise": supervise, "queue": wait_for_dispatch}[operation](Path(repo), *args)
    except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        print(f"agentrun supervisor: {error}", file=sys.stderr)
        return 125


if __name__ == "__main__":
    raise SystemExit(main())

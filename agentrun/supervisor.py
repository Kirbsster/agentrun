"""Detached per-attempt supervisor and ownership-gated worker entry point."""

import os
import signal
import sys
import time
from contextlib import closing
from pathlib import Path

from . import attempts, policy, processes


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
    try:
        from . import workspace

        workspace.snapshot(repo)
    except (OSError, ValueError) as error:
        print(f"agentrun supervisor: saved attempt, workspace refresh failed: {error}", file=sys.stderr)
    return 0


def main():
    operation, repo, attempt = sys.argv[1:]
    try:
        return (execute if operation == "execute" else supervise)(Path(repo), attempt)
    except (OSError, ValueError) as error:
        print(f"agentrun supervisor: {error}", file=sys.stderr)
        return 125


if __name__ == "__main__":
    raise SystemExit(main())

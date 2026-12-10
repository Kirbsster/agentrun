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

from . import attempts, policy, processes, quota, records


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
                from . import lifecycle
                requeued = False
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    result = None
                    if attempts.owns_queue(attempts.queued_job(db, job), waiter):
                        if (isinstance(error, attempts.ConcurrencyRefusal)
                                and lifecycle.awaiting_auto_dispatch(db, job)):
                            db.execute("DELETE FROM project.dispatch_queue WHERE job = ?", (job,))
                            requeued = True
                        else:
                            result = attempts.fail_queue(db, job, str(error) or type(error).__name__)
                if requeued:
                    # Auto-dispatched jobs wait for a free slot instead of failing.
                    lifecycle.update_waiting_auto_dispatch(
                        repo, job, "waiting", f"Waiting for concurrency: {error}", wait_kind="concurrency",
                    )
                    # A slot may have freed before the wait was recorded.
                    lifecycle.retry_waiting_auto_dispatch(repo)
                    refresh_workspace(repo)
                    break
                if result is None:
                    refresh_workspace(repo)
                    raise
            if result is None:
                continue
            try:
                if "start_at" not in result:
                    route = attempts.item(db, result["id"])["route"]
                    attempts.record_dispatch(repo, result, json.loads(route))
                    from . import lifecycle
                    lifecycle.update_waiting_auto_dispatch(
                        repo, job, "dispatched", "Dispatched after quota reset", attempt=result["id"],
                    )
                elif result["state"] == "failed":
                    from . import lifecycle
                    lifecycle.update_waiting_auto_dispatch(
                        repo, job, "refused", result["error"] or "Scheduled dispatch failed",
                    )
                else:
                    from . import lifecycle
                    lifecycle.update_waiting_auto_dispatch(
                        repo, job, "waiting", f"Waiting for quota reset ({result['start_at']})",
                        wait_kind="quota", start_at=result["start_at"],
                    )
            finally:
                refresh_workspace(repo)
            if "start_at" not in result or result["state"] == "failed":
                break
    return 0


def execute(repo, attempt):
    with closing(attempts.connect(repo)) as db:
        row = attempts.item(db, attempt)
        resuming = json.loads(row["profile"]).get("agy_resume")
        worktree, args = (attempts.resume_payload if resuming else attempts.payload)(repo, db, row)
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


class StreamQuota:
    """Feed a Claude worker's rate_limit_event lines into the quota store while it runs."""

    def __init__(self, repo, db, row, started=None):
        self.repo, self.db, self.attempt = repo, db, row["id"]
        self.account, self.reserve = row["account"], row["reserve"]
        self.path = attempts.private_directory(repo, row["id"]) / "stdout.jsonl"
        self.offset, self.partial = 0, b""
        self.pending = bool(json.loads(row["profile"]).get("quota_provisional"))
        self.started = time.monotonic() if started is None else started

    def poll(self, *, enforce=True):
        try:
            with self.path.open("rb") as stream:
                stream.seek(self.offset)
                data = stream.read(1_048_576)
            self.offset += len(data)
            *lines, self.partial = (self.partial + data).split(b"\n")
            if len(self.partial) > quota.MAX_FRAME:
                self.partial = b""
            for line in lines:
                self.line(line, enforce)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, sqlite3.Error) as error:
            print(f"agentrun supervisor: quota capture failed: {error}", file=sys.stderr)

    def line(self, line, enforce):
        if b"rate_limit_event" not in line:
            return
        try:
            event = quota.capture_stream_event(line, self.account)
        except (OSError, ValueError, sqlite3.Error) as error:
            print(f"agentrun supervisor: quota capture failed: {error}", file=sys.stderr)
            return
        if event is None or not self.pending:
            return
        self.pending = False
        if not enforce or time.monotonic() - self.started > attempts.PROVISIONAL_SECONDS:
            return
        reason = attempts.stream_refusal(event, policy.shared(), self.reserve, self.account)
        if reason and attempts.refuse_provisional(self.db, self.attempt, reason):
            try:
                records.emit(self.repo, "quota_refusal", self.attempt, attempts.item(self.db, self.attempt)["job"],
                             provider="claude", reason=reason)
            except (OSError, ValueError, sqlite3.Error) as error:
                print(f"agentrun supervisor: quota refusal not recorded: {error}", file=sys.stderr)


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
        try:
            outcome, launched, code = run_worker(repo, db, attempt)
        except OSError:
            attempts.finish(db, attempt, "launch_failed")
            raise
        try:
            if outcome is None and launched and attempts.reserve_agy_resume(repo, db, attempt):
                # A resume that never launches leaves the first run's exit as the attempt's result.
                resumed_outcome, resumed, resumed_code = run_worker(repo, db, attempt)
                outcome = resumed_outcome
                if resumed:
                    code = resumed_code
        except (OSError, ValueError, sqlite3.Error) as error:
            print(f"agentrun supervisor: agy resume failed: {error}", file=sys.stderr)
        if outcome is None and launched:
            try:
                attempts.record_agy_failure(repo, db, attempt)
            except (OSError, ValueError, sqlite3.Error) as error:
                print(f"agentrun supervisor: failure reason not recorded: {error}", file=sys.stderr)
        attempts.finish(db, attempt, outcome or ("exited" if launched else "launch_failed"), code)
    refresh_workspace(repo)
    return 0


def run_worker(repo, db, attempt):
    """Run one worker process. Return (stop outcome or None, whether it launched, exit code)."""
    directory = attempts.private_directory(repo, attempt)
    proc = processes.worker(
        attempts.script("agentrun.supervisor", "execute", repo, attempt),
        cwd=repo, env=attempts.module_env(),
        stdout=directory / "stdout.jsonl", stderr=directory / "stderr.log",
    )
    outcome = None
    escalates = None
    watcher = None
    try:
        if attempts.item(db, attempt)["provider"] == "claude":
            watcher = StreamQuota(repo, db, attempts.item(db, attempt))
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"agentrun supervisor: quota capture disabled: {error}", file=sys.stderr)
    while proc.poll() is None:
        row = attempts.item(db, attempt)
        if watcher is not None:
            watcher.poll()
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
    if watcher is not None:
        watcher.poll(enforce=False)
        if watcher.partial.strip():
            watcher.line(watcher.partial, False)
    row = attempts.item(db, attempt)
    launched = bool(row["worker_pid"])
    if outcome is None and row["cancel_requested"] and not launched:
        outcome = "cancelled"
    if outcome is None and time.time() >= row["deadline"] and not launched:
        outcome = "timed_out"
    return outcome, launched, proc.returncode


def refresh_workspace(repo):
    from . import workspace

    try:
        workspace.snapshot(repo)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"agentrun supervisor: state saved, workspace refresh failed: {error}", file=sys.stderr)


def merge_queue(repo):
    from . import lifecycle

    lifecycle.run_queue(repo)
    refresh_workspace(repo)
    return 0


def main():
    operation, repo, *args = sys.argv[1:]
    try:
        return {"execute": execute, "supervise": supervise, "queue": wait_for_dispatch,
                "merge-queue": merge_queue}[operation](Path(repo), *args)
    except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        print(f"agentrun supervisor: {error}", file=sys.stderr)
        return 125


if __name__ == "__main__":
    raise SystemExit(main())

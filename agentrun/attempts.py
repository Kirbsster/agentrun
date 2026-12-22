"""Cross-project admission, attempt identities, recovery and collection."""

import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import adapters, claim, policy, processes, project, provider_quota, quota, records

ACTIVE = ("queued", "starting", "running", "external")
TERMINAL = ("exited", "cancelled", "timed_out", "interrupted", "launch_failed")
ACTIVE_SQL = "('queued','starting','running','external')"
START_STATES = {"dispatch": ("claimed",), "followup": ("returned", "failed", "verified"),
                "retry": ("returned", "failed", "verified"),
                "escalate": ("returned", "failed", "verified"),
                "handoff": ("claimed", "returned", "failed", "verified")}
MAX_SCHEDULE_DELAY = 31 * 86400
AGY_FOREGROUND = (
    "\nRun every command, including the full test suite, in the foreground and wait for it to finish. "
    "Never run a command in the background, and never end your turn while a command or background task "
    "is still running. Always commit completed in-scope work and then send the structured four-line reply.\n"
)
AGY_RESUME_MESSAGE = (
    "Your previous turn ended without completing the job's reply contract, possibly while a command was "
    "still running in the background. Wait for that command to finish (if it was lost, run it again in the "
    "foreground), commit completed in-scope work, and then reply with the four field lines: "
    "COMMITS|PR, STATUS, TESTS, UNSURE."
)
CLAUDE_DONTASK_HINT = (
    "\nUse Edit or Write for file changes. Under dontAsk permissions, issue one simple command per Bash call "
    "(no cd prefixes, '&&', ';', pipes, or heredocs).\n"
)


class QuotaRefusal(ValueError):
    def __init__(self, message, resets):
        super().__init__(message)
        self.resets = resets


class ConcurrencyRefusal(ValueError):
    pass


def connect(repo=None):
    db = quota.connect(quota.quota_db())
    db.execute("""
        CREATE TABLE IF NOT EXISTS attempts (
            id TEXT PRIMARY KEY, repo TEXT NOT NULL, job TEXT NOT NULL,
            provider TEXT NOT NULL, account TEXT NOT NULL,
            route TEXT NOT NULL, profile TEXT NOT NULL, brief_version INTEGER NOT NULL,
            state TEXT NOT NULL, created REAL NOT NULL, deadline REAL NOT NULL,
            reserve REAL NOT NULL, supervisor_pid INTEGER, supervisor_identity TEXT,
            worker_pid INTEGER, worker_identity TEXT, exit_code INTEGER,
            cancel_requested INTEGER NOT NULL DEFAULT 0, finished REAL, result TEXT,
            override_reason TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS interview_slots (
            id TEXT PRIMARY KEY, repo TEXT NOT NULL, provider TEXT NOT NULL,
            account TEXT NOT NULL, reserve REAL NOT NULL, expires REAL NOT NULL
        )
    """)
    if repo is not None:
        db.execute("ATTACH DATABASE ? AS project", (str(Path(repo) / ".agentrun/state.sqlite3"),))
        db.execute("""
            CREATE TABLE IF NOT EXISTS project.dispatch_queue (
                job TEXT PRIMARY KEY REFERENCES jobs(id), id TEXT NOT NULL,
                start_at REAL NOT NULL, reason TEXT NOT NULL, when_quota_allows INTEGER NOT NULL,
                waiter_pid INTEGER, waiter_identity TEXT, error TEXT, assumed_resets TEXT
            )
        """)
    return db


def identity(pid, group=False):
    if pid is None:
        return None
    try:
        proc = Path(f"/proc/{pid}/stat").read_text()
        fields = proc.rsplit(")", 1)[1].split()
        if fields[0] == "Z" or (group and int(fields[2]) != pid):
            return None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return f"{boot}:{fields[19]}"
    except (OSError, ValueError, IndexError):
        return None


def signal_worker(row, sig):
    pid, expected = row["worker_pid"], row["worker_identity"]
    if pid is None or expected is None or identity(pid, group=True) != expected:
        return False
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        return False
    return True


def script(module, *args):
    return [sys.executable, "-m", module, *map(str, args)]


def module_env():
    module_root = str(Path(__file__).resolve().parent.parent)
    return dict(os.environ, PYTHONPATH=module_root)


def private_directory(repo, attempt):
    directory = Path(repo) / ".agentrun/logs" / attempt
    directory.parent.mkdir(mode=0o700, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError("Runner log directories must not be symlinks")
    return directory


def item(db, attempt):
    row = db.execute("SELECT * FROM attempts WHERE id = ?", (attempt,)).fetchone()
    if row is None:
        raise ValueError("Unknown attempt")
    return row


def latest(db, repo, job):
    return db.execute(
        "SELECT * FROM attempts WHERE repo = ? AND job = ? ORDER BY created DESC LIMIT 1",
        (str(repo), job),
    ).fetchone()


def finish(db, attempt, state, exit_code=None, *, retry_auto_dispatch=True, auto_collect=True):
    with db:
        row = db.execute("SELECT repo, job FROM attempts WHERE id = ?", (attempt,)).fetchone()
        cursor = db.execute(f"""
            UPDATE attempts SET state = ?, exit_code = ?, finished = ?
            WHERE id = ? AND state IN {ACTIVE_SQL}
        """, (state, exit_code, time.time(), attempt))
    if auto_collect and cursor.rowcount and row is not None:
        # Move the job out of "running" as soon as its worker stops, so status,
        # workers and wait never show a finished attempt as still running.
        # Collection is idempotent; a manager's later collect returns this result.
        try:
            collect(Path(row["repo"]), row["job"])
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.TimeoutExpired):
            pass
    if retry_auto_dispatch and cursor.rowcount and row is not None:
        from . import lifecycle

        try:
            lifecycle.retry_waiting_auto_dispatch(Path(row["repo"]))
        except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired):
            pass


def quota_windows(provider, account, config, model, *, now=None):
    max_age = policy.count(config, "quota_max_age_seconds")
    if provider == "claude":
        result = quota.status(account, max_age, now=now)
    else:
        result = provider_quota.status(provider, account, max_age, now=now)
    windows = [window for window in result["windows"] if window["status"] != "disabled"]
    if provider == "agy":
        windows = provider_quota.agy_model_windows(windows, model)
    return windows


def window_headroom(windows):
    known = [window["used_percentage"] for window in windows if window["status"] == "observed"]
    return max(known, default=None), bool(windows) and len(known) == len(windows)


def headroom(provider, account, config, model=None):
    return window_headroom(quota_windows(provider, account, config, model))


PROVISIONAL_SECONDS = 120


def refuse_provisional(db, attempt, reason):
    """Record a quota refusal and request cancellation, as agentrun cancel does."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = item(db, attempt)
        if row["state"] not in ACTIVE:
            return False
        profile = json.loads(row["profile"]) | {"quota_refusal": reason}
        db.execute("UPDATE attempts SET profile = ?, cancel_requested = 1 WHERE id = ?",
                   (project.json_text(profile), attempt))
    return True


def stream_refusal(event, shared, reserved, account):
    """Explain why a worker's first rate_limit_event refuses a provisional attempt, or None."""
    soft = policy.percentage(shared, "soft_used_percentage")
    hard = policy.percentage(shared, "hard_used_percentage")
    ceiling = min(hard, 100 - policy.percentage(shared, "claude_manager_reserve_percentage"))
    details = []
    if event["status"] != "allowed":
        details.append(f"event status {event['status']}")
    for name, window in event["windows"].items():
        total = window["used_percentage"] + reserved
        if total >= ceiling:
            limit, limit_name = ceiling, "hard threshold or manager reserve"
        elif total >= soft:
            limit, limit_name = soft, "soft threshold"
        else:
            continue
        reservation = f" + {reserved:g}% reserved" if reserved else ""
        details.append(f"{name} {window['used_percentage']:g}% used{reservation} "
                       f"meets or exceeds the {limit:g}% {limit_name}")
    if not details:
        return None
    return f"Quota refused after start for claude account {account}. " + ", ".join(details)


def admit(db, repo, provider, account, project_config, shared, readings, override, *, windows=(), now=None,
          provisional=None, inputs=None):
    active = db.execute(
        f"SELECT repo, provider, account, reserve FROM attempts WHERE state IN {ACTIVE_SQL} "
        "UNION ALL SELECT repo, provider, account, reserve FROM interview_slots WHERE expires > ?",
        (time.time() if now is None else now,),
    ).fetchall()
    matching = [row for row in active if row["provider"] == provider and row["account"] == account]
    project_active = sum(row["repo"] == str(repo) for row in active)
    limits = {"global": policy.count(shared, "global_concurrency"),
              "account": policy.count(shared, "account_concurrency"),
              "project": policy.count(project_config, "project_concurrency")}
    if inputs is not None:
        inputs["concurrency"] = {"global": len(active), "account": len(matching), "project": project_active,
                                 "limits": limits}
        inputs["active_reservation_percentage"] = sum(row["reserve"] for row in matching)
    if len(active) >= limits["global"]:
        raise ConcurrencyRefusal("Global worker concurrency reached")
    if len(matching) >= limits["account"]:
        raise ConcurrencyRefusal("Account worker concurrency reached")
    if project_active >= limits["project"]:
        raise ConcurrencyRefusal("Project worker concurrency reached")

    used, complete = readings
    estimated = policy.percentage(shared, "reservation_percentage")
    soft = policy.percentage(shared, "soft_used_percentage")
    hard = policy.percentage(shared, "hard_used_percentage")
    if soft > hard:
        raise ValueError("Quota soft threshold exceeds hard threshold")
    manager = policy.percentage(shared, "claude_manager_reserve_percentage") if provider == "claude" else 0
    reserved = estimated + sum(row["reserve"] for row in matching)
    projected = None if used is None else used + reserved
    ceiling = min(hard, 100 - manager) if manager else hard
    hard_limited = projected is not None and projected >= ceiling
    if hard_limited:
        reason = "Known quota usage exceeds the hard threshold or Claude manager reserve"
    elif (provisional is not None and provider == "claude" and not override and not complete
          and all(window["status"] in ("observed", "unknown", "stale") for window in windows)
          and (projected is None or projected < soft)):
        # Only unknown or stale readings block this attempt: admit it and check its first stream event.
        provisional.append(True)
        return estimated
    elif (not complete or (projected is not None and projected >= soft)) and not override:
        reason = "Quota unknown" if not windows else "Quota refused"
    else:
        return estimated
    threshold = ceiling if override else min(soft, ceiling)
    resets = [window.get("resets_at") for window in windows
              if window["status"] != "observed" or window["used_percentage"] + reserved >= threshold]
    details = []
    for window in windows:
        name = window["window"]
        if "pool" in window:
            name = f"{window['pool']} / {name}"
        state = window["status"]
        if state == "stale":
            details.append(f"{name} stale (age {window['age_seconds']:g}s)")
        elif state != "observed":
            details.append(f"{name} {state}")
        else:
            usage = window["used_percentage"]
            total = usage + reserved
            if total >= ceiling:
                limit, limit_name = ceiling, "hard threshold or manager reserve"
            elif not override and total >= soft:
                limit, limit_name = soft, "soft threshold"
            else:
                continue
            reservation = f" + {reserved:g}% reserved" if reserved else ""
            details.append(f"{name} {usage:g}% used{reservation} meets or exceeds the {limit:g}% {limit_name}")
    reason += f" for {provider} account {account}"
    if details:
        reason += ". " + ", ".join(details)
    if not hard_limited:
        reason += ". Provide --override-quota with a reason."
    raise QuotaRefusal(reason, resets)


def same_request(row, mode, note, handoff):
    if row is None:
        return False
    settings = json.loads(row["profile"])
    return settings.get("mode", "dispatch") == mode and settings.get("note") == note and settings.get("handoff") == handoff


def checked_worktree(repo, details, *, clean=True):
    path = Path(details["worktree"])
    relative = f"branch refs/heads/{details['branch']}" if details["branch"] else "detached"
    if path.is_symlink() or relative not in claim.worktrees(repo).get(path, set()):
        raise ValueError("Worker worktree no longer matches its claim")
    head = claim.git(path, "rev-parse", "HEAD")
    if clean and claim.git(path, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Worker worktree contains local changes. Preserve or commit them before continuing.")
    return path, head


def parse_start(value, now):
    duration = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd])", value)
    try:
        if duration:
            start = now + float(duration[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[duration[2]]
        else:
            parsed = datetime.fromisoformat(value)
            start = parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp()
    except (ValueError, OverflowError, OSError) as error:
        raise ValueError("--not-before requires an ISO-8601 date and time or a duration such as 90m or 5h") from error
    if not now < start <= now + MAX_SCHEDULE_DELAY:
        raise ValueError("--not-before must be in the future and at most 31 days ahead")
    return start


def queue_summary(row):
    return {
        "id": row["id"], "job": row["job"], "state": "failed" if row["error"] else "queued",
        "start_at": datetime.fromtimestamp(row["start_at"], timezone.utc).isoformat(),
        "reason": row["reason"], "when_quota_allows": bool(row["when_quota_allows"]),
        "error": row["error"], "assumed_quota_resets": json.loads(row["assumed_resets"] or "[]"),
    }


def show_schedules(db, jobs):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'dispatch_queue' AND type = 'table'").fetchone():
        return
    entries = {row["job"]: row for row in db.execute("SELECT * FROM dispatch_queue")}
    for job in jobs:
        if job["state"] == "claimed" and (row := entries.get(job["id"])) is not None:
            job["dispatch_queue"] = queue_summary(row)
            if row["error"] is None:
                job["state"] = "queued"


def queue_description(entry):
    return f"{entry['reason']} · {entry['start_at']}"


def queued_job(db, job):
    return db.execute("SELECT * FROM project.dispatch_queue WHERE job = ?", (job,)).fetchone()


def owns_queue(current, waiter):
    return current is not None and current["error"] is None and all(
        current[key] == waiter[key] for key in ("id", "waiter_pid", "waiter_identity")
    )


def queue_process_alive(row):
    expected = row["waiter_identity"]
    return expected is not None and identity(row["waiter_pid"], group=True) == expected


def launch_waiter(db, repo, job, queue_id):
    directory = private_directory(repo, queue_id)
    process = processes.detach(script("agentrun.supervisor", "queue", repo, job, queue_id),
                               cwd=repo, output=directory / "waiter.log", env=module_env())
    owned = identity(process.pid, group=True)
    if owned is None:
        raise ValueError("Waiter process group identity could not be recorded")
    db.execute("UPDATE project.dispatch_queue SET waiter_pid = ?, waiter_identity = ? WHERE job = ?",
               (process.pid, owned, job))


def schedule(db, repo, job, start, reason, when_quota_allows, waiter=None, *, assumed=()):
    try:
        datetime.fromtimestamp(start, timezone.utc)
    except (ValueError, OverflowError, OSError) as error:
        raise ValueError("Scheduled start time is out of range") from error
    if waiter is None:
        queue_id = uuid.uuid4().hex
        db.execute("DELETE FROM project.dispatch_queue WHERE job = ?", (job,))
        db.execute("""
            INSERT INTO project.dispatch_queue (job, id, start_at, reason, when_quota_allows)
            VALUES (?, ?, ?, ?, ?)
        """, (job, queue_id, start, reason, when_quota_allows))
        launch_waiter(db, repo, job, queue_id)
    else:
        db.execute("UPDATE project.dispatch_queue SET start_at = ?, reason = ?, assumed_resets = ? WHERE job = ?",
                   (start, reason, project.json_text(assumed), job))
    return queue_summary(queued_job(db, job))


def fail_queue(db, job, error, *, assumed=None):
    db.execute("""
        UPDATE project.dispatch_queue SET error = ?, waiter_pid = NULL, waiter_identity = NULL,
            assumed_resets = COALESCE(?, assumed_resets) WHERE job = ?
    """, (error, project.json_text(assumed) if assumed is not None else None, job))
    return queue_summary(queued_job(db, job))


def prepare_worker(repo, worktree, config, provider, start, waiter, handoff, details):
    profile, account = policy.worker_config(config, provider)
    if handoff:
        kinds = profile.get("handoffs", [])
        if provider != "claude" or not isinstance(kinds, list) or handoff["kind"] not in kinds:
            raise ValueError("Configure this Claude handoff type in the human-approved worker profile")
        if handoff["kind"] == "cloud" and not details["branch"]:
            raise ValueError("Cloud handoffs require a code claim with a reserved branch")
    elif start is None:
        adapters.auth(provider, repo)
        adapters.preflight(provider, worktree, profile=profile)
    refresh_error = None
    if start is None and provider != "claude" and (waiter is not None or profile.get("refresh_quota", True)):
        try:
            provider_quota.refresh(provider, account)
        except (ValueError, OSError, subprocess.TimeoutExpired) as error:
            refresh_error = str(error) or type(error).__name__
    cli_version = None if handoff or start is not None else adapters.version(provider, repo)
    return profile, account, refresh_error, cli_version


def dispatch_windows(provider, account, shared, model, now, waiter):
    windows = quota_windows(provider, account, shared, model, now=now)
    assumed = []
    if waiter is not None and provider == "claude":
        for window in windows:
            if window["status"] == "expired":
                assumed.append({key: window[key] for key in ("window", "resets_at")})
                window.update(status="observed", used_percentage=0)
    return windows, assumed


def routing_history(rows):
    history = []
    for row in rows:
        route = json.loads(row["route"])
        result = json.loads(row["result"]) if row["result"] else {}
        profile = json.loads(row["profile"])
        history.append({"id": row["id"], "route": {key: route[key] for key in ("provider", "model", "effort")},
                        "failed": result.get("state") == "failed" or bool(row["exit_code"] and not profile.get("quota_refusal")),
                        "quota_refused": bool(profile.get("quota_refusal"))})
    return history


def confirm_dispatch(db, repo, config, shared, spec, placeholder, pinned, options, network, evidence,
                     workers, attempt_rows, now, waiter):
    from . import routing

    checks = {}

    def evaluate(option):
        route = option["route"]
        provider = route["provider"]
        if option["capability_error"]:
            return ValueError(option["capability_error"]), {}
        worker = workers[provider]
        if isinstance(worker, Exception):
            return worker, {}
        _, account, refresh_error, _ = worker
        windows, assumed = dispatch_windows(provider, account, shared, route["model"], now, waiter)
        inputs = {"account": account, "quota_windows": windows, "assumed_quota_resets": assumed,
                  "quota_refresh_error": refresh_error, "quota_policy": {
                      key: shared[key] for key in ("soft_used_percentage", "hard_used_percentage",
                                                  "reservation_percentage", "claude_manager_reserve_percentage")}}
        checks[routing.route_key(route)] = inputs
        used, complete = window_headroom(windows)
        provisional = []
        try:
            admit(db, repo, provider, account, config, shared, (used, complete and not refresh_error),
                  None, windows=windows, now=now, provisional=provisional, inputs=inputs)
        except QuotaRefusal as error:
            if refresh_error:
                error = QuotaRefusal("Quota refresh failed. " + refresh_error, [])
            return error, inputs
        except ValueError as error:
            return error, inputs
        inputs["provisional"] = bool(provisional)
        return None, inputs

    selected, confirmation, blocked = routing.confirm(
        placeholder, pinned, options, routing_history(attempt_rows), network=network,
        spec=spec, evidence=evidence, evaluate=evaluate, now=now, policy_settings=routing.routing_policy(config))
    return selected, confirmation, blocked, checks


def dispatch(repo, job, override, *, mode="dispatch", note=None, handoff=None, model=None, effort=None,
             when_quota_allows=False, not_before=None, waiter=None, clock=time.time):
    repo = Path(repo).resolve()
    if mode != "dispatch" and (when_quota_allows or not_before is not None or waiter is not None):
        raise ValueError("Only initial dispatches can be scheduled")
    if override is not None and (when_quota_allows or not_before is not None):
        raise ValueError("--override-quota cannot be combined with scheduled dispatch")
    start = parse_start(not_before, clock()) if not_before is not None else None
    if override is not None and not override.strip():
        raise ValueError("Quota override reason cannot be empty")
    if mode in ("followup", "retry", "escalate") and (not isinstance(note, str) or not note.strip() or len(note) > 8000 or "\0" in note):
        raise ValueError("Provide a continuation instruction, retry reason or escalation reason of at most 8000 characters")
    from . import routing

    config, shared = policy.settings(repo), policy.shared()
    runtime_confirmation = mode == "dispatch" and start is None
    workers = {}
    with closing(project.open_state(repo)) as project_db:
        row = project.get_job(project_db, job)
        if row["state"] == "running":
            if waiter is not None:
                raise ValueError("Job is no longer dispatchable")
            if mode != "escalate":
                with closing(connect()) as db:
                    previous = latest(db, repo, job)
                    if same_request(previous, mode, note, handoff):
                        if handoff and previous["state"] == "external":
                            with closing(connect(repo)) as attached:
                                return prepare_handoff(repo, attached, previous)
                        return summary(previous)
            raise ValueError("Collect the current attempt before starting another")
        if row["state"] not in START_STATES[mode]:
            raise ValueError("Job must be claimed before dispatch" if mode == "dispatch"
                             else "Collect an attempt before escalating" if mode == "escalate"
                             else "Collect an attempt before a follow-up or retry")
        route = json.loads(row["route"]) if row["route"] else None
        claim_row = project_db.execute("SELECT details FROM job_claims WHERE job_id = ?", (job,)).fetchone()
        if claim_row is None:
            raise ValueError("Job has no claim record")
        details = json.loads(claim_row["details"])
        if runtime_confirmation:
            spec = json.loads(row["spec"])
            placeholder = route["confirmation"]["placeholder_route"] if route and "confirmation" in route else route
            pinned = bool(spec.get("route_pinned") or (placeholder and placeholder.get("pinned")))
            evidence = routing.recommend(project_db, repo, job, evidence_only=True)
            options, network = routing.dispatch_options(config, spec, placeholder, pinned, evidence)
    if mode == "escalate":
        target = routing.ladder_step(config, route["provider"], route["model"], route["effort"],
                                     target_model=model, target_effort=effort)
        effective_model = target["model"]
    elif route is not None:
        effective_model = route["model"]
    with closing(connect()) as history:
        prior = latest(history, repo, job)
    worktree, start_head = checked_worktree(repo, details)
    if (row["state"] == "claimed" or not details["branch"]) and start_head != details["head"]:
        raise ValueError("Worker worktree has changed since its claim")
    if runtime_confirmation:
        for option in options:
            provider = option["route"]["provider"]
            if option["capability_error"] or provider in workers:
                continue
            try:
                workers[provider] = prepare_worker(repo, worktree, config, provider, start, waiter, handoff, details)
                if workers[provider][3] is None and shutil.which(provider) is None:
                    raise ValueError(f"{provider} CLI is unavailable")
            except (ValueError, OSError, subprocess.TimeoutExpired) as error:
                workers[provider] = error
    elif start is None or route is not None:
        if route is None:
            raise ValueError("Job has no route for this attempt")
        provider = route["provider"]
        profile, account, refresh_error, cli_version = prepare_worker(
            repo, worktree, config, provider, start, waiter, handoff, details)
        if refresh_error and not override:
            raise ValueError("Quota refresh failed. " + refresh_error)

    attempt = uuid.uuid4().hex
    with closing(connect(repo)) as db:
        if mode == "escalate" or runtime_confirmation:
            project.ensure_route_history(db, schema="project")
        with db:
            db.execute("BEGIN IMMEDIATE")
            queued = queued_job(db, job)
            if waiter is not None:
                if not owns_queue(queued, waiter) or queued["start_at"] > clock():
                    return None
            elif queued is not None and queued["error"] is None:
                raise ValueError("Job already has a scheduled dispatch. Cancel it before issuing a new dispatch.")
            current = db.execute("SELECT state, route, spec FROM project.jobs WHERE id = ?", (job,)).fetchone()
            previous = latest(db, repo, job)
            if current["state"] not in START_STATES[mode]:
                if mode != "escalate" and current["state"] == "running" and same_request(previous, mode, note, handoff):
                    return summary(previous)
                raise ValueError("Job is no longer dispatchable")
            if current["route"] != row["route"] or current["spec"] != row["spec"]:
                raise ValueError("The job's route or spec changed while preparing this request")
            spec = json.loads(current["spec"])
            if mode == "dispatch":
                for dependency in spec["depends_on"]:
                    dep = db.execute("SELECT state, spec FROM project.jobs WHERE id = ?", (dependency,)).fetchone()
                    required = "merged" if json.loads(dep["spec"])["type"] == "code" else "accepted"
                    if dep["state"] != required:
                        raise ValueError(f"Dependency {dependency} must be {required} first")
            attempt_rows = db.execute("SELECT * FROM attempts WHERE repo = ? AND job = ? ORDER BY created, id",
                                      (str(repo), job)).fetchall()
            # Attempts stopped by their first stream reading never consumed a limit.
            # Attempts stopped by their first stream reading, or by the machine or provider
            # (killed, interrupted, rate limited), never consumed a limit.
            counted = [json.loads(entry["profile"]) for entry in attempt_rows
                       if not json.loads(entry["result"] or "{}").get("resource_stop")]
            counted = [entry for entry in counted if not entry.get("quota_refusal")]
            escalations = sum(entry.get("mode") == "escalate" for entry in counted)
            ordinary = len(counted) - escalations
            if mode == "escalate":
                escalation_limit = spec.get("escalation_limit")
                if escalation_limit is None:
                    escalation_limit = 1
                if escalations >= escalation_limit:
                    raise ValueError("Job escalation limit reached")
            elif ordinary >= spec["attempt_limit"]:
                raise ValueError("Job attempt limit reached")
            if current["state"] != "claimed" and (previous is None or not previous["result"]):
                raise ValueError("Collect the previous attempt first")
            if current["state"] != "claimed" and (prior is None or prior["id"] != previous["id"]):
                raise ValueError("A different attempt completed while preparing this request")
            session = None
            anchor = attempt
            if mode == "followup":
                if json.loads(previous["profile"]).get("handoff"):
                    raise ValueError("Continue an external Claude session through its manager handoff or use retry")
                if previous["provider"] != provider or previous["account"] != account:
                    raise ValueError("The previous session belongs to another provider or account. Use retry.")
                session = json.loads(previous["result"]).get("session_id")
                if not adapters.session_identifier(session) or previous["state"] != "exited":
                    raise ValueError("No usable session ID from the previous attempt. Use retry.")
                anchor = json.loads(previous["profile"]).get("report_anchor", previous["id"])
            if mode != "escalate":
                version = db.execute("SELECT MAX(version) FROM project.briefs WHERE job_id = ?", (job,)).fetchone()[0]
                if version is None and not (mode == "dispatch" and route is None):
                    raise ValueError("Job has no saved brief")
            if start is not None:
                return schedule(db, repo, job, start, "not-before", when_quota_allows)
            now = clock()
            assumed = []
            provisional = None if handoff else []
            confirmation = None
            try:
                if runtime_confirmation:
                    selected, confirmation, blocked, checks = confirm_dispatch(
                        db, repo, config, shared, spec, placeholder, pinned, options, network, evidence,
                        workers, attempt_rows, now, waiter)
                    provider = selected["provider"]
                    attempt_check = checks.get(routing.route_key(selected), {})
                    assumed = attempt_check.get("assumed_quota_resets", [])
                    manual_override = None
                    if blocked is not None:
                        # The explicit manual escape hatch applies only to quota on the original route.
                        if not (override and placeholder and isinstance(blocked, QuotaRefusal)
                                and routing.route_key(selected) == routing.route_key(placeholder)):
                            raise blocked
                        manual_override = override
                        confirmation["reason"] = "Placeholder retained by explicit manual quota override"
                    override = manual_override
                    profile, account, refresh_error, cli_version = workers[provider]
                    windows = attempt_check["quota_windows"]
                else:
                    windows, assumed = dispatch_windows(provider, account, shared, effective_model, now, waiter)
                used, complete = window_headroom(windows)
                reserved = admit(db, repo, provider, account, config, shared, (used, complete and not refresh_error),
                                 override, windows=windows, now=now, provisional=provisional)
            except QuotaRefusal as error:
                if when_quota_allows:
                    reset = min((reset for reset in error.resets if reset is not None and reset > now), default=None)
                    if reset is not None:
                        return schedule(db, repo, job, reset + policy.quota_reset_margin(shared), "quota reset",
                                        when_quota_allows, waiter, assumed=assumed)
                if waiter is None:
                    raise
                return fail_queue(db, job, str(error), assumed=assumed)
            if confirmation is not None:
                new_route = selected | {"reason": confirmation["reason"], "source": "runtime_confirmation",
                                        "confirmation": confirmation}
                project.record_route(db, job, new_route, previous=route, schema="project")
                if version is None or route is None or routing.route_key(selected) != routing.route_key(route):
                    project.validate_brief_design(db, spec, schema="project")
                    version = project.save_brief_version(db, job, spec, new_route, schema="project")["version"]
                route_snapshot = new_route | {"cli_version": cli_version}
            elif mode == "escalate":
                current_route = json.loads(current["route"])
                target = routing.ladder_step(config, current_route["provider"], current_route["model"],
                                             current_route["effort"], target_model=model, target_effort=effort)
                previous_route = {
                    "provider": current_route["provider"],
                    "model": current_route["model"],
                    "effort": current_route["effort"],
                    "source": current_route.get("source"),
                    "reason": current_route.get("reason"),
                }
                new_route = {
                    "provider": current_route["provider"],
                    "model": target["model"],
                    "effort": target["effort"],
                    "reason": note,
                    "source": "escalation",
                    "previous_route": previous_route,
                }
                if "confirmation" in current_route:
                    new_route["confirmation"] = current_route["confirmation"]
                project.record_route(db, job, new_route, previous=current_route, schema="project")
                version = project.save_brief_version(db, job, spec, new_route, schema="project")["version"]
                route_snapshot = new_route | {"cli_version": cli_version}
            else:
                route_snapshot = json.loads(current["route"]) | {"cli_version": cli_version}
            runtime = spec["runtime_seconds"]
            selected_profile = {key: profile[key] for key in ("allow_git_metadata", "allowed_tools", "commit_trailer", "deny_commands", "network", "sandbox")
                                if key in profile}
            if project.report_probes_enabled(config, spec):
                selected_profile["report_probes"] = True
            selected_profile.update(mode=mode, note=note, session=session, start_head=start_head,
                                    prior_attempt=previous["id"] if previous else None, report_anchor=anchor, handoff=handoff)
            if assumed:
                selected_profile["assumed_quota_resets"] = assumed
            if provisional:
                selected_profile["quota_provisional"] = True
            db.execute("""
                INSERT INTO attempts (id, repo, job, provider, account, route, profile, brief_version,
                                      state, created, deadline, reserve, override_reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (attempt, str(repo), job, provider, account, project.json_text(route_snapshot),
                  project.json_text(selected_profile), version, "external" if handoff else "queued",
                  now, now + runtime, reserved, override))
            db.execute("UPDATE project.jobs SET state = 'running' WHERE id = ?", (job,))
            if queued is not None:
                db.execute("DELETE FROM project.dispatch_queue WHERE job = ?", (job,))
            if (waiter is None and db.execute(
                "SELECT 1 FROM project.sqlite_master WHERE type='table' AND name='auto_dispatch'"
            ).fetchone()):
                db.execute(
                    "DELETE FROM project.auto_dispatch WHERE job = ? AND state IN ('needs-route', 'refused', 'opt-out', 'waiting')",
                    (job,),
                )
            if db.execute("SELECT 1 FROM project.sqlite_master WHERE type='table' AND name='verification'").fetchone():
                verified = db.execute("SELECT report FROM project.verification WHERE job = ?", (job,)).fetchone()
                if verified:
                    report = json.loads(verified["report"])
                    db.execute("UPDATE project.verification SET report = ? WHERE job = ?",
                               (project.json_text(report | {"status": "stale"}), job))
        try:
            if handoff:
                return prepare_handoff(repo, db, item(db, attempt))
            log_dir = private_directory(repo, attempt)
            processes.detach(script("agentrun.supervisor", "supervise", repo, attempt),
                             cwd=repo, output=log_dir / "supervisor.log", env=module_env())
        except (OSError, ValueError):
            finish(db, attempt, "launch_failed", retry_auto_dispatch=False)
            raise
        result = summary(item(db, attempt))
        if confirmation is not None:
            record_dispatch(repo, result, route_snapshot, override)
        return result


def summary(row):
    route = json.loads(row["route"])
    request = json.loads(row["profile"])
    return {key: row[key] for key in (
        "id", "job", "provider", "account", "state", "created", "deadline", "finished",
        "exit_code", "cancel_requested",
    )} | {"collected": row["result"] is not None, "requested_model": route["model"],
          "effort": route["effort"], "cli_version": route.get("cli_version"),
          "brief_version": row["brief_version"],
          "mode": request.get("mode", "dispatch"), "prior_attempt": request.get("prior_attempt"),
          **({"assumed_quota_resets": request["assumed_quota_resets"]} if request.get("assumed_quota_resets") else {}),
          **({"quota_refusal": request["quota_refusal"]} if request.get("quota_refusal") else {}),
          **({"agy_resumed": True} if request.get("agy_resume") else {}),
          **({"failure_reason": request["failure_reason"]} if request.get("failure_reason") else {}),
          "needs_external_confirmation": row["state"] == "external" and
          (bool(row["cancel_requested"]) or row["deadline"] <= time.time())}


def record_dispatch(repo, result, route, override=None):
    records.emit(repo, result["mode"], result["id"], result["job"],
                 provider=route.get("provider"), model=route.get("model"), effort=route.get("effort"),
                 status=result["state"], cli_version=result["cli_version"], attempt_mode=result["mode"],
                 prior_attempt=result["prior_attempt"], quota_override_reason=override, routing_reason=route.get("reason"),
                 **(route.get("confirmation") if result["mode"] == "dispatch" and "confirmation" in route else {}),
                 **({"assumed_quota_resets": result["assumed_quota_resets"]} if result.get("assumed_quota_resets") else {}))


def workers(repo):
    with closing(connect()) as db:
        rows = db.execute("SELECT * FROM attempts WHERE repo = ? ORDER BY created DESC", (str(repo),))
        return [summary(row) for row in rows]


def recover(repo):
    recovered = []
    with closing(connect()) as db:
        rows = db.execute(
            f"SELECT * FROM attempts WHERE repo = ? AND state IN {ACTIVE_SQL}", (str(repo),),
        ).fetchall()
        for row in rows:
            if row["state"] == "external":
                continue
            registered = row["supervisor_identity"]
            if not registered and time.time() < row["created"] + 10:
                continue
            if registered is not None and identity(row["supervisor_pid"], group=True) == registered:
                continue
            pid, expected = row["worker_pid"], row["worker_identity"]
            if pid is not None and expected and identity(pid, group=True) == expected:
                # A worker whose supervisor died cannot report a reliable exit status.
                # Terminate the verified owned group so it cannot overrun its budget.
                signal_worker(row, signal.SIGTERM)
                earliest = time.monotonic() + 2
                while identity(pid, group=True) == expected and time.monotonic() < earliest:
                    time.sleep(0.05)
                signal_worker(row, signal.SIGKILL)
            finish(db, row["id"], "interrupted")
            recovered.append(summary(item(db, row["id"])))
    with closing(connect(repo)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT * FROM project.dispatch_queue WHERE error IS NULL ORDER BY start_at").fetchall()
        for row in rows:
            if queue_process_alive(row):
                continue
            try:
                launch_waiter(db, repo, row["job"], row["id"])
            except (OSError, ValueError) as error:
                recovered.append(queue_summary(row) | {"recovery": "waiter restart failed", "error": str(error)})
            else:
                recovered.append(queue_summary(row) | {"recovery": "waiter restarted"})
    return recovered


def cancel(repo, job):
    with closing(connect(repo)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        queued = queued_job(db, job)
        if queued is not None:
            db.execute("DELETE FROM project.dispatch_queue WHERE job = ?", (job,))
            if db.execute(
                "SELECT 1 FROM project.sqlite_master WHERE type='table' AND name='auto_dispatch'"
            ).fetchone():
                db.execute("DELETE FROM project.auto_dispatch WHERE job = ? AND state = 'waiting'", (job,))
        else:
            row = latest(db, repo, job)
            if row is None:
                raise ValueError("Job has no attempt")
            if row["state"] in ACTIVE:
                db.execute("UPDATE attempts SET cancel_requested = 1 WHERE id = ?", (row["id"],))
            return summary(item(db, row["id"]))
    if queue_process_alive(queued):
        try:
            os.killpg(queued["waiter_pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass
    return {"id": queued["id"], "job": job, "state": "claimed"}


def wait(repo, job, timeout):
    stop = time.monotonic() + timeout if timeout is not None else None
    while True:
        with closing(connect(repo)) as db, db:
            db.execute("BEGIN")
            results = [summary(row) for row in db.execute(
                "SELECT * FROM attempts WHERE repo = ? ORDER BY created DESC", (str(repo),))]
            queued = [queue_summary(row) for row in db.execute("SELECT * FROM project.dispatch_queue")
                      if job is None or row["job"] == job]
        if job is not None:
            results = [result for result in results if result["job"] == job][:1]
        if not results and not queued:
            raise ValueError("No matching attempts or scheduled dispatches")
        for entry in queued:
            if entry["state"] == "failed":
                return entry
        for result in results:
            if result["state"] in TERMINAL and (job is not None or not result["collected"]):
                return result
        if job is None and not queued and all(result["collected"] for result in results):
            return {"state": "idle", "job": None}
        if stop is not None and time.monotonic() >= stop:
            return {"state": "waiting", "job": job}
        time.sleep(0.2)


RESOURCE_STOP_STATES = ("interrupted", "launch_failed")
RESOURCE_STOP_EXIT_CODES = (-9, 137)


def salvage_worktree(repo, job, state, provider_error):
    """Commit a stopped code worker's uncommitted work so a retry or another provider keeps it."""
    try:
        with closing(project.open_state(repo)) as project_db:
            spec = project_db.execute("SELECT spec FROM jobs WHERE id = ?", (job,)).fetchone()
            claim_row = project_db.execute("SELECT details FROM job_claims WHERE job_id = ?", (job,)).fetchone()
        if spec is None or claim_row is None or json.loads(spec["spec"])["type"] != "code":
            return None
        worktree = Path(json.loads(claim_row["details"])["worktree"])
        if not worktree.is_dir():
            return None
        changed = processes.run(["git", "diff", "--name-only", "-z", "HEAD", "--"], cwd=worktree)
        untracked = processes.run(["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=worktree)
        if changed.returncode or untracked.returncode:
            return None
        names = [name for name in (os.fsdecode(changed.stdout) + os.fsdecode(untracked.stdout)).split("\0") if name]
        if not names:
            return None
        if processes.run(["git", "add", "-A", "--", *names], cwd=worktree).returncode:
            return None
        reason = provider_error or state
        message = f"{job}: salvage uncommitted work after the worker stopped ({reason})"
        commit = processes.run(["git", "-c", "commit.gpgSign=false", "commit", "-q", "--no-verify", "-m", message],
                               cwd=worktree)
        if commit.returncode:
            return None
        return processes.run(["git", "rev-parse", "HEAD"], cwd=worktree).stdout.decode().strip() or None
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.TimeoutExpired):
        return None


def collect(repo, job, *, reparse=False):
    with closing(connect()) as db:
        row = latest(db, repo, job)
        if row is None or row["state"] not in TERMINAL:
            raise ValueError("No completed attempt to collect")
        previous = json.loads(row["result"]) if row["result"] else None
        if previous and (not reparse or previous.get("previous_collection")):
            return previous
        if reparse and (not previous or not previous.get("reply_error")):
            raise ValueError("Reparsing requires a previously collected reply parsing error")
    directory = private_directory(repo, row["id"])
    result = adapters.collect(row["provider"], directory)
    result.pop("agy_incomplete", None)
    if row["state"] != "exited":
        result.pop("failure_reason", None)
    if row["exit_code"] and not result["provider_error"]:
        result["provider_error"] = adapters.classify("\n".join(log_tail(repo, job, 10, "stderr.log")))
    route = json.loads(row["route"])
    request = json.loads(row["profile"])
    result.update({"attempt": row["id"], "job": job, "execution_state": row["state"],
                   "cli_version": route.get("cli_version"), "requested_model": route["model"],
                   "elapsed_seconds": row["finished"] - row["created"],
                   "mode": request.get("mode", "dispatch"), "prior_attempt": request.get("prior_attempt")})
    good = row["state"] == "exited" and row["exit_code"] == 0 and result["reply"] is not None and not result["provider_error"]
    # A worker stopped by the machine or its provider (killed, interrupted, quota) did not fail
    # on its merits: that attempt does not count toward attempt_limit.
    if not good and (row["state"] in RESOURCE_STOP_STATES or row["exit_code"] in RESOURCE_STOP_EXIT_CODES
                     or result["provider_error"] == "rate_limited"):
        result["resource_stop"] = True
    if not good and not reparse:
        salvaged = salvage_worktree(repo, job, row["state"], result.get("provider_error"))
        if salvaged:
            result["salvaged_commit"] = salvaged
    if reparse and not good:
        raise ValueError(result.get("reply_error") or "The saved attempt still does not have a successful reply")
    with closing(connect(repo)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        current = latest(db, repo, job)
        if current["id"] != row["id"]:
            raise ValueError("The job's current attempt changed during collection")
        if current["result"] is not None and (not reparse or current["result"] != row["result"]):
            return json.loads(current["result"])
        spec = db.execute("SELECT spec, state FROM project.jobs WHERE id = ?", (job,)).fetchone()
        if reparse:
            if spec["state"] != "failed":
                raise ValueError("Only a failed collection can be reparsed")
            result["previous_collection"] = previous
        specification = json.loads(spec["spec"])
        if specification["type"] != "code" and request.get("report_anchor"):
            snapshot_report(repo, directory, request["report_anchor"])
        budget = specification.get("token_budget")
        if budget is not None:
            measured = (result["usage"] or {}).get("total_tokens")
            result["token_budget"] = {"advisory": budget, "provider_total": measured,
                                      "exceeded": None if measured is None else measured > budget}
        if result["provider_error"] == "permission_or_auth":
            result["needs_human"] = "Check the worker's subscription login and permission profile."
        result["state"] = "returned" if good else "failed"
        job_state = result["state"]
        if request.get("quota_refusal"):
            # The worker was stopped by its first quota reading, so the job can be dispatched again.
            result.update(state="quota_refused", quota_refusal=request["quota_refusal"])
            job_state = "claimed" if result["mode"] == "dispatch" else "failed"
        db.execute("UPDATE attempts SET result = ? WHERE id = ?", (project.json_text(result), row["id"]))
        db.execute("UPDATE project.jobs SET state = ? WHERE id = ?", (job_state, job))
        return result


def payload(repo, db, row):
    current = db.execute(
        "SELECT j.spec, c.details, b.content FROM project.jobs j "
        "JOIN project.job_claims c ON c.job_id = j.id "
        "JOIN project.briefs b ON b.job_id = j.id AND b.version = ? WHERE j.id = ?",
        (row["brief_version"], row["job"]),
    ).fetchone()
    spec = json.loads(current["spec"])
    details = json.loads(current["details"])
    profile = json.loads(row["profile"])
    worktree, head = checked_worktree(repo, details)
    if head != profile.get("start_head", details["head"]):
        raise ValueError("Worker worktree has changed since this attempt was reserved")
    git_dir = claim.git(worktree, "rev-parse", "--path-format=absolute", "--git-dir")
    common = claim.git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    directory = private_directory(repo, row["id"])
    cwd = worktree
    brief = current["content"]
    mode = profile.get("mode", "dispatch")
    if mode == "followup":
        if spec["type"] == "code":
            scope_reminder = (
                "You may read any file, but change only May touch paths and never edit Leave alone paths. "
                "Commit completed in-scope work before replying, list out-of-scope needs or sandbox-blocked tests "
                "under UNSURE, and reply STATUS blocked or failed only when acceptance checks cannot be met inside scope at all. "
            )
        else:
            scope_reminder = (
                "You may read any file without modifying repository files, and never edit Leave alone paths. "
                "Finish report.md, list out-of-scope needs or sandbox-blocked checks under UNSURE, "
                "and reply STATUS blocked or failed only when acceptance checks cannot be met inside scope at all. "
            )
        brief = (
            "Continue the original job in this same session and worktree. Keep its scope, acceptance checks, "
            f"and restrictions. {scope_reminder}"
            "End your reply with the four contract field lines: COMMITS|PR, STATUS, TESTS, UNSURE.\n"
            f"Manager's follow-up:\n{profile['note']}\n"
        )
    elif mode == "retry":
        brief += ("\nThis is a fresh session in the existing claim. Inspect all prior changes before editing.\n"
                  f"Manager's reason for retry:\n{profile['note']}\n")
    elif mode == "escalate":
        route_info = json.loads(row["route"])
        previous = route_info.get("previous_route") or {}
        lower = (f"{previous['provider']} / {previous['model']} / {previous['effort']}"
                 if previous.get("provider") and previous.get("model") and previous.get("effort")
                 else "a lower tier")
        brief += (
            f"\nThis is an escalated attempt in a fresh session on the existing claim. "
            f"A lower tier ({lower}) attempted the job first. "
            "Inspect all prior changes before editing.\n"
            f"Manager's reason for escalation:\n{profile['note']}\n"
        )
    trailer = profile.get("commit_trailer")
    if spec["type"] == "code" and trailer:
        if not isinstance(trailer, str) or len(trailer) > 240 or not trailer.isprintable():
            raise ValueError("commit_trailer must be a single printable line")
        brief += f"\nApply this configured attribution to your commits: {trailer}\n"
    route_provider = json.loads(row["route"])["provider"]
    if spec["type"] == "code" and route_provider == "agy":
        brief += AGY_FOREGROUND
    if spec["type"] == "code" and route_provider == "claude" and not profile.get("sandbox"):
        brief += CLAUDE_DONTASK_HINT
    for dependency in spec["depends_on"]:
        parent = db.execute("SELECT state FROM project.jobs WHERE id = ?", (dependency,)).fetchone()
        if parent["state"] != "accepted":
            continue
        completed = db.execute("SELECT details FROM project.completions WHERE job = ?", (dependency,)).fetchone()
        artifact = json.loads(completed["details"])["artifact"]
        brief += f"\nAccepted report dependency {dependency}: {artifact['path']} (SHA-256 {artifact['sha256']}).\n"
    if spec["type"] != "code":
        cwd = report_workdir(repo, profile.get("report_anchor", row["id"]))
        probe_note = (
            " You may run read-only probe scripts, tests, or browser checks and save supporting artifacts "
            "in your current artifact directory without modifying the snapshot."
            if profile.get("report_probes") else ""
        )
        brief += (f"\nRead repository files from this detached snapshot: {worktree}\n"
                  f"Write the requested report to report.md in your current artifact directory.{probe_note} "
                  "Do not write to the snapshot. Then return the four-line reply.\n")
    handoff = profile.get("handoff")
    if handoff:
        brief += f"\nClaude handoff mode {handoff['kind']}, session {handoff['session']}.\n"
        if handoff["kind"] == "cloud":
            local_rule = "Keep outputs job-local. Do not publish, merge, or launch additional agents."
            cloud_rule = (f"Publish only to the reserved branch {details['branch']}, starting at {head}. "
                          "Do not publish to main, merge a pull request, or launch additional agents.")
            brief = brief.replace(local_rule, cloud_rule, 1)
        else:
            brief += f"Use this working directory: {cwd}. For code jobs commit locally and do not publish.\n"
    args = adapters.command(json.loads(row["route"]), cwd, directory,
                            brief, spec["type"], profile, common, session=profile.get("session"),
                            source_root=worktree, git_dir=git_dir)
    with (directory / "brief.md").open("x", encoding="utf-8") as file:
        file.write(brief)
    return cwd, args


def reserve_agy_resume(repo, db, attempt):
    """Return an incomplete agy code attempt to 'starting' for its single same-conversation resume.

    The attempt row is reused, so no attempt or escalation limit is consumed.
    """
    row = item(db, attempt)
    if (row["provider"] != "agy" or row["state"] not in ACTIVE or row["worker_pid"] is None
            or row["cancel_requested"] or time.time() >= row["deadline"]):
        return False
    profile = json.loads(row["profile"])
    if profile.get("agy_resume"):
        return False
    with closing(project.open_state(repo)) as project_db:
        if json.loads(project.get_job(project_db, row["job"])["spec"])["type"] != "code":
            return False
    directory = private_directory(repo, attempt)
    collected = adapters.collect("agy", directory)
    if not collected.get("agy_incomplete") or not collected["session_id"]:
        return False
    # Keep the resumed stream's first event on its own line.
    with (directory / "stdout.jsonl").open("ab") as stream:
        stream.write(b"\n")
    profile["agy_resume"] = collected["session_id"]
    with db:
        cursor = db.execute(
            "UPDATE attempts SET profile = ?, state = 'starting', worker_pid = NULL, worker_identity = NULL "
            "WHERE id = ? AND state = 'running' AND cancel_requested = 0",
            (project.json_text(profile), attempt),
        )
    return bool(cursor.rowcount)


def resume_payload(repo, db, row):
    """The worker command for an agy resume. Uncommitted work from the first turn is expected."""
    claimed = db.execute("SELECT details FROM project.job_claims WHERE job_id = ?", (row["job"],)).fetchone()
    worktree, _ = checked_worktree(repo, json.loads(claimed["details"]), clean=False)
    profile = json.loads(row["profile"])
    directory = private_directory(repo, row["id"])
    message = AGY_RESUME_MESSAGE + AGY_FOREGROUND
    args = adapters.command(json.loads(row["route"]), worktree, directory, message, "code", profile,
                            session=profile["agy_resume"])
    with (directory / "resume.md").open("x", encoding="utf-8") as file:
        file.write(message)
    return worktree, args


def record_agy_failure(repo, db, attempt):
    """Save why a finished agy worker left no reply, so it shows before collection."""
    row = item(db, attempt)
    if row["provider"] != "agy":
        return
    reason = adapters.collect("agy", private_directory(repo, attempt)).get("failure_reason")
    if reason:
        profile = json.loads(row["profile"]) | {"failure_reason": reason}
        with db:
            db.execute("UPDATE attempts SET profile = ? WHERE id = ?", (project.json_text(profile), attempt))


def show_failures(repo, jobs):
    repo = Path(repo).resolve()
    with closing(connect()) as db:
        for job in jobs:
            if job["state"] not in ("running", "returned", "failed"):
                continue
            row = latest(db, repo, job["id"])
            if row is None:
                continue
            record = json.loads(row["result"] or row["profile"])
            if record.get("failure_reason"):
                job["failure_reason"] = record["failure_reason"]


def prepare_handoff(repo, db, row):
    path = private_directory(repo, row["id"]) / "brief.md"
    if not path.is_file():
        try:
            payload(repo, db, row)
        except FileExistsError:
            if not path.is_file():
                raise
    if path.is_symlink():
        raise ValueError("Handoff brief must not be a symlink")
    return summary(row) | {"brief_file": str(path)}


def report_workdir(repo, anchor):
    root = private_directory(repo, anchor)
    parent = root / "report-work"
    legacy = root / "artifacts"
    if not parent.exists() and legacy.is_dir() and not legacy.is_symlink():
        return legacy
    for path in (parent, parent / "artifacts"):
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink():
            raise ValueError("Report work directory must not be a symlink")
    return path


def snapshot_report(repo, destination, anchor):
    source = report_workdir(repo, anchor) / "report.md"
    if not source.is_file() or source.is_symlink():
        return
    with source.open("rb") as file:
        content = file.read(2 * 1024 * 1024 + 1)
    if len(content) > 2 * 1024 * 1024:
        return
    directory = destination / "artifacts"
    directory.mkdir(mode=0o700, exist_ok=True)
    target = directory / "report.md"
    if directory.is_symlink() or target.is_symlink():
        raise ValueError("Report snapshot must not be a symlink")
    if source != target:
        with target.open("wb") as file:
            file.write(content)


def log_tail(repo, job, lines, stream):
    with closing(connect()) as db:
        row = latest(db, repo, job)
        if row is None:
            raise ValueError("Job has no attempt")
    path = private_directory(repo, row["id"]) / stream
    if not path.is_file():
        return []
    with path.open("rb") as file:
        end = file.seek(0, os.SEEK_END)
        file.seek(max(0, end - 65_536))
        data = file.read().decode(errors="replace").splitlines()
    return data[-lines:]

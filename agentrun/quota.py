"""Account-wide subscription windows reported by Claude Code."""

import json
import os
import re
import shlex
import sqlite3
import time
from contextlib import closing
from pathlib import Path

WINDOWS = ("five_hour", "seven_day")
SOURCE = "claude_code_statusline"
STREAM_SOURCE = "claude_worker_stream"
MAX_FRAME = 1_048_576


def account_label(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", value):
        raise ValueError("Account label must use letters, digits, underscores or hyphens")
    return value


def claude_settings_json(account, executable):
    """Build the session settings for an installed Agent Runner executable."""
    account = account_label(account)
    command = shlex.join([
        os.path.abspath(executable), "quota", "--account", account, "--capture-claude-statusline",
    ])
    return json.dumps({"statusLine": {"type": "command", "command": command}}, indent=2)


def quota_db():
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    directory = base / "agentrun"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory / "quota.sqlite3"


def connect(path):
    # The file must be private from its first open, even with a permissive umask.
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("""
        CREATE TABLE IF NOT EXISTS claude_windows (
            account TEXT NOT NULL,
            window TEXT NOT NULL,
            used_percentage REAL NOT NULL,
            resets_at INTEGER NOT NULL,
            first_seen_at INTEGER NOT NULL,
            confirmed_at INTEGER,
            PRIMARY KEY (account, window)
        )
    """)
    columns = "PRAGMA table_info(claude_windows)"
    if not any(row["name"] == "confirmed_at" for row in db.execute(columns)):
        with db:
            db.execute("BEGIN IMMEDIATE")
            # Another process may have migrated the table while we waited for the write lock.
            if not any(row["name"] == "confirmed_at" for row in db.execute(columns)):
                db.execute("ALTER TABLE claude_windows ADD COLUMN confirmed_at INTEGER")
    db.execute("""
        CREATE TABLE IF NOT EXISTS provider_quota (
            provider TEXT NOT NULL,
            account TEXT NOT NULL,
            windows TEXT NOT NULL,
            observed_at INTEGER NOT NULL,
            PRIMARY KEY (provider, account)
        )
    """)
    return db


def read_frame(stream):
    raw = stream.read(MAX_FRAME + 1)
    if len(raw) > MAX_FRAME:
        raise ValueError("Claude status line frame exceeds 1 MiB")
    frame = json.loads(raw)
    if not isinstance(frame, dict):
        raise ValueError("Claude status line must supply a JSON object")
    return frame


def _five_hour_order(rate_limits, stored):
    """Compare a frame's five-hour window with the stored one: 1 newer, -1 older, 0 same or unknown.

    Usage only grows until its window resets, so (reset time, usage) puts frames in time order.
    """
    window = rate_limits.get("five_hour")
    if stored is None or not isinstance(window, dict):
        return 0
    used, resets_at = window.get("used_percentage"), window.get("resets_at")
    if type(used) not in (int, float) or type(resets_at) is not int:
        return 0
    seen, known = (resets_at, used), (stored["resets_at"], stored["used_percentage"])
    return (seen > known) - (seen < known)


def capture(frame, account, *, now=None, path=None, live=False):
    """Persist only valid subscription windows. Never retain the full status frame.

    A weekly reading may fall within its window, because a subscription can be reset early.
    It is taken when ``live`` says the frame was just received from Claude, or when the
    frame's five-hour window is newer than the stored one. An idle session replays old
    frames: one whose five-hour window is older cannot change the weekly reading.
    """
    account_label(account)
    now = int(time.time()) if now is None else now
    rate_limits = frame.get("rate_limits")
    if not isinstance(rate_limits, dict):
        return 0

    windows = []
    for name in WINDOWS:
        window = rate_limits.get(name)
        if not isinstance(window, dict):
            continue
        used = window.get("used_percentage")
        resets_at = window.get("resets_at")
        if (
            type(used) not in (int, float)
            or not 0 <= used <= 100
            or type(resets_at) is not int
            or not now < resets_at <= now + 31 * 86400
        ):
            continue
        windows.append({"account": account, "window": name, "used": used, "reset": resets_at, "seen": now})

    if not windows:
        return 0
    with closing(connect(path or quota_db())) as db, db:
        db.execute("BEGIN IMMEDIATE")
        order = _five_hour_order(rate_limits, db.execute(
            "SELECT * FROM claude_windows WHERE account = ? AND window = 'five_hour'", (account,)).fetchone())
        for window in windows:
            window["newer"] = window["window"] == "seven_day" and (live or order > 0)
        if order < 0 and not live:
            windows = [window for window in windows if window["window"] != "seven_day"]
        upsert = """
            INSERT INTO claude_windows (account, window, used_percentage, resets_at, first_seen_at)
            VALUES (:account, :window, :used, :reset, :seen)
            ON CONFLICT(account, window) DO UPDATE SET
                used_percentage = excluded.used_percentage,
                resets_at = excluded.resets_at,
                first_seen_at = excluded.first_seen_at,
                confirmed_at = NULL
            WHERE excluded.resets_at > claude_windows.resets_at
               OR (excluded.resets_at = claude_windows.resets_at
                   AND excluded.used_percentage > claude_windows.used_percentage)
               OR (:newer AND (excluded.resets_at != claude_windows.resets_at
                   OR excluded.used_percentage != claude_windows.used_percentage))
        """
        unchanged = [window for window in windows if not db.execute(upsert, window).rowcount]
        if db.total_changes:
            db.executemany("""
                UPDATE claude_windows SET confirmed_at = :seen
                WHERE account = :account AND window = :window
                  AND used_percentage = :used AND resets_at = :reset
                  AND :seen > max(first_seen_at, coalesce(confirmed_at, first_seen_at))
            """, unchanged)
        return db.total_changes


def stream_event(line, *, now=None):
    """Return validated windows from one worker stream line, or None.

    Only rate_limit_event lines with unifiedWindows are read. The result holds the event
    status and, per window, used_percentage (0 to 100) and resets_at. Nothing else is kept.
    """
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
        return None
    info = event.get("rate_limit_info")
    unified = info.get("unifiedWindows") if isinstance(info, dict) else None
    if not isinstance(unified, dict):
        return None
    now = int(time.time()) if now is None else now
    windows = {}
    for name in WINDOWS:
        window = unified.get(name)
        if not isinstance(window, dict):
            continue
        utilization, resets_at = window.get("utilization"), window.get("resetsAt")
        if (type(utilization) not in (int, float) or not 0 <= utilization <= 1
                or type(resets_at) is not int or not now < resets_at <= now + 31 * 86400):
            continue
        windows[name] = {"used_percentage": round(utilization * 100, 6), "resets_at": resets_at}
    if not windows:
        return None
    status = info.get("status")
    return {"status": status if isinstance(status, str) else None, "windows": windows}


def capture_stream_event(line, account, *, now=None, path=None, source=STREAM_SOURCE):
    """Feed one worker stream line into the Claude store through capture().

    Returns the validated event (see stream_event) or None when nothing valid was found.
    Validation and freshness, including confirmed_at renewal, follow capture().
    """
    if source != STREAM_SOURCE:
        raise ValueError("Unknown quota source")
    now = int(time.time()) if now is None else now
    event = stream_event(line, now=now)
    if event is None:
        return None
    capture({"rate_limits": event["windows"]}, account, now=now, path=path, live=True)
    return event


def status(account, max_age, *, now=None, path=None):
    account_label(account)
    now = int(time.time()) if now is None else now
    if max_age <= 0:
        raise ValueError("Maximum quota age must be positive")
    with closing(connect(path or quota_db())) as db:
        rows = db.execute(
            "SELECT * FROM claude_windows WHERE account = ?", (account,)
        ).fetchall()
    windows = {row["window"]: dict(row) for row in rows}
    result = []
    for name in WINDOWS:
        row = windows.get(name)
        if row is None:
            result.append({"window": name, "status": "unknown"})
            continue
        latest = row["first_seen_at"]
        if row["confirmed_at"] is not None:
            latest = max(latest, row["confirmed_at"])
        age = max(0, now - latest)
        state = "expired" if now >= row["resets_at"] else "stale" if age >= max_age else "observed"
        result.append({
            "window": name,
            "status": state,
            "source": SOURCE,
            "used_percentage": row["used_percentage"],
            "remaining_percentage": 100 - row["used_percentage"],
            "resets_at": row["resets_at"],
            "first_seen_at": row["first_seen_at"],
            "age_seconds": age,
        })
    return {"provider": "claude", "account": account, "windows": result}

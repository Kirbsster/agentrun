"""Read Codex and Antigravity quota through their installed CLIs."""

import datetime
import json
import re
import time
from contextlib import closing

from . import processes, quota


def valid_percentage(value):
    return type(value) in (int, float) and 0 <= value <= 100


def identifier(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value))


def agy_model_windows(windows, model):
    """Select the quota family when the provider's model ID identifies it."""
    if isinstance(model, str) and re.match(r"gemini-\d+(?:\.\d+)?-", model):
        other = "3p-"
    elif isinstance(model, str) and model.startswith("claude-"):
        other = "gemini-"
    else:
        # Aliases and orchestrators do not identify which family will be charged.
        return windows
    return [window for window in windows if not (window.get("pool") or "").startswith(other)]


def codex_windows(response):
    pools = response.get("rateLimitsByLimitId")
    if not isinstance(pools, dict) or not pools:
        snapshot = response.get("rateLimits")
        pools = {}
        if isinstance(snapshot, dict):
            pool_id = snapshot.get("limitId")
            pools[pool_id if identifier(pool_id) else "default"] = snapshot
    result = []
    for pool_id, snapshot in pools.items():
        if not identifier(pool_id) or not isinstance(snapshot, dict):
            continue
        for name in ("primary", "secondary"):
            window = snapshot.get(name)
            if not isinstance(window, dict) or not valid_percentage(window.get("usedPercent")):
                continue
            minutes = window.get("windowDurationMins")
            resets_at = window.get("resetsAt")
            result.append({
                "pool": pool_id, "window": name,
                "used_percentage": window["usedPercent"],
                "remaining_percentage": 100 - window["usedPercent"],
                "window_minutes": minutes if type(minutes) is int and minutes > 0 else None,
                "resets_at": resets_at if type(resets_at) is int and resets_at > 0 else None,
            })
    return result


def agy_windows(response):
    if not isinstance(response, dict):
        raise ValueError("Antigravity quota response must be a JSON object")
    command = response.get("command")
    if response.get("status") != "SUCCESS" or not isinstance(command, dict) or command.get("name") != "usage":
        raise ValueError("Antigravity did not return a successful account quota response")
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        raise ValueError("Antigravity quota response omitted its quota groups")
    result = []
    for group in groups:
        buckets = group.get("buckets") if isinstance(group, dict) else None
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            pool_id = bucket.get("id")
            if not identifier(pool_id):
                continue
            window = bucket.get("window")
            window = window if identifier(window) else "unspecified"
            if bucket.get("disabled") is True:
                result.append({"pool": pool_id, "window": window, "disabled": True})
                continue
            remaining = bucket.get("remaining_fraction")
            if type(remaining) not in (int, float) or not 0 <= remaining <= 1:
                continue
            reset = bucket.get("reset_time")
            resets_at = None
            if isinstance(reset, str):
                try:
                    parsed = datetime.datetime.fromisoformat(reset)
                    if parsed.tzinfo is not None:
                        resets_at = int(parsed.timestamp())
                except (OverflowError, ValueError):
                    pass
            result.append({
                "pool": pool_id, "window": window,
                "remaining_percentage": 100 * remaining,
                "used_percentage": 100 * (1 - remaining),
                "resets_at": resets_at,
            })
    return result


def refresh(provider, account, *, path=None):
    quota.account_label(account)
    if provider == "codex":
        with processes.codex_rpc() as session:
            auth = session.request("account/read", {"refreshToken": False})
            signed_in = auth.get("account")
            if not isinstance(signed_in, dict) or signed_in.get("type") != "chatgpt":
                raise ValueError("Codex quota refresh requires active ChatGPT authentication")
            windows = codex_windows(session.request("account/rateLimits/read"))
    elif provider == "agy":
        windows = agy_windows(processes.command_json(["agy", "usage", "--json"]))
    else:
        raise ValueError("Claude quota arrives through its status-line receiver")
    if not windows:
        raise ValueError(f"{provider} returned no recognized quota windows")
    with closing(quota.connect(path or quota.quota_db())) as db, db:
        db.execute("""
            INSERT INTO provider_quota VALUES (?, ?, ?, ?)
            ON CONFLICT(provider, account) DO UPDATE SET windows = excluded.windows,
                observed_at = excluded.observed_at
            WHERE excluded.observed_at >= provider_quota.observed_at
        """, (provider, account, json.dumps(windows), int(time.time())))


def status(provider, account, max_age, *, now=None, path=None):
    quota.account_label(account)
    if max_age <= 0:
        raise ValueError("Maximum quota age must be positive")
    now = int(time.time()) if now is None else now
    with closing(quota.connect(path or quota.quota_db())) as db:
        row = db.execute(
            "SELECT windows, observed_at FROM provider_quota WHERE provider = ? AND account = ?",
            (provider, account),
        ).fetchone()
    result = {"provider": provider, "account": account, "windows": [], "status": "unknown"}
    if row is None:
        return result
    observed_at = row["observed_at"]
    age = max(0, now - observed_at)
    result["status"] = "stale" if age >= max_age else "observed"
    source = "codex_app_server" if provider == "codex" else "agy_usage"
    for window in json.loads(row["windows"]):
        resets_at = window.get("resets_at")
        state = result["status"]
        if window.get("disabled"):
            state = "disabled"
        elif resets_at is not None and now >= resets_at:
            state = "expired"
        result["windows"].append({
            **window, "status": state, "source": source,
            "observed_at": observed_at, "age_seconds": age,
        })
    return result

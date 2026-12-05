"""Human-owned execution and verification configuration."""

import json
import os
from pathlib import Path

from . import quota

DEFAULT_PROJECT = {
    "project_concurrency": 2,
    "workers": {},
    "verification": {"profiles": {"standard": []}, "mandatory": [], "generated": [], "known_flaky": []},
    "workspace": {"publish_interval_seconds": 300, "public_jobs": {}, "designs": {}},
}
DEFAULT_SHARED = {
    "global_concurrency": 4,
    "account_concurrency": 2,
    "quota_max_age_seconds": 1800,
    "soft_used_percentage": 85,
    "hard_used_percentage": 95,
    "claude_manager_reserve_percentage": 15,
    "reservation_percentage": 0,
}


def read(path, defaults):
    if not path.exists():
        return dict(defaults)
    if path.is_symlink():
        raise ValueError(f"{path.name} must not be a symlink")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return defaults | value


def settings(repo):
    return read(Path(repo) / ".agentrun" / "config.json", DEFAULT_PROJECT)


def shared():
    return read(quota.quota_db().parent / "policy.json", DEFAULT_SHARED)


def count(config, key):
    value = config.get(key)
    if type(value) is not int or value <= 0:
        raise ValueError(f"{key} must be a positive integer")
    return value


def percentage(config, key):
    value = config.get(key)
    if type(value) not in (int, float) or not 0 <= value <= 100:
        raise ValueError(f"{key} must be a percentage from 0 to 100")
    return value


def worker_config(config, provider):
    workers = config.get("workers")
    entry = workers.get(provider) if isinstance(workers, dict) else None
    if not isinstance(entry, dict) or entry.get("subscription_only") is not True:
        raise ValueError(f"Configure {provider} as subscription-only with paid overages disabled before dispatch")
    account = quota.account_label(entry.get("account", "default"))
    return entry, account


def worker_env(provider):
    names = {
        "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
        "TERM", "TMPDIR", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
        "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
    }
    scoped = {"claude": {"CLAUDE_CONFIG_DIR"}, "codex": {"CODEX_HOME"}, "agy": set()}
    env = {key: value for key, value in os.environ.items() if key in names | scoped[provider]}
    return env | {"GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1", "GIT_ASKPASS": "/bin/false"}

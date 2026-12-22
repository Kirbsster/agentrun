"""Human-owned execution and verification configuration."""

import json
import os
from pathlib import Path, PurePosixPath

from . import quota

DEFAULT_MERGE = {"mode": "manual", "method": "merge", "protected_paths": [], "require_clean_main": True}
DEFAULT_AUTO_DISPATCH = {"mode": "off"}
DEFAULT_PROJECT = {
    "project_concurrency": 2,
    "report_probes": False,
    "workers": {},
    "verification": {"profiles": {"standard": []}, "mandatory": [], "generated": [], "known_flaky": []},
    "workspace": {"publish_interval_seconds": 300, "public_jobs": {}, "designs": {}},
    "merge": DEFAULT_MERGE,
    "auto_dispatch": DEFAULT_AUTO_DISPATCH,
}
DEFAULT_SHARED = {
    "global_concurrency": 4,
    "account_concurrency": 2,
    "quota_max_age_seconds": 1800,
    "quota_reset_margin_seconds": 120,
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


DEFAULT_DENY_COMMANDS = ["git push", "gh pr merge"]


def worker_profiles(workers):
    """Apply workers.defaults to each provider profile; a provider's own keys win."""
    if not isinstance(workers, dict):
        return workers
    defaults = workers.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ValueError("workers.defaults must be an object")
    deny = defaults.get("deny_commands", DEFAULT_DENY_COMMANDS)
    if not isinstance(deny, list) or any(not isinstance(item, str) or not item.strip()
                                         or any(c in item for c in "()*\r\n\0") for item in deny):
        raise ValueError("workers.defaults.deny_commands must list plain command prefixes")
    shared = {key: value for key, value in defaults.items() if key != "deny_commands"}
    profiles = {}
    for name, profile in workers.items():
        if name == "defaults":
            continue
        if isinstance(profile, dict):
            profile = shared | profile
            profile.setdefault("deny_commands", deny)
        profiles[name] = profile
    return profiles


def settings(repo):
    return read(Path(repo) / ".agentrun" / "config.json", DEFAULT_PROJECT)


def merge_settings(repo):
    config = settings(repo)["merge"]
    if not isinstance(config, dict):
        raise ValueError("merge must be an object")
    config = DEFAULT_MERGE | config
    if config["mode"] not in ("manual", "auto"):
        raise ValueError("merge.mode must be manual or auto")
    if config["method"] not in ("merge", "squash", "rebase"):
        raise ValueError("merge.method must be merge, squash or rebase")
    if type(config["require_clean_main"]) is not bool:
        raise ValueError("merge.require_clean_main must be a boolean")
    paths = config["protected_paths"]
    if not isinstance(paths, list) or any(
        not isinstance(path, str) or not path.strip() or "\0" in path or "\\" in path
        or PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts
        or not PurePosixPath(path).parts for path in paths
    ):
        raise ValueError("merge.protected_paths must contain repository-relative globs")
    return config


def auto_dispatch_settings(repo):
    config = settings(repo)["auto_dispatch"]
    if not isinstance(config, dict):
        raise ValueError("auto_dispatch must be an object")
    config = DEFAULT_AUTO_DISPATCH | config
    if config["mode"] not in ("off", "on"):
        raise ValueError("auto_dispatch.mode must be off or on")
    return config


def shared():
    return read(quota.quota_db().parent / "policy.json", DEFAULT_SHARED)


def project_defaults():
    """Validate user-level project defaults and return only seedable settings."""
    from . import project, routing

    defaults = shared().get("project_defaults", {})
    if not isinstance(defaults, dict):
        raise ValueError("project_defaults must be an object")
    for key in ("workspace", "workers", "routing"):
        if not isinstance(defaults.get(key, {}), dict):
            raise ValueError(f"project_defaults.{key} must be an object")

    workspace = defaults.get("workspace", {})
    hosts = workspace.get("allowed_hosts", [])
    if not isinstance(hosts, list) or any(not isinstance(host, str) or not host.strip() for host in hosts):
        raise ValueError("project_defaults.workspace.allowed_hosts must be a list of nonempty hostnames")
    ports = workspace.get("port_range", [8765, 8799])
    if (not isinstance(ports, list) or len(ports) != 2
            or any(type(port) is not int for port in ports) or not 1 <= ports[0] <= ports[1] <= 65535):
        raise ValueError("project_defaults.workspace.port_range must be an ascending pair of valid ports")

    workers = defaults.get("workers", {})
    for provider, profile in workers.items():
        path = f"project_defaults.workers.{provider}"
        if provider not in project.PROVIDERS:
            raise ValueError(f"{path} is an unknown worker provider")
        if not isinstance(profile, dict):
            raise ValueError(f"{path} must be an object")
        if "account" in profile:
            try:
                quota.account_label(profile["account"])
            except ValueError as exc:
                raise ValueError(f"{path}.account: {exc}") from exc
        if "subscription_only" in profile and type(profile["subscription_only"]) is not bool:
            raise ValueError(f"{path}.subscription_only must be a boolean")
        if "sandbox" in profile and type(profile["sandbox"]) is not bool:
            raise ValueError(f"{path}.sandbox must be a boolean")
        if "network" in profile and type(profile["network"]) is not bool:
            raise ValueError(f"{path}.network must be a boolean")

    if "report_probes" in defaults and type(defaults["report_probes"]) is not bool:
        raise ValueError("project_defaults.report_probes must be a boolean")

    try:
        routing.ladders(defaults)
    except ValueError as exc:
        raise ValueError(f"project_defaults.{exc}") from exc

    seed = {}
    workspace_seed = {}
    if "allowed_hosts" in workspace:
        workspace_seed["allowed_hosts"] = hosts
    if "port_range" in workspace:
        workspace_seed["port_range"] = ports
    if workspace_seed:
        seed["workspace"] = workspace_seed
    if "report_probes" in defaults:
        seed["report_probes"] = defaults["report_probes"]
    if "workers" in defaults:
        seed["workers"] = workers
    if "ladders" in defaults.get("routing", {}):
        seed["routing"] = {"ladders": defaults["routing"]["ladders"]}
    return seed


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


def quota_reset_margin(config):
    value = config["quota_reset_margin_seconds"]
    if type(value) is not int or value < 0:
        raise ValueError("quota_reset_margin_seconds must be a nonnegative integer")
    return value


def worker_config(config, provider):
    workers = worker_profiles(config.get("workers"))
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

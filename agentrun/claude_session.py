"""Prepare an interactive Claude manager session."""

import json
import os
import stat
from pathlib import Path


def claude_argv(name, manager_text, *, remote_control=True, settings_json=None, claude="claude"):
    """Build Claude's interactive argv with no initial user prompt."""
    if (
        not isinstance(name, str)
        or not name.strip()
        or not name.isprintable()
        or name.lstrip().startswith("-")
        or len(name) > 128
    ):
        raise ValueError("Session name must be printable, 1–128 characters, and not start with a dash")

    argv = [claude, "--name", name]
    if remote_control:
        argv.extend(["--remote-control", name])
    argv.extend(["--append-system-prompt", manager_text])
    if settings_json is not None:
        argv.extend(["--settings", settings_json])
    return argv


def _settings_object(pairs):
    settings = dict(pairs)
    if len(settings) != len(pairs):
        raise ValueError("Duplicate settings key")
    return settings


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def _statusline_defined(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True

    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return True
        settings = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_settings_object,
            parse_constant=_invalid_constant,
        )
    except (OSError, ValueError, RecursionError):
        return True
    return not isinstance(settings, dict) or "statusLine" in settings


def needs_statusline(repo, *, home=None):
    """Return whether the user and project settings leave the status line free."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    try:
        user_dir = (
            Path(config_dir).expanduser() if config_dir
            else (Path.home() if home is None else Path(home)) / ".claude"
        )
    except RuntimeError:
        return False
    project_dir = Path(repo) / ".claude"
    return not any(_statusline_defined(path) for path in (
        user_dir / "settings.json",
        project_dir / "settings.json",
        project_dir / "settings.local.json",
    ))

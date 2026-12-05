"""Installed worker CLI contracts. Briefs and replies are treated as data."""

import json
import re
import subprocess
from pathlib import Path

from . import policy, processes

REPLY_FIELDS = ("COMMITS|PR", "STATUS", "TESTS", "UNSURE")
SUITE = re.compile(r"([A-Za-z0-9_.-]+):?\s+(\d+) passed(?:\s+(\d+) failed)?(?:\s+(\d+) skipped)?")
TOKEN_FIELDS = {
    "input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens",
    "reasoning_output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens",
    "cache_creation_input_tokens", "cache_read_input_tokens",
}


def session_identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", value) is not None


def auth(provider, cwd):
    if provider == "agy":
        return  # The CLI has no equivalent login-status command.
    argv = ["codex", "login", "status"] if provider == "codex" else ["claude", "auth", "status", "--json"]
    result = processes.run(argv, cwd=cwd, timeout=10, env=policy.worker_env(provider), inherit=False)
    if result.returncode:
        raise ValueError(f"{provider} subscription login is unavailable")
    if provider == "codex":
        if b"logged in using chatgpt" not in (result.stdout + result.stderr).lower():
            raise ValueError("Codex dispatch requires ChatGPT authentication")
    else:
        data = json.loads(result.stdout)
        if not isinstance(data, dict) or data.get("loggedIn") is not True or data.get("authMethod") != "claude.ai":
            raise ValueError("Claude dispatch requires a claude.ai subscription login")


def preflight(provider, cwd):
    if provider != "codex":
        return
    outcome = processes.run(["codex", "sandbox", "linux", "--", "/bin/true"], cwd=cwd, timeout=10,
                            env=policy.worker_env(provider), inherit=False)
    if outcome.returncode:
        raise ValueError("Codex could not start its Linux sandbox on this host")


def version(provider, cwd):
    try:
        result = processes.run([provider, "--version"], cwd=cwd, timeout=5,
                               env=policy.worker_env(provider), inherit=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(rb"\b\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.]+)?\b", result.stdout)
    return match.group().decode() if result.returncode == 0 and match else None


def command(route, worktree, directory, content, worker_kind, profile, common=None, *, session=None, source_root=None):
    if session is not None and not session_identifier(session):
        raise ValueError("Invalid provider session identifier")
    provider, model, effort = (route[key] for key in ("provider", "model", "effort"))
    report = worker_kind != "code"
    if provider == "codex":
        args = [
            "codex", "-a", "never", "exec", "--ignore-user-config", "-C", str(worktree), "-s",
            "workspace-write", "-m", model, "-c",
            f'model_reasoning_effort="{effort}"', "--json", "-o", str(directory / "reply.txt"),
        ]
        if profile.get("allow_git_metadata") is True and not report:
            args.extend(("--add-dir", str(common)))
        if report:
            args.append("--skip-git-repo-check")
        if session is not None:
            args.extend(("resume", session))
        return [*args, content]
    if provider == "agy":
        settings = []
        if report:
            permissions = {"deny": ["command(*)", "mcp(*)", "read_url(*)", "execute_url(*)"]}
            if source_root is not None and Path(source_root).resolve() != Path(worktree).resolve():
                snapshot = str(Path(source_root).resolve())
                if any(character in snapshot for character in "()\r\n"):
                    raise ValueError("Report snapshot path is not representable in Antigravity permission rules")
                permissions["allow"] = [f"read_file({snapshot})"]
                permissions["deny"].extend((f"write_file({snapshot})", f"read_file({snapshot}/.git)"))
            settings = ["--settings", json.dumps({"permissions": permissions})]
        return [
            "agy", "--sandbox", "--mode", "accept-edits",
            "--disable-slash-commands", "--model", model, "--effort", effort,
            "--output-format", "stream-json", *settings,
            *(["--conversation", session] if session is not None else []), "-p", content,
        ]
    if provider == "claude":
        args = [
            "claude", "--strict-mcp-config", "--setting-sources", "", "--permission-mode", "dontAsk", "--model", model,
            "--effort", effort, "--output-format", "stream-json", "--verbose",
        ]
        if report:
            permissions = {"allow": ["Edit(./report.md)"], "blockReadsOutsideWorkingDirectories": True}
            if source_root is not None and Path(source_root).resolve() != Path(worktree).resolve():
                snapshot = str(Path(source_root).resolve())
                # Claude's permission rules use gitignore patterns and a double leading slash
                # for absolute paths. An additional working directory permits source reads.
                literal = re.sub(r"([\\*?\[\]])", r"\\\1", snapshot)
                permissions["deny"] = [f"Edit(/{literal}/**)", f"Read(/{literal}/.git)"]
                args.extend(("--add-dir", snapshot))
            report_settings = json.dumps({"permissions": permissions})
            args.extend(("--tools", "Read,Glob,Grep,Write", "--settings", report_settings))
        else:
            allows = profile.get("allowed_tools", [])
            if not isinstance(allows, list) or any(not isinstance(item, str) or not item for item in allows):
                raise ValueError("Claude allowed_tools must be a list of permission rules")
            args.extend(("--tools", "Read,Glob,Grep,Edit,Write,Bash"))
            settings = {}
            if allows:
                settings["permissions"] = {"allow": allows}
            if "commit_trailer" in profile:
                trailer = profile["commit_trailer"]
                if not isinstance(trailer, str) or len(trailer) > 240 or (trailer and not trailer.isprintable()):
                    raise ValueError("commit_trailer must be empty or a single printable line")
                settings["attribution"] = {"commit": trailer}
            if settings:
                args.extend(("--settings", json.dumps(settings)))
        if session is not None:
            args.extend(("--resume", session))
        return [*args, "-p", content]
    raise ValueError("Unknown worker provider")


def reply_fields(content):
    lines = content.strip().splitlines() if isinstance(content, str) else []
    if len(lines) != len(REPLY_FIELDS):
        raise ValueError("Worker reply must contain four contract lines")
    out = {}
    for key, line in zip(REPLY_FIELDS, lines):
        actual, delim, value = line.partition(":")
        if actual != key or not delim or not value.strip() or len(value) > 2000:
            raise ValueError(f"Invalid worker reply field {key}")
        out[key] = value.strip()
    return out


def test_counts(content):
    if re.fullmatch(r"none(?:\s+\([^()\r\n]+\))?", content, re.IGNORECASE):
        return {}
    counts = {}
    for suite in content.split(";"):
        match = SUITE.fullmatch(suite.strip())
        if not match:
            raise ValueError("TESTS must use 'suite N passed [M failed] [K skipped]' or 'none'")
        name, passed, failed, skipped = match.groups()
        if name in counts:
            raise ValueError("TESTS repeats a suite name")
        counts[name] = {"passed": int(passed), "failed": int(failed or 0), "skipped": int(skipped or 0)}
    return counts


def collect(provider, directory):
    result = {"session_id": None, "model": None, "usage": None, "provider_error": None}
    content = None
    directory = Path(directory)
    output = directory / "stdout.jsonl"
    if output.is_file():
        with output.open(encoding="utf-8", errors="replace") as log:
            for line in log:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                name = event.get("type") or event.get("event")
                if provider == "codex":
                    if name == "thread.started":
                        result["session_id"] = event.get("thread_id")
                    if name == "turn.completed":
                        result["usage"] = tokens(event.get("usage"))
                    if name in ("turn.failed", "error"):
                        result["provider_error"] = classify(event.get("error") or event.get("message"))
                elif provider == "agy" and name in ("init", "result"):
                    data = event.get(name)
                    data = data if isinstance(data, dict) else event
                    result["session_id"] = data.get("conversation_id") or result["session_id"]
                    result["model"] = data.get("model") or result["model"]
                    if name == "result":
                        content = data.get("response")
                        result["usage"] = tokens(data.get("usage"))
                        if data.get("status") != "SUCCESS":
                            result["provider_error"] = classify(data.get("error"))
                elif provider == "claude":
                    if name == "system" and event.get("subtype") == "init":
                        result["model"] = event.get("model")
                        result["session_id"] = event.get("session_id")
                    if name == "result":
                        result["session_id"] = event.get("session_id") or result["session_id"]
                        content = event.get("result")
                        result["usage"] = tokens(event.get("usage"))
                        denials = event.get("permission_denials")
                        denied_tools = {item.get("tool_name") for item in denials
                                        if isinstance(item, dict) and session_identifier(item.get("tool_name"))} if isinstance(denials, list) else set()
                        if denied_tools:
                            result["permission_denials"] = sorted(denied_tools)
                        if event.get("is_error") is True:
                            result["provider_error"] = classify(event.get("errors") or content)
    if provider == "codex" and (directory / "reply.txt").is_file():
        with (directory / "reply.txt").open(encoding="utf-8", errors="replace") as reply:
            content = reply.read(8193)
    try:
        result["reply"] = reply_fields(content)
        result["test_counts"] = test_counts(result["reply"]["TESTS"])
        if result.get("permission_denials") and result["reply"]["STATUS"].casefold().startswith("blocked"):
            result["provider_error"] = "permission_or_auth"
    except ValueError as error:
        result["reply"] = None
        result["reply_error"] = str(error)
    for key in ("session_id", "model"):
        if not session_identifier(result[key]):
            result[key] = None
    return result


def tokens(value):
    if not isinstance(value, dict):
        return None
    fields = {key: count for key, count in value.items()
              if key in TOKEN_FIELDS and type(count) is int and count >= 0}
    return fields or None


def classify(value):
    text = str(value).lower()
    if re.search(r"rate.limit|quota|too many requests", text):
        return "rate_limited"
    if re.search(r"permission|sandbox|denied|authentication|bwrap", text):
        return "permission_or_auth"
    return "provider_error"

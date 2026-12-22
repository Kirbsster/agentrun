"""Installed worker CLI contracts. Briefs and replies are treated as data."""

import json
import re
import shutil
import subprocess
from pathlib import Path

from . import policy, processes

REPLY_FIELDS = ("COMMITS|PR", "STATUS", "TESTS", "UNSURE")
REPLY_FIELD_MAP = {field.casefold(): field for field in REPLY_FIELDS}
SUITE = re.compile(
    r"([A-Za-z0-9_.-]+):?\s+(\d+)\s+passed"
    r"(?:[,\s]+(\d+)\s+failed)?"
    r"(?:[,\s]+(\d+)\s+skipped)?"
    r"(?:\s+\([^()\r\n]+\))?",
    re.IGNORECASE,
)
MULTILINE_CONTINUATION = re.compile(r"^(?:\s{2,}|\t|\s*[-*+]\s+|\s*\d+[.)]\s+)(.+)$")
TOKEN_FIELDS = {
    "input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens",
    "reasoning_output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens",
    "cache_creation_input_tokens", "cache_read_input_tokens",
}


DEFAULT_DENY = ("git push", "gh pr merge")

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


def preflight(provider, cwd, profile=None):
    if provider == "claude":
        if isinstance(profile, dict) and profile.get("sandbox") is True:
            missing = [tool for tool in ("bwrap", "socat") if shutil.which(tool) is None]
            if missing:
                raise ValueError(
                    f"Claude sandbox requires {', '.join(missing)} on PATH (e.g. apt install bubblewrap socat)"
                )
        return
    if provider != "codex":
        return
    env = policy.worker_env(provider)
    outcome = processes.run(["codex", "sandbox", "--", "/bin/true"], cwd=cwd, timeout=10,
                            env=env, inherit=False)
    if outcome.returncode:
        help_result = processes.run(["codex", "sandbox", "--help"], cwd=cwd, timeout=10,
                                    env=env, inherit=False)
        if re.search(rb"^\s+linux\s{2,}", help_result.stdout, re.MULTILINE):
            outcome = processes.run(["codex", "sandbox", "linux", "--", "/bin/true"], cwd=cwd,
                                    timeout=10, env=env, inherit=False)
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


CODEX_WORKTREE_GIT_PROFILE = "agentrun_worktree_git"
CODEX_REPORT_PROFILE = "agentrun_report"


def _toml_string(value):
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("TOML string value cannot contain NUL bytes")
    special = {"\\": "\\\\", '"': '\\"', "\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}
    escaped = []
    for char in value:
        if char in special:
            escaped.append(special[char])
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            escaped.append(f"\\u{ord(char):04x}")
        else:
            escaped.append(char)
    return f'"{"".join(escaped)}"'


def codex_git_metadata_dirs(worktree, *, git_dir=None, common=None):
    resolved = []
    for provided, flag in ((git_dir, "--git-dir"), (common, "--git-common-dir")):
        if provided is None:
            completed = processes.run(
                ["git", "rev-parse", "--path-format=absolute", flag],
                cwd=worktree, timeout=10,
            )
            if completed.returncode:
                raise ValueError(f"Could not resolve worktree {flag} for Codex permissions")
            path = completed.stdout.decode().strip()
        else:
            path = str(provided)
        if not path or "\0" in path or not Path(path).is_absolute():
            raise ValueError(f"Codex Git metadata path must be an absolute path: {flag}")
        if path not in resolved:
            resolved.append(path)
    return tuple(resolved)


def codex_worktree_permission_overrides(worktree, *, git_dir=None, common=None, network=False):
    paths = codex_git_metadata_dirs(worktree, git_dir=git_dir, common=common)
    rules = ", ".join(f'{_toml_string(path)} = "write"' for path in paths)
    profile = CODEX_WORKTREE_GIT_PROFILE
    return [
        "-c", f"default_permissions={_toml_string(profile)}",
        "-c", f"permissions.{profile}.extends={_toml_string(':workspace')}",
        "-c", f"permissions.{profile}.filesystem={{{rules}}}",
        *(["-c", f"permissions.{profile}.network.enabled=true"] if network else []),
    ]


def codex_report_permission_overrides(source_root=None, *, network=False):
    profile = CODEX_REPORT_PROFILE
    args = [
        "-c", f"default_permissions={_toml_string(profile)}",
        "-c", f"permissions.{profile}.extends={_toml_string(':workspace')}",
    ]
    if source_root is not None:
        snapshot = str(Path(source_root).resolve())
        args.extend(["-c", f'permissions.{profile}.filesystem={{{_toml_string(snapshot)} = "read"}}'])
    if network:
        args.extend(["-c", f"permissions.{profile}.network.enabled=true"])
    return args


def command(route, worktree, directory, content, worker_kind, profile, common=None, *, session=None, source_root=None, git_dir=None):
    if session is not None and not session_identifier(session):
        raise ValueError("Invalid provider session identifier")
    provider, model, effort = (route[key] for key in ("provider", "model", "effort"))
    report = worker_kind != "code"
    report_probes = profile.get("report_probes", False)
    if type(report_probes) is not bool:
        raise ValueError("report_probes must be a boolean")
    if provider == "codex":
        network = profile.get("network", False)
        if type(network) is not bool:
            raise ValueError("workers.codex.network must be a boolean")
        allow_git = profile.get("allow_git_metadata") is True and not report
        if report and report_probes:
            sandbox_args = codex_report_permission_overrides(source_root, network=network)
        elif allow_git:
            sandbox_args = codex_worktree_permission_overrides(
                worktree, git_dir=git_dir, common=common, network=network,
            )
        else:
            sandbox_args = ["-s", "workspace-write"]
            if network and not report:
                sandbox_args.extend(("-c", "sandbox_workspace_write.network_access=true"))
        args = [
            "codex", "-a", "never", "exec", "--ignore-user-config", "-C", str(worktree),
            *sandbox_args, "-m", model, "-c",
            f'model_reasoning_effort="{effort}"', "--json", "-o", str(directory / "reply.txt"),
        ]
        if report:
            args.append("--skip-git-repo-check")
        if session is not None:
            args.extend(("resume", session))
        return [*args, content]
    if provider == "agy":
        settings = []
        skip_permissions = not report
        if report:
            deny = ["mcp(*)", "read_url(*)", "execute_url(*)"]
            if not report_probes:
                deny.insert(0, "command(*)")
            else:
                skip_permissions = True
            permissions = {"deny": deny}
            if source_root is not None and Path(source_root).resolve() != Path(worktree).resolve():
                snapshot = str(Path(source_root).resolve())
                if any(character in snapshot for character in "()\r\n"):
                    raise ValueError("Report snapshot path is not representable in Antigravity permission rules")
                permissions["allow"] = [f"read_file({snapshot})"]
                permissions["deny"].extend((f"write_file({snapshot})", f"read_file({snapshot}/.git)"))
            settings = ["--settings", json.dumps({"permissions": permissions})]
        else:
            allows = profile.get("allowed_tools", [])
            if not isinstance(allows, list) or any(
                not isinstance(rule, str) or not re.fullmatch(r"command\([^\r\n\x00]+\)", rule)
                for rule in allows
            ):
                raise ValueError("Antigravity allowed_tools must be a list of command(...) rules")
            permissions = {"deny": [f"command({item}*)" for item in profile.get("deny_commands", [])]}
            if allows:
                permissions["allow"] = allows
            if permissions["deny"] or allows:
                settings = ["--settings", json.dumps({"permissions": {k: v for k, v in permissions.items() if v}})]
        return [
            "agy", "--sandbox", "--mode", "accept-edits",
            "--disable-slash-commands", "--model", model, "--effort", effort,
            "--output-format", "stream-json", *settings,
            *(["--dangerously-skip-permissions"] if skip_permissions else []),
            *(["--conversation", session] if session is not None else []), "-p", content,
        ]
    if provider == "claude":
        sandbox = profile.get("sandbox", False)
        if type(sandbox) is not bool:
            raise ValueError("workers.claude.sandbox must be a boolean")
        args = [
            "claude", "--strict-mcp-config", "--setting-sources", "", "--permission-mode", "dontAsk", "--model", model,
            "--effort", effort, "--output-format", "stream-json", "--verbose",
        ]
        if report:
            if report_probes and sandbox:
                permissions = {
                    "allow": ["Read", "Glob", "Grep", "Edit(./**)", "Write(./**)"],
                    "deny": ["Bash(git push*)", "Bash(gh pr merge*)"],
                    "blockReadsOutsideWorkingDirectories": True,
                }
                sandbox_settings = {
                    "enabled": True,
                    "autoAllowBashIfSandboxed": True,
                    "allowUnsandboxedCommands": False,
                    "failIfUnavailable": True,
                    "network": {"allowLocalBinding": True, "allowAllUnixSockets": True},
                }
                if source_root is not None and Path(source_root).resolve() != Path(worktree).resolve():
                    snapshot = str(Path(source_root).resolve())
                    literal = re.sub(r"([\\*?\[\]])", r"\\\1", snapshot)
                    permissions["deny"].extend((
                        f"Edit(/{literal}/**)", f"Write(/{literal}/**)", f"Read(/{literal}/.git)",
                    ))
                    sandbox_settings["filesystem"] = {"denyWrite": [snapshot]}
                    args.extend(("--add-dir", snapshot))
                report_settings = json.dumps({"sandbox": sandbox_settings, "permissions": permissions})
                args.extend(("--tools", "Read,Glob,Grep,Edit,Write,Bash", "--settings", report_settings))
            else:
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
            args.extend(("--tools", "Read,Glob,Grep,Edit,Write,NotebookEdit,Bash"))
            settings = {}
            if sandbox:
                git_paths = list(codex_git_metadata_dirs(worktree, git_dir=git_dir, common=common))
                settings["sandbox"] = {
                    "enabled": True,
                    "autoAllowBashIfSandboxed": True,
                    "allowUnsandboxedCommands": False,
                    "failIfUnavailable": True,
                    "filesystem": {"allowWrite": git_paths},
                    "network": {"allowLocalBinding": True, "allowAllUnixSockets": True},
                }
                base_allow = ["Read", "Glob", "Grep", "Edit(./**)", "Write(./**)", "NotebookEdit"]
                settings["permissions"] = {
                    "allow": list(dict.fromkeys([*base_allow, *allows])),
                    "deny": [f"Bash({item}*)" for item in profile.get("deny_commands", DEFAULT_DENY)],
                }
            else:
                settings["permissions"] = {"deny": [f"Bash({item}*)" for item in profile.get("deny_commands", DEFAULT_DENY)]}
                if allows:
                    settings["permissions"]["allow"] = allows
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


def _parse_reply_line(line):
    text = line.strip()
    if not text:
        return None
    text = re.sub(r"^[-*+]\s+", "", text)
    raw_key, delim, value = text.partition(":")
    if not delim:
        return None
    key = raw_key.strip()
    openers = []
    while True:
        for marker in ("**", "__", "`"):
            if key.startswith(marker) and key.endswith(marker) and len(key) > 2 * len(marker):
                key = key[len(marker):-len(marker)].strip()
                break
            if key.startswith(marker):
                openers.append(marker)
                key = key[len(marker):].strip()
                break
        else:
            break
    canonical = REPLY_FIELD_MAP.get(key.casefold())
    if canonical is None:
        return None
    for marker in reversed(openers):
        if value.startswith(marker):
            value = value[len(marker):]
        elif value.rstrip().endswith(marker):
            value = value.rstrip()[:-len(marker)]
    return canonical, value.strip()


def reply_fields(content):
    lines = content.splitlines() if isinstance(content, str) else []
    found = {}
    multiline_key = None
    for line in lines:
        parsed = _parse_reply_line(line)
        if parsed is not None:
            key, value = parsed
            found[key] = value
            multiline_key = key if key == "UNSURE" else None
            continue
        if multiline_key is not None:
            if not line.strip():
                multiline_key = None
                continue
            continuation = MULTILINE_CONTINUATION.match(line)
            if continuation:
                item = continuation.group(1).strip()
                if item:
                    found[multiline_key] = f"{found[multiline_key]}; {item}" if found[multiline_key] else item
                continue
            multiline_key = None
    missing = [key for key in REPLY_FIELDS if key not in found]
    if missing:
        raise ValueError(f"Worker reply must contain four contract lines; missing {', '.join(missing)}")
    out = {}
    for key in REPLY_FIELDS:
        value = found[key]
        if not value or len(value) > 2000:
            raise ValueError(f"Invalid worker reply field {key}")
        out[key] = value
    return out


def test_counts(content):
    if re.fullmatch(r"none(?:\s+\([^()\r\n]+\))?", content, re.IGNORECASE):
        return {}
    counts = {}
    for suite in content.split(";"):
        clause = suite.strip()
        if not clause:
            continue
        match = SUITE.fullmatch(clause)
        if not match:
            if not counts and re.fullmatch(r"none(?:\s+\([^()\r\n]+\))?", clause, re.IGNORECASE):
                raise ValueError("TESTS must use 'suite N passed [M failed] [K skipped]' or 'none'")
            continue
        name, passed, failed, skipped = match.groups()
        if name in counts:
            raise ValueError("TESTS repeats a suite name")
        counts[name] = {"passed": int(passed), "failed": int(failed or 0), "skipped": int(skipped or 0)}
    if not counts:
        raise ValueError("TESTS must use 'suite N passed [M failed] [K skipped]' or 'none'")
    return counts


AGY_NO_REPLY = "agy exited without reply"
# agy's stream format for background commands is not documented, so match both
# step states and the wording of tool output or the final response.
AGY_UNFINISHED_STATES = {"ACTIVE", "RUNNING", "PENDING", "IN_PROGRESS", "BACKGROUND"}
AGY_BACKGROUND = re.compile(
    r"(?:running|runs|moved|sent|started|continu\w+) (?:it )?(?:in|to|into) (?:the )?background"
    r"|background (?:command|task|process)", re.I)


def has_reply(content):
    try:
        reply_fields(content)
    except ValueError:
        return False
    return True


def agy_track_command(step, commands):
    """Record the latest state of each run_command step; return True if it reports backgrounding."""
    if step.get("tool_name") != "run_command":
        return False
    tool = step.get("tool_info")
    tool = tool if isinstance(tool, dict) else {}
    parameters = tool.get("parameters")
    key = next((step[name] for name in ("step_index", "step_id", "id") if name in step), None)
    if key is None and isinstance(parameters, dict):
        key = parameters.get("CommandLine")
    state = str(step.get("state", "")).upper()
    if key is not None:
        commands[str(key)] = state
    output = json.dumps({name: value for name, value in tool.items() if name != "parameters"})
    return state == "BACKGROUND" or AGY_BACKGROUND.search(output) is not None


def collect(provider, directory):
    result = {"session_id": None, "model": None, "usage": None, "provider_error": None}
    content = None
    agy_denied_commands = {}
    agy_commands = {}
    agy_backgrounded = agy_errored = False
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
                elif provider == "agy" and name in ("init", "result", "step_update"):
                    data = event.get(name)
                    data = data if isinstance(data, dict) else event
                    if name == "step_update":
                        command_line = agy_denied_command(data)
                        if command_line is not None:
                            agy_denied_commands.setdefault(command_line, None)
                        agy_backgrounded |= agy_track_command(data, agy_commands)
                        continue
                    result["session_id"] = data.get("conversation_id") or result["session_id"]
                    result["model"] = data.get("model") or result["model"]
                    if name == "result":
                        # A resumed conversation appends a second result; never lose an earlier valid reply.
                        if has_reply(data.get("response")) or not has_reply(content):
                            content = data.get("response")
                        agy_errored = data.get("status") != "SUCCESS"
                        result["usage"] = tokens(data.get("usage"))
                        denials = data.get("denied_actions")
                        if isinstance(denials, list):
                            denied_tools = set()
                            for denial in denials:
                                if isinstance(denial, dict):
                                    label = denial.get("display_name") or denial.get("action")
                                    if session_identifier(label):
                                        denied_tools.add(label)
                            if denied_tools:
                                result["permission_denials"] = sorted(denied_tools)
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
    except ValueError as error:
        result["reply"] = None
        result["reply_error"] = str(error)
    else:
        try:
            result["test_counts"] = test_counts(result["reply"]["TESTS"])
        except ValueError as error:
            result["test_counts"] = None
            result["test_counts_error"] = str(error)
        if result.get("permission_denials") and result["reply"]["STATUS"].casefold().startswith("blocked"):
            result["provider_error"] = "permission_or_auth"
    if agy_denied_commands:
        result["denied_commands"] = list(agy_denied_commands)
    if provider == "agy" and (result.get("permission_denials") or agy_denied_commands):
        reply = result["reply"]
        incomplete = reply is None or reply["STATUS"].casefold().startswith(("blocked", "incomplete", "failed"))
        failure = result["provider_error"]
        if failure == "provider_error" or (failure is None and incomplete):
            result["provider_error"] = "permission_or_auth"
    if provider == "agy" and not agy_errored:
        unfinished = any(state in AGY_UNFINISHED_STATES for state in agy_commands.values())
        if result["reply"] is None:
            backgrounded = (agy_backgrounded or unfinished
                            or isinstance(content, str) and AGY_BACKGROUND.search(content) is not None)
            result["failure_reason"] = AGY_NO_REPLY + ("; backgrounded command" if backgrounded else "")
        if result["reply"] is None or unfinished:
            result["agy_incomplete"] = True
    for key in ("session_id", "model"):
        if not session_identifier(result[key]):
            result[key] = None
    return result


def agy_denied_command(step):
    if step.get("state") != "ERROR" or step.get("tool_name") != "run_command":
        return None
    tool = step.get("tool_info")
    if not isinstance(tool, dict):
        return None
    error, parameters = tool.get("error"), tool.get("parameters")
    if not isinstance(error, dict) or not isinstance(parameters, dict):
        return None
    message = error.get("message")
    if not isinstance(message, str) or not re.search(r"permission (?:check failed|denied)|denied permission", message, re.I):
        return None
    line = parameters.get("CommandLine")
    return line if isinstance(line, str) and 0 < len(line) <= 8000 and "\0" not in line else None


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

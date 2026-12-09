"""Unit and opt-in live tests for Codex linked-worktree sandbox permissions."""

import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from agentrun import adapters, attempts, project

ROUTE = {"provider": "codex", "model": "gpt-6.2-sol", "effort": "low"}


def _git(cwd, *args):
    return subprocess.check_output(
        ["git", *args],
        cwd=cwd,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
        text=True,
    ).strip()


def _create_linked_worktree(root, *, repo_name="repo", worktree_name="worktree", branch="codex/test-job"):
    repo = root / repo_name
    worktree = root / worktree_name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Codex Sandbox Test")
    _git(repo, "config", "user.email", "codex-sandbox@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README.txt")
    _git(repo, "commit", "-qm", "initial")
    _git(repo, "worktree", "add", "-q", "-b", branch, str(worktree), "main")
    git_dir = _git(worktree, "rev-parse", "--path-format=absolute", "--git-dir")
    common_dir = _git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return repo, worktree, git_dir, common_dir


def _config_overrides(command):
    overrides = []
    index = 0
    while index < len(command):
        if command[index] in ("-c", "--config"):
            overrides.append(command[index + 1])
            index += 2
        else:
            index += 1
    return overrides


def _parse_override_map(command):
    parsed = {}
    for entry in _config_overrides(command):
        key, sep, raw_value = entry.partition("=")
        if not sep:
            raise AssertionError(f"Malformed -c override: {entry!r}")
        parsed[key] = tomllib.loads(f"value = {raw_value}")["value"]
    return parsed


def _permission_override_argv(command):
    args = []
    index = 0
    while index < len(command):
        if command[index] in ("-c", "--config"):
            entry = command[index + 1]
            if entry.startswith(("default_permissions=", "permissions.")):
                args.extend(("-c", entry))
            index += 2
        else:
            index += 1
    return args


class CodexSandboxCommandTests(unittest.TestCase):
    def test_network_opt_in_preserves_sandbox_arguments(self):
        worktree = Path("/worktree")
        git_dir = "/repo/.git/worktrees/worktree"
        common = "/repo/.git"
        for allow_git, network_key in (
            (False, "sandbox_workspace_write.network_access"),
            (True, f"permissions.{adapters.CODEX_WORKTREE_GIT_PROFILE}.network.enabled"),
        ):
            for kind in ("code", "review"):
                with self.subTest(allow_git=allow_git, kind=kind):
                    profile = {"allow_git_metadata": allow_git}

                    def command(settings):
                        return adapters.command(
                            ROUTE, worktree, worktree, "prompt", kind,
                            profile | settings, common, git_dir=git_dir,
                        )

                    baseline = command({})
                    self.assertEqual(command({"network": False}), baseline)
                    enabled = command({"network": True})
                    if kind == "code":
                        self.assertIs(_parse_override_map(enabled)[network_key], True)
                        index = enabled.index(f"{network_key}=true")
                        self.assertEqual(enabled[index - 1], "-c")
                        self.assertEqual(enabled[:index - 1] + enabled[index + 1:], baseline)
                        if allow_git:
                            self.assert_worktree_git_profile(enabled, (git_dir, common))
                    else:
                        self.assertEqual(enabled, baseline)

    def test_network_must_be_boolean(self):
        for value in (None, 0, 1, "true", [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, r"workers\.codex\.network"):
                adapters.command(ROUTE, Path("/worktree"), Path("/logs"), "prompt", "code", {"network": value})

    def assert_worktree_git_profile(self, command, expected_paths, *, session=None):
        self.assertEqual(command[:5], ["codex", "-a", "never", "exec", "--ignore-user-config"])
        self.assertNotIn("-s", command)
        self.assertNotIn("--sandbox", command)
        self.assertNotIn("--add-dir", command)
        self.assertNotIn("--skip-git-repo-check", command)

        overrides = _parse_override_map(command)
        profile_name = adapters.CODEX_WORKTREE_GIT_PROFILE
        self.assertEqual(overrides["default_permissions"], profile_name)
        self.assertEqual(overrides[f"permissions.{profile_name}.extends"], ":workspace")
        self.assertEqual(
            overrides[f"permissions.{profile_name}.filesystem"],
            {path: "write" for path in expected_paths},
        )
        self.assertEqual(overrides["model_reasoning_effort"], ROUTE["effort"])

        if session is not None:
            resume_index = command.index("resume")
            self.assertEqual(command[resume_index:], ["resume", session, command[-1]])
            for index, token in enumerate(command):
                if token == "-c":
                    self.assertLess(index, resume_index)
        else:
            self.assertNotIn("resume", command)

    def test_code_job_with_allow_git_metadata_dispatch_and_resume(self):
        with tempfile.TemporaryDirectory(prefix="agentrun-codex-wt-") as temp:
            root = Path(temp)
            _, worktree, git_dir, common_dir = _create_linked_worktree(root)
            self.assertNotEqual(git_dir, common_dir)
            log_dir = root / "logs"
            log_dir.mkdir()

            for session in (None, "thread-123"):
                for explicit in (False, True):
                    with self.subTest(session=session, explicit=explicit):
                        kwargs = {"session": session}
                        if explicit:
                            command = adapters.command(
                                ROUTE, worktree, log_dir, "implement change", "code",
                                {"allow_git_metadata": True}, common_dir, git_dir=git_dir, **kwargs,
                            )
                        else:
                            command = adapters.command(
                                ROUTE, worktree, log_dir, "implement change", "code",
                                {"allow_git_metadata": True}, **kwargs,
                            )
                        self.assert_worktree_git_profile(command, (git_dir, common_dir), session=session)

    def test_attempts_payload_resolves_both_worktree_git_dirs_for_dispatch_and_resume(self):
        with tempfile.TemporaryDirectory(prefix="agentrun-codex-payload-") as temp:
            root = Path(temp)
            repo, worktree, git_dir, common_dir = _create_linked_worktree(root, branch="codex/H1")
            self.assertNotEqual(git_dir, common_dir)
            project.init(repo, "Test")
            head = _git(worktree, "rev-parse", "HEAD")
            spec = {
                "id": "H1", "title": "Codex commit", "type": "code", "goal": "Commit in worktree",
                "milestone": "M1", "scope": "adapters", "may_touch": ["README.txt"],
                "leave_alone": [], "depends_on": [], "acceptance": ["Commit succeeds"],
                "attempt_limit": 2, "runtime_seconds": 60,
            }
            details = {"worktree": str(worktree), "branch": "codex/H1", "head": head}
            with closing(project.open_state(repo)) as pdb, pdb:
                pdb.execute(
                    "CREATE TABLE IF NOT EXISTS job_claims ("
                    "job_id TEXT PRIMARY KEY REFERENCES jobs(id), details TEXT NOT NULL)"
                )
                pdb.execute(
                    "INSERT INTO jobs (id, spec, state, route) VALUES (?, ?, 'running', ?)",
                    ("H1", json.dumps(spec), json.dumps(ROUTE)),
                )
                pdb.execute(
                    "INSERT INTO job_claims (job_id, details) VALUES (?, ?)",
                    ("H1", json.dumps(details)),
                )
                pdb.execute(
                    "INSERT INTO briefs (job_id, version, content, digest) VALUES (?, 1, ?, ?)",
                    ("H1", "Work on H1", "digest"),
                )

            with patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state")}):
                with closing(attempts.connect(repo)) as db:
                    for attempt_id, profile in (
                        ("attempt-dispatch", {"allow_git_metadata": True, "mode": "dispatch", "start_head": head}),
                        ("attempt-followup", {
                            "allow_git_metadata": True, "mode": "followup", "note": "Fix edge case",
                            "session": "thread-456", "start_head": head,
                        }),
                    ):
                        row = {
                            "id": attempt_id, "job": "H1", "brief_version": 1,
                            "route": json.dumps(ROUTE), "profile": json.dumps(profile),
                        }
                        cwd, command = attempts.payload(repo, db, row)
                        self.assertEqual(cwd, worktree)
                        self.assert_worktree_git_profile(
                            command, (git_dir, common_dir), session=profile.get("session"),
                        )

    def test_regular_repo_deduplicates_git_dir_and_handles_spaces(self):
        with tempfile.TemporaryDirectory(prefix="agentrun-codex-paths-") as temp:
            root = Path(temp)
            repo, worktree, git_dir, common_dir = _create_linked_worktree(
                root, repo_name="my repo", worktree_name="my worktree",
            )
            log_dir = root / "logs"
            log_dir.mkdir()

            linked_cmd = adapters.command(
                ROUTE, worktree, log_dir, "prompt", "code", {"allow_git_metadata": True},
            )
            self.assert_worktree_git_profile(linked_cmd, (git_dir, common_dir))

            repo_git_dir = _git(repo, "rev-parse", "--path-format=absolute", "--git-dir")
            repo_common_dir = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            self.assertEqual(repo_git_dir, repo_common_dir)
            regular_cmd = adapters.command(
                ROUTE, repo, log_dir, "prompt", "code", {"allow_git_metadata": True},
            )
            self.assert_worktree_git_profile(regular_cmd, (repo_git_dir,))

    def test_report_code_without_allow_git_metadata_and_interviews_unchanged(self):
        with tempfile.TemporaryDirectory(prefix="agentrun-codex-unchanged-") as temp:
            root = Path(temp)
            _, worktree, git_dir, common_dir = _create_linked_worktree(root)
            log_dir = root / "logs"
            log_dir.mkdir()
            artifacts = root / "artifacts"
            artifacts.mkdir()

            cases = [
                ("report investigation with allow_git_metadata", artifacts, "investigation",
                 {"allow_git_metadata": True}, common_dir, git_dir, None, True),
                ("report review without allow_git_metadata", artifacts, "review",
                 {}, common_dir, git_dir, "thread-rep", True),
                ("code without allow_git_metadata", worktree, "code",
                 {}, common_dir, git_dir, None, False),
                ("code with allow_git_metadata false", worktree, "code",
                 {"allow_git_metadata": False}, common_dir, git_dir, "thread-code", False),
                ("interview forces allow_git_metadata false", worktree, "code",
                 {"allow_git_metadata": True} | {"allow_git_metadata": False}, None, None, None, False),
            ]
            for label, cwd, kind, profile, common, gdir, session, is_report in cases:
                with self.subTest(case=label):
                    command = adapters.command(
                        ROUTE, cwd, log_dir, "prompt", kind, profile, common,
                        session=session, source_root=worktree, git_dir=gdir,
                    )
                    expected = [
                        "codex", "-a", "never", "exec", "--ignore-user-config", "-C", str(cwd),
                        "-s", "workspace-write", "-m", ROUTE["model"], "-c",
                        f'model_reasoning_effort="{ROUTE["effort"]}"', "--json", "-o",
                        str(log_dir / "reply.txt"),
                        *(["--skip-git-repo-check"] if is_report else []),
                        *(["resume", session] if session is not None else []),
                        "prompt",
                    ]
                    self.assertEqual(command, expected)
                    joined = " ".join(command)
                    self.assertNotIn("default_permissions", joined)
                    self.assertNotIn("permissions.", joined)
                    self.assertNotIn("--add-dir", command)
                    self.assertNotIn(git_dir, joined)
                    self.assertNotIn(common_dir, joined)


class LiveCodexSandboxTests(unittest.TestCase):
    def setUp(self):
        if os.environ.get("AGENTRUN_LIVE_CODEX_SANDBOX") != "1":
            self.skipTest("requires AGENTRUN_LIVE_CODEX_SANDBOX=1")
        if shutil.which("codex") is None:
            self.skipTest("requires codex CLI on PATH")

    def run_network_sandboxes(self, script, *script_args):
        with tempfile.TemporaryDirectory(prefix="agentrun-live-codex-network-") as temp:
            root = Path(temp)
            _, worktree, git_dir, common_dir = _create_linked_worktree(root)
            codex_home = root / "codex-home"
            codex_home.mkdir()
            for allow_git in (False, True):
                with self.subTest(allow_git_metadata=allow_git):
                    generated = adapters.command(
                        ROUTE, worktree, root, "unused prompt", "code",
                        {"allow_git_metadata": allow_git, "network": True}, common_dir, git_dir=git_dir,
                    )
                    if allow_git:
                        sandbox_args = [
                            "-C", str(worktree), "-P", _parse_override_map(generated)["default_permissions"],
                            *_permission_override_argv(generated),
                        ]
                    else:
                        start = generated.index("-s")
                        sandbox_args = ["-c", f"sandbox_mode={generated[start + 1]}",
                                        *generated[start + 2:generated.index("-m")]]
                    result = subprocess.run(
                        ["codex", "sandbox", *sandbox_args,
                         "--", "python3", "-B", "-c", script, *script_args],
                        cwd=worktree, env=dict(os.environ, CODEX_HOME=str(codex_home)),
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_live_codex_sandbox_loopback_socket(self):
        self.run_network_sandboxes("""\
import socket

with socket.socket() as server:
    server.bind(("127.0.0.1", 0))
    server.listen()
    server.settimeout(5)
    with socket.create_connection(server.getsockname(), timeout=5) as client:
        connection, _ = server.accept()
        with connection:
            connection.sendall(b"ok")
            assert client.recv(2, socket.MSG_WAITALL) == b"ok"
""")

    def test_live_codex_sandbox_headless_chromium(self):
        cache = Path.home() / ".cache/ms-playwright"
        chromium = next((path for path in sorted(cache.glob("chromium-*/chrome-linux*/chrome"), reverse=True)
                         if path.is_file() and os.access(path, os.X_OK)), None)
        if chromium is None:
            self.skipTest("requires Playwright Chromium in ~/.cache/ms-playwright")
        self.run_network_sandboxes("""\
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

marker = "agentrun-loopback-browser-check"

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(f"<p>{marker}</p>".encode())

with HTTPServer(("127.0.0.1", 0), Handler) as server, tempfile.TemporaryDirectory(dir=".") as profile:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = subprocess.run(
            [sys.argv[1], "--headless", "--no-sandbox", "--disable-dev-shm-usage",
             "--disable-background-networking", "--no-proxy-server", "--no-first-run",
             f"--user-data-dir={profile}", "--dump-dom", f"http://127.0.0.1:{server.server_port}/"],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0 and marker in result.stdout, result.stderr + result.stdout
    finally:
        server.shutdown()
        thread.join()
""", str(chromium))

    def test_live_codex_sandbox_stages_and_commits_in_linked_worktree(self):
        branch = "codex/live-sandbox-check"
        with tempfile.TemporaryDirectory(prefix="agentrun-live-codex-sandbox-") as temp:
            root = Path(temp)
            repo, worktree, git_dir, common_dir = _create_linked_worktree(root, branch=branch)
            self.assertNotEqual(git_dir, common_dir)
            log_dir = root / "logs"
            codex_home = root / "codex-home"
            log_dir.mkdir()
            codex_home.mkdir()

            before_head = _git(worktree, "rev-parse", "HEAD")
            (worktree / "sandbox_check.txt").write_text("committed inside codex sandbox\n", encoding="utf-8")

            generated = adapters.command(
                ROUTE, worktree, log_dir, "unused prompt", "code",
                {"allow_git_metadata": True}, common_dir, git_dir=git_dir,
            )
            overrides = _parse_override_map(generated)
            profile_name = overrides["default_permissions"]
            permission_argv = _permission_override_argv(generated)

            env = dict(
                os.environ,
                CODEX_HOME=str(codex_home),
                GIT_TERMINAL_PROMPT="0",
                GIT_CONFIG_GLOBAL=os.devnull,
                GIT_CONFIG_NOSYSTEM="1",
            )

            def run_sandbox(*argv):
                return subprocess.run(
                    [
                        "codex", "sandbox", "-C", str(worktree), "-P", profile_name,
                        *permission_argv, "--", *argv,
                    ],
                    cwd=worktree,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )

            staged = run_sandbox("git", "add", "sandbox_check.txt")
            self.assertEqual(staged.returncode, 0, f"git add failed:\n{staged.stderr}\n{staged.stdout}")

            committed = run_sandbox("git", "commit", "-m", "sandbox worktree commit")
            self.assertEqual(committed.returncode, 0, f"git commit failed:\n{committed.stderr}\n{committed.stdout}")

            after_head = _git(worktree, "rev-parse", "HEAD")
            self.assertNotEqual(after_head, before_head)
            self.assertEqual(_git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), branch)
            self.assertEqual(_git(repo, "rev-parse", f"refs/heads/{branch}"), after_head)
            self.assertEqual(_git(repo, "rev-parse", "refs/heads/main"), before_head)
            self.assertEqual(_git(worktree, "status", "--porcelain"), "")
            self.assertEqual(_git(worktree, "log", "-1", "--format=%s"), "sandbox worktree commit")
            self.assertIn("sandbox_check.txt", _git(worktree, "show", "--name-only", "--format=", "HEAD").splitlines())


if __name__ == "__main__":
    unittest.main()

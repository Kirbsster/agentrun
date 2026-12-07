import errno
import http.client
import json
import os
import pty
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from agentrun import manager, quota, session, session_ports


SOURCE = Path(__file__).resolve().parents[1]
FAKE_CLAUDE = """
import http.client
import json
import os
import signal
import socket
import sys
import time
from contextlib import closing
from pathlib import Path

mode = os.environ.get("FAKE_CLAUDE_MODE")
marker = Path(os.environ["FAKE_CLAUDE_MARKER"])
signal.signal(signal.SIGINT, lambda *_: marker.with_suffix(".interrupt").touch())
store = Path(os.environ["XDG_STATE_HOME"]) / "agentrun/session_ports.json"
port = json.loads(store.read_text())["hosts"][socket.gethostname()][os.getcwd()]
with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as connection:
    connection.request("GET", "/")
    with connection.getresponse() as response:
        status = response.status
temp = marker.with_suffix(".tmp")
temp.write_text(json.dumps({
    "argv": sys.argv[1:], "cwd": os.getcwd(), "port": port, "status": status,
    "tty": [os.isatty(fd) for fd in (0, 1, 2)],
}))
temp.replace(marker)
if mode == "wait":
    deadline = time.monotonic() + 15
    while not marker.with_suffix(".exit").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
if mode == "signal":
    os.kill(os.getpid(), signal.SIGUSR1)
sys.exit(23)
"""


class NewSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.temp / "project"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.bin = self.temp / "tools with space"
        self.bin.mkdir()
        self.marker = self.temp / "claude.json"
        self.store = self.temp / "state/agentrun/session_ports.json"
        self.env = dict(
            os.environ, HOME=str(self.temp), XDG_STATE_HOME=str(self.temp / "state"),
            CLAUDE_CONFIG_DIR=str(self.temp / ".claude"), FAKE_CLAUDE_MARKER=str(self.marker),
            PATH=os.pathsep.join([str(self.bin), os.defpath]), PYTHONPATH=str(SOURCE),
            PYTHONDONTWRITEBYTECODE="1",
        )
        self.executable("agentrun", f"#!{sys.executable}\nfrom agentrun.cli import main\nraise SystemExit(main())\n")
        self.executable("claude", f"#!{sys.executable}\n{FAKE_CLAUDE}")
        self.proxy_marker = self.temp / "tailscale.json"
        self.env["FAKE_TAILSCALE_MARKER"] = str(self.proxy_marker)
        self.executable("tailscale", f"#!{sys.executable}\n" + """
import json
import os
import sys
from pathlib import Path

marker = Path(os.environ["FAKE_TAILSCALE_MARKER"])
if sys.argv[1:] == ["serve", "status", "--json"]:
    print(marker.read_text() if marker.exists() else "{}")
elif os.environ.get("FAKE_TAILSCALE_SETUP") == "allow":
    port = sys.argv[3].split("=", 1)[1]
    marker.write_text(json.dumps({
        "Web": {f"127.0.0.1:{port}": {"Handlers": {"/": {"Proxy": sys.argv[4]}}}},
    }))
else:
    sys.exit("operator permission required")
""")

    def executable(self, name, script):
        path = self.bin / name
        path.write_text(script)
        path.chmod(0o700)

    def config(self, value):
        directory = self.repo / ".agentrun"
        directory.mkdir(exist_ok=True)
        (directory / "config.json").write_text(json.dumps(value))

    def spawn(self, *args, cwd=None, from_module=False):
        master, terminal = pty.openpty()
        self.addCleanup(os.close, master)
        command = [sys.executable, "-B", "-m", "agentrun"] if from_module else [str(self.bin / "agentrun")]
        try:
            child = subprocess.Popen(
                [*command, *args], stdin=terminal, stdout=terminal, stderr=terminal,
                cwd=cwd or self.temp, env=self.env, start_new_session=True,
            )
        finally:
            os.close(terminal)
        self.addCleanup(self.cleanup_child, child)
        return child, master

    @staticmethod
    def cleanup_child(child):
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=5)

    def finish(self, child, master, *, code=23):
        status = child.wait(timeout=15)
        chunks = []
        os.set_blocking(master, False)
        while True:
            try:
                chunk = os.read(master, 4096)
            except OSError as error:
                if error.errno not in (errno.EIO, errno.EAGAIN):
                    raise
                break
            if not chunk:
                break
            chunks.append(chunk)
        output = b"".join(chunks).decode()
        self.assertEqual(status, code, output)
        return output

    def start_new(self, *flags, provider="claude", **options):
        return self.spawn("new", "My session", provider, "--repo", str(self.repo), *flags, **options)

    def wait_for_claude(self, child, master):
        deadline = time.monotonic() + 10
        while not self.marker.exists() and time.monotonic() < deadline:
            if child.poll() is not None:
                self.finish(child, master)
                break
            time.sleep(0.02)
        self.assertTrue(self.marker.exists(), "Claude did not reach its startup probe")
        return json.loads(self.marker.read_text())

    def assert_view_stopped(self, port):
        with socket.socket() as probe:
            probe.settimeout(0.25)
            self.assertEqual(probe.connect_ex(("127.0.0.1", port)), errno.ECONNREFUSED)

    def test_view_is_ready_before_claude_and_stops_after_exit(self):
        self.config({"workers": {"claude": {"account": "pilot"}}})
        self.env["FAKE_TAILSCALE_SETUP"] = "allow"
        child, terminal = self.start_new("--no-proxy-setup", from_module=True)
        output = self.finish(child, terminal)
        record = json.loads(self.marker.read_text())
        port = record["port"]
        self.assertIn(f"http://127.0.0.1:{port}/", output)
        self.assertIn(f"tailscale serve --bg --https={port} http://127.0.0.1:{port}", output)
        self.assertNotIn("Warning: workspace proxy setup failed", output)
        self.assertFalse(self.proxy_marker.exists())
        self.assertEqual(record["status"], 200)
        self.assertEqual(record["cwd"], str(self.repo))
        self.assertEqual(record["tty"], [True, True, True])
        self.assertTrue((self.repo / ".agentrun/state.sqlite3").is_file())
        self.assertEqual(record["argv"][:6], [
            "--name", "My session", "--remote-control", "My session",
            "--append-system-prompt", manager.manager_instructions(),
        ])
        option, settings = record["argv"][6:]
        self.assertEqual(option, "--settings")
        self.assertEqual(shlex.split(json.loads(settings)["statusLine"]["command"]), [
            str(self.bin / "agentrun"), "quota", "--account", "pilot", "--capture-claude-statusline",
        ])
        self.assert_view_stopped(port)

    def test_existing_statusline_and_opt_out(self):
        for existing in (True, False):
            with self.subTest(existing=existing):
                settings = self.repo / ".claude/settings.local.json"
                settings.parent.mkdir(exist_ok=True)
                if existing:
                    settings.write_text('{"statusLine": {"type": "command", "command": "custom"}}')
                    extra = []
                else:
                    settings.unlink()
                    extra = ["--no-statusline"]
                child, terminal = self.spawn(
                    "new", "My session", "claude", "--no-remote-control", *extra, cwd=self.repo,
                )
                self.finish(child, terminal)
                record = json.loads(self.marker.read_text())
                self.assertEqual(record["argv"], [
                    "--name", "My session", "--append-system-prompt", manager.manager_instructions(),
                ])
                self.assert_view_stopped(record["port"])

    def test_provider_binary_and_tty_checks_precede_initialization(self):
        output = self.finish(*self.start_new(provider="codex"), code=1)
        self.assertIn("only claude is supported", output)
        result = subprocess.run(
            [str(self.bin / "agentrun"), "new", "Demo", "claude"],
            cwd=self.repo, env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("interactive TTY", result.stderr)
        (self.bin / "claude").unlink()
        output = self.finish(*self.start_new(), code=1)
        self.assertIn("not found on PATH", output)
        self.assertFalse((self.repo / ".agentrun").exists())
        self.assertFalse(self.store.exists())

    def test_busy_recorded_or_explicit_port_fails_without_reassigning(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            for explicit in (True, False):
                with self.subTest(explicit=explicit):
                    if explicit:
                        self.config({"workspace": {"port": port}})
                    else:
                        self.config({})
                        with patch.dict(os.environ, {"XDG_STATE_HOME": self.env["XDG_STATE_HOME"]}):
                            session_ports.record(self.repo, port)
                    output = self.finish(*self.start_new(), code=1)
                    self.assertIn("address already in use", output.lower())
                    self.assertFalse(self.marker.exists())
                    if explicit:
                        self.assertFalse(self.store.exists())
                    else:
                        self.assertEqual(json.loads(self.store.read_text())["hosts"][socket.gethostname()],
                                         {str(self.repo): port})

    def test_missing_proxy_is_mapped_before_starting_claude(self):
        self.config({"workspace": {"allowed_hosts": ["127.0.0.1"]}})
        self.env["FAKE_TAILSCALE_SETUP"] = "allow"
        output = self.finish(*self.start_new())
        record = json.loads(self.marker.read_text())
        self.assertIn(f"Mapped tailscale serve: https://127.0.0.1:{record['port']}", output)
        self.assertIn("probe failed", output)
        self.assertEqual(record["status"], 200)
        self.assert_view_stopped(record["port"])

    def test_proxy_setup_failure_prints_setup_and_starts_locally(self):
        output = self.finish(*self.start_new())
        record = json.loads(self.marker.read_text())
        port = record["port"]
        self.assertIn("Warning: workspace proxy setup failed: operator permission required", output)
        self.assertIn(f"One-time workspace proxy setup: tailscale serve --bg --https={port} http://127.0.0.1:{port}", output)
        self.assertEqual(record["status"], 200)
        self.assert_view_stopped(port)

    def test_proxy_failure_is_local_only_and_claude_signal_status_is_preserved(self):
        self.executable("tailscale", '#!/bin/sh\necho "not logged in" >&2\nexit 2\n')
        self.env["FAKE_CLAUDE_MODE"] = "signal"
        output = self.finish(*self.start_new(), code=128 + signal.SIGUSR1)
        self.assertIn("Warning: workspace proxy unknown: not logged in", output)
        record = json.loads(self.marker.read_text())
        self.assertEqual(record["status"], 200)
        self.assert_view_stopped(record["port"])

    def test_claude_can_handle_ctrl_c_and_launcher_term_stops_view(self):
        self.env["FAKE_CLAUDE_MODE"] = "wait"
        child, terminal = self.start_new()
        record = self.wait_for_claude(child, terminal)
        os.killpg(child.pid, signal.SIGINT)
        deadline = time.monotonic() + 5
        while not self.marker.with_suffix(".interrupt").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.marker.with_suffix(".interrupt").exists())
        self.assertIsNone(child.poll())
        with closing(http.client.HTTPConnection("127.0.0.1", record["port"], timeout=3)) as connection:
            connection.request("GET", "/")
            with connection.getresponse() as response:
                self.assertEqual(response.status, 200)
        child.terminate()
        self.finish(child, terminal, code=128 + signal.SIGTERM)
        self.assert_view_stopped(record["port"])

    def test_manager_guide_and_quota_command(self):
        def cli(*args):
            return subprocess.check_output(
                [str(self.bin / "agentrun"), *args], cwd=self.temp, env=self.env, text=True,
            )

        self.assertEqual(cli("manager", "instructions"), manager.manager_instructions())
        expected = quota.claude_settings_json("pilot", self.bin / "agentrun")
        self.assertEqual(cli("quota", "--account", "pilot", "--claude-settings"), expected + "\n")
        self.assertEqual(json.loads(cli("quota", "--account", "pilot", "--claude-settings", "--json")),
                         json.loads(expected))

    def test_failed_loopback_does_not_record_port_and_closes_lifetime_pipe(self):
        child = Mock()

        def start(_argv, *, pass_fds, **_options):
            ready, lifetime = pass_fds
            os.write(ready, b"ready 8765\n")
            watcher = os.dup(lifetime)
            self.addCleanup(os.close, watcher)
            os.set_blocking(watcher, False)
            child.wait.side_effect = lambda **_kwargs: self.assertEqual(os.read(watcher, 1), b"")
            return child

        with (
            patch.dict(os.environ, {"XDG_STATE_HOME": self.env["XDG_STATE_HOME"]}),
            patch.object(session_ports, "allocate", return_value=8765),
            patch.object(session_ports, "record") as record,
            patch.object(session_ports, "release") as release,
            patch.object(subprocess, "Popen", side_effect=start),
            patch.object(session, "_check_loopback", side_effect=ValueError("HTTP 500")),
            self.assertRaisesRegex(ValueError, "HTTP 500"),
        ):
            with session._workspace(self.repo, {}, None, lambda: None):
                self.fail("The view did not pass its HTTP check")
        record.assert_not_called()
        release.assert_called_once_with(self.repo, 8765)
        child.wait.assert_called_once()

    def test_mapped_proxy_reports_http_result(self):
        url = "https://workspace.example:8765"
        with (
            patch.object(session_ports, "ensure_proxy", return_value={"state": "mapped", "url": url}) as proxy,
            patch.object(session_ports, "probe", return_value=503) as probe,
            patch("sys.stdout") as stdout,
            patch("sys.stderr") as stderr,
        ):
            session._report_view(8765, ["workspace.example"])
        proxy.assert_called_once_with(8765, ["workspace.example"])
        probe.assert_called_once_with(url)
        stdout.write.assert_any_call("http://127.0.0.1:8765/")
        stderr.write.assert_any_call(f"Warning: {url} (HTTP 503)")

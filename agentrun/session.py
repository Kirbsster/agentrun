"""Launch a foreground Claude manager with a session-owned workspace view."""

import http.client
import os
import select
import shutil
import signal
import subprocess
import sys
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from . import attempts, claude_session, manager, policy, project, quota, records, session_ports


STARTUP_TIMEOUT = 10
POLL_INTERVAL = 0.1
SHUTDOWN_GRACE = 1


class _Interrupted(Exception):
    """Leave the session through its normal cleanup path."""


def agentrun_executable():
    """Find the installed console script, including when invoked via python -m."""
    script = Path(sys.argv[0])
    if script.name != "__main__.py" and script.is_file() and os.access(script, os.X_OK):
        return script.resolve()
    installed = shutil.which("agentrun")
    return Path(installed).resolve() if installed else None


def _pipe(readers, writers):
    reader, writer = os.pipe()
    readers.callback(os.close, reader)
    return reader, writers.enter_context(os.fdopen(writer, "wb"))


def _wait_ready(reader, port, check_interrupted):
    expected = f"ready {port}\n".encode("ascii")
    deadline = time.monotonic() + STARTUP_TIMEOUT
    message = b""
    while b"\n" not in message and len(message) < len(expected):
        check_interrupted()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError(f"Workspace did not become ready on port {port} before timeout")
        if select.select([reader], [], [], min(remaining, POLL_INTERVAL))[0]:
            chunk = os.read(reader, len(expected) + 1 - len(message))
            if not chunk:
                raise ValueError(f"Workspace exited before reporting readiness on port {port}")
            message += chunk
    if message != expected:
        raise ValueError(f"Workspace sent an invalid readiness message for port {port}")


def _check_loopback(port):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as connection:
        try:
            connection.request("GET", "/")
            with connection.getresponse() as response:
                status = response.status
        except (OSError, http.client.HTTPException) as error:
            raise ValueError(f"Workspace GET on port {port} failed: {error}") from error
    if status != 200:
        raise ValueError(f"Workspace GET on port {port} returned HTTP {status}; expected 200")


def _reap(child):
    for action in (None, child.terminate, child.kill):
        if action is not None:
            action()
        try:
            child.wait(timeout=SHUTDOWN_GRACE)
            return
        except subprocess.TimeoutExpired:
            continue
    print(f"Warning: process {child.pid} has not exited after SIGKILL", file=sys.stderr, flush=True)


@contextmanager
def _workspace(root, settings, try_bind, check_interrupted):
    child = None
    with ExitStack() as lifetime:
        try:
            # Serialize selection through confirmation across launcher processes.
            with records.lock(session_ports.state_file().with_suffix(".startup.lock")):
                check_interrupted()
                try:
                    port = session_ports.allocate(root, settings, try_bind=try_bind)
                except RuntimeError as error:
                    raise ValueError(str(error)) from error
                confirmed = False
                try:
                    with ExitStack() as startup:
                        ready_reader, ready_writer = _pipe(startup, startup)
                        lifetime_reader, lifetime_writer = _pipe(startup, lifetime)
                        argv = [
                            sys.executable, "-m", "agentrun", "workspace", "--repo", str(root),
                            "serve", "--port", str(port), "--ready-fd", str(ready_writer.fileno()),
                            "--lifetime-fd", str(lifetime_reader),
                        ]
                        child = subprocess.Popen(
                            argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            pass_fds=(ready_writer.fileno(), lifetime_reader),
                            start_new_session=True, env=attempts.module_env(),
                        )
                        ready_writer.close()
                        _wait_ready(ready_reader, port, check_interrupted)
                    _check_loopback(port)
                    check_interrupted()
                    session_ports.record(root, port)
                    confirmed = True
                finally:
                    if not confirmed:
                        session_ports.release(root, port)
            yield port, child
        finally:
            if child is not None:
                lifetime_writer.close()
                _reap(child)


def _report_view(port, hosts, *, proxy_setup=True):
    print(f"http://127.0.0.1:{port}/", flush=True)
    try:
        inspect_proxy = session_ports.ensure_proxy if proxy_setup else session_ports.proxy_status
        proxy = inspect_proxy(port, hosts)
        if proxy["state"] == "mapped":
            url = proxy["url"]
            if proxy.get("created"):
                print(f"Mapped tailscale serve: {url}", flush=True)
            status = session_ports.probe(url)
            if status == 200:
                print(f"{url} (HTTP 200)", flush=True)
            else:
                result = "probe failed" if status is None else f"HTTP {status}"
                print(f"Warning: {url} ({result})", file=sys.stderr, flush=True)
        elif proxy["state"] == "absent":
            detail = proxy["detail"]
            if proxy.get("created"):
                detail = "mapping was absent after setup"
            if detail:
                print(f"Warning: workspace proxy setup failed: {detail}", file=sys.stderr, flush=True)
            print(f"One-time workspace proxy setup: {proxy['setup']}", flush=True)
        else:
            print(f"Warning: workspace proxy {proxy['state']}: {proxy['detail']}",
                  file=sys.stderr, flush=True)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Warning: workspace proxy check failed: {error}", file=sys.stderr, flush=True)


def run_new(repo, name, provider, *, remote_control=True, statusline=True, proxy_setup=True, try_bind=None):
    """Initialize and serve a project, then return the foreground session's exit status."""
    if provider != "claude":
        raise ValueError(f"Unsupported manager provider {provider!r}; only claude is supported")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("agentrun new requires an interactive TTY")
    claude = shutil.which("claude")
    if not claude:
        raise ValueError("Claude executable 'claude' was not found on PATH")
    claude = os.path.abspath(claude)
    interrupted = None
    foreground = False

    def handle_signal(signum, _frame):
        nonlocal interrupted
        # Claude shares the terminal's foreground group and gets SIGINT directly.
        if signum != signal.SIGINT or not foreground:
            interrupted = interrupted or signum

    def check_interrupted():
        if interrupted is not None:
            raise _Interrupted

    child = None
    with ExitStack() as handlers:
        for signum in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            previous = signal.signal(signum, handle_signal)
            handlers.callback(signal.signal, signum, previous)
        try:
            root = Path(project.ensure_initialized(repo)["repo"])
            settings = policy.settings(root)
            with _workspace(root, settings, try_bind, check_interrupted) as (port, view):
                check_interrupted()
                _report_view(port, settings["workspace"].get("allowed_hosts"), proxy_setup=proxy_setup)
                check_interrupted()
                settings_json = None
                if statusline and claude_session.needs_statusline(root):
                    executable = agentrun_executable()
                    if executable is None:
                        raise ValueError("Could not find the agentrun executable for Claude's status line")
                    workers = settings.get("workers")
                    profile = workers.get("claude") if isinstance(workers, dict) else None
                    account = profile.get("account", "manager") if isinstance(profile, dict) else "manager"
                    settings_json = quota.claude_settings_json(account, executable)
                argv = claude_session.claude_argv(
                    name, manager.manager_instructions(), remote_control=remote_control,
                    settings_json=settings_json, claude=claude,
                )
                foreground = True
                check_interrupted()
                child = subprocess.Popen(argv, cwd=root, close_fds=True)
                while True:
                    check_interrupted()
                    try:
                        status = child.wait(timeout=POLL_INTERVAL)
                    except subprocess.TimeoutExpired:
                        if view is not None and view.poll() is not None:
                            print("Warning: the workspace view exited", file=sys.stderr, flush=True)
                            view = None
                        continue
                    return status if status >= 0 else 128 - status
        except _Interrupted:
            if child is not None and child.poll() is None:
                child.send_signal(interrupted)
                _reap(child)
            return 128 + interrupted

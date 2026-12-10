"""Subprocess boundary for runner-managed commands."""

import json
import os
import selectors
import subprocess
import time
from contextlib import contextmanager

MAX_RESPONSE = 4 * 1024 * 1024


def run(argv, *, cwd=None, timeout=60, env=None, inherit=True, pass_fds=()):
    base = dict(os.environ) if inherit else {}
    env = base | {"GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"} | (env or {})
    return subprocess.run(
        argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False, pass_fds=pass_fds,
    )


def command_json(argv, timeout=15):
    completed = subprocess.run(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=timeout, check=False,
    )
    if completed.returncode:
        raise ValueError(f"{argv[0]} exited with status {completed.returncode}")
    return json.loads(completed.stdout)


class RpcSession:
    def __init__(self, proc, selector):
        self.proc = proc
        self.selector = selector
        self.request_id = 0
        self.buffer = b""

    def send(self, message):
        self.proc.stdin.write(json.dumps(message).encode() + b"\n")
        self.proc.stdin.flush()

    def request(self, method, params=None, timeout=8):
        self.request_id += 1
        message = {"id": self.request_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if b"\n" not in self.buffer:
                if not self.selector.select(max(0, deadline - time.monotonic())):
                    break
                chunk = os.read(self.proc.stdout.fileno(), 65536)
                if not chunk:
                    raise ValueError("Codex app-server closed its output")
                self.buffer += chunk
                if len(self.buffer) > MAX_RESPONSE:
                    raise ValueError("Codex app-server response exceeded 4 MiB")
                continue
            line, self.buffer = self.buffer.split(b"\n", 1)
            reply = json.loads(line)
            if not isinstance(reply, dict) or reply.get("id") != self.request_id or "method" in reply:
                continue
            result = reply.get("result")
            if not isinstance(result, dict):
                raise ValueError(f"Codex app-server {method} failed")
            return result
        raise ValueError(f"Codex app-server {method} timed out")


@contextmanager
def codex_rpc():
    with subprocess.Popen(
        ["codex", "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as proc, selectors.DefaultSelector() as selector:
        try:
            selector.register(proc.stdout, selectors.EVENT_READ)
            session = RpcSession(proc, selector)
            session.request("initialize", {"clientInfo": {"name": "agentrun", "version": "0.1.0"}})
            session.send({"method": "initialized"})
            yield session
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def detach(argv, *, cwd, output, env=None):
    with output.open("ab") as log:
        return subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=log, stderr=log, start_new_session=True,
        )


def worker(argv, *, cwd, env, stdout, stderr):
    with stdout.open("ab") as out, stderr.open("ab") as err:
        return subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=out, stderr=err, start_new_session=True,
        )


def exec_worker(argv, *, cwd, env):
    os.chdir(cwd)
    os.execvpe(argv[0], argv, env)

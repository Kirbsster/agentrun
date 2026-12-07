"""Stable per-project workspace ports and Tailscale proxy setup."""

from __future__ import annotations

import fcntl
import http.client
import json
import os
import socket
import ssl
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from . import quota

DEFAULT_PORT_RANGE = (8765, 8799)
DEFAULT_TIMEOUT = 5.0

_THREAD_LOCK = threading.Lock()
_PENDING: dict[tuple[Path, str], dict[int, str]] = {}


def state_file(state_path: Path | str | None = None) -> Path:
    if state_path is not None:
        path = Path(state_path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        return path
    return quota.quota_db().parent / "session_ports.json"


def _host_name(host: str | None = None) -> str:
    return host if host is not None else socket.gethostname()


def _canonical_root(repo_root: Path | str) -> str:
    return str(Path(repo_root).resolve())


def _validate_port(value: object, label: str = "port") -> int:
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError(f"{label} must be an integer from 1 to 65535")
    return value


def _port_range(settings: dict | None) -> tuple[int, int]:
    workspace = settings.get("workspace") if isinstance(settings, dict) else None
    raw = workspace.get("port_range") if isinstance(workspace, dict) else None
    if raw is None:
        return DEFAULT_PORT_RANGE
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise ValueError("workspace.port_range must be a two-element [start, end] list")
    start = _validate_port(raw[0], "workspace.port_range start")
    end = _validate_port(raw[1], "workspace.port_range end")
    if start > end:
        raise ValueError("workspace.port_range start must not exceed end")
    return start, end


def _explicit_port(settings: dict | None) -> int | None:
    workspace = settings.get("workspace") if isinstance(settings, dict) else None
    if not isinstance(workspace, dict) or workspace.get("port") is None:
        return None
    return _validate_port(workspace["port"], "workspace.port")


def _default_try_bind(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _can_bind(try_bind, port: int) -> bool:
    try:
        return bool(try_bind(port))
    except OSError:
        return False


@contextmanager
def _locked(path: Path):
    lock_path = path.parent / f"{path.name}.lock"
    with _THREAD_LOCK:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_store(path: Path) -> dict:
    if not path.exists():
        return {"hosts": {}}
    if path.is_symlink():
        raise ValueError(f"{path.name} must not be a symlink")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    hosts = data.get("hosts")
    if hosts is None:
        return {"hosts": {}}
    if not isinstance(hosts, dict):
        raise ValueError(f"{path.name} hosts must be a JSON object")
    return {"hosts": {str(k): dict(v) for k, v in hosts.items() if isinstance(v, dict)}}


def _write_store(path: Path, data: dict) -> None:
    if path.is_symlink():
        raise ValueError(f"{path.name} must not be a symlink")
    content = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def allocate(
    repo_root: Path | str,
    settings: dict | None,
    *,
    try_bind=None,
    state_path: Path | str | None = None,
    host: str | None = None,
) -> int:
    """Select a stable port for repo_root without persisting until confirmed."""
    path = state_file(state_path)
    hostname = _host_name(host)
    canonical = _canonical_root(repo_root)
    explicit = _explicit_port(settings)
    start, end = _port_range(settings)
    checker = _default_try_bind if try_bind is None else try_bind

    with _locked(path):
        store = _read_store(path)
        host_map = store["hosts"].get(hostname, {})
        pending = _PENDING.setdefault((path.resolve(), hostname), {})

        if explicit is not None:
            for other_root, recorded_port in host_map.items():
                if recorded_port == explicit and other_root != canonical:
                    raise ValueError(f"Port {explicit} is already assigned to {other_root}")
            for reserved_port, other_root in pending.items():
                if reserved_port == explicit and other_root != canonical:
                    raise ValueError(f"Port {explicit} is already reserved by {other_root}")
            return explicit

        existing = host_map.get(canonical)
        if existing is not None:
            return _validate_port(existing, "recorded port")

        for reserved_port, other_root in pending.items():
            if other_root == canonical:
                return reserved_port

        used = {port for other_root, port in host_map.items() if other_root != canonical}
        used.update(port for port, other_root in pending.items() if other_root != canonical)

        for candidate in range(start, end + 1):
            if candidate in used:
                continue
            if _can_bind(checker, candidate):
                pending[candidate] = canonical
                return candidate

        raise RuntimeError(f"No free port available in range {start}-{end}")


def record(
    repo_root: Path | str,
    port: int,
    *,
    state_path: Path | str | None = None,
    host: str | None = None,
) -> int:
    """Persist a confirmed port assignment for repo_root."""
    validated = _validate_port(port)
    path = state_file(state_path)
    hostname = _host_name(host)
    canonical = _canonical_root(repo_root)

    with _locked(path):
        store = _read_store(path)
        host_map = store["hosts"].setdefault(hostname, {})
        for other_root, recorded_port in host_map.items():
            if recorded_port == validated and other_root != canonical:
                raise ValueError(f"Port {validated} is already assigned to {other_root}")
        host_map[canonical] = validated
        _write_store(path, store)
        pending = _PENDING.get((path.resolve(), hostname))
        if pending is not None:
            for reserved_port, other_root in list(pending.items()):
                if other_root == canonical or reserved_port == validated:
                    pending.pop(reserved_port, None)
        return validated


confirm = record


def release(
    repo_root: Path | str,
    port: int | None = None,
    *,
    state_path: Path | str | None = None,
    host: str | None = None,
) -> None:
    """Clear an unconfirmed in-process reservation for repo_root."""
    path = state_file(state_path)
    hostname = _host_name(host)
    canonical = _canonical_root(repo_root)
    with _locked(path):
        pending = _PENDING.get((path.resolve(), hostname))
        if pending is None:
            return
        for reserved_port, other_root in list(pending.items()):
            if other_root == canonical and (port is None or reserved_port == port):
                pending.pop(reserved_port, None)


def _setup_argv(port: int) -> list[str]:
    return ["tailscale", "serve", "--bg", f"--https={port}", f"http://127.0.0.1:{port}"]


def _run_tailscale(argv, run, timeout):
    if run is not None:
        return run(argv, timeout=timeout)
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


def _matches_backend(proxy_target: object, port: int) -> bool:
    if not isinstance(proxy_target, str):
        return False
    normalized = proxy_target.strip().rstrip("/").lower()
    return normalized in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")


def _https_url(hostname: str, port: int) -> str:
    return f"https://{hostname}" if port == 443 else f"https://{hostname}:{port}"


def proxy_status(
    port: int,
    hostnames,
    *,
    run=None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """Inspect read-only `tailscale serve status --json` for a port and hostnames."""
    validated = _validate_port(port)
    hosts = [h.strip().lower() for h in (hostnames or []) if isinstance(h, str) and h.strip()]
    argv = ["tailscale", "serve", "status", "--json"]

    try:
        result = _run_tailscale(argv, run, timeout)
    except (subprocess.SubprocessError, OSError) as exc:
        return {"state": "unknown", "url": None, "setup": None, "detail": str(exc)}

    returncode = getattr(result, "returncode", None)
    stdout = getattr(result, "stdout", "")
    stderr = getattr(result, "stderr", "")
    if returncode != 0:
        return {
            "state": "unknown",
            "url": None,
            "setup": None,
            "detail": (stderr or f"tailscale exited with status {returncode}").strip(),
        }

    try:
        payload = json.loads(stdout or "{}")
    except json.JSONDecodeError as exc:
        return {"state": "unknown", "url": None, "setup": None, "detail": f"Invalid JSON: {exc}"}

    if not isinstance(payload, dict):
        return {"state": "unknown", "url": None, "setup": None, "detail": "Unexpected tailscale status format"}

    web = payload.get("Web")
    if web is None:
        web = {}
    if not isinstance(web, dict):
        return {"state": "unknown", "url": None, "setup": None, "detail": "Unexpected Web section in tailscale status"}

    web_by_lower = {str(key).lower(): value for key, value in web.items()}

    candidates = []
    if hosts:
        for hostname in hosts:
            key = f"{hostname}:{validated}"
            if key in web_by_lower:
                candidates.append((hostname, web_by_lower[key]))
    else:
        suffix = f":{validated}"
        for key, value in web_by_lower.items():
            if key.endswith(suffix):
                candidates.append((key[: -len(suffix)], value))

    for hostname, entry in candidates:
        handlers = entry.get("Handlers") if isinstance(entry, dict) else None
        root = handlers.get("/") if isinstance(handlers, dict) else None
        proxy_target = root.get("Proxy") if isinstance(root, dict) else None
        if _matches_backend(proxy_target, validated):
            return {
                "state": "mapped",
                "url": _https_url(hostname, validated),
                "setup": None,
                "detail": None,
            }
        return {
            "state": "conflict",
            "url": _https_url(hostname, validated),
            "setup": None,
            "detail": f"Port {validated} on {hostname} is mapped to {proxy_target!r}",
        }

    tcp = payload.get("TCP")
    if tcp is not None and not isinstance(tcp, dict):
        return {"state": "unknown", "url": None, "setup": None, "detail": "Unexpected TCP section in tailscale status"}
    if str(validated) in (tcp or {}) or any(key.endswith(f":{validated}") for key in web_by_lower):
        return {
            "state": "conflict",
            "url": None,
            "setup": None,
            "detail": f"Port {validated} already has a Tailscale Serve listener",
        }

    return {
        "state": "absent",
        "url": _https_url(hosts[0], validated) if hosts else None,
        "setup": " ".join(_setup_argv(validated)),
        "detail": None,
    }


def ensure_proxy(port: int, hostnames, *, run=None) -> dict:
    """Set up a missing HTTPS mapping and read back its status."""
    status = proxy_status(port, hostnames, run=run)
    if status["state"] != "absent":
        return status

    try:
        result = _run_tailscale(_setup_argv(port), run, DEFAULT_TIMEOUT)
    except (subprocess.SubprocessError, OSError) as exc:
        return {**status, "detail": str(exc)}
    if result.returncode != 0:
        detail = (result.stderr or "").strip() or (result.stdout or "").strip()
        return {**status, "detail": detail or f"tailscale exited with status {result.returncode}"}

    return {**proxy_status(port, hostnames, run=run), "created": True}


def probe(url: str, *, timeout: float = DEFAULT_TIMEOUT) -> int | None:
    """Issue a bounded HTTPS GET with certificate verification and no redirects."""
    if not isinstance(url, str):
        return None
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return None
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    context = ssl.create_default_context()
    conn = http.client.HTTPSConnection(
        parsed.hostname,
        parsed.port or 443,
        timeout=timeout,
        context=context,
    )
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        return int(response.status)
    except (OSError, http.client.HTTPException, ssl.SSLError, ValueError):
        return None
    finally:
        conn.close()

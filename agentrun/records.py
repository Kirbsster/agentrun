"""Append-only operational metrics and lessons."""

import difflib
import fcntl
import hashlib
import json
import os
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from . import project

TAGS = ("brief", "routing", "verify", "platform", "process")


@contextmanager
def lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


def append(path, event):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a+b") as stream:
        stream.seek(0)
        found = False
        last = b""
        for line in stream:
            last = line
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("id") == event["id"]:
                found = True
        if not found:
            if last and not last.endswith(b"\n"):
                stream.write(b"\n")
            stream.write(project.json_text(event).encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())


def emit(repo, name, key, job, **fields):
    directory = Path(repo) / ".agentrun/metrics"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("Metric directory must not be a symlink")
    identity = hashlib.sha256(f"{name}\0{key}".encode()).hexdigest()
    event = {"id": identity, "event": name, "at": time.time(), "job": job, **fields}
    with lock(directory / "write.lock"):
        append(directory / "events.jsonl", event)
    return event["id"]


def lesson(repo, text, job, tag):
    if not text.strip() or len(text) > 8000:
        raise ValueError("Lesson text must be nonempty and at most 8000 characters")
    with closing(project.open_state(repo)) as db:
        project.get_job(db, job)
    return {"job": job, "tag": tag, "id": emit(repo, "lesson", uuid.uuid4().hex, job, tag=tag, text=text)}


def workspace_summary(repo):
    path = Path(repo) / ".agentrun/metrics/events.jsonl"
    first = {}
    reported = lessons = 0
    if path.is_file() and not path.is_symlink():
        with path.open("rb") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                name = event.get("event")
                if name == "verify":
                    first.setdefault(event.get("job"), event.get("status"))
                elif name == "return" and event.get("measurement") == "reported":
                    reported += 1
                elif name == "lesson":
                    lessons += 1
    return {"verified_on_first_check": sum(status == "pass" for status in first.values()),
            "jobs_checked": len(first), "attempts_with_reported_usage": reported,
            "lessons": lessons, "manager_usage": None}


def retrospective(repo, proposal=None):
    source = Path(repo) / ".agentrun/metrics/events.jsonl"
    lessons, counts = [], {}
    if source.is_file() and not source.is_symlink():
        with source.open("rb") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                name = event.get("event")
                if name == "lesson":
                    lessons.append({key: event.get(key) for key in ("job", "tag", "text")})
                    continue
                provider = event.get("provider")
                if not isinstance(provider, str) or not isinstance(name, str):
                    continue
                row = counts.setdefault(provider, {})
                row[name] = row.get(name, 0) + 1
    difference = None
    if proposal is not None:
        from . import policy
        base = policy.settings(repo)
        with proposal.open(encoding="utf-8") as handle:
            proposed = json.load(handle)
        if not isinstance(proposed, dict):
            raise ValueError("A policy proposal must be a JSON object")
        old = json.dumps(base, indent=2, sort_keys=True).splitlines()
        new = json.dumps(base | proposed, indent=2, sort_keys=True).splitlines()
        difference = "\n".join(difflib.unified_diff(old, new, "current config", "proposed config", lineterm=""))
    return {"events_by_provider": counts, "lessons": lessons, "proposed_policy_diff": difference}

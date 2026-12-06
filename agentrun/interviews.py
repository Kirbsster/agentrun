"""Manually launched, independently graded provider benchmarks."""

import hashlib
import json
import math
import os
import signal
import stat
import subprocess
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from . import adapters, attempts, policy, processes, project, provider_quota, records

MAX_FIXTURE_BYTES = 64 * 1024 * 1024


def simple(value, name):
    if not isinstance(value, str) or not project.JOB_ID.fullmatch(value):
        raise ValueError(f"{name} must be a simple identifier")
    return value


def root(repo):
    base = Path(repo) / ".agentrun" / "interviews"
    base.mkdir(mode=0o700, exist_ok=True)
    if base.is_symlink():
        raise ValueError("Interview storage must not be a symlink")
    return base


def read(path):
    with path.open("rb") as file:
        raw = file.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("Interview JSON file exceeds 4 MiB")
    form = json.loads(raw)
    if not isinstance(form, dict):
        raise ValueError("Interview JSON must be an object")
    return form


def save(path, form, *, new=False):
    body = project.json_text(form) + "\n"
    if new:
        with path.open("x", encoding="utf-8") as file:
            file.write(body)
    else:
        from .workspace import atomic
        atomic(path, body)


def fixture(path, destination=None):
    """Copy and hash regular fixture files, excluding Git and runner state."""
    total = 0
    digest = hashlib.sha256()
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Interview fixture must be a real directory")
    for parent, dirs, files in os.walk(path):
        parent = Path(parent)
        dirs[:] = sorted(name for name in dirs if name not in (".git", ".agentrun"))
        if any((parent / name).is_symlink() for name in dirs):
            raise ValueError("Interview fixture contains a symlink")
        relative = parent.relative_to(path)
        if destination is not None:
            (destination / relative).mkdir(parents=True, exist_ok=True)
        for name in sorted(files):
            if name in (".git", ".agentrun"):
                continue
            source = parent / name
            metadata = source.lstat()
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError("Interview fixtures may only contain regular files")
            total += metadata.st_size
            if total > MAX_FIXTURE_BYTES:
                raise ValueError("Interview fixture exceeds 64 MiB")
            value = source.read_bytes()
            executable = bool(metadata.st_mode & 0o111)
            entry = [str(source.relative_to(path)), hashlib.sha256(value).hexdigest(), executable]
            digest.update(project.json_text(entry).encode() + b"\n")
            if destination is not None:
                target = destination / relative / name
                target.write_bytes(value)
                target.chmod(0o700 if executable else 0o600)
    return digest.hexdigest()


def specification(path):
    doc = read(path)
    suite = simple(doc.get("suite"), "Suite")
    models, tasks = doc.get("models"), doc.get("tasks")
    if not isinstance(models, list) or not models or not isinstance(tasks, list) or not tasks:
        raise ValueError("Interview manifest requires models and tasks")
    choices = set()
    for model in models:
        if not isinstance(model, dict) or model.get("provider") not in project.PROVIDERS:
            raise ValueError("Interview model requires a supported provider")
        name = model.get("model")
        if not adapters.session_identifier(name):
            raise ValueError("Interview model requires an exact model identifier")
        simple(model.get("effort"), "Effort")
        key = (model["provider"], name, model["effort"])
        if key in choices:
            raise ValueError("Interview model and effort entries must be unique")
        choices.add(key)

    fingerprints = {}
    for task in tasks:
        if not isinstance(task, dict):
            raise ValueError("Interview tasks must be objects")
        key = simple(task.get("id"), "Task ID")
        prompt, relative = task.get("prompt"), task.get("fixture")
        if not isinstance(prompt, str) or not prompt.strip() or "\0" in prompt or len(prompt) > 24000:
            raise ValueError("Interview prompt must contain 1–24000 characters")
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise ValueError("Interview fixture must be relative to the manifest")
        if type(task.get("complexity")) is not int or not 1 <= task["complexity"] <= 5:
            raise ValueError("Interview task complexity must be from 1 to 5")
        if task.get("kind") not in ("code", "review"):
            raise ValueError("Interview task kind must be code or review")
        if key in fingerprints:
            raise ValueError("Interview task IDs must be unique")
        source = path.parent / relative
        if not source.resolve().is_relative_to(path.parent.resolve()):
            raise ValueError("Interview fixture must remain within the manifest directory")
        fingerprints[key] = fixture(source)

    for key, default, limit in (("repeats", 1, 10), ("runtime_seconds", 180, 3600),
                                ("max_turns", 20, 500), ("max_wall_seconds", 900, 86400)):
        value = doc.get(key, default)
        if type(value) is not int or not 1 <= value <= limit:
            raise ValueError(f"{key} must be from 1 to {limit}")
        doc[key] = value
    if len(tasks) * len(models) * doc["repeats"] > doc["max_turns"]:
        raise ValueError("Interview would exceed max_turns")
    return doc | {"suite": suite, "fingerprints": fingerprints}


@contextmanager
def reserve(repo, identifier, provider, account, config, shared, readings, override, timeout):
    with closing(attempts.connect()) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            estimated = attempts.admit(db, repo, provider, account, config, shared, readings, override)
            db.execute("INSERT INTO interview_slots VALUES (?, ?, ?, ?, ?, ?)",
                       (identifier, str(repo), provider, account, estimated, time.time() + timeout + 10))
        try:
            yield
        finally:
            with db:
                db.execute("DELETE FROM interview_slots WHERE id = ?", (identifier,))


def run_worker(command, cwd, folder, provider, timeout):
    proc = processes.worker(command, cwd=cwd, env=policy.worker_env(provider),
                            stdout=folder / "stdout.jsonl", stderr=folder / "stderr.log")
    owned = attempts.identity(proc.pid, group=True)
    try:
        return "exited", proc.wait(timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        for sig, seconds in ((signal.SIGTERM, 2), (signal.SIGKILL, 2)):
            if owned is not None and attempts.identity(proc.pid, group=True) == owned:
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    break
            try:
                proc.wait(timeout=seconds)
                break
            except subprocess.TimeoutExpired:
                continue
        if isinstance(error, KeyboardInterrupt):
            raise
        return "timed_out", proc.poll()


def run(repo, manifest, *, approved, override=None, model=None, new_models=False):
    doc = specification(manifest)
    if model is not None:
        doc["models"] = [item for item in doc["models"] if item["model"] == model]
        if not doc["models"]:
            raise ValueError("Requested model is absent from the interview manifest")
    if new_models:
        prior = {(row["provider"], row["model"], row["effort"])
                 for path in (root(repo) / "profiles").glob("*.json") for row in read(path)["rows"]}
        doc["models"] = [item for item in doc["models"] if (item["provider"], item["model"], item["effort"]) not in prior]
        if not doc["models"]:
            raise ValueError("There are no model and effort combinations new to the published profiles")
    plan = {"suite": doc["suite"], "models": doc["models"], "fixtures": doc["fingerprints"],
            "turns": len(doc["models"]) * len(doc["tasks"]) * doc["repeats"],
            "runtime_seconds": doc["runtime_seconds"], "max_wall_seconds": doc["max_wall_seconds"]}
    if not approved:
        return plan | {"state": "planned"}
    if override is not None and not override.strip():
        raise ValueError("Quota override reason cannot be empty")

    run_id = uuid.uuid4().hex
    directory = root(repo) / run_id
    directory.mkdir(mode=0o700)
    manifest_digest = hashlib.sha256(project.json_text(doc).encode()).hexdigest()
    result = plan | {"id": run_id, "state": "running", "manifest_sha256": manifest_digest,
                     "attempts": [], "quota_override": override}
    save(directory / "manifest.json", doc, new=True)
    path = directory / "run.json"
    save(path, result, new=True)
    config, shared = policy.settings(repo), policy.shared()
    stop = time.monotonic() + doc["max_wall_seconds"]
    try:
        for choice in doc["models"]:
            provider = choice["provider"]
            profile, account = policy.worker_config(config, provider)
            adapters.auth(provider, repo)
            version = adapters.version(provider, repo)
            for task in doc["tasks"]:
                for repetition in range(1, doc["repeats"] + 1):
                    remaining = stop - time.monotonic()
                    if remaining < 1:
                        result["state"] = "wall_limit"
                        return result
                    identifier = uuid.uuid4().hex
                    folder = directory / identifier
                    folder.mkdir(mode=0o700)
                    work = folder / "work"
                    if fixture(manifest.parent / task["fixture"], work) != doc["fingerprints"][task["id"]]:
                        raise ValueError("An interview fixture changed after the benchmark was planned")
                    if task["kind"] == "code":
                        claim = processes.run(["git", "init", "-q"], cwd=work)
                        if claim.returncode:
                            raise ValueError("Could not initialize interview fixture")
                    brief = task["prompt"] + ("\n\nReply on exactly four lines beginning COMMITS|PR:, STATUS:, TESTS:, UNSURE:. "
                                               "For STATUS, use exactly done, complete, completed, success, passed, or ok when successful; "
                                               "otherwise state blocked or failed. Use 'none' or 'suite N passed' for TESTS. "
                                               "When running Python self-checks, use python3 -B. Do not publish or spawn agents.")
                    command = adapters.command(choice, work, folder, brief, task["kind"], profile | {"allow_git_metadata": False})
                    if provider != "claude" and profile.get("refresh_quota", True):
                        try:
                            provider_quota.refresh(provider, account)
                        except (OSError, ValueError, subprocess.TimeoutExpired):
                            if not override:
                                raise ValueError("Interview quota refresh failed")
                    readings = attempts.headroom(provider, account, shared, choice["model"])
                    remaining = stop - time.monotonic()
                    if remaining < 1:
                        result["state"] = "wall_limit"
                        return result
                    timeout = min(doc["runtime_seconds"], remaining)
                    entry = {"id": identifier, "task": task["id"], "complexity": task["complexity"],
                             "repetition": repetition, "state": "starting", "cli_version": version, **choice}
                    result["attempts"].append(entry)
                    save(path, result)
                    with reserve(repo, identifier, provider, account, config, shared, readings, override, timeout):
                        started = time.monotonic()
                        state, code = run_worker(command, work, folder, provider, timeout)
                        parsed = adapters.collect(provider, folder)
                    entry.update(state=state, exit_code=code, usage=parsed["usage"], model_resolved=parsed["model"],
                                 elapsed_seconds=time.monotonic() - started)
                    save(path, result)
        result["state"] = "complete"
        return result
    except BaseException:
        result["state"] = "interrupted"
        raise
    finally:
        save(path, result)


def load(repo, run_id):
    simple(run_id, "Interview run ID")
    path = root(repo) / run_id / "run.json"
    if not path.is_file():
        raise ValueError("Unknown interview run")
    return path, read(path)


def listing(repo):
    return [{"id": doc["id"], "suite": doc["suite"], "state": doc["state"], "attempts": len(doc["attempts"])}
            for path in sorted(root(repo).glob("*/run.json")) for doc in [read(path)]]


def grade(repo, run_id, grades_file):
    path, run_data = load(repo, run_id)
    grades = read(grades_file).get("grades")
    if run_data["state"] == "running" or not isinstance(grades, dict):
        raise ValueError("Provide a grades object for a terminal run")
    attempts_by_id = {entry["id"]: entry for entry in run_data["attempts"]}
    for identifier, entry in grades.items():
        if identifier not in attempts_by_id or not isinstance(entry, dict):
            raise ValueError("Grade refers to an unknown attempt")
        score, passed = entry.get("score"), entry.get("mandatory_pass")
        if type(score) not in (int, float) or not 0 <= score <= 1 or type(passed) is not bool:
            raise ValueError("Each grade needs score 0–1 and a boolean mandatory_pass")
        if set(entry) != {"score", "mandatory_pass"}:
            raise ValueError("Grades may contain only score and mandatory_pass")
        attempt = attempts_by_id[identifier]
        if passed and (attempt["state"] != "exited" or attempt.get("exit_code") != 0):
            raise ValueError("An interrupted or failed attempt cannot pass a mandatory check")
    with records.lock(path.parent / "grade.lock"):
        save(path.parent / "grades.json", grades)
    return {"run": run_id, "graded": len(grades)}


def comparison(repo, run_id):
    path, run_data = load(repo, run_id)
    grades_path = path.parent / "grades.json"
    grades = read(grades_path) if grades_path.is_file() else {}
    grouped = {}
    for entry in run_data["attempts"]:
        key = (entry["provider"], entry["model"], entry["effort"], entry["complexity"])
        grouped.setdefault(key, []).append(entry)
    rows = []
    for (provider, model, effort, complexity), entries in sorted(grouped.items()):
        checked = []
        for entry in entries:
            grade = grades.get(entry["id"])
            if grade is not None:
                checked.append(grade)
            elif entry["state"] != "exited" or entry.get("exit_code") != 0:
                checked.append({"score": 0, "mandatory_pass": False})
        n = len(checked)
        successes = sum(entry["mandatory_pass"] for entry in checked)
        elapsed = [entry.get("elapsed_seconds") for entry in entries]
        totals = [(entry.get("usage") or {}).get("total_tokens") for entry in entries]
        def p90(values):
            return sorted(values)[math.ceil(len(values) * 0.9) - 1] if values and None not in values else None

        breakdown = {}
        for token in adapters.TOKEN_FIELDS:
            values = [(entry.get("usage") or {}).get(token) for entry in entries]
            if values and None not in values:
                breakdown[token] = sum(values)
        rows.append({"provider": provider, "model": model, "effort": effort, "complexity": complexity,
                     "attempts": len(entries), "sample_size": n, "mandatory_passes": successes,
                     "resolved_models": sorted({entry["model_resolved"] for entry in entries if entry.get("model_resolved")}),
                     "cli_versions": sorted({entry["cli_version"] for entry in entries if entry.get("cli_version")}),
                     "token_totals": breakdown, "seconds_p90": p90(elapsed), "tokens_p90": p90(totals),
                     "mean_score": sum(item["score"] for item in checked) / n if n else None,
                     "seconds_per_success": sum(elapsed) / successes if successes and n == len(entries) and None not in elapsed else None,
                     "tokens_per_success": sum(totals) / successes if successes and n == len(entries) and None not in totals else None})
    return {"run": run_id, "suite": run_data["suite"], "state": run_data["state"],
            "manifest_sha256": run_data["manifest_sha256"], "rows": rows}


def publish(repo, run_id, version):
    simple(version, "Profile version")
    data = comparison(repo, run_id)
    if data["state"] != "complete" or not data["rows"] or any(row["sample_size"] != row["attempts"] for row in data["rows"]):
        raise ValueError("Publish requires a completed and fully graded interview")
    base = root(repo) / "profiles"
    base.mkdir(mode=0o700, exist_ok=True)
    path = base / f"{version}.json"
    profile = data | {"version": version}
    try:
        save(path, profile, new=True)
    except FileExistsError:
        if read(path) != profile:
            raise ValueError("Published profile versions are immutable")
    return profile


def profile(repo, version):
    simple(version, "Profile version")
    path = root(repo) / "profiles" / f"{version}.json"
    if not path.is_file():
        raise ValueError("Selected interview profile is not published")
    return read(path)


def discover(repo, provider):
    version = adapters.version(provider, repo)
    if provider == "claude":
        return {"provider": provider, "cli_version": version, "source": "Claude /model picker", "models": None}
    if provider == "agy":
        result = processes.run(["agy", "models"], cwd=repo, timeout=20,
                               env=policy.worker_env(provider), inherit=False)
        if result.returncode:
            raise ValueError("Antigravity model discovery failed")
        models = []
        for line in result.stdout.decode(errors="replace").splitlines():
            identifier, tab, label = line.partition("\t")
            if tab and adapters.session_identifier(identifier):
                models.append({"model": identifier, "name": label.strip()})
        return {"provider": provider, "cli_version": version, "source": "agy models", "models": models}
    models, cursors = [], set()
    cursor = None
    with processes.codex_rpc() as client:
        while True:
            params = {"limit": 100} | ({"cursor": cursor} if cursor else {})
            page = client.request("model/list", params)
            for row in page.get("data", []):
                name = row.get("model") or row.get("id")
                if row.get("hidden") is not True and adapters.session_identifier(name):
                    models.append({"model": name, "efforts": [effort["reasoningEffort"]
                                   for effort in row.get("supportedReasoningEfforts", [])
                                   if adapters.session_identifier(effort.get("reasoningEffort"))]})
            cursor = page.get("nextCursor")
            if not cursor:
                break
            if not isinstance(cursor, str) or cursor in cursors or len(cursors) >= 20:
                raise ValueError("Codex returned an invalid or repeated model cursor")
            cursors.add(cursor)
    return {"provider": provider, "cli_version": version, "source": "Codex app-server model/list", "models": models}

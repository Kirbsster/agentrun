"""Project state, validated job plans, routes and versioned briefs."""

import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path, PurePosixPath

PROVIDERS = ("claude", "codex", "agy")
JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
TEXT_FIELDS = ("id", "title", "type", "goal", "milestone", "scope")
LIST_FIELDS = ("depends_on", "may_touch", "leave_alone", "docs", "acceptance", "required_tools")
SCORED_FIELDS = ("scope_size", "ambiguity", "risk", "verifiability", "independence")


def json_text(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def open_state(repo, *, create=False):
    root = Path(repo).resolve()
    directory = root / ".agentrun"
    if directory.is_symlink():
        raise ValueError("Project state directory must not be a symlink")
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
        try:
            with (directory / ".gitignore").open("x", encoding="utf-8") as file:
                file.write("*\n")
        except FileExistsError:
            pass
        fd = os.open(directory / "state.sqlite3", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    path = directory / "state.sqlite3"
    if path.is_symlink():
        raise ValueError("Project state file must not be a symlink")
    if not path.is_file():
        raise ValueError(f"No Agent Runner project at {root}. Run agentrun init first.")
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def init(repo, name):
    from . import policy, records

    root = Path(repo).resolve()
    directory = _state_directory(root)
    with records.lock(directory / "init.lock"):
        config = None if os.path.lexists(directory / "config.json") else policy.DEFAULT_PROJECT
        return _init(root, name, config)


def _state_directory(root):
    directory = root / ".agentrun"
    if directory.is_symlink():
        raise ValueError("Project state directory must not be a symlink")
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def _merge_config(defaults, explicit):
    merged = defaults | explicit
    for key in defaults.keys() & explicit.keys():
        if isinstance(defaults[key], dict) and isinstance(explicit[key], dict):
            merged[key] = _merge_config(defaults[key], explicit[key])
    return merged


def ensure_initialized(repo, name=None):
    """Initialize a manager checkout once or return its existing project identity."""
    from . import claim, policy, records

    root = Path(repo).resolve()
    root = Path(claim.git(root, "rev-parse", "--show-toplevel")).resolve()
    git_dir, common_dir = claim.git(
        root, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir",
    ).splitlines()
    if Path(git_dir).resolve() != Path(common_dir).resolve():
        manager = claim.git(root, "worktree", "list", "--porcelain", "-z").split("\0", 1)[0]
        raise ValueError(f"Cannot initialize a linked worktree. Use the manager checkout at {manager.removeprefix('worktree ')}.")

    directory = _state_directory(root)
    config_path = directory / "config.json"
    state_path = directory / "state.sqlite3"
    with records.lock(directory / "init.lock"):
        if config_path.is_symlink():
            raise ValueError("config.json must not be a symlink")
        if os.path.lexists(state_path):
            with closing(open_state(root)) as db:
                table = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'project'"
                ).fetchone()
                row = db.execute("SELECT name FROM project WHERE singleton = 1").fetchone() if table else None
                if row is not None and config_path.is_file():
                    return {"repo": str(root), "project": row["name"]}

        existing = policy.read(config_path, {})
        seed = _merge_config(policy.DEFAULT_PROJECT, policy.project_defaults())
        if (root / "tests").is_dir() and (
            any((root / marker).is_file() for marker in ("pyproject.toml", "setup.py", "setup.cfg"))
            or any(path.is_file() for path in root.glob("*.py"))
            or any(path.is_file() for path in (root / "tests").glob("*.py"))
        ):
            seed["verification_suggestion"] = {
                "argv": ["python3", "-m", "unittest", "discover", "-s", "tests", "-v"],
            }
        config = seed | existing
        for key in ("workspace", "workers", "routing"):
            if isinstance(seed.get(key), dict) and isinstance(existing.get(key), dict):
                config[key] = _merge_config(seed[key], existing[key])
        return _init(root, root.name if name is None else name, config)


def _init(root, name, config):
    from . import workspace

    with closing(open_state(root, create=True)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS project (singleton INTEGER PRIMARY KEY CHECK(singleton = 1), name TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, spec TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'planned',
                route TEXT
            );
            CREATE TABLE IF NOT EXISTS briefs (
                job_id TEXT NOT NULL REFERENCES jobs(id), version INTEGER NOT NULL,
                content TEXT NOT NULL, digest TEXT NOT NULL,
                PRIMARY KEY (job_id, version)
            );
            CREATE TABLE IF NOT EXISTS route_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL REFERENCES jobs(id),
                route TEXT NOT NULL
            );
        """)
        db.execute("INSERT OR IGNORE INTO project VALUES (1, ?)", (name,))
        if config is not None:
            workspace.atomic(root / ".agentrun/config.json", json.dumps(config, indent=2, allow_nan=False) + "\n")
        return {"repo": str(root), "project": db.execute("SELECT name FROM project").fetchone()[0]}


def validate_job(spec):
    if not isinstance(spec, dict):
        raise ValueError("Job specification must be a JSON object")
    for key in TEXT_FIELDS:
        if not isinstance(spec.get(key), str) or not spec[key].strip():
            raise ValueError(f"{key} must be a nonempty string")
    if not JOB_ID.fullmatch(spec["id"]):
        raise ValueError("Invalid job ID")
    if spec["type"] not in ("code", "design", "investigation", "review"):
        raise ValueError("type must be code, design, investigation or review")

    normalized = dict(spec)
    if "route_pinned" in spec and type(spec["route_pinned"]) is not bool:
        raise ValueError("route_pinned must be a boolean")
    if "auto_dispatch" in spec and type(spec["auto_dispatch"]) is not bool:
        raise ValueError("auto_dispatch must be a boolean")
    if "allow_probes" in spec and (type(spec["allow_probes"]) is not bool or (spec["allow_probes"] and spec["type"] == "code")):
        raise ValueError("allow_probes must be a boolean and may only be enabled for non-code jobs")
    if "orchestration_strategies" in spec:
        strategies = spec["orchestration_strategies"]
        if (spec["type"] != "design" or not isinstance(strategies, list) or len(strategies) < 2
                or any(not isinstance(item, str) or not item.strip() for item in strategies)
                or len({item.strip().casefold() for item in strategies}) != len(strategies)):
            raise ValueError("orchestration_strategies requires a design job with at least two distinct strategies")
    design_pass = spec.get("design_pass", False)
    if type(design_pass) is not bool or (design_pass and spec["type"] != "code"):
        raise ValueError("design_pass must be a boolean and may only be enabled for code jobs")
    if "design_answers" in spec and (
        not design_pass or not isinstance(spec["design_answers"], str) or not spec["design_answers"].strip()
    ):
        raise ValueError("design_answers must be nonempty text for a code job with design_pass enabled")
    for key in LIST_FIELDS:
        values = spec.get(key, [])
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"{key} must be a list of nonempty strings")
        if len(set(values)) != len(values):
            raise ValueError(f"{key} has duplicate entries")
        normalized[key] = values
    for key in ("may_touch", "leave_alone", "docs"):
        for value in normalized[key]:
            path = PurePosixPath(value)
            if path.is_absolute() or not path.parts or ".." in path.parts or "\\" in value or "\0" in value:
                raise ValueError(f"{key} must use repository-relative paths")
            if path.parts[0] in (".git", ".agentrun"):
                raise ValueError(f"{key} cannot include Git metadata or runner state")
    if not normalized["acceptance"]:
        raise ValueError("At least one acceptance check is required")
    if spec["type"] == "code" and not normalized["may_touch"]:
        raise ValueError("Code jobs require may_touch paths")
    for key in ("complexity", *SCORED_FIELDS):
        value = spec.get(key, 3)
        if type(value) is not int or not 1 <= value <= 5:
            raise ValueError(f"{key} must be an integer from 1 to 5")
        normalized[key] = value
    for key, default in (("runtime_seconds", 7200), ("attempt_limit", 4)):
        value = spec.get(key, default)
        if type(value) is not int or value <= 0:
            raise ValueError(f"{key} must be a positive integer")
        normalized[key] = value
    for key in ("token_budget", "escalation_limit"):
        value = spec.get(key)
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"{key} must be a nonnegative integer or null")
    profile = spec.get("verification_profile", "standard")
    if not isinstance(profile, str) or not JOB_ID.fullmatch(profile):
        raise ValueError("Invalid verification_profile")
    normalized["verification_profile"] = profile
    return normalized


def report_probes_enabled(config, spec):
    if spec["type"] == "code":
        return False
    if "allow_probes" in spec:
        return bool(spec["allow_probes"])
    value = config.get("report_probes", False)
    if type(value) is not bool:
        raise ValueError("report_probes must be a boolean")
    return value


def validate_dependencies(graph):
    pending = {}
    dependents = {job_id: [] for job_id in graph}
    for job_id, deps in graph.items():
        for dependency in deps:
            if dependency not in dependents:
                raise ValueError(f"Unknown dependency {dependency} for {job_id}")
            dependents[dependency].append(job_id)
        pending[job_id] = len(deps)
    ready = [job_id for job_id, count in pending.items() if count == 0]
    seen = 0
    while ready:
        seen += 1
        for dependent in dependents[ready.pop()]:
            pending[dependent] -= 1
            if pending[dependent] == 0:
                ready.append(dependent)
    if seen != len(graph):
        raise ValueError("Job graph contains a dependency cycle")


def get_job(db, job_id):
    row = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown job {job_id}")
    return row


AMENDABLE_STATES = ("claimed", "returned", "failed")


def save_job(db, spec, *, replace=False):
    spec = validate_job(spec)
    key = spec["id"]
    with db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT * FROM jobs WHERE id = ?", (key,)).fetchone()
        if existing and existing["spec"] == json_text(spec):
            return {"id": key, "state": existing["state"]}
        if bool(existing) != replace:
            raise ValueError(f"Job {key} {'already exists' if existing else 'does not exist'}")
        if existing and existing["state"] in AMENDABLE_STATES:
            # Amend a claimed job between attempts: the claim, branch and route stay; the next
            # attempt gets a fresh brief. Changing identity or dependencies needs a new job.
            before = json.loads(existing["spec"])
            for field in ("type", "depends_on"):
                if before.get(field) != spec.get(field):
                    raise ValueError(f"A claimed job's {field} cannot be amended")
            db.execute("UPDATE jobs SET spec = ? WHERE id = ?", (json_text(spec), key))
            if existing["route"]:
                save_brief_version(db, key, spec, json.loads(existing["route"]))
            return {"id": key, "state": existing["state"], "amended": True,
                    "scope_changed": before["may_touch"] != spec["may_touch"], "may_touch": spec["may_touch"]}
        if existing and existing["state"] not in ("planned", "briefed"):
            raise ValueError("Only planned, briefed, or claimed jobs between attempts can be edited")
        graph = {
            row["id"]: json.loads(row["spec"])["depends_on"]
            for row in db.execute("SELECT id, spec FROM jobs")
        }
        graph[key] = spec["depends_on"]
        validate_dependencies(graph)
        db.execute("""
            INSERT INTO jobs (id, spec) VALUES (?, ?)
            ON CONFLICT(id) DO UPDATE SET spec = excluded.spec, state = 'planned'
        """, (key, json_text(spec)))
    return {"id": key, "state": "planned"}


def remove_job(db, job_id):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = get_job(db, job_id)
        if row["state"] in ("merged", "accepted"):
            raise ValueError("Cannot remove a completed job")
        if row["state"] not in ("planned", "briefed"):
            raise ValueError("Unclaim the job before removing it from the plan")
        tables = {
            item["name"]
            for item in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if "job_claims" in tables and db.execute("SELECT 1 FROM job_claims WHERE job_id = ?", (job_id,)).fetchone():
            raise ValueError("Unclaim the job before removing it from the plan")
        dependents = [
            other["id"]
            for other in db.execute("SELECT id, spec FROM jobs WHERE id != ? ORDER BY id", (job_id,))
            if job_id in json.loads(other["spec"]).get("depends_on", [])
        ]
        if dependents:
            raise ValueError(f"Job {job_id} is required by {', '.join(dependents)}")
        for table, column in (
            ("dispatch_queue", "job"),
            ("auto_dispatch", "job"),
            ("merge_queue", "job"),
            ("verification", "job"),
            ("route_history", "job_id"),
            ("briefs", "job_id"),
        ):
            if table in tables:
                db.execute(f"DELETE FROM {table} WHERE {column} = ?", (job_id,))
        db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    return {"id": job_id, "removed": True}


def _schema_prefix(schema):
    if schema == "":
        return ""
    if schema == "project":
        return "project."
    raise ValueError(f"Unsupported schema {schema}")


def ensure_route_history(db, *, schema=""):
    prefix = _schema_prefix(schema)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS {prefix}route_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL REFERENCES jobs(id),
            route TEXT NOT NULL
        )
    """)


def record_route(db, job_id, selection, *, previous=None, schema=""):
    prefix = _schema_prefix(schema)
    existing = db.execute(
        f"SELECT 1 FROM {prefix}route_history WHERE job_id = ? LIMIT 1",
        (job_id,),
    ).fetchone()
    if existing is None and previous is not None:
        db.execute(f"INSERT INTO {prefix}route_history (job_id, route) VALUES (?, ?)",
                   (job_id, json_text(previous)))
    db.execute(f"INSERT INTO {prefix}route_history (job_id, route) VALUES (?, ?)",
               (job_id, json_text(selection)))
    db.execute(f"UPDATE {prefix}jobs SET route = ? WHERE id = ?",
               (json_text(selection), job_id))


def route_history(db, job_id):
    has_table = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'route_history'"
    ).fetchone()
    if has_table is not None:
        rows = db.execute(
            "SELECT route FROM route_history WHERE job_id = ? ORDER BY id",
            (job_id,),
        ).fetchall()
        if rows:
            return [json.loads(row["route"]) for row in rows]
    row = db.execute("SELECT route FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return [json.loads(row["route"])] if row and row["route"] else []


def validate_model_effort(provider, model, effort):
    """Refuse pairs a provider is known to reject, before a claim locks them in."""
    if provider == "agy":
        tier = re.search(r"-(low|medium|high)$", model)
        if tier and tier.group(1) != effort:
            raise ValueError(f"Antigravity model {model} runs only at effort {tier.group(1)}, not {effort}")
    if effort not in ("low", "medium", "high", "xhigh", "max", "minimal"):
        raise ValueError(f"Unknown effort {effort!r}")


ROUTABLE_STATES = ("planned", "briefed", "claimed", "returned", "failed")


def route(db, job_id, provider, model, effort, reason, *, pin=False):
    if provider not in PROVIDERS or not MODEL_ID.fullmatch(model) or not JOB_ID.fullmatch(effort):
        raise ValueError("Provider, model and effort must be nonempty identifiers")
    if not reason.strip():
        raise ValueError("Route reason is required")
    validate_model_effort(provider, model, effort)
    selection = {"provider": provider, "model": model, "effort": effort,
                 "reason": reason, "source": "manager_selection"}
    ensure_route_history(db)
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = get_job(db, job_id)
        # A claimed job may change provider between attempts; only a live attempt locks it.
        if row["state"] not in ROUTABLE_STATES:
            raise ValueError("Job route is locked while an attempt is active or the job is finished")
        if pin or json.loads(row["spec"]).get("route_pinned"):
            selection["pinned"] = True
        if row["route"] != json_text(selection):
            previous = json.loads(row["route"]) if row["route"] else None
            record_route(db, job_id, selection, previous=previous)
            if row["state"] in ("planned", "briefed"):
                db.execute("UPDATE jobs SET state = 'planned' WHERE id = ?", (job_id,))
    return {"id": job_id, **selection}


def render_brief(job_id, spec, selection):
    docs = ", ".join(spec["docs"]) or "(none specified)"
    output = [
        f"# {job_id} · {spec['title']}",
        f"Objective: {spec['goal']}",
        f"Scope: {spec['scope']}",
        f"Read applicable repository rules and: {docs}",
        "Update every call site within approved ownership. Request a scope amendment if a caller is outside it.",
        "Do not change shared documentation unless it appears in may-touch.",
        "Keep outputs job-local. Do not publish, merge, or launch additional agents.",
    ]
    if selection is None:
        output.append("Worker: chosen at dispatch")
    else:
        output.append(f"Worker: {selection['provider']} / {selection['model']} / {selection['effort']}")
    if spec["required_tools"]:
        output.append("Required tools: " + ", ".join(spec["required_tools"]))
    if spec["type"] != "code":
        output.append("Report-only job. Produce the requested report without modifying the target repository.")
    if spec["type"] == "design":
        output.append("In report.md, describe the options, tradeoffs, recommendation, and questions still open for the human.")
    if spec.get("orchestration_strategies"):
        output.extend([
            "", "## Orchestration strategy interview",
            "Compare each strategy against the same job scope and acceptance checks.",
            "For each, describe ownership, handoffs, parallelism, verification, recovery, and expected time and token use.",
            "Label estimates and state what evidence would change the recommendation.",
            "Return a comparison and a proposed pilot in report.md. Do not execute the strategies.",
            *[f"- {item}" for item in spec["orchestration_strategies"]],
        ])
    if spec.get("design_pass"):
        output.extend(["", "## Human design answers (verbatim)", spec["design_answers"]])
    output.extend(["", "## May touch", *[f"- {item}" for item in spec["may_touch"]]])
    output.extend(["", "## Leave alone", *[f"- {item}" for item in spec["leave_alone"]]])
    if spec["type"] == "code":
        output.extend([
            "", "## Scope rules",
            "- You may read any file in the repository.",
            "- Change only the paths listed under May touch.",
            "- Never edit any path listed under Leave alone, even for small or helpful fixes.",
            "- If the job seems to need a change outside May touch, do not make it: finish everything you can inside scope, commit it, and describe the needed change under UNSURE.",
            "- Tests or commands that cannot run in your sandbox (for example network or local sockets) are not blockers: commit your work and list them under UNSURE, because the runner reruns the full suite outside the sandbox.",
            "- Always commit completed in-scope work before replying.",
            "- Reply STATUS blocked or failed only when the acceptance checks cannot be met inside scope at all.",
        ])
    else:
        output.extend([
            "", "## Scope rules",
            "- You may read any file in the repository, without modifying repository files.",
            "- Never edit any path listed under Leave alone, even for small or helpful fixes.",
            "- If the job seems to need a change or access outside scope, do not modify repository files: finish everything you can in report.md and describe what is needed under UNSURE.",
            "- Tests or commands that cannot run in your sandbox (for example network or local sockets) are not blockers: finish report.md and list them under UNSURE.",
            "- Reply STATUS blocked or failed only when the acceptance checks cannot be met inside scope at all.",
        ])
    output.extend(["", "## Acceptance checks", *[f"- {item}" for item in spec["acceptance"]]])
    output.extend([
        "", "End your reply with these four field lines:",
        "COMMITS|PR: commit IDs, PR reference, or none",
        "STATUS: exactly one of done, complete, completed, success, passed, or ok when successful; otherwise state blocked or failed",
        "TESTS: suite N passed [M failed] [K skipped]; other-suite N passed, or none",
        "UNSURE: unresolved issues on one line, or none",
        "When running Python self-checks, use python3 -B to avoid leaving bytecode caches in the worktree.",
    ])
    return "\n".join(output) + "\n"


def save_brief_version(db, job_id, spec, selection, *, schema=""):
    prefix = _schema_prefix(schema)
    content = render_brief(job_id, spec, selection)
    digest = hashlib.sha256(content.encode()).hexdigest()
    previous = db.execute(
        f"SELECT version, digest FROM {prefix}briefs WHERE job_id = ? ORDER BY version DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    if previous and previous["digest"] == digest:
        version = previous["version"]
    else:
        version = previous["version"] + 1 if previous else 1
        db.execute(f"INSERT INTO {prefix}briefs VALUES (?, ?, ?, ?)", (job_id, version, content, digest))
    return {"version": version, "sha256": digest, "content": content}


def validate_brief_design(db, spec, *, schema=""):
    if not spec.get("design_pass"):
        return
    prefix = _schema_prefix(schema)
    dependencies = [db.execute(f"SELECT spec, state FROM {prefix}jobs WHERE id = ?", (key,)).fetchone()
                    for key in spec["depends_on"]]
    designs = [item for item in dependencies if json.loads(item["spec"])["type"] == "design"]
    if not designs or any(item["state"] != "accepted" for item in designs):
        raise ValueError("Accept the build's design job dependencies before briefing it")
    if not spec.get("design_answers"):
        raise ValueError("Record the human's design answers in design_answers before briefing the build")


def brief(db, job_id, *, show=False):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = get_job(db, job_id)
        if row["state"] not in ("planned", "briefed"):
            raise ValueError("Job must be planned or briefed")
        spec = json.loads(row["spec"])
        selection = json.loads(row["route"]) if row["route"] else None
        validate_brief_design(db, spec)
        saved = save_brief_version(db, job_id, spec, selection)
        db.execute("UPDATE jobs SET state = 'briefed' WHERE id = ?", (job_id,))
    result = {"id": job_id, "state": "briefed", "version": saved["version"], "sha256": saved["sha256"]}
    if show:
        result["content"] = saved["content"]
    return result


def status(db):
    jobs = []
    claim_table = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'job_claims'").fetchone()
    claims = {} if claim_table is None else {
        row["job_id"]: json.loads(row["details"])
        for row in db.execute("SELECT job_id, details FROM job_claims")
    }
    completion_table = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'completions'").fetchone()
    completions = {} if completion_table is None else {
        row["job"]: json.loads(row["details"])
        for row in db.execute("SELECT job, details FROM completions")
    }
    for row in db.execute("SELECT * FROM jobs ORDER BY id"):
        selection = json.loads(row["route"]) if row["route"] else None
        confirmation = selection.get("confirmation", {}) if selection else {}
        jobs.append({
            "id": row["id"], "state": row["state"],
            "spec": json.loads(row["spec"]),
            "route": selection,
            "placeholder_route": confirmation.get("placeholder_route", selection),
            "confirmed_route": confirmation.get("confirmed_route"),
            "confirmation_reason": confirmation.get("reason"),
            "claim": claims.get(row["id"]),
            "completion": completions.get(row["id"]),
        })
    return {"project": db.execute("SELECT name FROM project").fetchone()[0], "jobs": jobs}

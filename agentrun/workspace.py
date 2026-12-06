"""Allowlisted static workspace and private artifact hand-off."""

import hashlib
import html
import json
import os
import re
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import attempts, feedback, policy, project, provider_quota, quota, records


GITHUB_PR = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[0-9]+")
QUOTA_THRESHOLDS = (
    "soft_used_percentage", "hard_used_percentage", "claude_manager_reserve_percentage",
)


def directory(repo):
    path = Path(repo) / ".agentrun/workspace"
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Workspace directory must not be a symlink")
    return path


def atomic(path, content):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def label(value, default="", limit=240):
    return "".join(c for c in value if c.isprintable())[:limit] if isinstance(value, str) else default


def read_settings(repo):
    config = policy.settings(repo)["workspace"]
    if not isinstance(config, dict):
        raise ValueError("Workspace configuration must be an object")
    return config


def state(repo, config):
    public = config.get("public_jobs", {})
    public = public if isinstance(public, dict) else {}
    designs = config.get("designs", {})
    designs = designs if isinstance(designs, dict) else {}
    milestones = config.get("milestones", {})
    milestones = milestones if isinstance(milestones, dict) else {}

    with closing(project.open_state(repo)) as db:
        status = project.status(db)
        completion_dates = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'completions' AND type = 'table'").fetchone():
            for row in db.execute("SELECT job, details FROM completions"):
                details = json.loads(row["details"])
                timestamp = details.get("merged_at") or details.get("accepted_at")
                if isinstance(timestamp, str):
                    try:
                        recorded = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                        if recorded.tzinfo is not None:
                            completion_dates[row["job"]] = recorded.astimezone(timezone.utc).date().isoformat()
                    except ValueError:
                        continue
        outstanding_feedback = feedback.items(db)
        verification = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'verification' AND type = 'table'").fetchone():
            verification = {row["job"]: json.loads(row["report"]) for row in db.execute("SELECT * FROM verification")}
    active = {}
    issues = []
    jobs = []
    milestone_counts = {}
    milestone_dates = {}
    workers = attempts.workers(repo)
    latest = {}
    for event in workers:
        latest.setdefault(event["job"], event)
        if event["state"] in attempts.ACTIVE:
            active[event["job"]] = {"provider": event["provider"], "state": event["state"],
                                    "started_at": event["created"]}
    with closing(attempts.connect()) as shared:
        for job in status["jobs"]:
            key = job["id"]
            approved = public.get(key, {})
            approved = approved if isinstance(approved, dict) else {}
            rows = list(shared.execute(
                "SELECT created, finished, result, profile FROM attempts WHERE repo = ? AND job = ? "
                "ORDER BY created, id", (str(repo), key),
            ))
            row = rows[-1] if rows else None
            result = json.loads(row["result"]) if row is not None and row["result"] else {}
            measurements = []
            for attempt in rows:
                collected = json.loads(attempt["result"]) if attempt["result"] else {}
                total = (collected.get("usage") or {}).get("total_tokens")
                measurements.append({
                    "mode": json.loads(attempt["profile"]).get("mode", "dispatch"),
                    "reported_tokens": total,
                    "elapsed_seconds": (max(0, attempt["finished"] - attempt["created"])
                                        if attempt["finished"] is not None else None),
                })
            selection = job["route"] or {}
            review = job.get("claim") or {}
            pr = (review.get("pr") or {}).get("url")
            pr = pr if isinstance(pr, str) and GITHUB_PR.fullmatch(pr) else None
            milestone = job["spec"]["milestone"]
            if milestone in milestones:
                count = milestone_counts.setdefault(milestone, {"title": label(milestones[milestone]),
                                                               "total": 0, "complete": 0})
                count["total"] += 1
                count["complete"] += job["state"] in ("merged", "accepted")
                if job["state"] in ("merged", "accepted") and key in completion_dates:
                    dates = milestone_dates.setdefault(milestone, {})
                    day = completion_dates[key]
                    dates[day] = dates.get(day, 0) + 1
            jobs.append({
                "id": key, "title": label(approved.get("title"), key),
                "summary": label(approved.get("summary")),
                "state": job["state"], "pr": pr, "provider": selection.get("provider"),
                "model": selection.get("model"), "depends_on": job["spec"]["depends_on"],
                "usage": result.get("usage"), "attempt_state": (latest.get(key) or {}).get("state"),
                "attempt_measurements": measurements,
            })
            if job["state"] in ("failed", "claiming") or (latest.get(key) or {}).get("state") in (
                "cancelled", "timed_out", "interrupted", "launch_failed",
            ):
                issues.append({"id": f"issue-{key}", "job": key, "state": job["state"],
                               "attempt_state": (latest.get(key) or {}).get("state")})
            if job["state"] == "ready":
                issues.append({"id": f"issue-{key}-merge", "job": key, "state": "awaiting human merge",
                               "attempt_state": None})
            if (latest.get(key) or {}).get("needs_external_confirmation"):
                issues.append({"id": f"issue-{key}-handoff", "job": key,
                               "state": "external Claude session needs confirmation", "attempt_state": None})
            checks = verification.get(key)
            if checks and job["state"] not in ("merged", "accepted"):
                if checks["status"] != "pass":
                    issues.append({"id": f"issue-{key}-verification", "job": key,
                                   "state": "verification failed", "attempt_state": None})
                if any(test["status"] == "flake" for test in checks["tests"]):
                    issues.append({"id": f"issue-{key}-flake", "job": key,
                                   "state": "known flake observed", "attempt_state": None})

    shared_policy = policy.shared()
    quota_rows = {}
    workers_config = policy.settings(repo).get("workers")
    if isinstance(workers_config, dict):
        for provider, entry in workers_config.items():
            if provider not in project.PROVIDERS or not isinstance(entry, dict):
                continue
            account = entry.get("account", "default")
            max_age = policy.count(shared_policy, "quota_max_age_seconds")
            report = quota.status(account, max_age) if provider == "claude" else provider_quota.status(provider, account, max_age)
            quota_rows[provider] = [
                {key: window[key] for key in (
                    "window", "pool", "status", "used_percentage", "resets_at", "window_minutes",
                ) if key in window}
                for window in report["windows"]
            ]

    output_designs = []
    for key, design in designs.items():
        if project.JOB_ID.fullmatch(key) and isinstance(design, dict) and design.get("approved") is True:
            output_designs.append({"id": f"design-{key}", "title": label(design.get("title"), key),
                                   "summary": label(design.get("summary"), limit=1000)})
    for key, count in milestone_counts.items():
        dates = milestone_dates.get(key, {})
        count["undated_completions"] = count["complete"] - sum(dates.values())
        remaining = count["total"]
        count["burndown"] = []
        for day, completed in sorted(dates.items()):
            remaining -= completed
            count["burndown"].append({"date": day, "remaining": remaining})
    return {
        "title": label(config.get("title"), "Agent Runner"), "jobs": jobs, "workers": active,
        "issues": issues, "quota": quota_rows, "designs": output_designs,
        "quota_thresholds": {key: policy.percentage(shared_policy, key) for key in QUOTA_THRESHOLDS},
        "milestones": list(milestone_counts.values()),
        "complete": sum(job["state"] in ("merged", "accepted") for job in jobs),
        "metrics": records.workspace_summary(repo),
        "feedback_open": len(outstanding_feedback),
    }


def snapshot(repo):
    path = directory(repo)
    with records.lock(path / "workspace.lock"):
        data = state(repo, read_settings(repo))
        atomic(path / "state.json", project.json_text(data) + "\n")
    return data


def quota_window(provider, windows, index):
    if provider == "claude":
        return next((row for row in windows if row.get("window") == quota.WINDOWS[index]), {})
    if provider == "agy":
        pool = ("gemini-5h", "gemini-weekly")[index]
        return next((row for row in windows if row.get("pool") == pool), {})

    minutes = (300, 10080)[index]
    name = ("primary", "secondary")[index]
    exact = [row for row in windows if row.get("window_minutes") == minutes]
    fallback = [row for row in windows if row.get("window") == name
                and row.get("window_minutes") not in (300, 10080)]
    return min(exact or fallback, key=lambda row: row.get("pool") not in ("codex", "default"), default={})


def quota_reading(row):
    status = row.get("status", "unknown")
    used = row.get("used_percentage")
    if status not in ("observed", "stale", "expired", "disabled", "unknown"):
        status = "unknown"
    if status in ("disabled", "unknown") or not provider_quota.valid_percentage(used):
        used = None
        if status == "observed":
            status = "unknown"
    reset = "Reset unknown"
    stamp = row.get("resets_at")
    if type(stamp) is int and stamp > 0:
        try:
            instant = datetime.fromtimestamp(stamp, timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
        else:
            reset = f'Resets <time datetime="{instant.isoformat()}">{instant:%Y-%m-%d %H:%M UTC}</time>'
    return status, used, reset


def quota_bar(name, row, soft, hard, reserve):
    status, used, reset = quota_reading(row)
    level = fill = caption = ""
    amount = "—% used"
    if used is not None:
        amount = f"{used:g}% used"
        if used >= hard:
            level, caption = "hard", "Hard limit"
        elif used >= soft:
            level, caption = "soft", "Soft limit"
        else:
            level, caption = "below-soft", "Below soft limit"
        if reserve is not None and used >= reserve:
            caption += " · Manager reserve reached"
        fill = f'<span class="quota-fill" style="width:{used:g}%"></span>'
        caption = f'<span class="quota-level">{caption}</span>'

    markers = [("soft", soft), ("hard", hard)]
    if reserve is not None:
        markers.append(("reserve", reserve))
    ticks = "".join(f'<span class="quota-marker marker-{kind}" style="--position:{value:g}%"></span>'
                    for kind, value in markers)
    return (
        f'<div class="quota-window"><h3>{name}</h3>'
        f'<div class="quota-track {status}{f" {level}" if level else ""}" aria-hidden="true">{fill}{ticks}</div>'
        f'<div class="quota-values"><strong>{amount}</strong>{caption}</div>'
        f'<div class="quota-meta"><span class="quota-status {status}">{status.title()}</span> {reset}</div>'
        '</div>'
    )


def render_quota(data):
    thresholds = policy.DEFAULT_SHARED | data.get("quota_thresholds", {})
    soft, hard, manager = (policy.percentage(thresholds, key) for key in QUOTA_THRESHOLDS)
    panels = []
    for provider, name in (("codex", "Codex"), ("claude", "Claude"), ("agy", "Antigravity")):
        windows = data["quota"].get(provider, [])
        short, weekly = (quota_window(provider, windows, index) for index in range(2))
        reserve = 100 - manager if provider == "claude" else None
        bars = quota_bar("5-hour", short, soft, hard, reserve) + quota_bar("Weekly", weekly, soft, hard, reserve)
        extra = []
        if provider in ("codex", "agy"):
            for row in windows:
                if row is short or row is weekly:
                    continue
                pool = row.get("pool") or ""
                window = row.get("window") or ""
                name_parts = (pool, window) if provider == "codex" else (pool or window,)
                label = html.escape(" · ".join(filter(None, name_parts)))
                status, used, reset = quota_reading(row)
                amount = f"{used:g}% used · " if used is not None else ""
                extra.append(f'<li><strong>{label}</strong> · {amount}{status.title()} · {reset}</li>')
        pools = f'<ul class="quota-extra" aria-label="Other quota pools">{"".join(extra)}</ul>' if extra else ""
        reserve_key = (f'<span class="key key-reserve">Manager reserve {reserve:g}%</span>'
                       if reserve is not None else "")
        panels.append(
            f'<article class="panel quota-panel" id="quota-{provider}"><h2>{name}</h2>{bars}'
            f'<div class="quota-key"><span class="key key-soft">Soft {soft:g}%</span>'
            f'<span class="key key-hard">Hard {hard:g}%</span>{reserve_key}</div>{pools}</article>'
        )
    return '<section aria-label="Quota"><div class="quota-grid">' + "".join(panels) + '</div></section>'


WORKSPACE_STYLE = """
:root {
  color-scheme: light dark;
  font-family: system-ui, sans-serif;
  --page: #edf3f1;
  --panel: #fff;
  --surface: #f2f6f5;
  --text: #152923;
  --muted: #425b53;
  --border: #a5b8b0;
  --track: #e0e9e5;
  --accent: #086954;
  --soft: #9b5b09;
  --hard: #ac3345;
  --tick-halo: #fff;
  --mono: ui-monospace, "Cascadia Mono", Consolas, monospace;
}
@media (prefers-color-scheme: dark) {
  :root {
    --page: #101917;
    --panel: #192622;
    --surface: #202f2a;
    --text: #e6f3ef;
    --muted: #b3c9c0;
    --border: #516b61;
    --track: #344b42;
    --accent: #59d9b2;
    --soft: #f1b964;
    --hard: #ff8e9d;
    --tick-halo: #15211d;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page); color: var(--text); line-height: 1.5; }
main { max-width: 76rem; margin: auto; padding: clamp(1rem, 3vw, 2.5rem); overflow-wrap: anywhere; }
h1, h2 { font-family: var(--mono); letter-spacing: -.035em; line-height: 1.2; }
h1 { font-size: clamp(2rem, 5vw, 3.25rem); margin: 0 0 1.25rem; }
h2 { font-size: 1.25rem; margin: 0 0 .85rem; }
h3 { font-size: 1rem; margin: 0 0 .45rem; }
p { margin: .5rem 0; }
ul { padding-inline-start: 1.3rem; margin: .5rem 0; }
li + li { margin-top: .35rem; }
a { color: var(--accent); }
:focus-visible, :target { outline: 2px solid var(--accent); outline-offset: 3px; }

.quota-grid, .workspace-grid, .workspace-sidebar { display: grid; gap: 1rem; }
.quota-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
.workspace-grid { grid-template-columns: minmax(0, 3fr) minmax(0, 2fr); align-items: start; }
.panel { background: var(--panel); border: 1px solid var(--border); border-radius: .65rem; padding: 1rem; }
.quota-panel { border-top: 3px solid var(--accent); }
.quota-window + .quota-window { margin-top: 1rem; }
.quota-track {
  --fill: var(--accent);
  position: relative;
  height: .85rem;
  margin: 0 1px .5rem;
  background: var(--track);
  border: 1px solid var(--border);
  border-radius: .2rem;
}
.quota-fill { display: block; height: 100%; background: var(--fill); border-radius: .12rem; }
.quota-track.soft { --fill: var(--soft); }
.quota-track.hard { --fill: var(--hard); }
.quota-track.stale .quota-fill, .quota-track.expired .quota-fill {
  background: repeating-linear-gradient(135deg, var(--fill) 0 2px, var(--track) 2px 6px);
}
.quota-track.expired { border-style: dashed; }
.quota-track.disabled, .quota-track.unknown { background: none; }
.quota-track.disabled { border-style: dashed; }
.quota-track.unknown { border-style: dotted; }
.quota-marker {
  position: absolute;
  top: -2px;
  bottom: -2px;
  left: clamp(1px, var(--position), calc(100% - 1px));
  transform: translateX(-50%);
}
.marker-soft, .marker-hard { filter: drop-shadow(1px 0 var(--tick-halo)); }
.marker-soft { border-left: 2px dashed var(--text); z-index: 1; }
.marker-hard { border-left: 2px solid var(--text); }
.marker-hard { top: 2px; }
.marker-reserve {
  top: auto;
  bottom: -4px;
  border: 4px solid transparent;
  border-top: 0;
  border-bottom-color: var(--text);
  filter: drop-shadow(0 -1px var(--tick-halo));
}
.quota-meta, .quota-values, .quota-key { display: flex; flex-wrap: wrap; align-items: baseline; gap: .25rem .55rem; }
.quota-meta, .quota-key, .quota-level, .quota-extra { font-size: .875rem; color: var(--muted); }
.quota-values strong { font-family: var(--mono); font-size: 1.1rem; }
.quota-status { color: var(--text); font-weight: 650; }
.quota-status.observed { color: var(--accent); }
.quota-status:not(.observed) { border-bottom: 1px dashed currentColor; }
.quota-key, .quota-extra { border-top: 1px solid var(--border); margin: .85rem 0 0; padding: .6rem 0 0; }
.quota-extra { list-style: none; }
.key::before { content: ""; display: inline-block; height: .7rem; margin-right: .3rem; }
.key-soft::before { border-left: 2px dashed currentColor; }
.key-hard::before { border-left: 2px solid currentColor; }
.key-reserve::before {
  height: 0;
  border: 4px solid transparent;
  border-top: 0;
  border-bottom-color: currentColor;
}

.progress, .designs { margin: 1rem 0; }
.progress h3 { margin-top: 1rem; }
progress, meter { accent-color: var(--accent); max-width: 100%; }
progress { display: block; width: 100%; height: .8rem; }
details { margin: .6rem 0; padding: 0 .75rem; border: 1px solid var(--border); border-radius: .35rem; background: var(--surface); }
summary { min-height: 2.75rem; padding: .55rem 0; cursor: pointer; font-weight: 650; }
small { display: block; font-size: .875rem; font-weight: normal; color: var(--muted); }
.details-body { padding: .25rem 0 .65rem; border-top: 1px solid var(--border); }
@media (max-width: 52rem) {
  .quota-grid, .workspace-grid { grid-template-columns: minmax(0, 1fr); }
}
"""


def render(data):
    escape = html.escape
    def attempt_chart(attempts, key, heading, format_value):
        maximum = max((attempt[key] for attempt in attempts if attempt[key] is not None), default=0) or 1
        bars = []
        for index, attempt in enumerate(attempts, 1):
            value = attempt[key]
            name = escape(f"Attempt {index} · {attempt['mode']}")
            meter = (f'<meter min="0" max="{maximum}" value="{value}" aria-label="{name}"></meter>'
                     if value is not None else "")
            caption = format_value(value) if value is not None else "Unknown"
            bars.append(f"<li>{name} · {caption} {meter}</li>")
        return f"<h4>{heading}</h4><ul>{''.join(bars)}</ul>"

    cards = []
    for job in data["jobs"]:
        url = job["pr"]
        pr = f'<a href="{escape(url)}">Pull request</a>' if isinstance(url, str) and GITHUB_PR.fullmatch(url) else ""
        dependencies = " · requires " + ", ".join(job["depends_on"]) if job["depends_on"] else ""
        activity = " · " + job["attempt_state"] if job["attempt_state"] else ""
        provider = escape(" / ".join(str(job[key]) for key in ("provider", "model") if job[key]))
        tokens = job["usage"]
        usage = " · ".join(f"{name.replace('_', ' ')} {value}" for name, value in sorted(tokens.items())) if tokens else "Token usage unknown"
        history = job.get("attempt_measurements", [])
        charts = ""
        if history:
            charts = (
                attempt_chart(history, "reported_tokens", "Provider-reported tokens", lambda value: f"{value:,}")
                + "<p>Follow-up totals can include earlier turns in the same session.</p>"
                + attempt_chart(history, "elapsed_seconds", "Elapsed time", lambda value: f"{value:,.1f} s")
            )
        summary = f'<p>{escape(job["summary"])}</p>' if job["summary"] else ""
        route = f'<p>{provider}</p>' if provider else ""
        cards.append(
            f'<details id="job-{escape(job["id"])}"><summary>{escape(job["title"])}'
            f'<small>{escape(job["state"] + activity + dependencies)}</small></summary>'
            f'<div class="details-body">{summary}{route}<p>{escape(usage)}</p>{pr}{charts}</div></details>'
        )
    def items(values):
        return "<ul>" + "".join(f"<li>{value}</li>" for value in values) + "</ul>" if values else "<p>None</p>"
    workers = items([escape(f"{job} · {item['provider']} · {item['state']}") for job, item in data["workers"].items()])
    issues = "".join(f'<p id="{escape(issue["id"])}">{escape(issue["job"])} · '
                     f'{escape(issue["attempt_state"] or issue["state"])}</p>' for issue in data["issues"])
    milestone_rows = []
    for item in data["milestones"]:
        title = escape(f"{item['title']} · {item['complete']} / {item['total']}")
        points = item.get("burndown", [])
        undated = item.get("undated_completions", 0)
        if points or undated:
            history = [escape(f"{point['date']} · {point['remaining']} remaining after dated completions")
                       for point in points]
            if undated:
                history.append(f"{undated} completions have no recorded date")
            title = f"<details><summary>{title}</summary>{items(history)}</details>"
        milestone_rows.append(title)
    milestone = f"<h3>Milestones</h3>{items(milestone_rows)}" if milestone_rows else ""
    designs = "".join(f'<details id="{escape(design["id"])}"><summary>{escape(design["title"])}</summary>'
                      f'<p>{escape(design["summary"])}</p></details>' for design in data["designs"])
    title = escape(data["title"])
    metrics = data["metrics"]
    percent = round(100 * data["complete"] / len(data["jobs"])) if data["jobs"] else 0
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{title}</title>
<style>{WORKSPACE_STYLE}</style>
</head>
<body>
<main>
<h1>{title}</h1>
{render_quota(data)}
<section class="panel progress">
<h2>Progress</h2>
<p>{data["complete"]} of {len(data["jobs"])} jobs complete · {percent}%</p>
<progress max="100" value="{percent}" aria-label="Jobs complete"></progress>
{milestone}
</section>
<div class="workspace-grid">
<section class="panel">
<h2>Jobs</h2>
{"".join(cards) or "<p>No jobs planned</p>"}
</section>
<div class="workspace-sidebar">
<section class="panel"><h2>Active workers</h2>{workers}</section>
<section class="panel"><h2>Issues</h2>{issues or "<p>None</p>"}
<p>{data.get("feedback_open", 0)} artifact comments to review</p>
</section>
<section class="panel">
<h2>Metrics</h2>
<p>{metrics["verified_on_first_check"]} of {metrics["jobs_checked"]} jobs passed their first verification.</p>
<p>{metrics["attempts_with_reported_usage"]} attempts reported usage · {metrics["lessons"]} lessons</p>
<p>Manager usage unknown</p>
</section>
</div>
</div>
{('<section class="panel designs"><h2>Designs</h2>' + designs + '</section>') if designs else ""}
</main>
</body>
</html>
"""


def build(repo, *, data=None):
    data = snapshot(repo) if data is None else data
    path = directory(repo) / "index.html"
    content = render(data)
    atomic(path, content)
    return {"file": str(path), "sha256": hashlib.sha256(content.encode()).hexdigest()}


def publish(repo, args):
    root = directory(repo)
    with records.lock(root / "publish.lock"):
        data = snapshot(repo)
        built = build(repo, data=data)
        receipt = root / "published.json"
        previous = json.loads(receipt.read_text(encoding="utf-8")) if receipt.is_file() else {}
        if args.record_slug is not None or args.record_version is not None or args.record_hash is not None:
            if not all((args.record_slug, args.record_version, args.record_hash, args.private_confirmed)):
                raise ValueError("Record the artifact slug, version, hash, and confirmed private visibility together")
            if not re.fullmatch(r"[A-Za-z0-9._/-]{1,160}", args.record_slug) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", args.record_version):
                raise ValueError("Artifact slug or version is invalid")
            if args.record_hash != built["sha256"]:
                raise ValueError("Artifact hash differs from the current snapshot")
            previous = {"slug": args.record_slug, "version": args.record_version,
                        "sha256": args.record_hash, "published_at": time.time()}
            anchors = [f"job-{job['id']}" for job in data["jobs"]]
            anchors += [item["id"] for key in ("issues", "designs") for item in data[key]]
            with closing(project.open_state(repo)) as db, db:
                feedback.record_publication(db, args.record_slug, args.record_version, built["sha256"], anchors)
            atomic(receipt, project.json_text(previous) + "\n")
        changed = previous.get("sha256") != built["sha256"]
        interval = read_settings(repo).get("publish_interval_seconds", 300)
        if type(interval) is not int or interval < 0:
            raise ValueError("publish_interval_seconds must be a nonnegative integer")
        due = changed and time.time() >= previous.get("published_at", 0) + interval
        return built | {"changed": changed, "due": due, "previous": previous}


def serve(repo, port):
    extra_hosts = read_settings(repo).get("allowed_hosts", [])
    if not isinstance(extra_hosts, list) or any(
        not isinstance(host, str) or not host for host in extra_hosts
    ):
        raise ValueError("workspace.allowed_hosts must be a list of nonempty hostnames")
    allowed_hosts = {"127.0.0.1", "localhost", *extra_hosts}
    build(repo)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/", "/index.html"):
                self.send_error(404)
                return
            host = self.headers.get("Host", "").split(":", 1)[0]
            if host not in allowed_hosts:
                self.send_error(403)
                return
            try:
                body = render(state(repo, read_settings(repo))).encode()
            except Exception:
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass

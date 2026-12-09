"""Allowlisted static workspace and private artifact hand-off."""

import hashlib
import html
import json
import os
import re
import selectors
import tempfile
import threading
import time
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import adapters, attempts, feedback, policy, project, provider_quota, quota, records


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


TOKEN_SEGMENTS = (
    ("fresh_input", "Fresh input"), ("cached_input", "Cached input"),
    ("cache_write", "Cache write"), ("output", "Output excluding reasoning"),
    ("reasoning", "Reasoning / thinking"),
)


def normalized_usage(value):
    raw = adapters.tokens(value) or {}
    included_cache = raw.get("cached_input_tokens")
    included_reasoning = raw.get("reasoning_output_tokens", raw.get("thinking_tokens"))
    input_count, output_count = raw.get("input_tokens"), raw.get("output_tokens")
    counts = {
        "fresh_input": None if input_count is None else max(0, input_count - (included_cache or 0)),
        "cached_input": raw.get("cached_input_tokens", raw.get("cache_read_tokens", raw.get("cache_read_input_tokens"))),
        "cache_write": raw.get("cache_write_input_tokens", raw.get("cache_creation_input_tokens")),
        "output": None if output_count is None else max(0, output_count - (included_reasoning or 0)),
        "reasoning": included_reasoning,
        "reported_total": raw.get("total_tokens"),
    }
    components = [counts[key] for key in ("fresh_input", "cached_input", "cache_write")] + [output_count]
    if any(count is not None for count in components):
        counts["total"] = sum(count for count in components if count is not None)
    return {key: count for key, count in counts.items() if count is not None}


def short_description(value):
    description = label(" ".join(value.split()), limit=321)
    if len(description) <= 320:
        return description
    boundary = description.rfind(" ", 0, 320)
    return (description[:boundary] if boundary != -1 else "") + "…"


def state(repo, config):
    public = config.get("public_jobs", {})
    public = public if isinstance(public, dict) else {}
    designs = config.get("designs", {})
    designs = designs if isinstance(designs, dict) else {}
    milestones = config.get("milestones", {})
    milestones = milestones if isinstance(milestones, dict) else {}

    with closing(project.open_state(repo)) as db:
        with db:
            db.execute("BEGIN")
            status = project.status(db)
            attempts.show_schedules(db, status["jobs"])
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
            spec = job["spec"]
            approved = public.get(key)
            title, summary = key, ""
            if isinstance(approved, dict):
                title = label(approved.get("title"), key)
                summary = label(approved.get("summary"))
            elif config.get("show_job_specs") is True:
                title = label(spec.get("title"), key)
                summary = spec.get("summary")
                if not isinstance(summary, str) or not label(summary).strip():
                    summary = spec["goal"]
                summary = short_description(summary)
            attempt_status = latest.get(key, {})
            checks = verification.get(key)
            rows = list(shared.execute(
                "SELECT created, finished, result, profile, provider, route FROM attempts WHERE repo = ? AND job = ? "
                "ORDER BY created, id", (str(repo), key),
            ))
            measurements = []
            result = {}
            for attempt in rows:
                result = json.loads(attempt["result"]) if attempt["result"] else {}
                usage = normalized_usage(result.get("usage"))
                measurements.append({
                    "mode": json.loads(attempt["profile"]).get("mode", "dispatch"),
                    "reported_tokens": usage.get("reported_total"),
                    "normalized_usage": usage,
                    "provider": attempt["provider"],
                    "model": label(result.get("model") or json.loads(attempt["route"]).get("model")),
                    "elapsed_seconds": (max(0, attempt["finished"] - attempt["created"])
                                        if attempt["finished"] is not None else None),
                })
            selection = job["route"] or {}
            review = job.get("claim") or {}
            pr = (review.get("pr") or {}).get("url")
            pr = pr if isinstance(pr, str) and GITHUB_PR.fullmatch(pr) else None
            milestone = spec["milestone"]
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
                "id": key, "title": title, "summary": summary,
                "state": job["state"], "pr": pr, "provider": selection.get("provider"),
                "model": selection.get("model"), "depends_on": spec["depends_on"],
                "usage": result.get("usage"), "attempt_state": attempt_status.get("state"),
                "needs_external_confirmation": bool(attempt_status.get("needs_external_confirmation")),
                "verification_failed": bool(checks and checks["status"] == "fail"),
                "attempt_measurements": measurements,
            })
            if entry := job.get("dispatch_queue"):
                jobs[-1]["dispatch_queue"] = {key: entry[key] for key in ("state", "reason", "start_at")}
                if entry["state"] == "failed":
                    issues.append({"id": f"issue-{key}-schedule", "job": key,
                                   "state": "scheduled dispatch failed", "attempt_state": None})
            if job["state"] in ("failed", "claiming") or attempt_status.get("state") in (
                "cancelled", "timed_out", "interrupted", "launch_failed",
            ):
                issues.append({"id": f"issue-{key}", "job": key, "state": job["state"],
                               "attempt_state": attempt_status.get("state")})
            if job["state"] == "ready":
                issues.append({"id": f"issue-{key}-merge", "job": key, "state": "awaiting human merge",
                               "attempt_state": None})
            if attempt_status.get("needs_external_confirmation"):
                issues.append({"id": f"issue-{key}-handoff", "job": key,
                               "state": "external Claude session needs confirmation", "attempt_state": None})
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


def render_quota(data, model_legend=None):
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
        models = (model_legend or {}).get(provider, "")
        panels.append(
            f'<article class="panel quota-panel" id="quota-{provider}"><h2>{name}</h2>{bars}'
            f'<div class="quota-key"><span class="key key-soft">Soft {soft:g}%</span>'
            f'<span class="key key-hard">Hard {hard:g}%</span>{reserve_key}</div>{pools}{models}</article>'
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
  --hue-codex: 213;
  --hue-claude: 24;
  --hue-agy: 282;
  --hue-neutral: 160;
  --model-lightness: 34%;
  --pattern-light: #fff;
  --pattern-dark: #000;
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
    --model-lightness: 59%;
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
.provider-codex, #quota-codex { --provider-hue: var(--hue-codex); }
.provider-claude, #quota-claude { --provider-hue: var(--hue-claude); }
.provider-agy, #quota-agy { --provider-hue: var(--hue-agy); }
.model-colour, .quota-panel {
  --model-colour: hsl(var(--provider-hue, var(--hue-neutral)) var(--model-saturation, 70%)
                      calc(var(--model-lightness) + var(--model-shade, 6%)));
}
.quota-panel { border-top: 3px solid var(--model-colour); }
.quota-window + .quota-window { margin-top: 1rem; }
.quota-track {
  --fill: var(--model-colour);
  position: relative;
  height: .85rem;
  margin: 0 1px .5rem;
  background: var(--track);
  border: 1px solid var(--border);
  border-radius: .2rem;
}
.quota-fill { display: block; height: 100%; background: var(--fill); border-radius: .12rem; }
.quota-track.soft ~ .quota-values .quota-level { color: var(--soft); }
.quota-track.hard ~ .quota-values .quota-level { color: var(--hard); }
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
.details-body { padding: .25rem 0 .65rem; border-top: 1px solid var(--border); }
.job-card { border-radius: .5rem; }
.job-card summary { padding-block: .7rem; }
.job-card summary:hover { color: var(--accent); }
.job-title { font-family: var(--mono); font-size: 1.04rem; }
.job-id + span { margin-inline-start: .45em; }
.job-meta, .model-legend, .token-legend {
  display: flex; align-items: center; flex-wrap: wrap; gap: .35rem .6rem;
}
.job-meta { margin-top: .45rem; color: var(--text); font-size: .85rem; font-weight: 500; }
.job-total, .job-elapsed { font-family: var(--mono); }
.job-meta a { margin-inline-start: auto; }
.job-description { max-inline-size: 80ch; }
.attention { margin-top: 1rem; border-inline-start: .3rem solid var(--soft); }
.attention ul { margin-bottom: 0; }
.badge {
  display: inline-block; max-width: 100%; border: 1px solid var(--badge-colour, var(--border));
  border-inline-start-width: .3rem; border-radius: .25rem; padding: .08rem .4rem;
  background: var(--panel); color: var(--text); font-size: .85rem; font-weight: 650;
}
.model-colour.badge { --badge-colour: var(--model-colour); }
.job-status { font-size: .95rem; }
.status-waiting { --badge-colour: var(--soft); }
.status-scheduled { --badge-colour: var(--soft); }
.status-manager { --badge-colour: var(--hard); }
.status-working { --badge-colour: var(--model-colour); }
.status-done { --badge-colour: var(--accent); }
.model-legend, .token-legend { padding: 0; list-style: none; }
.model-legend { margin-bottom: 0; }
.model-legend li, .token-legend li, .comparison li, .attempts-list li { margin-top: 0; }
.comparison { margin-bottom: 1.15rem; }
.comparison ul, .attempts-list { display: grid; gap: .7rem; padding: 0; list-style: none; }
.comparison-label, .attempt-label { display: flex; flex-wrap: wrap; align-items: baseline; gap: .25rem .55rem; }
.comparison-value, .attempt-time { margin-inline-start: auto; font: .875rem var(--mono); }
.token-track {
  display: flex; overflow: hidden; height: .85rem; margin: .3rem 0 .5rem;
  background: var(--track); border: 1px solid var(--border); border-radius: .25rem;
}
.token-segment { flex: 0 0 var(--width); }
.token-segment, .token-key { background: var(--model-colour); }
.cached_input {
  background: repeating-linear-gradient(135deg, transparent 0 3px, #ffffff80 3px 5px), var(--model-colour);
}
.cache_write {
  background: repeating-linear-gradient(90deg, transparent 0 2px, #0008 2px 4px), var(--model-colour);
}
.output {
  background: color-mix(in srgb, var(--model-colour) 68%, var(--pattern-light));
}
.reasoning {
  background: radial-gradient(circle, var(--pattern-dark) 1px, transparent 1.5px) 0 0 / 5px 5px,
              color-mix(in srgb, var(--model-colour) 68%, var(--pattern-light));
}
.token-key {
  display: inline-block; vertical-align: -.08em; width: .85rem; height: .85rem;
  margin-inline-end: .25rem; border: 1px solid var(--border); border-radius: .15rem;
}
.token-legend, .attempt-totals, .chart-note { font-size: .875rem; color: var(--muted); }
.token-count { font: 650 .875rem var(--mono); color: var(--text); }
.attempts-list > li { padding: .65rem; border: 1px solid var(--border); border-radius: .35rem; }
@media (max-width: 52rem) {
  .quota-grid, .workspace-grid { grid-template-columns: minmax(0, 1fr); }
}
"""


def model_style(provider, model):
    provider_class = f"provider-{provider}" if provider in project.PROVIDERS else "provider-unknown"
    digest = hashlib.sha256(model.encode()).digest()
    shade = int.from_bytes(digest[:4], "big") / (2**32 - 1) * 13
    saturation = 55 + digest[4] / 255 * 25
    return provider_class, f"--model-shade:{shade:.8f}%;--model-saturation:{saturation:.3f}%"


def model_badge(provider, model):
    provider_class, style = model_style(provider, model)
    name = html.escape(" / ".join(filter(None, (provider, model))) or "Unassigned")
    return f'<span class="badge model-colour {provider_class}" style="{style}">{name}</span>'


def compact_tokens(count):
    for unit, suffix in ((10**12, "T"), (10**9, "B"), (10**6, "M"), (10**3, "k")):
        if count >= unit:
            return f"{count / unit:.1f}".removesuffix(".0") + suffix
    return str(count)


def elapsed_time(seconds):
    if seconds is None:
        return "Elapsed unknown"
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m elapsed"
    if minutes:
        return f"{minutes}m {seconds}s elapsed"
    return f"{seconds}s elapsed"


def attempt_history(job):
    history = job.get("attempt_measurements", [])
    latest_usage = normalized_usage(job.get("usage"))
    if not history and latest_usage:
        history = [{"mode": "dispatch", "normalized_usage": latest_usage}]
    # Older snapshots kept only the latest breakdown and per-attempt reported totals.
    for index, attempt in enumerate(history, 1):
        usage = attempt.get("normalized_usage")
        if usage is None:
            usage = latest_usage.copy() if index == len(history) else {}
            reported = attempt.get("reported_tokens")
            if reported is not None:
                usage.setdefault("reported_total", reported)
        provider = label(attempt.get("provider") or job.get("provider"))
        model = label(attempt.get("model") or job.get("model"))
        yield attempt, usage, (provider, model)


def render_attempt(index, attempt, usage, provider, model):
    mode = html.escape(attempt["mode"])
    elapsed = elapsed_time(attempt.get("elapsed_seconds"))
    provider_class, style = model_style(provider, model)
    segments = [(key, name, usage[key]) for key, name in TOKEN_SEGMENTS if key in usage]
    bars, labels = [], []
    segment_total = sum(count for _, _, count in segments) or 1
    for key, name, count in segments:
        bars.append(f'<span class="token-segment {key}" style="--width:{100 * (count / segment_total):.8g}%"></span>')
        labels.append(f'<li><span class="token-key {key}" aria-hidden="true"></span>'
                      f'{name} <span class="token-count">{count:,}</span></li>')
    chart = (f'<div class="token-track" aria-hidden="true">{"".join(bars)}</div>'
             f'<ul class="token-legend" aria-label="Token breakdown">{"".join(labels)}</ul>') if segments else ""
    totals = [f'{name} <span class="token-count">{usage[key]:,}</span>' for key, name in (
        ("total", "Normalized total"), ("reported_total", "Provider-reported total"),
    ) if key in usage]
    summary = " · ".join(totals) if usage else "usage unknown"
    return (f'<li class="model-colour {provider_class}" style="{style}"><div class="attempt-label">'
            f'<strong>Attempt {index} · {mode}</strong>{model_badge(provider, model)}'
            f'<span class="attempt-time">{elapsed}</span></div>{chart}'
            + (f'<p class="attempt-totals">{summary}</p>' if summary else '') + '</li>')


def render_comparison(rows):
    if not rows:
        return ""
    maximum = max(sum(counts.values()) for _, counts, _ in rows)
    bars = []
    for job_id, counts, used_reported_total in rows:
        job_id = html.escape(job_id)
        fills, models = [], []
        for (provider, model), count in counts.items():
            provider_class, style = model_style(provider, model)
            width = 100 * (count / (maximum or 1))
            fills.append(f'<span class="token-segment model-colour {provider_class}" '
                         f'style="{style};--width:{width:.8g}%"></span>')
            badge = model_badge(provider, model)
            models.append(f'<span>{badge} <span class="token-count">{count:,}</span></span>'
                          if len(counts) > 1 else badge)
        amount = f"{sum(counts.values()):,}" if counts else "Total unknown"
        if used_reported_total:
            amount += " †"
        bars.append(f'<li><div class="comparison-label"><a href="#job-{job_id}">{job_id}</a>{"".join(models)}'
                    f'<span class="comparison-value">{amount}</span></div>'
                    f'<div class="token-track" aria-hidden="true">{"".join(fills)}</div></li>')
    fallback_key = (' <span>† Includes provider-reported totals where a breakdown was unavailable.</span>'
                    if any(used_reported for _, _, used_reported in rows) else '')
    return ('<section class="comparison" aria-label="Job token comparison"><h3>Total tokens by job</h3>'
            f'<p class="chart-note">Shared scale from 0 to {maximum:,} tokens. Sums use available attempt totals. '
            f'Follow-up totals can include earlier turns in the same session.{fallback_key}</p>'
            f'<ul>{"".join(bars)}</ul></section>')


def job_status(job, pr_number, working_elapsed):
    state = job["state"]
    if state in ("merged", "accepted"):
        return "done", "✓", "Done", "PR merged" if state == "merged" else "Report accepted"
    if job.get("needs_external_confirmation"):
        return "waiting", "!", "Waiting for you", "Confirm the external session"
    if state == "ready":
        step = f"Merge PR #{pr_number}" if pr_number else "Merge the pull request"
        return "waiting", "!", "Waiting for you", step
    if state == "briefed":
        return "waiting", "!", "Waiting for you", "Approve dispatch"
    if state == "queued":
        entry = job["dispatch_queue"]
        return "scheduled", "○", "Queued", html.escape(attempts.queue_description(entry))
    if state == "claiming" or job.get("attempt_state") in attempts.ACTIVE:
        return "working", "▶", "Working", working_elapsed
    if state == "failed" or job.get("verification_failed") or job.get("dispatch_queue", {}).get("state") == "failed":
        return "manager", "◆", "Manager action", "Review failure"
    if state in ("returned", "running"):
        return "manager", "◆", "Manager action", "Collect and verify"
    if state == "verified":
        return "manager", "◆", "Manager action", "Mark ready"
    if state == "claimed":
        return "manager", "◆", "Manager action", "Dispatch the job"
    return "planned", "○", "Planned", "Prepare the brief"


def render(data):
    escape = html.escape
    cards, comparison, waiting = [], [], []
    models_by_provider = {}
    now = time.time()

    for job in data["jobs"]:
        job_id = escape(job["id"])
        url = job["pr"]
        safe_pr = isinstance(url, str) and GITHUB_PR.fullmatch(url)
        pr = f'<a href="{escape(url)}">Pull request</a>' if safe_pr else ""
        pr_number = url.rsplit("/", 1)[-1] if safe_pr else None
        provider, model = (label(job.get(key)) for key in ("provider", "model"))
        history, durations, counts = [], [], {}
        has_usage = used_reported_total = False
        for index, (attempt, usage, pair) in enumerate(attempt_history(job), 1):
            provider, model = pair
            models_by_provider.setdefault(provider, set()).add(model)
            has_usage |= bool(usage)
            total = usage.get("total", usage.get("reported_total"))
            if total is not None:
                used_reported_total |= "total" not in usage
                counts[pair] = counts.get(pair, 0) + total
            if attempt.get("elapsed_seconds") is not None:
                durations.append(attempt["elapsed_seconds"])
            history.append(render_attempt(index, attempt, usage, *pair))
        models_by_provider.setdefault(provider, set()).add(model)
        if has_usage:
            comparison.append((job["id"], counts, used_reported_total))
        total = sum(counts.values())
        reported_note = " · includes provider-reported totals" if used_reported_total else ""
        tokens = (f'<span class="job-total" title="{total:,} tokens{reported_note}">{compact_tokens(total)} tokens</span>'
                  if counts else f'<span class="job-total">{"Total unknown" if has_usage else "usage unknown"}</span>')
        elapsed = elapsed_time(sum(durations) if durations else None)
        worker = data["workers"].get(job["id"])
        working_elapsed = elapsed_time(max(0, now - worker["started_at"]) if worker else None)
        if worker:
            started = datetime.fromtimestamp(worker["started_at"], timezone.utc)
            elapsed = (f'Started <time datetime="{started.isoformat()}">{started:%H:%M UTC}</time>'
                       + (f" · {elapsed} in earlier attempts" if durations else ""))
        group, marker, status, step = job_status(job, pr_number, working_elapsed)
        if group == "waiting":
            waiting.append(f'<a href="#job-{job_id}">{escape(job["title"])}</a> · {step}' + (f' · {pr}' if pr else ""))
        provider_class, style = model_style(provider, model)
        elapsed_meta = (f'<span class="job-elapsed">{elapsed}</span>'
                        if worker or durations or group != "working" else "")
        title = f'<span>{escape(job["title"])}</span>' if job["title"] != job["id"] else ""
        dependencies = (f'<p>Requires {escape(", ".join(job["depends_on"]))}</p>' if job["depends_on"] else "")
        activity = f'<p>Latest attempt · {escape(job["attempt_state"])}</p>' if job["attempt_state"] else ""
        summary = f'<p class="job-description">{escape(job["summary"])}</p>' if job["summary"] else ""
        charts = f'<ul class="attempts-list" aria-label="Attempts">{"".join(history)}</ul>' if history else ""
        cards.append(
            f'<details class="job-card" id="job-{job_id}"><summary>'
            f'<span class="job-title"><strong class="job-id">{job_id}</strong>{title}</span>'
            f'<span class="job-meta"><span class="badge job-status status-{group} model-colour {provider_class}" '
            f'style="{style}"><span aria-hidden="true">{marker}</span> {status}</span>'
            f'<strong>{step}</strong></span><span class="job-meta">'
            f'{model_badge(provider, model)}{tokens}{elapsed_meta}{pr}</span></summary>'
            f'<div class="details-body">{summary}{activity}{dependencies}{charts}</div></details>'
        )
    model_legend = {}
    for provider, models in models_by_provider.items():
        badges = "".join(f'<li>{model_badge(provider, model)}</li>' for model in sorted(models - {""}))
        if badges:
            model_legend[provider] = f'<ul class="model-legend" aria-label="Workspace models">{badges}</ul>'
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
{render_quota(data, model_legend)}
<section class="panel attention" aria-labelledby="attention-heading">
<h2 id="attention-heading">Needs your attention</h2>
{items(waiting) if waiting else "<p>Nothing needs you</p>"}
</section>
<section class="panel progress">
<h2>Progress</h2>
<p>{data["complete"]} of {len(data["jobs"])} jobs complete · {percent}%</p>
<progress max="100" value="{percent}" aria-label="Jobs complete"></progress>
{milestone}
</section>
<div class="workspace-grid">
<section class="panel">
<h2>Jobs</h2>
{render_comparison(comparison)}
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


def serve(repo, port, *, ready_fd=None, lifetime_fd=None):
    """Serve the live workspace, taking ownership of any supplied descriptors."""
    with ExitStack() as stack:
        ready = stack.enter_context(os.fdopen(ready_fd, "wb")) if ready_fd is not None else None
        lifetime = None
        if lifetime_fd is not None:
            lifetime = stack.enter_context(os.fdopen(lifetime_fd, "rb", buffering=0))
        _serve(repo, port, ready, lifetime)


def _serve(repo, port, ready, lifetime):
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
        if ready is not None:
            with ready:
                ready.write(f"ready {server.server_port}\n".encode("ascii"))

        stopped = threading.Event()

        def watch_lifetime():
            with selectors.PollSelector() as selector:
                selector.register(lifetime, selectors.EVENT_READ)
                while not stopped.is_set():
                    if selector.select(timeout=0.1) and not lifetime.read(4096):
                        stopped.set()
                        return

        watcher = None
        try:
            if lifetime is None:
                server.serve_forever()
            else:
                watcher = threading.Thread(target=watch_lifetime, daemon=True)
                watcher.start()
                # Wake periodically to observe EOF even when no requests arrive.
                server.timeout = 0.1
                while not stopped.is_set():
                    server.handle_request()
        except KeyboardInterrupt:
            pass
        finally:
            stopped.set()
            if watcher is not None and watcher.ident is not None:
                watcher.join()

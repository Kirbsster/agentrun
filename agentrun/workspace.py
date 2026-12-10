"""Allowlisted static workspace and private artifact hand-off."""

import hashlib
import html
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import adapters, attempts, feedback, lifecycle, policy, project, provider_quota, quota, records, routing


GITHUB_PR = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[0-9]+")
QUOTA_THRESHOLDS = (
    "soft_used_percentage", "hard_used_percentage", "claude_manager_reserve_percentage",
)
QUOTA_REFRESH_TIMEOUT = 30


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
            lifecycle.show_auto_dispatch(db, status["jobs"])
            attempts.show_failures(repo, status["jobs"])
            merge_queue = lifecycle.queue_status(db, repo)
        merge_entries = {row["job"]: row for row in merge_queue["entries"]}
        completion_dates = {}
        completion_times = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'completions' AND type = 'table'").fetchone():
            for row in db.execute("SELECT job, details FROM completions"):
                details = json.loads(row["details"])
                timestamp = details.get("merged_at") or details.get("accepted_at")
                if isinstance(timestamp, str):
                    try:
                        recorded = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                        if recorded.tzinfo is not None:
                            completion_dates[row["job"]] = recorded.astimezone(timezone.utc).date().isoformat()
                            completion_times[row["job"]] = recorded.timestamp()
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
            if key in completion_times and job["state"] in ("merged", "accepted"):
                jobs[-1]["completed_at"] = completion_times[key]
            if entry := job.get("dispatch_queue"):
                jobs[-1]["dispatch_queue"] = {key: entry[key] for key in ("state", "reason", "start_at")}
                if entry["state"] == "failed":
                    issues.append({"id": f"issue-{key}-schedule", "job": key,
                                   "state": "scheduled dispatch failed", "attempt_state": None})
            if reason := job.get("failure_reason"):
                jobs[-1]["failure_reason"] = reason
                issues.append({"id": f"issue-{key}-reply", "job": key, "state": reason, "attempt_state": None})
            if auto := job.get("auto_dispatch"):
                jobs[-1]["auto_dispatch"] ={key: auto[key] for key in ("state", "reason")}
                if auto["state"] in ("needs-route", "refused", "opt-out") and job["state"] in ("planned", "briefed", "claimed"):
                    issues.append({"id": f"issue-{key}-auto-dispatch", "job": key,
                                   "state": f"auto-dispatch {auto['state']}: {auto['reason']}",
                                   "attempt_state": None})
            if job["state"] in ("failed", "claiming") or attempt_status.get("state") in (
                "cancelled", "timed_out", "interrupted", "launch_failed",
            ):
                issues.append({"id": f"issue-{key}", "job": key, "state": job["state"],
                               "attempt_state": attempt_status.get("state")})
            if job["state"] == "ready":
                entry = merge_entries.get(key)
                if entry and entry["state"] in ("queued", *lifecycle.QUEUE_ACTIVE):
                    jobs[-1]["merge_queue"] = entry["state"]
                else:
                    issues.append({"id": f"issue-{key}-merge", "job": key, "state": "awaiting human merge",
                                   "attempt_state": None})
            if job["state"] == "needs-attention":
                issues.append({"id": f"issue-{key}-merge", "job": key, "state": "merge needs attention",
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
        "merge_queue": merge_queue,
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


QUOTA_PROVIDERS = (("codex", "Codex"), ("claude", "Claude"), ("agy", "Antigravity"))


def quota_glance(provider, name, windows, soft, hard):
    parts = []
    for index, caption in enumerate(("5-hour", "Weekly")):
        status, used, _ = quota_reading(quota_window(provider, windows, index))
        level, fill, amount = "", "", "—%"
        shown = "unknown" if status == "unknown" else status
        if used is not None:
            level = "hard" if used >= hard else "soft" if used >= soft else "below-soft"
            fill = f'<span class="quota-fill" style="width:{used:g}%"></span>'
            amount = f"{used:.0f}%"
            if status == "observed":
                shown = {"hard": "hard", "soft": "soft"}.get(level, "ok")
        elif status == "observed":
            shown = "unknown"
        parts.append(
            f'<span class="quota-mini"><span class="quota-caption">{caption}</span>'
            f'<span class="quota-track {status}{f" {level}" if level else ""}" aria-hidden="true">{fill}</span>'
            f'<strong>{amount}</strong> <span class="quota-status {status}">{shown}</span></span>')
    return (f'<span class="quota-provider provider-{provider}"><strong class="quota-name">{name}</strong>'
            f'{"".join(parts)}</span>')


def render_quota(data, model_legend=None):
    thresholds = policy.DEFAULT_SHARED | data.get("quota_thresholds", {})
    soft, hard, manager = (policy.percentage(thresholds, key) for key in QUOTA_THRESHOLDS)
    panels = []
    for provider, name in QUOTA_PROVIDERS:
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
    glance = "".join(quota_glance(provider, name, data["quota"].get(provider, []), soft, hard)
                     for provider, name in QUOTA_PROVIDERS)
    return ('<section aria-label="Quota"><details class="quota-details">'
            f'<summary><span class="quota-summary">{glance}</span></summary>'
            '<div class="quota-grid">' + "".join(panels) + '</div></details></section>')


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
.job-page-link { margin: .45rem 0; font-weight: 650; }
.back-link { display: inline-block; margin-bottom: .75rem; font-weight: 650; }
.job-page .panel + .panel, .job-page .workspace-grid + .panel, .job-page .panel + .workspace-grid { margin-top: 1rem; }
.job-page .workspace-sidebar > .panel + .panel, .job-page .workspace-main > .panel + .panel { margin-top: 0; }
.job-page .workspace-main { display: grid; gap: 1rem; }
.job-header { border-top: 3px solid var(--model-colour); }
.job-header h1 { margin-bottom: .6rem; }
.job-facts { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: .3rem .9rem; margin: .5rem 0; }
.job-facts dt { color: var(--muted); font-weight: 650; }
.job-facts dd { margin: 0; }
.job-page code { font: .875em var(--mono); }
.text-block {
  margin: .5rem 0; padding: .6rem; max-height: 40rem; overflow: auto; white-space: pre-wrap;
  overflow-wrap: anywhere; font: .85rem var(--mono); background: var(--panel);
  border: 1px solid var(--border); border-radius: .25rem;
}
.quota-details { margin: 0 0 1rem; }
.quota-details[open] > summary { border-bottom: 1px solid var(--border); margin-bottom: .75rem; }
.quota-summary { display: flex; flex-direction: column; align-items: stretch; gap: .6rem; font-weight: 500; }
.quota-provider { display: flex; flex: 0 0 auto; width: 100%; min-width: 0; flex-wrap: wrap; align-items: center;
  gap: .25rem .9rem; --model-colour: hsl(var(--provider-hue) 70% 40%); }
.quota-name { flex: 1 0 100%; color: var(--model-colour); }
.quota-mini { display: flex; flex: 1 1 12rem; min-width: 0; flex-wrap: wrap; align-items: center;
  gap: .1rem .3rem; font-size: .8rem; }
.quota-mini .quota-track { flex: 1 1 4rem; min-width: 4rem; height: .6rem; margin: 0; }
.quota-mini .quota-status { font-size: .75rem; }
.quota-mini .quota-caption, .quota-mini strong, .quota-mini .quota-status, .quota-name { white-space: nowrap; }
.job-group h3 { margin-top: 1rem; }
.job-group-empty { color: var(--muted); }
.jobs-heading { display: flex; flex-wrap: wrap; align-items: baseline; gap: .5rem 1rem; }
.jobs-heading h2 { margin: 0 0 .85rem; }
@media (max-width: 26rem) {
  .quota-mini { flex-basis: 100%; }
}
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


def render_comparison(rows, base=""):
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
        bars.append(f'<li><div class="comparison-label"><a href="{base}#job-{job_id}">{job_id}</a>{"".join(models)}'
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
        if job.get("merge_queue"):
            return "scheduled", "○", "Merge queue", job["merge_queue"]
        step = f"Merge PR #{pr_number}" if pr_number else "Merge the pull request"
        return "waiting", "!", "Waiting for you", step
    if state == "briefed":
        return "waiting", "!", "Waiting for you", "Approve dispatch"
    if state == "queued":
        entry = job["dispatch_queue"]
        return "scheduled", "○", "Queued", html.escape(attempts.queue_description(entry))
    if state == "claiming" or job.get("attempt_state") in attempts.ACTIVE:
        return "working", "▶", "Working", working_elapsed
    if state in ("failed", "needs-attention") or job.get("verification_failed") or job.get("dispatch_queue", {}).get("state") == "failed":
        return "manager", "◆", "Manager action", "Review failure"
    if state in ("returned", "running"):
        return "manager", "◆", "Manager action", "Collect and verify"
    if state == "verified":
        return "manager", "◆", "Manager action", "Mark ready"
    if state == "claimed":
        return "manager", "◆", "Manager action", "Dispatch the job"
    return "planned", "○", "Planned", "Prepare the brief"


GROUPS = (("needs", "Needs you"), ("working", "Working"), ("next", "Up next"), ("done", "Done"))
NEEDS_STATES = ("returned", "collected", "verified", "ready", "failed", "blocked", "needs-attention")
WORKING_STATES = ("claiming", "claimed", "queued", "running")


def job_group(job):
    """Place a job in an overview group using only the states state() produces."""
    status = job["state"]
    if status in ("merged", "accepted"):
        return "done"
    if job.get("needs_external_confirmation"):
        return "needs"
    queue = job.get("dispatch_queue", {})
    if status in ("failed", "blocked") or job.get("verification_failed") or queue.get("state") == "failed":
        return "needs"
    if job.get("auto_dispatch", {}).get("state") in ("needs-route", "refused") and status in ("planned", "briefed", "claimed"):
        return "needs"
    if job.get("attempt_state") in attempts.ACTIVE:
        return "working"
    if job.get("merge_queue") in lifecycle.QUEUE_ACTIVE:
        return "working"
    if job.get("merge_queue") == "queued":
        return "next"
    if status in NEEDS_STATES or status == "running":
        return "needs"
    if status in WORKING_STATES:
        return "working"
    return "next"


def natural_key(value):
    return [(0, int(part), "") if part.isdigit() else (1, 0, part)
            for part in re.findall(r"\d+|\D+", value)]


def render_groups(entries):
    """entries: (job, card html) pairs; returns the grouped job sections."""
    sections = []
    if not entries:
        return ""
    for key, name in GROUPS:
        members = [entry for entry in entries if job_group(entry[0]) == key]
        if key == "done":
            members.sort(key=lambda entry: natural_key(entry[0]["id"]))
            members.sort(key=lambda entry: entry[0].get("completed_at") or 0, reverse=True)
        else:
            members.sort(key=lambda entry: natural_key(entry[0]["id"]))
        if not members:
            if key == "needs":
                sections.append(f'<section class="job-group" id="group-needs"><h3>{name} · 0</h3>'
                                '<p class="job-group-empty">Nothing needs you</p></section>')
            continue
        cards = "".join(card for _, card in members)
        if key == "done":
            sections.append(f'<details class="job-group" id="group-done"><summary>{name} · {len(members)}</summary>'
                            f'{cards}</details>')
        else:
            sections.append(f'<section class="job-group" id="group-{key}"><h3>{name} · {len(members)}</h3>'
                            f'{cards}</section>')
    return "".join(sections)


def render_page(title, body):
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
{body}
</main>
</body>
</html>
"""


def render_tokens(data):
    """The token usage page: the per-job comparison alone."""
    title = html.escape(data["title"])
    comparison = job_cards(data)[2]
    chart = render_comparison(comparison, "/") or "<p>No token usage recorded</p>"
    return render_page(f"{title} · Token usage",
                       f'<a class="back-link" href="/">Back to workspace</a>\n<h1>{title}</h1>\n'
                       f'<section class="panel"><h2>Token usage</h2>{chart}</section>')


def job_cards(data, *, job_pages=False):
    escape = html.escape
    cards, comparison = [], []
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
        provider_class, style = model_style(provider, model)
        elapsed_meta = (f'<span class="job-elapsed">{elapsed}</span>'
                        if worker or durations or group != "working" else "")
        title = f'<span>{escape(job["title"])}</span>' if job["title"] != job["id"] else ""
        dependencies = (f'<p>Requires {escape(", ".join(job["depends_on"]))}</p>' if job["depends_on"] else "")
        activity = f'<p>Latest attempt · {escape(job["attempt_state"])}</p>' if job["attempt_state"] else ""
        auto_info = (f'<p>Auto-dispatch · {escape(job["auto_dispatch"]["state"])} · {escape(job["auto_dispatch"]["reason"])}</p>'
                     if job.get("auto_dispatch") else "")
        if job.get("failure_reason"):
            activity += f'<p>Failure · {escape(job["failure_reason"])}</p>'
        summary = f'<p class="job-description">{escape(job["summary"])}</p>' if job["summary"] else ""
        charts = f'<ul class="attempts-list" aria-label="Attempts">{"".join(history)}</ul>' if history else ""
        page_link = (f'<p class="job-page-link"><a href="/jobs/{job_id}">Open job page</a></p>'
                     if job_pages and project.JOB_ID.fullmatch(job["id"]) else "")
        cards.append((job,
            f'<details class="job-card" id="job-{job_id}"><summary>'
            f'<span class="job-title"><strong class="job-id">{job_id}</strong>{title}</span>'
            f'<span class="job-meta"><span class="badge job-status status-{group} model-colour {provider_class}" '
            f'style="{style}"><span aria-hidden="true">{marker}</span> {status}</span>'
            f'<strong>{step}</strong></span><span class="job-meta">'
            f'{model_badge(provider, model)}{tokens}{elapsed_meta}{pr}</span></summary>'
            f'<div class="details-body">{page_link}{summary}{activity}{auto_info}{dependencies}{charts}</div></details>'
        ))
    return cards, models_by_provider, comparison


def render(data, *, job_pages=False):
    """Render the overview; job_pages links each dropdown to its live /jobs/<ID> page and /tokens."""
    escape = html.escape
    cards, models_by_provider, _ = job_cards(data, job_pages=job_pages)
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
    tokens_link = '<a href="/tokens">Token usage</a>' if job_pages else ""
    merge_panel = ""
    if queue := data.get("merge_queue"):
        if queue["mode"] == "auto" or queue["entries"] or queue["recent"]:
            merge_state = "paused" if queue["paused"] else queue["mode"]
            entries = items([escape(f"{row['job']} · {row['state']} · {row['reason']}")
                             for row in queue["entries"]])
            decisions = items([escape(f"{row['job'] or 'Queue'} · {row['decision']} · {row['reason']}")
                               for row in queue["recent"]])
            merge_panel = (
                f'<section class="panel"><h2>Merge queue</h2><p>{merge_state}</p>{entries}'
                f'<details><summary>Recent decisions</summary>{decisions}</details></section>'
            )
    body = f"""<h1>{title}</h1>
{render_quota(data, model_legend)}
<section class="panel progress">
<h2>Progress</h2>
<p>{data["complete"]} of {len(data["jobs"])} jobs complete · {percent}%</p>
<progress max="100" value="{percent}" aria-label="Jobs complete"></progress>
{milestone}
</section>
<div class="workspace-grid">
<section class="panel">
<div class="jobs-heading"><h2>Jobs</h2>{tokens_link}</div>
{render_groups(cards) or "<p>No jobs planned</p>"}
</section>
<div class="workspace-sidebar">
{merge_panel}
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
{('<section class="panel designs"><h2>Designs</h2>' + designs + '</section>') if designs else ""}"""
    return render_page(title, body)


REPLY_LINES = 200
ATTEMPT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
JOB_PATH = re.compile(r"/jobs/([^/]*?)(\.json)?")


def status_jobs(db, repo):
    with db:
        db.execute("BEGIN")
        jobs = project.status(db)["jobs"]
        attempts.show_schedules(db, jobs)
        lifecycle.show_auto_dispatch(db, jobs)
    attempts.show_failures(repo, jobs)
    return jobs


def verification_report(db, job_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'verification' AND type = 'table'").fetchone():
        return None
    row = db.execute("SELECT report FROM verification WHERE job = ?", (job_id,)).fetchone()
    return json.loads(row["report"]) if row else None


def inspect(db, repo, job_id, jobs=None):
    """Return the `agentrun inspect` record for one job without writing project state."""
    jobs = status_jobs(db, repo) if jobs is None else jobs
    entry = next((job for job in jobs if job["id"] == job_id), None)
    if entry is None:
        raise ValueError(f"Unknown job {job_id}")
    with closing(attempts.connect()) as shared:
        row = attempts.latest(shared, Path(repo).resolve(), job_id)
        if row is not None:
            entry["attempt"] = attempts.summary(row)
            entry["result"] = json.loads(row["result"]) if row["result"] else None
    entry["verification"] = verification_report(db, job_id)
    if queued := lifecycle.queue_entry(db, job_id):
        entry["merge_queue"] = {key: queued[key] for key in ("state", "reason")}
    return entry


def latest_brief(db, job_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'briefs' AND type = 'table'").fetchone():
        return None
    row = db.execute("SELECT version, content FROM briefs WHERE job_id = ? ORDER BY version DESC LIMIT 1",
                     (job_id,)).fetchone()
    return {"version": row["version"], "content": row["content"]} if row else None


def _tail_text(path, limit):
    with path.open("rb") as file:
        end = file.seek(0, os.SEEK_END)
        file.seek(max(0, end - limit))
        return file.read().decode("utf-8", errors="replace")


def reply_tail(repo, attempt_id, provider, lines=REPLY_LINES):
    """Return the last lines of an attempt's worker reply, read only from its own log directory."""
    if not isinstance(attempt_id, str) or not ATTEMPT_ID.fullmatch(attempt_id):
        return None
    root = Path(repo) / ".agentrun/logs"
    directory = root / attempt_id
    if root.is_symlink() or directory.is_symlink() or not directory.is_dir():
        return None
    content = None
    reply, output = directory / "reply.txt", directory / "stdout.jsonl"
    if provider == "codex" and reply.is_file() and not reply.is_symlink():
        content = _tail_text(reply, 1 << 20)
    elif provider in ("claude", "agy") and output.is_file() and not output.is_symlink():
        for line in reversed(_tail_text(output, 4 << 20).splitlines()):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or (event.get("type") or event.get("event")) != "result":
                continue
            if provider == "claude":
                content = event.get("result")
            else:
                data = event.get("result")
                content = (data if isinstance(data, dict) else event).get("response")
            break
    if not isinstance(content, str):
        return None
    return content.splitlines()[-lines:]


def job_page_data(repo, job_id):
    """Collect one job's inspect record plus page-only context, or None for an unknown ID."""
    if not isinstance(job_id, str) or not project.JOB_ID.fullmatch(job_id):
        return None
    config = read_settings(repo)
    with closing(project.open_state(repo)) as db:
        jobs = status_jobs(db, repo)
        if not any(job["id"] == job_id for job in jobs):
            return None
        entry = inspect(db, repo, job_id, jobs)
        history = project.route_history(db, job_id)
        brief = latest_brief(db, job_id)
    with closing(attempts.connect()) as shared:
        rows = list(shared.execute(
            "SELECT * FROM attempts WHERE repo = ? AND job = ? ORDER BY created, id",
            (str(Path(repo).resolve()), job_id),
        ))
    attempt_rows = [{
        "summary": attempts.summary(row),
        "result": json.loads(row["result"]) if row["result"] else None,
        "reply_tail": reply_tail(repo, row["id"], row["provider"]),
    } for row in rows]
    return {
        "title": label(config.get("title"), "Agent Runner"), "job": entry,
        "states": {job["id"]: job["state"] for job in jobs},
        "dependants": [job["id"] for job in jobs if job_id in job["spec"].get("depends_on", [])],
        "route_history": history, "brief": brief, "attempts": attempt_rows,
    }


def _value(value):
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (dict, list)):
        return f"<code>{html.escape(json.dumps(value, ensure_ascii=False, sort_keys=True))}</code>"
    return html.escape(str(value))


def _facts(pairs):
    rows = "".join(f"<dt>{html.escape(str(name))}</dt><dd>{value}</dd>" for name, value in pairs)
    return f'<dl class="job-facts">{rows}</dl>' if rows else "<p>None</p>"


def _record(record, skip=()):
    """Render every field of an untrusted record, escaping all keys and values."""
    if not isinstance(record, dict):
        return f"<p>{_value(record)}</p>"
    return _facts((key, _value(value)) for key, value in record.items() if key not in skip)


def _listing(values, code=False):
    if not values:
        return "<p>None</p>"
    wrap = (lambda text: f"<code>{text}</code>") if code else (lambda text: text)
    return "<ul>" + "".join(f"<li>{wrap(html.escape(str(value)))}</li>" for value in values) + "</ul>"


def _stamp(seconds):
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
        return "—"
    try:
        instant = datetime.fromtimestamp(seconds, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return "—"
    return f'<time datetime="{instant.isoformat()}">{instant:%Y-%m-%d %H:%M:%S UTC}</time>'


def _job_links(ids, states):
    if not ids:
        return "<p>None</p>"
    items = []
    for key in ids:
        name = html.escape(str(key))
        link = (f'<a href="/jobs/{name}">{name}</a>' if isinstance(key, str) and project.JOB_ID.fullmatch(key)
                else name)
        state = states.get(key)
        items.append(f"<li>{link}" + (f" · {html.escape(state)}" if state else "") + "</li>")
    return "<ul>" + "".join(items) + "</ul>"


def _text_block(lines_or_text, summary):
    text = "\n".join(lines_or_text) if isinstance(lines_or_text, list) else lines_or_text
    return (f'<details><summary>{summary}</summary>'
            f'<pre class="text-block">{html.escape(text)}</pre></details>')


def render_job_attempt(index, item, repo_route):
    summary, result = item["summary"], item["result"] or {}
    provider = label(summary.get("provider"))
    model = label(result.get("model") or summary.get("requested_model") or repo_route.get("model"))
    created, finished = summary.get("created"), summary.get("finished")
    elapsed = (max(0, finished - created) if isinstance(finished, (int, float)) and isinstance(created, (int, float))
               else None)
    usage = normalized_usage(result.get("usage"))
    chart = render_attempt(index, {"mode": label(summary.get("mode"), "dispatch"), "elapsed_seconds": elapsed},
                           usage, provider, model)
    reply = result.get("reply")
    worker = (_record(reply) if isinstance(reply, dict)
              else "<p>No parsed worker reply</p>" if item["result"] else "<p>Not collected</p>")
    details = [
        ("Attempt ID", _value(summary.get("id"))), ("State", _value(summary.get("state"))),
        ("Started", _stamp(created)), ("Finished", _stamp(finished)),
        ("Elapsed", html.escape(elapsed_time(elapsed))), ("Deadline", _stamp(summary.get("deadline"))),
    ]
    details += [(key.replace("_", " ").capitalize(), _value(value)) for key, value in summary.items()
                if key not in ("id", "job", "state", "created", "finished", "deadline")]
    extra = (f'<h3>Timing and identity</h3>{_facts(details)}<h3>Worker status</h3>{worker}')
    if item["result"]:
        extra += f'<h3>Collection result</h3>{_record(result, skip=("reply", "usage"))}'
    if item["reply_tail"] is not None:
        count = len(item["reply_tail"])
        extra += _text_block(item["reply_tail"], f"Worker reply · last {count} line{'s' if count != 1 else ''}")
    return chart[:-len("</li>")] + extra + "</li>"


def render_job(page):
    escape = html.escape
    job = page["job"]
    spec = job["spec"]
    key = escape(job["id"])
    title = escape(label(spec.get("title"), job["id"], limit=1000))
    route = job["route"] or {}
    claim_record = job.get("claim") or {}
    completion = job.get("completion") or {}
    latest = job.get("attempt") or {}
    verification = job.get("verification")
    pr_url = (claim_record.get("pr") or {}).get("url") if isinstance(claim_record.get("pr"), dict) else None
    safe_pr = isinstance(pr_url, str) and GITHUB_PR.fullmatch(pr_url)
    pr_number = pr_url.rsplit("/", 1)[-1] if safe_pr else None
    worker = latest.get("state") in attempts.ACTIVE
    working_elapsed = elapsed_time(max(0, time.time() - latest["created"]) if worker else None)
    status_job = {
        "state": job["state"], "attempt_state": latest.get("state"),
        "needs_external_confirmation": latest.get("needs_external_confirmation"),
        "verification_failed": bool(verification and verification.get("status") == "fail"),
        **({"dispatch_queue": job["dispatch_queue"]} if job.get("dispatch_queue") else {}),
    }
    group, marker, status, step = job_status(status_job, pr_number, working_elapsed)
    provider, model = label(route.get("provider")), label(route.get("model"))
    provider_class, style = model_style(provider, model)

    overview = _facts([
        ("State", escape(job["state"])), ("Milestone", _value(spec.get("milestone"))),
        ("Type", _value(spec.get("type"))),
    ])
    extra_spec = [(name, _value(spec[name])) for name in sorted(spec) if name not in (
        "id", "title", "type", "goal", "milestone", "scope", "summary", "depends_on", "may_touch", "leave_alone",
        "docs", "acceptance", "required_tools", "complexity", *project.SCORED_FIELDS, "runtime_seconds",
        "attempt_limit", "token_budget", "escalation_limit", "verification_profile",
    )]
    summary = (f'<h3>Summary</h3><p class="job-description">{escape(spec["summary"])}</p>'
               if isinstance(spec.get("summary"), str) and spec["summary"].strip() else "")
    specification = (
        f'<section class="panel"><h2>Specification</h2>{overview}{summary}'
        f'<h3>Goal</h3><p class="job-description">{escape(str(spec.get("goal", "")))}</p>'
        f'<h3>Scope</h3><p class="job-description">{escape(str(spec.get("scope", "")))}</p>'
        f'<h3>Acceptance checks</h3>{_listing(spec.get("acceptance"))}'
        f'<h3>Docs</h3>{_listing(spec.get("docs"), code=True)}'
        f'<h3>May touch</h3>{_listing(spec.get("may_touch"), code=True)}'
        f'<h3>Leave alone</h3>{_listing(spec.get("leave_alone"), code=True)}'
        f'<h3>Required tools</h3>{_listing(spec.get("required_tools"), code=True)}'
        + (f'<h3>Other fields</h3>{_facts(extra_spec)}' if extra_spec else "") + '</section>'
    )
    dependencies = (
        f'<section class="panel"><h2>Dependencies</h2>'
        f'<h3>Depends on</h3>{_job_links(spec.get("depends_on", []), page["states"])}'
        f'<h3>Depended on by</h3>{_job_links(page["dependants"], page["states"])}</section>'
    )
    scores = _facts((name.replace("_", " ").capitalize(), _value(spec.get(name)))
                    for name in ("complexity", *project.SCORED_FIELDS))
    limits = _facts((name.replace("_", " ").capitalize(), _value(spec.get(name))) for name in (
        "runtime_seconds", "attempt_limit", "token_budget", "escalation_limit", "verification_profile"))
    history = page["route_history"]
    history_items = "".join(
        f'<li>{model_badge(label(entry.get("provider")), label(entry.get("model")))} · '
        f'{_value(entry.get("effort"))} · {_value(entry.get("source"))}'
        f'<p class="job-description">{_value(entry.get("reason"))}</p></li>'
        if isinstance(entry, dict) else f"<li>{_value(entry)}</li>" for entry in history
    )
    route_panel = (
        f'<section class="panel"><h2>Route</h2>'
        + _facts([("Placeholder route", _value(routing.describe(job["placeholder_route"]))),
                  ("Confirmed route", _value(routing.describe(job["confirmed_route"]))),
                  ("Confirmation reason", _value(job["confirmation_reason"]))])
        + (_facts([("Provider", _value(route.get("provider"))), ("Model", _value(route.get("model"))),
                   ("Effort", _value(route.get("effort"))), ("Reason", _value(route.get("reason")))]
                  + [(name.replace("_", " ").capitalize(), _value(value)) for name, value in route.items()
                     if name not in ("provider", "model", "effort", "reason", "confirmation")])
           if job["route"] else "<p>No route selected</p>")
        + f'<h3>Route history</h3>{"<ol>" + history_items + "</ol>" if history_items else "<p>None</p>"}'
        + '</section>'
    )
    queue = (f'<section class="panel"><h2>Scheduled dispatch</h2>{_record(job["dispatch_queue"])}</section>'
             if job.get("dispatch_queue") else "")
    if completion.get("merged_at"):
        merge_state = f"Merged {escape(str(completion['merged_at']))}"
    elif completion.get("accepted_at"):
        merge_state = f"Report accepted {escape(str(completion['accepted_at']))}"
    elif queued := job.get("merge_queue"):
        merge_state = escape(f"{queued['state']} · {queued['reason']}")
    elif job["state"] == "ready":
        merge_state = "Awaiting human merge"
    elif job["state"] in ("merged", "accepted"):
        merge_state = escape(job["state"].capitalize())
    else:
        merge_state = "Not merged"
    pr_link = (f'<a href="{escape(pr_url)}">Pull request #{escape(pr_number)}</a>' if safe_pr
               else "No pull request")
    pr_panel = (f'<section class="panel"><h2>Pull request</h2>{_facts([("Pull request", pr_link), ("Merge state", merge_state)])}'
                + (f'<h3>Completion</h3>{_record(completion)}' if completion else "") + '</section>')
    claim_panel = (f'<section class="panel"><h2>Claim</h2>'
                   + (_record(claim_record) if claim_record else "<p>Not claimed</p>") + '</section>')
    attempt_items = [render_job_attempt(index, item, route) for index, item in enumerate(page["attempts"], 1)]
    attempts_panel = (f'<section class="panel"><h2>Attempts</h2>'
                      + (f'<ul class="attempts-list" aria-label="Attempts">{"".join(attempt_items)}</ul>'
                         if attempt_items else "<p>No attempts</p>") + '</section>')
    if verification:
        tests = verification.get("tests") or []
        test_items = "".join(
            f'<li><strong>{_value(test.get("id"))}</strong> · {_value(test.get("status"))}'
            f'{_record(test, skip=("id", "status"))}</li>' if isinstance(test, dict) else f"<li>{_value(test)}</li>"
            for test in tests
        )
        verification_body = (_record(verification, skip=("tests",))
                             + f'<h3>Tests</h3>{"<ul>" + test_items + "</ul>" if test_items else "<p>None</p>"}')
    else:
        verification_body = "<p>Not verified</p>"
    verification_panel = f'<section class="panel"><h2>Verification</h2>{verification_body}</section>'
    brief = page["brief"]
    brief_panel = (f'<section class="panel"><h2>Latest brief</h2>'
                   + (_text_block(brief["content"], f"Brief version {escape(str(brief['version']))}") if brief
                      else "<p>No brief</p>") + '</section>')
    page_title = escape(page["title"])
    heading = f"{key}" + (f" · {title}" if title != key else "")
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{heading} · {page_title}</title>
<style>{WORKSPACE_STYLE}</style>
</head>
<body>
<main class="job-page">
<a class="back-link" href="/">← {page_title} overview</a>
<section class="panel job-header model-colour {provider_class}" style="{style}">
<h1>{heading}</h1>
<p class="job-meta"><span class="badge job-status status-{group} model-colour {provider_class}" style="{style}"><span aria-hidden="true">{marker}</span> {status}</span>
<strong>{step}</strong>{model_badge(provider, model)}<a href="/jobs/{key}.json">JSON</a></p>
</section>
<div class="workspace-grid">
<div class="workspace-main">
{specification}
{dependencies}
</div>
<div class="workspace-sidebar">
{route_panel}
{queue}
<section class="panel"><h2>Scores</h2>{scores}</section>
<section class="panel"><h2>Limits</h2>{limits}</section>
{claim_panel}
{pr_panel}
</div>
</div>
{attempts_panel}
{verification_panel}
{brief_panel}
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


def quota_refresh_interval(config):
    interval = config.get("quota_refresh_seconds", 60)
    if type(interval) is not int or (interval != 0 and interval < 30):
        raise ValueError("workspace.quota_refresh_seconds must be 0 or an integer of at least 30")
    return interval


def refresh_worker_quota(provider, account, stopped):
    # The quota command calls provider_quota.refresh. Isolate its process group
    # so a deadline or workspace shutdown can also stop the provider CLI.
    argv = [sys.executable, "-B", "-m", "agentrun", "quota", "--provider", provider,
            "--account", account, "--refresh", "--json"]
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True) as child:
        deadline = time.monotonic() + QUOTA_REFRESH_TIMEOUT
        try:
            while not stopped.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "timed out", None
                try:
                    output, _ = child.communicate(timeout=min(remaining, 0.1))
                except subprocess.TimeoutExpired:
                    continue
                if child.returncode:
                    # Provider errors may contain credentials or local paths.
                    return "failed", (child.returncode, hashlib.sha256(output).digest())
                return None
        finally:
            if child.returncode is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()


def refresh_workspace_quota(workers, interval, stopped):
    reported = set()
    while not stopped.is_set():
        started = time.monotonic()
        for provider, account in workers:
            if stopped.is_set():
                return
            try:
                error = refresh_worker_quota(provider, account, stopped)
            except OSError as exc:
                error = ("could not start or read the quota command", exc.errno)
            if error is not None and (provider, error) not in reported:
                reported.add((provider, error))
                print(f"Workspace {provider} quota refresh {error[0]}", file=sys.stderr)
        delay = min(interval, threading.TIMEOUT_MAX) - (time.monotonic() - started)
        stopped.wait(max(0, delay))


def _serve(repo, port, ready, lifetime):
    config = read_settings(repo)
    refresh_interval = quota_refresh_interval(config)
    workers_config = policy.settings(repo)["workers"] if refresh_interval else None
    workers = [
        (provider, entry.get("account", "default"))
        for provider, entry in workers_config.items()
        if provider in ("codex", "agy") and isinstance(entry, dict)
    ] if isinstance(workers_config, dict) else []
    extra_hosts = config.get("allowed_hosts", [])
    if not isinstance(extra_hosts, list) or any(
        not isinstance(host, str) or not host for host in extra_hosts
    ):
        raise ValueError("workspace.allowed_hosts must be a list of nonempty hostnames")
    allowed_hosts = {"127.0.0.1", "localhost", *extra_hosts}
    build(repo)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            # Only the overview and validated job pages exist; nothing else under .agentrun is served.
            match = JOB_PATH.fullmatch(self.path)
            job_id = match[1] if match and project.JOB_ID.fullmatch(match[1]) else None
            if self.path not in ("/", "/index.html", "/tokens") and job_id is None:
                self.send_error(404)
                return
            host = self.headers.get("Host", "").split(":", 1)[0]
            if host not in allowed_hosts:
                self.send_error(403)
                return
            content_type = "text/html; charset=utf-8"
            try:
                if self.path == "/tokens":
                    body = render_tokens(state(repo, read_settings(repo))).encode()
                elif job_id is None:
                    body = render(state(repo, read_settings(repo)), job_pages=True).encode()
                else:
                    page = job_page_data(repo, job_id)
                    if page is None:
                        self.send_error(404)
                        return
                    if match[2]:
                        body = json.dumps(page["job"], allow_nan=False).encode()
                        content_type = "application/json"
                    else:
                        body = render_job(page).encode()
            except Exception:
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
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
        refresher = None
        try:
            if workers:
                refresher = threading.Thread(
                    target=refresh_workspace_quota, args=(workers, refresh_interval, stopped),
                    name="workspace-quota-refresh", daemon=True,
                )
                refresher.start()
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
            if refresher is not None and refresher.ident is not None:
                refresher.join()
            if watcher is not None and watcher.ident is not None:
                watcher.join()

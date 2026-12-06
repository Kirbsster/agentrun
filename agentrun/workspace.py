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
            pr = pr if isinstance(pr, str) and re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[0-9]+", pr) else None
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

    quota_rows = {}
    workers_config = policy.settings(repo).get("workers")
    if isinstance(workers_config, dict):
        for provider, entry in workers_config.items():
            if provider not in project.PROVIDERS or not isinstance(entry, dict):
                continue
            account = entry.get("account", "default")
            max_age = policy.count(policy.shared(), "quota_max_age_seconds")
            report = quota.status(account, max_age) if provider == "claude" else provider_quota.status(provider, account, max_age)
            quota_rows[provider] = [
                {key: window[key] for key in ("window", "pool", "status", "used_percentage", "resets_at") if key in window}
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
        pr = f'<a href="{escape(job["pr"])}">Pull request</a>' if job["pr"] else ""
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
        cards.append(
            f'<details id="job-{escape(job["id"])}"><summary>{escape(job["title"])}'
            f'<small>{escape(job["state"] + activity + dependencies)}</small></summary>'
            f'<p>{escape(job["summary"])}</p><p>{provider}</p><p>{escape(usage)}</p>{pr}{charts}</details>'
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
    milestone = items(milestone_rows) if milestone_rows else ""
    quotas = []
    for provider, windows in data["quota"].items():
        for window in windows:
            amount = f"{window['used_percentage']:g}% used" if "used_percentage" in window else ""
            reset = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(window["resets_at"])) if window.get("resets_at") else ""
            quotas.append(escape(" · ".join(part for part in (
                provider, window.get("pool"), window["window"], window["status"], amount, reset,
            ) if part)))
        if not windows:
            quotas.append(escape(f"{provider} · unknown"))
    designs = "".join(f'<details id="{escape(design["id"])}"><summary>{escape(design["title"])}</summary>'
                      f'<p>{escape(design["summary"])}</p></details>' for design in data["designs"])
    title = escape(data["title"])
    metrics = data["metrics"]
    percent = round(100 * data["complete"] / len(data["jobs"])) if data["jobs"] else 0
    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{title}</title>
<style>
:root {{color-scheme: light dark; font-family: system-ui,sans-serif}}
body {{margin:0; line-height:1.5}}
main {{max-width:44rem; margin:auto; padding:1.25rem}}
details {{border:1px solid GrayText; padding:0 .75rem; margin:.65rem 0; border-radius:.5rem}}
summary {{min-height:2.75rem; padding:.45rem 0; cursor:pointer}}
small {{display:block; color:GrayText}}
a {{display:inline-block; padding:.6rem .1rem}}
</style>
<main>
<h1>{title}</h1>
<p>{data["complete"]} of {len(data["jobs"])} jobs complete · {percent}%</p>
{milestone}
<h2>Jobs</h2>
{"".join(cards) or "<p>No jobs planned</p>"}
<h2>Active workers</h2>{workers}
<h2>Issues</h2>{issues or "<p>None</p>"}
<p>{data.get("feedback_open", 0)} artifact comments to review</p>
<h2>Quota</h2>{items(quotas)}
<h2>Metrics</h2>
<p>{metrics["verified_on_first_check"]} of {metrics["jobs_checked"]} jobs passed their first verification.</p>
<p>{metrics["attempts_with_reported_usage"]} attempts reported usage · {metrics["lessons"]} lessons · Manager usage unknown</p>
{("<h2>Designs</h2>" + designs) if designs else ""}
</main>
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

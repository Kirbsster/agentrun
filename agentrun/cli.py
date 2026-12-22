"""Command-line entry point."""

import argparse
import json
import shlex
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

from . import attempts, claim, dashboard, feedback, handoffs, interviews, lifecycle, processes, project
from . import manager, policy, provider_quota, quota, records, routing, session, verify, workspace


def add_command(subcommands, name, **kwargs):
    parser = subcommands.add_parser(name, **kwargs)
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="Emit machine-readable JSON")
    return parser


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="agentrun")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    commands = parser.add_subparsers(dest="command", required=True)

    def project_command(name):
        command = add_command(commands, name)
        command.add_argument("--repo", type=Path, default=Path.cwd())
        return command

    project_command("init").add_argument("--project")
    new = project_command("new")
    new.add_argument("name")
    new.add_argument("provider")
    new.add_argument("--no-remote-control", action="store_true")
    new.add_argument("--no-statusline", action="store_true")
    new.add_argument(
        "--no-proxy-setup", action="store_true",
        help="Print the setup command for a missing Tailscale mapping",
    )
    manager_actions = add_command(commands, "manager").add_subparsers(dest="action", required=True)
    add_command(manager_actions, "instructions")
    plan = project_command("plan")
    actions = plan.add_subparsers(dest="action", required=True)
    for action in ("add", "edit"):
        add_command(actions, action).add_argument("file", type=Path)
    add_command(actions, "remove").add_argument("job")
    add_command(actions, "list")

    route = project_command("route")
    route.add_argument("job")
    route.add_argument("--provider", choices=project.PROVIDERS)
    route.add_argument("--model")
    route.add_argument("--effort")
    route.add_argument("--reason")
    route.add_argument("--pin", action="store_true", help="Keep this route fixed at dispatch")
    route.add_argument("--approved", metavar="REASON",
                       help="The human's approval for a tier listed in routing.require_approval")
    route_report = project_command("routing").add_subparsers(dest="action", required=True)
    add_command(route_report, "report")
    add_command(route_report, "show", help="Show the agreed ladders, approval gates and quota order")
    ladder = add_command(route_report, "ladder", help="Set one provider's ladder, lowest tier first")
    ladder.add_argument("provider", choices=project.PROVIDERS)
    ladder.add_argument("tiers", nargs="+", metavar="MODEL/EFFORT")
    gates = add_command(route_report, "approval", help="Set which tiers need the human's approval")
    gates.add_argument("--efforts", nargs="*", default=None)
    gates.add_argument("--models", nargs="*", default=None, metavar="SUBSTRING")
    order = add_command(route_report, "quota-order", help="Prefer the equivalent tier whose quota resets soonest")
    order.add_argument("setting", choices=("on", "off"))
    project_command("retro").add_argument("--proposal", type=Path)

    brief = project_command("brief")
    brief.add_argument("job")
    brief.add_argument("--show", action="store_true")
    project_command("claim").add_argument("job")
    unclaim_cmd = project_command("unclaim")
    unclaim_cmd.add_argument("job")
    unclaim_cmd.add_argument("--force", action="store_true",
                             help="Discard local changes or commits in the claim worktree")
    for name in ("dispatch", "followup", "retry", "escalate"):
        execution = project_command(name)
        execution.add_argument("job")
        execution.add_argument("--override-quota", metavar="REASON")
        if name == "dispatch":
            execution.add_argument("--when-quota-allows", action="store_true", help="Queue until a blocking quota window resets")
            execution.add_argument("--not-before", metavar="TIME", help="Queue until an ISO-8601 time or a duration such as 90m")
        if name == "followup":
            execution.add_argument("message")
        if name in ("retry", "escalate"):
            execution.add_argument("--reason", required=True)
        if name == "escalate":
            execution.add_argument("--model")
            execution.add_argument("--effort")
    collect = project_command("collect")
    collect.add_argument("job")
    collect.add_argument("--reparse", action="store_true", help="Reparse a saved reply after a parsing failure")
    verify_command = project_command("verify")
    verify_command.add_argument("job")
    verify_command.add_argument("--override-worker-status", metavar="REASON",
                                help="Run verification even when the worker STATUS was not a success")
    for name in ("cancel", "inspect", "ready", "merged", "accept"):
        command = project_command(name)
        command.add_argument("job")
        if name == "ready":
            command.add_argument("--no-wait-ci", action="store_true",
                                 help="Mark ready without waiting for verification.tests_in_ci")
    for name in ("workers", "recover"):
        project_command(name)
    merge_queue = project_command("merge-queue").add_subparsers(dest="action", required=True)
    for action in ("run", "status", "pause", "resume"):
        add_command(merge_queue, action)
    add_command(merge_queue, "remove").add_argument("job")
    wait = project_command("wait")
    wait.add_argument("job", nargs="?")
    wait.add_argument("--any", action="store_true", help="Wait for any attempt")
    wait.add_argument("--timeout", type=float, metavar="SECONDS")
    logs = project_command("logs")
    logs.add_argument("job")
    logs.add_argument("--follow", action="store_true")
    logs.add_argument("--lines", type=int, default=10)
    logs.add_argument("--stream", choices=("stdout.jsonl", "stderr.log", "supervisor.log"), default="stderr.log")
    project_command("status")
    trial = project_command("trial-merge")
    trial.add_argument("left")
    trial.add_argument("right")
    trial.add_argument("--profile", default="fast")
    dashboard = project_command("dashboard")
    dashboard_mode = dashboard.add_mutually_exclusive_group()
    dashboard_mode.add_argument("--watch", action="store_true")
    dashboard_mode.add_argument("--interactive", action="store_true")
    project_command("tmux").add_argument("--name", default="agentrun")
    lesson = project_command("lesson")
    lesson_actions = lesson.add_subparsers(dest="action", required=True)
    lesson_add = add_command(lesson_actions, "add")
    lesson_add.add_argument("text")
    lesson_add.add_argument("--job", required=True)
    lesson_add.add_argument("--tag", choices=records.TAGS, required=True)
    workspace_parser = project_command("workspace")
    workspace_actions = workspace_parser.add_subparsers(dest="action", required=True)
    add_command(workspace_actions, "build")
    publish = add_command(workspace_actions, "publish")
    publish.add_argument("--record-slug")
    publish.add_argument("--record-version")
    publish.add_argument("--record-hash")
    publish.add_argument("--private-confirmed", action="store_true")
    serve = add_command(workspace_actions, "serve")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--ready-fd", type=int, help=argparse.SUPPRESS)
    serve.add_argument("--lifetime-fd", type=int, help=argparse.SUPPRESS)
    interview = project_command("interview").add_subparsers(dest="action", required=True)
    add_command(interview, "list")
    add_command(interview, "models").add_argument("--provider", choices=project.PROVIDERS, required=True)
    interview_run = add_command(interview, "run")
    interview_run.add_argument("manifest", type=Path)
    interview_run.add_argument("--approved", action="store_true")
    selection = interview_run.add_mutually_exclusive_group()
    selection.add_argument("--model")
    selection.add_argument("--all", action="store_true")
    selection.add_argument("--new-models", action="store_true")
    interview_run.add_argument("--override-quota", metavar="REASON")
    for name in ("results", "compare", "grade", "publish"):
        command = add_command(interview, name)
        command.add_argument("run")
        if name == "grade":
            command.add_argument("file", type=Path)
        if name == "publish":
            command.add_argument("--version", required=True)
    feedback_parser = project_command("feedback")
    feedback_actions = feedback_parser.add_subparsers(dest="action", required=True)
    add_command(feedback_actions, "import").add_argument("file", type=Path)
    add_command(feedback_actions, "list").add_argument("--all", action="store_true")
    resolve = add_command(feedback_actions, "resolve")
    resolve.add_argument("id")
    resolve.add_argument("--note", required=True)
    handoff = project_command("handoff").add_subparsers(dest="action", required=True)
    handoff_start = add_command(handoff, "start")
    handoff_start.add_argument("job")
    handoff_start.add_argument("--kind", choices=("interactive", "cloud"), required=True)
    handoff_start.add_argument("--session", required=True)
    handoff_start.add_argument("--override-quota")
    handoff_finish = add_command(handoff, "finish")
    handoff_finish.add_argument("job")
    how = handoff_finish.add_mutually_exclusive_group(required=True)
    how.add_argument("--result", type=Path)
    how.add_argument("--stopped-confirmed", action="store_true")

    quota_parser = project_command("quota")
    quota_parser.add_argument("--provider", choices=project.PROVIDERS)
    quota_parser.add_argument("--account", help="Local account alias")
    quota_parser.add_argument("--max-age", type=int, default=1800, metavar="SECONDS")
    mode = quota_parser.add_mutually_exclusive_group()
    mode.add_argument("--capture-claude-statusline", action="store_true", help="Receive Claude Code JSON on stdin")
    mode.add_argument("--refresh", action="store_true", help="Read Codex or Antigravity quota now")
    mode.add_argument("--claude-settings", action="store_true", help="Print a Claude Code statusLine settings object")

    return parser.parse_args(argv)


def configured_account(repo, provider):
    try:
        workers = policy.settings(repo).get("workers", {})
    except (OSError, ValueError):
        return "default"
    entry = workers.get(provider) if isinstance(workers, dict) else None
    if isinstance(entry, dict) and isinstance(entry.get("account"), str) and entry["account"]:
        return entry["account"]
    return "default"


def quota_command(args):
    provider = args.provider or "claude"
    account = configured_account(args.repo, provider) if args.account is None else args.account
    if (args.capture_claude_statusline or args.claude_settings) and provider != "claude":
        raise ValueError("Claude status-line options require the Claude provider")
    if args.max_age <= 0:
        raise ValueError("Maximum quota age must be positive")
    if args.capture_claude_statusline:
        count = quota.capture(quota.read_frame(sys.stdin.buffer), account)
        return {"updated": count}, None
    if args.claude_settings:
        executable = session.agentrun_executable()
        summary = quota.claude_settings_json(account, executable or "agentrun")
        settings = json.loads(summary)
        if executable is None:
            # Preserve the PATH-based callback when inspecting settings from a source checkout.
            statusline = settings["statusLine"]
            command = shlex.split(statusline["command"])
            statusline["command"] = shlex.join(["agentrun", *command[1:]])
            summary = json.dumps(settings, indent=2)
        return settings, summary
    if args.refresh:
        provider_quota.refresh(provider, account)
    elif args.provider is None and args.account is None:
        workers = policy.settings(args.repo)["workers"]
        reports = [
            quota_report(name, entry.get("account", "default"), args.max_age)
            for name, entry in workers.items()
            if name in project.PROVIDERS and isinstance(entry, dict)
        ] if isinstance(workers, dict) else []
        if reports:
            return [result for result, _ in reports], "\n\n".join(summary for _, summary in reports)
    return quota_report(provider, account, args.max_age)


def quota_report(provider, account, max_age):
    if provider == "claude":
        result = quota.status(account, max_age)
    else:
        result = provider_quota.status(provider, account, max_age)
    rendered = [f"{provider} account {result['account']}"]
    if not result["windows"]:
        rendered.append("Quota unknown")

    for window in result["windows"]:
        name = window["window"]
        if "pool" in window:
            name = f"{window['pool']} / {name}"
        line = f"{name}: {window['status']}"
        if "used_percentage" in window:
            line += f" · {window['used_percentage']:g}% used"
            if window.get("resets_at") is not None:
                line += f" · reset at Unix {window['resets_at']}"
        rendered.append(line)
    return result, "\n".join(rendered)


def run(args):
    if args.command == "quota":
        return quota_command(args)
    if args.command == "manager":
        instructions = manager.manager_instructions()
        return {"instructions": instructions}, instructions
    if args.command == "init":
        result = project.init(args.repo, args.project or args.repo.resolve().name)
        return result, f"Project {result['project']} at {result['repo']}"
    if args.command == "workspace":
        repo = args.repo.resolve()
        with closing(project.open_state(repo)):
            pass
        if args.action == "serve":
            workspace.serve(repo, args.port, ready_fd=args.ready_fd, lifetime_fd=args.lifetime_fd)
            return None, None
        if args.action == "build":
            result = workspace.build(repo)
            return result, result["file"]
        result = workspace.publish(repo, args)
        previous = result["previous"]
        if result["due"]:
            source = f"Publish {result['file']} as a private Claude Artifact. Verify visibility before recording it."
        elif result["changed"]:
            source = "Snapshot changed. The configured publication interval has not elapsed."
        else:
            source = "Snapshot matches the last published version."
        previous = f"\nPrevious artifact {previous['slug']} · version {previous['version']}" if previous else ""
        return result, source + previous + f"\nSHA-256 {result['sha256']}"
    if args.command == "lesson":
        return records.lesson(args.repo.resolve(), args.text, args.job, args.tag), f"Lesson recorded · {args.job}"
    if args.command == "dashboard":
        repo = args.repo.resolve()
        if args.interactive:
            if args.json:
                raise ValueError("Use dashboard without --json for the interactive display")
            dashboard.create(repo).run()
            return None, None
        previous = None
        while True:
            data = workspace.state(repo, workspace.read_settings(repo))
            lines = [f"{data['title']} · {data['complete']} / {len(data['jobs'])} complete"]
            for job in data["jobs"]:
                worker = data["workers"].get(job["id"])
                elapsed = f" · {int((time.time() - worker['started_at']) // 5) * 5}s" if worker else ""
                detail = (attempts.queue_description(job["dispatch_queue"]) if job.get("dispatch_queue")
                          else job["attempt_state"] or "no attempt")
                lines.append(f"{job['id']} · {job['state']} · {detail}" + elapsed)
            for provider, windows in data["quota"].items():
                labels = [f"{window['window']} {window.get('used_percentage', 'unknown')}% used ({window['status']})"
                          if 'used_percentage' in window else f"{window['window']} {window['status']}"
                          for window in windows]
                lines.append(f"{provider} quota · " + (", ".join(labels) or "unknown"))
            text = "\n".join(lines)
            if not args.watch:
                return data, text
            if text != previous:
                print(json.dumps(data) if args.json else text, flush=True)
                previous = text
            time.sleep(2)
    if args.command == "tmux":
        repo = args.repo.resolve()
        with closing(project.open_state(repo)):
            pass
        if not project.JOB_ID.fullmatch(args.name):
            raise ValueError("tmux session name must be a simple identifier")
        target = f"={args.name}"
        result = processes.run(["tmux", "has-session", "-t", target], cwd=repo)
        if result.returncode == 0:
            raise ValueError(f"tmux session {args.name} already exists")
        claim.invoke(["tmux", "new-session", "-d", "-s", args.name, "-c", str(repo)], repo)
        panel = ["env", f"PYTHONPATH={attempts.module_env()['PYTHONPATH']}", sys.executable, "-m", "agentrun",
                 "dashboard", "--repo", str(repo), "--watch"]
        claim.invoke(["tmux", "split-window", "-h", "-t", args.name, "-c", str(repo), shlex.join(panel)], repo)
        return {"session": args.name}, f"Attach using tmux attach -t {shlex.quote(args.name)}"
    execution = {"dispatch", "followup", "retry", "escalate", "collect", "cancel", "workers", "recover", "wait", "logs"}
    if args.command in execution:
        repo = args.repo.resolve()
        with closing(project.open_state(repo)):
            pass
        if args.command == "workers":
            result = attempts.workers(repo)
            return result, "\n".join(f"{row['job']} · {row['provider']} · {row['state']}" for row in result) or "No attempts"
        if args.command == "recover":
            result = attempts.recover(repo)
            result.extend(lifecycle.recover_queue(repo))
            schedules = [f"{row['job']} · {row['recovery']}" + (f" · {row['error']}" if row["error"] else "")
                         for row in result if "recovery" in row]
            return result, "\n".join([f"Reconciled {len(result) - len(schedules)} attempts", *schedules])
        if args.command == "wait":
            if args.any and args.job:
                raise ValueError("Specify a job or --any")
            if args.timeout is not None and not 0 <= args.timeout <= 86400:
                raise ValueError("Wait timeout must be from 0 to 86400 seconds")
            result = attempts.wait(repo, args.job, args.timeout)
        elif args.command == "logs":
            if not 1 <= args.lines <= 100:
                raise ValueError("Log tail must contain from 1 to 100 lines")
            if args.follow:
                previous = None
                while True:
                    tail = attempts.log_tail(repo, args.job, args.lines, args.stream)
                    if tail != previous and tail:
                        progress = json.dumps(tail) if args.json else "\n".join(tail)
                        print(progress, flush=True)
                        previous = tail
                    if attempts.wait(repo, args.job, 0)["state"] in attempts.TERMINAL:
                        break
                    time.sleep(0.5)
                return None, None
            tail = attempts.log_tail(repo, args.job, args.lines, args.stream)
            return tail, "\n".join(tail)
        elif args.command in ("dispatch", "followup", "retry", "escalate"):
            note = (args.message if args.command == "followup"
                    else args.reason if args.command in ("retry", "escalate") else None)
            extra = {"model": args.model, "effort": args.effort} if args.command == "escalate" else {}
            if args.command == "dispatch":
                extra = {"when_quota_allows": args.when_quota_allows, "not_before": args.not_before}
            result = attempts.dispatch(repo, args.job, args.override_quota, mode=args.command, note=note, **extra)
        elif args.command == "collect":
            result = attempts.collect(repo, args.job, reparse=args.reparse)
        else:
            result = getattr(attempts, args.command)(repo, args.job)
        description = f"{result['job'] or 'Any attempt'} · {result['state']}"
        if "start_at" in result:
            description += f" · {attempts.queue_description(result)}"
            if result["error"]:
                description += f" · {result['error']}"
        if args.command == "collect" and result.get("provider_error"):
            description += f" · {result['provider_error']}"
        if args.command == "collect" and result.get("failure_reason"):
            description += f" · {result['failure_reason']}"
        return result, description
    with closing(project.open_state(args.repo)) as db:
        repo = args.repo.resolve()
        if args.command == "merge-queue":
            if args.action == "run":
                result = lifecycle.run_queue(repo)
            elif args.action == "status":
                result = lifecycle.queue_status(db, repo)
            else:
                result = lifecycle.change_queue(db, repo, args.action, getattr(args, "job", None))
                if args.action == "resume":
                    lifecycle.launch_queue(db, repo)
            return result, lifecycle.describe_queue(result)
        if args.command == "retro":
            result = records.retrospective(repo, args.proposal)
            return result, json.dumps(result, indent=2)
        if args.command == "interview":
            if args.action == "run":
                result = interviews.run(repo, args.manifest, approved=args.approved,
                                        override=args.override_quota, model=args.model, new_models=args.new_models)
            elif args.action == "list":
                result = interviews.listing(repo)
            elif args.action == "models":
                result = interviews.discover(repo, args.provider)
            elif args.action == "results":
                _, result = interviews.load(repo, args.run)
            elif args.action == "compare":
                result = interviews.comparison(repo, args.run)
            elif args.action == "grade":
                result = interviews.grade(repo, args.run, args.file)
            else:
                result = interviews.publish(repo, args.run, args.version)
            return result, json.dumps(result, indent=2)
        if args.command == "routing" and args.action == "report":
            result = routing.report(db, repo)
            return result, json.dumps(result, indent=2)
        if args.command == "routing":
            result = routing.update_settings(repo, args)
            lines = [f"{name}: " + " → ".join(f"{tier['model']}/{tier['effort']}" for tier in tiers)
                     for name, tiers in result["ladders"].items()] or ["No ladders agreed yet"]
            gates = result["require_approval"]
            lines.append("Needs approval: efforts " + (", ".join(gates["efforts"]) or "none")
                         + "; models containing " + (", ".join(gates["models"]) or "none"))
            lines.append("Quota order: " + ("use the soonest-resetting quota first" if result["prefer_expiring_quota"] else "off"))
            return result, "\n".join(lines)
        if args.command == "handoff":
            if args.action == "start":
                result = handoffs.start(repo, args.job, args.kind, args.session, args.override_quota)
                return result, f"{args.job} · share the brief with the selected Claude session · {result.get('brief_file', 'already prepared')}"
            result = handoffs.finish(repo, args.job, args.result, stopped=args.stopped_confirmed)
            return result, f"{args.job} · {result['state']} · see collect"
        if args.command == "feedback":
            if args.action == "import":
                result = feedback.ingest(db, feedback.load_export(args.file))
                return result, f"Imported {result['imported']} comments · {result['duplicates']} duplicates"
            if args.action == "resolve":
                return feedback.resolve(db, args.id, args.note), f"{args.id} · resolved"
            result = feedback.items(db, all_items=args.all)
            return result, "\n".join(f"{row['id']} · {row['anchor']}" for row in result) or "No feedback"
        if args.command == "plan" and args.action in ("add", "edit"):
            with args.file.open(encoding="utf-8") as file:
                spec = json.load(file)
            existing = db.execute("SELECT state, spec FROM jobs WHERE id = ?", (spec.get("id"),)).fetchone()
            if (args.action == "edit" and existing and existing["state"] in project.AMENDABLE_STATES
                    and json.loads(existing["spec"]).get("may_touch") != spec.get("may_touch")):
                # Reserve the new paths first so a conflict leaves the job unchanged.
                claim.amend_scope(repo, spec["id"], project.validate_job(dict(spec))["may_touch"])
            result = project.save_job(db, spec, replace=args.action == "edit")
            suffix = " · amended; the next attempt gets a fresh brief" if result.get("amended") else ""
            return result, f"{result['id']} · {result['state']}{suffix}"
        if args.command == "plan" and args.action == "remove":
            result = project.remove_job(db, args.job)
            return result, f"{result['id']} · removed"
        if args.command == "route":
            selection = (args.provider, args.model, args.effort, args.reason)
            if not args.pin and not any(value is not None for value in selection):
                result = routing.recommend(db, repo, args.job)
                return result, json.dumps(result, indent=2)
            if not all(value is not None for value in selection):
                raise ValueError("Explicit routing requires --provider, --model, --effort and --reason")
            gated = routing.needs_approval(routing.routing_policy(policy.settings(repo)),
                                           {"provider": args.provider, "model": args.model, "effort": args.effort})
            if gated and not (args.approved and args.approved.strip()):
                raise ValueError(f"{args.provider} / {args.model} / {args.effort} needs the human's approval "
                                 "(routing.require_approval): pass --approved \"who approved and why\"")
            reason = args.reason + (f" · approved: {args.approved.strip()}" if gated else "")
            result = project.route(db, args.job, args.provider, args.model, args.effort, reason, pin=args.pin)
            ladders = routing.ladders(policy.settings(repo))
            tiers = ladders.get(args.provider)
            summary = f"{args.job} · {args.provider} / {args.model} / {args.effort}"
            if tiers and (args.model, args.effort) not in [(t["model"], t["effort"]) for t in tiers]:
                warning = f"{args.provider} / {args.model} / {args.effort} is not on routing.ladders.{args.provider}"
                result["on_ladder"] = False
                result["warning"] = warning
                summary += f" · warning: {warning}"
            return result, summary
        if args.command == "brief":
            result = project.brief(db, args.job, show=args.show)
            return result, result.get("content") or f"{args.job} · brief v{result['version']}"
        if args.command == "claim":
            result = claim.claim(db, args.repo, args.job)
            location = result["pr"]["url"] if result["pr"] else result["worktree"]
            return result, f"{args.job} · claimed · {location}"
        if args.command == "unclaim":
            result = lifecycle.unclaim(db, repo, args.job, force=args.force)
            return result, f"{args.job} · unclaimed · {result['state']}"
        if args.command == "verify":
            result = lifecycle.verify_job(db, repo, args.job, override_worker_status=args.override_worker_status)
            text = f"{args.job} · verification {result['status']}"
            flakes = [suite["id"] for suite in result.get("tests", []) if suite.get("status") == "flake"]
            if flakes:
                text += f" · flaky (passed on rerun): {', '.join(flakes)}"
            if result.get("scope_notes"):
                text += f" · outside may_touch: {', '.join(result['scope_notes'])}"
            if result.get("reused"):
                text += " · reused the passing report for this head"
            return result, text
        if args.command == "trial-merge":
            result = verify.trial_merge(db, repo, args.left, args.right, args.profile)
            return result, f"{args.left} + {args.right} · trial merge {result['status']}"
        if args.command == "ready":
            result = lifecycle.ready(db, repo, args.job, wait_ci=not args.no_wait_ci)
            queued = result.get("merge_queue")
            detail = f" · {queued['state']} · {queued['reason']}" if queued else ""
            return result, f"{args.job} · ready · {result['pr']['url']}{detail}"
        if args.command in ("merged", "accept"):
            result = lifecycle.finalize(db, repo, args.job, report_only=args.command == "accept")
            note = f" · worktree {result['cleanup']}" if result["cleanup"] else ""
            return result, f"{args.job} · {result['state']}{note}"
        with db:
            db.execute("BEGIN")
            result = project.status(db)
            attempts.show_schedules(db, result["jobs"])
            lifecycle.show_auto_dispatch(db, result["jobs"])
        attempts.show_failures(repo, result["jobs"])
        if args.command == "inspect":
            entry = workspace.inspect(db, repo, args.job, result["jobs"])
            return entry, json.dumps(entry, indent=2)
        jobs = []
        for job in result["jobs"]:
            line = f"{job['id']} · {job['state']} · {job['spec']['title']}"
            if job["placeholder_route"] or job["confirmed_route"]:
                line += f" · Placeholder {routing.describe(job['placeholder_route'])}"
            if job["confirmed_route"]:
                line += f" · Confirmed {routing.describe(job['confirmed_route'])} · {job['confirmation_reason']}"
            if entry := job.get("dispatch_queue"):
                line += f" · {attempts.queue_description(entry)}"
                if entry["error"]:
                    line += f" · scheduled dispatch failed · {entry['error']}"
            if auto := job.get("auto_dispatch"):
                line += f" · auto-dispatch {auto['state']} · {auto['reason']}"
            if reason := job.get("failure_reason"):
                line += f" · {reason}"
            jobs.append(line)
        return result, "\n".join([result["project"], *jobs])


def update_outputs(args, result):
    command = args.command
    changes = {"init", "route", "brief", "claim", "unclaim", "dispatch", "followup", "retry", "escalate", "collect", "cancel", "recover",
               "verify", "ready", "merged", "accept", "lesson", "handoff"}
    if (command not in changes and not (command == "plan" and args.action in ("add", "edit", "remove"))
            and not (command == "merge-queue" and args.action != "status")
            and not (command == "feedback" and args.action in ("import", "resolve"))):
        return
    repo = args.repo.resolve()
    if command == "route":
        if args.provider is None:
            return
        records.emit(repo, "route", verify.digest(result), args.job,
                     provider=result["provider"], model=result["model"], effort=result["effort"],
                     reason=result["reason"])
    if command not in ("dispatch", "followup", "retry", "escalate", "collect", "verify", "ready", "merged", "accept"):
        workspace.snapshot(repo)
        return
    job = args.job
    with closing(project.open_state(repo)) as db:
        row = project.get_job(db, job)
        route = json.loads(row["route"]) if row["route"] else {}
    if command in ("dispatch", "followup", "retry", "escalate"):
        if "start_at" not in result:
            attempts.record_dispatch(repo, result, route, args.override_quota)
        workspace.snapshot(repo)
        return
    events = {"collect": "return", "verify": "verify", "ready": "pr_ready", "merged": "merge", "accept": "accept"}
    key = result.get("attempt") or result.get("id") or verify.digest(result)
    fields = {"provider": route.get("provider"), "model": result.get("model") or route.get("model"),
              "effort": route.get("effort"), "status": result.get("state") or result.get("status")}
    if command == "collect":
        fields["cli_version"] = result.get("cli_version")
        fields["attempt_mode"] = result.get("mode")
        fields["prior_attempt"] = result.get("prior_attempt")
        fields["usage"] = result["usage"]
        fields["measurement"] = "reported" if result["usage"] is not None else "unknown"
        fields["execution_state"] = result["execution_state"]
        fields["elapsed_seconds"] = result["elapsed_seconds"]
    if command == "verify":
        fields["verified_head"] = result["head"]
        fields["scope_violations"] = len(result["scope_violations"])
        fields["scope_notes"] = len(result.get("scope_notes", []))
        if result.get("worker_status_overridden"):
            fields["worker_status_override_reason"] = result.get("worker_status_override_reason")
    event = "return_reparsed" if command == "collect" and result.get("previous_collection") else events[command]
    records.emit(repo, event, key, job, **fields)
    if command == "ready" and result.get("merge_queue", {}).get("state") == "queued":
        with closing(project.open_state(repo)) as db:
            lifecycle.launch_queue(db, repo)
    workspace.snapshot(repo)


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.command == "new":
            return session.run_new(
                args.repo, args.name, args.provider,
                remote_control=not args.no_remote_control, statusline=not args.no_statusline,
                proxy_setup=not args.no_proxy_setup,
            )
        result, summary = run(args)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        if args.json:
            print(json.dumps({"error": str(error)}))
        else:
            print(f"agentrun: {error}", file=sys.stderr)
        return 1
    try:
        update_outputs(args, result)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"agentrun: state saved, derived output could not be updated: {error}", file=sys.stderr)
    if args.json and result is not None:
        print(json.dumps(result, allow_nan=False))
    elif summary is not None:
        print(summary, end="" if args.command == "manager" and summary.endswith("\n") else "\n")
    return int(args.command in ("verify", "trial-merge") and result["status"] != "pass")

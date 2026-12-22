"""Explainable model recommendations from explicit policies and reviewed profiles."""

import json
from pathlib import Path
import math
import re
import shutil
from contextlib import closing, nullcontext

from . import adapters, attempts, interviews, policy, project, verify

DEFAULT_WEIGHTS = {"evidence": 0.65, "quota": 0.20, "cost": 0.15}


def ladders(config):
    routing = config.get("routing", {})
    if not isinstance(routing, dict):
        raise ValueError("routing must be an object")
    if "ladders" not in routing:
        return {}
    raw = routing["ladders"]
    if not isinstance(raw, dict):
        raise ValueError("routing.ladders must be an object")
    parsed = {}
    for provider, tiers in raw.items():
        if provider not in project.PROVIDERS:
            raise ValueError(f"Unknown provider in routing.ladders: {provider}")
        if not isinstance(tiers, list) or len(tiers) < 2:
            raise ValueError(f"routing.ladders.{provider} must contain at least two tiers")
        seen = set()
        normalized = []
        for tier in tiers:
            if not isinstance(tier, dict):
                raise ValueError(f"Each tier in routing.ladders.{provider} must be an object with model and effort")
            model, effort = tier.get("model"), tier.get("effort")
            if (not isinstance(model, str) or not project.MODEL_ID.fullmatch(model)
                    or not isinstance(effort, str) or not project.JOB_ID.fullmatch(effort)):
                raise ValueError(f"Each tier in routing.ladders.{provider} needs valid model and effort identifiers")
            key = (model, effort)
            if key in seen:
                raise ValueError(f"Duplicate tier {model} / {effort} in routing.ladders.{provider}")
            seen.add(key)
            normalized.append({"model": model, "effort": effort})
        parsed[provider] = normalized
    return parsed


def ladder_summary(tiers):
    return {
        "starting_tier": dict(tiers[0]),
        "next_escalation_tier": dict(tiers[1]),
        "tiers": [dict(tier) for tier in tiers],
    }


def ladder_step(config, provider, model, effort, *, target_model=None, target_effort=None):
    configured = ladders(config)
    tiers = configured.get(provider)
    if not tiers:
        raise ValueError(f"No escalation ladder configured for provider {provider}")
    pairs = [(tier["model"], tier["effort"]) for tier in tiers]
    if (model, effort) not in pairs:
        raise ValueError(f"Current route {provider} / {model} / {effort} is not on the {provider} ladder")
    index = pairs.index((model, effort))
    if target_model is None and target_effort is None:
        if index + 1 >= len(tiers):
            raise ValueError(f"Current route {provider} / {model} / {effort} is already at the top tier of the {provider} ladder")
        return dict(tiers[index + 1])
    if target_model is not None and (not isinstance(target_model, str) or not project.MODEL_ID.fullmatch(target_model)):
        raise ValueError("Escalation --model must be a valid model identifier")
    if target_effort is not None and (not isinstance(target_effort, str) or not project.JOB_ID.fullmatch(target_effort)):
        raise ValueError("Escalation --effort must be a valid effort identifier")
    if target_model is not None and target_effort is not None:
        if (target_model, target_effort) not in pairs:
            raise ValueError(f"Target tier {provider} / {target_model} / {target_effort} is not on the {provider} ladder")
        target_index = pairs.index((target_model, target_effort))
    elif target_model is not None:
        matches = [i for i, tier in enumerate(tiers) if tier["model"] == target_model]
        if not matches:
            raise ValueError(f"Target model {target_model} is not on the {provider} ladder")
        if len(matches) > 1:
            raise ValueError(f"Target model {target_model} matches multiple tiers on the {provider} ladder; specify --effort too")
        target_index = matches[0]
    else:
        matches = [i for i, tier in enumerate(tiers) if tier["effort"] == target_effort]
        if not matches:
            raise ValueError(f"Target effort {target_effort} is not on the {provider} ladder")
        if len(matches) > 1:
            if (model, target_effort) in pairs:
                target_index = pairs.index((model, target_effort))
            else:
                raise ValueError(f"Target effort {target_effort} matches multiple tiers on the {provider} ladder; specify --model too")
        else:
            target_index = matches[0]
    if target_index <= index:
        chosen = tiers[target_index]
        raise ValueError(f"Target tier {chosen['model']} / {chosen['effort']} is not higher than current tier {model} / {effort}")
    return dict(tiers[target_index])


def recommend(db, repo, job, *, evidence_only=False):
    row = project.get_job(db, job)
    spec = json.loads(row["spec"])
    config, shared = policy.settings(repo), policy.shared()
    routing = config.get("routing", {})
    if not isinstance(routing, dict) or not isinstance(routing.get("candidates", []), list):
        raise ValueError("routing.candidates must be an array")
    configured_ladders = ladders(config)
    minimum = routing.get("minimum_samples", 3)
    if type(minimum) is not int or minimum <= 0:
        raise ValueError("routing.minimum_samples must be a positive integer")
    weights = routing.get("weights", DEFAULT_WEIGHTS)
    if (not isinstance(weights, dict) or set(weights) != set(DEFAULT_WEIGHTS)
            or any(type(value) not in (float, int) or not 0 <= value <= 1 for value in weights.values())
            or sum(weights.values()) <= 0):
        raise ValueError("routing.weights requires evidence, quota and cost weights from 0 to 1")
    version = routing.get("profile")
    reviewed = interviews.profile(repo, version) if version else {"rows": []}
    evidence = {(item["provider"], item["model"], item["effort"], item["complexity"]): item
                for item in reviewed["rows"]}
    candidates, excluded = [], []
    with (nullcontext() if evidence_only else closing(attempts.connect())) as shared_db:
        for item in routing.get("candidates", []):
            if not isinstance(item, dict) or item.get("provider") not in project.PROVIDERS:
                raise ValueError("Each routing candidate needs a supported provider")
            provider, model, effort = (item.get(name) for name in ("provider", "model", "effort"))
            if not adapters.session_identifier(model) or not adapters.session_identifier(effort):
                raise ValueError("Each routing candidate needs a valid model and effort")
            tools = item.get("tools", [])
            complexity = item.get("max_complexity", 5)
            cost = item.get("cost_rank")
            if not isinstance(tools, list) or any(not isinstance(tool, str) for tool in tools):
                raise ValueError("Candidate tools must be an array of strings")
            if type(complexity) is not int or not 1 <= complexity <= 5:
                raise ValueError("Candidate max_complexity must be from 1 to 5")
            if cost is not None and (type(cost) is not int or not 1 <= cost <= 10):
                raise ValueError("Candidate cost_rank must be from 1 (lower) to 10")
            entry = {"provider": provider, "model": model, "effort": effort}
            reasons = []
            if item.get("enabled", True) is not True or (not evidence_only and shutil.which(provider) is None):
                reasons.append("disabled or CLI unavailable")
            if spec["complexity"] > complexity:
                reasons.append("job exceeds the candidate's configured complexity")
            missing = sorted(set(spec["required_tools"]) - set(tools))
            if missing and not evidence_only:
                reasons.append("missing required tools: " + ", ".join(missing))
            reading = (None, False)
            if not reasons and not evidence_only:
                try:
                    _, account = policy.worker_config(config, provider)
                    reading = attempts.headroom(provider, account, shared, model)
                    attempts.admit(shared_db, repo, provider, account, config, shared, reading, "ranking preview")
                except ValueError as error:
                    reasons.append(str(error))
            if reasons:
                excluded.append(entry | {"reasons": reasons})
                continue

            observed, complete = reading
            sample = evidence.get((provider, model, effort, spec["complexity"]))
            n = sample["sample_size"] if sample else 0
            passed = sample["mandatory_passes"] if sample else 0
            benchmark = ((passed + 1) / (n + 2) + sample["mean_score"]) / 2 if n and sample["mean_score"] is not None else 0.5
            # Attenuate small samples toward the neutral prior.
            strength = min(1, n / minimum)
            fidelity = 0.5 + (benchmark - 0.5) * strength
            components = {"evidence": fidelity,
                          "quota": 1 - observed / 100 if complete else 0.25,
                          "cost": (10 - cost) / 9 if cost is not None else 0.5}
            score = sum(components[key] * weights[key] for key in weights) / sum(weights.values())
            seconds = sample.get("seconds_p90") if sample else None
            tokens = sample.get("tokens_p90") if sample else None
            candidate_entry = entry | {
                "score": round(score, 6), "components": components, "sample_size": n,
                "mandatory_passes": passed, "uncertainty": "sparse evidence" if n < minimum else "reviewed benchmark",
                "quota": "observed" if complete else "incomplete",
                "cost_rank": cost,
                "budget_evidence": {"benchmark_seconds_per_success": sample.get("seconds_per_success") if sample else None,
                                    "benchmark_tokens_per_success": sample.get("tokens_per_success") if sample else None,
                                    "suggested_runtime_seconds": max(30, math.ceil(seconds * 1.5)) if seconds is not None and n >= minimum else None,
                                    "suggested_token_budget": math.ceil(tokens * 1.5) if tokens is not None and n >= minimum else None},
            }
            if provider in configured_ladders:
                candidate_entry["ladder"] = ladder_summary(configured_ladders[provider])
            candidates.append(candidate_entry)
    candidates.sort(key=lambda entry: (-entry["score"], entry["provider"], entry["model"], entry["effort"]))
    first = candidates[0] if candidates else None
    lower_cost = [candidate for candidate in candidates[1:] if first and first["cost_rank"] is not None
                  and candidate["cost_rank"] is not None and candidate["cost_rank"] < first["cost_rank"]]
    return {"id": job, "profile": version, "recommended": first, "eligible": candidates,
            "lower_cost_alternatives": [{"provider": candidate["provider"], "model": candidate["model"],
                                         "effort": candidate["effort"], "score_gap": round(first["score"] - candidate["score"], 6)}
                                        for candidate in lower_cost],
            "ladders": {provider: ladder_summary(tiers) for provider, tiers in configured_ladders.items()},
            "excluded": excluded, "configured_budget": {key: spec.get(key) for key in
                        ("runtime_seconds", "attempt_limit", "token_budget", "escalation_limit")}}


NETWORK_TOOL = re.compile(
    r"\b(?:sockets?|websockets?|loopback|localhost|browsers?|playwright|puppeteer|selenium|"
    r"chrom(?:e|ium)|firefox|webkit|http[ .]server|local (?:test )?server)\b"
    r"|127\.0\.0\.1|::1", re.IGNORECASE,
)
ROUTE_FIELDS = ("provider", "model", "effort")


def route_key(route):
    return tuple(route[key] for key in ROUTE_FIELDS)


def describe(route):
    return " / ".join(route_key(route)) if route else "—"


def network_required(config, spec):
    def mentions_network(text):
        return bool(NETWORK_TOOL.search(text.replace("_", " ")))

    if any(map(mentions_network, spec["required_tools"] + spec["acceptance"])):
        return True
    verification = config["verification"]
    profiles = verification.get("profiles", {})
    name = spec.get("verification_profile", "standard")
    commands = verification.get("mandatory", [])
    if name in profiles:
        commands = commands + verify.profile_commands(profiles, name)
    return any(command.get("requires_network") is True or any(map(mentions_network, [
        command.get("id", ""), *command.get("argv", []), *command.get("rerun_argv", []),
    ])) for command in commands)


def routing_policy(config):
    """Quota order and approval gates from routing in .agentrun/config.json."""
    routing_config = config.get("routing", {}) if isinstance(config, dict) else {}
    prefer = routing_config.get("prefer_expiring_quota", True)
    gates = routing_config.get("require_approval", {})
    if type(prefer) is not bool:
        raise ValueError("routing.prefer_expiring_quota must be a boolean")
    if not isinstance(gates, dict) or any(
            not isinstance(gates.get(key, []), list) or any(not isinstance(item, str) or not item for item in gates.get(key, []))
            for key in ("efforts", "models")):
        raise ValueError("routing.require_approval needs lists of efforts and model substrings")
    return {"prefer_expiring_quota": prefer,
            "require_approval": {"efforts": list(gates.get("efforts", [])), "models": list(gates.get("models", []))}}


def update_settings(repo, args):
    """Show or change the project's agreed ladders and approval gates in .agentrun/config.json."""
    from . import workspace

    path = Path(repo) / ".agentrun" / "config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    section = config.setdefault("routing", {})
    if args.action == "ladder":
        tiers = []
        for item in args.tiers:
            model, slash, effort = item.rpartition("/")
            if not slash or not model or not effort:
                raise ValueError(f"Give each tier as MODEL/EFFORT, not {item!r}")
            project.validate_model_effort(args.provider, model, effort)
            tiers.append({"model": model, "effort": effort})
        section.setdefault("ladders", {})[args.provider] = tiers
    elif args.action == "approval":
        gates = section.setdefault("require_approval", {})
        if args.efforts is not None:
            gates["efforts"] = args.efforts
        if args.models is not None:
            gates["models"] = args.models
    elif args.action == "quota-order":
        section["prefer_expiring_quota"] = args.setting == "on"
    if args.action != "show":
        routing_policy(config)
        workspace.atomic(path, json.dumps(config, indent=2, allow_nan=False) + "\n")
    return {"ladders": section.get("ladders", {})} | routing_policy(config)


def needs_approval(policy_settings, route):
    gates = policy_settings["require_approval"]
    return route["effort"] in gates["efforts"] or any(part in route["model"] for part in gates["models"])


def quota_expiry(candidate, soft):
    """When the soonest-resetting window with headroom resets (inf if none): use that quota first."""
    resets = [window.get("resets_at") for window in candidate.get("quota_windows", [])
              if window.get("status") == "observed" and window.get("resets_at")
              and window.get("used_percentage", 100) < soft]
    return min(resets, default=math.inf)


def dispatch_options(config, spec, placeholder, pinned, evidence):
    """Build options within the placeholder's ladder tier, or at each starting tier."""
    configured = ladders(config)
    tier = 0
    if placeholder:
        model_effort = route_key(placeholder)[1:]
        tiers = configured.get(placeholder["provider"], [])
        tier = next((index for index, entry in enumerate(tiers)
                     if (entry["model"], entry["effort"]) == model_effort), None)
    options = []
    if placeholder:
        options.append((placeholder, tier))
    if not pinned and tier is not None:
        for provider, entries in configured.items():
            if placeholder and provider == placeholder["provider"]:
                continue
            options.extend((entry | {"provider": provider}, index)
                           for index, entry in enumerate(entries[:tier + 1]))
    candidates = {route_key(entry): entry for entry in config.get("routing", {}).get("candidates", [])}
    scores = {route_key(entry): entry for entry in evidence["eligible"]}
    network = network_required(config, spec)
    probes = project.report_probes_enabled(config, spec)
    workers = policy.worker_profiles(config["workers"])
    checks = []
    for route, index in options:
        key = route_key(route)
        candidate = candidates.get(key, {})
        worker = workers.get(route["provider"], {}) if isinstance(workers, dict) else {}
        worker = worker if isinstance(worker, dict) else {}
        network_ok = route["provider"] != "codex" or (worker.get("network") is True and (spec["type"] == "code" or probes))
        tools = set(candidate.get("tools", worker.get("tools", [])))
        missing = sorted(tool for tool in set(spec["required_tools"]) - tools
                         if not (network_ok and NETWORK_TOOL.search(tool.replace("_", " "))))
        if probes and route["provider"] == "claude" and worker.get("sandbox") is not True:
            error = "Job needs report probes and Claude sandbox is not enabled"
        elif network and not network_ok:
            error = "Job needs sockets or a browser and Codex network access is unavailable"
        elif missing:
            error = "Missing required tools: " + ", ".join(missing)
        elif candidate.get("enabled", True) is not True:
            error = "Routing candidate is disabled"
        elif spec["complexity"] > candidate.get("max_complexity", 5):
            error = "Job exceeds the candidate's configured complexity"
        else:
            error = None
        checks.append({"route": dict(zip(ROUTE_FIELDS, key)), "tier": index,
                       "capability_error": error, "evidence": scores.get(key)})
    return checks, network


def confirm(placeholder, pinned, options, history, *, network, spec, evidence, evaluate, now, policy_settings=None):
    """Evaluate live options without a quota override and explain the selected route."""
    checks = []
    for option in options:
        error, inputs = evaluate(option)
        checks.append((option | inputs | {"blocked": str(error) if error else None}, error))
    if not checks:
        raise ValueError("A pinned job needs a route" if pinned else "Configure routing.ladders to dispatch without a placeholder")
    original = checks[0][0] if placeholder else None
    unsuccessful = {route_key(entry["route"]) for entry in history if entry["failed"]}
    refused = {route_key(entry["route"]) for entry in history if entry["quota_refused"]}

    def proven_cheaper(candidate):
        sample = candidate["evidence"] or {}
        baseline_cost = (original["evidence"] or {}).get("cost_rank")
        cost = sample.get("cost_rank")
        cheaper = cost < baseline_cost if cost is not None and baseline_cost is not None else candidate["tier"] < original["tier"]
        return (cheaper and sample.get("uncertainty") == "reviewed benchmark"
                and sample.get("sample_size", 0) > 0 and sample["sample_size"] == sample.get("mandatory_passes")
                and route_key(candidate["route"]) not in unsuccessful)

    def rank(candidate):
        key = route_key(candidate["route"])
        sample = candidate["evidence"] or {}
        return (key in unsuccessful, candidate.get("provisional", False) and key in refused,
                -sample.get("score", 0), key)

    policy_settings = policy_settings or {"prefer_expiring_quota": False,
                                          "require_approval": {"efforts": [], "models": []}}
    # Automatic choices never move a job onto a tier that needs the human's approval.
    eligible = [candidate for candidate, error in checks if error is None
                and (candidate is original or not needs_approval(policy_settings, candidate["route"]))]
    alternatives = [candidate for candidate in eligible if candidate is not original]
    cheaper = [candidate for candidate in alternatives if original and proven_cheaper(candidate)]
    equivalent = [candidate for candidate in alternatives if original and candidate["tier"] == original["tier"]]
    blocked = None
    if original and original["blocked"] is None:
        chosen, reason = original, "Pinned route" if pinned else "Placeholder can run at its planned tier"
        if cheaper:
            chosen, reason = min(cheaper, key=rank), "Reviewed evidence supports a cheaper route for this complexity"
        elif original.get("provisional") and route_key(original["route"]) in refused and equivalent:
            chosen, reason = min(equivalent, key=rank), "Placeholder was previously refused during provisional quota admission"
        elif policy_settings["prefer_expiring_quota"] and not pinned and equivalent:
            soft = (original.get("quota_policy") or {}).get("soft_used_percentage", 85)
            soonest = min(equivalent, key=lambda candidate: (quota_expiry(candidate, soft), rank(candidate)))
            if quota_expiry(soonest, soft) < quota_expiry(original, soft):
                chosen, reason = soonest, "Equivalent tier whose unused quota resets soonest"
    elif original and (equivalent or cheaper):
        chosen = min(equivalent or cheaper, key=rank)
        reason = f"Placeholder unavailable: {original['blocked']}"
    elif not original and eligible:
        chosen, reason = min(eligible, key=rank), "Selected a suitable ladder starting tier"
    else:
        # Keep the existing refusal and queue handling. Route-less dispatches wait for
        # the earliest reset among otherwise suitable starting tiers.
        def next_reset(check):
            return min((reset for reset in getattr(check[1], "resets", ()) if reset and reset > now),
                       default=math.inf)

        chosen, blocked = checks[0] if original else min(checks, key=next_reset)
        reason = chosen["blocked"]
    return chosen["route"], {
        "placeholder_route": placeholder, "confirmed_route": chosen["route"], "reason": reason, "pinned": pinned,
        "inputs": {"complexity": spec["complexity"], "required_tools": spec["required_tools"],
                   "requires_network": network, "profile": evidence["profile"], "evaluated_at": now,
                   "prior_attempts": history, "candidates": [entry for entry, _ in checks]},
    }, blocked


def report(db, repo):
    rows = []
    for row in db.execute("SELECT id, route, state FROM jobs ORDER BY id"):
        selected = json.loads(row["route"]) if row["route"] else None
        rows.append({"job": row["id"], "state": row["state"], "selection": selected,
                     "history": project.route_history(db, row["id"])})
    routing_config = policy.settings(repo).get("routing", {})
    if not isinstance(routing_config, dict):
        raise ValueError("routing must be an object")
    profile = routing_config.get("profile")
    return {"profile": profile, "jobs": rows}

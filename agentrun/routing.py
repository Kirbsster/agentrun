"""Explainable model recommendations from explicit policies and reviewed profiles."""

import json
import math
import shutil
from contextlib import closing

from . import adapters, attempts, interviews, policy, project

DEFAULT_WEIGHTS = {"evidence": 0.65, "quota": 0.20, "cost": 0.15}


def recommend(db, repo, job):
    row = project.get_job(db, job)
    spec = json.loads(row["spec"])
    config, shared = policy.settings(repo), policy.shared()
    routing = config.get("routing", {})
    if not isinstance(routing, dict) or not isinstance(routing.get("candidates", []), list):
        raise ValueError("routing.candidates must be an array")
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
    with closing(attempts.connect()) as shared_db:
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
            if item.get("enabled", True) is not True or shutil.which(provider) is None:
                reasons.append("disabled or CLI unavailable")
            if spec["complexity"] > complexity:
                reasons.append("job exceeds the candidate's configured complexity")
            missing = sorted(set(spec["required_tools"]) - set(tools))
            if missing:
                reasons.append("missing required tools: " + ", ".join(missing))
            if not reasons:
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
            candidates.append(entry | {
                "score": round(score, 6), "components": components, "sample_size": n,
                "mandatory_passes": passed, "uncertainty": "sparse evidence" if n < minimum else "reviewed benchmark",
                "quota": "observed" if complete else "incomplete",
                "cost_rank": cost,
                "budget_evidence": {"benchmark_seconds_per_success": sample.get("seconds_per_success") if sample else None,
                                    "benchmark_tokens_per_success": sample.get("tokens_per_success") if sample else None,
                                    "suggested_runtime_seconds": max(30, math.ceil(seconds * 1.5)) if seconds is not None and n >= minimum else None,
                                    "suggested_token_budget": math.ceil(tokens * 1.5) if tokens is not None and n >= minimum else None},
            })
    candidates.sort(key=lambda entry: (-entry["score"], entry["provider"], entry["model"], entry["effort"]))
    first = candidates[0] if candidates else None
    lower_cost = [candidate for candidate in candidates[1:] if first and first["cost_rank"] is not None
                  and candidate["cost_rank"] is not None and candidate["cost_rank"] < first["cost_rank"]]
    return {"id": job, "profile": version, "recommended": first, "eligible": candidates,
            "lower_cost_alternatives": [{"provider": candidate["provider"], "model": candidate["model"],
                                         "effort": candidate["effort"], "score_gap": round(first["score"] - candidate["score"], 6)}
                                        for candidate in lower_cost],
            "excluded": excluded, "configured_budget": {key: spec.get(key) for key in
                        ("runtime_seconds", "attempt_limit", "token_budget")}}


def report(db, repo):
    rows = []
    for row in db.execute("SELECT id, route, state FROM jobs ORDER BY id"):
        selected = json.loads(row["route"]) if row["route"] else None
        rows.append({"job": row["id"], "state": row["state"], "selection": selected})
    routing_config = policy.settings(repo).get("routing", {})
    if not isinstance(routing_config, dict):
        raise ValueError("routing must be an object")
    profile = routing_config.get("profile")
    return {"profile": profile, "jobs": rows}

import io
import json
import os
import signal
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from agentrun import attempts, cli, project, quota, routing, supervisor, workspace


class DispatchQueueTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = root / "project"
        self.repo.mkdir()
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state")}))
        self.now = 1_800_000_000
        self.pid = os.getpid()
        self.identities = {self.pid: "fake-waiter"}
        self.enterContext(patch.object(attempts, "identity", side_effect=lambda pid, **_: self.identities.get(pid)))
        self.detach = self.enterContext(patch.object(attempts.processes, "detach", return_value=Mock(pid=self.pid)))
        self.refresh = self.enterContext(patch.object(attempts.provider_quota, "refresh"))
        self.auth = self.enterContext(patch.object(attempts.adapters, "auth"))
        self.enterContext(patch.object(attempts.adapters, "preflight"))
        self.enterContext(patch.object(attempts.adapters, "version", return_value="1.2.3"))
        self.enterContext(patch.object(attempts, "checked_worktree", return_value=(root, "head")))
        project.init(self.repo, "Queue test")
        self.write_config()
        with closing(project.open_state(self.repo)) as db, db:
            db.execute("CREATE TABLE job_claims (job_id TEXT PRIMARY KEY, details TEXT NOT NULL)")

    def write_config(self, **codex_settings):
        config = {"workers": {provider: {"subscription_only": True, "refresh_quota": False}
                              for provider in ("codex", "agy", "claude")}}
        config["workers"]["codex"].update(codex_settings)
        (self.repo / ".agentrun/config.json").write_text(json.dumps(config))

    def claim_job(self, job="A", provider="codex", *, dependencies=(), kind="investigation",
                  effort="low", pin=False, **fields):
        with closing(project.open_state(self.repo)) as db:
            spec = {"id": job, "title": job, "type": kind, "goal": "Test",
                    "milestone": "Test", "scope": "Test", "acceptance": ["Test"], "depends_on": list(dependencies)}
            if kind == "code":
                spec["may_touch"] = ["example.txt"]
            project.save_job(db, spec | fields)
            if provider is not None:
                if pin:
                    self.cli("route", job, "--provider", provider, "--model", "model-1", "--effort", effort,
                             "--reason", "Fixture", "--pin")
                else:
                    project.route(db, job, provider, "model-1", effort, "Fixture")
                project.brief(db, job)
            with db:
                db.execute("INSERT INTO job_claims VALUES (?, ?)", (job, json.dumps({"branch": None, "head": "head"})))
                db.execute("UPDATE jobs SET state = 'claimed' WHERE id = ?", (job,))

    def reading(self, *windows, provider="codex"):
        with closing(quota.connect(quota.quota_db())) as db, db:
            readings = [{"window": key, "used_percentage": used, "resets_at": reset} for key, used, reset in windows]
            db.execute("INSERT OR REPLACE INTO provider_quota VALUES (?, 'default', ?, ?)",
                       (provider, json.dumps(readings), self.now))

    def claude_reading(self, short, weekly):
        rate_limits = {key: {"used_percentage": used, "resets_at": reset}
                       for key, (used, reset) in zip(quota.WINDOWS, (short, weekly))}
        quota.capture({"rate_limits": rate_limits}, "default", now=self.now)

    def clock(self):
        return self.now

    def advance(self, seconds):
        self.assertGreater(seconds, 0)
        self.now += seconds

    def send(self, job="A", **kwargs):
        return attempts.dispatch(self.repo, job, None, clock=self.clock, **kwargs)

    def wait(self, entry):
        supervisor.wait_for_dispatch(self.repo, entry["job"], entry["id"], clock=self.clock, sleep=self.advance)

    def cli(self, *args):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main([*args, "--repo", str(self.repo)]), 0)
        return output.getvalue()

    def inspect(self, job="A"):
        return json.loads(self.cli("inspect", job, "--json"))

    def start_time(self, entry):
        return datetime.fromisoformat(entry["start_at"]).timestamp()

    def ladders(self, providers=("codex", "agy"), routing_extra=None, **extra):
        path = self.repo / ".agentrun/config.json"
        config = json.loads(path.read_text())
        config.update(extra)
        config["routing"] = {"ladders": {
            name: [{"model": "model-1", "effort": effort} for effort in ("low", "medium", "high")]
            for name in providers}, **(routing_extra or {})}
        path.write_text(json.dumps(config))

    def current_quota(self, codex, agy):
        for provider, usage in (("codex", codex), ("agy", agy)):
            self.reading(("primary", usage, self.now + 300), provider=provider)

    def test_manual_dispatch_replaces_soft_limited_placeholder_and_records_decision(self):
        self.now = int(time.time())
        self.ladders()
        self.claim_job(effort="medium")
        self.current_quota(90, 10)
        result = json.loads(self.cli("dispatch", "A", "--json"))
        self.assertEqual((result["provider"], result["effort"], result["brief_version"]), ("agy", "medium", 2))
        page = workspace.job_page_data(self.repo, "A")
        decision = page["route_history"][-1]["confirmation"]
        self.assertIn("soft threshold", decision["reason"])
        self.assertIn("Worker: agy / model-1 / medium", page["brief"]["content"])
        self.assertEqual(decision["placeholder_route"]["provider"], "codex")
        self.assertEqual(decision["confirmed_route"]["provider"], "agy")
        for entry in (self.inspect(), json.loads(self.cli("status", "--json"))["jobs"][0], page["job"]):
            self.assertEqual(entry["placeholder_route"], decision["placeholder_route"])
            self.assertEqual(entry["confirmed_route"], decision["confirmed_route"])
            self.assertEqual(entry["confirmation_reason"], decision["reason"])
        for rendered in (workspace.render_job(page), self.cli("status")):
            for value in ("codex / model-1 / medium", "agy / model-1 / medium", "soft threshold"):
                self.assertIn(value, rendered)
        events = [json.loads(line) for line in (self.repo / ".agentrun/metrics/events.jsonl").read_text().splitlines()]
        event, = [entry for entry in events if entry["event"] == "dispatch"]
        self.assertEqual({key: event[key] for key in decision}, decision)
        self.assertIsNone(event["quota_override_reason"])

    def test_programmatic_dispatch_keeps_eligible_placeholder(self):
        self.ladders()
        self.claim_job(effort="medium")
        self.current_quota(10, 5)
        with patch.object(routing, "confirm", wraps=routing.confirm) as confirm:
            result = self.send()
        confirm.assert_called_once()
        self.assertEqual((result["provider"], result["effort"], result["brief_version"]), ("codex", "medium", 1))
        self.assertIn("Placeholder can run", self.inspect()["confirmation_reason"])

    def test_confirmation_ignores_explicit_override_when_replacing_route(self):
        self.ladders()
        self.claim_job()
        self.current_quota(90, 10)
        with patch.object(attempts, "admit", wraps=attempts.admit) as admit:
            result = attempts.dispatch(self.repo, "A", "manual request", clock=self.clock)
        self.assertEqual(result["provider"], "agy")
        self.assertTrue(all(call.args[7] is None for call in admit.call_args_list))
        with closing(attempts.connect()) as db:
            self.assertIsNone(attempts.item(db, result["id"])["override_reason"])

    def test_uses_account_headroom_and_claude_manager_reserve(self):
        self.ladders(providers=("claude", "codex", "agy"))
        self.claim_job(provider="claude")
        self.claude_reading((87, self.now + 300), (10, self.now + 300))
        self.current_quota(10, 10)
        (quota.quota_db().parent / "policy.json").write_text('{"account_concurrency": 1}')
        with closing(attempts.connect()) as db, db:
            db.execute("INSERT INTO interview_slots VALUES (?, ?, ?, ?, ?, ?)",
                       ("slot", str(self.repo.parent), "codex", "default", 0, self.now + 300))
        self.assertEqual(self.send()["provider"], "agy")
        route = self.inspect()["route"]
        self.assertIn("manager reserve", route["confirmation"]["reason"])
        by_provider = {entry["route"]["provider"]: entry for entry in route["confirmation"]["inputs"]["candidates"]}
        self.assertEqual(by_provider["codex"]["concurrency"]["account"], 1)
        self.assertIn("Account worker concurrency", by_provider["codex"]["blocked"])

    def test_equivalent_tier_with_soonest_resetting_quota_is_used_first(self):
        self.ladders()
        self.claim_job(provider="codex")
        self.reading(("primary", 10, self.now + 86400), provider="codex")
        self.reading(("primary", 10, self.now + 300), provider="agy")
        self.assertEqual(self.send()["provider"], "agy")
        self.assertIn("resets soonest", self.inspect()["confirmation_reason"])

    def test_quota_order_can_be_turned_off_and_never_picks_a_gated_tier(self):
        self.ladders(routing_extra={"prefer_expiring_quota": False})
        self.claim_job(provider="codex")
        self.reading(("primary", 10, self.now + 86400), provider="codex")
        self.reading(("primary", 10, self.now + 300), provider="agy")
        self.assertEqual(self.send()["provider"], "codex")

    def test_prior_provisional_quota_refusal_favors_an_equivalent_route(self):
        self.ladders(providers=("claude", "agy"), routing_extra={"prefer_expiring_quota": False})
        self.claim_job(provider="claude")
        self.current_quota(10, 10)
        first = self.send()
        self.assertEqual(first["provider"], "claude")
        with closing(attempts.connect(self.repo)) as db, db:
            profile = json.loads(attempts.item(db, first["id"])["profile"])
            profile["quota_refusal"] = "Stopped by first quota reading"
            db.execute("UPDATE attempts SET state = 'cancelled', profile = ?, result = ? WHERE id = ?",
                       (json.dumps(profile), '{"state": "quota_refused"}', first["id"]))
            db.execute("UPDATE project.jobs SET state = 'claimed' WHERE id = 'A'")
        self.advance(1)
        self.assertEqual(self.send()["provider"], "agy")
        entry = self.inspect()
        self.assertEqual(entry["placeholder_route"]["provider"], "claude")
        self.assertIn("previously refused", entry["confirmation_reason"])

    def test_queued_dispatch_confirms_at_the_start_using_refreshed_quota(self):
        self.ladders()
        self.claim_job()
        self.current_quota(10, 90)
        with patch.object(routing, "confirm", wraps=routing.confirm) as confirm:
            entry = self.send(not_before="1m")
            confirm.assert_not_called()
            self.refresh.side_effect = lambda *_: self.current_quota(90, 10)
            self.wait(entry)
        confirm.assert_called_once()
        self.assertEqual(self.inspect()["confirmed_route"]["provider"], "agy")
        self.assertEqual({call.args for call in self.refresh.call_args_list}, {("codex", "default"), ("agy", "default")})

    def test_cli_and_spec_pins_keep_the_route_and_queue_under_quota_pressure(self):
        self.ladders()
        self.current_quota(90, 10)
        for job, fields in (("CLI", {"pin": True}), ("SPEC", {"route_pinned": True})):
            with self.subTest(job=job):
                self.claim_job(job, **fields)
                with self.assertRaisesRegex(attempts.QuotaRefusal, "soft threshold"):
                    self.send(job)
                self.assertEqual(self.send(job, when_quota_allows=True)["reason"], "quota reset")
                self.assertEqual(self.inspect(job)["placeholder_route"]["provider"], "codex")
                self.assertIsNone(self.inspect(job)["confirmed_route"])
                # The fake waiter is this test process, so never signal it.
                with patch.object(attempts.os, "killpg"):
                    attempts.cancel(self.repo, job)
        self.current_quota(10, 10)
        self.assertEqual(self.send("SPEC")["provider"], "codex")
        self.assertEqual(self.inspect("SPEC")["confirmation_reason"], "Pinned route")
        with self.assertRaisesRegex(ValueError, "route_pinned must be a boolean"):
            self.claim_job("INVALID", route_pinned="yes")

    def test_no_placeholder_never_uses_a_higher_tier(self):
        self.ladders()
        self.claim_job(provider=None)
        self.current_quota(90, 10)
        evidence = {"profile": "fake", "eligible": [{"provider": "agy", "model": "model-1", "effort": "high", "score": 1}]}
        with patch.object(routing, "recommend", return_value=evidence):
            result = self.send()
        self.assertEqual((result["provider"], result["effort"], result["brief_version"]), ("agy", "low", 1))
        self.assertIsNone(self.inspect()["placeholder_route"])

    def test_network_requirements_filter_codex_even_with_quota_available(self):
        self.ladders(verification={"profiles": {"standard": [{"id": "test", "argv": ["run-checks"],
                                                             "requires_network": True}], "plain": []}})
        self.current_quota(10, 10)
        self.claim_job("VERIFY", kind="code")
        self.claim_job("BROWSER", kind="code", verification_profile="plain", acceptance=["Run the browser checks"])
        for job in ("VERIFY", "BROWSER"):
            self.assertEqual(self.send(job)["provider"], "agy")
            self.assertIn("Codex network access", self.inspect(job)["confirmation_reason"])

    def test_reviewed_cheaper_evidence_and_required_tools(self):
        self.ladders()
        path = self.repo / ".agentrun/config.json"
        config = json.loads(path.read_text())
        config["workers"]["codex"]["tools"] = ["compiler"]
        path.write_text(json.dumps(config))
        self.claim_job("KEEP", effort="medium", required_tools=["compiler"])
        self.claim_job("CHEAP", effort="medium")
        self.current_quota(10, 10)
        evidence = {"profile": "fake", "eligible": [{"provider": "agy", "model": "model-1", "effort": "low",
                     "score": 0.8, "uncertainty": "reviewed benchmark", "sample_size": 3, "mandatory_passes": 3}]}
        with patch.object(routing, "recommend", return_value=evidence):
            self.assertEqual(self.send("KEEP")["provider"], "codex")
            result = self.send("CHEAP")
        self.assertEqual((result["provider"], result["effort"]), ("agy", "low"))
        self.assertIn("cheaper route", self.inspect("CHEAP")["confirmation_reason"])

    def test_immediate_admission_creates_an_ordinary_attempt(self):
        self.claim_job()
        self.reading(("primary", 10, self.now + 60))
        result = self.send(when_quota_allows=True)
        self.assertNotIn("start_at", result)
        self.assertEqual(self.inspect()["state"], "running")
        self.assertEqual(attempts.workers(self.repo), [result])
        self.assertEqual(self.detach.call_args.args[0][-3], "supervise")

    def test_codex_code_dispatch_passes_network_setting_to_command(self):
        self.reading(("primary", 10, self.now + 60))
        network_key = "sandbox_workspace_write.network_access"
        for job, settings in (("DEFAULT", {}), ("NETWORK", {"network": True})):
            with self.subTest(settings=settings):
                self.write_config(**settings)
                self.claim_job(job, kind="code")
                attempt = self.send(job)
                with closing(attempts.connect(self.repo)) as db, patch.object(attempts.claim, "git"):
                    _, command = attempts.payload(self.repo, db, attempts.item(db, attempt["id"]))
                network_overrides = [arg for arg in command if arg.startswith(f"{network_key}=")]
                self.assertEqual(network_overrides, [f"{network_key}=true"] if settings else [])

    def test_requeues_at_the_earliest_blocking_reset_then_dispatches(self):
        self.claim_job()
        (quota.quota_db().parent / "policy.json").write_text('{"quota_reset_margin_seconds": 30}')
        start = self.now
        self.reading(("primary", 100, start + 50), ("secondary", 90, start + 170), ("other", 7, start + 10))
        entry = self.send(when_quota_allows=True)
        self.assertEqual(entry["reason"], "quota reset")
        self.assertEqual(self.start_time(entry), start + 80)
        self.assertEqual(attempts.workers(self.repo), [])
        refresh_times = []

        def refresh(provider, account):
            self.assertEqual((provider, account), ("codex", "default"))
            refresh_times.append(self.now)
            if len(refresh_times) == 1:
                self.reading(("primary", 5, start + 2000), ("secondary", 90, start + 170))
            else:
                self.assertEqual(self.start_time(self.inspect()["dispatch_queue"]), start + 200)
                self.reading(("primary", 5, start + 2000), ("secondary", 0, start + 3000))

        self.refresh.side_effect = refresh
        self.wait(entry)
        self.assertEqual(refresh_times, [start + 80, start + 200])
        self.assertNotIn("dispatch_queue", self.inspect())
        self.assertEqual(self.inspect()["attempt"]["created"], start + 200)
        self.assertEqual(self.detach.call_count, 2)

    def test_fixed_queue_is_visible_and_fails_on_quota_without_retry_flag(self):
        self.claim_job(provider="agy")
        parse_start = attempts.parse_start
        with patch.object(attempts, "parse_start", side_effect=lambda value, _: parse_start(value, self.now)):
            output = self.cli("dispatch", "A", "--not-before", "90m")
        entry = self.inspect()["dispatch_queue"]
        self.assertIn(entry["start_at"], output)
        self.assertIn("not-before", output)
        self.assertEqual(self.start_time(entry), self.now + 5400)
        self.assertIn(entry["start_at"], self.cli("status"))
        self.assertEqual(attempts.wait(self.repo, "A", 0)["state"], "waiting")
        view = workspace.state(self.repo, {})
        self.assertEqual(view["jobs"][0]["state"], "queued")
        self.assertIn(attempts.queue_description(entry), workspace.render(view))
        self.auth.assert_not_called()
        self.refresh.assert_not_called()
        self.refresh.side_effect = lambda *args: self.reading(("primary", 100, self.now + 60), provider="agy")
        self.wait(entry)
        inspected = self.inspect()
        self.assertEqual(inspected["state"], "claimed")
        self.assertEqual(inspected["dispatch_queue"]["state"], "failed")
        self.assertEqual(attempts.wait(self.repo, "A", 0), inspected["dispatch_queue"])
        self.assertIn("quota usage", inspected["dispatch_queue"]["error"])
        self.assertEqual(attempts.workers(self.repo), [])
        self.refresh.assert_called_once_with("agy", "default")

    def test_fixed_time_with_quota_flag_requeues(self):
        self.claim_job()
        start = self.now
        entry = self.send(not_before="1m", when_quota_allows=True)

        def reading_on_start(provider, account):
            used = 100 if self.now == start + 60 else 0
            self.reading(("primary", used, self.now + 60))

        self.refresh.side_effect = reading_on_start
        self.wait(entry)
        self.assertEqual(self.inspect()["attempt"]["created"], start + 240)

    def test_time_validation(self):
        at = datetime.fromtimestamp(self.now + 3600, timezone.utc)
        self.assertEqual(attempts.parse_start(at.isoformat(), self.now), self.now + 3600)
        self.assertEqual(attempts.parse_start(at.strftime("%Y-%m-%dT%H:%M:%S"), self.now), self.now + 3600)
        self.assertEqual(attempts.parse_start("5h", self.now), self.now + 18000)
        self.assertEqual(attempts.parse_start("31d", self.now), self.now + 31 * 86400)
        for value in ("0m", "32d", "10x", "2020-01-01T00:00:00Z", "2026-01-01"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                attempts.parse_start(value, self.now)

    def test_schedule_cannot_be_replaced_or_overridden_by_another_dispatch(self):
        self.claim_job()
        entry = self.send(not_before="1m")
        with self.assertRaisesRegex(ValueError, "already has a scheduled dispatch"):
            self.send(not_before="2m")
        with self.assertRaisesRegex(ValueError, "cannot be combined"):
            attempts.dispatch(self.repo, "A", "fixture", when_quota_allows=True, clock=self.clock)
        self.assertEqual(self.inspect()["dispatch_queue"], entry)
        self.detach.assert_called_once()

    def test_nonquota_refusal_and_unknown_without_reset_do_not_queue(self):
        self.claim_job()
        self.claim_job("B")
        with self.assertRaisesRegex(ValueError, "Quota unknown"):
            self.send(when_quota_allows=True)
        self.reading(("primary", 5, self.now + 60))
        self.send("B")
        (quota.quota_db().parent / "policy.json").write_text('{"global_concurrency": 1}')
        self.reading(("primary", 100, self.now + 60))
        with self.assertRaisesRegex(ValueError, "Global worker concurrency"):
            self.send(when_quota_allows=True)
        self.assertNotIn("dispatch_queue", self.inspect())

    def test_dead_waiter_recovers_and_cancel_stops_its_replacement(self):
        self.claim_job()
        entry = self.send(not_before="1m")
        self.assertEqual(attempts.recover(self.repo), [])
        self.identities.clear()
        new_pid = self.pid + 1
        self.identities[new_pid] = "replacement"
        self.detach.return_value.pid = new_pid
        recovered, = attempts.recover(self.repo)
        self.assertEqual(recovered["recovery"], "waiter restarted")
        self.assertEqual(recovered["id"], entry["id"])
        with patch.object(attempts.os, "killpg") as kill:
            self.assertEqual(attempts.cancel(self.repo, "A")["state"], "claimed")
            kill.assert_called_once_with(new_pid, signal.SIGTERM)
        self.assertNotIn("dispatch_queue", self.inspect())
        self.wait(entry)
        self.assertEqual(attempts.workers(self.repo), [])

    def test_cancel_during_refresh_prevents_an_attempt(self):
        self.claim_job()
        entry = self.send(not_before="1m")

        def cancel(*args):
            with patch.object(attempts.os, "killpg"):
                attempts.cancel(self.repo, "A")
            self.reading(("primary", 5, self.now + 60))

        self.refresh.side_effect = cancel
        self.wait(entry)
        self.assertEqual(self.inspect()["state"], "claimed")
        self.assertEqual(attempts.workers(self.repo), [])

    def test_waiter_checks_dependencies_again(self):
        self.claim_job("DEP")
        with closing(project.open_state(self.repo)) as db, db:
            db.execute("UPDATE jobs SET state = 'accepted' WHERE id = 'DEP'")
        self.claim_job(dependencies=("DEP",))
        entry = self.send(not_before="1m")
        with closing(project.open_state(self.repo)) as db, db:
            db.execute("UPDATE jobs SET state = 'claimed' WHERE id = 'DEP'")
        self.wait(entry)
        self.assertIn("Dependency DEP must be accepted", self.inspect()["dispatch_queue"]["error"])

    def test_expired_claude_window_is_zero_for_waiter_admission_only(self):
        self.claim_job(provider="claude")
        reset = self.now + 30
        self.claude_reading((100, reset), (30, self.now + 500))
        entry = self.send(when_quota_allows=True)
        self.assertEqual(self.start_time(entry), reset + 120)
        self.wait(entry)
        self.assertEqual(self.inspect()["attempt"]["assumed_quota_resets"], [{"window": "five_hour", "resets_at": reset}])
        cached = quota.status("default", 1800, now=self.now)["windows"][0]
        self.assertEqual((cached["status"], cached["used_percentage"]), ("expired", 100))
        self.claim_job("B", "claude")
        with self.assertRaisesRegex(ValueError, "five_hour expired"):
            self.send("B")

    def test_claude_quota_refusal_identifies_account_and_failing_windows(self):
        (self.repo / ".agentrun/config.json").write_text(
            '{"workers":{"claude":{"account":"pilot","subscription_only":true}}}')
        (quota.quota_db().parent / "policy.json").write_text('{"soft_used_percentage": 70}')
        self.claim_job(provider="claude")
        weekly = {"used_percentage": 14, "resets_at": self.now + 7000}
        quota.capture({"rate_limits": {"seven_day": weekly}}, "pilot", now=self.now)
        self.advance(2000)
        quota.capture({"rate_limits": {"five_hour": {"used_percentage": 75, "resets_at": self.now + 600}}},
                      "pilot", now=self.now)
        with self.assertRaisesRegex(attempts.QuotaRefusal,
                                    r"claude account pilot.*five_hour 75% used.*70% soft threshold.*seven_day stale"):
            self.send()

    def test_new_claude_reading_takes_precedence(self):
        self.claim_job(provider="claude")
        self.claude_reading((100, self.now + 30), (30, self.now + 500))
        entry = self.send(not_before="1m")
        self.advance(40)
        self.claude_reading((95, self.now + 100), (30, self.now + 500))
        self.wait(entry)
        failure = self.inspect()["dispatch_queue"]
        self.assertEqual(failure["state"], "failed")
        self.assertIn("manager reserve", failure["error"])
        self.assertEqual(failure["assumed_quota_resets"], [])

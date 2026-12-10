import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from agentrun import attempts, claim, cli, lifecycle, policy, project, quota, supervisor, workspace


class AutoDispatchTests(unittest.TestCase):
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
        self.enterContext(patch.object(attempts.provider_quota, "refresh"))
        self.enterContext(patch.object(attempts.adapters, "auth"))
        self.enterContext(patch.object(attempts.adapters, "preflight"))
        self.enterContext(patch.object(attempts.adapters, "version", return_value="1.2.3"))
        self.enterContext(patch.object(attempts, "checked_worktree", return_value=(root, "head")))
        self.enterContext(patch.object(attempts.time, "time", side_effect=lambda: self.now))
        self.enterContext(patch.object(claim, "git", side_effect=self._fake_git))
        self.enterContext(patch.object(claim, "claim", side_effect=self._fake_claim))
        project.init(self.repo, "Auto dispatch test")
        self.write_config(mode="on")
        self.reading(("primary", 10, self.now + 3600), provider="codex")
        self.reading(("gemini-5h", 10, self.now + 3600), provider="agy")
        with closing(project.open_state(self.repo)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS job_claims (job_id TEXT PRIMARY KEY, details TEXT NOT NULL)")

    def _fake_git(self, repo, *args):
        if args == ("rev-parse", "--path-format=absolute", "--git-common-dir"):
            common = self.repo / ".git"
            common.mkdir(exist_ok=True)
            return str(common)
        if args == ("rev-parse", "--show-toplevel"):
            return str(self.repo)
        return ""

    def _fake_claim(self, db, repo, job_id):
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = project.get_job(db, job_id)
            if row["state"] not in ("briefed", "claiming", "claimed"):
                raise ValueError("Job must be briefed before it can be claimed")
            spec = json.loads(row["spec"])
            claim.check_dependencies(db, spec)
            details = {
                "job": job_id,
                "worktree": str(self.repo),
                "branch": f"agentrun/{job_id}" if spec["type"] == "code" else None,
                "base": "head",
                "head": "head",
                "pr": {"number": 1, "url": "https://github.com/org/repo/pull/1"} if spec["type"] == "code" else None,
            }
            db.execute(
                "INSERT INTO job_claims VALUES (?, ?) ON CONFLICT(job_id) DO UPDATE SET details = excluded.details",
                (job_id, project.json_text(details)),
            )
            db.execute("UPDATE jobs SET state = 'claimed' WHERE id = ?", (job_id,))
        return details | {"state": "claimed"}

    def write_config(self, *, mode="on", ladders=True, project_concurrency=4):
        config = {
            "project_concurrency": project_concurrency,
            "auto_dispatch": {"mode": mode},
            "workers": {
                provider: {"subscription_only": True, "refresh_quota": False}
                for provider in ("codex", "agy", "claude")
            },
        }
        if ladders:
            config["routing"] = {
                "ladders": {
                    "codex": [
                        {"model": "model-1", "effort": "low"},
                        {"model": "model-1", "effort": "high"},
                    ],
                    "agy": [
                        {"model": "gemini-1", "effort": "low"},
                        {"model": "gemini-1", "effort": "high"},
                    ],
                }
            }
        (self.repo / ".agentrun/config.json").write_text(json.dumps(config))

    def reading(self, *windows, provider="codex"):
        with closing(quota.connect(quota.quota_db())) as db, db:
            readings = [{"window": key, "used_percentage": used, "resets_at": reset} for key, used, reset in windows]
            db.execute("INSERT OR REPLACE INTO provider_quota VALUES (?, 'default', ?, ?)",
                       (provider, json.dumps(readings), self.now))

    def add_job(self, job, *, kind="investigation", dependencies=(), provider=None, **fields):
        with closing(project.open_state(self.repo)) as db:
            spec = {
                "id": job, "title": job, "type": kind, "goal": "Test",
                "milestone": "Test", "scope": "Test", "acceptance": ["Test"],
                "depends_on": list(dependencies),
            }
            if kind == "code":
                spec["may_touch"] = [f"{job}.py"]
            project.save_job(db, spec | fields)
            if provider is not None:
                project.route(db, job, provider, "model-1", "low", "Planned")

    def prepare_report_for_accept(self, job):
        self.add_job(job, kind="design", provider="codex")
        with closing(project.open_state(self.repo)) as db:
            project.brief(db, job)
            self._fake_claim(db, self.repo, job)
            with db:
                db.execute("UPDATE jobs SET state = 'verified' WHERE id = ?", (job,))
        return self.enterContext(patch.object(lifecycle.verify, "require_current")), \
            self.enterContext(patch.object(lifecycle, "accepted_artifact",
                                           return_value={"attempt": "a1", "path": "/tmp/report.md", "sha256": "abc"})), \
            self.enterContext(patch.object(lifecycle, "cleanup", return_value={"worktree": {"status": "removed"}}))

    def prepare_code_for_merge(self, job):
        self.add_job(job, kind="code", provider="codex")
        with closing(project.open_state(self.repo)) as db:
            project.brief(db, job)
            self._fake_claim(db, self.repo, job)
            with db:
                db.execute("UPDATE jobs SET state = 'ready' WHERE id = ?", (job,))
        record = {
            "job": job, "repo": str(self.repo), "token": "tok", "branch": f"agentrun/{job}",
            "head": "head", "published_head": "head", "github_repo": "org/repo",
            "origin_digest": "digest", "pr": {"number": 1, "url": "https://github.com/org/repo/pull/1"},
        }
        self.enterContext(patch.object(lifecycle, "registry", return_value=(self.repo / "reg.json", record)))
        self.enterContext(patch.object(lifecycle, "pr_view",
                                       return_value={"state": "MERGED", "mergedAt": "2026-12-10T00:00:00Z"}))
        self.enterContext(patch.object(lifecycle, "cleanup",
                                       return_value={"worktree": {"status": "removed"},
                                                     "local_branch": {"status": "removed"},
                                                     "remote_branch": {"status": "removed"}}))

    def cli(self, *args):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main([*args, "--repo", str(self.repo)]), 0)
        return output.getvalue()

    def events(self):
        path = self.repo / ".agentrun/metrics/events.jsonl"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_default_off_does_nothing(self):
        self.write_config(mode="off")
        self.assertEqual(policy.auto_dispatch_settings(self.repo)["mode"], "off")
        self.prepare_report_for_accept("A")
        self.add_job("B", dependencies=("A",), provider="codex")
        self.cli("accept", "A")
        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["A"]["state"], "accepted")
        self.assertEqual(jobs["B"]["state"], "planned")
        self.assertNotIn("auto_dispatch", jobs["B"])
        self.assertEqual([e for e in self.events() if e["event"] == "auto_dispatch"], [])

    def test_accept_triggers_auto_dispatch_with_and_without_placeholder(self):
        self.prepare_report_for_accept("A")
        self.add_job("B", dependencies=("A",), provider="codex")
        self.add_job("C", dependencies=("A",))  # no placeholder route
        self.cli("accept", "A")

        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["B"]["state"], "running")
        self.assertEqual(jobs["C"]["state"], "running")
        self.assertIsNotNone(jobs["B"]["confirmed_route"])
        self.assertIsNotNone(jobs["C"]["confirmed_route"])
        self.assertEqual(jobs["B"]["auto_dispatch"]["state"], "dispatched")
        self.assertEqual(jobs["C"]["auto_dispatch"]["state"], "dispatched")

        # Never uses --override-quota
        with closing(attempts.connect()) as db:
            rows = db.execute("SELECT job, override_reason FROM attempts WHERE repo = ?", (str(self.repo),)).fetchall()
        self.assertEqual({row["job"] for row in rows}, {"B", "C"})
        self.assertTrue(all(row["override_reason"] is None for row in rows))

        # Recorded in metrics/events.jsonl
        auto_events = [e for e in self.events() if e["event"] == "auto_dispatch"]
        self.assertEqual({(e["job"], e["decision"]) for e in auto_events}, {("B", "dispatched"), ("C", "dispatched")})

    def test_merged_and_merge_queue_trigger_auto_dispatch_via_shared_hook(self):
        self.prepare_code_for_merge("A")
        self.add_job("B", dependencies=("A",), provider="codex")
        self.cli("merged", "A")
        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["B"]["state"], "running")
        self.assertEqual(jobs["B"]["auto_dispatch"]["state"], "dispatched")

        # Now test the merge queue's clean-up path (complete_queue_job)
        self.prepare_code_for_merge("C")
        self.add_job("D", dependencies=("C",), provider="codex")
        with closing(project.open_state(self.repo)) as db:
            lifecycle.init_queue(db)
            with db:
                db.execute("INSERT INTO merge_queue(job, head, state, reason) VALUES ('C', 'head', 'confirming', 'ok')")
            lifecycle.complete_queue_job(db, self.repo, "C")
        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["C"]["state"], "merged")
        self.assertEqual(jobs["D"]["state"], "running")
        self.assertEqual(jobs["D"]["auto_dispatch"]["state"], "dispatched")

    def test_two_dependencies_dispatched_only_after_second_finishes(self):
        self.prepare_report_for_accept("A")
        self.add_job("B", kind="design", provider="codex")
        with closing(project.open_state(self.repo)) as db:
            project.brief(db, "B")
            self._fake_claim(db, self.repo, "B")
            with db:
                db.execute("UPDATE jobs SET state = 'verified' WHERE id = 'B'")
        self.add_job("C", dependencies=("A", "B"), provider="codex")

        self.cli("accept", "A")
        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["C"]["state"], "planned")

        self.cli("accept", "B")
        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["C"]["state"], "running")
        self.assertEqual(jobs["C"]["auto_dispatch"]["state"], "dispatched")

    def test_opt_out_brief_refusal_and_no_route_surfaced_in_status_and_workspace(self):
        self.write_config(mode="on", ladders=False)
        self.prepare_report_for_accept("A")
        self.add_job("B", dependencies=("A",), provider="codex", auto_dispatch=False)
        self.add_job("C", kind="code", dependencies=("A",), provider="codex", design_pass=True)
        self.add_job("D", dependencies=("A",))  # no placeholder and no ladders -> needs-route

        self.cli("accept", "A")

        text_status = self.cli("status")
        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}

        self.assertEqual(jobs["B"]["state"], "planned")
        self.assertEqual(jobs["B"]["auto_dispatch"]["state"], "opt-out")
        self.assertIn("auto-dispatch opt-out", text_status)

        self.assertEqual(jobs["C"]["state"], "planned")
        self.assertEqual(jobs["C"]["auto_dispatch"]["state"], "refused")
        self.assertIn("design_answers", jobs["C"]["auto_dispatch"]["reason"])
        self.assertIn("design_answers", text_status)

        self.assertEqual(jobs["D"]["state"], "claimed")
        self.assertEqual(jobs["D"]["auto_dispatch"]["state"], "needs-route")
        self.assertIn("routing.ladders", jobs["D"]["auto_dispatch"]["reason"])
        self.assertIn("auto-dispatch needs-route", text_status)

        ws_state = workspace.state(self.repo, workspace.read_settings(self.repo))
        ws_html = workspace.render(ws_state)
        self.assertIn("auto-dispatch opt-out", ws_html)
        self.assertIn("design_answers", ws_html)
        self.assertIn("auto-dispatch needs-route", ws_html)

    def test_quota_refusal_queues_concurrency_retries_and_other_refusal_recorded(self):
        # 1. Quota refusal with future reset -> queued via N11
        self.reading(("primary", 90, self.now + 3600), provider="codex")
        self.reading(("gemini-5h", 90, self.now + 3600), provider="agy")
        self.prepare_report_for_accept("A")
        self.add_job("B", dependencies=("A",), provider="codex")
        self.cli("accept", "A")

        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["B"]["state"], "queued")
        self.assertEqual(jobs["B"]["auto_dispatch"]["state"], "waiting")
        self.assertIn("dispatch_queue", jobs["B"])

        # 2. Quota refusal with NO future reset -> recorded as refused and left alone
        self.reading(("primary", 90, None), provider="codex")
        self.reading(("gemini-5h", 90, None), provider="agy")
        self.add_job("E", kind="design", provider="codex")
        with closing(project.open_state(self.repo)) as db:
            project.brief(db, "E")
            self._fake_claim(db, self.repo, "E")
            with db:
                db.execute("UPDATE jobs SET state = 'verified' WHERE id = 'E'")
        self.add_job("F", dependencies=("E",), provider="codex")
        self.cli("accept", "E")
        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["F"]["state"], "claimed")
        self.assertEqual(jobs["F"]["auto_dispatch"]["state"], "refused")

        # 3. Concurrency refusal -> waiting, then retried when running attempt finishes
        self.write_config(mode="on", project_concurrency=1)
        self.reading(("primary", 10, self.now + 3600), provider="codex")
        self.reading(("gemini-5h", 10, self.now + 3600), provider="agy")
        self.add_job("G", kind="design", provider="codex")
        self.add_job("H", dependencies=("G",), provider="codex")
        self.add_job("BUSY", provider="codex")
        with closing(project.open_state(self.repo)) as db:
            project.brief(db, "G")
            self._fake_claim(db, self.repo, "G")
            project.brief(db, "BUSY")
            self._fake_claim(db, self.repo, "BUSY")
            with db:
                db.execute("UPDATE jobs SET state = 'verified' WHERE id = 'G'")
        busy = attempts.dispatch(self.repo, "BUSY", None)
        self.cli("accept", "G")

        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["H"]["state"], "claimed")
        self.assertEqual(jobs["H"]["auto_dispatch"]["state"], "waiting")
        self.assertIn("concurrency", jobs["H"]["auto_dispatch"]["reason"].lower())

        # Finishing the busy attempt triggers the concurrency retry!
        with closing(attempts.connect()) as db:
            attempts.finish(db, busy["id"], "exited", 0)

        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["H"]["state"], "running")
        self.assertEqual(jobs["H"]["auto_dispatch"]["state"], "dispatched")

    def test_concurrent_triggers_dispatch_dependent_at_most_once(self):
        self.add_job("A", kind="design", provider="codex")
        self.add_job("B", dependencies=("A",), provider="codex")
        with closing(project.open_state(self.repo)) as db, db:
            db.execute("UPDATE jobs SET state = 'accepted' WHERE id = 'A'")

        barrier = threading.Barrier(2)
        errors = []

        def worker():
            try:
                with closing(project.open_state(self.repo)) as db:
                    barrier.wait()
                    lifecycle.auto_dispatch_dependents(db, self.repo, "A")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        with closing(attempts.connect()) as db:
            rows = db.execute("SELECT id FROM attempts WHERE repo = ? AND job = 'B'", (str(self.repo),)).fetchall()
        self.assertEqual(len(rows), 1)

    def test_cancelled_quota_wait_is_not_retried_on_attempt_finish(self):
        self.reading(("primary", 90, self.now + 3600), provider="codex")
        self.reading(("gemini-5h", 90, self.now + 3600), provider="agy")
        self.prepare_report_for_accept("A")
        self.add_job("B", dependencies=("A",), provider="codex")
        self.cli("accept", "A")

        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["B"]["auto_dispatch"]["state"], "waiting")
        self.assertEqual(jobs["B"]["auto_dispatch"]["wait_kind"], "quota")

        # Cancel the queued dispatch
        with patch.object(attempts.os, "killpg"):
            attempts.cancel(self.repo, "B")

        # Now quota is available and another attempt finishes: B must NOT be re-dispatched
        self.reading(("primary", 10, self.now + 3600), provider="codex")
        self.add_job("OTHER", provider="codex")
        with closing(project.open_state(self.repo)) as db:
            project.brief(db, "OTHER")
            self._fake_claim(db, self.repo, "OTHER")
        other = attempts.dispatch(self.repo, "OTHER", None)
        with closing(attempts.connect()) as db:
            attempts.finish(db, other["id"], "exited", 0)

        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["B"]["state"], "claimed")
        self.assertNotIn("auto_dispatch", jobs["B"])

    def test_waiter_updates_auto_dispatch_state_after_quota_reset(self):
        self.reading(("primary", 90, self.now + 3600), provider="codex")
        self.reading(("gemini-5h", 90, self.now + 3600), provider="agy")
        self.prepare_report_for_accept("A")
        self.add_job("B", dependencies=("A",), provider="codex")
        self.cli("accept", "A")

        with closing(project.open_state(self.repo)) as db:
            queue_id = db.execute("SELECT id FROM dispatch_queue WHERE job = 'B'").fetchone()["id"]

        # Advance time past reset and make quota available
        self.now += 4000
        self.reading(("primary", 10, self.now + 3600), provider="codex")
        self.reading(("gemini-5h", 10, self.now + 3600), provider="agy")
        with patch.object(supervisor, "refresh_workspace"):
            self.assertEqual(supervisor.wait_for_dispatch(self.repo, "B", queue_id, clock=lambda: self.now), 0)

        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["B"]["state"], "running")
        self.assertEqual(jobs["B"]["auto_dispatch"]["state"], "dispatched")

    def test_queued_dependent_refused_for_concurrency_waits_and_retries(self):
        self.reading(("primary", 90, self.now + 3600), provider="codex")
        self.reading(("gemini-5h", 90, self.now + 3600), provider="agy")
        self.prepare_report_for_accept("A")
        self.add_job("B", dependencies=("A",), provider="codex")
        self.cli("accept", "A")
        with closing(project.open_state(self.repo)) as db:
            queue_id = db.execute("SELECT id FROM dispatch_queue WHERE job = 'B'").fetchone()["id"]

        self.now += 4000
        self.reading(("primary", 10, self.now + 3600), provider="codex")
        self.reading(("gemini-5h", 10, self.now + 3600), provider="agy")
        self.write_config(project_concurrency=1)
        self.add_job("BUSY", provider="codex")
        with closing(project.open_state(self.repo)) as db:
            project.brief(db, "BUSY")
            self._fake_claim(db, self.repo, "BUSY")
        busy = attempts.dispatch(self.repo, "BUSY", None)
        with patch.object(supervisor, "refresh_workspace"):
            self.assertEqual(supervisor.wait_for_dispatch(self.repo, "B", queue_id, clock=lambda: self.now), 0)

        jobs = {job["id"]: job for job in json.loads(self.cli("status", "--json"))["jobs"]}
        self.assertEqual(jobs["B"]["state"], "claimed")
        self.assertEqual(jobs["B"]["auto_dispatch"]["wait_kind"], "concurrency")
        self.assertNotIn("dispatch_queue", jobs["B"])

        with closing(attempts.connect()) as db:
            attempts.finish(db, busy["id"], "exited", 0)
        jobs = {job["id"]: job for job in json.loads(self.cli("status", "--json"))["jobs"]}
        self.assertEqual(jobs["B"]["state"], "running")
        self.assertEqual(jobs["B"]["auto_dispatch"]["state"], "dispatched")

    def test_rerun_after_interrupted_cleanup_triggers_auto_dispatch(self):
        self.prepare_code_for_merge("A")
        self.add_job("B", dependencies=("A",), provider="codex")
        with patch.object(lifecycle, "cleanup", side_effect=KeyboardInterrupt), \
                closing(project.open_state(self.repo)) as db, self.assertRaises(KeyboardInterrupt):
            lifecycle.finalize(db, self.repo, "A", report_only=False)
        self.cli("merged", "A")

        jobs = {job["id"]: job for job in json.loads(self.cli("status", "--json"))["jobs"]}
        self.assertEqual(jobs["B"]["auto_dispatch"]["state"], "dispatched")

    def test_launch_failure_during_auto_dispatch_does_not_deadlock(self):
        self.prepare_report_for_accept("A")
        self.add_job("B", dependencies=("A",), provider="codex")
        self.detach.side_effect = OSError("spawn failed")
        self.cli("accept", "A")

        status = json.loads(self.cli("status", "--json"))
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertEqual(jobs["B"]["auto_dispatch"]["state"], "refused")
        self.assertIn("spawn failed", jobs["B"]["auto_dispatch"]["reason"])


if __name__ == "__main__":
    unittest.main()

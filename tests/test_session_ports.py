import json
import os
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentrun import session_ports


class SessionPortsAllocationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state_path = self.root / "state" / "session_ports.json"

    def _repo(self, name: str) -> Path:
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def test_explicit_port_is_honoured_and_duplicate_refused(self):
        repo_a = self._repo("repo-a")
        repo_b = self._repo("repo-b")
        port = session_ports.allocate(
            repo_a,
            {"workspace": {"port": 9001}},
            try_bind=lambda _p: False,
            state_path=self.state_path,
            host="test-host",
        )
        self.assertEqual(port, 9001)
        session_ports.confirm(repo_a, port, state_path=self.state_path, host="test-host")

        with self.assertRaises(ValueError):
            session_ports.allocate(
                repo_b,
                {"workspace": {"port": 9001}},
                try_bind=lambda _p: True,
                state_path=self.state_path,
                host="test-host",
            )

    def test_project_keeps_its_recorded_port(self):
        repo = self._repo("repo-a")
        port1 = session_ports.allocate(
            repo,
            {},
            try_bind=lambda _p: True,
            state_path=self.state_path,
            host="test-host",
        )
        self.assertEqual(port1, 8765)
        session_ports.record(repo, port1, state_path=self.state_path, host="test-host")

        alias = self.root / "repo-a-link"
        alias.symlink_to(repo)
        port2 = session_ports.allocate(
            alias,
            {"workspace": {"port_range": [8780, 8799]}},
            try_bind=lambda _p: False,
            state_path=self.state_path,
            host="test-host",
        )
        self.assertEqual(port2, 8765)

    def test_two_projects_get_different_ports(self):
        repo_a = self._repo("repo-a")
        repo_b = self._repo("repo-b")
        port_a = session_ports.allocate(
            repo_a,
            {},
            try_bind=lambda _p: True,
            state_path=self.state_path,
            host="test-host",
        )
        session_ports.confirm(repo_a, port_a, state_path=self.state_path, host="test-host")

        port_b = session_ports.allocate(
            repo_b,
            {},
            try_bind=lambda _p: True,
            state_path=self.state_path,
            host="test-host",
        )
        session_ports.confirm(repo_b, port_b, state_path=self.state_path, host="test-host")

        self.assertEqual(port_a, 8765)
        self.assertEqual(port_b, 8766)
        self.assertNotEqual(port_a, port_b)

    def test_occupied_candidate_is_skipped_on_first_assignment(self):
        repo = self._repo("repo-a")
        occupied = {8765, 8766}
        port = session_ports.allocate(
            repo,
            {"workspace": {"port_range": [8765, 8770]}},
            try_bind=lambda p: p not in occupied,
            state_path=self.state_path,
            host="test-host",
        )
        self.assertEqual(port, 8767)

    def test_record_is_written_only_after_confirmation(self):
        repo = self._repo("repo-a")
        port = session_ports.allocate(
            repo,
            {},
            try_bind=lambda _p: True,
            state_path=self.state_path,
            host="test-host",
        )
        self.assertEqual(port, 8765)
        self.assertFalse(self.state_path.exists())

        session_ports.confirm(repo, port, state_path=self.state_path, host="test-host")
        self.assertTrue(self.state_path.exists())
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(data["hosts"]["test-host"][str(repo.resolve())], 8765)

    def test_parallel_allocations_in_threads_do_not_collide(self):
        count = 16
        repos = [self._repo(f"repo-{i}") for i in range(count)]
        barrier = threading.Barrier(count)
        results: dict[int, int] = {}
        errors: list[Exception] = []
        lock = threading.Lock()

        def worker(index: int):
            try:
                barrier.wait(timeout=5)
                port = session_ports.allocate(
                    repos[index],
                    {"workspace": {"port_range": [8765, 8799]}},
                    try_bind=lambda _p: True,
                    state_path=self.state_path,
                    host="test-host",
                )
                session_ports.confirm(repos[index], port, state_path=self.state_path, host="test-host")
                with lock:
                    results[index] = port
            except Exception as exc:  # pragma: no cover
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), count)
        self.assertEqual(len(set(results.values())), count)
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))["hosts"]["test-host"]
        self.assertEqual(len(saved), count)
        self.assertEqual(set(saved.values()), set(results.values()))

    def test_uses_xdg_state_home_by_default(self):
        repo = self._repo("repo-xdg")
        xdg = self.root / "xdg"
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg)}):
            port = session_ports.allocate(repo, {}, try_bind=lambda _p: True, host="test-host")
            session_ports.confirm(repo, port, host="test-host")
        expected = xdg / "agentrun" / "session_ports.json"
        self.assertTrue(expected.exists())


class ProxyStatusTests(unittest.TestCase):
    def test_mapped_proxy_status(self):
        fixture = {
            "TCP": {"8765": {"HTTPS": True}},
            "Web": {
                "vm.tail5f5fd0.ts.net:8765": {
                    "Handlers": {"/": {"Proxy": "http://127.0.0.1:8765"}}
                }
            },
        }
        seen_argv = []

        def fake_run(argv, *, timeout):
            seen_argv.append((argv, timeout))
            return SimpleNamespace(returncode=0, stdout=json.dumps(fixture), stderr="")

        result = session_ports.proxy_status(8765, ["vm.tail5f5fd0.ts.net"], run=fake_run)
        self.assertEqual(seen_argv[0][0], ["tailscale", "serve", "status", "--json"])
        self.assertEqual(result["state"], "mapped")
        self.assertEqual(result["url"], "https://vm.tail5f5fd0.ts.net:8765")
        self.assertIsNone(result["setup"])

    def test_absent_proxy_status_includes_setup_line_with_port_twice(self):
        fixture = {"TCP": {}, "Web": {}}

        def fake_run(_argv, *, timeout):
            return SimpleNamespace(returncode=0, stdout=json.dumps(fixture), stderr="")

        result = session_ports.proxy_status(8766, ["vm.tail5f5fd0.ts.net"], run=fake_run)
        self.assertEqual(result["state"], "absent")
        self.assertEqual(result["url"], "https://vm.tail5f5fd0.ts.net:8766")
        self.assertEqual(
            result["setup"],
            "tailscale serve --bg --https=8766 http://127.0.0.1:8766",
        )
        self.assertEqual(result["setup"].count("8766"), 2)

    def test_conflicting_backend_returns_conflict(self):
        fixture = {
            "Web": {
                "vm.tail5f5fd0.ts.net:8765": {
                    "Handlers": {"/": {"Proxy": "http://127.0.0.1:9999"}}
                }
            }
        }

        def fake_run(_argv, *, timeout):
            return SimpleNamespace(returncode=0, stdout=json.dumps(fixture), stderr="")

        result = session_ports.proxy_status(8765, ["vm.tail5f5fd0.ts.net"], run=fake_run)
        self.assertEqual(result["state"], "conflict")
        self.assertEqual(result["url"], "https://vm.tail5f5fd0.ts.net:8765")
        self.assertIsNone(result["setup"])

    def test_tailscale_missing_or_failing_returns_unknown(self):
        def missing(_argv, *, timeout):
            raise FileNotFoundError("tailscale")

        def failing(_argv, *, timeout):
            return SimpleNamespace(returncode=1, stdout="", stderr="not logged in")

        def timed_out(argv, *, timeout):
            raise subprocess.TimeoutExpired(argv, timeout)

        def bad_json(_argv, *, timeout):
            return SimpleNamespace(returncode=0, stdout="not-json", stderr="")

        for runner in (missing, failing, timed_out, bad_json):
            result = session_ports.proxy_status(8765, ["vm.tail5f5fd0.ts.net"], run=runner)
            self.assertEqual(result["state"], "unknown")
            self.assertIsNone(result["url"])
            self.assertIsNone(result["setup"])


class EnsureProxyTests(unittest.TestCase):
    port = 8765
    hostname = "workspace.example"
    status_argv = ["tailscale", "serve", "status", "--json"]
    setup_argv = ["tailscale", "serve", "--bg", "--https=8765", "http://127.0.0.1:8765"]

    @staticmethod
    def result(payload, *, returncode=0, stderr=""):
        return subprocess.CompletedProcess([], returncode, json.dumps(payload), stderr)

    def web(self, host, backend):
        return {"Web": {f"{host}:{self.port}": {"Handlers": {"/": {"Proxy": backend}}}}}

    def test_creates_absent_mapping_and_reads_back_status(self):
        runner = mock.Mock(side_effect=[
            self.result({}),
            self.result({}),
            self.result(self.web(self.hostname, "http://127.0.0.1:8765")),
        ])
        result = session_ports.ensure_proxy(self.port, [self.hostname], run=runner)
        self.assertEqual(result["state"], "mapped")
        self.assertEqual(result["url"], f"https://{self.hostname}:{self.port}")
        self.assertIs(result["created"], True)
        self.assertEqual(runner.call_args_list, [
            mock.call(argv, timeout=session_ports.DEFAULT_TIMEOUT)
            for argv in (self.status_argv, self.setup_argv, self.status_argv)
        ])

    def test_existing_listeners_and_unknown_status_never_trigger_setup(self):
        for response, state in (
            (self.result(self.web(self.hostname, "http://127.0.0.1:8765")), "mapped"),
            (self.result(self.web(self.hostname, "http://127.0.0.1:9999")), "conflict"),
            (self.result(self.web("other.example", "http://127.0.0.1:9999")), "conflict"),
            (self.result({"TCP": {"8765": {"TCPForward": "127.0.0.1:9999"}}}), "conflict"),
            (FileNotFoundError("tailscale"), "unknown"),
        ):
            with self.subTest(response=response):
                runner = mock.Mock(side_effect=[response])
                result = session_ports.ensure_proxy(self.port, [self.hostname], run=runner)
                self.assertEqual(result["state"], state)
                self.assertFalse(result.get("created"))
                runner.assert_called_once_with(self.status_argv, timeout=session_ports.DEFAULT_TIMEOUT)

    def test_failed_setup_returns_absent_with_error_and_command(self):
        for response, detail in (
            (self.result({}, returncode=1, stderr="operator permission required\n"), "operator permission required"),
            (subprocess.TimeoutExpired(self.setup_argv, 5), "timed out"),
        ):
            with self.subTest(response=response):
                runner = mock.Mock(side_effect=[self.result({}), response])
                result = session_ports.ensure_proxy(self.port, [self.hostname], run=runner)
                self.assertEqual(result["state"], "absent")
                self.assertIn(detail, result["detail"])
                self.assertEqual(result["setup"], " ".join(self.setup_argv))
                self.assertFalse(result.get("created"))
                self.assertEqual(runner.call_args_list, [
                    mock.call(argv, timeout=session_ports.DEFAULT_TIMEOUT)
                    for argv in (self.status_argv, self.setup_argv)
                ])


class ProbeTests(unittest.TestCase):
    def test_probe_returns_status_without_following_redirects(self):
        fake_conn = mock.MagicMock()
        fake_conn.getresponse.return_value = SimpleNamespace(status=302)

        with mock.patch("http.client.HTTPSConnection", return_value=fake_conn) as conn_cls:
            status = session_ports.probe("https://vm.tail5f5fd0.ts.net:8765/", timeout=2.5)

        self.assertEqual(status, 302)
        args, kwargs = conn_cls.call_args
        self.assertEqual(args, ("vm.tail5f5fd0.ts.net", 8765))
        self.assertEqual(kwargs["timeout"], 2.5)
        self.assertIsInstance(kwargs["context"], ssl.SSLContext)
        self.assertEqual(kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        fake_conn.request.assert_called_once_with("GET", "/")
        fake_conn.close.assert_called_once()

    def test_probe_returns_none_on_error_or_non_https(self):
        self.assertIsNone(session_ports.probe("http://127.0.0.1:8765/", timeout=1.0))

        fake_conn = mock.MagicMock()
        fake_conn.request.side_effect = ssl.SSLCertVerificationError("bad cert")
        with mock.patch("http.client.HTTPSConnection", return_value=fake_conn):
            self.assertIsNone(session_ports.probe("https://vm.tail5f5fd0.ts.net:8765/", timeout=1.0))
        fake_conn.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()

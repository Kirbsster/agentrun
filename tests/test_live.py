"""Opt-in provider smoke tests. Each selected test consumes one subscription turn."""

import os
import tempfile
import unittest
from pathlib import Path

from agentrun import adapters, policy, processes

MODELS = {
    "codex": ("gpt-6.2-sol", "low"),
    "agy": ("gemini-4-neon-low", "low"),
    "claude": ("haiku", "low"),
}


class LiveWorkerTests(unittest.TestCase):
    def test_selected_provider_writes_a_report(self):
        provider = os.environ.get("AGENTRUN_LIVE_PROVIDER")
        if provider not in MODELS or os.environ.get("AGENTRUN_LIVE_APPROVED") != "1":
            self.skipTest("requires an approved, selected subscription provider")
        model, effort = MODELS[provider]
        with tempfile.TemporaryDirectory(prefix="agentrun-live-") as temp:
            directory = Path(temp)
            artifacts = directory / "artifacts"
            artifacts.mkdir()
            adapters.auth(provider, artifacts)
            source = None
            instruction = "In the current directory, write report.md with the text Synthetic Agent Runner report. "
            if provider == "claude":
                source = directory / "snapshot"
                source.mkdir()
                (source / "fixture.txt").write_text("Synthetic Agent Runner report\n")
                instruction = f"Read {source / 'fixture.txt'} and copy its contents into report.md in the current directory. "
            prompt = (
                instruction
                + "Use no other tools or paths. Finish with exactly these four lines:\n"
                "COMMITS|PR: none\nSTATUS: done\nTESTS: none\nUNSURE: none"
            )
            command = adapters.command({"provider": provider, "model": model, "effort": effort},
                                       artifacts, directory, prompt, "investigation", {}, source_root=source)
            result = processes.run(command, cwd=artifacts, env=policy.worker_env(provider),
                                   inherit=False, timeout=90)
            self.assertEqual(result.returncode, 0, "Provider launch or execution failed")
            (directory / "stdout.jsonl").write_bytes(result.stdout)
            received = adapters.collect(provider, directory)
            self.assertEqual((received["reply"] or {}).get("STATUS"), "done")
            self.assertIn("Synthetic Agent Runner report", (artifacts / "report.md").read_text())

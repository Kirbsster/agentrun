from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

from agentrun.manager import manager_instructions


REPO_ROOT = Path(__file__).resolve().parent.parent


class ManagerResourceTests(unittest.TestCase):
    def test_manager_instructions_contains_guide_and_agentrun_new_section(self) -> None:
        text = manager_instructions()

        # Sessions started by `agentrun new`
        self.assertIn("agentrun new", text)
        self.assertIn("already served", text)
        self.assertIn("~/.agentrun/LESSONS.md", text)
        self.assertIn("agentrun status --json", text)
        self.assertIn("verification_suggestion", text)
        self.assertIn("first human message", text)
        self.assertIn("Nothing runs before the human's first message", text)

        # Scope, escalation, and override guidance carried over from MANAGER.md
        self.assertIn("May touch", text)
        self.assertIn("agentrun escalate", text)
        self.assertIn("escalation_limit", text)
        self.assertIn("--override-worker-status", text)

        # No checkout-only relative links to README.md
        self.assertNotIn("](README.md", text)

    def test_root_manager_md_is_short_pointer(self) -> None:
        pointer = (REPO_ROOT / "MANAGER.md").read_text(encoding="utf-8")
        self.assertLess(len(pointer.splitlines()), 20)
        self.assertIn("agentrun/manager_instructions.md", pointer)
        self.assertIn("agentrun manager instructions", pointer)

    def test_wheel_includes_manager_instructions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_copy = tmp_path / "src"
            wheel_dir = tmp_path / "wheels"
            wheel_dir.mkdir()
            shutil.copytree(
                REPO_ROOT,
                src_copy,
                ignore=shutil.ignore_patterns(
                    ".git",
                    "build",
                    "*.egg-info",
                    "__pycache__",
                    ".agentrun",
                ),
            )
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "wheel", ".", "--no-deps", "-w", str(wheel_dir)],
                cwd=src_copy,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                # Retry without build isolation in case setuptools is installed locally
                # but pip cannot reach PyPI offline.
                proc_no_iso = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "pip",
                        "wheel",
                        ".",
                        "--no-deps",
                        "--no-build-isolation",
                        "-w",
                        str(wheel_dir),
                    ],
                    cwd=src_copy,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc_no_iso.returncode != 0:
                    detail = (proc_no_iso.stderr or proc.stderr or proc.stdout).strip().splitlines()
                    summary = detail[-1] if detail else f"exit {proc.returncode}"
                    self.skipTest(f"wheel build unavailable offline: {summary}")

            wheels = list(wheel_dir.glob("agentrun-*.whl"))
            self.assertEqual(len(wheels), 1, f"expected one wheel in {wheel_dir}, found {wheels}")
            with zipfile.ZipFile(wheels[0]) as zf:
                names = set(zf.namelist())
                self.assertIn("agentrun/manager_instructions.md", names)
                self.assertEqual(
                    zf.read("agentrun/manager_instructions.md").decode("utf-8"),
                    manager_instructions(),
                )


if __name__ == "__main__":
    unittest.main()

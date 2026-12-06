import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentrun.claude_session import claude_argv, needs_statusline
from agentrun.quota import claude_settings_json


class ClaudeArgvTests(unittest.TestCase):
    def test_default_interactive_argv(self):
        self.assertEqual(claude_argv("My session", "Manager\ninstructions"), [
            "claude", "--name", "My session", "--remote-control", "My session",
            "--append-system-prompt", "Manager\ninstructions",
        ])

    def test_settings_and_remote_control_opt_out(self):
        self.assertEqual(
            claude_argv("my session", "guide", remote_control=False, settings_json="{}",
                        claude="/opt/bin/claude"),
            ["/opt/bin/claude", "--name", "my session", "--append-system-prompt", "guide",
             "--settings", "{}"],
        )

    def test_invalid_names(self):
        for name in (None, "", "  ", "-option", " -option", "line\nbreak", "a\0b", "x" * 129):
            with self.subTest(name=name), self.assertRaises(ValueError):
                claude_argv(name, "guide")


class ClaudeStatuslineTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}))
        self.home = root / "home"
        self.repo = root / "repo"
        self.user = self.home / ".claude" / "settings.json"
        self.project = self.repo / ".claude" / "settings.json"
        self.local = self.project.with_name("settings.local.json")
        for path in (self.user, self.project):
            path.parent.mkdir(parents=True)

    def test_empty_or_missing_settings(self):
        self.project.write_text('{"permissions": {}}', encoding="utf-8")
        self.assertTrue(needs_statusline(self.repo, home=self.home))

    def test_existing_statusline_in_each_scope(self):
        for path in (self.user, self.project, self.local):
            with self.subTest(path=path):
                path.write_text('{"statusLine": null}', encoding="utf-8")
                self.assertFalse(needs_statusline(self.repo, home=self.home))
                path.unlink()

    def test_custom_config_directory_replaces_home_default(self):
        custom = self.home / "custom"
        custom.mkdir()
        self.user.write_text('{"statusLine": {}}', encoding="utf-8")
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(custom)}):
            self.assertTrue(needs_statusline(self.repo, home=self.home))
            (custom / "settings.json").write_text('{"statusLine": {}}', encoding="utf-8")
            self.assertFalse(needs_statusline(self.repo, home=self.home))

    def test_ambiguous_settings(self):
        for raw in (b'{"broken"', b'[]', b'\xff', b'{"key": 1, "key": 2}', b'{"key": NaN}'):
            with self.subTest(raw=raw):
                self.local.write_bytes(raw)
                self.assertFalse(needs_statusline(self.repo, home=self.home))

    def test_unreadable_settings(self):
        self.local.touch()
        with patch.object(Path, "read_text", side_effect=PermissionError):
            self.assertFalse(needs_statusline(self.repo, home=self.home))

    def test_dangling_settings_link(self):
        self.local.symlink_to(self.local.with_name("missing.json"))
        self.assertFalse(needs_statusline(self.repo, home=self.home))

    def test_quota_settings_shell_quote_absolute_executable(self):
        executable = "my tools/runner's agentrun"
        settings = json.loads(claude_settings_json("pilot-2", executable))
        statusline = settings["statusLine"]
        self.assertEqual(statusline["type"], "command")
        self.assertEqual(shlex.split(statusline["command"]), [
            str(Path.cwd() / executable), "quota", "--account", "pilot-2",
            "--capture-claude-statusline",
        ])

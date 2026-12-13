from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from app.config import AgentConfig, ConfigError
from app.agents import get_agent_profile


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-config-tests-"))
        self.global_config_dir = self.tempdir / "global"
        self.global_config_dir.mkdir()
        self.old_cwd = Path.cwd()
        os.chdir(self.tempdir)
        self._tracked_env = {
            "OPENAI_API_KEY": os.environ.get("OPENAI_API_KEY"),
            "MODEL_NAME": os.environ.get("MODEL_NAME"),
            "OPENAI_BASE_URL": os.environ.get("OPENAI_BASE_URL"),
            "CODING_AGENT_HOME": os.environ.get("CODING_AGENT_HOME"),
        }
        os.environ["CODING_AGENT_HOME"] = str(self.global_config_dir)

    def tearDown(self) -> None:
        for key, value in self._tracked_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        os.chdir(self.old_cwd)
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_project_config_overrides_defaults(self) -> None:
        (self.tempdir / "coding-agent.json").write_text(
            """
            {
              "provider": {"model": "gpt-4.1"},
              "workspace": {"root": "repo", "session_dir": ".sessions"},
              "runtime": {"max_turns": 12},
              "permissions": {"confirm_policy": "never"},
              "logging": {"usage_summary": false}
            }
            """,
            encoding="utf-8",
        )
        os.environ["OPENAI_API_KEY"] = "test-key"

        config = AgentConfig.load()

        self.assertEqual(config.model_name, "gpt-4.1")
        self.assertEqual(config.workspace_dir, Path("repo"))
        self.assertEqual(config.session_dir, Path(".sessions"))
        self.assertEqual(config.max_turns, 12)
        self.assertEqual(config.confirm_policy, "never")
        self.assertFalse(config.usage_summary)

    def test_invalid_project_config_raises(self) -> None:
        (self.tempdir / "coding-agent.json").write_text("{ invalid", encoding="utf-8")

        with self.assertRaises(ConfigError):
            AgentConfig.load()

    def test_project_config_can_define_agents_and_global_rules(self) -> None:
        (self.tempdir / "coding-agent.json").write_text(
            """
            {
              "permissions": {
                "confirm_policy": "never",
                "rules": [
                  {"permission": "run_shell", "action": "deny", "subject_type": "command", "pattern": "git *", "reason": "No git writes"}
                ]
              },
              "agents": {
                "review": {
                  "prompt": "Review only.",
                  "visible_tools": ["read_file", "run_shell"]
                }
              }
            }
            """,
            encoding="utf-8",
        )
        os.environ["OPENAI_API_KEY"] = "test-key"

        config = AgentConfig.load()
        profile = get_agent_profile(config, "review")

        self.assertEqual(profile.prompt, "Review only.")
        self.assertEqual(profile.visible_tools, ["read_file", "run_shell"])
        self.assertEqual(profile.permission_rules[0].pattern, "git *")

    def test_global_config_is_loaded_without_local_project_files(self) -> None:
        os.environ.pop("OPENAI_API_KEY", None)
        (self.global_config_dir / ".env").write_text("OPENAI_API_KEY=global-key\n", encoding="utf-8")
        (self.global_config_dir / "coding-agent.json").write_text(
            """
            {
              "provider": {"model": "global-model"},
              "permissions": {"confirm_policy": "never"}
            }
            """,
            encoding="utf-8",
        )

        config = AgentConfig.load()

        self.assertEqual(config.openai_api_key, "global-key")
        self.assertEqual(config.model_name, "global-model")
        self.assertEqual(config.confirm_policy, "never")

    def test_local_project_config_overrides_global_config(self) -> None:
        os.environ.pop("OPENAI_API_KEY", None)
        (self.global_config_dir / ".env").write_text("OPENAI_API_KEY=global-key\n", encoding="utf-8")
        (self.global_config_dir / "coding-agent.json").write_text(
            """
            {
              "provider": {"model": "global-model", "base_url": "https://global.example"},
              "permissions": {"confirm_policy": "never"}
            }
            """,
            encoding="utf-8",
        )
        (self.tempdir / "coding-agent.json").write_text(
            """
            {
              "provider": {"model": "project-model"},
              "permissions": {"confirm_policy": "always"}
            }
            """,
            encoding="utf-8",
        )

        config = AgentConfig.load()

        self.assertEqual(config.model_name, "project-model")
        self.assertEqual(config.openai_base_url, "https://global.example")
        self.assertEqual(config.confirm_policy, "always")


if __name__ == "__main__":
    unittest.main()

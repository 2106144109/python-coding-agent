from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import AgentConfig, EvidenceState, MCPServerConfig, SandboxConfig
from app.domain.mcp import build_mcp_manager
from app.domain.sandbox import DockerSandboxExecutor, HostCommandExecutor, build_command_executor
from app.domain.tool import ToolRegistry

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_TOOLS_MCP = REPO_ROOT / "mcp_servers" / "repo_tools.py"


class DockerSandboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-sandbox-tests-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_build_docker_command_applies_full_security_hardening(self) -> None:
        cfg = SandboxConfig(
            backend="docker",
            docker_image="python:3.12-slim",
            memory_limit="256m",
            cpu_limit="0.5",
            pids_limit=64,
            network_mode="none",
            read_only_root=True,
            workspace_mount="/workspace",
        )
        executor = DockerSandboxExecutor(cfg)
        cmd = executor.build_docker_command("pytest -q", self.tempdir, "sbx-test")

        self.assertEqual(cmd[:5], ["docker", "run", "--rm", "--name", "sbx-test"])
        self.assertIn("--network", cmd)
        self.assertEqual(cmd[cmd.index("--network") + 1], "none")
        self.assertEqual(cmd[cmd.index("--memory") + 1], "256m")
        self.assertEqual(cmd[cmd.index("--cpus") + 1], "0.5")
        self.assertEqual(cmd[cmd.index("--pids-limit") + 1], "64")
        self.assertIn("--cap-drop", cmd)
        self.assertEqual(cmd[cmd.index("--cap-drop") + 1], "ALL")
        self.assertIn("--security-opt", cmd)
        self.assertEqual(cmd[cmd.index("--security-opt") + 1], "no-new-privileges")
        self.assertIn("--read-only", cmd)
        self.assertIn("--tmpfs", cmd)
        self.assertEqual(cmd[-3:], ["/bin/sh", "-lc", "pytest -q"])

    def test_docker_sandbox_fails_closed_when_daemon_unavailable(self) -> None:
        cfg = SandboxConfig(backend="docker", fallback_to_host=False)
        executor = DockerSandboxExecutor(cfg)
        with patch.object(executor, "is_available", return_value=False):
            result = executor.run("echo hi", self.tempdir, timeout_seconds=5)

        self.assertEqual(result.backend, "docker")
        self.assertEqual(result.run.returncode, 125)
        self.assertIn("Docker daemon is unavailable", result.run.stderr)

    def test_docker_sandbox_falls_back_to_host_only_when_explicitly_enabled(self) -> None:
        cfg = SandboxConfig(backend="docker", fallback_to_host=True)
        executor = DockerSandboxExecutor(cfg)
        with patch.object(executor, "is_available", return_value=False):
            result = executor.run("echo fallback-ok", self.tempdir, timeout_seconds=10)

        self.assertEqual(result.backend, "host")
        self.assertEqual(result.run.returncode, 0)
        self.assertIn("fallback-ok", result.run.stdout)

    def test_docker_sandbox_timeout_forces_container_removal(self) -> None:
        cfg = SandboxConfig(backend="docker")
        executor = DockerSandboxExecutor(cfg)
        removed: list[str] = []

        with (
            patch.object(executor, "is_available", return_value=True),
            patch("app.domain.sandbox.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="docker", timeout=2)),
            patch.object(executor, "_force_remove_container", side_effect=removed.append),
        ):
            result = executor.run("sleep 99", self.tempdir, timeout_seconds=2)

        self.assertTrue(result.timed_out)
        self.assertEqual(result.run.returncode, 124)
        self.assertEqual(len(removed), 1)
        self.assertTrue(removed[0].startswith("coding-agent-sbx-"))

    def test_build_command_executor_selects_backend(self) -> None:
        self.assertIsInstance(build_command_executor(SandboxConfig(backend="host")), HostCommandExecutor)
        self.assertIsInstance(build_command_executor(SandboxConfig(backend="docker")), DockerSandboxExecutor)


class PatchSha256AndRevertTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-patch-sha-tests-"))
        self.target = self.tempdir / "app_demo.py"
        self.target.write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        self.config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=self.tempdir)
        self.tools = ToolRegistry(self.config, confirm_policy="never", session_mode="build")
        self.tools.set_evidence_state(
            EvidenceState(
                phase="apply_patch",
                candidate_files=[str(self.target)],
                observed_files=[str(self.target)],
                candidate_symbols=["greet"],
                root_cause="Greeting should return hi",
                confidence=0.95,
                verification_plan=["Run unit test"],
                patch_plan="Replace hello with hi",
            )
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_apply_patch_rejects_stale_file_modified_after_preview(self) -> None:
        ctx = self.tools.make_context("s1", [])
        preview = self.tools.execute(
            "preview_patch",
            {"path": "app_demo.py", "old_text": "return 'hello'", "new_text": "return 'hi'"},
            ctx,
        )
        self.assertTrue(preview.ok)
        patch_id = str(preview.metadata["patch_id"])
        self.assertTrue(preview.metadata.get("base_sha256"))

        # Simulate external concurrent edit to another line (old_text still matches, but SHA-256 changed!)
        self.target.write_text("# external edit\ndef greet():\n    return 'hello'\n", encoding="utf-8")

        applied = self.tools.execute("apply_patch", {"patch_id": patch_id}, self.tools.make_context("s1", []))
        self.assertFalse(applied.ok)
        self.assertTrue(applied.metadata.get("conflict"))
        self.assertIn("stale patch conflict", applied.content)
        self.assertIn("# external edit", self.target.read_text(encoding="utf-8"))

    def test_revert_patch_restores_exact_original_and_guards_against_later_edits(self) -> None:
        preview = self.tools.execute(
            "preview_patch",
            {"path": "app_demo.py", "old_text": "return 'hello'", "new_text": "return 'hi'"},
            self.tools.make_context("s1", []),
        )
        patch_id = str(preview.metadata["patch_id"])
        applied = self.tools.execute("apply_patch", {"patch_id": patch_id}, self.tools.make_context("s1", []))
        self.assertTrue(applied.ok)
        self.assertIn("return 'hi'", self.target.read_text(encoding="utf-8"))

        # Simulate subsequent manual edit -> revert without force should refuse
        self.target.write_text("def greet():\n    return 'hi'\n# extra\n", encoding="utf-8")
        blocked_revert = self.tools.execute("revert_patch", {"patch_id": patch_id}, self.tools.make_context("s1", []))
        self.assertFalse(blocked_revert.ok)
        self.assertIn("was modified after", blocked_revert.content)

        # Force revert restores exact original content
        forced_revert = self.tools.execute(
            "revert_patch", {"patch_id": patch_id, "force": True}, self.tools.make_context("s1", [])
        )
        self.assertTrue(forced_revert.ok)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "def greet():\n    return 'hello'\n")


class RealRepoToolsMCPServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-repo-mcp-tests-"))
        tests_dir = self.tempdir / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_sample.py").write_text(
            "import unittest\n\nclass SampleTest(unittest.TestCase):\n    def test_math(self):\n        self.assertEqual(2 + 2, 4)\n",
            encoding="utf-8",
        )
        self.mcp_cfg = MCPServerConfig(
            name="repo_tools",
            command=[sys.executable, str(REPO_TOOLS_MCP), "--workspace", str(self.tempdir)],
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_mcp_manager_connects_and_discovers_real_repo_tools(self) -> None:
        manager = build_mcp_manager([self.mcp_cfg], self.tempdir)
        try:
            status = manager.connect("repo_tools")
            self.assertTrue(status.connected)
            self.assertEqual(status.tool_count, 4)
            self.assertEqual(status.prompt_count, 1)
            self.assertEqual(status.resource_count, 1)
        finally:
            manager.close()

    def test_tool_registry_executes_real_mcp_unittest_and_git_status(self) -> None:
        subprocess.run(["git", "init"], cwd=str(self.tempdir), capture_output=True, check=True)
        config = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            mcp_servers=[self.mcp_cfg],
        )
        tools = ToolRegistry(config, confirm_policy="never", session_mode="build")
        try:
            ctx = tools.make_context("mcp-real", [])
            unittest_res = tools.execute("mcp.repo_tools.run_unittest", {"start_dir": "tests"}, ctx)
            self.assertTrue(unittest_res.ok, unittest_res.content)
            self.assertIn("OK", unittest_res.content)

            git_res = tools.execute("mcp.repo_tools.git_status", {}, tools.make_context("mcp-real", []))
            self.assertTrue(git_res.ok, git_res.content)
            self.assertIn("returncode: 0", git_res.content)
        finally:
            tools.close()


if __name__ == "__main__":
    unittest.main()

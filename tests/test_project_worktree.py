from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from app.domain.project import inspect_project
from app.domain.worktree import WorktreeManager


class ProjectWorktreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-project-worktree-"))
        (self.tempdir / "README.md").write_text("# Demo\n", encoding="utf-8")
        (self.tempdir / "requirements.txt").write_text("pytest\n", encoding="utf-8")
        self.session_root = self.tempdir / ".agent_sessions"
        subprocess.run(["git", "init"], cwd=str(self.tempdir), check=True, capture_output=True, text=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(self.tempdir), check=True, capture_output=True, text=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(self.tempdir), check=True, capture_output=True, text=True)
        subprocess.run(["git", "add", "."], cwd=str(self.tempdir), check=True, capture_output=True, text=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(self.tempdir), check=True, capture_output=True, text=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_inspect_project_and_manage_worktree(self) -> None:
        project = inspect_project(self.tempdir)
        self.assertEqual(project.vcs, "git")
        self.assertTrue(project.has_git)
        self.assertTrue(any("pip install" in item for item in project.bootstrap_commands))

        manager = WorktreeManager(self.tempdir, self.session_root)
        created = manager.create("feature-a", bootstrap_command="python -c \"print('ready')\"")
        self.assertEqual(created.name, "feature-a")
        self.assertTrue(Path(created.directory).exists())
        self.assertEqual(created.status, "ready")
        self.assertEqual(created.bootstrap_exit_code, 0)

        listed = manager.list()
        self.assertTrue(any(item.name == "feature-a" for item in listed))

        readme = Path(created.directory) / "README.md"
        readme.write_text("# Changed\n", encoding="utf-8")
        reset = manager.reset("feature-a", bootstrap_command="python -c \"import sys; sys.exit(3)\"")
        self.assertEqual(reset.name, "feature-a")
        self.assertEqual(readme.read_text(encoding="utf-8"), "# Demo\n")
        self.assertEqual(reset.status, "failed")
        self.assertEqual(reset.bootstrap_exit_code, 3)

        self.assertTrue(manager.remove("feature-a"))
        self.assertFalse(Path(created.directory).exists())


if __name__ == "__main__":
    unittest.main()

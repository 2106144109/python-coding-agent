from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from app.domain.task import TaskStore


class TaskStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-task-store-tests-"))
        self.store = TaskStore(self.tempdir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_start_resume_complete_and_filter_tasks(self) -> None:
        task = self.store.start_or_resume(
            task_id="task-1",
            parent_session_id="parent-a",
            child_session_id="child-a",
            title="Implement change",
            prompt="Update the file",
            subagent_type="writer",
            mode="build",
        )
        self.assertEqual(task.status, "running")

        completed = self.store.mark_completed("task-1", "done")
        self.assertEqual(completed.status, "completed")
        self.assertEqual(completed.result, "done")

        self.store.start_or_resume(
            task_id="task-2",
            parent_session_id="parent-b",
            child_session_id="child-b",
            title="Inspect file",
            prompt="Read the file",
            subagent_type="researcher",
            mode="plan",
        )
        filtered = self.store.list(parent_session_id="parent-a")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].id, "task-1")


if __name__ == "__main__":
    unittest.main()

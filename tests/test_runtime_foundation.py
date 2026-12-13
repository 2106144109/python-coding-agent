from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.config import AgentConfig
from app.domain.instance import build_instance_info, build_instance_runtime, path_within_instance
from app.domain.runtime.events import RuntimeEventBroker


class RuntimeFoundationTests(unittest.TestCase):
    def test_build_instance_info_uses_workspace_and_session_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agent-instance-") as tmp:
            root = Path(tmp)
            config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=root, SESSION_DIR=".sessions")

            info = build_instance_info(config)

            self.assertTrue(info.id.startswith("instance-"))
            self.assertEqual(info.directory, str(root.resolve()))
            self.assertEqual(info.worktree, str(root.resolve()))
            self.assertEqual(info.session_dir, str((root / ".sessions").resolve()))
            self.assertTrue(path_within_instance(info, root / "demo.txt"))
            self.assertFalse(path_within_instance(info, root.parent / "outside.txt"))

    def test_runtime_event_broker_tracks_status_and_streams_events(self) -> None:
        broker = RuntimeEventBroker()

        broker.publish("server.connected", version="test")
        status = broker.set_session_status("demo", "busy", detail="running")
        self.assertEqual(status.type, "busy")
        self.assertIn("demo", broker.list_session_status())

        stream = broker.stream(after_id=0, heartbeat_seconds=0.01)
        first = next(stream)
        second = next(stream)

        self.assertIn("event: server.connected", first)
        self.assertIn("event: session.status", second)
        self.assertIn('"session_id": "demo"', second)

    def test_instance_runtime_owns_isolated_pty_manager(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agent-instance-a-") as tmp_a, tempfile.TemporaryDirectory(
            prefix="agent-instance-b-"
        ) as tmp_b:
            config_a = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=Path(tmp_a), SESSION_DIR=".sessions")
            config_b = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=Path(tmp_b), SESSION_DIR=".sessions")

            runtime_a = build_instance_runtime(config_a)
            runtime_b = build_instance_runtime(config_b)

            self.assertIsNot(runtime_a.pty, runtime_b.pty)
            self.assertEqual(runtime_a.pty.list(), [])
            self.assertEqual(runtime_b.pty.list(), [])

            info = runtime_a.pty.create(command="python -i", title="Instance A PTY")
            self.assertEqual(len(runtime_a.pty.list()), 1)
            self.assertEqual(runtime_b.pty.list(), [])

            runtime_a.close()
            runtime_b.close()
            self.assertIsNone(runtime_a.pty.get(info.id))


if __name__ == "__main__":
    unittest.main()

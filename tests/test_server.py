from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import AgentConfig
try:
    from fastapi.testclient import TestClient
    from app.domain.server import create_app
except ModuleNotFoundError:  # pragma: no cover - depends on optional test dependency availability
    TestClient = None
    create_app = None


class FakeLLMClient:
    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self.calls = 0

    def complete(
        self,
        system_parts,
        messages,
        tools,
        agent_profile,
        stream=False,
        on_text_delta=None,
        tool_choice="auto",
    ):
        self.calls += 1
        usage = {
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
            "latency_ms": 12,
            "estimated_cost_usd": 0.0001,
            "model_name": agent_profile.model_name or self.config.model_name,
            "provider_family": "openai",
        }
        has_tool_result = any(message.get("role") == "tool" for message in messages)
        if any(tool["function"]["name"] == "question" for tool in tools) and self.calls == 1:
            return {
                "mode": "tool",
                "tool_call_id": "call_question",
                "tool_name": "question",
                "tool_arguments": {"question": "Which file should I inspect next?"},
                "message": "Need clarification.",
                "usage": usage,
            }
        if tools and not has_tool_result:
            return {
                "mode": "tool",
                "tool_call_id": "call_read",
                "tool_name": "read_file",
                "tool_arguments": {"path": "README.md"},
                "message": "Inspecting README.",
                "usage": usage,
            }
        return {"mode": "final", "message": "Server test final answer.", "usage": usage}


class ServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-server-tests-"))
        (self.tempdir / "README.md").write_text("# Demo\n", encoding="utf-8")
        self.config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=self.tempdir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_health_run_and_reset_endpoints(self) -> None:
        if TestClient is None or create_app is None:
            self.skipTest("fastapi is not installed in the current environment")
        with patch("app.agent.LLMClient", FakeLLMClient):
            client = TestClient(create_app(self.config))

            health = client.get("/health")
            self.assertEqual(health.status_code, 200)
            self.assertEqual(health.json()["status"], "ok")

            instance = client.get("/instance")
            self.assertEqual(instance.status_code, 200)
            self.assertEqual(instance.json()["instance"]["directory"], str(self.tempdir.resolve()))

            project = client.get("/project")
            self.assertEqual(project.status_code, 200)
            self.assertIn("name", project.json()["project"])
            self.assertIn("bootstrap_commands", project.json()["project"])

            tui_command = client.post("/tui/commands", json={"command": "refresh", "payload": {"source": "test"}})
            self.assertEqual(tui_command.status_code, 200)
            self.assertTrue(tui_command.json()["accepted"])

            worktree = client.post("/worktrees", json={"name": "feature-a", "bootstrap_command": "python -c \"print('ready')\""})
            self.assertEqual(worktree.status_code, 200)
            worktree_name = worktree.json()["worktree"]["name"]
            self.assertEqual(worktree.json()["worktree"]["status"], "ready")

            worktrees = client.get("/worktrees")
            self.assertEqual(worktrees.status_code, 200)
            self.assertTrue(any(item["name"] == worktree_name for item in worktrees.json()["worktrees"]))

            pty = client.post("/pty", json={"command": "python -i", "title": "Server PTY"})
            self.assertEqual(pty.status_code, 200)
            pty_id = pty.json()["pty"]["id"]

            pty_list = client.get("/pty")
            self.assertEqual(pty_list.status_code, 200)
            self.assertTrue(any(item["id"] == pty_id for item in pty_list.json()["sessions"]))

            run = client.post(
                "/runs",
                json={
                    "prompt": "Inspect README",
                    "session_id": "api-demo",
                    "mode": "plan",
                    "stream": False,
                },
            )
            self.assertEqual(run.status_code, 200)
            payload = run.json()
            self.assertEqual(payload["session_id"], "api-demo")
            self.assertEqual(payload["info"]["mode"], "plan")
            self.assertTrue(payload["info"]["awaiting_input"])

            tasks = client.get("/tasks", params={"session_id": "api-demo"})
            self.assertEqual(tasks.status_code, 200)
            self.assertIn("tasks", tasks.json())

            questions = client.get("/questions", params={"session_id": "api-demo"})
            self.assertEqual(questions.status_code, 200)
            self.assertEqual(len(questions.json()["questions"]), 1)
            question_id = questions.json()["questions"][0]["id"]

            sessions = client.get("/sessions")
            self.assertEqual(sessions.status_code, 200)
            self.assertEqual(len(sessions.json()["sessions"]), 1)

            statuses = client.get("/sessions/status")
            self.assertEqual(statuses.status_code, 200)
            self.assertIn("api-demo", statuses.json()["statuses"])

            pty_write = client.post(f"/pty/{pty_id}/write", json={"data": "print('server pty')", "append_newline": True})
            self.assertEqual(pty_write.status_code, 200)

            pty_update = client.put(f"/pty/{pty_id}", json={"title": "Server PTY Updated", "cols": 120, "rows": 40})
            self.assertEqual(pty_update.status_code, 200)
            self.assertEqual(pty_update.json()["pty"]["title"], "Server PTY Updated")

            pty_snapshot = client.get(f"/pty/{pty_id}/snapshot")
            self.assertEqual(pty_snapshot.status_code, 200)
            self.assertIn("snapshot", pty_snapshot.json())

            pty_read = client.get(f"/pty/{pty_id}/read")
            self.assertEqual(pty_read.status_code, 200)
            self.assertIn("snapshot", pty_read.json())

            session = client.get("/sessions/api-demo")
            self.assertEqual(session.status_code, 200)
            self.assertEqual(session.json()["session"]["info"]["id"], "api-demo")

            messages = client.get("/sessions/api-demo/messages", params={"limit": 2})
            self.assertEqual(messages.status_code, 200)
            self.assertIn("page", messages.json())

            forked = client.post("/sessions/api-demo/fork", json={"session_id": "api-demo-fork"})
            self.assertEqual(forked.status_code, 200)
            self.assertEqual(forked.json()["session"]["info"]["parent_session_id"], "api-demo")

            abort = client.post("/sessions/api-demo/abort")
            self.assertEqual(abort.status_code, 200)
            self.assertTrue(abort.json()["abort_requested"])

            question_reply = client.post(f"/questions/{question_id}/reply", json={"answer": "README.md"})
            self.assertEqual(question_reply.status_code, 200)

            resume = client.post(
                "/sessions/api-demo/resume",
                json={
                    "user_input": "Continue with the README path.",
                    "stream": False,
                },
            )
            self.assertEqual(resume.status_code, 200)
            self.assertEqual(resume.json()["session_id"], "api-demo")

            answer = client.post(
                "/sessions/api-demo/answer",
                json={
                    "user_input": "This is my answer.",
                    "stream": False,
                },
            )
            self.assertEqual(answer.status_code, 200)
            self.assertEqual(answer.json()["session_id"], "api-demo")

            retry = client.post(
                "/sessions/api-demo/retry",
                json={
                    "stream": False,
                },
            )
            self.assertEqual(retry.status_code, 200)
            self.assertEqual(retry.json()["session_id"], "api-demo")

            todo = client.get("/sessions/api-demo/todo")
            self.assertEqual(todo.status_code, 200)
            self.assertIn("items", todo.json()["todo"])

            reset = client.post("/sessions/api-demo/reset")
            self.assertEqual(reset.status_code, 200)
            self.assertTrue(reset.json()["cleared"])

            worktree_reset = client.post(f"/worktrees/{worktree_name}/reset", json={"bootstrap_command": "python -c \"import sys; sys.exit(2)\""})
            self.assertEqual(worktree_reset.status_code, 200)
            self.assertEqual(worktree_reset.json()["worktree"]["status"], "failed")

            worktree_delete = client.delete(f"/worktrees/{worktree_name}")
            self.assertEqual(worktree_delete.status_code, 200)
            self.assertTrue(worktree_delete.json()["removed"])

            pty_delete = client.delete(f"/pty/{pty_id}")
            self.assertEqual(pty_delete.status_code, 200)
            self.assertTrue(pty_delete.json()["removed"])

            missing = client.get("/sessions/api-demo")
            self.assertEqual(missing.status_code, 404)

    def test_apps_do_not_share_pty_state(self) -> None:
        if TestClient is None or create_app is None:
            self.skipTest("fastapi is not installed in the current environment")
        with tempfile.TemporaryDirectory(prefix="agent-server-tests-a-") as tmp_a, tempfile.TemporaryDirectory(
            prefix="agent-server-tests-b-"
        ) as tmp_b:
            config_a = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=Path(tmp_a))
            config_b = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=Path(tmp_b))

            with TestClient(create_app(config_a)) as client_a, TestClient(create_app(config_b)) as client_b:
                pty = client_a.post("/pty", json={"command": "python -i", "title": "Server PTY"})
                self.assertEqual(pty.status_code, 200)
                pty_id = pty.json()["pty"]["id"]

                pty_list_a = client_a.get("/pty")
                pty_list_b = client_b.get("/pty")

                self.assertTrue(any(item["id"] == pty_id for item in pty_list_a.json()["sessions"]))
                self.assertFalse(any(item["id"] == pty_id for item in pty_list_b.json()["sessions"]))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import AgentConfig, CustomToolConfig, MCPServerConfig
from app.domain.task import TaskStore
from app.domain.tool import ToolRegistry


class CustomAndMCPToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-ext-tools-tests-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_custom_command_tool_executes(self) -> None:
        script = self.tempdir / "echo_tool.py"
        script.write_text(
            """
import json
import sys
payload = json.load(sys.stdin)
name = payload["arguments"].get("name", "unknown")
print(json.dumps({"ok": True, "content": f"hello {name}", "metadata": {"kind": "custom"}}))
            """.strip(),
            encoding="utf-8",
        )
        config = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            custom_tools=[
                CustomToolConfig(
                    name="echo_name",
                    description="Echo a provided name.",
                    parameters={
                        "type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"],
                    },
                    command=[sys.executable, str(script)],
                )
            ],
        )
        registry = ToolRegistry(config, confirm_policy="never")
        visible = [item["function"]["name"] for item in registry.describe()]
        self.assertIn("echo_name", visible)

        result = registry.execute("echo_name", {"name": "alice"}, registry.make_context("demo", []))

        self.assertTrue(result.ok)
        self.assertEqual(result.content, "hello alice")
        self.assertEqual(result.metadata["kind"], "custom")

    def test_mcp_stdio_tool_executes(self) -> None:
        server = self.tempdir / "fake_mcp.py"
        server.write_text(
            """
import json
import sys

def read_message():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        stripped = line.strip()
        if not stripped:
            break
        key, _, value = line.partition(b":")
        headers[key.decode("ascii").lower()] = value.decode("ascii").strip()
    length = int(headers.get("content-length", "0"))
    if length <= 0:
        return None
    body = sys.stdin.buffer.read(length)
    return json.loads(body.decode("utf-8"))

def write_message(payload):
    body = json.dumps(payload).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(body)}\\r\\n\\r\\n".encode("ascii") + body)
    sys.stdout.buffer.flush()

while True:
    message = read_message()
    if message is None:
        break
    method = message.get("method")
    if method == "initialize":
        write_message({"jsonrpc": "2.0", "id": message["id"], "result": {"serverInfo": {"name": "fake", "version": "1.0"}}})
    elif method == "tools/list":
        write_message({"jsonrpc": "2.0", "id": message["id"], "result": {"tools": [{"name": "echo", "description": "Echo text", "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}]}})
    elif method == "tools/call":
        text = message["params"]["arguments"].get("text", "")
        write_message({"jsonrpc": "2.0", "id": message["id"], "result": {"content": [{"type": "text", "text": f"mcp:{text}"}]}})
            """.strip(),
            encoding="utf-8",
        )
        config = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            mcp_servers=[MCPServerConfig(name="demo", command=[sys.executable, str(server)])],
        )
        registry = ToolRegistry(config, confirm_policy="never")
        visible = [item["function"]["name"] for item in registry.describe()]
        self.assertIn("mcp.demo.echo", visible)

        result = registry.execute("mcp.demo.echo", {"text": "hi"}, registry.make_context("demo", []))

        self.assertTrue(result.ok)
        self.assertEqual(result.content, "mcp:hi")
        self.assertEqual(result.metadata["server"], "demo")
        for client in getattr(registry, "_mcp_clients", []):
            client.close()

    def test_task_tool_registers_server_visible_task_metadata(self) -> None:
        config = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            project_agents={
                "researcher": {
                    "mode": "subagent",
                    "prompt": "Inspect carefully.",
                    "visible_tools": ["read_file"],
                }
            },
        )
        registry = ToolRegistry(config, confirm_policy="never")

        class _FakeLLMClient:
            def __init__(self, config: AgentConfig) -> None:
                self.config = config

            def complete(self, system_parts, messages, tools, agent_profile, stream=False, on_text_delta=None, tool_choice="auto"):
                return {
                    "mode": "final",
                    "message": "subagent result",
                    "usage": {
                        "input_tokens": 1,
                        "output_tokens": 1,
                        "total_tokens": 2,
                        "latency_ms": 1,
                        "estimated_cost_usd": 0.0,
                        "model_name": agent_profile.model_name or self.config.model_name,
                        "provider_family": "openai",
                    },
                }

        with patch("app.agent.LLMClient", _FakeLLMClient):
            result = registry.execute(
                "task",
                {
                    "description": "inspect repository",
                    "prompt": "Check the repo",
                    "subagent_type": "researcher",
                },
                registry.make_context("parent-session", []),
            )

        self.assertTrue(result.ok)
        task_id = str(result.metadata["task_id"])
        task = TaskStore(config.resolved_session_dir).get(task_id)
        self.assertIsNotNone(task)
        self.assertEqual(task.parent_session_id, "parent-session")
        self.assertEqual(task.child_session_id, str(result.metadata["child_session_id"]))
        self.assertEqual(task.status, "completed")


if __name__ == "__main__":
    unittest.main()

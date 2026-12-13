from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from app.config import MCPServerConfig
from app.domain.mcp import build_mcp_manager


class MCPLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-mcp-lifecycle-"))
        self.server = self.tempdir / "fake_mcp_lifecycle.py"
        self.server.write_text(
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
    elif method == "prompts/list":
        write_message({"jsonrpc": "2.0", "id": message["id"], "result": {"prompts": [{"name": "review", "description": "Review prompt"}]}})
    elif method == "resources/list":
        write_message({"jsonrpc": "2.0", "id": message["id"], "result": {"resources": [{"name": "schema", "uri": "file://schema.json"}]}})
    elif method == "tools/call":
        text = message["params"]["arguments"].get("text", "")
        write_message({"jsonrpc": "2.0", "id": message["id"], "result": {"content": [{"type": "text", "text": f"mcp:{text}"}]}})
            """.strip(),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_manager_connects_lists_and_restarts_stdio_server(self) -> None:
        manager = build_mcp_manager(
            [MCPServerConfig(name="demo", command=[sys.executable, str(self.server)])],
            self.tempdir,
        )

        initial = manager.list_status()
        self.assertEqual(len(initial), 1)
        self.assertEqual(initial[0].name, "demo")
        self.assertFalse(initial[0].connected)

        connected = manager.connect("demo")
        self.assertTrue(connected.connected)
        self.assertEqual(connected.tool_count, 1)
        self.assertEqual(connected.prompt_count, 1)
        self.assertEqual(connected.resource_count, 1)

        self.assertEqual(manager.list_tools("demo")[0]["name"], "echo")
        self.assertEqual(manager.list_prompts("demo")[0]["name"], "review")
        self.assertEqual(manager.list_resources("demo")[0]["name"], "schema")

        restarted = manager.restart("demo")
        self.assertTrue(restarted.connected)

        disconnected = manager.disconnect("demo")
        self.assertFalse(disconnected.connected)


if __name__ == "__main__":
    unittest.main()

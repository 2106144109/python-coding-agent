from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from app.config import AgentConfig, PluginConfig
from app.domain.plugin import build_plugin_manager
from app.domain.tool import ToolRegistry


class PluginLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-plugin-tests-"))
        self.lifecycle_log = self.tempdir / "plugin-lifecycle.log"
        self.event_log = self.tempdir / "plugin-events.log"
        self.plugin_path = self.tempdir / "demo_plugin.py"
        self.plugin_path.write_text(
            f"""
from pathlib import Path

LIFECYCLE_LOG = Path(r"{self.lifecycle_log}")
EVENT_LOG = Path(r"{self.event_log}")

def _append(path, line):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\\n")

def plugin_echo(arguments, context):
    text = arguments.get("text", "")
    return {{"ok": True, "content": f"plugin:{{text}}", "metadata": {{"kind": "plugin"}}}}

def on_load(context):
    _append(LIFECYCLE_LOG, "load:" + context["name"])

def on_unload(context):
    _append(LIFECYCLE_LOG, "unload:" + context["name"])

def on_event(event):
    _append(EVENT_LOG, event["type"])

def tool_definition(tool_name, spec):
    if tool_name != "read_file":
        return spec
    updated = dict(spec)
    function = dict(updated.get("function", {{}}))
    function["description"] = function.get("description", "") + " [plugin-mutated]"
    updated["function"] = function
    return updated

PLUGIN = {{
    "description": "Demo plugin",
    "version": "1.0.0",
    "tools": {{
        "echo": {{
            "description": "Echo text from plugin.",
            "parameters": {{
                "type": "object",
                "properties": {{"text": {{"type": "string"}}}},
                "required": ["text"],
            }},
            "execute": plugin_echo,
        }}
    }},
    "hooks": {{
        "on_load": on_load,
        "on_unload": on_unload,
        "event": on_event,
        "tool_definition": tool_definition,
    }},
}}
            """.strip(),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_plugin_manager_loads_tools_and_dispatches_hooks(self) -> None:
        manager = build_plugin_manager(
            [PluginConfig(name="demo", path=str(self.plugin_path), enabled=True)],
            self.tempdir,
        )

        status = manager.list_status()[0]
        self.assertTrue(status.loaded)
        self.assertEqual(status.tool_count, 1)
        self.assertEqual(status.description, "Demo plugin")

        tools = manager.list_tools("demo")
        self.assertEqual(tools[0]["name"], "echo")

        mutated = manager.apply_tool_definition(
            "read_file",
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file from disk.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        )
        self.assertIn("[plugin-mutated]", mutated["function"]["description"])

        manager.dispatch_event({"type": "session.run.started", "properties": {"session_id": "demo"}})
        self.assertIn("session.run.started", self.event_log.read_text(encoding="utf-8"))

        manager.reload("demo")
        lifecycle_lines = self.lifecycle_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("load:demo", lifecycle_lines)
        self.assertIn("unload:demo", lifecycle_lines)

        info = manager.unload("demo")
        self.assertFalse(info.loaded)

    def test_tool_registry_exposes_plugin_tools_and_mutated_definitions(self) -> None:
        config = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            plugins=[PluginConfig(name="demo", path=str(self.plugin_path), enabled=True)],
        )
        registry = ToolRegistry(config, confirm_policy="never")

        described = registry.describe()
        names = [item["function"]["name"] for item in described]
        self.assertIn("plugin.demo.echo", names)

        read_file = next(item for item in described if item["function"]["name"] == "read_file")
        self.assertIn("[plugin-mutated]", read_file["function"]["description"])

        result = registry.execute("plugin.demo.echo", {"text": "hi"}, registry.make_context("demo", []))
        self.assertTrue(result.ok)
        self.assertEqual(result.content, "plugin:hi")
        self.assertEqual(result.metadata["kind"], "plugin")


if __name__ == "__main__":
    unittest.main()

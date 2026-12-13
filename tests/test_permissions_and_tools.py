from __future__ import annotations

import shutil
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from app.agents import AgentProfile, PermissionRule
from app.config import AgentConfig
from app.domain.permission import PermissionError, PermissionEvaluator
from app.domain.tool import ToolRegistry


class PermissionsAndToolsTests(unittest.TestCase):
    class _FakeHTTPResponse:
        def __init__(self, body: str, content_type: str = "text/html; charset=utf-8") -> None:
            self._body = body.encode("utf-8")
            self.headers = Message()
            self.headers["Content-Type"] = content_type

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

    def test_permission_evaluator_supports_allow_ask_deny(self) -> None:
        asked: list[str] = []

        def ask(prompt: str) -> bool:
            asked.append(prompt)
            return True

        evaluator = PermissionEvaluator(
            [
                PermissionRule(permission="run_shell", action="allow", pattern="rg *"),
                PermissionRule(permission="run_shell", action="ask", pattern="git *", reason="Need approval"),
                PermissionRule(permission="write_file", action="deny", pattern="*"),
            ],
            ask_callback=ask,
        )

        self.assertEqual(evaluator.enforce("run_shell", "rg foo").action, "allow")
        self.assertEqual(evaluator.enforce("run_shell", "git status").action, "ask")
        self.assertTrue(any("Need approval" in item for item in asked))
        with self.assertRaises(PermissionError):
            evaluator.enforce("write_file", "README.md")

    def test_plan_mode_hides_write_tools_and_rejects_stateful_shell(self) -> None:
        tempdir = Path(tempfile.mkdtemp(prefix="agent-tool-tests-"))
        try:
            config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=tempdir)
            registry = ToolRegistry(config, confirm_policy="never", session_mode="plan")
            visible = [item["function"]["name"] for item in registry.describe()]
            self.assertIn("bash", visible)
            self.assertNotIn("write_file", visible)
            self.assertNotIn("apply_patch", visible)
            self.assertIn("ls", visible)
            self.assertIn("list_workspace_files", visible)
            self.assertIn("glob", visible)
            self.assertIn("grep", visible)

            context = registry.make_context("demo", [])
            result = registry.execute("run_shell", {"command": "Set-Content demo.txt hello"}, context)
            self.assertFalse(result.ok)
            self.assertIn("disabled in plan mode", result.content.lower())
        finally:
            shutil.rmtree(tempdir, ignore_errors=True)

    def test_run_shell_alias_executes_via_bash_tool(self) -> None:
        tempdir = Path(tempfile.mkdtemp(prefix="agent-bash-alias-"))
        try:
            config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=tempdir)
            registry = ToolRegistry(config, confirm_policy="never", session_mode="build")
            visible = [item["function"]["name"] for item in registry.describe()]
            self.assertIn("bash", visible)
            self.assertNotIn("run_shell", visible)

            result = registry.execute("run_shell", {"command": "Write-Output hello"}, registry.make_context("demo", []))

            self.assertTrue(result.ok)
            self.assertEqual(result.tool, "run_shell")
            self.assertIn("hello", result.content.lower())
        finally:
            shutil.rmtree(tempdir, ignore_errors=True)

    def test_permission_evaluator_supports_subject_types(self) -> None:
        evaluator = PermissionEvaluator(
            [
                PermissionRule(permission="task", action="deny", subject_type="subagent", pattern="writer", reason="No writer agent"),
                PermissionRule(permission="run_shell", action="deny", subject_type="command", pattern="git *", reason="No git"),
            ]
        )

        with self.assertRaises(PermissionError):
            evaluator.enforce("task", subject="writer", subject_type="subagent")
        with self.assertRaises(PermissionError):
            evaluator.enforce("run_shell", subject="git status", subject_type="command")

    def test_ls_glob_and_grep_tools_work_for_workspace_search(self) -> None:
        tempdir = Path(tempfile.mkdtemp(prefix="agent-search-tools-"))
        try:
            src = tempdir / "src"
            src.mkdir(parents=True, exist_ok=True)
            (src / "main.py").write_text("print('hello')\nvalue = 42\n", encoding="utf-8")
            (src / "util.py").write_text("VALUE = 42\n", encoding="utf-8")
            (tempdir / "README.md").write_text("hello world\n", encoding="utf-8")

            registry = ToolRegistry(AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=tempdir), confirm_policy="never")
            context = registry.make_context("demo", [])

            ls_result = registry.execute("ls", {"path": ".", "recursive": True}, context)
            self.assertTrue(ls_result.ok)
            self.assertIn("file\tREADME.md", ls_result.content)
            self.assertIn("file\tsrc/main.py", ls_result.content)

            glob_result = registry.execute("glob", {"path": ".", "pattern": "*.py"}, context)
            self.assertTrue(glob_result.ok)
            self.assertIn("src/main.py", glob_result.content)
            self.assertIn("src/util.py", glob_result.content)

            grep_result = registry.execute("grep", {"path": ".", "pattern": "42", "glob": "*.py"}, context)
            self.assertTrue(grep_result.ok)
            self.assertIn("src/main.py:2:value = 42", grep_result.content)
            self.assertIn("src/util.py:1:VALUE = 42", grep_result.content)
        finally:
            shutil.rmtree(tempdir, ignore_errors=True)

    def test_list_workspace_files_is_read_only_and_limited(self) -> None:
        tempdir = Path(tempfile.mkdtemp(prefix="agent-list-workspace-files-"))
        try:
            src = tempdir / "src"
            hidden = tempdir / ".hidden"
            src.mkdir(parents=True, exist_ok=True)
            hidden.mkdir(parents=True, exist_ok=True)
            (src / "main.py").write_text("print('hello')\n", encoding="utf-8")
            (src / "util.py").write_text("VALUE = 42\n", encoding="utf-8")
            (hidden / "secret.txt").write_text("hidden\n", encoding="utf-8")

            registry = ToolRegistry(AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=tempdir), confirm_policy="never")
            context = registry.make_context("demo", [])
            result = registry.execute("list_workspace_files", {"path": ".", "recursive": True, "limit": 1}, context)

            self.assertTrue(result.ok)
            self.assertIn("src/main.py", result.content)
            self.assertNotIn(".hidden/secret.txt", result.content)
            self.assertIn("more file(s) omitted by limit", result.content)
            self.assertEqual(result.metadata["files"], 1)
            self.assertEqual((src / "main.py").read_text(encoding="utf-8"), "print('hello')\n")
        finally:
            shutil.rmtree(tempdir, ignore_errors=True)

    def test_edit_and_multiedit_require_apply_patch_phase_and_write_file(self) -> None:
        tempdir = Path(tempfile.mkdtemp(prefix="agent-edit-tools-"))
        try:
            target = tempdir / "demo.txt"
            target.write_text("alpha old\nbeta old\n", encoding="utf-8")
            registry = ToolRegistry(AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=tempdir), confirm_policy="never")

            blocked = registry.execute("edit", {"path": "demo.txt", "old_text": "old", "new_text": "new"}, registry.make_context("demo", []))
            self.assertFalse(blocked.ok)
            self.assertIn("recoverable_blocked", blocked.content.lower())

            registry.set_evidence_state(
                registry.evidence_state.model_copy(
                    update={
                        "phase": "apply_patch",
                        "candidate_files": ["demo.txt"],
                        "candidate_symbols": ["demo.txt"],
                        "root_cause": "Need to update text.",
                        "confidence": 0.9,
                        "patch_plan": "Replace old with new.",
                    }
                )
            )
            context = registry.make_context("demo", [])

            edit_result = registry.execute("edit", {"path": "demo.txt", "old_text": "alpha", "new_text": "ALPHA"}, context)
            self.assertTrue(edit_result.ok)

            multiedit_result = registry.execute(
                "multiedit",
                {
                    "path": "demo.txt",
                    "edits": [
                        {"old_text": "beta", "new_text": "BETA"},
                        {"old_text": "old", "new_text": "new", "replace_all": True},
                    ],
                },
                registry.make_context("demo", []),
            )
            self.assertTrue(multiedit_result.ok)
            self.assertEqual(target.read_text(encoding="utf-8"), "ALPHA new\nBETA new\n")
        finally:
            shutil.rmtree(tempdir, ignore_errors=True)

    def test_question_webfetch_and_websearch_tools_return_text(self) -> None:
        tempdir = Path(tempfile.mkdtemp(prefix="agent-web-tools-"))
        try:
            registry = ToolRegistry(AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=tempdir), confirm_policy="never")
            context = registry.make_context("demo", [])

            question_result = registry.execute("question", {"question": "Which config file should I update?"}, context)
            self.assertTrue(question_result.ok)
            self.assertIn("awaiting_user_input", question_result.content)
            self.assertIn("request_id:", question_result.content)

            def fake_urlopen(request, timeout=0):
                url = request.full_url if hasattr(request, "full_url") else str(request)
                if "duckduckgo.com" in url:
                    return self._FakeHTTPResponse(
                        '<a class="result__a" href="https://example.com/a">Result A</a>'
                        '<div class="result__snippet">Snippet A</div>'
                    )
                return self._FakeHTTPResponse("<html><body><h1>Hello</h1><p>World</p></body></html>")

            with patch("app.domain.tool.definitions.urllib.request.urlopen", side_effect=fake_urlopen):
                fetch_result = registry.execute("webfetch", {"url": "https://example.com/page"}, registry.make_context("demo", []))
                search_result = registry.execute("websearch", {"query": "example query"}, registry.make_context("demo", []))

            self.assertTrue(fetch_result.ok)
            self.assertIn("Hello World", fetch_result.content)
            self.assertTrue(search_result.ok)
            self.assertIn("Result A", search_result.content)
            self.assertIn("https://example.com/a", search_result.content)
        finally:
            shutil.rmtree(tempdir, ignore_errors=True)

    def test_batch_and_todo_tools_persist_session_orchestration_state(self) -> None:
        tempdir = Path(tempfile.mkdtemp(prefix="agent-batch-todo-tools-"))
        try:
            registry = ToolRegistry(AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=tempdir), confirm_policy="never")
            context = registry.make_context("demo", [])

            todo_write = registry.execute(
                "todowrite",
                {
                    "items": [
                        {"content": "Inspect README", "status": "in_progress"},
                        {"content": "Summarize findings", "status": "pending"},
                    ]
                },
                context,
            )
            self.assertTrue(todo_write.ok)
            self.assertIn("Inspect README", todo_write.content)

            todo_read = registry.execute("todo", {}, registry.make_context("demo", []))
            self.assertTrue(todo_read.ok)
            self.assertIn("[in_progress] Inspect README", todo_read.content)

            batch_result = registry.execute(
                "batch",
                {
                    "tool_calls": [
                        {"tool": "ls", "parameters": {"path": "."}},
                        {"tool": "todo", "parameters": {}},
                    ]
                },
                registry.make_context("demo", []),
            )
            self.assertTrue(batch_result.ok)
            self.assertIn("1. ls: ok", batch_result.content)
            self.assertIn("2. todo: ok", batch_result.content)
        finally:
            shutil.rmtree(tempdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

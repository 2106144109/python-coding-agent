from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.agent import CodingAgent
from app.agents import get_agent_profile, list_subagent_profiles
from app.config import AgentConfig, PromptContext
from app.domain.memory import ProjectMemoryStore
from app.domain.tool import ToolRegistry
from app.prompt_builder import build_system_prompt


class MultiAgentFakeLLM:
    def __init__(self, config: AgentConfig) -> None:
        self.config = config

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
        usage = {
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
            "latency_ms": 1,
            "estimated_cost_usd": 0.0,
            "model_name": agent_profile.model_name or self.config.model_name,
            "provider_family": "openai",
        }
        tool_calls_done = [m for m in messages if m.get("role") == "tool"]
        if agent_profile.name == "explore":
            if len(tool_calls_done) == 0:
                return {
                    "mode": "tool",
                    "tool_call_id": "sub_read",
                    "tool_name": "read_file",
                    "tool_arguments": {"path": "target.py"},
                    "message": "Reading target.py",
                    "usage": usage,
                }
            if len(tool_calls_done) == 1:
                return {
                    "mode": "tool",
                    "tool_call_id": "sub_ev",
                    "tool_name": "update_evidence",
                    "tool_arguments": {
                        "phase": "localize",
                        "candidate_files": ["target.py"],
                        "candidate_symbols": ["compute"],
                        "root_cause": "Off-by-one bug in compute()",
                        "confidence": 0.85,
                    },
                    "message": "Recording localized evidence",
                    "usage": usage,
                }
            return {"mode": "final", "message": "Found off-by-one bug in target.py::compute", "usage": usage}

        # Parent agent delegates to explore, then finishes
        if len(tool_calls_done) == 0:
            return {
                "mode": "tool",
                "tool_call_id": "parent_task",
                "tool_name": "task",
                "tool_arguments": {
                    "description": "Locate compute bug",
                    "prompt": "Find the bug in target.py",
                    "subagent_type": "explore",
                },
                "message": "Delegating localization to explore subagent.",
                "usage": usage,
            }
        return {"mode": "final", "message": "Localization delegated and merged.", "usage": usage}


class ProjectMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-memory-tests-"))
        self.config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=self.tempdir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_memory_store_upsert_delete_and_prompt_injection(self) -> None:
        store = ProjectMemoryStore(self.config.resolved_session_dir)
        self.assertEqual(store.render_prompt_block(), "")

        store.upsert("test_cmd", "python -m unittest discover -s tests", category="command", source_session_id="s1")
        store.upsert("test_cmd", "pytest -q", category="command", source_session_id="s2")
        store.upsert("pitfall_win", "Use PowerShell syntax on Windows", category="pitfall", source_session_id="s2")

        entries = store.list_entries()
        self.assertEqual(len(entries), 2)
        self.assertEqual([e.key for e in entries], ["pitfall_win", "test_cmd"] if entries[0].key == "pitfall_win" else ["test_cmd", "pitfall_win"])
        cmd_entries = store.list_entries(category="command")
        self.assertEqual(len(cmd_entries), 1)
        self.assertEqual(cmd_entries[0].content, "pytest -q")

        prompt = build_system_prompt(
            self.config,
            PromptContext(session_id="new-session", agent_name="build", confirm_policy="never", session_mode="build"),
        )
        combined = "\n".join(prompt)
        self.assertIn("<project_memory>", combined)
        self.assertIn("pytest -q", combined)
        self.assertIn("Use PowerShell syntax on Windows", combined)

        self.assertTrue(store.delete("test_cmd"))
        self.assertFalse(store.delete("nonexistent"))

    def test_memory_tools_persist_across_sessions(self) -> None:
        tools = ToolRegistry(self.config, confirm_policy="never", session_mode="build")
        ctx1 = tools.make_context("session-1", [])
        write_res = tools.execute(
            "memory_write",
            {"key": "lint_cmd", "content": "ruff check .", "category": "command"},
            ctx1,
        )
        self.assertTrue(write_res.ok)

        ctx2 = tools.make_context("session-2", [])
        read_res = tools.execute("memory_read", {"category": "command"}, ctx2)
        self.assertTrue(read_res.ok)
        self.assertIn("lint_cmd: ruff check .", read_res.content)


class MultiAgentAndBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-multiagent-tests-"))
        (self.tempdir / "target.py").write_text("def compute(x):\n    return x + 1\n", encoding="utf-8")
        (self.tempdir / "helper.py").write_text("FLAG = True\n", encoding="utf-8")
        self.config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=self.tempdir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_verifier_subagent_profile_is_readonly_and_discoverable(self) -> None:
        subagents = {p.name: p for p in list_subagent_profiles(self.config)}
        self.assertIn("explore", subagents)
        self.assertIn("verifier", subagents)
        verifier = get_agent_profile(self.config, "verifier")
        denied = {r.permission for r in verifier.permission_rules if r.action == "deny"}
        self.assertTrue({"write_file", "edit", "apply_patch", "task"}.issubset(denied))

    def test_task_tool_merges_subagent_evidence_without_elevating_parent_phase(self) -> None:
        with patch("app.agent.LLMClient", MultiAgentFakeLLM):
            agent = CodingAgent(self.config, confirm_policy="never", session_mode="build")
            result = agent.run("Fix compute bug", session_id="parent-merge", stream=False)

        self.assertEqual(result, "Localization delegated and merged.")
        parent_record = agent.sessions.load_record("parent-merge")
        ev = parent_record.info.evidence
        # Child's discoveries merged back to parent
        self.assertTrue(any(Path(p).name == "target.py" for p in ev.observed_files))
        self.assertIn("target.py", ev.candidate_files)
        self.assertIn("compute", ev.candidate_symbols)
        self.assertEqual(ev.root_cause, "Off-by-one bug in compute()")
        self.assertGreaterEqual(ev.confidence, 0.85)
        # Parent retains phase-transition authority
        self.assertEqual(ev.phase, "localize")

    def test_batch_tool_executes_read_wave_in_parallel_and_preserves_order(self) -> None:
        tools = ToolRegistry(self.config, confirm_policy="never", session_mode="build")
        ctx = tools.make_context("batch-session", [])
        res = tools.execute(
            "batch",
            {
                "tool_calls": [
                    {"tool": "read_file", "parameters": {"path": "target.py"}},
                    {"tool": "read_file", "parameters": {"path": "helper.py"}},
                    {"tool": "task", "parameters": {"description": "x", "prompt": "y", "subagent_type": "explore"}},
                ]
            },
            ctx,
        )
        # Third call (nested task) is blocked, first two succeed in 1 parallel wave
        self.assertFalse(res.ok)
        self.assertEqual(res.metadata.get("successful"), 2)
        self.assertEqual(res.metadata.get("parallel_waves"), 1)
        self.assertIn("1. read_file: ok", res.content)
        self.assertIn("2. read_file: ok", res.content)
        self.assertIn("3. task: blocked inside batch", res.content)


if __name__ == "__main__":
    unittest.main()

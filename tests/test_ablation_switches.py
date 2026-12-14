from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.agent import CodingAgent
from app.config import AgentConfig, PromptContext, SandboxConfig
from app.domain.code_index import RepoCodeIndex, get_cached_repo_index
from app.domain.observability import TraceHook
from app.domain.runtime import TokenBudget
from app.domain.sandbox import DockerSandboxExecutor
from app.domain.tool.registry import ToolRegistry
from app.prompts.environment import build_environment_prompt
from app.prompts.runtime import build_runtime_reminders
from app.session_compaction import ContextBudgetHook
from eval.swebench_report import build_variant_summary, render_markdown


class _FakeDirectEditLLM:
    """Drives a bare baseline agent without calling update_evidence or preview_patch."""

    def complete(self, system_parts, messages, tools, agent_profile, **kwargs):
        tool_names = {t["function"]["name"] for t in tools}
        assert "repo_map" not in tool_names
        assert "code_search" not in tool_names
        assert "update_evidence" not in tool_names
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        usage = {
            "input_tokens": 100,
            "output_tokens": 20,
            "total_tokens": 120,
            "latency_ms": 5,
            "estimated_cost_usd": 0.0001,
            "model_name": "fake-model",
            "provider_family": "openai",
        }
        if not tool_msgs:
            return {
                "mode": "tool",
                "tool_call_id": "c1",
                "tool_name": "edit",
                "tool_arguments": {"path": "sample.py", "old_text": "return 1", "new_text": "return 2"},
                "message": "Editing directly.",
                "usage": usage,
            }
        return {"mode": "final", "message": "Done.", "usage": usage}


class AblationSwitchesAndIndexingTests(unittest.TestCase):
    def test_disabled_tools_and_strict_visible_tools_enforce_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            cfg = AgentConfig(
                OPENAI_API_KEY="test-key",
                WORKSPACE_DIR=ws,
                SESSION_DIR=ws / ".sessions",
                CONFIRM_POLICY="never",
                strict_visible_tools=True,
                disabled_tools=["repo_map", "code_search"],
            )
            registry = ToolRegistry(cfg, confirm_policy="never", session_mode="build")
            try:
                visible = {item["function"]["name"] for item in registry.describe()}
                self.assertNotIn("repo_map", visible)
                self.assertNotIn("code_search", visible)
                ctx = registry.make_context("s1", [])
                res = registry.execute("code_search", {"query": "foo"}, ctx)
                self.assertFalse(res.ok)
                self.assertIn("disabled by runtime configuration", res.content)
            finally:
                registry.close()

    def test_bare_baseline_disables_evidence_gating_and_compaction_and_preserves_lf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "sample.py"
            target.write_bytes(b"def f():\n    return 1\n")
            cfg = AgentConfig(
                OPENAI_API_KEY="test-key",
                WORKSPACE_DIR=ws,
                SESSION_DIR=ws / ".sessions",
                CONFIRM_POLICY="never",
                disabled_tools=["repo_map", "code_search", "update_evidence", "preview_patch", "apply_patch", "revert_patch"],
                enable_evidence_gating=False,
                enable_context_compaction=False,
                max_parallel_tools=1,
            )
            agent = CodingAgent(cfg, confirm_policy="never", session_mode="build", llm=_FakeDirectEditLLM())  # type: ignore[arg-type]
            try:
                self.assertFalse(any(isinstance(h, ContextBudgetHook) for h in agent.hooks))
                out = agent.run("Fix f()", session_id="bare-1", stream=False)
                self.assertEqual(out, "Done.")
                raw = target.read_bytes()
                self.assertEqual(raw, b"def f():\n    return 2\n")
                self.assertNotIn(b"\r\n", raw)
            finally:
                agent.tools.close()

    def test_runtime_reminders_skip_evidence_block_when_gating_disabled(self) -> None:
        ctx = PromptContext(
            session_id="s1",
            agent_name="build",
            confirm_policy="never",
            session_mode="build",
            enable_evidence_gating=False,
        )
        text = "\n".join(build_runtime_reminders(ctx))
        self.assertNotIn("Evidence phase:", text)
        self.assertNotIn("propose_patch", text)

    def test_repo_code_index_prioritizes_source_over_tests_and_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "src" / "zeta").mkdir(parents=True)
            # Create test files sorted alphabetically before src/zeta
            for idx in range(5):
                (ws / "tests" / f"a_test_{idx}.py").write_text(f"def test_dummy_{idx}():\n    pass\n", encoding="utf-8")
            (ws / "src" / "zeta" / "engine.py").write_text("class ZetaRouter:\n    def route(self):\n        return True\n", encoding="utf-8")

            # Even with tight max_files=3, source file in src/zeta MUST beat tests/
            idx_obj = RepoCodeIndex(ws, max_files=3)
            idx_obj.build()
            hits = idx_obj.search("ZetaRouter")
            self.assertTrue(hits)
            self.assertEqual(hits[0].symbol.path, "src/zeta/engine.py")

            # Cache returns exact same object when unchanged, rebuilds after modification
            c1 = get_cached_repo_index(ws, max_files=10)
            c2 = get_cached_repo_index(ws, max_files=10)
            self.assertIs(c1, c2)
            (ws / "src" / "zeta" / "extra.py").write_text("def brand_new_symbol():\n    return 42\n", encoding="utf-8")
            c3 = get_cached_repo_index(ws, max_files=10)
            self.assertIsNot(c1, c3)
            self.assertTrue(c3.search("brand_new_symbol"))

    def test_swebench_configs_load_cleanly(self) -> None:
        cfg_dir = Path(__file__).resolve().parents[1] / "eval" / "swebench_configs"
        expected = {
            "v2_full_harness.json": (True, True, 4, []),
            "v3_light_harness.json": (False, True, 4, ["update_evidence", "preview_patch", "apply_patch", "revert_patch"]),
            "v4_harness_1b.json": (False, True, 4, ["update_evidence", "preview_patch", "apply_patch"]),
            "ablation_no_code_rag.json": (True, True, 4, ["repo_map", "code_search"]),
            "ablation_bare_baseline.json": (False, False, 1, ["repo_map", "code_search", "update_evidence", "preview_patch", "apply_patch", "revert_patch"]),
            "ablation_bare_baseline_1b.json": (False, False, 1, ["repo_map", "code_search", "update_evidence", "preview_patch", "apply_patch", "revert_patch"]),
        }
        for fname, (eg, ec, mp, disabled) in expected.items():
            cfg = AgentConfig.load(config_path=cfg_dir / fname, overrides={"OPENAI_API_KEY": "k"})
            self.assertEqual(cfg.enable_evidence_gating, eg, fname)
            self.assertEqual(cfg.enable_context_compaction, ec, fname)
            self.assertEqual(cfg.max_parallel_tools, mp, fname)
            self.assertEqual(cfg.disabled_tools, disabled, fname)
            self.assertTrue(cfg.strict_visible_tools, fname)
            self.assertEqual(cfg.storage_backend, "sqlite", fname)
            if fname.endswith("_1b.json"):
                self.assertEqual(cfg.sandbox.backend, "docker", fname)
                self.assertEqual(cfg.sandbox.workspace_mount, "/testbed", fname)
                self.assertEqual(cfg.sandbox.shell_executable, "/bin/bash", fname)
                self.assertIn("conda activate testbed", cfg.sandbox.env_setup_command or "", fname)

    def test_swebench_report_joins_grades_and_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            grades = run_dir / "grades"
            grades.mkdir()
            (run_dir / "v2_full.predictions.jsonl").write_text(
                json.dumps({"instance_id": "django__1", "model_name_or_path": "v2_full", "model_patch": "diff --git a/a b/a\n"}) + "\n"
                + json.dumps({"instance_id": "sphinx__2", "model_name_or_path": "v2_full", "model_patch": ""}) + "\n",
                encoding="utf-8",
            )
            (run_dir / "v2_full.meta.jsonl").write_text(
                json.dumps({"instance_id": "django__1", "steps": 6, "total_tokens": 12000, "estimated_cost_usd": 0.005, "tool_calls": 5, "failed_tool_calls": 0, "duration_ms": 15000, "tool_counts": {"code_search": 2, "read_file": 2, "apply_patch": 1}, "final_status": "completed"}) + "\n"
                + json.dumps({"instance_id": "sphinx__2", "steps": 24, "total_tokens": 40000, "estimated_cost_usd": 0.02, "tool_calls": 18, "failed_tool_calls": 3, "duration_ms": 50000, "tool_counts": {"grep": 10}, "final_status": "max_turns"}) + "\n",
                encoding="utf-8",
            )
            (grades / "v2_full.smoke.json").write_text(
                json.dumps({"resolved_ids": ["django__1"], "unresolved_ids": [], "completed_ids": ["django__1"], "error_ids": []}),
                encoding="utf-8",
            )
            summary = build_variant_summary(run_dir, "v2_full")
            self.assertTrue(summary["graded"])
            self.assertEqual(summary["resolved"], 1)
            self.assertEqual(summary["code_rag_calls"], 2)
            self.assertEqual(summary["taxonomy"]["resolved"], 1)
            self.assertEqual(summary["taxonomy"]["max_turns_exhausted"], 1)
            md = render_markdown([summary], title="Test Report")
            self.assertIn("50.0%", md)
            self.assertIn("django__1", md)

    def test_docker_sandbox_conda_prelude_and_environment_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            sbx = SandboxConfig(
                backend="docker",
                docker_image="swebench/sweb.eval.x86_64.django_1776_django-11885:latest",
                read_only_root=False,
                workspace_mount="/testbed",
                shell_executable="/bin/bash",
                env_setup_command="source /opt/miniconda3/bin/activate && conda activate testbed",
            )
            executor = DockerSandboxExecutor(sbx)
            cmd = executor.build_docker_command("pytest -q", ws, "sbx-1b")
            self.assertNotIn("--read-only", cmd)
            self.assertEqual(cmd[cmd.index("-w") + 1], "/testbed")
            self.assertEqual(cmd[-3][:5], "/bin/")
            self.assertEqual(cmd[-3], "/bin/bash")
            self.assertIn("conda activate testbed || exit 125\npytest -q", cmd[-1])

            cfg = AgentConfig(OPENAI_API_KEY="k", WORKSPACE_DIR=ws, SESSION_DIR=ws / ".s", sandbox=sbx)
            env_prompt = build_environment_prompt(
                cfg,
                PromptContext(session_id="s1", agent_name="build", confirm_policy="never", session_mode="build"),
            )
            self.assertIn("Shell sandbox: docker", env_prompt)
            self.assertIn("/testbed", env_prompt)
            reg = ToolRegistry(cfg, confirm_policy="never", session_mode="build")
            try:
                bash_spec = next(item for item in reg.describe() if item["function"]["name"] == "bash")
                self.assertIn("Docker container", bash_spec["function"]["description"])
                self.assertIn("POSIX bash", bash_spec["function"]["description"])
            finally:
                reg.close()

    def test_direct_edit_records_revert_snapshot_and_lightweight_validation_gate(self) -> None:
        class _UnvalidatedThenTestedLLM:
            def __init__(self) -> None:
                self.calls = 0

            def complete(self, system_parts, messages, tools, agent_profile, **kwargs):
                self.calls += 1
                usage = {"input_tokens": 20, "output_tokens": 5, "total_tokens": 25, "latency_ms": 1, "estimated_cost_usd": 0.0, "model_name": "m", "provider_family": "openai"}
                if self.calls == 1:
                    return {
                        "mode": "tool",
                        "tool_call_id": "c_edit",
                        "tool_name": "edit",
                        "tool_arguments": {"path": "mod.py", "old_text": "return 1", "new_text": "return 2"},
                        "message": "Edited mod.py.",
                        "usage": usage,
                    }
                if self.calls == 2:
                    # Try finishing immediately without running tests -> Validation Gate should block once
                    return {"mode": "final", "message": "Done early.", "usage": usage}
                if self.calls == 3:
                    # Verify validation gate message arrived
                    last_tool_msg = next(m["content"] for m in reversed(messages) if m.get("role") == "tool")
                    assert "Post-edit verification required" in str(last_tool_msg)
                    return {
                        "mode": "tool",
                        "tool_call_id": "c_test",
                        "tool_name": "bash",
                        "tool_arguments": {"command": "python -c \"import mod; assert mod.f() == 2\""},
                        "message": "Running verification.",
                        "usage": usage,
                    }
                return {"mode": "final", "message": "Verified and done.", "usage": usage}

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "mod.py"
            target.write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
            cfg = AgentConfig(
                OPENAI_API_KEY="k",
                WORKSPACE_DIR=ws,
                SESSION_DIR=ws / ".s",
                CONFIRM_POLICY="never",
                enable_evidence_gating=False,
                require_post_edit_validation=True,
            )
            llm = _UnvalidatedThenTestedLLM()
            agent = CodingAgent(cfg, confirm_policy="never", session_mode="build", llm=llm)  # type: ignore[arg-type]
            try:
                out = agent.run("Fix f()", session_id="vg-1", stream=False)
                self.assertEqual(out, "Verified and done.")
                self.assertEqual(llm.calls, 4)
                self.assertEqual(len(agent.tools.applied_patches), 1)
                patch_id = next(iter(agent.tools.applied_patches))
                ctx = agent.tools.make_context("vg-1", [])
                rev = agent.tools.execute("revert_patch", {"patch_id": patch_id}, ctx)
                self.assertTrue(rev.ok)
                self.assertEqual(target.read_text(encoding="utf-8"), "def f():\n    return 1\n")
            finally:
                agent.tools.close()

    def test_doom_loop_circuit_breaker_and_reason_reporting(self) -> None:
        class _RepeatingBashLLM:
            def __init__(self) -> None:
                self.calls = 0

            def complete(self, system_parts, messages, tools, agent_profile, **kwargs):
                self.calls += 1
                usage = {"input_tokens": 20, "output_tokens": 5, "total_tokens": 25, "latency_ms": 1, "estimated_cost_usd": 0.0, "model_name": "m", "provider_family": "openai"}
                if self.calls >= 4:
                    tool_msgs = [m for m in messages if m.get("role") == "tool" and "doom_loop" in str(m.get("content", ""))]
                    assert any("with the same arguments repeatedly" in str(m.get("content", "")) for m in tool_msgs)
                return {
                    "mode": "tool",
                    "tool_call_id": f"c_{self.calls}",
                    "tool_name": "bash",
                    "tool_arguments": {"command": "python -c \"exit(0)\""},
                    "message": "Retry.",
                    "usage": usage,
                }

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            cfg = AgentConfig(
                OPENAI_API_KEY="k",
                WORKSPACE_DIR=ws,
                SESSION_DIR=ws / ".s",
                CONFIRM_POLICY="never",
                MAX_TURNS=20,
                doom_loop_threshold=3,
                continue_loop_on_deny=True,
                max_consecutive_doom_blocks=3,
                enable_evidence_gating=False,
            )
            llm = _RepeatingBashLLM()
            agent = CodingAgent(cfg, confirm_policy="never", session_mode="build", llm=llm)  # type: ignore[arg-type]
            try:
                out = agent.run("Do task", session_id="doom-cb", stream=False)
                self.assertIn("blocked", out.lower())
                # Calls 1, 2 succeed; calls 3, 4, 5 hit doom_loop and trip circuit breaker at 3 consecutive blocks (NOT 20 turns)
                self.assertEqual(llm.calls, 5)
                stats = agent.get_runtime_stats()["trace_metrics"]
                self.assertEqual(stats["status"], "blocked")
            finally:
                agent.tools.close()

    def test_bash_wrapper_canonicalization_and_non_test_validation_filter(self) -> None:
        from app.domain.runtime.hooks import canonical_signature

        self.assertEqual(
            canonical_signature("bash", {"command": "python  -c  'print(1)' 2>&1 | cat ;"}),
            canonical_signature("bash", {"command": "python -c 'print(1)'"}),
        )
        self.assertNotEqual(
            canonical_signature("bash", {"command": "pytest -q | tail -20"}),
            canonical_signature("bash", {"command": "pytest -q"}),
        )

    def test_workspace_guard_allows_python_identifiers_and_cooldown_unblocks_bash(self) -> None:
        from app.domain.permission import PermissionError as GuardPermissionError, WorkspaceGuard
        from app.domain.runtime.hooks import DoomLoopDetector

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            guard = WorkspaceGuard(ws)
            # Substrings "rm " in "form " and "del " in "model " must NOT false-positive
            guard.ensure_command_allowed("python -c 'model = User; form = AuthenticationForm(); s.format()'")
            with self.assertRaises(GuardPermissionError):
                guard.ensure_command_allowed("ls && rm -rf /tmp/foo")

            # error_streak must NOT lock out bash on varied failing commands
            detector = DoomLoopDetector(exact_threshold=4, error_streak_threshold=3)
            history = [
                ("bash", {"command": "grep foo a.py"}, False),
                ("bash", {"command": "grep bar b.py"}, False),
                ("bash", {"command": "pytest -q tests/a.py"}, False),
            ]
            self.assertIsNone(detector.check(history, "bash", {"command": "pytest -q tests/b.py"}))

            # Alternating edit -> revert_patch -> edit -> revert_patch triggers oscillation despite differing patch_ids
            revert_hist = [
                ("edit", {"path": "a.py", "old_text": "x", "new_text": "y"}, True),
                ("revert_patch", {"patch_id": "p1"}, True),
                ("edit", {"path": "a.py", "old_text": "x", "new_text": "z"}, True),
            ]
            revert_match = detector.check(revert_hist, "revert_patch", {"patch_id": "p2"})
            self.assertIsNotNone(revert_match)
            self.assertEqual(revert_match.kind, "oscillation")

            # Cooldown hides the repeated tool for 1 turn then restores it
            (ws / "a.py").write_text("x = 1\n", encoding="utf-8")

            class _CooldownCheckLLM:
                def __init__(self) -> None:
                    self.tools_seen: list[list[str]] = []
                    self.step = 0

                def complete(self, system_parts, messages, tools, agent_profile, stream=False, on_text_delta=None, tool_choice="auto"):
                    self.step += 1
                    names = [t["function"]["name"] for t in tools]
                    self.tools_seen.append(names)
                    if self.step in (1, 2, 3):
                        return {
                            "mode": "tool",
                            "tool_calls": [{"tool_call_id": f"c{self.step}", "tool_name": "bash", "tool_arguments": {"command": "echo hi"}}],
                            "message": "",
                            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "latency_ms": 1, "estimated_cost_usd": 0.0},
                        }
                    if self.step == 4:
                        # Cooldown turn: bash is temporarily omitted so model reads file instead
                        return {
                            "mode": "tool",
                            "tool_calls": [{"tool_call_id": "c4", "tool_name": "read_file", "tool_arguments": {"path": "a.py"}}],
                            "message": "",
                            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "latency_ms": 1, "estimated_cost_usd": 0.0},
                        }
                    return {
                        "mode": "final",
                        "message": "Done.",
                        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "latency_ms": 1, "estimated_cost_usd": 0.0},
                    }

            cfg = AgentConfig(
                ROOT=ws,
                SESSION_DIR=ws / ".s",
                CONFIRM_POLICY="never",
                MAX_TURNS=10,
                doom_loop_threshold=3,
                continue_loop_on_deny=True,
                max_consecutive_doom_blocks=3,
                enable_evidence_gating=False,
            )
            llm = _CooldownCheckLLM()
            agent = CodingAgent(cfg, confirm_policy="never", session_mode="build", llm=llm)  # type: ignore[arg-type]
            try:
                out = agent.run("Test cooldown", session_id="cooldown-1", stream=False)
                self.assertEqual(out, "Done.")
                self.assertIn("bash", llm.tools_seen[2])
                self.assertNotIn("bash", llm.tools_seen[3])  # 1-turn cooldown omitted bash
                self.assertIn("bash", llm.tools_seen[4])     # Restored after 1 turn
            finally:
                agent.tools.close()

    def test_token_budget_enforces_cumulative_cap_and_supports_sharing(self) -> None:
        class _LoopingReadLLM:
            def __init__(self) -> None:
                self.calls = 0

            def complete(self, system_parts, messages, tools, agent_profile, **kwargs):
                self.calls += 1
                usage = {
                    "input_tokens": 80,
                    "output_tokens": 20,
                    "total_tokens": 100,
                    "latency_ms": 2,
                    "estimated_cost_usd": 0.001,
                    "model_name": "fake",
                    "provider_family": "openai",
                }
                return {
                    "mode": "tool",
                    "tool_call_id": f"c{self.calls}",
                    "tool_name": "read_file",
                    "tool_arguments": {"path": "a.py", "start_line": 1, "end_line": self.calls},
                    "message": "",
                    "usage": usage,
                }

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "a.py").write_text("x = 1\ny = 2\nz = 3\n", encoding="utf-8")
            shared_budget = TokenBudget(max_total_tokens=200)
            trace = TraceHook(trace_dir=ws / ".traces", enable_langfuse=False)
            cfg = AgentConfig(
                OPENAI_API_KEY="k",
                WORKSPACE_DIR=ws,
                SESSION_DIR=ws / ".s",
                CONFIRM_POLICY="never",
                MAX_TURNS=10,
                MAX_TOTAL_TOKENS=200,
                enable_evidence_gating=False,
                enable_doom_loop=False,
            )
            llm = _LoopingReadLLM()
            agent = CodingAgent(
                cfg,
                confirm_policy="never",
                session_mode="build",
                hooks=[trace],
                llm=llm,  # type: ignore[arg-type]
                token_budget=shared_budget,
            )
            try:
                out = agent.run("Inspect a.py", session_id="budget-1", stream=False)
                self.assertIn("cumulative token budget", out)
                # 2 calls * 100 tokens = 200 -> stops BEFORE making call #3
                self.assertEqual(llm.calls, 2)
                self.assertTrue(shared_budget.exhausted)
                self.assertEqual(shared_budget.remaining, 0)
                stats = agent.get_runtime_stats()
                self.assertEqual(stats["token_budget"]["total_tokens"], 200)
                self.assertTrue(stats["token_budget"]["exhausted"])

                # A second agent sharing the same exhausted TokenBudget must make 0 LLM calls
                llm2 = _LoopingReadLLM()
                agent2 = CodingAgent(
                    cfg,
                    confirm_policy="never",
                    session_mode="build",
                    llm=llm2,  # type: ignore[arg-type]
                    token_budget=shared_budget,
                )
                try:
                    out2 = agent2.run("Verify a.py", session_id="budget-2", stream=False)
                    self.assertIn("cumulative token budget", out2)
                    self.assertEqual(llm2.calls, 0)
                finally:
                    agent2.tools.close()
            finally:
                agent.tools.close()

    def test_enable_doom_loop_false_disables_detection_and_cooldown(self) -> None:
        class _RepeatedEchoLLM:
            def __init__(self) -> None:
                self.calls = 0
                self.tools_seen: list[list[str]] = []

            def complete(self, system_parts, messages, tools, agent_profile, **kwargs):
                self.calls += 1
                self.tools_seen.append([t["function"]["name"] for t in tools])
                usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "latency_ms": 1, "estimated_cost_usd": 0.0}
                if self.calls <= 4:
                    return {
                        "mode": "tool",
                        "tool_call_id": f"r{self.calls}",
                        "tool_name": "read_file",
                        "tool_arguments": {"path": "a.py"},
                        "message": "",
                        "usage": usage,
                    }
                return {"mode": "final", "message": "Finished without doom block.", "usage": usage}

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
            cfg = AgentConfig(
                OPENAI_API_KEY="k",
                WORKSPACE_DIR=ws,
                SESSION_DIR=ws / ".s",
                CONFIRM_POLICY="never",
                MAX_TURNS=8,
                doom_loop_threshold=2,
                enable_doom_loop=False,
                enable_evidence_gating=False,
            )
            llm = _RepeatedEchoLLM()
            agent = CodingAgent(cfg, confirm_policy="never", session_mode="build", llm=llm)  # type: ignore[arg-type]
            try:
                out = agent.run("Read repeatedly", session_id="nodoom-1", stream=False)
                self.assertEqual(out, "Finished without doom block.")
                self.assertEqual(llm.calls, 5)
                for seen in llm.tools_seen:
                    self.assertIn("read_file", seen)
            finally:
                agent.tools.close()

    def test_exp1_ablation_configs_enforce_strict_single_variable_isolation(self) -> None:
        from app.agents import get_agent_profile

        cfg_dir = Path(__file__).resolve().parents[1] / "eval" / "swebench_configs"
        expected = {
            # name: (rag_disabled, compaction, max_parallel, doom_loop, post_edit_val, revert_disabled)
            "exp1_a_baseline.json": (True, False, 1, False, False, True),
            "exp1_b_v4_full.json": (False, True, 4, True, True, False),
            "exp1_c_no_code_rag.json": (True, True, 4, True, True, False),
            "exp1_d_no_compaction.json": (False, False, 4, True, True, False),
            "exp1_e_no_parallel.json": (False, True, 1, True, True, False),
            "exp1_f_no_doom_loop.json": (False, True, 4, False, True, False),
            "exp1_g_no_validation_gate.json": (False, True, 4, True, False, False),
        }
        prompts: set[str] = set()
        for fname, (rag_off, comp, mp, doom, val_gate, rev_off) in expected.items():
            cfg = AgentConfig.load(config_path=cfg_dir / fname, overrides={"OPENAI_API_KEY": "k"})
            self.assertEqual(cfg.context_window_tokens, 32000, fname)
            self.assertEqual(cfg.max_turns, 32, fname)
            self.assertEqual(cfg.max_total_tokens, 500000, fname)
            self.assertEqual(cfg.storage_backend, "sqlite", fname)
            self.assertEqual(cfg.sandbox.backend, "docker", fname)
            self.assertEqual(cfg.enable_evidence_gating, False, fname)
            self.assertEqual(cfg.enable_context_compaction, comp, fname)
            self.assertEqual(cfg.max_parallel_tools, mp, fname)
            self.assertEqual(cfg.enable_doom_loop, doom, fname)
            self.assertEqual(cfg.require_post_edit_validation, val_gate, fname)
            self.assertEqual("code_search" in cfg.disabled_tools, rag_off, fname)
            self.assertEqual("repo_map" in cfg.disabled_tools, rag_off, fname)
            self.assertEqual("revert_patch" in cfg.disabled_tools, rev_off, fname)
            profile = get_agent_profile(cfg, cfg.agent_name)
            self.assertEqual(profile.options.get("temperature"), 0.1, fname)
            prompts.add(profile.prompt)
        # All 7 groups must share the exact same unified enhanced prompt
        self.assertEqual(len(prompts), 1)

    def test_swebench_report_computes_cost_per_resolved_and_token_budget_taxonomy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            grades = run_dir / "grades"
            grades.mkdir()
            (run_dir / "exp1_b.predictions.jsonl").write_text(
                json.dumps({"instance_id": "d__1", "model_name_or_path": "exp1_b", "model_patch": "diff --git a/x b/x\n"}) + "\n"
                + json.dumps({"instance_id": "d__2", "model_name_or_path": "exp1_b", "model_patch": ""}) + "\n",
                encoding="utf-8",
            )
            (run_dir / "exp1_b.meta.jsonl").write_text(
                json.dumps({"instance_id": "d__1", "steps": 8, "total_tokens": 50000, "estimated_cost_usd": 0.02, "tool_calls": 10, "failed_tool_calls": 1, "duration_ms": 20000, "tool_counts": {"read_file": 5}, "final_status": "completed"}) + "\n"
                + json.dumps({"instance_id": "d__2", "steps": 20, "total_tokens": 500000, "estimated_cost_usd": 0.10, "tool_calls": 20, "failed_tool_calls": 2, "duration_ms": 80000, "tool_counts": {"bash": 10}, "final_status": "token_budget_exhausted"}) + "\n",
                encoding="utf-8",
            )
            (grades / "exp1_b.eval.json").write_text(
                json.dumps({"resolved_ids": ["d__1"], "unresolved_ids": [], "completed_ids": ["d__1"], "error_ids": []}),
                encoding="utf-8",
            )
            summary = build_variant_summary(run_dir, "exp1_b")
            self.assertEqual(summary["taxonomy"]["token_budget_exhausted"], 1)
            self.assertEqual(summary["token_budget_exhausted"], 1)
            self.assertAlmostEqual(summary["cost_per_resolved_usd"], 0.12, places=4)
            md = render_markdown([summary], title="Exp 1 Report")
            self.assertIn("Cost/Resolved ($)", md)
            self.assertIn("$0.1200", md)
            self.assertIn("token_budget_exhausted", md)


if __name__ == "__main__":
    unittest.main()

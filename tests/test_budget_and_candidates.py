from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from app.agent import CodingAgent
from app.config import AgentConfig
from app.domain.observability import TraceHook
from app.domain.runtime import (
    BudgetReservation,
    CandidatePatchTracker,
    TokenBudget,
)
from app.domain.tool import ToolRegistry


def _usage(in_tok: int, out_tok: int, cost: float = 0.001) -> dict[str, object]:
    return {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
        "latency_ms": 5,
        "estimated_cost_usd": cost,
        "model_name": "mock-model",
        "provider_family": "openai",
    }


class ForcedFinalFakeLLM:
    def __init__(self, first_usage: dict[str, object], second_usage: dict[str, object]) -> None:
        self.first_usage = first_usage
        self.second_usage = second_usage
        self.calls = 0
        self.captured_profiles = []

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
        self.captured_profiles.append(agent_profile)
        if self.calls == 1:
            # Incomplete message while tools are locked -> triggers _force_final_response
            return {
                "mode": "final",
                "message": "Let me inspect more files first.",
                "usage": dict(self.first_usage),
            }
        return {
            "mode": "final",
            "message": "Confirmed root cause and verified output.",
            "usage": dict(self.second_usage),
        }


class SharedBudgetSubagentFakeLLM:
    calls_by_agent: dict[str, int] = {}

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
        name = agent_profile.name
        SharedBudgetSubagentFakeLLM.calls_by_agent[name] = (
            SharedBudgetSubagentFakeLLM.calls_by_agent.get(name, 0) + 1
        )
        tool_calls_done = [m for m in messages if m.get("role") == "tool"]

        if name == "explore":
            if len(tool_calls_done) == 0:
                return {
                    "mode": "tool",
                    "tool_call_id": "sub_read_1",
                    "tool_name": "read_file",
                    "tool_arguments": {"path": "calc.py"},
                    "message": "Inspecting calc.py",
                    "usage": _usage(100, 50, cost=0.0015),
                }
            return {
                "mode": "final",
                "message": "Found bug in calc.py::add",
                "usage": _usage(120, 30, cost=0.0015),
            }

        if len(tool_calls_done) == 0:
            return {
                "mode": "tool",
                "tool_call_id": "parent_task_1",
                "tool_name": "task",
                "tool_arguments": {
                    "description": "Locate add bug",
                    "prompt": "Read calc.py and locate the bug.",
                    "subagent_type": "explore",
                },
                "message": "Delegating exploration to subagent.",
                "usage": _usage(80, 20, cost=0.0010),
            }
        return {
            "mode": "final",
            "message": "Subagent completed localization.",
            "usage": _usage(60, 20, cost=0.0008),
        }


class PreflightCapFakeLLM:
    def __init__(self, *, raise_on_call: bool = False) -> None:
        self.raise_on_call = raise_on_call
        self.calls = 0
        self.observed_max_tokens: list[int | None] = []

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
        self.observed_max_tokens.append(agent_profile.options.get("max_tokens"))
        if self.raise_on_call:
            raise RuntimeError("simulated provider failure")
        return {
            "mode": "tool",
            "tool_call_id": f"call_{self.calls}",
            "tool_name": "read_file",
            "tool_arguments": {"path": "calc.py"},
            "message": "Reading calc.py",
            "usage": _usage(500, 150, cost=0.0065),
        }


class CandidateTrackingFlowFakeLLM:
    def __init__(self) -> None:
        self.step = 0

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
        self.step += 1
        if self.step == 1:
            return {
                "mode": "tool",
                "tool_call_id": "edit_1",
                "tool_name": "edit",
                "tool_arguments": {
                    "path": "calc.py",
                    "old_text": "return a - b",
                    "new_text": "return a * b",
                },
                "message": "Applying candidate edit.",
                "usage": _usage(100, 40, cost=0.001),
            }
        if self.step == 2:
            return {
                "mode": "tool",
                "tool_call_id": "bash_fail_1",
                "tool_name": "bash",
                "tool_arguments": {
                    "command": 'python -c "import calc; assert calc.add(2, 3) == 5"',
                },
                "message": "Testing candidate edit with real assertion.",
                "usage": _usage(120, 40, cost=0.001),
            }
        if self.step == 3:
            # Weakened self-test that passes without fixing the bug
            return {
                "mode": "tool",
                "tool_call_id": "bash_weak_1",
                "tool_name": "bash",
                "tool_arguments": {
                    "command": 'python -c "import calc; assert calc.add(2, 2) == 4"',
                },
                "message": "Running weakened self-check.",
                "usage": _usage(120, 40, cost=0.001),
            }
        return {
            "mode": "final",
            "message": "Finished editing calc.py.",
            "usage": _usage(90, 30, cost=0.001),
        }


class UnifiedBudgetControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-budget-41-"))
        (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_forced_final_response_is_billed_traced_and_reconciled(self) -> None:
        config = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            MAX_TURNS=1,
            MAX_TOTAL_TOKENS=5000,
            ENFORCE_PREFLIGHT_BUDGET=True,
            ENABLE_EVIDENCE_GATING=False,
        )
        llm = ForcedFinalFakeLLM(
            first_usage=_usage(120, 30, cost=0.0015),
            second_usage=_usage(200, 50, cost=0.0025),
        )
        agent = CodingAgent(config, confirm_policy="never", session_mode="build", llm=llm)
        out = agent.run("Explain calc.py", session_id="forced-billed", stream=False)

        self.assertEqual(out, "Confirmed root cause and verified output.")
        self.assertEqual(llm.calls, 2)

        stats = agent.get_runtime_stats()
        budget_snap = stats["token_budget"]
        self.assertEqual(budget_snap["total_tokens"], 400)
        self.assertEqual(budget_snap["input_tokens"], 320)
        self.assertEqual(budget_snap["output_tokens"], 80)
        self.assertEqual(budget_snap["calls"], 2)
        self.assertEqual(budget_snap["steps"], 2)
        self.assertAlmostEqual(budget_snap["estimated_cost_usd"], 0.004, places=6)
        self.assertEqual(budget_snap["by_role"]["primary"]["total_tokens"], 150)
        self.assertEqual(budget_snap["by_role"]["forced_final"]["total_tokens"], 250)
        self.assertEqual(budget_snap["by_role"]["forced_final"]["steps"], 1)

        # Three-way reconciliation: TokenBudget == TraceHook == SessionInfo
        trace_metrics = stats["trace_metrics"]
        self.assertEqual(trace_metrics["llm_calls"], 2)
        self.assertEqual(trace_metrics["total_tokens"], 400)
        self.assertAlmostEqual(trace_metrics["estimated_cost_usd"], 0.004, places=6)

        session_info = agent.get_session_info("forced-billed")
        self.assertEqual(session_info.usage.total_tokens, 400)
        self.assertAlmostEqual(session_info.usage.estimated_cost_usd, 0.004, places=6)

    def test_forced_final_response_skips_llm_when_budget_already_exhausted(self) -> None:
        config = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            MAX_TURNS=1,
            MAX_TOTAL_TOKENS=150,
            ENFORCE_PREFLIGHT_BUDGET=False,
            ENABLE_EVIDENCE_GATING=False,
        )
        llm = ForcedFinalFakeLLM(
            first_usage=_usage(120, 30, cost=0.0015),
            second_usage=_usage(200, 50, cost=0.0025),
        )
        agent = CodingAgent(config, confirm_policy="never", session_mode="build", llm=llm)
        out = agent.run("Explain calc.py", session_id="forced-exhausted", stream=False)

        self.assertEqual(llm.calls, 1)
        self.assertIn("reached the tool budget", out)
        budget_snap = agent.get_runtime_stats()["token_budget"]
        self.assertEqual(budget_snap["total_tokens"], 150)
        self.assertTrue(budget_snap["exhausted"])
        self.assertNotIn("forced_final", budget_snap["by_role"])

    def test_task_tool_subagent_shares_parent_budget_and_blocks_when_exhausted(self) -> None:
        SharedBudgetSubagentFakeLLM.calls_by_agent = {}
        config = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            MAX_TURNS=6,
            MAX_TOTAL_TOKENS=500,
            MAX_TOTAL_STEPS=10,
            ENABLE_EVIDENCE_GATING=False,
        )
        with patch("app.agent.LLMClient", SharedBudgetSubagentFakeLLM):
            agent = CodingAgent(config, confirm_policy="never", session_mode="build")
            out = agent.run("Find bug in calc.py", session_id="shared-subagent", stream=False)

        self.assertEqual(out, "Subagent completed localization.")
        snap = agent.get_runtime_stats()["token_budget"]
        # Parent: 100 + 80 = 180 (2 calls, 2 steps); Explore: 150 + 150 = 300 (2 calls, 2 steps)
        self.assertEqual(snap["total_tokens"], 480)
        self.assertEqual(snap["calls"], 4)
        self.assertEqual(snap["steps"], 4)
        self.assertAlmostEqual(snap["estimated_cost_usd"], 0.0048, places=6)
        self.assertEqual(snap["by_role"]["primary"]["total_tokens"], 180)
        self.assertEqual(snap["by_role"]["subagent:explore"]["total_tokens"], 300)
        self.assertEqual(snap["by_role"]["subagent:explore"]["steps"], 2)

        # Exhausted shared budget must immediately reject launching another subagent with 0 LLM calls
        SharedBudgetSubagentFakeLLM.calls_by_agent = {}
        exhausted_budget = TokenBudget(max_total_tokens=200)
        exhausted_budget.record(150, 50, 200, role="primary")
        tools = ToolRegistry(config, confirm_policy="never", session_mode="build")
        tools.token_budget = exhausted_budget
        ctx = tools.make_context("blocked-parent", [])
        with patch("app.agent.LLMClient", SharedBudgetSubagentFakeLLM):
            res = tools.execute(
                "task",
                {
                    "description": "Should not start",
                    "prompt": "Read calc.py",
                    "subagent_type": "explore",
                },
                ctx,
            )
        self.assertFalse(res.ok)
        self.assertTrue(res.metadata.get("budget_exhausted"))
        self.assertEqual(SharedBudgetSubagentFakeLLM.calls_by_agent, {})

    def test_concurrent_budget_reservations_never_double_spend_tokens_or_steps(self) -> None:
        # 1. Token concurrency: 1200 budget, each caller needs 300 in + 300 out = 600 -> exactly 2 of 8 fit
        budget = TokenBudget(
            max_total_tokens=1200,
            max_output_tokens_per_call=300,
            min_output_tokens=200,
        )
        barrier = threading.Barrier(8)
        results: list[BudgetReservation | None] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            barrier.wait()
            res = budget.reserve(300, role=f"worker:{idx}")
            with lock:
                results.append(res)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        granted = [r for r in results if r is not None]
        self.assertEqual(len(granted), 2)
        self.assertEqual(budget.reserved_tokens, 1200)
        self.assertEqual(budget.remaining, 0)
        self.assertTrue(budget.exhausted)

        # Releasing one reservation frees 600 tokens cleanly
        budget.release(granted[0])
        self.assertEqual(budget.reserved_tokens, 600)
        self.assertEqual(budget.remaining, 600)
        res_retry = budget.reserve(300, role="retry")
        self.assertIsNotNone(res_retry)
        assert res_retry is not None
        self.assertEqual(res_retry.max_output_tokens, 300)
        budget.commit(res_retry, input_tokens=280, output_tokens=120, total_tokens=400, estimated_cost_usd=0.004)
        budget.release(granted[1])
        self.assertEqual(budget.reserved_tokens, 0)
        self.assertEqual(budget.total_tokens, 400)
        self.assertEqual(budget.remaining, 800)

        # 2. Step concurrency: max_total_steps=2 -> exactly 2 of 6 concurrent callers fit
        step_budget = TokenBudget(max_total_tokens=100000, max_total_steps=2, max_output_tokens_per_call=500)
        step_barrier = threading.Barrier(6)
        step_results: list[BudgetReservation | None] = []

        def step_worker(idx: int) -> None:
            step_barrier.wait()
            res = step_budget.reserve(100, role=f"step:{idx}")
            with lock:
                step_results.append(res)

        step_threads = [threading.Thread(target=step_worker, args=(i,)) for i in range(6)]
        for t in step_threads:
            t.start()
        for t in step_threads:
            t.join()

        step_granted = [r for r in step_results if r is not None]
        self.assertEqual(len(step_granted), 2)
        self.assertEqual(step_budget.remaining_steps, 0)
        self.assertTrue(step_budget.exhausted)

    def test_preflight_guard_clamps_output_cap_stops_early_and_releases_on_error(self) -> None:
        # 1. Output clamping + preflight stop before unaffordable 2nd call
        config = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            MAX_TURNS=5,
            MAX_TOTAL_TOKENS=4000,
            MAX_OUTPUT_TOKENS_PER_CALL=500,
            MIN_OUTPUT_TOKENS_FOR_CALL=200,
            ENFORCE_PREFLIGHT_BUDGET=True,
            ENABLE_EVIDENCE_GATING=False,
        )
        # Pre-seed budget so step 0 has ~3500 headroom (clamped to 500) and after spending 650,
        # step 1 has less remaining than est_in + 200 -> stopped BEFORE 2nd LLM call.
        # Compute exact available by running once with a tight budget.
        tight_budget = TokenBudget(
            max_total_tokens=2000,
            max_output_tokens_per_call=500,
            min_output_tokens=200,
        )
        # Consume 1000 tokens up front -> remaining 1000, enough for step 0 if prompt est_in <= 800,
        # wait: system prompt + tool schemas can be ~1500-2500 tokens! So measure with generous budget first.
        probe_llm = PreflightCapFakeLLM()
        agent = CodingAgent(config, confirm_policy="never", session_mode="build", llm=probe_llm)
        # Set tight budget sized relative to actual first call input estimate using a tiny prompt:
        # Actually run with max_total_tokens=10000 first? Even simpler: pass custom budget after knowing est_in!
        # Let's check est_in from processor directly so the test is deterministic regardless of prompt size.
        state_prompt = agent.processor._build_prompt(
            state=type("S", (), {"session_id": "s", "active_mode": "build", "mode_switched": False, "previous_mode": "build", "tool_repeat_warning": None, "blocked_reason": None})(),
            max_steps_reached=False,
            evidence=agent.tools.evidence_state,
        )
        est_in = agent.processor._estimate_call_input_tokens(
            state_prompt,
            [{"role": "user", "content": "Read calc.py"}],
            agent.tools.describe(),
        )
        # Choose total budget = est_in + 400 (clamped below MAX_OUTPUT_TOKENS_PER_CALL=500 -> cap=400!).
        # Step 0 consumes 650 tokens -> remaining = est_in - 250 < est_in + 200 -> Step 1 MUST stop preflight!
        deterministic_budget = TokenBudget(
            max_total_tokens=est_in + 400,
            max_output_tokens_per_call=500,
            min_output_tokens=200,
        )
        agent2 = CodingAgent(
            config,
            confirm_policy="never",
            session_mode="build",
            llm=probe_llm,
            token_budget=deterministic_budget,
        )
        out = agent2.run("Read calc.py", session_id="preflight-clamp", stream=False)

        self.assertEqual(probe_llm.calls, 1)
        self.assertIsNotNone(probe_llm.observed_max_tokens[0])
        self.assertLessEqual(probe_llm.observed_max_tokens[0], 400)
        self.assertGreaterEqual(probe_llm.observed_max_tokens[0], 200)
        self.assertIn("preflight budget guard", out)
        self.assertEqual(deterministic_budget.reserved_tokens, 0)
        self.assertEqual(deterministic_budget.active_reservation_count, 0)

        # 2. Exception during LLM call MUST release reservation (no leak)
        err_budget = TokenBudget(
            max_total_tokens=est_in + 1000,
            max_output_tokens_per_call=500,
            min_output_tokens=200,
        )
        err_llm = PreflightCapFakeLLM(raise_on_call=True)
        err_agent = CodingAgent(
            config,
            confirm_policy="never",
            session_mode="build",
            llm=err_llm,
            token_budget=err_budget,
        )
        with self.assertRaises(RuntimeError):
            err_agent.run("Read calc.py", session_id="preflight-err", stream=False)
        self.assertEqual(err_budget.reserved_tokens, 0)
        self.assertEqual(err_budget.active_reservation_count, 0)
        self.assertEqual(err_budget.calls, 0)


class CandidatePatchAndFailureEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-cand-42-"))
        self.session_dir = self.tempdir / ".sessions"
        (self.tempdir / "src").mkdir()
        (self.tempdir / "src" / "mod.py").write_bytes(b"def f(x):\n    return x\n")
        (self.tempdir / "src" / "other.py").write_bytes(b"VAL = 1\r\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_candidate_patch_versioning_and_lossless_rollback_with_new_file_cleanup(self) -> None:
        tracker = CandidatePatchTracker(self.tempdir, self.session_dir, "sess-rollback")
        budget = TokenBudget(max_total_tokens=10000, max_total_steps=20)
        budget.record(400, 100, 500, estimated_cost_usd=0.005, role="primary")

        # v1: edit src/mod.py (LF)
        tracker.capture_baseline_before_edit("src/mod.py")
        (self.tempdir / "src" / "mod.py").write_bytes(b"def f(x):\n    return x + 1\n")
        v1 = tracker.record_candidate_version(
            step=2,
            tool_name="edit",
            touched_paths=["src/mod.py"],
            token_budget=budget,
            remaining_steps_override=18,
        )
        self.assertEqual(v1.version, 1)
        self.assertNotEqual(v1.patch_id, "empty")
        self.assertEqual(v1.changed_files, ["src/mod.py"])
        self.assertIn("+    return x + 1", v1.diff_text)
        self.assertEqual(v1.remaining_tokens, 9500)
        self.assertEqual(v1.remaining_steps, 18)
        self.assertTrue((tracker.store_dir / f"v1_{v1.patch_id}.diff").is_file())
        self.assertTrue(tracker.state_path.is_file())

        # v2: simulated failed repair — mutates src/mod.py, mutates src/other.py, creates src/temp_helper.py
        budget.record(600, 200, 800, estimated_cost_usd=0.008, role="primary")
        tracker.capture_baseline_before_edit("src/mod.py")
        tracker.capture_baseline_before_edit("src/other.py")
        tracker.capture_baseline_before_edit("src/temp_helper.py")
        (self.tempdir / "src" / "mod.py").write_bytes(b"def f(x):\n    return x * 999\n")
        (self.tempdir / "src" / "other.py").write_bytes(b"VAL = 999\r\n")
        (self.tempdir / "src" / "temp_helper.py").write_bytes(b"HELPER = True\n")
        v2 = tracker.record_candidate_version(
            step=5,
            tool_name="write_file",
            touched_paths=["src/mod.py", "src/other.py", "src/temp_helper.py"],
            token_budget=budget,
            remaining_steps_override=15,
        )
        self.assertEqual(v2.version, 2)
        self.assertEqual(v2.changed_files, ["src/mod.py", "src/other.py", "src/temp_helper.py"])
        self.assertEqual(tracker.consecutive_edit_steps_without_validation, 2)

        # Rollback to v1 -> byte-exact restoration + cleanup of newly created file + CRLF preserved on other.py
        rb = tracker.rollback_to_version(1, step=6, token_budget=budget)
        self.assertTrue(rb.ok, rb.error)
        self.assertEqual(rb.target_version, 1)
        self.assertEqual(rb.target_patch_id, v1.patch_id)
        self.assertEqual(rb.new_version, 3)
        self.assertIn("src/mod.py", rb.restored_files)
        self.assertIn("src/other.py", rb.restored_files)
        self.assertEqual(rb.removed_files, ["src/temp_helper.py"])
        self.assertEqual((self.tempdir / "src" / "mod.py").read_bytes(), b"def f(x):\n    return x + 1\n")
        self.assertEqual((self.tempdir / "src" / "other.py").read_bytes(), b"VAL = 1\r\n")
        self.assertFalse((self.tempdir / "src" / "temp_helper.py").exists())

        v3 = tracker.get_version(3)
        self.assertIsNotNone(v3)
        assert v3 is not None
        self.assertEqual(v3.tool_name, "rollback")
        self.assertEqual(v3.rolled_back_from_version, 2)
        self.assertEqual(v3.patch_id, v1.patch_id)
        self.assertEqual(v3.diff_text, v1.diff_text)

        # Invalid rollback targets fail cleanly
        bad_ver = tracker.rollback_to_version(99)
        self.assertFalse(bad_ver.ok)
        bad_pid = tracker.rollback_to_patch_id("nonexistent")
        self.assertFalse(bad_pid.ok)

    def test_failure_evidence_preservation_blocks_test_weakening_sphinx_10466_scenario(self) -> None:
        tracker = CandidatePatchTracker(self.tempdir, self.session_dir, "sphinx-10466-f")

        # Step 6 (v1): buggy edit (simulated)
        tracker.capture_baseline_before_edit("src/mod.py")
        (self.tempdir / "src" / "mod.py").write_bytes(b"def f(x):\n    return 'buggy'\n")
        tracker.record_candidate_version(step=6, tool_name="edit", touched_paths=["src/mod.py"])

        # Step 7: original assertion with two independent MsgOrigin instances fails
        orig_cmd = (
            "python -c \"from sphinx.builders.gettext import Catalog, MsgOrigin; "
            "c = Catalog(); c.add('T', MsgOrigin('a.rst', 0)); c.add('T', MsgOrigin('a.rst', 0)); "
            "assert list(c)[0].locations == [('a.rst', 0)]\""
        )
        t_fail, fe = tracker.record_verification_execution(
            step=7,
            tool="bash",
            command=orig_cmd,
            tool_ok=False,
            returncode=1,
            output="Traceback (most recent call last):\nAssertionError: [('a.rst', 0), ('a.rst', 0)]",
        )
        self.assertFalse(t_fail.passed)
        self.assertEqual(t_fail.kind, "assert_probe")
        self.assertIsNotNone(fe)
        assert fe is not None
        self.assertEqual(fe.evidence_id, "fe_1")
        self.assertEqual(fe.status, "unresolved")
        self.assertTrue(tracker.has_unresolved_failures())
        self.assertEqual(tracker.consecutive_edit_steps_without_validation, 0)
        self.assertEqual(tracker.consecutive_bash_turns_since_last_edit, 1)

        # Step 10: weakened self-test (reuses single object `o`) + passing repo pytest
        weak_cmd = (
            "python -c \"from sphinx.builders.gettext import Catalog, MsgOrigin; "
            "c = Catalog(); o = MsgOrigin('a.rst', 0); c.add('T', o); c.add('T', o); "
            "assert list(c)[0].locations == [('a.rst', 0)]\""
        )
        t_weak, fe_weak = tracker.record_verification_execution(
            step=10,
            tool="bash",
            command=weak_cmd,
            tool_ok=True,
            returncode=0,
            output="OK",
        )
        self.assertTrue(t_weak.passed)
        self.assertIsNone(fe_weak)
        # Critical invariant: weakened test MUST NOT clear fe_1
        self.assertEqual(len(tracker.unresolved_failures()), 1)
        self.assertEqual(tracker.unresolved_failures()[0].evidence_id, "fe_1")

        t_pytest, _ = tracker.record_verification_execution(
            step=10,
            tool="bash",
            command="pytest tests/test_build_gettext.py",
            tool_ok=True,
            returncode=0,
            output="6 passed, 1 skipped in 0.85s",
        )
        self.assertTrue(t_pytest.passed)
        # Critical invariant: passing repo pytest STILL MUST NOT clear fe_1
        self.assertEqual(len(tracker.unresolved_failures()), 1)
        self.assertEqual(tracker.latest_version.unresolved_failure_ids, ["fe_1"])

        # Step 12 (v2): real fix applied; re-running the EXACT canonical failing command clears fe_1
        (self.tempdir / "src" / "mod.py").write_bytes(b"def f(x):\n    return 'fixed'\n")
        v2 = tracker.record_candidate_version(step=12, tool_name="edit", touched_paths=["src/mod.py"])
        self.assertEqual(v2.unresolved_failure_ids, ["fe_1"])

        # Slightly different whitespace is canonicalized identically, while semantic tokens remain exact
        orig_cmd_spaced = "  " + orig_cmd.replace("; ", ";   ") + "  "
        t_reverify, _ = tracker.record_verification_execution(
            step=13,
            tool="bash",
            command=orig_cmd_spaced,
            tool_ok=True,
            returncode=0,
            output="",
        )
        self.assertTrue(t_reverify.passed)
        self.assertFalse(tracker.has_unresolved_failures())
        self.assertEqual(tracker.failure_evidences[0].status, "reverified_passed")
        self.assertEqual(tracker.failure_evidences[0].reverified_on_version, 2)
        self.assertEqual(tracker.failure_evidences[0].reverified_step, 13)

        # Independent Verifier can record verdict and explicitly dismiss an invalid historical test
        _, fe2 = tracker.record_verification_execution(
            step=14,
            tool="bash",
            command="python -c \"assert 1 == 2\"",
            tool_ok=False,
            returncode=1,
            output="AssertionError",
        )
        assert fe2 is not None
        self.assertTrue(tracker.dismiss_failure_evidence(fe2.evidence_id, verifier_note="Invalid toy assertion."))
        self.assertEqual(fe2.status, "dismissed_by_verifier")
        self.assertEqual(fe2.verifier_note, "Invalid toy assertion.")
        self.assertFalse(tracker.has_unresolved_failures())

        updated = tracker.record_verifier_outcome(
            2,
            trigger_reason="normal_submit",
            verdict="PASS",
            report={"verdict": "PASS", "checks": ["consistency", "edge", "regression", "evidence", "completeness"]},
        )
        self.assertIsNotNone(updated)
        persisted = json.loads(tracker.state_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["versions"][1]["verifier_verdict"], "PASS")
        self.assertEqual(persisted["failure_evidences"][1]["status"], "dismissed_by_verifier")

    def test_end_to_end_agent_with_candidate_tracking_and_default_off_compatibility(self) -> None:
        (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

        # 1. Default config leaves all new Phase 4.1/4.2 strict guards OFF
        default_cfg = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=self.tempdir)
        self.assertFalse(default_cfg.enforce_preflight_budget)
        self.assertFalse(default_cfg.enable_candidate_patch_tracking)
        self.assertEqual(default_cfg.max_total_steps, 0)
        self.assertEqual(default_cfg.max_output_tokens_per_call, 0)

        noop_llm = ForcedFinalFakeLLM(_usage(20, 10), _usage(20, 10))
        default_agent = CodingAgent(default_cfg, confirm_policy="never", session_mode="build", llm=noop_llm)
        default_agent.run("Hello", session_id="default-off", stream=False)
        self.assertIsNone(default_agent.active_candidate_tracker)
        self.assertNotIn("candidate_state", default_agent.get_runtime_stats())

        # 2. Opt-in config tracks candidate versions + Failure Evidence Preservation end-to-end
        tracked_cfg = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            MAX_TURNS=8,
            MAX_TOTAL_TOKENS=50000,
            ENFORCE_PREFLIGHT_BUDGET=True,
            ENABLE_CANDIDATE_PATCH_TRACKING=True,
            ENABLE_EVIDENCE_GATING=False,
        )
        flow_llm = CandidateTrackingFlowFakeLLM()
        tracked_agent = CodingAgent(tracked_cfg, confirm_policy="never", session_mode="build", llm=flow_llm)
        out = tracked_agent.run("Fix add() in calc.py", session_id="e2e-cand", stream=False)

        self.assertEqual(out, "Finished editing calc.py.")
        tracker = tracked_agent.active_candidate_tracker
        self.assertIsNotNone(tracker)
        assert tracker is not None
        self.assertEqual(len(tracker.versions), 1)
        self.assertEqual(tracker.versions[0].changed_files, ["calc.py"])
        self.assertIn("+    return a * b", tracker.versions[0].diff_text)
        # Failing assert probe (step 2) was NOT cleared by the weakened probe (step 3)
        self.assertEqual(len(tracker.unresolved_failures()), 1)
        self.assertEqual(tracker.unresolved_failures()[0].kind, "assert_probe")
        self.assertIn("AssertionError", tracker.unresolved_failures()[0].failure_summary)
        self.assertTrue(tracker.state_path.is_file())

        stats = tracked_agent.get_runtime_stats()
        self.assertIn("candidate_state", stats)
        self.assertEqual(stats["candidate_state"]["version_count"], 1)
        self.assertEqual(stats["candidate_state"]["unresolved_failure_count"], 1)
        self.assertEqual(stats["candidate_state"]["total_tests_run"], 2)


if __name__ == "__main__":
    unittest.main()

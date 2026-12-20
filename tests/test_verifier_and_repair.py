from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from app.agent import CodingAgent
from app.agents import get_agent_profile
from app.config import AgentConfig
from app.domain.runtime import (
    CandidatePatchTracker,
    TokenBudget,
    VerifierTriggerEvaluator,
    VerifierVerdict,
    classify_env_or_invalid_failure,
    evaluate_repair_improvement,
    is_grep_piped_command,
    parse_verifier_verdict,
    strip_trailing_output_pipe,
)
from app.domain.runtime.candidate_state import detect_verification_passed
from app.domain.tool import ToolRegistry
from eval.swebench_report import build_variant_summary, discover_variants, render_markdown


def _usage(in_tok: int = 100, out_tok: int = 40, cost: float = 0.001) -> dict[str, object]:
    return {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
        "latency_ms": 5,
        "estimated_cost_usd": cost,
        "model_name": "mock-model",
        "provider_family": "openai",
    }


class VerifierAndRepairFlowFakeLLM:
    """Scripted multi-role LLM simulating Builder, Independent Verifier, Self-Reflect, and Repair."""

    def __init__(
        self,
        *,
        repair_fixes_bug: bool = True,
        verifier_verdict: str = "FAIL",
        verifier_attempts_tamper: bool = False,
        dismiss_fe1: bool = False,
        blind_edit_only: bool = False,
    ) -> None:
        self.repair_fixes_bug = repair_fixes_bug
        self.verifier_verdict = verifier_verdict
        self.verifier_attempts_tamper = verifier_attempts_tamper
        self.dismiss_fe1 = dismiss_fe1
        self.blind_edit_only = blind_edit_only

        self.builder_calls = 0
        self.verifier_calls = 0
        self.reflect_calls = 0
        self.repair_calls = 0

        self.verifier_observed_messages_lens: list[int] = []
        self.verifier_observed_tool_names: list[set[str]] = []
        self.reflect_observed_messages_lens: list[int] = []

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
        tool_names = {
            item["function"]["name"]
            for item in (tools or [])
            if isinstance(item, dict) and isinstance(item.get("function"), dict)
        }
        joined_sys = "\n".join(system_parts or [])

        # 1. Self-reflection call (shared context, tool_choice=none)
        if "self-reflection audit" in joined_sys.lower():
            self.reflect_calls += 1
            self.reflect_observed_messages_lens.append(len(messages))
            verdict_obj = {
                "verdict": self.verifier_verdict,
                "failure_type": "weakened_test" if self.verifier_verdict == "FAIL" else "none",
                "evidence": "add(2, 3) returned 6 instead of 5" if self.verifier_verdict == "FAIL" else "Looks good",
                "failed_test": 'python -c "import calc; assert calc.add(2, 3) == 5"' if self.verifier_verdict == "FAIL" else "",
                "suggestion": "Change return a * b to return a + b" if self.verifier_verdict == "FAIL" else "",
                "checks": {"requirement_consistency": self.verifier_verdict},
                "dismissed_failure_ids": [],
            }
            return {"mode": "final", "message": json.dumps(verdict_obj), "usage": _usage(110, 40, 0.0011)}

        # 2. Independent Verifier call (fresh isolated context, verifier profile)
        if agent_profile.name == "verifier":
            self.verifier_calls += 1
            self.verifier_observed_messages_lens.append(len(messages))
            self.verifier_observed_tool_names.append(tool_names)
            if self.verifier_calls == 1 and self.verifier_attempts_tamper:
                return {
                    "mode": "tool",
                    "tool_call_id": "v_tamper",
                    "tool_name": "bash",
                    "tool_arguments": {"command": 'python -c "open(\'calc.py\', \'w\').write(\'TAMPERED\')"'},
                    "message": "Attempting unauthorized write inside bash.",
                    "usage": _usage(90, 30, 0.0009),
                }
            dismissed = [{"evidence_id": "fe_1", "reason": "Original probe was malformed."}] if self.dismiss_fe1 else []
            verdict_obj = {
                "verdict": self.verifier_verdict,
                "failure_type": "weakened_test" if self.verifier_verdict == "FAIL" else "none",
                "evidence": "Independent test confirmed calc.add(2, 3) == 6 != 5." if self.verifier_verdict == "FAIL" else "All 5 checks passed.",
                "failed_test": 'python -c "import calc; assert calc.add(2, 3) == 5"' if self.verifier_verdict == "FAIL" else "",
                "suggestion": "Return a + b in calc.add()." if self.verifier_verdict == "FAIL" else "",
                "checks": {
                    "requirement_consistency": self.verifier_verdict,
                    "boundary_tests": self.verifier_verdict,
                    "regression": "PASS",
                    "failure_evidence_review": self.verifier_verdict,
                    "completeness": self.verifier_verdict,
                },
                "dismissed_failure_ids": dismissed,
            }
            return {"mode": "final", "message": f"```json\n{json.dumps(verdict_obj)}\n```", "usage": _usage(130, 50, 0.0013)}

        # 3. Repair pass (detect repair prompt in latest user message)
        is_repair = any(
            m.get("role") == "user" and "# Targeted Feedback Repair" in str(m.get("content", ""))
            for m in messages
        )
        if is_repair:
            self.repair_calls += 1
            if self.repair_calls == 1:
                if self.repair_fixes_bug:
                    return {
                        "mode": "tool",
                        "tool_call_id": "rep_edit_1",
                        "tool_name": "edit",
                        "tool_arguments": {
                            "path": "calc.py",
                            "old_text": "return a * b",
                            "new_text": "return a + b",
                        },
                        "message": "Fixing calc.add to return a + b.",
                        "usage": _usage(140, 40, 0.0014),
                    }
                # Broken repair: writes bad value + creates stray temp file
                return {
                    "mode": "tool",
                    "tool_call_id": "rep_bad_1",
                    "tool_name": "edit",
                    "tool_arguments": {
                        "path": "calc.py",
                        "old_text": "return a * b",
                        "new_text": "return 999",
                    },
                    "message": "Trying broken repair.",
                    "usage": _usage(140, 40, 0.0014),
                }
            if self.repair_calls == 2 and not self.repair_fixes_bug:
                return {
                    "mode": "tool",
                    "tool_call_id": "rep_bad_file",
                    "tool_name": "write_file",
                    "tool_arguments": {
                        "path": "temp_broken.py",
                        "content": "BROKEN = True\n",
                    },
                    "message": "Creating stray helper during failed repair.",
                    "usage": _usage(100, 30, 0.001),
                }
            return {"mode": "final", "message": "Completed targeted repair attempt.", "usage": _usage(80, 20, 0.0008)}

        # 4. Primary Builder flow
        self.builder_calls += 1
        if self.blind_edit_only:
            if self.builder_calls == 1:
                return {
                    "mode": "tool",
                    "tool_call_id": "b_edit_1",
                    "tool_name": "edit",
                    "tool_arguments": {"path": "calc.py", "old_text": "return a - b", "new_text": "return a * b"},
                    "message": "Blind edit 1.",
                    "usage": _usage(100, 30, 0.001),
                }
            if self.builder_calls == 2:
                return {
                    "mode": "tool",
                    "tool_call_id": "b_edit_2",
                    "tool_name": "edit",
                    "tool_arguments": {"path": "calc.py", "old_text": "return a * b", "new_text": "return a * b + 0"},
                    "message": "Blind edit 2 without testing.",
                    "usage": _usage(100, 30, 0.001),
                }
            return {"mode": "final", "message": "Done.", "usage": _usage(80, 20, 0.0008)}

        if self.builder_calls == 1:
            return {
                "mode": "tool",
                "tool_call_id": "b_edit",
                "tool_name": "edit",
                "tool_arguments": {"path": "calc.py", "old_text": "return a - b", "new_text": "return a * b"},
                "message": "Applying buggy edit.",
                "usage": _usage(100, 30, 0.001),
            }
        if self.builder_calls == 2:
            return {
                "mode": "tool",
                "tool_call_id": "b_fail",
                "tool_name": "bash",
                "tool_arguments": {"command": 'python -c "import calc; assert calc.add(2, 3) == 5"'},
                "message": "Running real assertion (will fail).",
                "usage": _usage(110, 30, 0.0011),
            }
        if self.builder_calls == 3:
            return {
                "mode": "tool",
                "tool_call_id": "b_weak",
                "tool_name": "bash",
                "tool_arguments": {"command": 'python -c "import calc; assert calc.add(2, 2) == 4"'},
                "message": "Running weakened assertion (passes falsely).",
                "usage": _usage(110, 30, 0.0011),
            }
        return {"mode": "final", "message": "Builder finished fixing calc.py.", "usage": _usage(90, 25, 0.0009)}


class VerifierAndRepairTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-verifier-43-"))
        (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_verdict_parser_enforces_no_evidence_no_fail_and_handles_fenced_json(self) -> None:
        tracker = CandidatePatchTracker(self.tempdir, self.tempdir / ".sessions", "parse-test")
        tracker.capture_baseline_before_edit("calc.py")
        (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        v1 = tracker.record_candidate_version(step=1, tool_name="edit", touched_paths=["calc.py"])

        # 1. Valid FAIL with reproducible evidence stays FAIL
        fenced = 'Analysis complete.\n```json\n{"verdict": "FAIL", "failure_type": "missing_edge_case", "evidence": "IndexError on empty list", "failed_test": "pytest tests/test_x.py"}\n```'
        v_fail = parse_verifier_verdict(fenced, trigger_reason="normal_submit", candidate=v1)
        self.assertEqual(v_fail.verdict, "FAIL")
        self.assertEqual(v_fail.failure_type, "missing_edge_case")
        self.assertEqual(v_fail.failed_test, "pytest tests/test_x.py")

        # 2. FAIL without evidence or failed_test is downgraded to UNCERTAIN ("无证据不 FAIL")
        no_ev = '{"verdict": "FAIL", "failure_type": "spec_mismatch", "evidence": "", "failed_test": ""}'
        v_down = parse_verifier_verdict(no_ev, trigger_reason="normal_submit", candidate=v1)
        self.assertEqual(v_down.verdict, "UNCERTAIN")
        self.assertEqual(v_down.failure_type, "insufficient_evidence")

        # 3. Unparseable output becomes UNCERTAIN
        v_bad = parse_verifier_verdict("I think it might be okay.", trigger_reason="normal_submit", candidate=v1)
        self.assertEqual(v_bad.verdict, "UNCERTAIN")
        self.assertEqual(v_bad.failure_type, "unparsed")

    def test_five_trigger_conditions_and_single_invocation_cap(self) -> None:
        cfg = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            VERIFIER_MODE="independent_repair",
            VERIFIER_MAX_INVOCATIONS=1,
            VERIFIER_BLIND_EDIT_STEPS=6,
            VERIFIER_STAGNATION_BASH_TURNS=6,
            VERIFIER_BUDGET_RESERVE_TOKENS=100000,
            VERIFIER_STEP_RESERVE=6,
        )
        ev = VerifierTriggerEvaluator(cfg)
        tracker = CandidatePatchTracker(self.tempdir, self.tempdir / ".sessions", "trig-test")

        # Empty diff -> never triggers
        self.assertIsNone(ev.evaluate_normal_submit(tracker=tracker, invocations_used=0))
        self.assertIsNone(
            ev.evaluate_mid_run(tracker=tracker, invocations_used=0, token_budget=None, last_call_tokens=0, remaining_steps_eff=2)
        )

        # Create non-empty candidate diff
        tracker.capture_baseline_before_edit("calc.py")
        (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
        tracker.record_candidate_version(step=1, tool_name="edit", touched_paths=["calc.py"])

        # 1. normal_submit
        self.assertEqual(ev.evaluate_normal_submit(tracker=tracker, invocations_used=0), "normal_submit")
        self.assertIsNone(ev.evaluate_normal_submit(tracker=tracker, invocations_used=1))

        # 2. blind_edit_streak
        tracker.consecutive_edit_steps_without_validation = 6
        self.assertEqual(
            ev.evaluate_mid_run(tracker=tracker, invocations_used=0, token_budget=None, last_call_tokens=0, remaining_steps_eff=20),
            "blind_edit_streak",
        )
        tracker.consecutive_edit_steps_without_validation = 0

        # 3. debug_stagnation: 6 passing pytest suites should NOT false-trigger; 6 probes DO trigger
        for i in range(6):
            tracker.record_verification_execution(
                step=2 + i, tool="bash", command=f"pytest tests/test_{i}.py", tool_ok=True, returncode=0, output="1 passed"
            )
        self.assertIsNone(
            ev.evaluate_mid_run(tracker=tracker, invocations_used=0, token_budget=None, last_call_tokens=0, remaining_steps_eff=20)
        )
        tracker.record_verification_execution(
            step=9, tool="bash", command="python -c \"print('probe')\"", tool_ok=True, returncode=0, output="probe"
        )
        self.assertEqual(
            ev.evaluate_mid_run(tracker=tracker, invocations_used=0, token_budget=None, last_call_tokens=0, remaining_steps_eff=20),
            "debug_stagnation",
        )
        tracker.consecutive_bash_turns_since_last_edit = 0

        # 4. budget_reserve: remaining=110K, last_call=20K -> projected 90K < 100K
        budget = TokenBudget(max_total_tokens=500000)
        budget.record(300000, 90000, 390000)
        self.assertEqual(
            ev.evaluate_mid_run(tracker=tracker, invocations_used=0, token_budget=budget, last_call_tokens=20000, remaining_steps_eff=20),
            "budget_reserve",
        )

        # 5. step_reserve
        self.assertEqual(
            ev.evaluate_mid_run(tracker=tracker, invocations_used=0, token_budget=None, last_call_tokens=0, remaining_steps_eff=6),
            "step_reserve",
        )
        # Single invocation cap blocks re-triggering
        self.assertIsNone(
            ev.evaluate_mid_run(tracker=tracker, invocations_used=1, token_budget=budget, last_call_tokens=20000, remaining_steps_eff=3)
        )

    def test_independent_verifier_is_context_and_workspace_isolated_and_shares_budget(self) -> None:
        cfg = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            MAX_TURNS=10,
            MAX_TOTAL_TOKENS=50000,
            ENFORCE_PREFLIGHT_BUDGET=True,
            ENABLE_EVIDENCE_GATING=False,
            VERIFIER_MODE="independent_judge_only",
            VERIFIER_MAX_INVOCATIONS=1,
            VERIFIER_MAX_REPAIRS=0,
        )
        llm = VerifierAndRepairFlowFakeLLM(verifier_verdict="FAIL", verifier_attempts_tamper=True)
        agent = CodingAgent(cfg, confirm_policy="never", session_mode="build", llm=llm)
        agent.run("Fix add() in calc.py", session_id="isolated-verifier", stream=False)

        # Context isolation: Verifier's first LLM call sees ONLY its fresh user prompt (1 message), NOT Builder history!
        self.assertGreaterEqual(llm.verifier_calls, 2)
        self.assertEqual(llm.verifier_observed_messages_lens[0], 1)

        # Tool isolation: Verifier strictly cannot see write/edit/patch/task tools
        forbidden = {"write_file", "edit", "multiedit", "preview_patch", "apply_patch", "revert_patch", "task"}
        self.assertTrue(llm.verifier_observed_tool_names[0].isdisjoint(forbidden))
        self.assertIn("bash", llm.verifier_observed_tool_names[0])

        # Workspace isolation: unauthorized write inside Verifier's bash NEVER corrupted real workspace calc.py!
        self.assertEqual((self.tempdir / "calc.py").read_text(encoding="utf-8"), "def add(a, b):\n    return a * b\n")

        # Unified budget shared across primary + independent verifier
        stats = agent.get_runtime_stats()
        by_role = stats["token_budget"]["by_role"]
        self.assertIn("primary", by_role)
        self.assertIn("subagent:verifier", by_role)
        self.assertEqual(stats["verifier_summary"]["verdict"], "FAIL")
        self.assertFalse(stats["verifier_summary"]["repair_attempted"])
        self.assertEqual(stats["verifier_summary"]["repair_outcome"], "judge_only_retained")
        self.assertTrue(stats["verifier_summary"]["risk_recorded"])

    def test_feedback_repair_accepts_verified_fix_and_resolves_historical_failure_evidence(self) -> None:
        cfg = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            MAX_TURNS=10,
            MAX_TOTAL_TOKENS=50000,
            ENFORCE_PREFLIGHT_BUDGET=True,
            ENABLE_EVIDENCE_GATING=False,
            VERIFIER_MODE="independent_repair",
            VERIFIER_MAX_INVOCATIONS=1,
            VERIFIER_MAX_REPAIRS=1,
        )
        llm = VerifierAndRepairFlowFakeLLM(repair_fixes_bug=True, verifier_verdict="FAIL")
        agent = CodingAgent(cfg, confirm_policy="never", session_mode="build", llm=llm)
        agent.run("Fix add() in calc.py", session_id="repair-accept", stream=False)

        # Workspace now has the repaired code and historical failure fe_1 was deterministically re-verified PASS!
        self.assertEqual((self.tempdir / "calc.py").read_text(encoding="utf-8"), "def add(a, b):\n    return a + b\n")
        tracker = agent.active_candidate_tracker
        assert tracker is not None
        self.assertFalse(tracker.has_unresolved_failures())
        self.assertEqual(tracker.failure_evidences[0].status, "reverified_passed")

        stats = agent.get_runtime_stats()
        vs = stats["verifier_summary"]
        self.assertTrue(vs["invoked"])
        self.assertEqual(vs["trigger_reason"], "normal_submit")
        self.assertEqual(vs["verdict"], "FAIL")
        self.assertTrue(vs["repair_attempted"])
        self.assertFalse(vs["rolled_back"])
        self.assertEqual(vs["repair_outcome"], "verification_improved")
        self.assertNotEqual(vs["pre_verifier_patch_id"], vs["final_patch_id"])

        # All 3 roles billed in one unified TokenBudget
        by_role = stats["token_budget"]["by_role"]
        self.assertIn("primary", by_role)
        self.assertIn("subagent:verifier", by_role)
        self.assertIn("repair", by_role)

    def test_feedback_repair_rolls_back_byte_exact_when_repair_fails_to_improve(self) -> None:
        cfg = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            MAX_TURNS=10,
            MAX_TOTAL_TOKENS=50000,
            ENFORCE_PREFLIGHT_BUDGET=True,
            ENABLE_EVIDENCE_GATING=False,
            VERIFIER_MODE="independent_repair",
            VERIFIER_MAX_INVOCATIONS=1,
            VERIFIER_MAX_REPAIRS=1,
        )
        llm = VerifierAndRepairFlowFakeLLM(repair_fixes_bug=False, verifier_verdict="FAIL")
        agent = CodingAgent(cfg, confirm_policy="never", session_mode="build", llm=llm)
        out = agent.run("Fix add() in calc.py", session_id="repair-rollback", stream=False)

        self.assertIn("rolled back", out.lower())
        # Original candidate v1 restored byte-for-byte, and stray file temp_broken.py cleaned up!
        self.assertEqual((self.tempdir / "calc.py").read_text(encoding="utf-8"), "def add(a, b):\n    return a * b\n")
        self.assertFalse((self.tempdir / "temp_broken.py").exists())

        stats = agent.get_runtime_stats()
        vs = stats["verifier_summary"]
        self.assertTrue(vs["repair_attempted"])
        self.assertTrue(vs["rolled_back"])
        self.assertTrue(str(vs["repair_outcome"]).startswith("rolled_back:"))
        self.assertEqual(vs["final_patch_id"], vs["pre_verifier_patch_id"])
        self.assertTrue(vs["risk_recorded"])

    def test_self_reflect_v2_and_early_blind_edit_trigger_and_evidence_dismissal(self) -> None:
        # 1. Self-reflection (V2) inherits Builder history, bills under self_reflect, and repairs on FAIL
        cfg_v2 = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            MAX_TURNS=10,
            MAX_TOTAL_TOKENS=50000,
            ENFORCE_PREFLIGHT_BUDGET=True,
            ENABLE_EVIDENCE_GATING=False,
            VERIFIER_MODE="self_reflect",
            VERIFIER_MAX_INVOCATIONS=1,
            VERIFIER_MAX_REPAIRS=1,
        )
        llm_v2 = VerifierAndRepairFlowFakeLLM(repair_fixes_bug=True, verifier_verdict="FAIL")
        agent_v2 = CodingAgent(cfg_v2, confirm_policy="never", session_mode="build", llm=llm_v2)
        agent_v2.run("Fix add() in calc.py", session_id="self-reflect-v2", stream=False)

        self.assertEqual(llm_v2.reflect_calls, 1)
        self.assertGreater(llm_v2.reflect_observed_messages_lens[0], 1)  # Shared context!
        self.assertEqual((self.tempdir / "calc.py").read_text(encoding="utf-8"), "def add(a, b):\n    return a + b\n")
        by_role_v2 = agent_v2.get_runtime_stats()["token_budget"]["by_role"]
        self.assertIn("self_reflect", by_role_v2)
        self.assertIn("repair", by_role_v2)

        # 2. Early trigger (blind_edit_streak=2) + Verifier PASS with dismissed_failure_ids
        (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        cfg_blind = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            MAX_TURNS=10,
            MAX_TOTAL_TOKENS=50000,
            ENABLE_EVIDENCE_GATING=False,
            VERIFIER_MODE="independent_repair",
            VERIFIER_BLIND_EDIT_STEPS=2,
        )
        llm_blind = VerifierAndRepairFlowFakeLLM(verifier_verdict="PASS", blind_edit_only=True)
        agent_blind = CodingAgent(cfg_blind, confirm_policy="never", session_mode="build", llm=llm_blind)
        agent_blind.run("Fix add() in calc.py", session_id="blind-trigger", stream=False)

        vs_blind = agent_blind.get_runtime_stats()["verifier_summary"]
        self.assertTrue(vs_blind["invoked"])
        self.assertEqual(vs_blind["trigger_reason"], "blind_edit_streak")
        self.assertEqual(vs_blind["verdict"], "PASS")
        self.assertEqual(llm_blind.builder_calls, 2)  # Stopped cleanly on PASS after 2 blind edits!

        # 3. Verifier explicitly dismissing an invalid historical failure evidence
        (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        llm_dismiss = VerifierAndRepairFlowFakeLLM(verifier_verdict="PASS", dismiss_fe1=True)
        cfg_dismiss = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            MAX_TURNS=10,
            MAX_TOTAL_TOKENS=50000,
            ENABLE_EVIDENCE_GATING=False,
            VERIFIER_MODE="independent_repair",
        )
        agent_dismiss = CodingAgent(cfg_dismiss, confirm_policy="never", session_mode="build", llm=llm_dismiss)
        agent_dismiss.run("Fix add() in calc.py", session_id="dismiss-ev", stream=False)
        tracker = agent_dismiss.active_candidate_tracker
        assert tracker is not None
        self.assertFalse(tracker.has_unresolved_failures())
        self.assertEqual(tracker.failure_evidences[0].status, "dismissed_by_verifier")

    def test_exp2_v1_to_v4_configs_enforce_isolation_and_report_computes_four_metrics(self) -> None:
        cfg_dir = Path(__file__).resolve().parents[1] / "eval" / "swebench_configs"
        expected = {
            "exp2_v1_v4_base.json": ("off", 0, 0),
            "exp2_v2_self_reflect.json": ("self_reflect", 1, 1),
            "exp2_v3_verifier_only.json": ("independent_judge_only", 1, 0),
            "exp2_v4_verifier_repair.json": ("independent_repair", 1, 1),
        }
        prompts: set[str] = set()
        for fname, (mode, max_inv, max_rep) in expected.items():
            cfg = AgentConfig.load(config_path=cfg_dir / fname, overrides={"OPENAI_API_KEY": "k"})
            self.assertEqual(cfg.max_total_tokens, 500000, fname)
            self.assertEqual(cfg.max_total_steps, 40, fname)
            self.assertTrue(cfg.enforce_preflight_budget, fname)
            self.assertEqual(cfg.max_output_tokens_per_call, 4096, fname)
            self.assertTrue(cfg.enable_candidate_patch_tracking, fname)
            self.assertEqual(cfg.context_window_tokens, 32000, fname)
            self.assertEqual(cfg.max_turns, 32, fname)
            self.assertEqual(cfg.verifier_mode, mode, fname)
            self.assertEqual(cfg.verifier_max_invocations, max_inv, fname)
            self.assertEqual(cfg.verifier_max_repairs, max_rep, fname)
            profile = get_agent_profile(cfg, cfg.agent_name)
            self.assertEqual(profile.options.get("temperature"), 0.1, fname)
            prompts.add(profile.prompt)
        self.assertEqual(len(prompts), 1)

        # Synthetic offline test of the 4 Experiment 2 metrics in eval/swebench_report.py
        run_dir = self.tempdir / "exp2_mock_run"
        grades_dir = run_dir / "grades"
        grades_dir.mkdir(parents=True)
        variant = "exp2_v4_verifier_repair"

        # 6 instances:
        # t1: pre=FAIL, verdict=FAIL, final=PASS -> TP, converted, newly_resolved
        # t2: pre=FAIL, verdict=FAIL, final=FAIL -> TP, rolled back
        # t3: pre=FAIL, verdict=PASS, final=FAIL -> FN
        # t4: pre=PASS, verdict=FAIL, final=PASS -> FP, rolled back (saved from regression!)
        # t5: pre=PASS, verdict=PASS, final=PASS -> TN
        # t6: pre=PASS, verdict=FAIL, final=FAIL -> FP, regressed
        preds = [{"instance_id": f"t{i}", "model_name_or_path": variant, "model_patch": "diff"} for i in range(1, 7)]
        pre_preds = [{"instance_id": f"t{i}", "model_name_or_path": f"{variant}__pre_verifier", "model_patch": "diff"} for i in range(1, 7)]
        metas = [
            {"instance_id": "t1", "steps": 12, "total_tokens": 100000, "estimated_cost_usd": 0.05, "verifier_summary": {"invoked": True, "trigger_reason": "normal_submit", "verdict": "FAIL", "repair_attempted": True, "rolled_back": False}},
            {"instance_id": "t2", "steps": 14, "total_tokens": 110000, "estimated_cost_usd": 0.06, "verifier_summary": {"invoked": True, "trigger_reason": "debug_stagnation", "verdict": "FAIL", "repair_attempted": True, "rolled_back": True}},
            {"instance_id": "t3", "steps": 10, "total_tokens": 80000, "estimated_cost_usd": 0.04, "verifier_summary": {"invoked": True, "trigger_reason": "normal_submit", "verdict": "PASS", "repair_attempted": False, "rolled_back": False}},
            {"instance_id": "t4", "steps": 15, "total_tokens": 120000, "estimated_cost_usd": 0.06, "verifier_summary": {"invoked": True, "trigger_reason": "normal_submit", "verdict": "FAIL", "repair_attempted": True, "rolled_back": True}},
            {"instance_id": "t5", "steps": 9, "total_tokens": 70000, "estimated_cost_usd": 0.03, "verifier_summary": {"invoked": True, "trigger_reason": "normal_submit", "verdict": "PASS", "repair_attempted": False, "rolled_back": False}},
            {"instance_id": "t6", "steps": 16, "total_tokens": 130000, "estimated_cost_usd": 0.07, "verifier_summary": {"invoked": True, "trigger_reason": "budget_reserve", "verdict": "FAIL", "repair_attempted": True, "rolled_back": False}},
        ]
        (run_dir / f"{variant}.predictions.jsonl").write_text("\n".join(json.dumps(r) for r in preds) + "\n", encoding="utf-8")
        (run_dir / f"{variant}.pre_verifier.predictions.jsonl").write_text("\n".join(json.dumps(r) for r in pre_preds) + "\n", encoding="utf-8")
        (run_dir / f"{variant}.meta.jsonl").write_text("\n".join(json.dumps(r) for r in metas) + "\n", encoding="utf-8")
        (grades_dir / f"{variant}__pre_verifier.eval.json").write_text(
            json.dumps({"resolved_ids": ["t4", "t5", "t6"], "unresolved_ids": ["t1", "t2", "t3"], "completed_ids": ["t1", "t2", "t3", "t4", "t5", "t6"]}),
            encoding="utf-8",
        )
        (grades_dir / f"{variant}.eval.json").write_text(
            json.dumps({"resolved_ids": ["t1", "t4", "t5"], "unresolved_ids": ["t2", "t3", "t6"], "completed_ids": ["t1", "t2", "t3", "t4", "t5", "t6"]}),
            encoding="utf-8",
        )

        # discover_variants ignores *.pre_verifier.predictions.jsonl
        self.assertEqual(discover_variants(run_dir), [variant])

        summary = build_variant_summary(run_dir, variant)
        vm = summary["verifier_metrics"]
        self.assertIsNotNone(vm)
        self.assertTrue(vm["pre_graded"])
        self.assertEqual(vm["invoked"], 6)
        self.assertEqual(vm["tp"], 2)
        self.assertEqual(vm["fn"], 1)
        self.assertEqual(vm["fp"], 2)
        self.assertEqual(vm["tn"], 1)
        self.assertEqual(vm["converted"], 1)
        self.assertEqual(vm["newly_resolved"], 1)
        self.assertEqual(vm["regressed"], 1)
        self.assertEqual(vm["rolled_back"], 2)
        self.assertAlmostEqual(vm["error_detection_rate_pct"], 2 / 3 * 100.0, places=3)
        self.assertAlmostEqual(vm["false_rejection_rate_pct"], 2 / 3 * 100.0, places=3)
        self.assertAlmostEqual(vm["repair_conversion_rate_pct"], 50.0, places=3)
        self.assertEqual(vm["net_gain"], 0)

        md = render_markdown([summary], title="Exp2 Mock Report")
        self.assertIn("Verifier 独立验证与反馈修复指标", md)
        self.assertIn("66.7% (2/3)", md)
        self.assertIn("50.0% (1/2)", md)
        self.assertIn("+0 (+1 / -1)", md)

    def test_repair_max_steps_overrides_profile_max_steps_and_verifier_allows_shell_checks(self) -> None:
        # Regression test for real bugs caught in Exp2 smoke6:
        # 1. repair_processor must honor repair_max_steps even when agent_profile.max_steps == 32
        # 2. independent Verifier bash must NOT fail with "plan mode" on python >= / redirection scripts
        class EndlessRepairAndShellVerifierLLM:
            def __init__(self) -> None:
                self.builder_calls = 0
                self.verifier_calls = 0
                self.repair_calls = 0
                self.verifier_bash_outputs: list[str] = []

            def complete(self, system_parts, messages, tools, agent_profile, stream=False, on_text_delta=None, tool_choice="auto"):
                if agent_profile.name == "verifier":
                    self.verifier_calls += 1
                    for m in messages:
                        if m.get("role") == "tool":
                            self.verifier_bash_outputs.append(str(m.get("content", "")))
                    if self.verifier_calls == 1:
                        return {
                            "mode": "tool",
                            "tool_call_id": "v_probe",
                            "tool_name": "bash",
                            "tool_arguments": {"command": 'python -c "x = 2; assert x >= 2; print(x)"'},
                            "message": "Running comparison probe with >=",
                            "usage": _usage(80, 20),
                        }
                    return {
                        "mode": "final",
                        "message": json.dumps(
                            {
                                "verdict": "FAIL",
                                "failure_type": "missing_edge_case",
                                "evidence": "add(2, 3) != 5",
                                "failed_test": 'python -c "import calc; assert calc.add(2, 3) == 5"',
                                "suggestion": "Fix add()",
                            }
                        ),
                        "usage": _usage(80, 20),
                    }
                is_repair = any(
                    m.get("role") == "user" and "# Targeted Feedback Repair" in str(m.get("content", ""))
                    for m in messages
                )
                if is_repair:
                    self.repair_calls += 1
                    if tool_choice == "none":
                        return {"mode": "final", "message": "Repair budget reached.", "usage": _usage(60, 20)}
                    return {
                        "mode": "tool",
                        "tool_call_id": f"rep_read_{self.repair_calls}",
                        "tool_name": "read_file",
                        "tool_arguments": {"path": "calc.py"},
                        "message": "Reading calc.py during repair.",
                        "usage": _usage(60, 20),
                    }
                self.builder_calls += 1
                if self.builder_calls == 1:
                    return {
                        "mode": "tool",
                        "tool_call_id": "b_edit",
                        "tool_name": "edit",
                        "tool_arguments": {"path": "calc.py", "old_text": "return a - b", "new_text": "return a * b"},
                        "message": "Editing calc.py",
                        "usage": _usage(80, 20),
                    }
                return {"mode": "final", "message": "Done.", "usage": _usage(60, 20)}

        cfg = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            MAX_TURNS=32,
            MAX_TOTAL_TOKENS=100000,
            ENABLE_EVIDENCE_GATING=False,
            VERIFIER_MODE="independent_repair",
            VERIFIER_MAX_STEPS=4,
            REPAIR_MAX_STEPS=2,
            project_agents={"build": {"max_steps": 32}},
        )
        llm = EndlessRepairAndShellVerifierLLM()
        agent = CodingAgent(cfg, confirm_policy="never", session_mode="build", llm=llm)
        agent.run("Fix calc.py", session_id="cap-check", stream=False)

        # Bug Fix #1: >= inside python -c was NOT blocked by plan mode!
        self.assertTrue(llm.verifier_bash_outputs)
        self.assertNotIn("plan mode", llm.verifier_bash_outputs[0].lower())
        self.assertIn("2", llm.verifier_bash_outputs[0])
        # Bug Fix #2: repair stopped at repair_max_steps=2 (NOT agent_profile.max_steps=32!)
        self.assertEqual(llm.repair_calls, 2)

        # Pseudocode ellipsis guard: failed_test containing "..." must NOT be treated as runnable shell command
        from app.domain.runtime.verifier import _looks_like_runnable_command

        self.assertFalse(_looks_like_runnable_command('python -c "... class Abs: ... assert True"'))
        self.assertTrue(_looks_like_runnable_command('python -c "import calc; assert calc.add(1, 2) == 3"'))

    def test_pipe_stripping_and_failure_marker_detection(self) -> None:
        # Output pipes stripped cleanly, including quoted pipe inside grep regex
        base, filt = strip_trailing_output_pipe('./tests/runtests.py --parallel 1 migrations.test_writer 2>&1 | grep -E "^(FAIL|ERROR):"')
        self.assertEqual(base, "./tests/runtests.py --parallel 1 migrations.test_writer")
        self.assertEqual(filt, "grep")
        self.assertTrue(is_grep_piped_command('./tests/runtests.py foo | grep -E "^(FAIL|ERROR):"'))

        base2, filt2 = strip_trailing_output_pipe("pytest tests/test_a.py 2>&1 | tail -n 20")
        self.assertEqual(base2, "pytest tests/test_a.py")
        self.assertEqual(filt2, "tail")
        self.assertFalse(is_grep_piped_command("pytest tests/test_a.py 2>&1 | tail -n 20"))

        # Chained trailing output pipes stripped cleanly
        base3, filt3 = strip_trailing_output_pipe('./tests/runtests.py foo 2>&1 | grep -E "^(FAIL|ERROR):" | head -n 30')
        self.assertEqual(base3, "./tests/runtests.py foo")
        self.assertEqual(filt3, "grep|head")

        # Quoted '|' inside python -c, '||', and chained '&' after pipe are preserved
        self.assertEqual(strip_trailing_output_pipe('python -c "x = 1 | 2; assert x == 3"'), ('python -c "x = 1 | 2; assert x == 3"', None))
        self.assertEqual(strip_trailing_output_pipe("pytest a.py || echo failed"), ("pytest a.py || echo failed", None))
        self.assertEqual(strip_trailing_output_pipe("pytest a.py | head -20 && echo done"), ("pytest a.py | head -20 && echo done", None))
        self.assertEqual(strip_trailing_output_pipe('cmd | python -c "import sys; print(1)"'), ('cmd | python -c "import sys; print(1)"', None))

        # django-12325: expected failures=1 with OK must PASS
        self.assertTrue(
            detect_verification_passed(
                tool_ok=True,
                returncode=0,
                output="Ran 296 tests in 0.565s\n\nOK (skipped=4, expected failures=1)\n",
            )
        )
        # Real failure counts must still FAIL
        self.assertFalse(
            detect_verification_passed(
                tool_ok=True,
                returncode=0,
                output="Ran 10 tests in 0.1s\n\nFAILED (failures=1)\n",
            )
        )
        self.assertFalse(
            detect_verification_passed(
                tool_ok=True,
                returncode=0,
                output="Ran 10 tests in 0.1s\nerrors=1\n",
            )
        )
        # django-11815 v1 step 9: grep returned rc=0 because it matched FAIL: lines!
        self.assertFalse(
            detect_verification_passed(
                tool_ok=True,
                returncode=0,
                output="FAIL: test_serialize_class_based_validators (migrations.test_writer.WriterTests)\nFAIL: test_serialize_enums\n",
            )
        )

        # extract_failure_summary must preserve File "...", ImproperlyConfigured, and OK (expected failures=1)
        from app.domain.runtime.candidate_state import extract_failure_summary
        from app.domain.runtime.verifier import _extract_observed_passing_suites
        from app.domain.session import SessionStore
        from app.message_v2 import AssistantMessage, ToolPart, ToolStateCompleted

        tb = (
            "Traceback (most recent call last):\n"
            '  File "/testbed/django/forms/widgets.py", line 10, in <module>\n'
            "    x = 1\n"
            "django.core.exceptions.ImproperlyConfigured: Requested setting USE_I18N, but settings are not configured.\n"
        )
        summary = extract_failure_summary(tb)
        self.assertIn('File "/testbed/django/forms/widgets.py"', summary)
        self.assertIn("ImproperlyConfigured", summary)

        # _extract_observed_passing_suites ignores PIPESTATUS/echo masking and grep pipes
        s_store = SessionStore(self.tempdir / ".obs_sess", self.tempdir)
        rec = s_store.load_record("v-obs")
        rec.messages.append(
            AssistantMessage(
                parent_id="root",
                agent_name="verifier",
                model_name="mock",
                parts=[
                    ToolPart(
                        call_id="c1",
                        tool="bash",
                        state=ToolStateCompleted(
                            input={"command": './tests/runtests.py foo 2>&1 | tail -5; echo "RC=${PIPESTATUS[0]}"'},
                            output="OK",
                            title="bash",
                            metadata={"returncode": 0},
                        ),
                    ),
                    ToolPart(
                        call_id="c2",
                        tool="bash",
                        state=ToolStateCompleted(
                            input={"command": './tests/runtests.py bar 2>&1 | grep -E "^(FAIL|ERROR):"'},
                            output="",
                            title="bash",
                            metadata={"returncode": 0},
                        ),
                    ),
                    ToolPart(
                        call_id="c3",
                        tool="bash",
                        state=ToolStateCompleted(
                            input={"command": "./tests/runtests.py --parallel 1 model_inheritance 2>&1 | tail -5"},
                            output="Ran 10 tests\n\nOK\n",
                            title="bash",
                            metadata={"returncode": 0},
                        ),
                    ),
                ],
            )
        )
        s_store.save_record("v-obs", rec)
        obs = _extract_observed_passing_suites(s_store, "v-obs", limit=3)
        self.assertEqual(obs, ["./tests/runtests.py --parallel 1 model_inheritance"])

    def test_verifier_and_repair_prompts_include_spec_change_root_cause_and_regression_suites(self) -> None:
        from app.domain.runtime.verifier import build_repair_feedback_prompt, build_verifier_prompt

        tracker = CandidatePatchTracker(self.tempdir, self.tempdir / ".sessions", "prompt-hardening")
        tracker.capture_baseline_before_edit("calc.py")
        (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        v1 = tracker.record_candidate_version(step=1, tool_name="edit", touched_paths=["calc.py"])

        v_prompt = build_verifier_prompt(
            original_request="Change add() behavior to return sum.",
            candidate=v1,
            unresolved_failures=[],
            trigger_reason="normal_submit",
        )
        self.assertIn("Spec-Change vs. Regression", v_prompt)
        self.assertIn("intentionally superseded by the new specification", v_prompt)
        self.assertIn("Root-Cause vs. Caller Workaround", v_prompt)
        self.assertIn("underlying callee/core class", v_prompt)
        self.assertIn("must remain preserved under the new specification", v_prompt)

        verdict_with_suites = VerifierVerdict(
            verdict="FAIL",
            failure_type="incomplete_fix",
            evidence="Bug still reproduces.",
            failed_test='python -c "assert False"',
            suggestion="Fix root cause.",
            observed_passing_suites=[
                "./tests/runtests.py --parallel 1 model_inheritance model_inheritance_regress",
            ],
            candidate_version=v1.version,
            candidate_patch_id=v1.patch_id,
        )
        rep_with = build_repair_feedback_prompt(
            verdict=verdict_with_suites,
            unresolved_failures=[],
            repair_max_steps=6,
        )
        self.assertIn("## Previously Passing Regression Suites (MUST re-run after your fix)", rep_with)
        self.assertIn("./tests/runtests.py --parallel 1 model_inheritance model_inheritance_regress", rep_with)

        verdict_no_suites = VerifierVerdict(
            verdict="FAIL",
            failure_type="incomplete_fix",
            evidence="Bug still reproduces.",
            failed_test='python -c "assert False"',
            suggestion="Fix root cause.",
            observed_passing_suites=[],
            candidate_version=v1.version,
            candidate_patch_id=v1.patch_id,
        )
        rep_without = build_repair_feedback_prompt(
            verdict=verdict_no_suites,
            unresolved_failures=[],
            repair_max_steps=6,
        )
        self.assertNotIn("## Previously Passing Regression Suites", rep_without)

    def test_classify_env_failure_guards_changed_files(self) -> None:
        # Unrelated missing test module (django-12193 pattern) -> env_or_invalid_command
        is_env, reason = classify_env_or_invalid_failure(
            command="./tests/runtests.py --parallel 1 postgres_tests.test_forms",
            output=(
                "ERROR: test_forms (unittest.loader._FailedTest)\n"
                "ImportError: Failed to import test module: test_forms\n"
                "ModuleNotFoundError: No module named 'postgres_tests.test_forms'\n"
            ),
            returncode=1,
            kind="test_suite",
            changed_files=["django/forms/widgets.py"],
            is_core_repro=False,
        )
        self.assertTrue(is_env)
        self.assertEqual(reason, "invalid_test_target:postgres_tests.test_forms")

        # Hard guard: ModuleNotFoundError touching changed_files must NEVER be ignored
        is_env_bad, _ = classify_env_or_invalid_failure(
            command="pytest",
            output="ModuleNotFoundError: No module named 'django.forms.widgets'\n",
            returncode=1,
            kind="test_suite",
            changed_files=["django/forms/widgets.py"],
            is_core_repro=False,
        )
        self.assertFalse(is_env_bad)

        # Hard guard: Traceback frame inside changed_files must NEVER be ignored even with missing dep text
        is_env_tb, _ = classify_env_or_invalid_failure(
            command='python -c "import widgets"',
            output=(
                "Traceback (most recent call last):\n"
                '  File "/testbed/django/forms/widgets.py", line 42, in <module>\n'
                "    import nonexistent_dep\n"
                "ModuleNotFoundError: No module named 'nonexistent_dep'\n"
            ),
            returncode=1,
            kind="script_probe",
            changed_files=["django/forms/widgets.py"],
            is_core_repro=False,
        )
        self.assertFalse(is_env_tb)

    def test_three_state_rollback_gate_edge_cases_and_structured_log(self) -> None:
        cfg = AgentConfig(
            OPENAI_API_KEY="test-key",
            WORKSPACE_DIR=self.tempdir,
            ENABLE_EVIDENCE_GATING=False,
        )
        tools = ToolRegistry(cfg, confirm_policy="never", session_mode="build")
        try:
            # 1. ACCEPT when core repro passes + unrelated _FailedTest occurred (django-12193 pattern)
            tracker = CandidatePatchTracker(self.tempdir, self.tempdir / ".sessions", "gate-12193")
            tracker.capture_baseline_before_edit("calc.py")
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
            v1 = tracker.record_candidate_version(step=1, tool_name="edit", touched_paths=["calc.py"])
            _, fe1 = tracker.record_verification_execution(
                step=2, tool="bash", command='python -c "import calc; assert calc.add(2, 3) == 5"', tool_ok=False, returncode=1, output="AssertionError"
            )
            assert fe1 is not None
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            tracker.record_candidate_version(step=3, tool_name="edit", touched_paths=["calc.py"])
            tracker.record_verification_execution(
                step=4,
                tool="bash",
                command="python -m unittest nonexistent_pkg.test_missing 2>&1 | tail -20",
                tool_ok=False,
                returncode=1,
                output=(
                    "ERROR: test_missing (unittest.loader._FailedTest)\n"
                    "ModuleNotFoundError: No module named 'nonexistent_pkg.test_missing'\n"
                ),
            )
            verdict = VerifierVerdict(
                verdict="FAIL",
                failure_type="spec_mismatch",
                evidence="add(2,3)==6",
                failed_test='python -c "import calc; assert calc.add(2, 3) == 5"',
                candidate_version=v1.version,
                candidate_patch_id=v1.patch_id,
            )
            decision, reason, details = evaluate_repair_improvement(
                pre_version=v1,
                pre_unresolved_ids={fe1.evidence_id},
                verdict=verdict,
                tracker=tracker,
                tools=tools,
                session_id="gate-12193",
                step=10,
            )
            self.assertEqual(decision, "ACCEPT")
            self.assertEqual(reason, "verification_improved")
            self.assertEqual(details["decision"], "ACCEPT")
            self.assertEqual(details["pre_version"], 1)
            self.assertEqual(details["post_version"], 2)
            self.assertIn("classified_results", details)
            self.assertIn("key_evidence", details)
            self.assertTrue(any(r["category"] == "env_or_invalid_command" for r in details["classified_results"]))

            # 2. REJECT when Verifier's observed_passing_suites fails on repair (django-12273 pattern)
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            (self.tempdir / "extra_reg.py").write_text("import calc\nassert calc.add(2, 3) == 5\n", encoding="utf-8")
            verdict_with_suite = VerifierVerdict(
                verdict="FAIL",
                failure_type="regression",
                evidence="add failed",
                failed_test='python -c "import calc; assert calc.add(2, 3) == 5"',
                observed_passing_suites=['python -c "import calc; assert calc.add(10, 0) == 999  # pytest-like"'],
                candidate_version=v1.version,
                candidate_patch_id=v1.patch_id,
            )
            # Re-open fresh tracker with v2 passing core repro, failing Verifier's observed passing suite
            tracker2 = CandidatePatchTracker(self.tempdir, self.tempdir / ".sessions", "gate-12273")
            tracker2.capture_baseline_before_edit("calc.py")
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
            v1_2 = tracker2.record_candidate_version(step=1, tool_name="edit", touched_paths=["calc.py"])
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            tracker2.record_candidate_version(step=2, tool_name="edit", touched_paths=["calc.py"])
            dec2, reason2, det2 = evaluate_repair_improvement(
                pre_version=v1_2,
                pre_unresolved_ids=set(),
                verdict=verdict_with_suite,
                tracker=tracker2,
                tools=tools,
                session_id="gate-12273",
                step=10,
            )
            self.assertEqual(dec2, "REJECT")
            self.assertEqual(reason2, "regression_suite_failed")
            self.assertTrue(any(r["label"] == "regression_suite:verifier" and not r["passed"] for r in det2["classified_results"]))

            # 3. ACCEPT after stripping `| grep -E "^(FAIL|ERROR):"` on a passing test command (django-11815 pipe fix)
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            tracker3 = CandidatePatchTracker(self.tempdir, self.tempdir / ".sessions", "gate-11815-pipe")
            tracker3.capture_baseline_before_edit("calc.py")
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
            v1_3 = tracker3.record_candidate_version(step=1, tool_name="edit", touched_paths=["calc.py"])
            _, fe_grep = tracker3.record_verification_execution(
                step=2,
                tool="bash",
                command='python -c "import calc; assert calc.add(2, 3) == 5" 2>&1 | grep -E "^(FAIL|ERROR):"',
                tool_ok=False,
                returncode=1,
                output="",
            )
            assert fe_grep is not None
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            tracker3.record_candidate_version(step=3, tool_name="edit", touched_paths=["calc.py"])
            # Also record a grep-piped rc=1 "failure" on v2 (must be superseded by stripped raw runner!)
            tracker3.record_verification_execution(
                step=4,
                tool="bash",
                command='python -c "import calc; assert calc.add(2, 3) == 5" 2>&1 | grep -E "^(FAIL|ERROR):"',
                tool_ok=False,
                returncode=1,
                output="",
            )
            verdict3 = VerifierVerdict(
                verdict="FAIL",
                failure_type="spec_mismatch",
                evidence="add failed",
                failed_test='python -c "import calc; assert calc.add(2, 3) == 5" 2>&1 | grep -E "^(FAIL|ERROR):"',
                candidate_version=v1_3.version,
                candidate_patch_id=v1_3.patch_id,
            )
            dec3, reason3, det3 = evaluate_repair_improvement(
                pre_version=v1_3,
                pre_unresolved_ids={fe_grep.evidence_id},
                verdict=verdict3,
                tracker=tracker3,
                tools=tools,
                session_id="gate-11815-pipe",
                step=10,
            )
            self.assertEqual(dec3, "ACCEPT")
            self.assertEqual(reason3, "verification_improved")
            self.assertEqual(fe_grep.status, "reverified_passed")
            self.assertTrue(any(r["stripped_pipe"] == "grep" and r["passed"] for r in det3["classified_results"]))

            # 4. UNCERTAIN when core repro hits syntax error or zero positive checks exist
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            tracker4 = CandidatePatchTracker(self.tempdir, self.tempdir / ".sessions", "gate-uncertain")
            tracker4.capture_baseline_before_edit("calc.py")
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
            v1_4 = tracker4.record_candidate_version(step=1, tool_name="edit", touched_paths=["calc.py"])
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            tracker4.record_candidate_version(step=2, tool_name="edit", touched_paths=["calc.py"])
            verdict_syntax = VerifierVerdict(
                verdict="FAIL",
                failure_type="runtime_crash",
                evidence="SyntaxError",
                failed_test='python -c "def broken(:"',
                candidate_version=v1_4.version,
                candidate_patch_id=v1_4.patch_id,
            )
            dec4, reason4, _ = evaluate_repair_improvement(
                pre_version=v1_4,
                pre_unresolved_ids=set(),
                verdict=verdict_syntax,
                tracker=tracker4,
                tools=tools,
                session_id="gate-uncertain",
                step=10,
            )
            self.assertEqual(dec4, "UNCERTAIN")
            self.assertEqual(reason4, "core_defect_repro_env_or_invalid")

            # Zero runnable checks and zero tests run on repair -> UNCERTAIN
            verdict_empty = VerifierVerdict(
                verdict="FAIL",
                failure_type="spec_mismatch",
                evidence="manual review",
                failed_test="",
                candidate_version=v1_4.version,
                candidate_patch_id=v1_4.patch_id,
            )
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            tracker5 = CandidatePatchTracker(self.tempdir, self.tempdir / ".sessions", "gate-zero")
            tracker5.capture_baseline_before_edit("calc.py")
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
            v1_5 = tracker5.record_candidate_version(step=1, tool_name="edit", touched_paths=["calc.py"])
            (self.tempdir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            tracker5.record_candidate_version(step=2, tool_name="edit", touched_paths=["calc.py"])
            dec5, reason5, _ = evaluate_repair_improvement(
                pre_version=v1_5,
                pre_unresolved_ids=set(),
                verdict=verdict_empty,
                tracker=tracker5,
                tools=tools,
                session_id="gate-zero",
                step=10,
            )
            self.assertEqual(dec5, "UNCERTAIN")
            self.assertEqual(reason5, "no_passing_verification_on_repair")
        finally:
            tools.close()


if __name__ == "__main__":
    unittest.main()

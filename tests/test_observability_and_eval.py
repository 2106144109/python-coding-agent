from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from app.agents import get_agent_profile
from app.config import AgentConfig
from app.domain.observability import JsonlTraceExporter, TraceHook, TraceSpan
from app.domain.runtime.processor import SessionProcessor
from app.domain.session import SessionStore
from app.domain.tool import ToolRegistry
from eval.analyzer import EvalTaskResult, classify_failure, render_ablation_markdown, summarize_variant
from eval.runner import run_benchmark
from eval.tasks import load_tasks


class _BrokenExporter:
    def export(self, span: TraceSpan) -> None:
        raise RuntimeError("remote telemetry server unreachable")


class _TwoTurnLLM:
    def __init__(self) -> None:
        self.calls = 0

    def complete(self, system_parts, messages, tools, agent_profile, **kwargs):
        self.calls += 1
        usage = {
            "input_tokens": 120,
            "output_tokens": 30,
            "total_tokens": 150,
            "latency_ms": 12,
            "estimated_cost_usd": 0.0005,
            "model_name": "deepseek-chat",
            "retry_attempts": 1 if self.calls == 1 else 0,
            "fallback_from": "gpt-4.1" if self.calls == 1 else None,
        }
        if self.calls == 1:
            return {
                "mode": "tool",
                "tool_call_id": "c_read",
                "tool_name": "read_file",
                "tool_arguments": {"path": "demo.py"},
                "message": "Inspecting demo.py",
                "usage": usage,
            }
        return {"mode": "final", "message": "Inspected demo.py successfully.", "usage": usage}


class ObservabilityTraceHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-trace-tests-"))
        (self.tempdir / "demo.py").write_text("X = 1\n", encoding="utf-8")
        self.config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=self.tempdir)
        self.sessions = SessionStore(self.config.resolved_session_dir, workspace=self.tempdir)
        self.tools = ToolRegistry(self.config, confirm_policy="never", session_mode="build")

    def tearDown(self) -> None:
        self.tools.close()
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_trace_hook_emits_jsonl_spans_aggregates_metrics_and_isolates_exporter_errors(self) -> None:
        trace_dir = self.tempdir / "traces"
        exporter = JsonlTraceExporter(trace_dir)
        hook = TraceHook(exporters=[exporter, _BrokenExporter()], enable_langfuse=False)

        processor = SessionProcessor(
            self.config,
            _TwoTurnLLM(),  # type: ignore[arg-type]
            self.tools,
            self.sessions,
            get_agent_profile(self.config, "build"),
            hooks=[hook],
        )
        result = processor.run("Inspect demo.py", session_id="traced-run", previous_mode="build", active_mode="build", stream=False)

        self.assertEqual(result, "Inspected demo.py successfully.")
        self.assertEqual(hook.metrics["llm_calls"], 2)
        self.assertEqual(hook.metrics["tool_calls"], 1)
        self.assertEqual(hook.metrics["failed_tool_calls"], 0)
        self.assertEqual(hook.metrics["total_tokens"], 300)
        self.assertEqual(hook.metrics["retry_attempts"], 1)
        self.assertEqual(hook.metrics["fallbacks"], 1)
        self.assertEqual(hook.metrics["status"], "completed")

        jsonl_path = exporter.path_for("traced-run")
        self.assertTrue(jsonl_path.exists())
        spans = [TraceSpan.model_validate(json.loads(line)) for line in jsonl_path.read_text(encoding="utf-8").splitlines()]
        kinds = [s.kind for s in spans]
        self.assertEqual(kinds, ["llm_call", "tool_call", "llm_call", "run"])
        self.assertEqual(len({s.trace_id for s in spans}), 1)


class EvalHarnessAndAnalyzerTests(unittest.TestCase):
    def test_failure_taxonomy_classifier(self) -> None:
        self.assertEqual(classify_failure(passed=True, patch_chars=10, final_status="completed"), "none")
        self.assertEqual(classify_failure(passed=False, patch_chars=0, final_status="completed"), "empty_patch")
        self.assertEqual(classify_failure(passed=False, patch_chars=40, final_status="completed"), "test_failed")
        self.assertEqual(classify_failure(passed=False, patch_chars=0, final_status="max_turns"), "max_turns_exhausted")
        self.assertEqual(
            classify_failure(passed=False, patch_chars=0, final_status="blocked", error_detail="doom_loop triggered"),
            "doom_loop_blocked",
        )
        self.assertEqual(
            classify_failure(passed=False, patch_chars=10, final_status="validation_required"),
            "validation_blocked",
        )
        self.assertEqual(classify_failure(passed=False, patch_chars=0, final_status="error"), "runtime_error")

    def test_concurrent_mock_benchmark_runs_hidden_tests_and_generates_ablation_report(self) -> None:
        out_dir = Path(tempfile.mkdtemp(prefix="agent-eval-out-"))
        try:
            tasks = load_tasks()
            self.assertGreaterEqual(len(tasks), 6)

            results = run_benchmark(
                variants=["baseline", "v2_full_harness"],
                tasks=tasks,
                mode="mock",
                output_dir=out_dir,
                max_workers=3,
            )

            base_metrics = summarize_variant("baseline", results["baseline"])
            v2_metrics = summarize_variant("v2_full_harness", results["v2_full_harness"])

            self.assertEqual(v2_metrics.passed, len(tasks))
            self.assertEqual(v2_metrics.pass_at_1_pct, 100.0)
            self.assertLess(base_metrics.passed, v2_metrics.passed)
            self.assertIn("empty_patch", base_metrics.failure_breakdown)

            report_path = out_dir / "ablation_report.md"
            self.assertTrue(report_path.exists())
            report_text = report_path.read_text(encoding="utf-8")
            self.assertIn("## 1. Variant Comparison", report_text)
            self.assertIn("## 2. Failure Taxonomy Breakdown", report_text)
            self.assertIn("`v2_full_harness`", report_text)
            self.assertTrue((out_dir / "results.jsonl").exists())
            # Every task emitted a JSONL trace file
            for item in results["v2_full_harness"]:
                self.assertTrue(Path(item.trace_path).exists())
        finally:
            shutil.rmtree(out_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

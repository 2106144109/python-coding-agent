from __future__ import annotations

import argparse
import difflib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agent import CodingAgent
from app.config import AgentConfig
from app.domain.observability import TraceHook
from eval.analyzer import EvalTaskResult, classify_failure, render_ablation_markdown
from eval.tasks import EvalTask, load_tasks


def _seed_repo(workspace: Path, files: dict[str, str]) -> None:
    for rel_path, content in files.items():
        target = workspace / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")


def _compute_repo_diff_chars(workspace: Path, original_files: dict[str, str]) -> int:
    total_chars = 0
    for rel_path, before in original_files.items():
        target = workspace / rel_path
        after = target.read_text(encoding="utf-8") if target.exists() else ""
        if after != before:
            diff = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True), fromfile=rel_path, tofile=rel_path))
            total_chars += len(diff)
    return total_chars


def _grade_with_hidden_tests(workspace: Path, task: EvalTask, timeout_seconds: int = 30) -> tuple[bool, str]:
    _seed_repo(workspace, task.hidden_tests)
    completed = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v"],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_seconds,
    )
    output = "\n".join(part for part in (completed.stdout.strip(), completed.stderr.strip()) if part)
    return completed.returncode == 0, output


class _MockAblationLLM:
    """Deterministic offline LLM driving CodingAgent through real tools for CI harness checks."""

    def __init__(self, task: EvalTask, variant: str) -> None:
        self.task = task
        self.variant = variant

    def complete(self, system_parts, messages, tools, agent_profile, **kwargs):
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        tool_payloads = []
        for m in tool_msgs:
            try:
                tool_payloads.append(json.loads(str(m.get("content", "{}"))))
            except json.JSONDecodeError:
                continue

        usage = {
            "input_tokens": 220 if self.variant == "v2_full_harness" else 340,
            "output_tokens": 60,
            "total_tokens": 280 if self.variant == "v2_full_harness" else 400,
            "latency_ms": 5,
            "estimated_cost_usd": 0.00018 if self.variant == "v2_full_harness" else 0.00028,
            "model_name": "mock-eval-model",
            "provider_family": "openai",
        }

        # Baseline simulates skipping code_search & failing on 1 hard boundary task
        if self.variant == "baseline" and self.task.task_id == "deep_merge_mutation":
            return {"mode": "final", "message": "Unable to locate deep mutation without further analysis.", "usage": usage}

        if len(tool_payloads) == 0:
            if self.variant == "v2_full_harness":
                return {
                    "mode": "tool",
                    "message": "Searching symbols and reading target in parallel.",
                    "tool_calls": [
                        {"tool_call_id": "c_search", "tool_name": "code_search", "tool_arguments": {"query": self.task.title}},
                        {"tool_call_id": "c_read", "tool_name": "read_file", "tool_arguments": {"path": self.task.target_file}},
                    ],
                    "usage": usage,
                }
            return {
                "mode": "tool",
                "tool_call_id": "c_read",
                "tool_name": "read_file",
                "tool_arguments": {"path": self.task.target_file},
                "message": "Reading target file.",
                "usage": usage,
            }

        ev_calls = [p for p in tool_payloads if p.get("tool") == "update_evidence" and p.get("ok")]
        if len(ev_calls) == 0:
            return {
                "mode": "tool",
                "tool_call_id": "c_ev1",
                "tool_name": "update_evidence",
                "tool_arguments": {
                    "phase": "propose_patch",
                    "candidate_files": [self.task.target_file],
                    "candidate_symbols": [self.task.task_id],
                    "root_cause": self.task.title,
                    "confidence": 0.95,
                    "verification_plan": ["Inspect patched file"],
                    "patch_plan": f"Fix {self.task.target_file}",
                },
                "message": "Recording localization evidence.",
                "usage": usage,
            }

        previews = [p for p in tool_payloads if p.get("tool") == "preview_patch" and p.get("ok")]
        if not previews:
            return {
                "mode": "tool",
                "tool_call_id": "c_prev",
                "tool_name": "preview_patch",
                "tool_arguments": {
                    "path": self.task.target_file,
                    "old_text": self.task.reference_old,
                    "new_text": self.task.reference_new,
                },
                "message": "Previewing patch.",
                "usage": usage,
            }

        if len(ev_calls) == 1:
            return {
                "mode": "tool",
                "tool_call_id": "c_ev2",
                "tool_name": "update_evidence",
                "tool_arguments": {"phase": "apply_patch"},
                "message": "Advancing to apply_patch.",
                "usage": usage,
            }

        applied = [p for p in tool_payloads if p.get("tool") == "apply_patch" and p.get("ok")]
        if not applied:
            patch_id = previews[0]["metadata"]["patch_id"]
            return {
                "mode": "tool",
                "tool_call_id": "c_apply",
                "tool_name": "apply_patch",
                "tool_arguments": {"patch_id": patch_id},
                "message": "Applying patch.",
                "usage": usage,
            }

        if len(ev_calls) == 2:
            return {
                "mode": "tool",
                "tool_call_id": "c_ev3",
                "tool_name": "update_evidence",
                "tool_arguments": {"phase": "done", "validation_summary": "Verified updated code."},
                "message": "Marking validation complete.",
                "usage": usage,
            }

        return {"mode": "final", "message": f"Fixed {self.task.task_id}.", "usage": usage}


def run_single_task(
    task: EvalTask,
    variant: str,
    *,
    mode: str = "mock",
    output_dir: Path,
    max_turns: int = 20,
    storage_backend: str = "sqlite",
) -> EvalTaskResult:
    workspace = Path(tempfile.mkdtemp(prefix=f"eval-{variant}-{task.task_id}-"))
    started = time.perf_counter()
    trace_dir = output_dir / "traces" / variant
    trace_hook = TraceHook(trace_dir=trace_dir, enable_langfuse=False)
    session_id = f"eval_{variant}_{task.task_id}"
    error_detail = ""

    try:
        _seed_repo(workspace, task.files)
        config = AgentConfig(
            OPENAI_API_KEY="eval-mock-key" if mode == "mock" else AgentConfig.load().openai_api_key,
            MODEL_NAME="mock-eval-model" if mode == "mock" else AgentConfig.load().model_name,
            OPENAI_BASE_URL=None if mode == "mock" else AgentConfig.load().openai_base_url,
            WORKSPACE_DIR=workspace,
            SESSION_DIR=workspace / ".agent_sessions",
            STORAGE_BACKEND=storage_backend,
            MAX_TURNS=max_turns,
            STREAM_OUTPUT=False,
            CONFIRM_POLICY="never",
        )

        if mode == "mock":
            mock_llm = _MockAblationLLM(task, variant)
            agent = CodingAgent(
                config,
                confirm_policy="never",
                session_mode="build",
                hooks=[trace_hook],
                llm=mock_llm,  # type: ignore[arg-type]
            )
            try:
                agent.run(task.problem_statement, session_id=session_id, stream=False)
            finally:
                agent.tools.close()
        else:
            agent = CodingAgent(config, confirm_policy="never", session_mode="build", hooks=[trace_hook])
            try:
                agent.run(task.problem_statement, session_id=session_id, stream=False)
            finally:
                agent.tools.close()

        patch_chars = _compute_repo_diff_chars(workspace, task.files)
        passed, grade_output = _grade_with_hidden_tests(workspace, task)
        if not passed:
            error_detail = grade_output[-400:]
        final_status = str(trace_hook.metrics.get("status", "completed"))
    except Exception as exc:
        patch_chars = 0
        passed = False
        final_status = "error"
        error_detail = f"{type(exc).__name__}: {exc}"
    finally:
        shutil.rmtree(workspace, ignore_errors=True)

    duration_ms = int((time.perf_counter() - started) * 1000)
    category = classify_failure(
        passed=passed,
        patch_chars=patch_chars,
        final_status=final_status,
        error_detail=error_detail,
    )
    return EvalTaskResult(
        task_id=task.task_id,
        variant=variant,
        passed=passed,
        patch_chars=patch_chars,
        steps=int(trace_hook.metrics.get("steps", 0)),
        llm_calls=int(trace_hook.metrics.get("llm_calls", 0)),
        tool_calls=int(trace_hook.metrics.get("tool_calls", 0)),
        failed_tool_calls=int(trace_hook.metrics.get("failed_tool_calls", 0)),
        total_tokens=int(trace_hook.metrics.get("total_tokens", 0)),
        estimated_cost_usd=float(trace_hook.metrics.get("estimated_cost_usd", 0.0)),
        duration_ms=duration_ms,
        final_status=final_status,
        failure_category=category,
        error_detail=error_detail,
        trace_path=str(trace_dir / f"{session_id}.jsonl"),
    )


def run_benchmark(
    *,
    variants: list[str],
    tasks: list[EvalTask],
    mode: str = "mock",
    output_dir: Path,
    max_workers: int = 3,
    max_turns: int = 20,
) -> dict[str, list[EvalTaskResult]]:
    output_dir.mkdir(parents=True, exist_ok=True)
    results_by_variant: dict[str, list[EvalTaskResult]] = {v: [] for v in variants}

    work_items = [(variant, task) for variant in variants for task in tasks]
    workers = max(1, min(max_workers, len(work_items))) if work_items else 1
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            (
                variant,
                pool.submit(
                    run_single_task,
                    task,
                    variant,
                    mode=mode,
                    output_dir=output_dir,
                    max_turns=max_turns,
                ),
            )
            for variant, task in work_items
        ]
        for variant, future in futures:
            results_by_variant[variant].append(future.result())

    # Persist JSONL results and Markdown ablation report
    jsonl_path = output_dir / "results.jsonl"
    with jsonl_path.open("w", encoding="utf-8", newline="\n") as handle:
        for variant in variants:
            for item in results_by_variant[variant]:
                handle.write(item.model_dump_json() + "\n")

    report_md = render_ablation_markdown(results_by_variant)
    (output_dir / "ablation_report.md").write_text(report_md, encoding="utf-8", newline="\n")
    return results_by_variant


def main() -> int:
    parser = argparse.ArgumentParser(description="Run concurrent Coding Agent evaluation and ablation harness.")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock")
    parser.add_argument("--variants", nargs="+", default=["baseline", "v2_full_harness"])
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--max-turns", type=int, default=20)
    parser.add_argument("--out-dir", default=str(ROOT / "eval" / "results"))
    args = parser.parse_args()

    tasks = load_tasks(limit=args.limit)
    out_dir = Path(args.out_dir)
    results = run_benchmark(
        variants=args.variants,
        tasks=tasks,
        mode=args.mode,
        output_dir=out_dir,
        max_workers=args.workers,
        max_turns=args.max_turns,
    )
    print(render_ablation_markdown(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

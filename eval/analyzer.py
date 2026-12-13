from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, Field

FailureCategory = Literal[
    "none",
    "empty_patch",
    "test_failed",
    "doom_loop_blocked",
    "validation_blocked",
    "max_turns_exhausted",
    "runtime_error",
]


class EvalTaskResult(BaseModel):
    task_id: str
    variant: str
    passed: bool
    patch_chars: int = 0
    steps: int = 0
    llm_calls: int = 0
    tool_calls: int = 0
    failed_tool_calls: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    duration_ms: int = 0
    final_status: str = "completed"
    failure_category: FailureCategory = "none"
    error_detail: str = ""
    trace_path: str | None = None


class VariantMetrics(BaseModel):
    variant: str
    total: int = 0
    passed: int = 0
    pass_at_1_pct: float = 0.0
    patch_rate_pct: float = 0.0
    avg_steps: float = 0.0
    avg_tokens: float = 0.0
    tool_error_rate_pct: float = 0.0
    p95_duration_ms: int = 0
    total_cost_usd: float = 0.0
    failure_breakdown: dict[str, int] = Field(default_factory=dict)


def classify_failure(
    *,
    passed: bool,
    patch_chars: int,
    final_status: str,
    error_detail: str = "",
) -> FailureCategory:
    if passed:
        return "none"
    lowered_status = final_status.lower()
    lowered_err = error_detail.lower()
    if "error" in lowered_status or "timeout" in lowered_err or "exception" in lowered_err:
        return "runtime_error"
    if "doom" in lowered_err or (lowered_status == "blocked" and "doom" in lowered_err):
        return "doom_loop_blocked"
    if lowered_status == "validation_required" or "validation" in lowered_err:
        return "validation_blocked"
    if lowered_status == "max_turns":
        return "max_turns_exhausted"
    if patch_chars <= 0:
        return "empty_patch"
    return "test_failed"


def summarize_variant(variant: str, results: list[EvalTaskResult]) -> VariantMetrics:
    total = len(results)
    if total == 0:
        return VariantMetrics(variant=variant)

    passed = sum(1 for r in results if r.passed)
    with_patch = sum(1 for r in results if r.patch_chars > 0)
    total_tool_calls = sum(r.tool_calls for r in results)
    total_failed_tools = sum(r.failed_tool_calls for r in results)
    durations = sorted(r.duration_ms for r in results)
    p95_idx = min(total - 1, max(0, math.ceil(0.95 * total) - 1))

    breakdown: dict[str, int] = {}
    for r in results:
        if not r.passed:
            breakdown[r.failure_category] = breakdown.get(r.failure_category, 0) + 1

    return VariantMetrics(
        variant=variant,
        total=total,
        passed=passed,
        pass_at_1_pct=round(passed / total * 100.0, 2),
        patch_rate_pct=round(with_patch / total * 100.0, 2),
        avg_steps=round(sum(r.steps for r in results) / total, 2),
        avg_tokens=round(sum(r.total_tokens for r in results) / total, 1),
        tool_error_rate_pct=round((total_failed_tools / total_tool_calls * 100.0) if total_tool_calls else 0.0, 2),
        p95_duration_ms=durations[p95_idx],
        total_cost_usd=round(sum(r.estimated_cost_usd for r in results), 6),
        failure_breakdown=dict(sorted(breakdown.items())),
    )


def render_ablation_markdown(results_by_variant: dict[str, list[EvalTaskResult]]) -> str:
    metrics_list = [summarize_variant(name, items) for name, items in results_by_variant.items()]
    lines = [
        "# Coding Agent Evaluation & Ablation Report",
        "",
        "## 1. Variant Comparison",
        "",
        "| Variant | Pass@1 | Patch Rate | Avg Steps | Avg Tokens | Tool Error Rate | P95 Latency (ms) | Est. Cost ($) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for m in metrics_list:
        lines.append(
            f"| `{m.variant}` | **{m.pass_at_1_pct:.1f}%** ({m.passed}/{m.total}) | {m.patch_rate_pct:.1f}% "
            f"| {m.avg_steps:.2f} | {m.avg_tokens:.0f} | {m.tool_error_rate_pct:.1f}% | {m.p95_duration_ms} | ${m.total_cost_usd:.4f} |"
        )

    lines.extend(["", "## 2. Failure Taxonomy Breakdown", ""])
    any_failures = False
    for m in metrics_list:
        if not m.failure_breakdown:
            lines.append(f"- `{m.variant}`: 0 failures")
        else:
            any_failures = True
            parts = ", ".join(f"`{cat}`={cnt}" for cat, cnt in m.failure_breakdown.items())
            lines.append(f"- `{m.variant}`: {parts}")
    if not any_failures:
        lines.append("\nAll evaluated tasks passed across all variants.")
    return "\n".join(lines) + "\n"

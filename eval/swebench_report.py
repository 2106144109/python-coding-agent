"""Join official SWE-bench Docker evaluation JSON with TraceHook telemetry into an ablation Markdown report.

Usage:
  python eval/swebench_report.py \
    --run-dir eval/results/swebench/phase1_n20 \
    --variants v2_full_harness ablation_no_code_rag ablation_bare_baseline
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any


FAILURE_ORDER = (
    "resolved",
    "empty_patch",
    "patch_apply_failed",
    "test_failed",
    "doom_loop_blocked",
    "validation_blocked",
    "token_budget_exhausted",
    "max_turns_exhausted",
    "timeout_or_runtime_error",
)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
        except json.JSONDecodeError:
            continue
    return rows


def _find_eval_json(run_dir: Path, variant: str) -> Path | None:
    eval_dir = run_dir / "grades"
    search_roots = [eval_dir, run_dir] if eval_dir.exists() else [run_dir]
    patterns = [
        f"{variant}.eval.json",
        f"{variant}.*.json",
        f"*{variant}*.json",
    ]
    is_pre = variant.endswith("__pre_verifier")
    for root in search_roots:
        for pat in patterns:
            matches = sorted(
                p
                for p in root.glob(pat)
                if p.is_file()
                and not p.name.endswith(".jsonl")
                and "subset" not in p.name
                and (is_pre or "__pre_verifier" not in p.name)
            )
            for m in matches:
                try:
                    data = json.loads(m.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(data, dict) and (
                    "resolved_ids" in data or "submitted_ids" in data or "unresolved_ids" in data
                ):
                    return m
    return None


def _load_apply_failed_ids(run_dir: Path, variant: str) -> set[str]:
    """Best-effort scan of swebench per-instance run_instance.log / report.json for patch apply failures."""
    failed: set[str] = set()
    logs_root = run_dir / "grades" / "logs"
    if not logs_root.exists():
        return failed
    for report_file in logs_root.rglob("report.json"):
        if variant not in str(report_file):
            continue
        try:
            data = json.loads(report_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            for iid, payload in data.items():
                if isinstance(payload, dict) and payload.get("patch_successfully_applied") is False:
                    failed.add(iid)
    for log_file in logs_root.rglob("run_instance.log"):
        if variant not in str(log_file):
            continue
        try:
            text = log_file.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        if "Apply patch failed" in text or "Patch Apply Failed" in text:
            failed.add(log_file.parent.name)
    return failed


def classify_swebench_instance(
    *,
    instance_id: str,
    patch_chars: int,
    meta: dict[str, Any],
    resolved_ids: set[str],
    unresolved_ids: set[str],
    error_ids: set[str],
    apply_failed_ids: set[str],
    graded: bool,
) -> str:
    if graded and instance_id in resolved_ids:
        return "resolved"
    status = str(meta.get("final_status", "")).lower()
    returncode = int(meta.get("returncode", 0) or 0)
    doom_events = int(meta.get("doom_loop_events", 0) or 0)

    if patch_chars <= 0:
        if returncode == 124 or status in {"timeout", "error"}:
            return "timeout_or_runtime_error"
        if status == "blocked" and doom_events > 0:
            return "doom_loop_blocked"
        if status == "validation_required":
            return "validation_blocked"
        if status == "token_budget_exhausted":
            return "token_budget_exhausted"
        if status in {"max_turns", "forced_final"}:
            return "max_turns_exhausted"
        return "empty_patch"

    if graded:
        if instance_id in apply_failed_ids:
            return "patch_apply_failed"
        if instance_id in error_ids:
            return "patch_apply_failed" if instance_id in apply_failed_ids else "timeout_or_runtime_error"
        if instance_id in unresolved_ids:
            return "test_failed"
    if returncode == 124 or status == "timeout":
        return "timeout_or_runtime_error"
    return "test_failed" if graded else "ungraded_patch"


def _p95(values: list[int]) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[idx]


def build_variant_summary(run_dir: Path, variant: str) -> dict[str, Any]:
    pred_path = run_dir / f"{variant}.predictions.jsonl"
    if not pred_path.exists():
        pred_path = run_dir / f"{variant}.jsonl"
    meta_path = run_dir / f"{variant}.meta.jsonl"
    eval_path = _find_eval_json(run_dir, variant)

    preds = {r["instance_id"]: r for r in _read_jsonl(pred_path) if r.get("instance_id")}
    metas = {r["instance_id"]: r for r in _read_jsonl(meta_path) if r.get("instance_id")}
    all_ids = sorted(set(preds) | set(metas))

    graded = eval_path is not None
    eval_data: dict[str, Any] = {}
    if eval_path is not None:
        eval_data = json.loads(eval_path.read_text(encoding="utf-8"))

    resolved_ids = set(eval_data.get("resolved_ids", []))
    unresolved_ids = set(eval_data.get("unresolved_ids", []))
    error_ids = set(eval_data.get("error_ids", []))
    apply_failed_ids = _load_apply_failed_ids(run_dir, variant)

    # Also mark un-completed non-empty patches as apply/eval errors
    completed_ids = set(eval_data.get("completed_ids", []))

    n = len(all_ids)
    with_patch = 0
    applied_ok = 0
    total_steps = 0
    total_tokens = 0
    total_input = 0
    total_output = 0
    total_cost = 0.0
    total_tools = 0
    total_tool_err = 0
    total_prunes = 0
    total_compactions = 0
    total_tokens_saved = 0
    total_code_rag_calls = 0
    durations: list[int] = []
    taxonomy: dict[str, int] = {}
    per_instance: dict[str, dict[str, Any]] = {}
    agg_tool_counts: dict[str, int] = {}

    for iid in all_ids:
        patch_text = str(preds.get(iid, {}).get("model_patch", "") or "")
        patch_chars = len(patch_text.strip())
        meta = metas.get(iid, {})
        if patch_chars > 0:
            with_patch += 1
            if graded and iid not in apply_failed_ids and (iid in completed_ids or iid in resolved_ids or iid in unresolved_ids):
                applied_ok += 1

        steps = int(meta.get("steps", 0) or 0)
        tokens = int(meta.get("total_tokens", 0) or 0)
        in_tok = int(meta.get("input_tokens", 0) or 0)
        out_tok = int(meta.get("output_tokens", 0) or 0)
        cost = float(meta.get("estimated_cost_usd", 0.0) or 0.0)
        t_calls = int(meta.get("tool_calls", 0) or 0)
        t_err = int(meta.get("failed_tool_calls", 0) or 0)
        dur = int(meta.get("duration_ms", 0) or meta.get("wall_duration_ms", 0) or 0)
        prunes = int(meta.get("prunes_done", 0) or 0)
        comps = int(meta.get("compactions_done", 0) or 0)
        saved = int(meta.get("tokens_saved_by_prune", 0) or 0)
        t_counts = meta.get("tool_counts") or {}
        if isinstance(t_counts, dict):
            for k, v in t_counts.items():
                agg_tool_counts[k] = agg_tool_counts.get(k, 0) + int(v or 0)
            total_code_rag_calls += int(t_counts.get("code_search", 0) or 0) + int(t_counts.get("repo_map", 0) or 0)

        total_steps += steps
        total_tokens += tokens
        total_input += in_tok
        total_output += out_tok
        total_cost += cost
        total_tools += t_calls
        total_tool_err += t_err
        total_prunes += prunes
        total_compactions += comps
        total_tokens_saved += saved
        if dur > 0:
            durations.append(dur)

        cat = classify_swebench_instance(
            instance_id=iid,
            patch_chars=patch_chars,
            meta=meta,
            resolved_ids=resolved_ids,
            unresolved_ids=unresolved_ids,
            error_ids=error_ids,
            apply_failed_ids=apply_failed_ids,
            graded=graded,
        )
        taxonomy[cat] = taxonomy.get(cat, 0) + 1
        per_instance[iid] = {
            "category": cat,
            "resolved": iid in resolved_ids if graded else None,
            "patch_chars": len(patch_text),
            "steps": steps,
            "tokens": tokens,
            "cost_usd": cost,
            "duration_ms": dur,
            "tool_calls": t_calls,
            "failed_tool_calls": t_err,
            "repo": meta.get("repo", ""),
            "trace_path": meta.get("trace_path", ""),
        }

    resolved_n = sum(1 for iid in all_ids if iid in resolved_ids) if graded else 0
    cost_per_resolved = (total_cost / resolved_n) if (graded and resolved_n > 0) else None
    verifier_metrics = build_verifier_metrics(
        run_dir,
        variant,
        metas=metas,
        final_resolved_ids=resolved_ids,
        graded=graded,
    )
    return {
        "variant": variant,
        "graded": graded,
        "eval_json": str(eval_path) if eval_path else None,
        "total": n,
        "resolved": resolved_n,
        "resolved_pct": (resolved_n / n * 100.0) if n else 0.0,
        "with_patch": with_patch,
        "patch_rate_pct": (with_patch / n * 100.0) if n else 0.0,
        "applied_ok": applied_ok,
        "apply_rate_pct": (applied_ok / with_patch * 100.0) if (graded and with_patch) else 0.0,
        "avg_steps": (total_steps / n) if n else 0.0,
        "avg_tokens": (total_tokens / n) if n else 0.0,
        "avg_input_tokens": (total_input / n) if n else 0.0,
        "avg_output_tokens": (total_output / n) if n else 0.0,
        "tool_error_rate_pct": (total_tool_err / total_tools * 100.0) if total_tools else 0.0,
        "p95_duration_s": _p95(durations) / 1000.0,
        "max_turns_exhausted": int(taxonomy.get("max_turns_exhausted", 0)),
        "token_budget_exhausted": int(taxonomy.get("token_budget_exhausted", 0)),
        "total_cost_usd": total_cost,
        "cost_per_resolved_usd": cost_per_resolved,
        "prunes_done": total_prunes,
        "compactions_done": total_compactions,
        "tokens_saved_by_prune": total_tokens_saved,
        "code_rag_calls": total_code_rag_calls,
        "tool_counts": dict(sorted(agg_tool_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        "taxonomy": taxonomy,
        "verifier_metrics": verifier_metrics,
        "per_instance": per_instance,
    }


def build_verifier_metrics(
    run_dir: Path,
    variant: str,
    *,
    metas: dict[str, dict[str, Any]],
    final_resolved_ids: set[str],
    graded: bool,
) -> dict[str, Any] | None:
    """Compute Error Detection Rate, False Rejection Rate, Repair Conversion Rate, and Net Gain."""
    verifier_rows = {
        iid: meta["verifier_summary"]
        for iid, meta in metas.items()
        if isinstance(meta.get("verifier_summary"), dict)
    }
    if not verifier_rows:
        return None

    pre_eval_path = _find_eval_json(run_dir, f"{variant}__pre_verifier")
    pre_graded = pre_eval_path is not None
    pre_resolved_ids: set[str] = set()
    if pre_eval_path is not None:
        try:
            pre_data = json.loads(pre_eval_path.read_text(encoding="utf-8"))
            pre_resolved_ids = set(pre_data.get("resolved_ids", []))
        except Exception:
            pre_graded = False

    invoked = 0
    pass_count = 0
    fail_count = 0
    uncertain_count = 0
    repair_attempted = 0
    rolled_back = 0
    triggers: dict[str, int] = {}
    role_tokens: dict[str, int] = {}

    tp = 0  # buggy pre-patch detected as FAIL
    fn = 0  # buggy pre-patch missed (PASS / UNCERTAIN)
    fp = 0  # passing pre-patch falsely rejected as FAIL
    tn = 0  # passing pre-patch accepted / retained
    converted = 0  # TP whose final patch passes hidden tests
    newly_resolved = 0  # pre failed -> final passed
    regressed = 0  # pre passed -> final failed

    for iid, meta in metas.items():
        by_role = meta.get("budget_by_role")
        if isinstance(by_role, dict):
            for role, bucket in by_role.items():
                if isinstance(bucket, dict):
                    role_tokens[role] = role_tokens.get(role, 0) + int(bucket.get("total_tokens", 0) or 0)

    for iid, vs in verifier_rows.items():
        if not vs.get("invoked"):
            continue
        invoked += 1
        trig = str(vs.get("trigger_reason") or "unknown")
        triggers[trig] = triggers.get(trig, 0) + 1
        verdict = str(vs.get("verdict") or "UNCERTAIN").upper()
        if verdict == "PASS":
            pass_count += 1
        elif verdict == "FAIL":
            fail_count += 1
        else:
            uncertain_count += 1
        if vs.get("repair_attempted"):
            repair_attempted += 1
        if vs.get("rolled_back"):
            rolled_back += 1

        if graded and pre_graded:
            pre_ok = iid in pre_resolved_ids
            final_ok = iid in final_resolved_ids
            if not pre_ok and verdict == "FAIL":
                tp += 1
                if final_ok:
                    converted += 1
            elif not pre_ok and verdict != "FAIL":
                fn += 1
            elif pre_ok and verdict == "FAIL":
                fp += 1
            else:
                tn += 1

            if not pre_ok and final_ok:
                newly_resolved += 1
            elif pre_ok and not final_ok:
                regressed += 1

    edr = (tp / (tp + fn) * 100.0) if (graded and pre_graded and (tp + fn) > 0) else None
    frr = (fp / (fp + tn) * 100.0) if (graded and pre_graded and (fp + tn) > 0) else None
    rcr = (converted / tp * 100.0) if (graded and pre_graded and tp > 0) else None
    net_gain = (newly_resolved - regressed) if (graded and pre_graded) else None

    return {
        "pre_graded": pre_graded,
        "invoked": invoked,
        "pass_count": pass_count,
        "fail_count": fail_count,
        "uncertain_count": uncertain_count,
        "repair_attempted": repair_attempted,
        "rolled_back": rolled_back,
        "tp": tp,
        "fn": fn,
        "fp": fp,
        "tn": tn,
        "converted": converted,
        "newly_resolved": newly_resolved,
        "regressed": regressed,
        "error_detection_rate_pct": edr,
        "false_rejection_rate_pct": frr,
        "repair_conversion_rate_pct": rcr,
        "net_gain": net_gain,
        "triggers": triggers,
        "role_tokens": role_tokens,
    }


def render_markdown(summaries: list[dict[str, Any]], *, title: str) -> str:
    lines: list[str] = [
        f"# {title}",
        "",
        "## 1. 主消融对比表（Main Ablation Comparison）",
        "",
        "| Variant | Resolved (Pass@1) | Patch Rate | Apply Rate | Avg Steps | Avg Tokens | Tool Err Rate | P95 Latency | Max Turns | CodeRAG Calls | Prune/Compact | Cost/Resolved ($) | Total Cost ($) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for s in summaries:
        res_cell = f"**{s['resolved_pct']:.1f}%** ({s['resolved']}/{s['total']})" if s["graded"] else f"_pending_ (0/{s['total']})"
        apply_cell = f"{s['apply_rate_pct']:.1f}% ({s['applied_ok']}/{s['with_patch']})" if (s["graded"] and s["with_patch"]) else "N/A"
        cpr_cell = f"${s['cost_per_resolved_usd']:.4f}" if s.get("cost_per_resolved_usd") is not None else "N/A"
        lines.append(
            f"| `{s['variant']}` | {res_cell} | {s['patch_rate_pct']:.1f}% ({s['with_patch']}/{s['total']}) | "
            f"{apply_cell} | {s['avg_steps']:.2f} | {s['avg_tokens']:.0f} | "
            f"{s['tool_error_rate_pct']:.1f}% | {s['p95_duration_s']:.1f}s | {s['max_turns_exhausted']} | "
            f"{s['code_rag_calls']} | {s['prunes_done']}/{s['compactions_done']} | {cpr_cell} | ${s['total_cost_usd']:.4f} |"
        )

    lines.extend(["", "## 2. Failure Taxonomy 失败归因分布", ""])
    cols = [c for c in FAILURE_ORDER if any(s["taxonomy"].get(c, 0) > 0 for s in summaries)]
    extra_cols = sorted({k for s in summaries for k in s["taxonomy"] if k not in FAILURE_ORDER})
    all_cats = cols + extra_cols
    if all_cats:
        header = "| Variant | " + " | ".join(f"`{c}`" for c in all_cats) + " |"
        sep = "| :--- | " + " | ".join(":---:" for _ in all_cats) + " |"
        lines.extend([header, sep])
        for s in summaries:
            vals = " | ".join(str(s["taxonomy"].get(c, 0)) for c in all_cats)
            lines.append(f"| `{s['variant']}` | {vals} |")

    if any(s.get("verifier_metrics") for s in summaries):
        lines.extend(
            [
                "",
                "## 2.5 Verifier 独立验证与反馈修复指标",
                "",
                "| Variant | Invoked | PASS / FAIL / UNCERTAIN | Error Detection Rate | False Rejection Rate | Repair Conversion Rate | Net Gain (+Fix / -Reg) | Rollbacks |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for s in summaries:
            vm = s.get("verifier_metrics")
            if not vm:
                continue
            edr = f"{vm['error_detection_rate_pct']:.1f}% ({vm['tp']}/{vm['tp'] + vm['fn']})" if vm["error_detection_rate_pct"] is not None else "N/A"
            frr = f"{vm['false_rejection_rate_pct']:.1f}% ({vm['fp']}/{vm['fp'] + vm['tn']})" if vm["false_rejection_rate_pct"] is not None else "N/A"
            rcr = f"{vm['repair_conversion_rate_pct']:.1f}% ({vm['converted']}/{vm['tp']})" if vm["repair_conversion_rate_pct"] is not None else "N/A"
            ng = f"{vm['net_gain']:+d} (+{vm['newly_resolved']} / -{vm['regressed']})" if vm["net_gain"] is not None else "N/A"
            lines.append(
                f"| `{s['variant']}` | {vm['invoked']} | {vm['pass_count']} / {vm['fail_count']} / {vm['uncertain_count']} | "
                f"{edr} | {frr} | {rcr} | {ng} | {vm['rolled_back']} |"
            )

    lines.extend(["", "## 3. 工具调用分布（验证消融开关隔离）", ""])
    for s in summaries:
        top_tools = ", ".join(f"`{k}`={v}" for k, v in s["tool_counts"].items()) or "_none_"
        lines.append(f"- **`{s['variant']}`**: {top_tools}")

    # Per-instance matrix & Win/Loss highlights
    all_ids = sorted({iid for s in summaries for iid in s["per_instance"]})
    if all_ids:
        lines.extend(["", "## 4. 逐题结果与 Win/Loss 差异矩阵", ""])
        if len(summaries) >= 2 and all(s["graded"] for s in summaries):
            primary = summaries[0]
            for other in summaries[1:]:
                wins = [
                    iid
                    for iid in all_ids
                    if primary["per_instance"].get(iid, {}).get("resolved") is True
                    and other["per_instance"].get(iid, {}).get("resolved") is False
                ]
                losses = [
                    iid
                    for iid in all_ids
                    if primary["per_instance"].get(iid, {}).get("resolved") is False
                    and other["per_instance"].get(iid, {}).get("resolved") is True
                ]
                lines.append(
                    f"- **`{primary['variant']}` vs `{other['variant']}`**: "
                    f"Win={len(wins)} ({', '.join(f'`{x}`' for x in wins) or 'none'}) | "
                    f"Loss={len(losses)} ({', '.join(f'`{x}`' for x in losses) or 'none'})"
                )
            lines.append("")

        header = "| Instance ID | " + " | ".join(f"`{s['variant']}`" for s in summaries) + " |"
        sep = "| :--- | " + " | ".join(":---:" for _ in summaries) + " |"
        lines.extend([header, sep])
        for iid in all_ids:
            cells: list[str] = []
            for s in summaries:
                row = s["per_instance"].get(iid)
                if not row:
                    cells.append("-")
                    continue
                cat = row["category"]
                icon = "✅" if cat == "resolved" else ("📝" if cat == "ungraded_patch" else "❌")
                cells.append(f"{icon} `{cat}` ({row['steps']}s/{row['tokens']}t)")
            lines.append(f"| `{iid}` | " + " | ".join(cells) + " |")

    return "\n".join(lines) + "\n"


def discover_variants(run_dir: Path) -> list[str]:
    names: list[str] = []
    for p in sorted(run_dir.glob("*.predictions.jsonl")):
        if p.name.endswith(".pre_verifier.predictions.jsonl"):
            continue
        names.append(p.name[: -len(".predictions.jsonl")])
    return names


def main() -> int:
    parser = argparse.ArgumentParser(description="Build SWE-bench ablation report from Docker grades + TraceHook meta.")
    parser.add_argument("--run-dir", required=True, help="Directory holding *.predictions.jsonl, *.meta.jsonl, and grades/*.json")
    parser.add_argument("--variants", nargs="*", default=None, help="Ordered list of variants to include.")
    parser.add_argument("--title", default="SWE-bench Verified-mini 真实模型消融实验报告")
    parser.add_argument("--out", default=None, help="Output Markdown path (default: <run-dir>/ablation_report.md)")
    args = parser.parse_args()

    run_dir = Path(args.run_dir).resolve()
    variants = args.variants or discover_variants(run_dir)
    if not variants:
        raise SystemExit(f"No *.predictions.jsonl found in {run_dir}")

    summaries = [build_variant_summary(run_dir, v) for v in variants]
    md = render_markdown(summaries, title=args.title)
    out_path = Path(args.out).resolve() if args.out else (run_dir / "ablation_report.md")
    out_path.write_text(md, encoding="utf-8", newline="\n")
    (run_dir / "ablation_summary.json").write_text(json.dumps(summaries, indent=2, ensure_ascii=False), encoding="utf-8", newline="\n")
    print(md)
    print(f"Saved report -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

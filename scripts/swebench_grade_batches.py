"""Batched SWE-bench Docker evaluator executed inside WSL2 Ubuntu (LF-safe, disk-safe, 3x faster).

Grades `batch_size` (default 5) instances at a time across ALL variants using `--cache_level instance`
so every prebuilt `sweb.eval.*` Docker image is pulled ONCE and reused across every ablation variant,
then removes ONLY `sweb.*` images between batches (preserving user's unrelated images).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from typing import Any


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.exists():
        return rows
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


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def cleanup_swebench_images() -> int:
    """Remove only swebench evaluation/env images, leaving user images untouched."""
    listed = subprocess.run(
        ["docker", "images", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    targets: list[str] = []
    for line in listed.stdout.splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        ref = parts[0]
        if "sweb.eval." in ref or "sweb.env." in ref or "sweb.base." in ref or ref.startswith("swebench/"):
            targets.append(ref)
    if not targets:
        return 0
    subprocess.run(["docker", "rmi", "-f", *targets], capture_output=True, text=True, check=False)
    return len(targets)


def merge_grade_reports(variant: str, batch_files: list[Path], out_file: Path, total_submitted: int) -> dict[str, Any]:
    id_fields = (
        "submitted_ids",
        "completed_ids",
        "resolved_ids",
        "unresolved_ids",
        "empty_patch_ids",
        "error_ids",
    )
    sets: dict[str, set[str]] = {k: set() for k in id_fields}
    for bf in batch_files:
        if not bf.exists():
            continue
        data = json.loads(bf.read_text(encoding="utf-8"))
        for k in id_fields:
            vals = data.get(k) or []
            if isinstance(vals, list):
                sets[k].update(str(v) for v in vals)

    # Guarantee disjointness if a batch was re-run
    sets["unresolved_ids"] -= sets["resolved_ids"]
    sets["error_ids"] -= sets["resolved_ids"] | sets["unresolved_ids"]

    merged = {
        "model_name_or_path": variant,
        "total_instances": total_submitted,
        "submitted_instances": len(sets["submitted_ids"]),
        "completed_instances": len(sets["completed_ids"]),
        "resolved_instances": len(sets["resolved_ids"]),
        "unresolved_instances": len(sets["unresolved_ids"]),
        "empty_patch_instances": len(sets["empty_patch_ids"]),
        "error_instances": len(sets["error_ids"]),
        **{k: sorted(sets[k]) for k in id_fields},
        "source_batch_reports": [bf.name for bf in batch_files if bf.exists()],
    }
    out_file.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return merged


def main() -> int:
    parser = argparse.ArgumentParser(description="Grade SWE-bench ablation variants in disk-safe Docker image-reusing batches.")
    parser.add_argument("--run-dir", required=True, help="Linux/WSL path holding *.predictions.jsonl")
    parser.add_argument("--variants", nargs="+", required=True)
    parser.add_argument("--dataset-name", default="MariusHobbhahn/swe-bench-verified-mini")
    parser.add_argument("--split", default="test")
    parser.add_argument("--batch-size", type=int, default=5)
    parser.add_argument("--max-workers", type=int, default=2)
    parser.add_argument("--run-prefix", default="phase1")
    parser.add_argument("--no-prune", action="store_true")
    args = parser.parse_args()

    run_dir = Path(args.run_dir).resolve()
    grades_dir = run_dir / "grades"
    batches_dir = grades_dir / "batches"
    batches_dir.mkdir(parents=True, exist_ok=True)

    preds_by_variant: dict[str, dict[str, dict[str, Any]]] = {}
    ordered_ids: list[str] = []
    seen: set[str] = set()
    for v in args.variants:
        rows = read_jsonl(run_dir / f"{v}.predictions.jsonl")
        preds_by_variant[v] = {str(r["instance_id"]): r for r in rows if r.get("instance_id")}
        for r in rows:
            iid = str(r.get("instance_id", ""))
            if iid and iid not in seen:
                seen.add(iid)
                ordered_ids.append(iid)

    batches = [ordered_ids[i : i + args.batch_size] for i in range(0, len(ordered_ids), args.batch_size)]
    print(f"Total unique instances: {len(ordered_ids)} | Variants: {args.variants} | Batches: {len(batches)} (size={args.batch_size})", flush=True)

    batch_reports_by_variant: dict[str, list[Path]] = {v: [] for v in args.variants}

    for b_idx, batch_ids in enumerate(batches, start=1):
        print(f"\n================ BATCH {b_idx}/{len(batches)}: {batch_ids} ================", flush=True)
        for v in args.variants:
            run_id = f"{args.run_prefix}_b{b_idx}_{v}"
            expected_report = batches_dir / f"{v}.{run_id}.json"
            batch_reports_by_variant[v].append(expected_report)
            if expected_report.exists():
                print(f"[skip] Already graded: {expected_report.name}", flush=True)
                continue

            sub_rows = [preds_by_variant[v][iid] for iid in batch_ids if iid in preds_by_variant[v]]
            non_empty = [r for r in sub_rows if str(r.get("model_patch", "")).strip()]
            empty_ids = [str(r["instance_id"]) for r in sub_rows if not str(r.get("model_patch", "")).strip()]
            if not non_empty:
                stub = {
                    "submitted_ids": [str(r["instance_id"]) for r in sub_rows],
                    "completed_ids": [],
                    "resolved_ids": [],
                    "unresolved_ids": [],
                    "empty_patch_ids": empty_ids,
                    "error_ids": [],
                }
                expected_report.write_text(json.dumps(stub, indent=2) + "\n", encoding="utf-8", newline="\n")
                print(f"[batch {b_idx}] {v}: all {len(sub_rows)} empty patches -> stub written", flush=True)
                continue

            batch_pred_file = batches_dir / f"{v}.b{b_idx}.predictions.jsonl"
            write_jsonl(batch_pred_file, sub_rows)
            cmd = [
                sys.executable,
                "-m",
                "swebench.harness.run_evaluation",
                "--dataset_name",
                args.dataset_name,
                "--split",
                args.split,
                "--predictions_path",
                str(batch_pred_file),
                "--max_workers",
                str(args.max_workers),
                "--cache_level",
                "instance",
                "--run_id",
                run_id,
            ]
            print(f"[batch {b_idx}] Grading {v} ({len(non_empty)} non-empty / {len(sub_rows)} total)...", flush=True)
            proc = subprocess.run(cmd, cwd=str(batches_dir), check=False)
            if proc.returncode != 0 or not expected_report.exists():
                print(f"[warn] Batch {b_idx} variant {v} returned {proc.returncode}; report_exists={expected_report.exists()}", flush=True)

        if not args.no_prune:
            removed = cleanup_swebench_images()
            print(f"[cleanup] Batch {b_idx}: removed {removed} swebench image(s) to keep disk free.", flush=True)

    print("\n================ MERGING REPORTS ================", flush=True)
    for v in args.variants:
        merged_path = grades_dir / f"{v}.eval.json"
        merged = merge_grade_reports(v, batch_reports_by_variant[v], merged_path, len(preds_by_variant[v]))
        print(
            f"  {v:24s} -> resolved={merged['resolved_instances']}/{merged['total_instances']} "
            f"unresolved={merged['unresolved_instances']} empty={merged['empty_patch_instances']} "
            f"err={merged['error_instances']} ({merged_path.name})",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

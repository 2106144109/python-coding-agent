"""End-to-end batched Mode 1B runner: pull 5 SWE-bench images -> generate patches for all variants -> WSL2 Docker grade -> prune images.

Every SWE-bench Docker image is pulled AT MOST ONCE per batch across both generation (Agent `bash` inside
the real testbed container) and official WSL2 hidden-test grading, then pruned before the next batch.

Usage:
  python scripts/swebench_run_mode1b.py \
    --instance-list-file eval/swebench_subset_20.json \
    --out-dir eval/results/swebench/mode1b_n20 \
    --variants v4_harness_1b ablation_bare_baseline_1b \
    --batch-size 5 --workers 3 --grade-workers 2 --run-prefix m1b
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shlex
import subprocess
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.swebench_grade_batches import cleanup_swebench_images, merge_grade_reports  # noqa: E402
from scripts.swebench_make_predictions import (  # noqa: E402
    ensure_docker_image,
    load_instance_list_file,
    swebench_remote_image,
)


def to_wsl_path(win_path: Path) -> str:
    resolved = win_path.resolve()
    drive = resolved.drive.rstrip(":").lower()
    tail = resolved.as_posix().split(":", 1)[-1].lstrip("/")
    return f"/mnt/{drive}/{tail}"


def read_jsonl(path: Path) -> list[dict[str, Any]]:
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


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Mode 1B SWE-bench evaluation + Docker grading in image-reusing batches.")
    parser.add_argument("--instance-list-file", default=str(PROJECT_ROOT / "eval" / "swebench_subset_20.json"))
    parser.add_argument("--out-dir", default=str(PROJECT_ROOT / "eval" / "results" / "swebench" / "mode1b_n20"))
    parser.add_argument("--work-root", default=str(PROJECT_ROOT / ".swebench_work_1b"))
    parser.add_argument("--variants", nargs="+", default=["v4_harness_1b", "ablation_bare_baseline_1b"])
    parser.add_argument("--batch-size", type=int, default=5)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--grade-workers", type=int, default=2)
    parser.add_argument("--agent-timeout", type=int, default=360)
    parser.add_argument("--run-prefix", default="mode1b")
    parser.add_argument("--no-prune", action="store_true")
    parser.add_argument("--skip-grade", action="store_true")
    args = parser.parse_args()

    docker_check = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, check=False)
    if docker_check.returncode != 0:
        raise SystemExit(f"Docker Desktop daemon is not running: {docker_check.stderr.strip()}")

    instance_ids = load_instance_list_file(Path(args.instance_list_file).resolve())
    if not instance_ids:
        raise SystemExit("No instance_ids found.")

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    grades_dir = out_dir / "grades"
    batches_dir = grades_dir / "batches"
    batches_dir.mkdir(parents=True, exist_ok=True)

    batches = [instance_ids[i : i + args.batch_size] for i in range(0, len(instance_ids), args.batch_size)]
    print(f"Mode 1B | Instances: {len(instance_ids)} | Variants: {args.variants} | Batches: {len(batches)} (size={args.batch_size})", flush=True)

    batch_reports_by_variant: dict[str, list[Path]] = {v: [] for v in args.variants}
    pre_verifier_reports_by_variant: dict[str, list[Path]] = {v: [] for v in args.variants}

    for b_idx, batch_ids in enumerate(batches, start=1):
        print(f"\n==================== MODE 1B BATCH {b_idx}/{len(batches)}: {batch_ids} ====================", flush=True)
        # Pre-pull missing Docker images before ANY variant starts so variant 1 never pays cold-pull order bias.
        pending_for_batch: list[str] = []
        for iid in batch_ids:
            needs_run = False
            for v in args.variants:
                done_ids = {str(r["instance_id"]) for r in read_jsonl(out_dir / f"{v}.predictions.jsonl") if r.get("instance_id")}
                if iid not in done_ids:
                    needs_run = True
                    break
            if needs_run:
                pending_for_batch.append(iid)
        for iid in pending_for_batch:
            img = swebench_remote_image(iid)
            print(f"[batch {b_idx}] Pre-pulling {img}...", flush=True)
            ensure_docker_image(img, pull_if_missing=True)

        for v in args.variants:
            cfg_path = PROJECT_ROOT / "eval" / "swebench_configs" / f"{v}.json"
            if not cfg_path.exists():
                raise SystemExit(f"Config not found: {cfg_path}")
            pred_path = out_dir / f"{v}.predictions.jsonl"

            cmd = [
                sys.executable,
                str(PROJECT_ROOT / "scripts" / "swebench_make_predictions.py"),
                "--offline",
                "--docker-sandbox",
                "--config",
                str(cfg_path),
                "--model-name",
                v,
                "--work-root",
                args.work_root,
                "--out",
                str(pred_path),
                "--workers",
                str(args.workers),
                "--agent-timeout",
                str(args.agent_timeout),
                "--continue-on-error",
                "--resume",
            ]
            for iid in batch_ids:
                cmd.extend(["--instance-id", iid])

            print(f"[batch {b_idx}] Running agent variant={v}...", flush=True)
            proc = subprocess.run(cmd, check=False)
            if proc.returncode != 0:
                raise SystemExit(f"Generation failed for variant={v} batch={b_idx} (rc={proc.returncode})")

        if args.skip_grade:
            continue

        # Grade all variants (plus any pre_verifier candidate snapshots) while the 5 images are cached locally
        def _grade_prediction_file(grade_label: str, pred_file: Path, report_bucket: list[Path]) -> None:
            run_id = f"{args.run_prefix}_b{b_idx}_{grade_label}"
            expected_report = batches_dir / f"{grade_label}.{run_id}.json"
            report_bucket.append(expected_report)
            if expected_report.exists():
                print(f"[grade skip] Already exists: {expected_report.name}", flush=True)
                return

            by_id = {str(r["instance_id"]): r for r in read_jsonl(pred_file) if r.get("instance_id")}
            sub_rows = [by_id[iid] for iid in batch_ids if iid in by_id]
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
                print(f"[grade batch {b_idx}] {grade_label}: all empty -> stub written", flush=True)
                return

            batch_pred_file = batches_dir / f"{grade_label}.b{b_idx}.predictions.jsonl"
            write_jsonl(batch_pred_file, sub_rows)
            wsl_batches_dir = to_wsl_path(batches_dir)
            wsl_pred_file = to_wsl_path(batch_pred_file)
            wsl_cmd = [
                "wsl",
                "-d",
                "Ubuntu",
                "--",
                "env",
                "HF_HUB_OFFLINE=1",
                "HF_DATASETS_OFFLINE=1",
                "PYTHONUNBUFFERED=1",
                "bash",
                "-c",
                (
                    f"cd {shlex.quote(wsl_batches_dir)} && "
                    f"/home/mahexing/SWE-bench/.venv/bin/python -m swebench.harness.run_evaluation "
                    f"--dataset_name MariusHobbhahn/swe-bench-verified-mini --split test "
                    f"--predictions_path {shlex.quote(wsl_pred_file)} "
                    f"--max_workers {args.grade_workers} --cache_level instance --run_id {shlex.quote(run_id)}"
                ),
            ]
            print(f"[grade batch {b_idx}] WSL2 Docker grading {grade_label} ({len(non_empty)}/{len(sub_rows)})...", flush=True)
            gproc = subprocess.run(wsl_cmd, check=False)
            if gproc.returncode != 0 or not expected_report.exists():
                print(
                    f"[warn] Grade batch {b_idx} label={grade_label} rc={gproc.returncode} report_exists={expected_report.exists()}",
                    flush=True,
                )

        for v in args.variants:
            _grade_prediction_file(v, out_dir / f"{v}.predictions.jsonl", batch_reports_by_variant[v])
            pre_pred_path = out_dir / f"{v}.pre_verifier.predictions.jsonl"
            if pre_pred_path.exists():
                _grade_prediction_file(f"{v}__pre_verifier", pre_pred_path, pre_verifier_reports_by_variant[v])

        if not args.no_prune:
            removed = cleanup_swebench_images()
            print(f"[cleanup] Batch {b_idx}: removed {removed} swebench image(s) to keep disk free.", flush=True)

    if not args.skip_grade:
        print("\n==================== MERGING FINAL GRADE REPORTS ====================", flush=True)
        for v in args.variants:
            merged_path = grades_dir / f"{v}.eval.json"
            total_n = len(read_jsonl(out_dir / f"{v}.predictions.jsonl"))
            merged = merge_grade_reports(v, batch_reports_by_variant[v], merged_path, total_n)
            print(
                f"  {v:26s} -> resolved={merged['resolved_instances']}/{merged['total_instances']} "
                f"unresolved={merged['unresolved_instances']} empty={merged['empty_patch_instances']} err={merged['error_instances']}",
                flush=True,
            )
            if pre_verifier_reports_by_variant[v]:
                pre_label = f"{v}__pre_verifier"
                pre_merged_path = grades_dir / f"{pre_label}.eval.json"
                pre_total_n = len(read_jsonl(out_dir / f"{v}.pre_verifier.predictions.jsonl"))
                pre_merged = merge_grade_reports(pre_label, pre_verifier_reports_by_variant[v], pre_merged_path, pre_total_n)
                print(
                    f"  {pre_label:26s} -> resolved={pre_merged['resolved_instances']}/{pre_merged['total_instances']} "
                    f"(pre-verifier baseline)",
                    flush=True,
                )

        subprocess.run(
            [
                sys.executable,
                str(PROJECT_ROOT / "eval" / "swebench_report.py"),
                "--run-dir",
                str(out_dir),
                "--variants",
                *args.variants,
                "--title",
                f"SWE-bench Mode 1B (Docker Testbed Sandbox) Ablation Report (n={len(instance_ids)})",
            ],
            check=False,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

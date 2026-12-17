r"""Generate SWE-bench predictions.jsonl and per-instance telemetry by running a coding agent.

This script intentionally gives the agent only the public task inputs:
repo, base_commit, instance_id, and problem_statement. It does not expose
gold patches, test patches, or hidden test metadata.

Features:
  - Shared local bare Git mirrors (`--repo-cache-dir`) with `-c core.autocrlf=false`
    for fast, LF-safe checkouts on Windows (each repo cloned once).
  - Resume/checkpoint support (`--resume`, optional `--retry-empty`).
  - Concurrent execution (`--workers N`) with per-repo clone locks and thread-safe JSONL writes.
  - Offline HuggingFace cache mode (`--offline`).
  - Automatic `.env` credential loading from the coding-agent project root.
  - Automatic `TraceHook` JSONL + `--json` runtime stats aggregation into `*.meta.jsonl`.
  - Ignores Python build/cache artifacts (`__pycache__`, `*.pyc`, `.pytest_cache`) when collecting patches.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any

from dotenv import dotenv_values


DEFAULT_DATASET = "MariusHobbhahn/swe-bench-verified-mini"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPO_CACHE_DIR = PROJECT_ROOT.parent / ".swebench_cache" / "bare_repos"

IGNORED_UNTRACKED_PREFIXES = (
    ".agent_sessions/",
    ".swebench_agent_sessions/",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    "__pycache__/",
    "_build/",
    ".tox/",
    "htmlcov/",
)
IGNORED_UNTRACKED_SUFFIXES = (".pyc", ".pyo", ".pyd", ".coverage", ".sqlite3")
IGNORED_UNTRACKED_SEGMENTS = {
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".agent_sessions",
    ".swebench_agent_sessions",
    "_build",
    ".tox",
    "htmlcov",
}


def swebench_remote_image(
    instance_id: str,
    *,
    arch: str = "x86_64",
    namespace: str = "swebench",
    tag: str = "latest",
) -> str:
    key = f"sweb.eval.{arch}.{instance_id.lower()}:{tag}"
    return f"{namespace}/{key}".replace("__", "_1776_")


_IMAGE_LOCK = threading.Lock()


def ensure_docker_image(image_name: str, *, pull_if_missing: bool = True) -> None:
    inspect = subprocess.run(
        ["docker", "image", "inspect", image_name],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if inspect.returncode == 0:
        return
    if not pull_if_missing:
        raise RuntimeError(f"Docker image not present locally: {image_name}")
    with _IMAGE_LOCK:
        inspect_again = subprocess.run(
            ["docker", "image", "inspect", image_name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if inspect_again.returncode == 0:
            return
        log(f"[docker] Pulling {image_name}...")
        last_err: Exception | None = None
        for attempt in range(1, 5):
            try:
                subprocess.run(
                    ["docker", "pull", image_name],
                    stdin=subprocess.DEVNULL,
                    timeout=600,
                    check=True,
                )
                return
            except Exception as exc:
                last_err = exc
                log(f"[docker] Pull attempt {attempt} failed for {image_name}: {exc}")
                time.sleep(min(20, 5 * attempt))
        assert last_err is not None
        raise last_err

_PRINT_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()
_REPO_LOCKS_GUARD = threading.Lock()
_REPO_LOCKS: dict[str, threading.Lock] = {}


def log(message: str) -> None:
    with _PRINT_LOCK:
        print(message, flush=True)


def _get_repo_lock(repo: str) -> threading.Lock:
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(repo)
        if lock is None:
            lock = threading.Lock()
            _REPO_LOCKS[repo] = lock
        return lock


def run(
    cmd: str | list[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
    shell: bool = False,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        shell=shell,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        check=check,
        env=env,
    )


def build_subprocess_env(project_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env_file = project_root / ".env"
    if env_file.exists() and env_file.is_file():
        for key, value in dotenv_values(env_file).items():
            if value is not None and value != "":
                env[key] = value
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def _kill_process_tree(process: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            return
        except Exception:
            pass
    try:
        process.kill()
    except OSError:
        pass


def run_agent_command(
    cmd: str,
    *,
    cwd: Path,
    timeout: int | None,
    log_path: Path,
    env: dict[str, str],
    tee_stdout: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run the agent command non-interactively, saving full output to log_path."""
    popen_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    process = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        shell=True,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        **popen_kwargs,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(process)
        try:
            stdout, stderr = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
        timeout_note = f"\n[runner] agent timed out after {timeout} seconds\n"
        combined = (stdout or "") + ("\n[stderr]\n" + stderr if stderr else "") + timeout_note
        log_path.write_text(combined, encoding="utf-8", newline="\n")
        return subprocess.CompletedProcess(cmd, 124, stdout or "", (stderr or "") + timeout_note)

    combined = (stdout or "") + ("\n[stderr]\n" + stderr if stderr else "")
    log_path.write_text(combined, encoding="utf-8", newline="\n")
    if tee_stdout and combined.strip():
        log(combined.rstrip())
    return subprocess.CompletedProcess(cmd, process.returncode or 0, stdout or "", stderr or "")


def require_command(name: str) -> None:
    try:
        run([name, "--version"], check=True)
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise SystemExit(f"Required command not available: {name}") from exc


def load_dataset(dataset_name: str, split: str, *, offline: bool = False):
    if offline:
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["HF_DATASETS_OFFLINE"] = "1"
    try:
        from datasets import load_dataset as hf_load_dataset
    except ImportError as exc:
        raise SystemExit(
            "Missing dependency: datasets\n"
            "Install it with: python -m pip install datasets"
        ) from exc

    return hf_load_dataset(dataset_name, split=split)


def load_instance_list_file(path: Path) -> list[str]:
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    if path.suffix.lower() == ".json":
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
        if isinstance(parsed, dict) and isinstance(parsed.get("instance_ids"), list):
            return [str(item).strip() for item in parsed["instance_ids"] if str(item).strip()]
        raise SystemExit(f"Unsupported JSON structure in instance list file: {path}")
    return [line.strip() for line in raw.splitlines() if line.strip() and not line.strip().startswith("#")]


def ensure_clean_dir(path: Path) -> None:
    if path.exists():
        remove_tree(path)
    path.mkdir(parents=True, exist_ok=True)


def remove_tree(path: Path) -> None:
    """Remove a tree, handling read-only Git files on Windows."""

    def make_writable_and_retry(func, target, exc_info):
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except PermissionError:
            time.sleep(0.5)
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)

    for attempt in range(3):
        try:
            shutil.rmtree(path, onerror=make_writable_and_retry)
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(1.0)


def write_jsonl_row(path: Path, row: dict[str, Any]) -> None:
    with _WRITE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_existing_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                rows.append(item)
        except json.JSONDecodeError:
            continue
    return rows


def rewrite_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def safe_instance_dir_name(instance_id: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in instance_id)


def format_agent_command(template: str, values: dict[str, str]) -> str:
    try:
        return template.format(**values)
    except KeyError as exc:
        known = ", ".join(sorted(values))
        raise SystemExit(
            f"Unknown placeholder in --agent-cmd: {exc}. Available: {known}"
        ) from exc


def shell_quote_arg(value: str) -> str:
    """Quote one command-line argument for subprocess(..., shell=True)."""
    return subprocess.list2cmdline([value])


def build_agent_prompt(
    *,
    instance_id: str,
    repo: str,
    base_commit: str,
    problem_statement: str,
    docker_sandbox: bool = False,
) -> str:
    if docker_sandbox:
        shell_guidance = [
            "The `bash` tool runs inside an isolated Linux Docker container (`/testbed`) with the repository's conda `testbed` environment preactivated (network disabled).",
            "Inside `bash`, use Linux POSIX bash syntax (`&&`, `pytest`, `./tests/runtests.py`); NEVER use Windows PowerShell cmdlets.",
            "Do NOT run `cd /testbed` (commands already start in `/testbed`). Source edits via `edit`/`multiedit`/`write_file` synchronize directly with `/testbed`.",
            "Reserve `bash` for running unit tests or single-call python reproduction checks (each `bash` call starts a fresh `--rm` container so `/tmp/` is NOT shared across calls — write and run any `/tmp` script in one call, and NEVER run `git` inside Docker); use `grep`, `glob`, and `read_file` (instead of shell `grep`/`sed`/`cat`) to search and inspect source files.",
            "Run targeted repository unit tests (e.g., `./tests/runtests.py --parallel 1 <module>` for Django or `pytest -q <test_file>` for Sphinx) to reproduce the bug and verify your fix cleanly.",
        ]
    else:
        shell_guidance = [
            "On Windows, shell commands run through PowerShell. Use PowerShell syntax, not Unix-only commands such as head.",
        ]
    return "\n".join(
        [
            "You are solving a SWE-bench task.",
            "",
            "The current tool workspace is the target repository, already checked out at the correct base commit.",
            "Use repository-relative paths for file tools and shell commands.",
            "Do not run cd into the repository; shell commands already start in the target repository.",
            *shell_guidance,
            "Do not inspect git log, git history, tags, branches, or commits to search for the fix.",
            "You must inspect the target repository, edit the necessary source files inside it, and leave the final changes unstaged in its working tree.",
            "Keep the diff minimal, clean, and strictly scoped to the issue. The evaluation harness automatically ignores __pycache__, _build, .pytest_cache, and *.pyc files, so NEVER waste steps deleting them; put any temporary reproduction scripts in `/tmp/` ONLY and NEVER leave untracked test or fixture files inside the repository tree.",
            "Prefer `read_file` with `start_line`/`end_line` (instead of running repeated shell file-dump commands) when reading files.",
            "Manage your step budget wisely: once the bug location and fix are clear, apply the minimal edit promptly instead of over-reading unrelated test files.",
            "Do not edit this coding-agent project unless it is the target repository.",
            "Do not only explain the solution. Do not create a patch file. Do not modify the task file.",
            "",
            f"instance_id: {instance_id}",
            f"repo: {repo}",
            f"base_commit: {base_commit}",
            "",
            "Problem statement:",
            problem_statement,
            "",
        ]
    )


def select_instances(dataset, limit: int | None, instance_ids: list[str] | None):
    if instance_ids:
        by_id = {ex["instance_id"]: ex for ex in dataset}
        missing = [iid for iid in instance_ids if iid not in by_id]
        if missing:
            raise SystemExit(f"Instance ids not found in dataset: {', '.join(missing)}")
        selected = [by_id[iid] for iid in instance_ids]
        return selected[:limit] if limit is not None else selected

    if limit is None:
        return list(dataset)

    return list(dataset.select(range(min(limit, len(dataset)))))


def ensure_bare_mirror(repo: str, repo_url: str, base_commit: str, cache_dir: Path) -> Path:
    """Clone or update a shared bare mirror for `repo` (thread-safe per repo)."""
    bare_name = f"{safe_instance_dir_name(repo)}.git"
    bare_dir = cache_dir / bare_name
    lock = _get_repo_lock(repo)
    with lock:
        cache_dir.mkdir(parents=True, exist_ok=True)
        if not bare_dir.exists():
            tmp_dir = cache_dir / f".tmp-{bare_name}-{int(time.time())}"
            if tmp_dir.exists():
                remove_tree(tmp_dir)
            log(f"[mirror] Cloning bare repository {repo} -> {bare_dir} (one-time)...")
            last_err: Exception | None = None
            for attempt in range(1, 3):
                try:
                    run(["git", "clone", "--bare", repo_url, str(tmp_dir)], check=True)
                    tmp_dir.rename(bare_dir)
                    log(f"[mirror] Ready: {bare_dir}")
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    if tmp_dir.exists():
                        remove_tree(tmp_dir)
                    log(f"[mirror] Attempt {attempt} failed for {repo}: {exc}")
                    time.sleep(2.0 * attempt)
            if last_err is not None:
                raise last_err

        # Verify commit exists in the bare mirror; fetch if missing
        check_commit = run(
            ["git", "--git-dir", str(bare_dir), "cat-file", "-e", f"{base_commit}^{{commit}}"],
            check=False,
        )
        if check_commit.returncode != 0:
            log(f"[mirror] Fetching missing commit {base_commit[:10]} for {repo}...")
            run(["git", "--git-dir", str(bare_dir), "fetch", "--all", "--tags"], check=True)
    return bare_dir


def clone_and_checkout(
    repo: str,
    repo_url: str,
    repo_dir: Path,
    base_commit: str,
    *,
    repo_cache_dir: Path | None,
) -> None:
    ensure_clean_dir(repo_dir.parent)
    if repo_cache_dir is not None:
        bare_dir = ensure_bare_mirror(repo, repo_url, base_commit, repo_cache_dir)
        run(
            [
                "git",
                "clone",
                "--quiet",
                "--shared",
                "--no-checkout",
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.eol=lf",
                str(bare_dir),
                str(repo_dir),
            ],
            check=True,
        )
    else:
        run(
            [
                "git",
                "clone",
                "--quiet",
                "--no-checkout",
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.eol=lf",
                repo_url,
                str(repo_dir),
            ],
            check=True,
        )
    run(["git", "checkout", "--quiet", base_commit], cwd=repo_dir, check=True)


def _should_ignore_untracked(rel_path: str) -> bool:
    normalized = rel_path.replace("\\", "/").strip()
    if not normalized:
        return True
    if any(normalized.startswith(prefix) for prefix in IGNORED_UNTRACKED_PREFIXES):
        return True
    if any(normalized.endswith(suffix) for suffix in IGNORED_UNTRACKED_SUFFIXES):
        return True
    parts = normalized.split("/")
    if any(part in IGNORED_UNTRACKED_SEGMENTS or part.endswith(".egg-info") for part in parts):
        return True
    return False


def include_untracked_files_for_diff(repo_dir: Path) -> None:
    result = run(["git", "ls-files", "--others", "--exclude-standard"], cwd=repo_dir, check=True)
    files = [line.strip() for line in result.stdout.splitlines() if not _should_ignore_untracked(line)]
    if not files:
        return

    chunk_size = 100
    for start in range(0, len(files), chunk_size):
        run(["git", "add", "--intent-to-add", "--", *files[start : start + chunk_size]], cwd=repo_dir, check=True)


def get_patch(repo_dir: Path) -> str:
    include_untracked_files_for_diff(repo_dir)
    result = run(["git", "diff", "--binary"], cwd=repo_dir, check=True)
    return result.stdout


def get_status(repo_dir: Path) -> str:
    result = run(["git", "status", "--short"], cwd=repo_dir, check=True)
    return result.stdout


def tail_text(text: str, max_lines: int = 40) -> str:
    lines = text.splitlines()
    return "\n".join(lines[-max_lines:])


def _parse_json_output(stdout: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        # Handle leading non-JSON lines if any
        idx = text.rfind("\n{")
        if idx >= 0:
            try:
                parsed = json.loads(text[idx + 1 :])
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                return {}
        return {}


def parse_trace_file(trace_path: Path) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "steps": 0,
        "llm_calls": 0,
        "tool_calls": 0,
        "failed_tool_calls": 0,
        "skipped_tool_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "retry_attempts": 0,
        "fallbacks": 0,
        "duration_ms": 0,
        "final_status": "unknown",
        "tool_counts": {},
        "tool_errors": {},
        "doom_loop_events": 0,
        "disabled_tool_attempts": 0,
        "error_spans": 0,
    }
    if not trace_path.exists():
        return summary

    tool_counts: dict[str, int] = {}
    tool_errors: dict[str, int] = {}
    doom_events = 0
    disabled_attempts = 0
    error_spans = 0
    run_attrs: dict[str, Any] | None = None

    for line in trace_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            span = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = span.get("kind")
        attrs = span.get("attributes") or {}
        if kind == "tool_call":
            tname = str(attrs.get("tool") or span.get("name", "")).removeprefix("tool.")
            tool_counts[tname] = tool_counts.get(tname, 0) + 1
            if not attrs.get("ok") and not attrs.get("skipped"):
                tool_errors[tname] = tool_errors.get(tname, 0) + 1
                err_prev = str(attrs.get("error_preview", "")).lower()
                if "doom" in err_prev or tname == "doom_loop":
                    doom_events += 1
                if "disabled by runtime configuration" in err_prev:
                    disabled_attempts += 1
        elif kind == "error":
            error_spans += 1
        elif kind == "run":
            run_attrs = attrs
            summary["final_status"] = str(span.get("status") or attrs.get("status") or "unknown")
            summary["duration_ms"] = int(span.get("duration_ms") or attrs.get("duration_ms") or 0)

    if run_attrs:
        for key in (
            "steps",
            "llm_calls",
            "tool_calls",
            "failed_tool_calls",
            "skipped_tool_calls",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "retry_attempts",
            "fallbacks",
        ):
            summary[key] = int(run_attrs.get(key, 0) or 0)
        summary["estimated_cost_usd"] = float(run_attrs.get("estimated_cost_usd", 0.0) or 0.0)

    summary["tool_counts"] = dict(sorted(tool_counts.items()))
    summary["tool_errors"] = dict(sorted(tool_errors.items()))
    summary["doom_loop_events"] = doom_events
    summary["disabled_tool_attempts"] = disabled_attempts
    summary["error_spans"] = error_spans
    return summary


def default_meta_path(out_path: Path) -> Path:
    name = out_path.name
    if name.endswith(".predictions.jsonl"):
        return out_path.with_name(name[: -len(".predictions.jsonl")] + ".meta.jsonl")
    if name.endswith(".jsonl"):
        return out_path.with_suffix(".meta.jsonl")
    return out_path.with_name(name + ".meta.jsonl")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run a coding agent on SWE-bench instances and write predictions.jsonl + meta.jsonl."
    )
    parser.add_argument("--dataset-name", default=DEFAULT_DATASET)
    parser.add_argument("--split", default="test")
    parser.add_argument("--offline", action="store_true", help="Force HuggingFace offline cache mode.")
    parser.add_argument("--out", default="predictions.jsonl")
    parser.add_argument("--meta-out", default=None, help="Optional telemetry JSONL path (default: *.meta.jsonl).")
    parser.add_argument("--work-root", default=".swebench_work")
    parser.add_argument("--session-dir", default=None, help="Directory for SQLite/JSON sessions and TraceHook JSONL.")
    parser.add_argument("--model-name", default="my-coding-agent")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--instance-id", action="append", dest="instance_ids")
    parser.add_argument("--instance-list-file", default=None, help="JSON or text file containing ordered instance_ids.")
    parser.add_argument(
        "--repo-cache-dir",
        default=str(DEFAULT_REPO_CACHE_DIR),
        help="Directory storing shared local bare Git mirrors.",
    )
    parser.add_argument("--no-repo-cache", action="store_true", help="Clone directly from GitHub for every instance.")
    parser.add_argument("--config", default=None, help="Path to a coding-agent JSON config for this variant.")
    parser.add_argument(
        "--docker-sandbox",
        action="store_true",
        help="Mode 1B: run `bash` inside each instance's official SWE-bench Docker image mounted to the repo.",
    )
    parser.add_argument(
        "--no-docker-pull",
        action="store_true",
        help="With --docker-sandbox, fail instead of pulling missing SWE-bench Docker images.",
    )
    parser.add_argument(
        "--agent-cmd",
        default=os.environ.get("AGENT_CMD"),
        help=(
            "Command template used to run the agent. Available placeholders: "
            "{workdir}, {task_file}, {instance_id}, {session_id}, {session_dir}, {repo}, {repo_url}, {base_commit}, {prompt}."
        ),
    )
    parser.add_argument(
        "--use-swebench-config",
        action="store_true",
        help="Use this project's main.py with coding-agent.swebench.json; overrides AGENT_CMD.",
    )
    parser.add_argument("--workers", type=int, default=1, help="Concurrent instance workers (default: 1).")
    parser.add_argument(
        "--agent-timeout",
        type=int,
        default=600,
        help="Maximum seconds to wait for one agent run. Use 0 to disable the timeout.",
    )
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="Write an empty patch for failed instances instead of stopping.",
    )
    parser.add_argument("--resume", action="store_true", help="Skip instances already recorded in --out.")
    parser.add_argument(
        "--retry-empty",
        action="store_true",
        help="With --resume, re-run instances whose existing model_patch is empty.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output files if they already exist.",
    )
    parser.add_argument(
        "--keep-workdirs",
        action="store_true",
        help="Keep checked-out repositories after the run.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Prepare repos and task files, then print the agent command without running it.",
    )
    args = parser.parse_args()

    uses_builtin_json_cli = False
    if args.config or args.use_swebench_config:
        cfg_path = Path(args.config).resolve() if args.config else (PROJECT_ROOT / "coding-agent.swebench.json").resolve()
        if not cfg_path.exists():
            raise SystemExit(f"Config file not found: {cfg_path}")
        args.agent_cmd = (
            f"{shell_quote_arg(sys.executable)} "
            f"{shell_quote_arg(str(PROJECT_ROOT / 'main.py'))} "
            f"--config {shell_quote_arg(str(cfg_path))} "
            "run --mode build --confirm-policy never --no-stream --no-usage-summary --json "
            "--reset-session --session {session_id} --session-dir {session_dir} --task-file {task_file}"
        )
        if args.docker_sandbox:
            args.agent_cmd += " --sandbox-backend docker --docker-image {docker_image}"
        uses_builtin_json_cli = True

    if not args.agent_cmd:
        raise SystemExit(
            "Missing --config, --use-swebench-config, --agent-cmd, or AGENT_CMD.\n"
            "Example:\n"
            "  python scripts/swebench_make_predictions.py --config eval/swebench_configs/v2_full_harness.json --limit 3"
        )

    require_command("git")

    out_path = Path(args.out).resolve()
    meta_path = Path(args.meta_out).resolve() if args.meta_out else default_meta_path(out_path)
    pre_verifier_out_path = (
        out_path.with_name(out_path.name[: -len(".predictions.jsonl")] + ".pre_verifier.predictions.jsonl")
        if out_path.name.endswith(".predictions.jsonl")
        else out_path.with_suffix(".pre_verifier.jsonl")
    )
    safe_model = safe_instance_dir_name(args.model_name)
    session_dir = Path(args.session_dir).resolve() if args.session_dir else (out_path.parent / "sessions" / safe_model)
    trace_dir = session_dir / "traces"

    done_ids: set[str] = set()
    if args.overwrite:
        if out_path.exists():
            out_path.unlink()
        if meta_path.exists():
            meta_path.unlink()
        if pre_verifier_out_path.exists():
            pre_verifier_out_path.unlink()
    elif out_path.exists():
        if not args.resume:
            raise SystemExit(f"Output already exists: {out_path}. Pass --resume or --overwrite.")
        existing_preds = load_existing_jsonl(out_path)
        if args.retry_empty:
            kept_preds = [r for r in existing_preds if str(r.get("model_patch", "")).strip()]
            kept_ids = {str(r.get("instance_id", "")) for r in kept_preds}
            rewrite_jsonl(out_path, kept_preds)
            if meta_path.exists():
                existing_meta = load_existing_jsonl(meta_path)
                rewrite_jsonl(meta_path, [m for m in existing_meta if str(m.get("instance_id", "")) in kept_ids])
            if pre_verifier_out_path.exists():
                existing_pre = load_existing_jsonl(pre_verifier_out_path)
                rewrite_jsonl(
                    pre_verifier_out_path,
                    [p for p in existing_pre if str(p.get("instance_id", "")) in kept_ids],
                )
            done_ids = kept_ids
            log(f"[resume] Keeping {len(kept_preds)} non-empty predictions; retrying empty ones.")
        else:
            done_ids = {str(r.get("instance_id", "")) for r in existing_preds if r.get("instance_id")}
            log(f"[resume] Skipping {len(done_ids)} already-completed instance(s) in {out_path.name}.")

    work_root = Path(args.work_root).resolve()
    repos_root = work_root / "repos" / safe_model
    tasks_root = work_root / "tasks" / safe_model
    logs_root = out_path.parent / "logs" / safe_model
    tasks_root.mkdir(parents=True, exist_ok=True)
    logs_root.mkdir(parents=True, exist_ok=True)
    session_dir.mkdir(parents=True, exist_ok=True)

    repo_cache_dir = None if args.no_repo_cache else Path(args.repo_cache_dir).resolve()
    subprocess_env = build_subprocess_env(PROJECT_ROOT)

    wanted_ids: list[str] | None = None
    if args.instance_list_file:
        wanted_ids = load_instance_list_file(Path(args.instance_list_file).resolve())
    if args.instance_ids:
        wanted_ids = [*(wanted_ids or []), *args.instance_ids]

    log(f"Loading dataset: {args.dataset_name} [{args.split}] (offline={args.offline})")
    dataset = load_dataset(args.dataset_name, args.split, offline=args.offline)
    effective_limit = args.limit if (args.limit is not None or wanted_ids) else 3
    instances = select_instances(dataset, effective_limit, wanted_ids)
    pending = [ex for ex in instances if ex["instance_id"] not in done_ids]
    log(f"Selected: {len(instances)} | Already done: {len(done_ids)} | Pending: {len(pending)} | Variant: {args.model_name}")

    if not pending:
        log("Nothing pending to run.")
        return 0

    total_pending = len(pending)
    workers = max(1, min(args.workers, total_pending))
    progress = {"done": 0}
    progress_lock = threading.Lock()
    started_at = time.time()

    def _run_one(ex: dict[str, Any]) -> None:
        instance_id = ex["instance_id"]
        repo = ex["repo"]
        version = str(ex.get("version", ""))
        base_commit = ex["base_commit"]
        problem_statement = ex["problem_statement"]

        safe_name = safe_instance_dir_name(instance_id)
        session_id = f"swebench-{safe_model}-{safe_name}"
        trace_file = trace_dir / f"{safe_instance_dir_name(session_id)}.jsonl"
        repo_url = f"https://github.com/{repo}.git"
        repo_parent = repos_root / safe_name
        repo_dir = repo_parent / repo.split("/", 1)[1]
        task_file = tasks_root / f"{safe_name}.txt"
        agent_log = logs_root / f"{safe_name}.log"

        t0 = time.perf_counter()
        patch = ""
        returncode = 0
        error_detail = ""
        runtime_stats: dict[str, Any] = {}

        try:
            agent_prompt = build_agent_prompt(
                instance_id=instance_id,
                repo=repo,
                base_commit=base_commit,
                problem_statement=problem_statement,
                docker_sandbox=args.docker_sandbox,
            )
            task_file.write_text(agent_prompt, encoding="utf-8", newline="\n")

            if trace_file.exists():
                trace_file.unlink()

            docker_image = swebench_remote_image(instance_id) if args.docker_sandbox else ""
            if args.docker_sandbox and not args.dry_run:
                ensure_docker_image(docker_image, pull_if_missing=not args.no_docker_pull)

            clone_and_checkout(repo, repo_url, repo_dir, base_commit, repo_cache_dir=repo_cache_dir)

            values = {
                "workdir": shell_quote_arg(str(repo_dir)),
                "task_file": shell_quote_arg(str(task_file)),
                "instance_id": instance_id,
                "session_id": shell_quote_arg(session_id),
                "session_dir": shell_quote_arg(str(session_dir)),
                "docker_image": shell_quote_arg(docker_image),
                "repo": repo,
                "repo_url": repo_url,
                "base_commit": base_commit,
                "prompt": shell_quote_arg(agent_prompt),
            }
            agent_cmd = format_agent_command(args.agent_cmd, values)

            if args.dry_run:
                log(f"[dry-run] {instance_id}: {agent_cmd}")
                return

            log(f"[start] {args.model_name} | {instance_id} ({repo} {version} @ {base_commit[:8]})")
            result = run_agent_command(
                agent_cmd,
                cwd=repo_dir,
                timeout=args.agent_timeout or None,
                log_path=agent_log,
                env=subprocess_env,
                tee_stdout=False,
            )
            returncode = result.returncode
            if returncode != 0:
                err_tail = tail_text(result.stderr or result.stdout, max_lines=15)
                error_detail = f"exit_code={returncode}: {err_tail[-400:]}"
                if not args.continue_on_error:
                    raise subprocess.CalledProcessError(returncode, agent_cmd, output=result.stdout, stderr=result.stderr)
            elif uses_builtin_json_cli:
                parsed = _parse_json_output(result.stdout)
                if isinstance(parsed.get("runtime_stats"), dict):
                    runtime_stats = parsed["runtime_stats"]

            # Collect working-tree diff even if agent exited on timeout/max_turns (standard SWE-bench practice)
            if returncode == 0 or returncode == 124:
                patch = get_patch(repo_dir)

        except Exception as exc:
            returncode = returncode or 1
            error_detail = f"{type(exc).__name__}: {exc}"
            if not args.continue_on_error:
                raise
        finally:
            if not args.keep_workdirs and repo_parent.exists():
                try:
                    remove_tree(repo_parent)
                except PermissionError:
                    log(f"[warn] could not remove workdir: {repo_parent}")

        wall_ms = int((time.perf_counter() - t0) * 1000)
        trace_info = parse_trace_file(trace_file)
        if returncode == 124 and trace_info["final_status"] == "unknown":
            trace_info["final_status"] = "timeout"
        elif returncode != 0 and trace_info["final_status"] in {"unknown", "running"}:
            trace_info["final_status"] = "error"

        pred_row = {
            "instance_id": instance_id,
            "model_name_or_path": args.model_name,
            "model_patch": patch,
        }
        budget_stats = runtime_stats.get("token_budget") if isinstance(runtime_stats.get("token_budget"), dict) else {}
        use_budget_totals = bool(budget_stats) and int(budget_stats.get("total_tokens", 0) or 0) > 0
        raw_verifier = runtime_stats.get("verifier_summary") if isinstance(runtime_stats.get("verifier_summary"), dict) else None
        candidate_state = runtime_stats.get("candidate_state") if isinstance(runtime_stats.get("candidate_state"), dict) else None

        meta_row: dict[str, Any] = {
            "instance_id": instance_id,
            "variant": args.model_name,
            "repo": repo,
            "version": version,
            "base_commit": base_commit,
            "patch_chars": len(patch),
            "has_patch": bool(patch.strip()),
            "returncode": returncode,
            "wall_duration_ms": wall_ms,
            "duration_ms": trace_info["duration_ms"] or wall_ms,
            "final_status": trace_info["final_status"],
            "steps": int(budget_stats.get("steps", 0) or 0) if use_budget_totals else trace_info["steps"],
            "llm_calls": int(budget_stats.get("calls", 0) or 0) if use_budget_totals else trace_info["llm_calls"],
            "tool_calls": trace_info["tool_calls"],
            "failed_tool_calls": trace_info["failed_tool_calls"],
            "skipped_tool_calls": trace_info["skipped_tool_calls"],
            "input_tokens": int(budget_stats.get("input_tokens", 0) or 0) if use_budget_totals else trace_info["input_tokens"],
            "output_tokens": int(budget_stats.get("output_tokens", 0) or 0) if use_budget_totals else trace_info["output_tokens"],
            "total_tokens": int(budget_stats.get("total_tokens", 0) or 0) if use_budget_totals else trace_info["total_tokens"],
            "estimated_cost_usd": round(
                float(budget_stats.get("estimated_cost_usd", 0.0) or 0.0)
                if use_budget_totals
                else float(trace_info["estimated_cost_usd"]),
                8,
            ),
            "retry_attempts": trace_info["retry_attempts"],
            "fallbacks": trace_info["fallbacks"],
            "prunes_done": int(runtime_stats.get("prunes_done", 0) or 0),
            "pruned_tool_outputs": int(runtime_stats.get("pruned_tool_outputs", 0) or 0),
            "tokens_saved_by_prune": int(runtime_stats.get("tokens_saved_by_prune", 0) or 0),
            "compactions_done": int(runtime_stats.get("compactions_done", 0) or 0),
            "doom_loop_events": trace_info["doom_loop_events"],
            "disabled_tool_attempts": trace_info["disabled_tool_attempts"],
            "error_spans": trace_info["error_spans"],
            "tool_counts": trace_info["tool_counts"],
            "tool_errors": trace_info["tool_errors"],
            "error_detail": error_detail,
            "trace_path": str(trace_file),
            "log_path": str(agent_log),
        }
        if budget_stats.get("by_role"):
            meta_row["budget_by_role"] = budget_stats["by_role"]
        if candidate_state is not None:
            meta_row["candidate_state"] = candidate_state
        if raw_verifier is not None:
            pre_diff = str(raw_verifier.get("pre_verifier_diff", "") or "")
            meta_row["verifier_summary"] = {k: v for k, v in raw_verifier.items() if k != "pre_verifier_diff"}
            pre_row = {
                "instance_id": instance_id,
                "model_name_or_path": f"{args.model_name}__pre_verifier",
                "model_patch": pre_diff if raw_verifier.get("invoked") else patch,
            }
            write_jsonl_row(pre_verifier_out_path, pre_row)
        write_jsonl_row(out_path, pred_row)
        write_jsonl_row(meta_path, meta_row)

        with progress_lock:
            progress["done"] += 1
            done_n = progress["done"]
        log(
            f"[done {done_n}/{total_pending}] {args.model_name} | {instance_id} | "
            f"status={meta_row['final_status']} patch={len(patch)}B steps={meta_row['steps']} "
            f"tools={meta_row['tool_calls']}(err={meta_row['failed_tool_calls']}) "
            f"tokens={meta_row['total_tokens']} cost=${meta_row['estimated_cost_usd']:.4f} "
            f"wall={wall_ms/1000:.1f}s"
        )

    if workers == 1:
        for ex in pending:
            _run_one(ex)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_run_one, ex) for ex in pending]
            for future in as_completed(futures):
                future.result()

    elapsed = time.time() - started_at
    log("")
    if args.dry_run:
        log("Dry run complete; no predictions were written.")
    else:
        log(f"Wrote predictions: {out_path}")
        log(f"Wrote telemetry:   {meta_path}")
    log(f"Completed: {progress['done']}/{total_pending} pending in {elapsed:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

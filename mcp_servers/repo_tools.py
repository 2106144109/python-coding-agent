from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any


TOOLS: list[dict[str, Any]] = [
    {
        "name": "git_status",
        "description": "Show short git status and current branch for the workspace repository.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "git_diff",
        "description": "Inspect git diff for the workspace or a specific relative path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "staged": {"type": "boolean"},
                "stat_only": {"type": "boolean"},
            },
        },
    },
    {
        "name": "git_log",
        "description": "Show recent git commits in oneline format.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
        },
    },
    {
        "name": "run_unittest",
        "description": "Run Python unittest target (module/path) or discover tests under a directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Optional unittest module or test file path."},
                "start_dir": {"type": "string", "description": "Directory for discovery when target is omitted (default: tests)."},
                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 120},
            },
        },
    },
]

PROMPTS: list[dict[str, Any]] = [
    {
        "name": "review_diff",
        "description": "Inspect git_status and git_diff, then check for regressions and missing tests.",
    }
]

RESOURCES: list[dict[str, Any]] = [
    {
        "uri": "repo://status",
        "name": "Workspace Git Status",
        "mimeType": "text/plain",
    }
]


def _read_message() -> dict[str, Any] | None:
    headers: dict[str, str] = {}
    while True:
        line = sys.stdin.buffer.readline()
        if line == b"":
            return None
        stripped = line.strip()
        if not stripped:
            break
        key, _, value = stripped.partition(b":")
        headers[key.decode("ascii").lower()] = value.decode("ascii").strip()
    content_length = int(headers.get("content-length", "0") or "0")
    if content_length <= 0:
        return None
    body = sys.stdin.buffer.read(content_length)
    return json.loads(body.decode("utf-8"))


def _write_message(payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    sys.stdout.buffer.flush()


def _resolve_safe_relpath(workspace: Path, raw_path: str) -> str:
    candidate = (workspace / raw_path).resolve()
    ws_resolved = workspace.resolve()
    try:
        rel = candidate.relative_to(ws_resolved)
    except ValueError as exc:
        raise ValueError(f"path escapes workspace: {raw_path}") from exc
    return rel.as_posix()


def _run_cmd(cmd: list[str], cwd: Path, timeout: int = 30) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        combined = "\n".join(part for part in (completed.stdout.strip(), completed.stderr.strip()) if part)
        return completed.returncode, combined or "<empty>"
    except subprocess.TimeoutExpired:
        return 124, f"command timed out after {timeout}s"
    except FileNotFoundError as exc:
        return 127, str(exc)


def _dispatch_tool(workspace: Path, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "git_status":
        rc, out = _run_cmd(["git", "status", "--short", "--branch"], workspace)
        return {"content": [{"type": "text", "text": f"returncode: {rc}\n{out}"}], "isError": rc != 0}

    if name == "git_diff":
        cmd = ["git", "diff"]
        if arguments.get("staged"):
            cmd.append("--cached")
        if arguments.get("stat_only"):
            cmd.append("--stat")
        raw_path = str(arguments.get("path", "") or "").strip()
        if raw_path:
            cmd.extend(["--", _resolve_safe_relpath(workspace, raw_path)])
        rc, out = _run_cmd(cmd, workspace)
        return {"content": [{"type": "text", "text": f"returncode: {rc}\n{out}"}], "isError": rc != 0}

    if name == "git_log":
        limit = max(1, min(50, int(arguments.get("limit", 10) or 10)))
        cmd = ["git", "log", f"-n{limit}", "--oneline"]
        raw_path = str(arguments.get("path", "") or "").strip()
        if raw_path:
            cmd.extend(["--", _resolve_safe_relpath(workspace, raw_path)])
        rc, out = _run_cmd(cmd, workspace)
        return {"content": [{"type": "text", "text": f"returncode: {rc}\n{out}"}], "isError": rc != 0}

    if name == "run_unittest":
        timeout = max(1, min(120, int(arguments.get("timeout_seconds", 30) or 30)))
        target = str(arguments.get("target", "") or "").strip()
        if target:
            cmd = [sys.executable, "-m", "unittest", target, "-v"]
        else:
            start_dir = str(arguments.get("start_dir", "tests") or "tests").strip()
            safe_dir = _resolve_safe_relpath(workspace, start_dir)
            cmd = [sys.executable, "-m", "unittest", "discover", "-s", safe_dir, "-v"]
            if (workspace / safe_dir / "__init__.py").exists():
                cmd.extend(["-t", "."])
        rc, out = _run_cmd(cmd, workspace, timeout=timeout)
        return {"content": [{"type": "text", "text": f"returncode: {rc}\n{out}"}], "isError": rc != 0}

    raise ValueError(f"Unknown tool: {name}")


def serve(workspace: Path) -> None:
    while True:
        message = _read_message()
        if message is None:
            break
        request_id = message.get("id")
        method = message.get("method")
        params = message.get("params", {}) or {}
        if method == "notifications/initialized":
            continue
        try:
            if method == "initialize":
                result: dict[str, Any] = {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "repo-tools", "version": "0.1.0"},
                    "capabilities": {"tools": {}, "prompts": {}, "resources": {}},
                }
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "prompts/list":
                result = {"prompts": PROMPTS}
            elif method == "resources/list":
                result = {"resources": RESOURCES}
            elif method == "tools/call":
                name = str(params.get("name", ""))
                arguments = params.get("arguments", {}) or {}
                result = _dispatch_tool(workspace, name, arguments)
            else:
                _write_message({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
                continue
            _write_message({"jsonrpc": "2.0", "id": request_id, "result": result})
        except Exception as exc:
            _write_message({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": str(exc)}})


def main() -> None:
    parser = argparse.ArgumentParser(description="Stdio MCP server exposing safe Git and unittest repo tools.")
    parser.add_argument("--workspace", default=".", help="Workspace root directory.")
    args = parser.parse_args()
    serve(Path(args.workspace).resolve())


if __name__ == "__main__":
    main()

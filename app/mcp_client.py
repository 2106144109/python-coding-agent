from __future__ import annotations

import json
import os
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any

from app.config import MCPServerConfig


class MCPError(Exception):
    pass


class StdioMCPClient:
    def __init__(self, config: MCPServerConfig, workspace: Path) -> None:
        self.config = config
        self.workspace = workspace
        self._lock = threading.RLock()
        self._process: subprocess.Popen[bytes] | None = None
        self._initialized = False

#列出 MCP server 可用的工具。
    def list_tools(self) -> list[dict[str, Any]]:
        with self._lock:
            self._ensure_started()
            response = self._request("tools/list", {})
            tools = response.get("tools", [])
            return tools if isinstance(tools, list) else []

#列出 MCP server 可用的 prompts。
    def list_prompts(self) -> list[dict[str, Any]]:
        with self._lock:
            self._ensure_started()
            response = self._request("prompts/list", {})
            prompts = response.get("prompts", [])
            return prompts if isinstance(prompts, list) else []

#列出 MCP server 可用的资源。
    def list_resources(self) -> list[dict[str, Any]]:
        with self._lock:
            self._ensure_started()
            response = self._request("resources/list", {})
            resources = response.get("resources", [])
            return resources if isinstance(resources, list) else []

#调用 MCP server 的一个工具，并返回工具的输出结果。
    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._ensure_started()
            response = self._request("tools/call", {"name": name, "arguments": arguments})
            return response

#重启 MCP server 子进程，并重新完成初始化握手。
    def restart(self) -> None:
        with self._lock:
            self.close()
            self._initialized = False
            self._ensure_started()

#返回 MCP server 的当前状态，包括是否已启动、正在运行的子进程信息等。
    def status(self) -> dict[str, Any]:
        with self._lock:
            process = self._process
            return {
                "name": self.config.name,
                "command": self.config.command,
                "initialized": self._initialized,
                "running": bool(process is not None and process.poll() is None),
                "pid": process.pid if process is not None and process.poll() is None else None,
                "cwd": str(self._resolve_cwd()),
            }

    def close(self) -> None:
        with self._lock:
            if self._process is None:
                self._initialized = False
                return
            process = self._process
            self._process = None
            self._initialized = False
            try:
                if process.stdin is not None:
                    process.stdin.close()
                if process.stdout is not None:
                    process.stdout.close()
                if process.stderr is not None:
                    process.stderr.close()
                process.terminate()
            except Exception:
                pass
            try:
                process.wait(timeout=2)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
#确保 MCP server 子进程已经启动，并且完成 MCP 初始化握手。
    def _ensure_started(self) -> None:
        if self._process is not None and self._initialized:
            return
        env = os.environ.copy()
        env.update(self.config.env)
        cwd = self._resolve_cwd()
        self._process = subprocess.Popen(
            self.config.command,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self._request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "coding-agent", "version": "0.1.0"}})
        self._notify("notifications/initialized", {})
        self._initialized = True

    def _resolve_cwd(self) -> Path:
        if not self.config.cwd:
            return self.workspace
        candidate = Path(self.config.cwd)
        return candidate.resolve() if candidate.is_absolute() else (self.workspace / candidate).resolve()

#向 MCP server 发送一个 JSON-RPC 请求，等待响应，并返回响应里的 result。
    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        process = self._require_process()
        request_id = uuid.uuid4().hex
        message = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        self._write_message(process, message)
        response = self._read_message(process)
        if response.get("id") != request_id:
            raise MCPError(f"Unexpected MCP response id for {method}")
        if "error" in response:
            raise MCPError(str(response["error"]))
        result = response.get("result", {})
        return result if isinstance(result, dict) else {"content": result}

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        process = self._require_process()
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        self._write_message(process, message)

    def _write_message(self, process: subprocess.Popen[bytes], message: dict[str, Any]) -> None:
        if process.stdin is None:
            raise MCPError("MCP process stdin is unavailable")
        body = json.dumps(message).encode("utf-8")
        process.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        process.stdin.flush()

    def _read_message(self, process: subprocess.Popen[bytes]) -> dict[str, Any]:
        if process.stdout is None:
            raise MCPError("MCP process stdout is unavailable")
        headers: dict[str, str] = {}
        while True:
            line = process.stdout.readline()
            if line == b"":
                stderr = process.stderr.read().decode("utf-8", errors="replace") if process.stderr is not None else ""
                raise MCPError(f"MCP server exited unexpectedly. {stderr.strip()}")
            stripped = line.strip()
            if not stripped:
                break
            key, _, value = stripped.partition(b":")
            headers[key.decode("ascii").lower()] = value.decode("ascii").strip()
        content_length = int(headers.get("content-length", "0") or "0")
        if content_length <= 0:
            raise MCPError("Invalid MCP content length")
        body = process.stdout.read(content_length)
        return json.loads(body.decode("utf-8"))

    def _require_process(self) -> subprocess.Popen[bytes]:
        if self._process is None:
            raise MCPError("MCP process is not started")
        return self._process

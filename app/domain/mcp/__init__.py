from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel

from app.config import MCPServerConfig
from app.mcp_client import MCPError, StdioMCPClient


class MCPServerStatus(BaseModel):
    name: str
    command: list[str]
    cwd: str
    initialized: bool
    running: bool
    pid: int | None = None
    connected: bool
    error: str | None = None
    tool_count: int = 0
    prompt_count: int = 0
    resource_count: int = 0


class MCPManager:
    def __init__(self, configs: list[MCPServerConfig], workspace: Path) -> None:
        self.workspace = workspace
        self._configs = {item.name: item for item in configs}
        self._clients = {name: StdioMCPClient(config, workspace) for name, config in self._configs.items()}
        self._errors: dict[str, str | None] = {name: None for name in self._configs}

    def list_status(self) -> list[MCPServerStatus]:
        result: list[MCPServerStatus] = []
        for name in sorted(self._clients):
            result.append(self._status_for(name))
        return result

    def connect(self, name: str) -> MCPServerStatus:
        client = self._require_client(name)
        try:
            tool_count = len(client.list_tools())
            prompt_count = len(client.list_prompts())
            resource_count = len(client.list_resources())
            self._errors[name] = None
            base = client.status()
            return MCPServerStatus(
                **base,
                connected=True,
                error=None,
                tool_count=tool_count,
                prompt_count=prompt_count,
                resource_count=resource_count,
            )
        except Exception as exc:
            self._errors[name] = str(exc)
            base = client.status()
            return MCPServerStatus(**base, connected=False, error=str(exc), tool_count=0, prompt_count=0, resource_count=0)

    def disconnect(self, name: str) -> MCPServerStatus:
        client = self._require_client(name)
        client.close()
        self._errors[name] = None
        base = client.status()
        return MCPServerStatus(**base, connected=False, error=None, tool_count=0, prompt_count=0, resource_count=0)

    def restart(self, name: str) -> MCPServerStatus:
        client = self._require_client(name)
        try:
            client.restart()
            return self.connect(name)
        except Exception as exc:
            self._errors[name] = str(exc)
            base = client.status()
            return MCPServerStatus(**base, connected=False, error=str(exc), tool_count=0, prompt_count=0, resource_count=0)

    def list_tools(self, name: str) -> list[dict[str, Any]]:
        return self._require_client(name).list_tools()

    def list_prompts(self, name: str) -> list[dict[str, Any]]:
        return self._require_client(name).list_prompts()

    def list_resources(self, name: str) -> list[dict[str, Any]]:
        return self._require_client(name).list_resources()

    def _status_for(self, name: str) -> MCPServerStatus:
        client = self._require_client(name)
        base = client.status()
        error = self._errors.get(name)
        connected = bool(base["running"] and base["initialized"] and not error)
        tool_count = prompt_count = resource_count = 0
        if connected:
            try:
                tool_count = len(client.list_tools())
                prompt_count = len(client.list_prompts())
                resource_count = len(client.list_resources())
            except Exception as exc:
                error = str(exc)
                self._errors[name] = error
                connected = False
        return MCPServerStatus(
            **base,
            connected=connected,
            error=error,
            tool_count=tool_count,
            prompt_count=prompt_count,
            resource_count=resource_count,
        )

    def _require_client(self, name: str) -> StdioMCPClient:
        client = self._clients.get(name)
        if client is None:
            raise KeyError(f"Unknown MCP server: {name}")
        return client

    def close(self) -> None:
        for client in self._clients.values():
            client.close()


def build_mcp_manager(configs: list[MCPServerConfig], workspace: Path) -> MCPManager:
    return MCPManager(configs, workspace)

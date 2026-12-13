from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from app.config import CustomToolConfig, ToolResult
from app.tool_context import ToolContext
from app.domain.tool.definitions import ToolDefinition


class ExternalCommandTool(ToolDefinition):
    def __init__(self, config: CustomToolConfig, workspace: Path) -> None:
        self.config = config
        self.workspace = workspace
        self.name = config.name
        self.description = config.description
        self.parameters = config.parameters

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        payload = {
            "arguments": arguments,
            "context": {
                "session_id": context.session_id,
                "agent_name": context.agent_name,
                "session_mode": context.session_mode,
                "workspace": str(context.workspace),
            },
        }
        env = os.environ.copy()
        env.update(self.config.env)
        if self.config.passthrough_workspace:
            env["CODING_AGENT_WORKSPACE"] = str(context.workspace)
        cwd = self._resolve_cwd()
        completed = subprocess.run(
            self.config.command,
            cwd=str(cwd),
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self.config.timeout_seconds,
            env=env,
        )
        stdout = completed.stdout.strip()
        stderr = completed.stderr.strip()
        if stdout:
            try:
                parsed = json.loads(stdout)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                return ToolResult(
                    tool=self.name,
                    ok=bool(parsed.get("ok", completed.returncode == 0)),
                    content=str(parsed.get("content", "")),
                    metadata=self._result_metadata(context, parsed.get("metadata"), stderr, completed.returncode),
                )
        content = stdout or stderr or "<empty>"
        return ToolResult(
            tool=self.name,
            ok=completed.returncode == 0,
            content=context.truncate_output(self.name, content),
            metadata=self._result_metadata(context, None, stderr, completed.returncode),
        )

    def _resolve_cwd(self) -> Path:
        if not self.config.cwd:
            return self.workspace
        candidate = Path(self.config.cwd)
        return candidate.resolve() if candidate.is_absolute() else (self.workspace / candidate).resolve()

    def _result_metadata(
        self,
        context: ToolContext,
        metadata: object,
        stderr: str,
        returncode: int,
    ) -> dict[str, object]:
        result = dict(context.metadata)
        result["returncode"] = returncode
        if stderr:
            result["stderr"] = context.truncate_output(self.name, stderr)
        if isinstance(metadata, dict):
            result.update(metadata)
        return result

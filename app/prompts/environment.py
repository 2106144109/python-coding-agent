from __future__ import annotations

import os
import platform
import subprocess
from datetime import datetime
from pathlib import Path

from app.agents import get_agent_profile
from app.config import AgentConfig, PromptContext


def build_environment_prompt(config: AgentConfig, context: PromptContext) -> str:
    workspace = config.resolved_workspace
    profile = get_agent_profile(config, context.agent_name)
    shell_line = (
        f"Shell sandbox: docker (image={config.sandbox.docker_image}, workdir={config.sandbox.workspace_mount}, shell={config.sandbox.shell_executable})"
        if config.sandbox.backend == "docker"
        else "Python shell: powershell"
    )
    lines = [
        "<environment>",
        f"Model: {profile.model_name or config.model_name}",
        f"Agent: {context.agent_name}",
        f"Session mode: {context.session_mode}",
        f"Session ID: {context.session_id}",
        f"Working directory: {workspace}",
        f"Platform: {platform.system()} {platform.release()}",
        shell_line,
        f"Date: {datetime.now().strftime('%Y-%m-%d')}",
        f"Is git repo: {'yes' if _is_git_repo(workspace) else 'no'}",
        f"Confirm policy: {context.confirm_policy}",
        f"Agent options: {profile.options}",
        "</environment>",
    ]
    if config.include_workspace_tree:
        lines.extend(_workspace_tree_block(workspace, config.max_workspace_tree_entries))
    return "\n".join(lines)


def _is_git_repo(workspace: Path) -> bool:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:
        return False
    return completed.returncode == 0 and completed.stdout.strip() == "true"


def _workspace_tree_block(workspace: Path, limit: int) -> list[str]:
    lines = ["<workspace_tree>"]
    count = 0
    for path in sorted(workspace.rglob("*")):
        if count >= limit:
            lines.append("...truncated...")
            break
        if any(part in {".git", ".agent_sessions", "__pycache__"} for part in path.parts):
            continue
        rel = path.relative_to(workspace)
        suffix = "/" if path.is_dir() else ""
        lines.append(str(rel).replace(os.sep, "/") + suffix)
        count += 1
    lines.append("</workspace_tree>")
    return lines

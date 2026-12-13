from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agent import CodingAgent
from app.config import AgentConfig
from app.message_v2 import AssistantMessage, ToolPart, ToolStateCompleted


def main() -> None:
    workspace = Path(tempfile.mkdtemp(prefix="coding-agent-provider-smoke-"))
    try:
        _seed_workspace(workspace)
        config = AgentConfig.load(
            overrides={
                "WORKSPACE_DIR": workspace,
                "SESSION_DIR": ".agent_sessions",
            }
        )
        _validate_provider_config(config)
        _run_plan_smoke(config)
        _run_edit_smoke(config)
        print("Provider smoke test passed.")
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def _run_plan_smoke(config: AgentConfig) -> None:
    agent = CodingAgent(config, confirm_policy="never", session_mode="plan")
    session_id = "provider-smoke-plan"
    result = agent.run(
        'Read README.md and answer with one sentence that includes the exact title "Python Coding Agent". Do not edit files.',
        session_id=session_id,
        stream=False,
    )
    info = agent.get_session_info(session_id)
    record = agent.sessions.load_record(session_id)
    _assert("Python Coding Agent" in result, "plan smoke did not mention the expected project title")
    _assert(info.usage is not None and info.usage.calls >= 1, "plan smoke did not persist usage metrics")
    _assert("apply_patch" not in _tool_names(record), "plan smoke unexpectedly wrote files")


def _run_edit_smoke(config: AgentConfig) -> None:
    agent = CodingAgent(config, confirm_policy="never", session_mode="build")
    session_id = "provider-smoke-edit"
    before = (config.resolved_workspace / "README.md").read_text(encoding="utf-8")
    result = agent.run(
        "Read README.md and make one small wording improvement to the second paragraph. Use preview_patch before apply_patch, then briefly confirm the change.",
        session_id=session_id,
        stream=False,
    )
    info = agent.get_session_info(session_id)
    record = agent.sessions.load_record(session_id)
    after = (config.resolved_workspace / "README.md").read_text(encoding="utf-8")
    tools = _tool_names(record)
    _assert(after != before, "edit smoke did not modify README.md")
    _assert("preview_patch" in tools, "edit smoke did not preview a patch")
    _assert("apply_patch" in tools, "edit smoke did not apply a patch")
    _assert(info.usage is not None and info.usage.total_tokens > 0, "edit smoke did not persist usage metrics")
    _assert(result.strip(), "edit smoke returned an empty final response")


def _seed_workspace(workspace: Path) -> None:
    (workspace / "README.md").write_text(
        "\n".join(
            [
                "# Python Coding Agent",
                "",
                "This workspace now contains a minimal Python coding agent inspired by terminal-first agents such as `opencode`.",
                "",
                "It supports read-only planning, patch previews, tool execution, and persistent sessions.",
            ]
        ),
        encoding="utf-8",
    )


def _validate_provider_config(config: AgentConfig) -> None:
    if not config.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY is not set. Put it in .env or export it in the shell before running the provider smoke test.")
    if not config.model_name:
        raise RuntimeError("MODEL_NAME is not set.")


def _tool_names(record) -> list[str]:
    names: list[str] = []
    for message in record.messages:
        if not isinstance(message, AssistantMessage):
            continue
        for part in message.parts:
            if isinstance(part, ToolPart) and isinstance(part.state, ToolStateCompleted):
                names.append(part.tool)
    return names


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


if __name__ == "__main__":
    main()

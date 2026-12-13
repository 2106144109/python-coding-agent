from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agent import CodingAgent
from app.config import AgentConfig
from app.message_v2 import AssistantMessage, ToolPart, ToolStateCompleted


class FakeLLMClient:
    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self.calls = 0

    def complete(
        self,
        system_parts: list[str],
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        agent_profile,
        stream: bool = False,
        on_text_delta=None,
        tool_choice: str = "auto",
    ) -> dict[str, object]:
        self.calls += 1
        usage = {
            "input_tokens": 100 + self.calls,
            "output_tokens": 20 + self.calls,
            "total_tokens": 120 + self.calls * 2,
            "latency_ms": 40 + self.calls,
            "estimated_cost_usd": round(0.00012 * self.calls, 8),
            "model_name": agent_profile.model_name or self.config.model_name,
            "provider_family": "openai",
        }
        request = self._latest_user_text(messages)
        tool_payloads = self._tool_payloads(messages)

        if request == "Inspect this repo and explain what the config loader does.":
            if not tool_payloads:
                return {
                    "mode": "tool",
                    "tool_call_id": "call_plan_readme",
                    "tool_name": "read_file",
                    "tool_arguments": {"path": "README.md"},
                    "message": "Inspecting the repository before answering.",
                    "usage": usage,
                }
            return {
                "mode": "final",
                "message": "The config loader is documented in README.md and reads settings from .env before the agent starts.",
                "usage": usage,
            }

        if request == "Read README.md and make one small wording improvement.":
            if self._first_tool_payload(tool_payloads, "read_file") is None:
                return {
                    "mode": "tool",
                    "tool_call_id": "call_edit_read",
                    "tool_name": "read_file",
                    "tool_arguments": {"path": "README.md"},
                    "message": "Reading README.md before proposing a wording update.",
                    "usage": usage,
                }
            evidence_calls = [p for p in tool_payloads if p.get("tool") == "update_evidence" and p.get("ok") is True]
            if len(evidence_calls) == 0:
                return {
                    "mode": "tool",
                    "tool_call_id": "call_edit_evidence_propose",
                    "tool_name": "update_evidence",
                    "tool_arguments": {
                        "phase": "propose_patch",
                        "candidate_files": ["README.md"],
                        "candidate_symbols": ["README.md"],
                        "root_cause": "The introductory sentence in README.md can be tightened.",
                        "confidence": 0.95,
                        "verification_plan": ["Re-read README.md to verify the wording update."],
                        "patch_plan": "Append tighter local workflow focus to README.md.",
                    },
                    "message": "Recording localization evidence before previewing patch.",
                    "usage": usage,
                }
            preview = self._first_tool_payload(tool_payloads, "preview_patch")
            if preview is None:
                return {
                    "mode": "tool",
                    "tool_call_id": "call_edit_preview",
                    "tool_name": "preview_patch",
                    "tool_arguments": {
                        "path": "README.md",
                        "old_text": "This workspace now contains a minimal Python coding agent inspired by terminal-first agents such as `opencode`.",
                        "new_text": "This workspace now contains a minimal Python coding agent inspired by terminal-first agents such as `opencode`, with a tighter local workflow focus.",
                    },
                    "message": "Preparing a small wording update.",
                    "usage": usage,
                }
            if len(evidence_calls) == 1:
                return {
                    "mode": "tool",
                    "tool_call_id": "call_edit_evidence_apply",
                    "tool_name": "update_evidence",
                    "tool_arguments": {"phase": "apply_patch"},
                    "message": "Advancing evidence phase to apply_patch.",
                    "usage": usage,
                }
            if self._first_tool_payload(tool_payloads, "apply_patch") is None:
                return {
                    "mode": "tool",
                    "tool_call_id": "call_edit_apply",
                    "tool_name": "apply_patch",
                    "tool_arguments": {"patch_id": preview["metadata"]["patch_id"]},
                    "message": "Applying the approved patch.",
                    "usage": usage,
                }
            if len(evidence_calls) == 2:
                return {
                    "mode": "tool",
                    "tool_call_id": "call_edit_evidence_done",
                    "tool_name": "update_evidence",
                    "tool_arguments": {
                        "phase": "done",
                        "validation_summary": "Verified README.md contains the updated wording.",
                    },
                    "message": "Recording validation completion.",
                    "usage": usage,
                }
            return {
                "mode": "final",
                "message": "README.md now has a small wording improvement.",
                "usage": usage,
            }

        if request == "Inspect the codebase and, if useful, delegate focused exploration to a subagent before answering.":
            if not tool_payloads:
                return {
                    "mode": "tool",
                    "tool_call_id": "call_task_delegate",
                    "tool_name": "task",
                    "tool_arguments": {
                        "description": "Explore the repository structure",
                        "prompt": "Summarize the repository structure and key modules.",
                        "subagent_type": "explore",
                    },
                    "message": "Delegating focused exploration.",
                    "usage": usage,
                }
            task_payload = self._first_tool_payload(tool_payloads, "task")
            task_result = task_payload["content"] if task_payload is not None else ""
            return {
                "mode": "final",
                "message": f"Delegation completed.\n\n{task_result}",
                "usage": usage,
            }

        if request == "Summarize the repository structure and key modules.":
            return {
                "mode": "final",
                "message": "The repository contains a CLI entrypoint, agent runtime modules, and tests for sessions and permissions.",
                "usage": usage,
            }

        if request == "Use any relevant skill and inspect this repo.":
            if not tool_payloads:
                return {
                    "mode": "tool",
                    "tool_call_id": "call_skill_load",
                    "tool_name": "skill",
                    "tool_arguments": {"name": "demo-skill"},
                    "message": "Loading the relevant skill first.",
                    "usage": usage,
                }
            skill_payload = self._first_tool_payload(tool_payloads, "skill")
            return {
                "mode": "final",
                "message": f"Loaded the skill successfully.\n\n{skill_payload['content']}",
                "usage": usage,
            }

        return {"mode": "final", "message": "No scripted response matched this request.", "usage": usage}

    def _latest_user_text(self, messages: list[dict[str, object]]) -> str:
        for message in reversed(messages):
            if message.get("role") == "user":
                return str(message.get("content", "")).strip()
        return ""

    def _tool_payloads(self, messages: list[dict[str, object]]) -> list[dict[str, object]]:
        payloads: list[dict[str, object]] = []
        for message in messages:
            if message.get("role") != "tool":
                continue
            try:
                payload = json.loads(str(message.get("content", "{}")))
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                payloads.append(payload)
        return payloads

    def _first_tool_payload(self, payloads: list[dict[str, object]], tool_name: str) -> dict[str, object] | None:
        for payload in payloads:
            if payload.get("tool") == tool_name and payload.get("ok") is True:
                return payload
        return None


def main() -> None:
    workspace = Path(tempfile.mkdtemp(prefix="coding-agent-e2e-"))
    try:
        _seed_workspace(workspace)
        with patch("app.agent.LLMClient", FakeLLMClient):
            _run_plan_scenario(workspace)
            _run_edit_scenario(workspace)
            _run_task_scenario(workspace)
            _run_skill_scenario(workspace)
        print("All E2E regression scenarios passed.")
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def _seed_workspace(workspace: Path) -> None:
    (workspace / "README.md").write_text(
        "\n".join(
            [
                "# Python Coding Agent",
                "",
                "This workspace now contains a minimal Python coding agent inspired by terminal-first agents such as `opencode`.",
            ]
        ),
        encoding="utf-8",
    )
    (workspace / "skills" / "demo").mkdir(parents=True, exist_ok=True)
    (workspace / "skills" / "demo" / "SKILL.md").write_text(
        "\n".join(
            [
                "---",
                "name: demo-skill",
                "description: Demo workflow for repository inspection.",
                "---",
                "",
                "Always inspect README.md before making repository-wide claims.",
            ]
        ),
        encoding="utf-8",
    )


def _new_agent(workspace: Path, mode: str, confirm_policy: str = "never") -> CodingAgent:
    config = AgentConfig(
        OPENAI_API_KEY="test-key",
        WORKSPACE_DIR=workspace,
        SESSION_DIR=".agent_sessions",
    )
    return CodingAgent(config, confirm_policy=confirm_policy, session_mode=mode)


def _run_plan_scenario(workspace: Path) -> None:
    agent = _new_agent(workspace, mode="plan")
    session_id = "e2e-plan"
    result = agent.run("Inspect this repo and explain what the config loader does.", session_id=session_id, stream=False)
    record = agent.sessions.load_record(session_id)
    _assert(record.info.mode == "plan", "plan mode should be persisted on the session")
    _assert("README.md" in result, "plan scenario should reference repository files")
    _assert(record.info.usage is not None and record.info.usage.calls >= 2, "plan scenario should aggregate usage metrics")
    tool_names = _tool_names(record)
    _assert("read_file" in tool_names, "plan scenario should perform a read-only inspection")
    _assert("write_file" not in tool_names and "apply_patch" not in tool_names, "plan scenario must not perform writes")


def _run_edit_scenario(workspace: Path) -> None:
    agent = _new_agent(workspace, mode="build")
    session_id = "e2e-edit"
    agent.run("Read README.md and make one small wording improvement.", session_id=session_id, stream=False)
    record = agent.sessions.load_record(session_id)
    readme = (workspace / "README.md").read_text(encoding="utf-8")
    _assert("tighter local workflow focus" in readme, "edit scenario should update README.md")
    tool_names = _tool_names(record)
    _assert("preview_patch" in tool_names, "edit scenario should preview a patch")
    _assert("apply_patch" in tool_names, "edit scenario should apply the patch")
    _assert(record.info.usage is not None and record.info.usage.total_tokens > 0, "edit scenario should persist session usage")


def _run_task_scenario(workspace: Path) -> None:
    agent = _new_agent(workspace, mode="build")
    session_id = "e2e-task"
    result = agent.run(
        "Inspect the codebase and, if useful, delegate focused exploration to a subagent before answering.",
        session_id=session_id,
        stream=False,
    )
    record = agent.sessions.load_record(session_id)
    _assert("task_id:" in result, "task scenario should expose the delegated task id")
    children = agent.sessions.list_children(session_id)
    _assert(len(children) == 1, "task scenario should create exactly one child session")
    child = agent.sessions.load_record(children[0].id)
    _assert(child.info.parent_session_id == session_id, "child session should point back to the parent session")
    _assert(child.info.usage is not None and child.info.usage.calls >= 1, "child session should also persist usage")
    _assert("task" in _tool_names(record), "task scenario should use the task tool")


def _run_skill_scenario(workspace: Path) -> None:
    agent = _new_agent(workspace, mode="build")
    session_id = "e2e-skill"
    result = agent.run("Use any relevant skill and inspect this repo.", session_id=session_id, stream=False)
    record = agent.sessions.load_record(session_id)
    _assert("<skill_content name=\"demo-skill\">" in result, "skill scenario should surface the loaded skill content")
    _assert("skill" in _tool_names(record), "skill scenario should call the skill tool")
    _assert(record.info.usage is not None and record.info.usage.latency_ms > 0, "skill scenario should persist latency metrics")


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

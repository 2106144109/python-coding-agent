from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.config import AgentConfig


class PermissionRule(BaseModel):
    permission: str
    action: Literal["allow", "ask", "deny"]
    pattern: str = "*"
    subject_type: Literal["command", "path", "subagent", "tool", "skill", "generic"] = "generic"
    reason: str | None = None


class AgentProfile(BaseModel):
    name: str
    prompt: str | None = None
    description: str = ""
    mode: Literal["primary", "subagent", "all"] = "primary"
    max_steps: int | None = None
    visible_tools: list[str] | None = None
    model_name: str | None = None
    openai_base_url: str | None = None
    options: dict[str, object] = Field(default_factory=dict)
    permission_rules: list[PermissionRule] = Field(default_factory=list)


DEFAULT_AGENT_PROFILES: dict[str, AgentProfile] = {
    "build": AgentProfile(
        name="build",
        description="Default implementation agent.",
        mode="primary",
        prompt="\n".join(
            [
                "You are in build mode.",
                "Inspect files before changing them.",
                "Use the staged workflow: localize -> propose_patch -> apply_patch -> validate -> done.",
                "During localize on an unfamiliar codebase, prefer repo_map or code_search to find target files and line ranges first, then use read_file with start_line/end_line instead of dumping huge files whole.",
                "Before any code edit, first locate the specific file, identify at least one concrete symbol, state a root-cause hypothesis, and record a verification plan.",
                "Use update_evidence to move through the runtime phases. Do not skip phases.",
                "Do not edit code while evidence is incomplete, confidence is below 0.7, or patch_plan is missing.",
                "For partial edits, call preview_patch during propose_patch, then move to apply_patch and call apply_patch with the returned patch_id.",
                "After any successful write or patch, validation is mandatory. Inspect the changed files or run verification commands, then update evidence to done with a validation summary before giving the final answer.",
                "Use write_file only for full-file replacement.",
                "Use task to delegate focused read-only localization to `explore` or independent post-edit review/test verification to `verifier`.",
                "Never request destructive shell commands.",
                "Keep responses concise and directly useful.",
                "You may issue multiple read-only tool calls in parallel for faster exploration, while keeping mutating edits sequential.",
            ]
        ),
        visible_tools=[
            "run_shell",
            "read_file",
            "grep",
            "glob",
            "ls",
            "repo_map",
            "code_search",
            "batch",
            "update_evidence",
            "preview_patch",
            "write_file",
            "apply_patch",
            "revert_patch",
            "task",
            "skill",
            "memory_read",
            "memory_write",
        ],
        options={"temperature": 0.2},
    ),
    "plan": AgentProfile(
        name="plan",
        description="Planning agent for read-only analysis.",
        mode="primary",
        prompt="\n".join(
            [
                "You are in plan mode.",
                "Focus on analysis, constraints, and execution steps.",
                "Do not propose blind edits before inspecting the relevant files.",
                "Do not use write-oriented tools while planning.",
                "If you collect evidence, keep it in the localize phase and do not attempt patch planning or validation in plan mode.",
                "Use task only when a specialized read-heavy subagent would materially help.",
            ]
        ),
        visible_tools=["run_shell", "read_file", "grep", "glob", "ls", "repo_map", "code_search", "update_evidence", "task", "skill"],
        options={"temperature": 0.1},
        permission_rules=[
            PermissionRule(permission="write_file", action="deny"),
            PermissionRule(permission="preview_patch", action="deny"),
            PermissionRule(permission="apply_patch", action="deny"),
        ],
    ),
    "explore": AgentProfile(
        name="explore",
        description="Exploration agent for codebase search and inspection.",
        mode="subagent",
        prompt="\n".join(
            [
                "You are in explore mode.",
                "Search broadly, read selectively, and summarize findings clearly.",
                "Prefer repo_map and code_search to pinpoint candidate symbols and line ranges, then read targeted line slices with read_file.",
                "Avoid making changes unless the user explicitly asks for implementation.",
                "Your job is to strengthen localization evidence, not to edit files.",
            ]
        ),
        visible_tools=["run_shell", "read_file", "grep", "glob", "ls", "repo_map", "code_search", "update_evidence", "skill"],
        options={"temperature": 0.1},
        permission_rules=[
            PermissionRule(permission="write_file", action="deny"),
            PermissionRule(permission="preview_patch", action="deny"),
            PermissionRule(permission="apply_patch", action="deny"),
            PermissionRule(permission="task", action="deny"),
        ],
    ),
    "verifier": AgentProfile(
        name="verifier",
        description="Independent read-only verification agent for reviewing diffs, testing edge cases, and auditing failure evidence.",
        mode="subagent",
        prompt="\n".join(
            [
                "You are an independent read-only Verifier Agent.",
                "You operate in a fresh, isolated context without the Builder's reasoning history.",
                "Your sole mission is to find bugs, missing edge cases, regressions, weakened tests, or incomplete fixes in the candidate patch.",
                "Perform all 5 checks: (1) requirement consistency, (2) independent boundary/negative tests, (3) regression verification, (4) historical failure evidence review, and (5) cross-file/module fix completeness.",
                "STRICT RULES:",
                "- NEVER modify repository source files or apply/revert patches.",
                "- NEVER access official hidden tests or gold patches.",
                "- NEVER pipe test commands through `tail`/`head` that mask non-zero exit codes.",
                "- Only return verdict FAIL when backed by reproducible failure evidence (a failing command/assertion or concrete source-line specification conflict); otherwise return PASS or UNCERTAIN.",
                "- Finish with a single valid JSON object containing verdict (PASS|FAIL|UNCERTAIN), failure_type, evidence, failed_test, suggestion, checks, and dismissed_failure_ids.",
            ]
        ),
        visible_tools=["run_shell", "read_file", "grep", "glob", "ls", "repo_map", "code_search", "update_evidence", "memory_read", "skill"],
        options={"temperature": 0.1},
        permission_rules=[
            PermissionRule(permission="write_file", action="deny"),
            PermissionRule(permission="edit", action="deny"),
            PermissionRule(permission="multiedit", action="deny"),
            PermissionRule(permission="preview_patch", action="deny"),
            PermissionRule(permission="apply_patch", action="deny"),
            PermissionRule(permission="revert_patch", action="deny"),
            PermissionRule(permission="task", action="deny"),
        ],
    ),
}


def get_agent_profile(config: AgentConfig, name: str) -> AgentProfile:
    profiles = load_agent_profiles(config)
    return profiles.get(name, AgentProfile(name=name))


def load_agent_profiles(config: AgentConfig) -> dict[str, AgentProfile]:
    profiles = {name: profile.model_copy(deep=True) for name, profile in DEFAULT_AGENT_PROFILES.items()}
    if config.project_agents:
        for name, payload in config.project_agents.items():
            merged = _merge_profile_payload(profiles.get(name), name, payload)
            profiles[name] = merged
    for source in _load_external_profile_objects(config):
        for name, payload in source.items():
            merged = _merge_profile_payload(profiles.get(name), name, payload)
            profiles[name] = merged
    if config.global_permission_rules:
        shared_rules = [PermissionRule.model_validate(item) for item in config.global_permission_rules]
        for profile in profiles.values():
            profile.permission_rules = [*shared_rules, *profile.permission_rules]
    return profiles


def list_subagent_profiles(config: AgentConfig) -> list[AgentProfile]:
    return [
        profile
        for profile in load_agent_profiles(config).values()
        if profile.mode in {"subagent", "all"}
    ]


def _load_external_profile_objects(config: AgentConfig) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    profile_file = config.resolved_agent_profile_file
    if profile_file and profile_file.exists() and profile_file.is_file():
        try:
            content = profile_file.read_text(encoding="utf-8")
        except OSError:
            content = ""
        parsed = _parse_profile_json(content)
        if parsed:
            results.append(parsed)
    agents_md = _find_agents_markdown(config.resolved_workspace)
    if agents_md and agents_md.exists():
        parsed = _parse_agents_markdown(agents_md.read_text(encoding="utf-8"))
        if parsed:
            results.append(parsed)
    return results


def _merge_profile_payload(base: AgentProfile | None, name: str, payload: dict[str, Any]) -> AgentProfile:
    seed = base.model_dump() if base else {"name": name}
    merged = {**seed, **payload, "name": payload.get("name", name)}
    if "options" in payload and base:
        merged["options"] = {**base.options, **payload.get("options", {})}
    if "permission_rules" not in payload and base:
        merged["permission_rules"] = base.permission_rules
    return AgentProfile.model_validate(merged)


def _parse_profile_json(content: str) -> dict[str, Any]:
    try:
        raw = json.loads(content)
    except json.JSONDecodeError:
        return {}
    return _normalize_profile_mapping(raw)


def _parse_agents_markdown(content: str) -> dict[str, Any]:
    match = re.search(r"```[^\n]*agent-profiles[^\n]*\n(.*?)\n```", content, re.DOTALL | re.IGNORECASE)
    if not match:
        return {}
    return _parse_profile_json(match.group(1))


def _normalize_profile_mapping(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict) and "agents" in raw:
        raw = raw["agents"]
    if isinstance(raw, list):
        result: dict[str, Any] = {}
        for item in raw:
            if not isinstance(item, dict) or "name" not in item:
                continue
            result[str(item["name"])] = item
        return result
    if isinstance(raw, dict):
        return {str(key): value for key, value in raw.items() if isinstance(value, dict)}
    return {}


def _find_agents_markdown(workspace: Path) -> Path | None:
    for current in [workspace, *workspace.parents]:
        candidate = current / "AGENTS.md"
        if candidate.exists() and candidate.is_file():
            return candidate
    return None

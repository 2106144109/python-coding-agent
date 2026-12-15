from __future__ import annotations

import difflib
import fnmatch
import hashlib
import html
import json
import os
import re
import subprocess
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from app.agents import AgentProfile, get_agent_profile, list_subagent_profiles
from app.config import AgentConfig
from app.config import AppliedPatch, EvidenceState, MCPServerConfig, PendingPatch, RunResult, ToolResult
from app.mcp_client import MCPError, StdioMCPClient
from app.domain.permission import PermissionError, WorkspaceGuard
from app.domain.sandbox import build_command_executor
from app.domain.task import TaskStore
from app.skills import SkillRegistry
from app.tool_context import ToolContext

if TYPE_CHECKING:
    from app.domain.plugin import PluginManager, PluginToolSpec


class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, Any]
    concurrency_safe: bool = False

    def spec(self) -> dict[str, object]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        raise NotImplementedError


class TaskTool(ToolDefinition):
    name = "task"
    parameters = {
        "type": "object",
        "properties": {
            "description": {"type": "string"},
            "prompt": {"type": "string"},
            "subagent_type": {"type": "string"},
            "task_id": {"type": "string"},
        },
        "required": ["description", "prompt", "subagent_type"],
    }

    def __init__(self, config: AgentConfig, confirm_callback: Callable[[str], bool] | None) -> None:
        self.config = config
        self.confirm_callback = confirm_callback
        self.tasks = TaskStore(config.resolved_session_dir)
        self.description = self._build_description()

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        description = str(arguments["description"]).strip()
        prompt = str(arguments["prompt"]).strip()
        subagent_type = str(arguments["subagent_type"]).strip()
        task_id = str(arguments.get("task_id", "")).strip()

        subagent = self._get_subagent(subagent_type)
        if subagent is None:
            return ToolResult(
                tool=self.name,
                ok=False,
                content=f"Unknown subagent type: {subagent_type}",
                metadata=dict(context.metadata),
            )

        from app.agent import CodingAgent

        if context.token_budget is not None and context.token_budget.exhausted:
            snap = context.token_budget.snapshot()
            return ToolResult(
                tool=self.name,
                ok=False,
                content=(
                    f"Cannot launch subagent {subagent_type}: shared cumulative budget exhausted "
                    f"(tokens={snap['total_tokens']}/{snap['max_total_tokens']}, "
                    f"steps={snap['steps']}/{snap['max_total_steps']})."
                ),
                metadata={**dict(context.metadata), "budget_exhausted": True},
            )

        subagent_config = self.config.model_copy(
            update={"agent_name": subagent_type, "enable_candidate_patch_tracking": False, "verifier_mode": "off"}
        )
        subagent_mode = self._derive_subagent_mode(subagent, context.session_mode)
        subagent_runner = CodingAgent(
            subagent_config,
            confirm_policy=context.confirm_policy,
            confirm_callback=self.confirm_callback,
            session_mode=subagent_mode,
            token_budget=context.token_budget,
        )
        subagent_runner.sessions.root.mkdir(parents=True, exist_ok=True)
        subagent_session_id = task_id or f"{context.session_id}__task_{subagent_type}_{uuid.uuid4().hex[:8]}"
        child_record = subagent_runner.sessions.load_record(subagent_session_id)
        child_record.info.agent_name = subagent_type
        child_record.info.parent_session_id = context.session_id
        child_record.info.mode = subagent_mode
        child_record.info.evidence = context.evidence.model_copy(deep=True)
        if not task_id and child_record.info.title.startswith("New session - "):
            child_record.info.title = f"{description} (@{subagent_type} subagent)"
        subagent_runner.sessions.save_record(subagent_session_id, child_record)
        task = self.tasks.start_or_resume(
            task_id=subagent_session_id,
            parent_session_id=context.session_id,
            child_session_id=subagent_session_id,
            title=description,
            prompt=prompt,
            subagent_type=subagent_type,
            mode=subagent_mode,
        )
        try:
            result_text = subagent_runner.run(
                request=prompt,
                session_id=subagent_session_id,
                stream=False,
                on_text_delta=None,
            )
        except Exception as exc:
            self.tasks.mark_failed(task.id, str(exc))
            return ToolResult(
                tool=self.name,
                ok=False,
                content=f"Task {task.id} failed: {exc}",
                metadata={**dict(context.metadata), "task_id": task.id, "child_session_id": subagent_session_id},
            )
        self.tasks.mark_completed(task.id, result_text)

        final_child = subagent_runner.sessions.load_record(subagent_session_id)
        merge_stats = _merge_subagent_evidence(context, final_child.info.evidence, subagent_type)

        context.update_metadata(
            title=description,
            task_id=task.id,
            child_session_id=subagent_session_id,
            subagent_type=subagent_type,
            subagent_mode=subagent_mode,
            task_status="completed",
            merged_evidence=merge_stats,
        )
        output_lines = [
            f"task_id: {task.id}",
            f"child_session_id: {subagent_session_id}",
            f"subagent_type: {subagent_type}",
            f"subagent_mode: {subagent_mode}",
        ]
        if any(merge_stats.values()):
            output_lines.append(
                f"merged_evidence: observed_files=+{merge_stats['observed_files']}, "
                f"candidate_files=+{merge_stats['candidate_files']}, "
                f"candidate_symbols=+{merge_stats['candidate_symbols']}"
            )
        output_lines.extend(["", "<task_result>", result_text, "</task_result>"])
        output = "\n".join(output_lines)
        return ToolResult(
            tool=self.name,
            ok=True,
            content=_trim_output(context, self.name, output),
            metadata=dict(context.metadata),
        )

    def _build_description(self) -> str:
        agents = list_subagent_profiles(self.config)
        if not agents:
            return "Delegate a focused subtask to a specialized subagent. No subagents are currently configured."
        bullet_lines = [
            f"- {agent.name}: {agent.description or 'Specialized subagent.'}"
            for agent in sorted(agents, key=lambda item: item.name)
        ]
        return "\n".join(
            [
                "Delegate a focused subtask to a specialized subagent.",
                "Available subagents:",
                *bullet_lines,
                "Use this for bounded research or implementation work that can be isolated from the current thread.",
            ]
        )

    def _get_subagent(self, name: str) -> AgentProfile | None:
        profile = get_agent_profile(self.config, name)
        if profile.mode not in {"subagent", "all"}:
            return None
        return profile

    def _derive_subagent_mode(self, profile: AgentProfile, parent_mode: str) -> str:
        visible = set(profile.visible_tools or [])
        if {"write_file", "apply_patch"} & visible:
            return parent_mode
        return "plan"


class SkillTool(ToolDefinition):
    name = "skill"
    parameters = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
        },
        "required": ["name"],
    }

    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self.registry = SkillRegistry(config)
        self.description = self._build_description()

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        skill_name = str(arguments["name"]).strip()
        skill = self.registry.get(skill_name)
        if skill is None:
            available = ", ".join(item.name for item in self.registry.all()) or "none"
            return ToolResult(
                tool=self.name,
                ok=False,
                content=f'Skill "{skill_name}" not found. Available skills: {available}',
                metadata=dict(context.metadata),
            )
        base_directory = self._base_directory(skill.location)
        files = self._sample_files(base_directory)
        context.update_metadata(name=skill.name, dir=base_directory)
        output = "\n".join(
            [
                f'<skill_content name="{skill.name}">',
                f"# Skill: {skill.name}",
                "",
                skill.content.strip(),
                "",
                f"Base directory for this skill: {base_directory}",
                "Relative paths in this skill are relative to this base directory.",
                "Note: file list is sampled.",
                "",
                "<skill_files>",
                *[f"<file>{item}</file>" for item in files],
                "</skill_files>",
                "</skill_content>",
            ]
        )
        return ToolResult(
            tool=self.name,
            ok=True,
            content=_trim_output(context, self.name, output),
            metadata=dict(context.metadata),
        )

    def _build_description(self) -> str:
        skills = self.registry.available()
        if not skills:
            return "Load a specialized skill that provides domain-specific instructions and workflows. No skills are currently available."
        return "\n".join(
            [
                "Load a specialized skill that provides domain-specific instructions and workflows.",
                "",
                "When a task clearly matches one of the available skills below, use this tool to load the full skill instructions.",
                'Tool output includes a `<skill_content name="...">` block with the loaded content.',
                "",
                "Available skills:",
                self.registry.fmt(skills, verbose=False),
            ]
        )

    def _base_directory(self, location: str) -> str:
        if location.startswith("http://") or location.startswith("https://"):
            return location.rsplit("/", 1)[0] + "/"
        return str(Path(location).resolve().parent)

    def _sample_files(self, base_directory: str, limit: int = 10) -> list[str]:
        if base_directory.startswith("http://") or base_directory.startswith("https://"):
            return []
        root = Path(base_directory)
        if not root.exists() or not root.is_dir():
            return []
        result: list[str] = []
        for path in root.rglob("*"):
            if len(result) >= limit:
                break
            if path.name == "SKILL.md" or path.is_dir():
                continue
            result.append(str(path.resolve()))
        return result


class BashTool(ToolDefinition):
    name = "bash"
    description = (
        "Run a shell command inside the workspace and capture stdout/stderr. "
        "Commands start in the workspace; do not cd into it. "
        "On Windows this tool uses PowerShell, so prefer PowerShell syntax such as "
        "Select-Object -First instead of Unix-only commands like head, and use ';' instead of '&&'."
    )
    parameters = {
        "type": "object",
        "properties": {
            "command": {"type": "string"},
        },
        "required": ["command"],
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        guard = WorkspaceGuard(context.workspace)
        command = str(arguments["command"])
        guard.ensure_command_allowed(command)
        executor = build_command_executor(context.sandbox)
        exec_result = executor.run(command, context.workspace, context.command_timeout_seconds)
        result = exec_result.run
        content = _trim_output(
            context,
            self.name,
            "\n".join(
                [
                    f"command: {result.command}",
                    f"backend: {exec_result.backend}",
                    f"returncode: {result.returncode}",
                    "stdout:",
                    result.stdout or "<empty>",
                    "stderr:",
                    result.stderr or "<empty>",
                ]
            ),
        )
        context.update_metadata(
            returncode=result.returncode,
            sandbox_backend=exec_result.backend,
            timed_out=exec_result.timed_out,
        )
        return ToolResult(tool=self.name, ok=result.returncode == 0, content=content, metadata=dict(context.metadata))


class RunShellTool(BashTool):
    name = "run_shell"
    description = BashTool.description


class ReadFileTool(ToolDefinition):
    name = "read_file"
    description = "Read a UTF-8 text file from the workspace, optionally sliced by 1-based start_line and end_line."
    concurrency_safe = True
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "start_line": {"type": "integer", "minimum": 1},
            "end_line": {"type": "integer", "minimum": 1},
        },
        "required": ["path"],
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        path_text = str(arguments["path"])
        raw_start = arguments.get("start_line")
        raw_end = arguments.get("end_line")
        guard = WorkspaceGuard(context.workspace)
        path = guard.resolve_path(path_text)
        content = path.read_text(encoding="utf-8")
        if str(path) not in context.evidence.observed_files:
            observed = [*context.evidence.observed_files, str(path)]
            context.save_evidence(context.evidence.model_copy(update={"observed_files": observed}))

        if raw_start is not None or raw_end is not None:
            lines = content.splitlines()
            total_lines = len(lines)
            start = max(1, int(raw_start or 1))
            end = min(total_lines, int(raw_end or total_lines)) if total_lines else 0
            sliced = lines[start - 1 : end] if start <= end else []
            numbered = "\n".join(f"{idx}: {line}" for idx, line in enumerate(sliced, start=start))
            header = f"path: {path} (lines {start}-{end} of {total_lines})"
            context.update_metadata(path=str(path), start_line=start, end_line=end, total_lines=total_lines)
            return ToolResult(
                tool=self.name,
                ok=True,
                content=_trim_output(context, self.name, f"{header}\n{numbered}"),
                metadata=dict(context.metadata),
            )

        context.update_metadata(path=str(path))
        return ToolResult(
            tool=self.name,
            ok=True,
            content=_trim_output(context, self.name, f"path: {path}\n{content}"),
            metadata=dict(context.metadata),
        )


class LsTool(ToolDefinition):
    name = "ls"
    description = "List files and directories under a workspace path."
    concurrency_safe = True
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "recursive": {"type": "boolean"},
            "include_hidden": {"type": "boolean"},
        },
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        path_text = str(arguments.get("path", ".") or ".")
        recursive = bool(arguments.get("recursive", False))
        include_hidden = bool(arguments.get("include_hidden", False))
        guard = WorkspaceGuard(context.workspace)
        path = guard.resolve_path(path_text)
        if not path.exists():
            return ToolResult(tool=self.name, ok=False, content=f"path does not exist: {path}", metadata=dict(context.metadata))
        entries = sorted(path.rglob("*")) if recursive and path.is_dir() else (sorted(path.iterdir()) if path.is_dir() else [path])
        lines: list[str] = []
        for entry in entries:
            relative = entry.relative_to(context.workspace)
            if not include_hidden and any(part.startswith(".") for part in relative.parts):
                continue
            lines.append(f"{'dir' if entry.is_dir() else 'file'}\t{relative.as_posix()}")
        context.update_metadata(path=str(path), recursive=recursive, entries=len(lines))
        return ToolResult(tool=self.name, ok=True, content=_trim_output(context, self.name, "\n".join(lines) if lines else "<empty>"), metadata=dict(context.metadata))


class ListWorkspaceFilesTool(ToolDefinition):
    name = "list_workspace_files"
    description = "Learning example: list workspace files without reading file contents or modifying state."
    concurrency_safe = True
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "recursive": {"type": "boolean"},
            "include_hidden": {"type": "boolean"},
            "limit": {"type": "integer", "minimum": 1},
        },
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        path_text = str(arguments.get("path", ".") or ".")
        recursive = bool(arguments.get("recursive", True))
        include_hidden = bool(arguments.get("include_hidden", False))
        limit = int(arguments.get("limit", 200) or 200)
        guard = WorkspaceGuard(context.workspace)
        path = guard.resolve_path(path_text)
        if not path.exists():
            return ToolResult(tool=self.name, ok=False, content=f"path does not exist: {path}", metadata=dict(context.metadata))
        entries = sorted(path.rglob("*")) if recursive and path.is_dir() else (sorted(path.iterdir()) if path.is_dir() else [path])
        files: list[str] = []
        skipped = 0
        for entry in entries:
            if not entry.is_file():
                continue
            relative = entry.relative_to(context.workspace)
            if not include_hidden and any(part.startswith(".") for part in relative.parts):
                continue
            if len(files) >= limit:
                skipped += 1
                continue
            files.append(relative.as_posix())
        context.update_metadata(path=str(path), recursive=recursive, files=len(files), skipped=skipped)
        lines = [*files]
        if skipped:
            lines.append(f"... {skipped} more file(s) omitted by limit")
        return ToolResult(tool=self.name, ok=True, content=_trim_output(context, self.name, "\n".join(lines) if lines else "<empty>"), metadata=dict(context.metadata))


class GlobTool(ToolDefinition):
    name = "glob"
    description = "Find workspace files using a glob pattern."
    concurrency_safe = True
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string"},
            "include_hidden": {"type": "boolean"},
        },
        "required": ["pattern"],
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        pattern = str(arguments["pattern"]).strip()
        root_text = str(arguments.get("path", ".") or ".")
        include_hidden = bool(arguments.get("include_hidden", False))
        guard = WorkspaceGuard(context.workspace)
        root = guard.resolve_path(root_text)
        if not root.exists():
            return ToolResult(tool=self.name, ok=False, content=f"path does not exist: {root}", metadata=dict(context.metadata))
        if root.is_file():
            candidates = [root] if fnmatch.fnmatch(root.name, pattern) else []
        else:
            candidates = sorted(root.rglob(pattern))
        results: list[str] = []
        for candidate in candidates:
            relative = candidate.relative_to(context.workspace)
            if not include_hidden and any(part.startswith(".") for part in relative.parts):
                continue
            results.append(relative.as_posix())
        context.update_metadata(path=str(root), pattern=pattern, matches=len(results))
        return ToolResult(tool=self.name, ok=True, content=_trim_output(context, self.name, "\n".join(results) if results else "<no matches>"), metadata=dict(context.metadata))


class GrepTool(ToolDefinition):
    name = "grep"
    description = "Search text files in the workspace using a regex pattern."
    concurrency_safe = True
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string"},
            "glob": {"type": "string"},
            "ignore_case": {"type": "boolean"},
        },
        "required": ["pattern"],
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        pattern = str(arguments["pattern"])
        root_text = str(arguments.get("path", ".") or ".")
        file_glob = str(arguments.get("glob", "*") or "*")
        ignore_case = bool(arguments.get("ignore_case", False))
        try:
            regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as exc:
            return ToolResult(tool=self.name, ok=False, content=f"invalid regex: {exc}", metadata=dict(context.metadata))
        guard = WorkspaceGuard(context.workspace)
        root = guard.resolve_path(root_text)
        if not root.exists():
            return ToolResult(tool=self.name, ok=False, content=f"path does not exist: {root}", metadata=dict(context.metadata))
        from app.domain.code_index import IGNORED_DIRS

        if root.is_file():
            files = [root]
        else:
            files = []
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS and not d.startswith("."))
                current_dir = Path(dirpath)
                for fname in sorted(filenames):
                    files.append(current_dir / fname)
        matches: list[str] = []
        for file_path in files:
            relative = file_path.relative_to(context.workspace)
            if not fnmatch.fnmatch(relative.as_posix(), file_glob) and not fnmatch.fnmatch(file_path.name, file_glob):
                continue
            try:
                content = file_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for line_number, line in enumerate(content.splitlines(), start=1):
                if regex.search(line):
                    matches.append(f"{relative.as_posix()}:{line_number}:{line}")
        context.update_metadata(path=str(root), pattern=pattern, matches=len(matches))
        return ToolResult(tool=self.name, ok=True, content=_trim_output(context, self.name, "\n".join(matches) if matches else "<no matches>"), metadata=dict(context.metadata))


class EditTool(ToolDefinition):
    name = "edit"
    description = "Apply a single targeted text replacement to a workspace file."
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "old_text": {"type": "string"},
            "new_text": {"type": "string"},
            "replace_all": {"type": "boolean"},
        },
        "required": ["path", "old_text", "new_text"],
    }

    def __init__(
        self,
        confirm_callback: Callable[[str], bool] | None,
        applied_patches: dict[str, AppliedPatch] | None = None,
    ) -> None:
        self.confirm_callback = confirm_callback
        self.applied_patches = applied_patches

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        result = _apply_text_edits(
            context=context,
            path_text=str(arguments["path"]),
            edits=[
                {
                    "old_text": str(arguments["old_text"]),
                    "new_text": str(arguments["new_text"]),
                    "replace_all": bool(arguments.get("replace_all", False)),
                }
            ],
            confirm_callback=self.confirm_callback,
            operation=self.name,
            applied_patches=self.applied_patches,
        )
        return result


class MultiEditTool(ToolDefinition):
    name = "multiedit"
    description = "Apply multiple targeted text replacements to the same workspace file."
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "edits": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "old_text": {"type": "string"},
                        "new_text": {"type": "string"},
                        "replace_all": {"type": "boolean"},
                    },
                    "required": ["old_text", "new_text"],
                },
            },
        },
        "required": ["path", "edits"],
    }

    def __init__(
        self,
        confirm_callback: Callable[[str], bool] | None,
        applied_patches: dict[str, AppliedPatch] | None = None,
    ) -> None:
        self.confirm_callback = confirm_callback
        self.applied_patches = applied_patches

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        raw_edits = arguments.get("edits")
        if not isinstance(raw_edits, list) or not raw_edits:
            return ToolResult(tool=self.name, ok=False, content="edits must be a non-empty list", metadata=dict(context.metadata))
        edits: list[dict[str, object]] = []
        for index, item in enumerate(raw_edits, start=1):
            if not isinstance(item, dict):
                return ToolResult(tool=self.name, ok=False, content=f"edit #{index} must be an object", metadata=dict(context.metadata))
            if "old_text" not in item or "new_text" not in item:
                return ToolResult(tool=self.name, ok=False, content=f"edit #{index} must include old_text and new_text", metadata=dict(context.metadata))
            edits.append(
                {
                    "old_text": str(item["old_text"]),
                    "new_text": str(item["new_text"]),
                    "replace_all": bool(item.get("replace_all", False)),
                }
            )
        return _apply_text_edits(
            context=context,
            path_text=str(arguments["path"]),
            edits=edits,
            confirm_callback=self.confirm_callback,
            operation=self.name,
            applied_patches=self.applied_patches,
        )


class QuestionTool(ToolDefinition):
    name = "question"
    description = "Ask the user a focused clarifying question and record it in the tool output."
    parameters = {
        "type": "object",
        "properties": {
            "question": {"type": "string"},
            "context": {"type": "string"},
        },
        "required": ["question"],
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        question = str(arguments["question"]).strip()
        extra_context = str(arguments.get("context", "")).strip()
        from app.domain.question import QuestionStore

        request = QuestionStore(context.session_root).create(
            session_id=context.session_id,
            question=question,
            context=extra_context or None,
        )
        lines = [f"question: {question}"]
        if extra_context:
            lines.append(f"context: {extra_context}")
        lines.append(f"request_id: {request.id}")
        lines.append("status: awaiting_user_input")
        context.update_metadata(question=question, awaiting_input=True, request_id=request.id)
        return ToolResult(tool=self.name, ok=True, content="\n".join(lines), metadata=dict(context.metadata))


class BatchTool(ToolDefinition):
    name = "batch"
    description = "Execute multiple tool calls in one request and return a concise summary."
    parameters = {
        "type": "object",
        "properties": {
            "tool_calls": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "tool": {"type": "string"},
                        "parameters": {"type": "object"},
                    },
                    "required": ["tool", "parameters"],
                },
            }
        },
        "required": ["tool_calls"],
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        raw_calls = arguments.get("tool_calls")
        if not isinstance(raw_calls, list) or not raw_calls:
            return ToolResult(tool=self.name, ok=False, content="tool_calls must be a non-empty list", metadata=dict(context.metadata))
        if not callable(context.execute_tool):
            return ToolResult(tool=self.name, ok=False, content="tool executor is unavailable", metadata=dict(context.metadata))

        from dataclasses import replace

        from app.domain.runtime.hooks import ToolCallRequest
        from app.domain.runtime.scheduler import execute_waves, partition_waves

        capped = raw_calls[:25]
        valid_requests: list[tuple[int, ToolCallRequest]] = []
        prefail_lines: dict[int, list[str]] = {}

        for index, item in enumerate(capped, start=1):
            if not isinstance(item, dict):
                prefail_lines[index] = [f"{index}. invalid tool call entry"]
                continue
            tool_name = str(item.get("tool", "")).strip()
            if tool_name in {"batch", "task"}:
                prefail_lines[index] = [f"{index}. {tool_name}: blocked inside batch"]
                continue
            params = item.get("parameters", {})
            if not isinstance(params, dict):
                prefail_lines[index] = [f"{index}. {tool_name}: parameters must be an object"]
                continue
            valid_requests.append((index, ToolCallRequest(call_id=f"batch-{index}", tool_name=tool_name, arguments=params)))

        safety_fn = context.is_concurrency_safe if callable(context.is_concurrency_safe) else (lambda _name: False)
        waves = partition_waves([req for _, req in valid_requests], safety_fn)

        def _run_subcall(req: ToolCallRequest) -> ToolResult:
            sub_ctx = replace(context, evidence=context.evidence.model_copy(deep=True), metadata={})
            return context.execute_tool(req.tool_name, req.arguments, sub_ctx)

        executed_pairs = execute_waves(waves, _run_subcall, max_workers=4)
        results_by_index: dict[int, tuple[str, ToolResult]] = {
            index: (req.tool_name, res) for (index, _), (req, res) in zip(valid_requests, executed_pairs)
        }

        lines: list[str] = []
        successful = 0
        for index in range(1, len(capped) + 1):
            if index in prefail_lines:
                lines.extend(prefail_lines[index])
                continue
            tool_name, result = results_by_index[index]
            if result.ok:
                successful += 1
            summary = result.content.replace("\n", " ").strip()
            lines.append(f"{index}. {tool_name}: {'ok' if result.ok else 'error'}")
            if summary:
                lines.append(f"   {summary[:200]}")

        context.update_metadata(
            total_calls=len(capped),
            successful=successful,
            waves=len(waves),
            parallel_waves=sum(1 for w in waves if w.parallel),
        )
        return ToolResult(
            tool=self.name,
            ok=successful == len(capped),
            content=_trim_output(context, self.name, "\n".join(lines)),
            metadata=dict(context.metadata),
        )


class TodoReadTool(ToolDefinition):
    name = "todo"
    description = "Read the current session todo list."
    concurrency_safe = True
    parameters = {"type": "object", "properties": {}}

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        from app.domain.todo import TodoStore

        state = TodoStore(context.session_root).get(context.session_id)
        if not state.items:
            content = "<no todo items>"
        else:
            content = "\n".join(f"- [{item.status}] {item.content}" for item in state.items)
        context.update_metadata(item_count=len(state.items))
        return ToolResult(tool=self.name, ok=True, content=content, metadata=dict(context.metadata))


class TodoWriteTool(ToolDefinition):
    name = "todowrite"
    description = "Replace the current session todo list with a structured list of tasks."
    parameters = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "status": {"type": "string"},
                    },
                    "required": ["content"],
                },
            }
        },
        "required": ["items"],
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        raw_items = arguments.get("items")
        if not isinstance(raw_items, list):
            return ToolResult(tool=self.name, ok=False, content="items must be a list", metadata=dict(context.metadata))
        from app.domain.todo import TodoStore

        state = TodoStore(context.session_root).write(context.session_id, [item for item in raw_items if isinstance(item, dict)])
        content = "\n".join(f"- [{item.status}] {item.content}" for item in state.items) or "<no todo items>"
        context.update_metadata(item_count=len(state.items))
        return ToolResult(tool=self.name, ok=True, content=content, metadata=dict(context.metadata))


class WebFetchTool(ToolDefinition):
    name = "webfetch"
    description = "Fetch a web page and return a text-oriented summary of the response body."
    concurrency_safe = True
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string"},
        },
        "required": ["url"],
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        url = str(arguments["url"]).strip()
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "coding-agent/0.1"})
            with urllib.request.urlopen(request, timeout=context.command_timeout_seconds) as response:
                body = response.read()
                charset = response.headers.get_content_charset() or "utf-8"
                text = body.decode(charset, errors="replace")
                content_type = response.headers.get_content_type()
        except Exception as exc:
            return ToolResult(tool=self.name, ok=False, content=f"{type(exc).__name__}: {exc}", metadata=dict(context.metadata))
        rendered = _render_web_text(text, content_type)
        context.update_metadata(url=url, content_type=content_type)
        return ToolResult(tool=self.name, ok=True, content=_trim_output(context, self.name, rendered), metadata=dict(context.metadata))


class WebSearchTool(ToolDefinition):
    name = "websearch"
    description = "Run a lightweight web search and return the top text results."
    concurrency_safe = True
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
        },
        "required": ["query"],
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        query = str(arguments["query"]).strip()
        search_url = f"https://duckduckgo.com/html/?q={urllib.parse.quote_plus(query)}"
        try:
            request = urllib.request.Request(search_url, headers={"User-Agent": "coding-agent/0.1"})
            with urllib.request.urlopen(request, timeout=context.command_timeout_seconds) as response:
                html_text = response.read().decode(response.headers.get_content_charset() or "utf-8", errors="replace")
        except Exception as exc:
            return ToolResult(tool=self.name, ok=False, content=f"{type(exc).__name__}: {exc}", metadata=dict(context.metadata))
        results = _extract_search_results(html_text)
        if not results:
            content = "No search results found."
        else:
            lines = []
            for index, item in enumerate(results[:5], start=1):
                lines.append(f"{index}. {item['title']}")
                lines.append(f"url: {item['url']}")
                if item["snippet"]:
                    lines.append(f"snippet: {item['snippet']}")
            content = "\n".join(lines)
        context.update_metadata(query=query, results=len(results))
        return ToolResult(tool=self.name, ok=True, content=_trim_output(context, self.name, content), metadata=dict(context.metadata))


class WriteFileTool(ToolDefinition):
    name = "write_file"
    description = "Write UTF-8 text to a file in the workspace. Prefer preview_patch/apply_patch for partial edits."
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
        },
        "required": ["path", "content"],
    }

    def __init__(
        self,
        confirm_callback: Callable[[str], bool] | None,
        applied_patches: dict[str, AppliedPatch] | None = None,
    ) -> None:
        self.confirm_callback = confirm_callback
        self.applied_patches = applied_patches

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        guard = WorkspaceGuard(context.workspace)
        path_text = str(arguments["path"])
        content = str(arguments["content"])
        path = guard.resolve_path(path_text)
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        diff = _build_diff(path_text, existing, content)
        if not _should_apply(diff, f"write {path_text}", context, self.confirm_callback):
            return ToolResult(
                tool=self.name,
                ok=False,
                content=_trim_output(context, self.name, f"write cancelled by confirm_policy\n{diff}"),
                metadata=dict(context.metadata),
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_text_preserving_eol(path, content)
        patch_suffix = ""
        if self.applied_patches is not None:
            written = path.read_text(encoding="utf-8")
            patch_id = uuid.uuid4().hex[:12]
            self.applied_patches[patch_id] = AppliedPatch(
                patch_id=patch_id,
                path=path_text,
                before_content=existing,
                after_content=written,
                before_sha256=hashlib.sha256(existing.encode("utf-8")).hexdigest(),
                after_sha256=hashlib.sha256(written.encode("utf-8")).hexdigest(),
                diff=diff,
            )
            context.update_metadata(patch_id=patch_id)
            patch_suffix = f" (patch_id={patch_id})"
        next_evidence = context.evidence.model_copy(
            update={
                "phase": "validate",
                "modifications_applied": True,
                "validation_complete": False,
                "validation_summary": None,
            }
        )
        context.save_evidence(next_evidence)
        context.update_metadata(path=str(path), bytes_written=len(content))
        return ToolResult(tool=self.name, ok=True, content=f"wrote {len(content)} bytes to {path}{patch_suffix}", metadata=dict(context.metadata))


class UpdateEvidenceTool(ToolDefinition):
    name = "update_evidence"
    description = "Update the structured evidence state for the current session without editing files."
    parameters = {
        "type": "object",
        "properties": {
            "phase": {"type": "string"},
            "candidate_files": {"type": "array", "items": {"type": "string"}},
            "candidate_symbols": {"type": "array", "items": {"type": "string"}},
            "root_cause": {"type": "string"},
            "confidence": {"type": "number"},
            "verification_plan": {"type": "array", "items": {"type": "string"}},
            "patch_plan": {"type": "string"},
            "validation_summary": {"type": "string"},
        },
        "minProperties": 1,
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        updates: dict[str, Any] = {}
        for key in (
            "phase",
            "candidate_files",
            "candidate_symbols",
            "root_cause",
            "confidence",
            "verification_plan",
            "patch_plan",
            "validation_summary",
        ):
            if key not in arguments:
                continue
            value = arguments[key]
            if key in {"candidate_files", "candidate_symbols", "verification_plan"}:
                if not isinstance(value, list):
                    return ToolResult(tool=self.name, ok=False, content=f"{key} must be a list of strings", metadata=dict(context.metadata))
                normalized = [str(item).strip() for item in value if str(item).strip()]
                updates[key] = normalized
                continue
            if key == "confidence":
                try:
                    confidence = float(value)
                except (TypeError, ValueError):
                    return ToolResult(tool=self.name, ok=False, content="confidence must be a number between 0 and 1", metadata=dict(context.metadata))
                if confidence < 0.0 or confidence > 1.0:
                    return ToolResult(tool=self.name, ok=False, content="confidence must be between 0 and 1", metadata=dict(context.metadata))
                updates[key] = confidence
                continue
            if key in {"root_cause", "patch_plan", "validation_summary"}:
                text = str(value).strip()
                updates[key] = text or None
                continue
            updates[key] = value
        try:
            evidence = context.evidence.model_copy(update=updates)
            evidence = EvidenceState.model_validate(evidence.model_dump())
        except Exception as exc:
            return ToolResult(tool=self.name, ok=False, content=f"invalid evidence update: {exc}", metadata=dict(context.metadata))
        if "phase" in updates:
            current = context.evidence.phase
            requested = evidence.phase
            allowed = {
                "localize": {"localize", "propose_patch"},
                "propose_patch": {"propose_patch", "apply_patch"},
                "apply_patch": {"apply_patch", "validate"},
                "validate": {"validate", "done"},
                "done": {"done"},
            }
            if requested not in allowed.get(current, {current}):
                return ToolResult(
                    tool=self.name,
                    ok=False,
                    content=f"invalid phase transition: {current} -> {requested}. Allowed next phases: {', '.join(sorted(allowed.get(current, {current})))}",
                    metadata=dict(context.metadata),
                )
        if evidence.phase == "propose_patch" and not evidence.patch_plan:
            return ToolResult(
                tool=self.name,
                ok=False,
                content="propose_patch requires patch_plan to be set before the session can enter that phase",
                metadata=dict(context.metadata),
            )
        if evidence.phase == "apply_patch" and evidence.missing_for_write():
            return ToolResult(
                tool=self.name,
                ok=False,
                content="apply_patch phase requires localized candidate files, root cause, confidence >= 0.7, and patch_plan",
                metadata=dict(context.metadata),
            )
        if "validation_summary" in updates and evidence.validation_summary:
            evidence.validation_complete = True
        if evidence.phase == "validate":
            evidence.validation_complete = bool(evidence.validation_summary)
        if evidence.phase == "done" and evidence.requires_validation():
            return ToolResult(
                tool=self.name,
                ok=False,
                content="done phase is blocked until validation is complete. Update evidence with phase=validate and record validation results first.",
                metadata=dict(context.metadata),
            )
        saved = context.save_evidence(evidence)
        context.update_metadata(phase=saved.phase, confidence=saved.confidence)
        summary = "\n".join(
            [
                "Updated evidence state.",
                f"phase: {saved.phase}",
                f"candidate_files: {', '.join(saved.candidate_files) or 'none'}",
                f"observed_files: {', '.join(saved.observed_files) or 'none'}",
                f"candidate_symbols: {', '.join(saved.candidate_symbols) or 'none'}",
                f"root_cause: {saved.root_cause or 'none'}",
                f"confidence: {saved.confidence:.2f}",
                f"verification_plan: {', '.join(saved.verification_plan) or 'none'}",
                f"patch_plan: {saved.patch_plan or 'none'}",
                f"validation_summary: {saved.validation_summary or 'none'}",
            ]
        )
        return ToolResult(tool=self.name, ok=True, content=summary, metadata=dict(context.metadata))


class PreviewPatchTool(ToolDefinition):
    name = "preview_patch"
    description = "Preview a targeted patch as a unified diff without writing the file. Call this before apply_patch when editing part of a file."
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "old_text": {"type": "string"},
            "new_text": {"type": "string"},
            "replace_all": {"type": "boolean"},
        },
        "required": ["path", "old_text", "new_text"],
    }

    def __init__(self, pending_patches: dict[str, PendingPatch]) -> None:
        self.pending_patches = pending_patches

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        guard = WorkspaceGuard(context.workspace)
        path_text = str(arguments["path"])
        old_text = str(arguments["old_text"])
        new_text = str(arguments["new_text"])
        replace_all = bool(arguments.get("replace_all", False))
        path = guard.resolve_path(path_text)
        content = path.read_text(encoding="utf-8")
        match_count = content.count(old_text)
        if match_count == 0:
            return ToolResult(
                tool=self.name,
                ok=False,
                content="old_text was not found in the target file",
                metadata=dict(context.metadata),
            )
        if match_count > 1 and not replace_all:
            return ToolResult(
                tool=self.name,
                ok=False,
                content="old_text matched multiple locations; refine the patch or set replace_all=true",
                metadata=dict(context.metadata),
            )
        updated = content.replace(old_text, new_text, -1 if replace_all else 1)
        patch_id = uuid.uuid4().hex[:12]
        diff = _build_diff(path_text, content, updated)
        base_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
        self.pending_patches[patch_id] = PendingPatch(
            patch_id=patch_id,
            path=path_text,
            old_text=old_text,
            new_text=new_text,
            replace_all=replace_all,
            diff=diff,
            base_sha256=base_sha256,
            evidence_phase=context.evidence.phase,
            confidence=context.evidence.confidence,
            root_cause=context.evidence.root_cause,
            patch_plan=context.evidence.patch_plan,
        )
        if context.evidence.phase == "propose_patch" and str(path) not in context.evidence.candidate_files:
            expanded = [*context.evidence.candidate_files, str(path)]
            context.save_evidence(context.evidence.model_copy(update={"candidate_files": expanded}))
        context.update_metadata(patch_id=patch_id, path=str(path), matches=match_count, base_sha256=base_sha256)
        summary = "\n".join(
            [
                f"patch_id: {patch_id}",
                f"path: {path}",
                f"base_sha256: {base_sha256[:12]}",
                f"matches: {match_count}",
                "diff:",
                _trim_output(context, self.name, diff, suffix="diff"),
            ]
        )
        return ToolResult(tool=self.name, ok=True, content=summary, metadata=dict(context.metadata))


class ApplyPatchTool(ToolDefinition):
    name = "apply_patch"
    description = "Apply a previously previewed patch using its patch_id. Verifies SHA-256 to prevent stale overwrites."
    parameters = {
        "type": "object",
        "properties": {
            "patch_id": {"type": "string"},
        },
        "required": ["patch_id"],
    }

    def __init__(
        self,
        pending_patches: dict[str, PendingPatch],
        confirm_callback: Callable[[str], bool] | None,
        applied_patches: dict[str, AppliedPatch] | None = None,
    ) -> None:
        self.pending_patches = pending_patches
        self.confirm_callback = confirm_callback
        self.applied_patches = applied_patches if applied_patches is not None else {}

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        patch_id = str(arguments["patch_id"])
        pending = self.pending_patches.get(patch_id)
        if pending is None:
            return ToolResult(
                tool=self.name,
                ok=False,
                content=f"no valid preview_patch was found for patch_id: {patch_id}. Call preview_patch for the target file first, then apply_patch with the returned patch_id.",
                metadata=dict(context.metadata),
            )
        if pending.evidence_phase not in {"propose_patch", "apply_patch"}:
            return ToolResult(
                tool=self.name,
                ok=False,
                content=f"patch_id {patch_id} was previewed during phase {pending.evidence_phase}. Generate a new preview_patch after evidence reaches propose_patch or apply_patch.",
                metadata=dict(context.metadata),
            )
        if not _should_apply(
            pending.diff,
            f"apply patch {patch_id} to {pending.path}",
            context,
            self.confirm_callback,
        ):
            return ToolResult(tool=self.name, ok=False, content="patch cancelled by confirm_policy", metadata=dict(context.metadata))
        guard = WorkspaceGuard(context.workspace)
        path = guard.resolve_path(pending.path)
        content = path.read_text(encoding="utf-8")
        current_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if pending.base_sha256 and current_sha256 != pending.base_sha256:
            return ToolResult(
                tool=self.name,
                ok=False,
                content=(
                    f"stale patch conflict for {pending.path}: file changed since preview_patch "
                    f"(expected sha256={pending.base_sha256[:12]}, current={current_sha256[:12]}). "
                    "Re-read the file and run preview_patch again."
                ),
                metadata={**dict(context.metadata), "conflict": True, "expected_sha256": pending.base_sha256, "current_sha256": current_sha256},
            )
        match_count = content.count(pending.old_text)
        if match_count == 0:
            return ToolResult(
                tool=self.name,
                ok=False,
                content="old_text no longer matches the current file",
                metadata=dict(context.metadata),
            )
        if match_count > 1 and not pending.replace_all:
            return ToolResult(tool=self.name, ok=False, content="old_text became ambiguous before apply", metadata=dict(context.metadata))
        updated = content.replace(pending.old_text, pending.new_text, -1 if pending.replace_all else 1)
        after_sha256 = hashlib.sha256(updated.encode("utf-8")).hexdigest()
        _write_text_preserving_eol(path, updated)
        self.applied_patches[patch_id] = AppliedPatch(
            patch_id=patch_id,
            path=pending.path,
            before_content=content,
            after_content=updated,
            before_sha256=current_sha256,
            after_sha256=after_sha256,
            diff=pending.diff,
        )
        del self.pending_patches[patch_id]
        next_evidence = context.evidence.model_copy(
            update={
                "phase": "validate",
                "modifications_applied": True,
                "validation_complete": False,
                "validation_summary": None,
            }
        )
        context.save_evidence(next_evidence)
        context.update_metadata(path=str(path), patch_id=patch_id, before_sha256=current_sha256, after_sha256=after_sha256)
        return ToolResult(tool=self.name, ok=True, content=f"applied patch {patch_id} to {path}", metadata=dict(context.metadata))


class RevertPatchTool(ToolDefinition):
    name = "revert_patch"
    description = (
        "Rollback a previously applied patch by patch_id (or the most recently applied patch if omitted). "
        "ONLY call revert_patch AFTER a failing test or assertion proves the edit broke behavior; never revert blindly without testing first."
    )
    parameters = {
        "type": "object",
        "properties": {
            "patch_id": {"type": "string"},
            "force": {"type": "boolean"},
        },
    }

    def __init__(
        self,
        applied_patches: dict[str, AppliedPatch],
        confirm_callback: Callable[[str], bool] | None,
    ) -> None:
        self.applied_patches = applied_patches
        self.confirm_callback = confirm_callback

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        requested_id = str(arguments.get("patch_id", "") or "").strip()
        force = bool(arguments.get("force", False))
        if not self.applied_patches:
            return ToolResult(tool=self.name, ok=False, content="no applied patches available to revert", metadata=dict(context.metadata))
        patch_id = requested_id or list(self.applied_patches)[-1]
        applied = self.applied_patches.get(patch_id)
        if applied is None:
            return ToolResult(tool=self.name, ok=False, content=f"unknown applied patch_id: {patch_id}", metadata=dict(context.metadata))

        guard = WorkspaceGuard(context.workspace)
        path = guard.resolve_path(applied.path)
        current = path.read_text(encoding="utf-8")
        current_sha256 = hashlib.sha256(current.encode("utf-8")).hexdigest()
        if not force and current_sha256 != applied.after_sha256:
            return ToolResult(
                tool=self.name,
                ok=False,
                content=(
                    f"cannot revert patch {patch_id}: {applied.path} was modified after the patch was applied "
                    f"(expected sha256={applied.after_sha256[:12]}, current={current_sha256[:12]}). "
                    "Pass force=true to overwrite anyway."
                ),
                metadata={**dict(context.metadata), "conflict": True},
            )
        reverse_diff = _build_diff(applied.path, current, applied.before_content)
        if not _should_apply(reverse_diff, f"revert patch {patch_id} on {applied.path}", context, self.confirm_callback):
            return ToolResult(tool=self.name, ok=False, content="revert cancelled by confirm_policy", metadata=dict(context.metadata))

        _write_text_preserving_eol(path, applied.before_content)
        del self.applied_patches[patch_id]
        context.update_metadata(path=str(path), patch_id=patch_id, reverted=True)
        return ToolResult(
            tool=self.name,
            ok=True,
            content=f"reverted patch {patch_id} on {path}\n{_trim_output(context, self.name, reverse_diff, suffix='diff')}",
            metadata=dict(context.metadata),
        )


class MCPTool(ToolDefinition):
    def __init__(self, server_name: str, tool_spec: dict[str, Any], client: StdioMCPClient) -> None:
        function = tool_spec.get("function", tool_spec)
        self.server_name = server_name
        self.client = client
        original_name = str(function.get("name", "")).strip()
        self.mcp_tool_name = original_name
        self.name = f"mcp.{server_name}.{original_name}"
        self.description = str(function.get("description", f"MCP tool from {server_name}"))
        self.parameters = function.get("parameters", {"type": "object", "properties": {}})

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        try:
            result = self.client.call_tool(self.mcp_tool_name, arguments)
        except MCPError as exc:
            return ToolResult(tool=self.name, ok=False, content=str(exc), metadata=dict(context.metadata))
        content = _coerce_mcp_content(result)
        metadata = dict(context.metadata)
        metadata.update(
            {
                "server": self.server_name,
                "mcp_tool": self.mcp_tool_name,
            }
        )
        is_error = bool(result.get("isError", False))
        return ToolResult(tool=self.name, ok=not is_error, content=_trim_output(context, self.name, content), metadata=metadata)


class PluginTool(ToolDefinition):
    def __init__(self, spec: PluginToolSpec, manager: PluginManager) -> None:
        self.manager = manager
        self.name = f"plugin.{spec.plugin_name}.{spec.name}"
        self.description = spec.description
        self.parameters = spec.parameters

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        return self.manager.execute_tool(self.name, arguments, context)


def build_mcp_tools(configs: list[MCPServerConfig], workspace: Path) -> tuple[dict[str, ToolDefinition], list[StdioMCPClient]]:
    tools: dict[str, ToolDefinition] = {}
    clients: list[StdioMCPClient] = []
    for server_config in configs:
        client = StdioMCPClient(server_config, workspace)
        try:
            for tool_spec in client.list_tools():
                tool = MCPTool(server_config.name, tool_spec, client)
                tools[tool.name] = tool
            clients.append(client)
        except Exception:
            client.close()
            raise
    return tools, clients


def _write_text_preserving_eol(path: Path, text: str) -> None:
    """Write UTF-8 text while preserving the existing file's dominant EOL style (default LF)."""
    newline = "\n"
    if path.exists() and path.is_file():
        try:
            raw = path.read_bytes()
            crlf_count = raw.count(b"\r\n")
            lf_only_count = raw.count(b"\n") - crlf_count
            if crlf_count > lf_only_count:
                newline = "\r\n"
        except OSError:
            newline = "\n"
    path.write_text(text.replace("\r\n", "\n"), encoding="utf-8", newline=newline)


def _apply_text_edits(
    *,
    context: ToolContext,
    path_text: str,
    edits: list[dict[str, object]],
    confirm_callback: Callable[[str], bool] | None,
    operation: str,
    applied_patches: dict[str, AppliedPatch] | None = None,
) -> ToolResult:
    guard = WorkspaceGuard(context.workspace)
    path = guard.resolve_path(path_text)
    content = path.read_text(encoding="utf-8")
    updated = content
    for index, edit in enumerate(edits, start=1):
        old_text = str(edit["old_text"])
        new_text = str(edit["new_text"])
        replace_all = bool(edit.get("replace_all", False))
        match_count = updated.count(old_text)
        if match_count == 0:
            return ToolResult(tool=operation, ok=False, content=f"edit #{index}: old_text was not found in the target file", metadata=dict(context.metadata))
        if match_count > 1 and not replace_all:
            return ToolResult(tool=operation, ok=False, content=f"edit #{index}: old_text matched multiple locations; refine the edit or set replace_all=true", metadata=dict(context.metadata))
        updated = updated.replace(old_text, new_text, -1 if replace_all else 1)
    diff = _build_diff(path_text, content, updated)
    if not _should_apply(diff, f"{operation} {path_text}", context, confirm_callback):
        return ToolResult(tool=operation, ok=False, content="edit cancelled by confirm_policy", metadata=dict(context.metadata))
    _write_text_preserving_eol(path, updated)
    patch_suffix = ""
    if applied_patches is not None:
        written = path.read_text(encoding="utf-8")
        patch_id = uuid.uuid4().hex[:12]
        applied_patches[patch_id] = AppliedPatch(
            patch_id=patch_id,
            path=path_text,
            before_content=content,
            after_content=written,
            before_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            after_sha256=hashlib.sha256(written.encode("utf-8")).hexdigest(),
            diff=diff,
        )
        context.update_metadata(patch_id=patch_id)
        patch_suffix = f" (patch_id={patch_id})"
    next_evidence = context.evidence.model_copy(
        update={
            "phase": "validate",
            "modifications_applied": True,
            "validation_complete": False,
            "validation_summary": None,
        }
    )
    context.save_evidence(next_evidence)
    context.update_metadata(path=str(path), edit_count=len(edits))
    return ToolResult(tool=operation, ok=True, content=f"applied {len(edits)} edit(s) to {path}{patch_suffix}", metadata=dict(context.metadata))


def _render_web_text(text: str, content_type: str) -> str:
    normalized = text
    if "html" in content_type.lower():
        normalized = re.sub(r"(?is)<script.*?>.*?</script>", " ", normalized)
        normalized = re.sub(r"(?is)<style.*?>.*?</style>", " ", normalized)
        normalized = re.sub(r"(?s)<[^>]+>", " ", normalized)
    normalized = html.unescape(normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return f"content_type: {content_type}\n{normalized}"


def _extract_search_results(html_text: str) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    pattern = re.compile(
        r'(?is)<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="(?P<url>[^"]+)"[^>]*>(?P<title>.*?)</a>.*?'
        r'(?:<a[^>]*class="[^"]*result__snippet[^"]*"[^>]*>|<div[^>]*class="[^"]*result__snippet[^"]*"[^>]*>)(?P<snippet>.*?)</(?:a|div)>'
    )
    for match in pattern.finditer(html_text):
        title = re.sub(r"(?s)<[^>]+>", " ", match.group("title"))
        snippet = re.sub(r"(?s)<[^>]+>", " ", match.group("snippet"))
        results.append(
            {
                "title": html.unescape(re.sub(r"\s+", " ", title)).strip(),
                "url": html.unescape(match.group("url")).strip(),
                "snippet": html.unescape(re.sub(r"\s+", " ", snippet)).strip(),
            }
        )
    return results


def _should_apply(
    diff: str,
    operation: str,
    context: ToolContext,
    confirm_callback: Callable[[str], bool] | None,
) -> bool:
    policy = context.confirm_policy.lower()
    if policy == "never":
        return True
    if policy == "always":
        if confirm_callback is None:
            return False
        prompt = "\n".join(
            [
                f"Confirm operation: {operation}",
                "Preview:",
                _trim_output(context, "confirm_preview", diff, suffix="diff"),
            ]
        )
        return confirm_callback(prompt)
    raise PermissionError(f"unsupported confirm policy: {context.confirm_policy}")


def _build_diff(path_text: str, before: str, after: str) -> str:
    diff_lines = difflib.unified_diff(
        before.splitlines(),
        after.splitlines(),
        fromfile=path_text,
        tofile=path_text,
        lineterm="",
    )
    diff = "\n".join(diff_lines)
    return diff or f"No textual diff for {path_text}"


def _trim_output(context: ToolContext, tool_name: str, content: str, suffix: str = "txt") -> str:
    return context.truncate_output(tool_name, content, suffix=suffix)


class RepoMapTool(ToolDefinition):
    name = "repo_map"
    description = "Generate a compact AST symbol outline (classes, functions, methods, line numbers) for Python files in the workspace."
    concurrency_safe = True
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Optional relative subdirectory or file to scope the map."},
            "max_files": {"type": "integer", "minimum": 1, "maximum": 100},
            "max_symbols_per_file": {"type": "integer", "minimum": 1, "maximum": 50},
        },
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        from app.domain.code_index import get_cached_repo_index

        subdir = str(arguments.get("path", "") or "").strip() or None
        max_files = max(1, min(100, int(arguments.get("max_files", 40) or 40)))
        max_symbols = max(1, min(50, int(arguments.get("max_symbols_per_file", 20) or 20)))
        try:
            index = get_cached_repo_index(context.workspace, subdir=subdir)
            rendered = index.render_repo_map(max_files=max_files, max_symbols_per_file=max_symbols)
        except ValueError as exc:
            return ToolResult(tool=self.name, ok=False, content=str(exc), metadata=dict(context.metadata))
        context.update_metadata(symbol_count=len(index.symbols), subdir=subdir)
        return ToolResult(tool=self.name, ok=True, content=_trim_output(context, self.name, rendered), metadata=dict(context.metadata))


class CodeSearchTool(ToolDefinition):
    name = "code_search"
    description = "Hybrid AST + BM25 code search returning ranked classes/functions with exact file paths and line ranges."
    concurrency_safe = True
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Symbol name, concept, or keywords to locate in Python source code."},
            "path": {"type": "string", "description": "Optional relative subdirectory to restrict search."},
            "top_k": {"type": "integer", "minimum": 1, "maximum": 25},
        },
        "required": ["query"],
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        from app.domain.code_index import get_cached_repo_index

        query = str(arguments.get("query", "")).strip()
        if not query:
            return ToolResult(tool=self.name, ok=False, content="query must be non-empty", metadata=dict(context.metadata))
        subdir = str(arguments.get("path", "") or "").strip() or None
        top_k = max(1, min(25, int(arguments.get("top_k", 8) or 8)))
        try:
            index = get_cached_repo_index(context.workspace, subdir=subdir)
            hits = index.search(query, top_k=top_k)
        except ValueError as exc:
            return ToolResult(tool=self.name, ok=False, content=str(exc), metadata=dict(context.metadata))
        if not hits:
            context.update_metadata(query=query, hits=0)
            return ToolResult(tool=self.name, ok=True, content="<no matching code symbols>", metadata=dict(context.metadata))
        lines: list[str] = []
        for rank, hit in enumerate(hits, start=1):
            sym = hit.symbol
            lines.append(
                f"{rank}. {sym.path}:{sym.start_line}-{sym.end_line} | {sym.signature} "
                f"(score={hit.score:.2f}, bm25={hit.bm25_score:.2f}, sym={hit.symbol_score:.2f})"
            )
            if sym.docstring:
                lines.append(f"   doc: {sym.docstring}")
        context.update_metadata(query=query, hits=len(hits), top_path=hits[0].symbol.path)
        return ToolResult(tool=self.name, ok=True, content=_trim_output(context, self.name, "\n".join(lines)), metadata=dict(context.metadata))


class MemoryReadTool(ToolDefinition):
    name = "memory_read"
    description = "Read durable cross-session project memory entries (test commands, conventions, pitfalls)."
    concurrency_safe = True
    parameters = {
        "type": "object",
        "properties": {
            "category": {
                "type": "string",
                "enum": ["command", "architecture", "pitfall", "convention", "fact"],
            }
        },
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        from app.domain.memory import ProjectMemoryStore

        category = str(arguments.get("category", "") or "").strip() or None
        store = ProjectMemoryStore(context.session_root)
        entries = store.list_entries(category=category)
        if not entries:
            content = "<no project memory entries>"
        else:
            content = "\n".join(f"- [{item.category}] {item.key}: {item.content}" for item in entries)
        context.update_metadata(entry_count=len(entries), category=category)
        return ToolResult(tool=self.name, ok=True, content=content, metadata=dict(context.metadata))


class MemoryWriteTool(ToolDefinition):
    name = "memory_write"
    description = "Save or update a durable project memory fact (e.g., test command, build quirk, architecture note) for future sessions."
    parameters = {
        "type": "object",
        "properties": {
            "key": {"type": "string"},
            "content": {"type": "string"},
            "category": {
                "type": "string",
                "enum": ["command", "architecture", "pitfall", "convention", "fact"],
            },
        },
        "required": ["key", "content"],
    }

    def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        from app.domain.memory import ProjectMemoryStore

        key = str(arguments.get("key", "")).strip()
        content = str(arguments.get("content", "")).strip()
        category = str(arguments.get("category", "fact") or "fact").strip()
        if category not in {"command", "architecture", "pitfall", "convention", "fact"}:
            category = "fact"
        store = ProjectMemoryStore(context.session_root)
        entry = store.upsert(
            key=key,
            content=content,
            category=category,  # type: ignore[arg-type]
            source_session_id=context.session_id,
        )
        context.update_metadata(key=entry.key, category=entry.category)
        return ToolResult(
            tool=self.name,
            ok=True,
            content=f"Saved project memory [{entry.category}] {entry.key}: {entry.content}",
            metadata=dict(context.metadata),
        )


def _merge_subagent_evidence(
    parent_context: ToolContext,
    child_evidence: EvidenceState,
    subagent_type: str,
) -> dict[str, int]:
    """Monotonically merge read-only discoveries from a subagent back into parent EvidenceState.

    Safety invariant: a subagent can contribute observed_files, candidate_files,
    candidate_symbols, root_cause/confidence (if absent or higher), and verifier
    validation_summary, but NEVER directly advances the parent's phase into write/done.
    """
    parent = parent_context.evidence

    def _ordered_union(base: list[str], extra: list[str]) -> tuple[list[str], int]:
        merged = list(base)
        added = 0
        for item in extra:
            if item and item not in merged:
                merged.append(item)
                added += 1
        return merged, added

    observed, added_observed = _ordered_union(parent.observed_files, child_evidence.observed_files)
    candidates, added_candidates = _ordered_union(parent.candidate_files, child_evidence.candidate_files)
    symbols, added_symbols = _ordered_union(parent.candidate_symbols, child_evidence.candidate_symbols)

    updates: dict[str, Any] = {
        "observed_files": observed,
        "candidate_files": candidates,
        "candidate_symbols": symbols,
    }
    if not parent.root_cause and child_evidence.root_cause:
        updates["root_cause"] = child_evidence.root_cause
    if child_evidence.confidence > parent.confidence:
        updates["confidence"] = child_evidence.confidence
    if subagent_type == "verifier" and child_evidence.validation_summary and not parent.validation_summary:
        updates["validation_summary"] = child_evidence.validation_summary

    changed = (
        added_observed > 0
        or added_candidates > 0
        or added_symbols > 0
        or "root_cause" in updates
        or "confidence" in updates
        or "validation_summary" in updates
    )
    if changed:
        parent_context.save_evidence(parent.model_copy(update=updates))

    return {
        "observed_files": added_observed,
        "candidate_files": added_candidates,
        "candidate_symbols": added_symbols,
    }


def _coerce_mcp_content(result: dict[str, Any]) -> str:
    if "content" in result:
        content = result["content"]
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            lines: list[str] = []
            for item in content:
                if isinstance(item, dict) and "text" in item:
                    lines.append(str(item["text"]))
                else:
                    lines.append(json.dumps(item, ensure_ascii=False))
            return "\n".join(lines)
        return str(content)
    return json.dumps(result, ensure_ascii=False, indent=2)


__all__ = [
    "ApplyPatchTool",
    "BashTool",
    "BatchTool",
    "CodeSearchTool",
    "EditTool",
    "GlobTool",
    "GrepTool",
    "LsTool",
    "MCPTool",
    "MemoryReadTool",
    "MemoryWriteTool",
    "MultiEditTool",
    "PluginTool",
    "PreviewPatchTool",
    "QuestionTool",
    "ReadFileTool",
    "RepoMapTool",
    "RevertPatchTool",
    "RunShellTool",
    "SkillTool",
    "TaskTool",
    "TodoReadTool",
    "TodoWriteTool",
    "ToolDefinition",
    "UpdateEvidenceTool",
    "WebFetchTool",
    "WebSearchTool",
    "WriteFileTool",
    "build_mcp_tools",
]

from __future__ import annotations

from pathlib import Path
from typing import Literal

from app.agents import AgentProfile, get_agent_profile
from app.config import AgentConfig, AppliedPatch, EvidenceState, PendingPatch, ToolResult
from app.domain.plugin import build_plugin_manager
from app.domain.permission import PermissionError, PermissionEvaluator
from app.tool_context import ToolContext
from app.domain.tool.definitions import (
    ApplyPatchTool,
    BatchTool,
    BashTool,
    CodeSearchTool,
    EditTool,
    GlobTool,
    GrepTool,
    ListWorkspaceFilesTool,
    LsTool,
    MemoryReadTool,
    MemoryWriteTool,
    MultiEditTool,
    PluginTool,
    PreviewPatchTool,
    QuestionTool,
    ReadFileTool,
    RepoMapTool,
    RevertPatchTool,
    RunShellTool,
    SkillTool,
    TaskTool,
    TodoReadTool,
    TodoWriteTool,
    ToolDefinition,
    UpdateEvidenceTool,
    WebFetchTool,
    WebSearchTool,
    WriteFileTool,
    build_mcp_tools,
)
from app.truncation import TruncationManager
from app.custom_tools import ExternalCommandTool


class ToolRegistry:
    def __init__(
        self,
        config: AgentConfig,
        confirm_policy: str | None = None,
        confirm_callback=None,
        session_mode: Literal["build", "plan"] = "build",
    ) -> None:
        self.config = config
        self.confirm_policy = confirm_policy or config.confirm_policy
        self.confirm_callback = confirm_callback
        self.session_mode = session_mode
        self.tools_locked = False
        self.agent_name = config.agent_name
        self.agent_profile: AgentProfile = get_agent_profile(config, config.agent_name)
        self.evidence_state = EvidenceState()
        self.persist_evidence = None
        self.token_budget = None
        self.pending_patches: dict[str, PendingPatch] = {}
        self.applied_patches: dict[str, AppliedPatch] = {}
        self.truncation = TruncationManager(config.resolved_session_dir)
        self._plugin_manager = build_plugin_manager(config.plugins, config.resolved_workspace) if config.plugins else None
        self._tools: dict[str, ToolDefinition] = {
            "bash": BashTool(),
            "read_file": ReadFileTool(),
            "list_workspace_files": ListWorkspaceFilesTool(),
            "ls": LsTool(),
            "glob": GlobTool(),
            "grep": GrepTool(),
            "repo_map": RepoMapTool(),
            "code_search": CodeSearchTool(),
            "question": QuestionTool(),
            "webfetch": WebFetchTool(),
            "websearch": WebSearchTool(),
            "batch": BatchTool(),
            "todo": TodoReadTool(),
            "todowrite": TodoWriteTool(),
            "write_file": WriteFileTool(confirm_callback, self.applied_patches),
            "edit": EditTool(confirm_callback, self.applied_patches),
            "multiedit": MultiEditTool(confirm_callback, self.applied_patches),
            "preview_patch": PreviewPatchTool(self.pending_patches),
            "apply_patch": ApplyPatchTool(self.pending_patches, confirm_callback, self.applied_patches),
            "revert_patch": RevertPatchTool(self.applied_patches, confirm_callback),
            "task": TaskTool(config, confirm_callback),
            "skill": SkillTool(config),
            "memory_read": MemoryReadTool(),
            "memory_write": MemoryWriteTool(),
            "update_evidence": UpdateEvidenceTool(),
        }
        for tool_config in config.custom_tools:
            tool = ExternalCommandTool(tool_config, config.resolved_workspace)
            self._tools[tool.name] = tool
        self._mcp_clients = []
        if config.mcp_servers:
            mcp_tools, clients = build_mcp_tools(config.mcp_servers, config.resolved_workspace)
            self._tools.update(mcp_tools)
            self._mcp_clients = clients
        if self._plugin_manager is not None:
            for spec in self._plugin_manager.tool_specs():
                tool = PluginTool(spec, self._plugin_manager)
                self._tools[tool.name] = tool

    def describe(self) -> list[dict[str, object]]:
        if self.tools_locked:
            return []
        specs = [tool.spec() for tool in self._visible_tools()]
        if self.config.sandbox.backend == "docker":
            docker_desc = (
                f"Run a Linux command inside an ephemeral isolated Docker container "
                f"(workdir={self.config.sandbox.workspace_mount}, shell={self.config.sandbox.shell_executable}) "
                f"with the repository environment preinstalled. Reserve bash for running unit tests "
                f"(pytest or ./tests/runtests.py) and single-call python checks (each call uses a fresh --rm container, "
                f"so write and run any /tmp script in the same bash call); NEVER run git commands inside Docker "
                f"(alternates point to host paths). ALWAYS prefer grep/glob/read_file instead of shell grep/sed/cat. "
                f"Use POSIX bash syntax ('&&', 'pytest', './tests/runtests.py'); do NOT use Windows PowerShell cmdlets."
            )
            for item in specs:
                fn = item.get("function")
                if isinstance(fn, dict) and fn.get("name") in {"bash", "run_shell"}:
                    fn["description"] = docker_desc
        if self._plugin_manager is None:
            return specs
        return [self._plugin_manager.apply_tool_definition(item["function"]["name"], item) for item in specs]

    def is_concurrency_safe(self, name: str) -> bool:
        resolved_name = "bash" if name == "run_shell" else name
        tool = self._tools.get(resolved_name)
        return bool(tool is not None and getattr(tool, "concurrency_safe", False))

    def close(self) -> None:
        for client in self._mcp_clients:
            try:
                client.close()
            except Exception:
                continue
        self._mcp_clients = []

    def execute(self, name: str, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        if self.tools_locked:
            return ToolResult(tool=name, ok=False, content="tool execution is disabled because maximum steps were reached")
        resolved_name = "bash" if name == "run_shell" else name
        if resolved_name in self._disabled_tool_set():
            return ToolResult(
                tool=name,
                ok=False,
                content=f"{name} is disabled by runtime configuration",
                metadata={**dict(context.metadata), "block_kind": "disabled_tool"},
            )
        tool = self._tools.get(resolved_name)
        if tool is None:
            return ToolResult(tool=name, ok=False, content=f"unknown tool: {name}")
        if resolved_name not in {item.name for item in self._visible_tools()}:
            return ToolResult(tool=name, ok=False, content=self._unavailable_tool_message(name), metadata=dict(context.metadata))
        try:
            self._enforce_permission_rules(resolved_name, arguments)
            if resolved_name == "bash":
                self._ensure_shell_allowed(str(arguments.get("command", "")))
            if self.config.enable_evidence_gating:
                if resolved_name == "preview_patch":
                    blocked = self._ensure_preview_allowed(str(arguments.get("path", "")))
                    if blocked is not None:
                        return blocked
                if resolved_name in {"write_file", "edit", "multiedit"}:
                    blocked = self._ensure_write_allowed(resolved_name, str(arguments.get("path", "")))
                    if blocked is not None:
                        return blocked
                if resolved_name == "apply_patch":
                    blocked = self._ensure_write_allowed(resolved_name, self._apply_target_path(arguments))
                    if blocked is not None:
                        return blocked
            elif self.session_mode == "plan" and resolved_name in {
                "preview_patch",
                "write_file",
                "edit",
                "multiedit",
                "apply_patch",
                "revert_patch",
            }:
                raise PermissionError(f"{resolved_name} is disabled in plan mode")
            result = tool.execute(arguments, context)
            if name == "run_shell" and result.tool == "bash":
                result.tool = "run_shell"
            return result
        except PermissionError as exc:
            return ToolResult(tool=name, ok=False, content=str(exc), metadata={"block_kind": "fatal_blocked"})
        except Exception as exc:
            return ToolResult(tool=name, ok=False, content=f"{type(exc).__name__}: {exc}")

    def guard_doom_loop(
        self,
        tool_name: str,
        arguments: dict[str, object],
        *,
        reason: str | None = None,
    ) -> ToolResult | None:
        try:
            evaluator = PermissionEvaluator(self.agent_profile.permission_rules, ask_callback=self.confirm_callback)
            subject = f"{tool_name}:{self._permission_subject(tool_name, arguments)}"
            default_action = "deny" if (self.confirm_policy.strip().lower() == "never" or self.confirm_callback is None) else "ask"
            evaluator.enforce("doom_loop", subject=subject, default=default_action, subject_type="tool")
            return None
        except PermissionError as exc:
            detail = f"{exc} | {reason}" if reason else str(exc)
            return ToolResult(
                tool="doom_loop",
                ok=False,
                content=detail,
                metadata={"block_kind": "doom_loop", "original_tool": tool_name},
            )

    def set_evidence_state(self, evidence: EvidenceState, persist_callback=None) -> None:
        self.evidence_state = evidence.model_copy(deep=True)
        self.persist_evidence = persist_callback

    def make_context(self, session_id: str, messages: list[dict[str, object]]) -> ToolContext:
        return ToolContext(
            session_id=session_id,
            agent_name=self.agent_name,
            session_mode=self.session_mode,
            workspace=self.config.resolved_workspace,
            session_root=self.config.resolved_session_dir,
            messages=messages,
            agent_profile=self.agent_profile,
            confirm_policy=self.confirm_policy,
            command_timeout_seconds=self.config.command_timeout_seconds,
            max_output_chars=self.config.max_tool_output_chars,
            truncation=self.truncation,
            evidence=self.evidence_state.model_copy(deep=True),
            execute_tool=self.execute,
            persist_evidence=self.persist_evidence,
            is_concurrency_safe=self.is_concurrency_safe,
            token_budget=self.token_budget,
            sandbox=self.config.sandbox,
        )

    def _visible_tools(self) -> list[ToolDefinition]:
        visible = self._visible_tool_names()
        return [tool for name, tool in self._tools.items() if name in visible]

    def _disabled_tool_set(self) -> set[str]:
        disabled = {name.strip() for name in self.config.disabled_tools if name and name.strip()}
        if "run_shell" in disabled:
            disabled.add("bash")
        return disabled

    def _visible_tool_names(self) -> list[str]:
        profile = self.agent_profile
        disabled = self._disabled_tool_set()
        if profile.visible_tools:
            if self.config.strict_visible_tools:
                normalized = ["bash" if name == "run_shell" else name for name in profile.visible_tools]
                visible = list(dict.fromkeys(name for name in normalized if name in self._tools))
            else:
                visible = [*profile.visible_tools, *[name for name in self._tools if name not in profile.visible_tools]]
        else:
            visible = list(self._tools)
        if disabled:
            visible = [name for name in visible if name not in disabled]
        write_tools = {"write_file", "edit", "multiedit", "preview_patch", "apply_patch", "revert_patch"}
        if self.session_mode == "plan":
            return [name for name in visible if name not in write_tools]
        if not self.config.enable_evidence_gating:
            return visible
        phase = self.evidence_state.phase
        if phase == "localize":
            visible = [name for name in visible if name not in write_tools]
        elif phase == "propose_patch":
            visible = [name for name in visible if name not in {"write_file", "edit", "multiedit", "apply_patch", "revert_patch"}]
        elif phase == "apply_patch":
            visible = [name for name in visible if name not in {"write_file"}]
        elif phase == "validate":
            visible = [name for name in visible if name not in (write_tools - {"revert_patch"})]
        elif phase == "done":
            visible = [name for name in visible if name not in write_tools]
        return visible

    def _ensure_preview_allowed(self, path: str) -> ToolResult | None:
        if self.session_mode == "plan":
            raise PermissionError("preview_patch is disabled in plan mode")
        missing = self.evidence_state.missing_for_preview()
        if path and not self._is_preview_target_relevant(path):
            missing.append(f"target path {path} is not yet established as relevant")
        if missing:
            return self._recoverable_block(
                "preview_patch",
                reason=", ".join(missing),
                next_step="read the file or refine patch_plan/update_evidence to explain why this file is relevant",
            )
        return None

    def _ensure_write_allowed(self, tool_name: str, target_path: str) -> ToolResult | None:
        if self.session_mode == "plan":
            raise PermissionError(f"{tool_name} is disabled in plan mode")
        missing = self.evidence_state.missing_for_write()
        if target_path and not self._path_matches_candidates(target_path):
            missing.append(f"target path {target_path} is not included in candidate_files")
        if tool_name == "apply_patch" and not target_path:
            missing.append("a valid preview_patch result")
        if missing:
            next_step = "call update_evidence after locating candidate files, recording a root cause, and raising confidence before editing"
            if tool_name == "apply_patch":
                next_step = "call preview_patch for the target file, then update evidence to apply_patch before retrying"
            return self._recoverable_block(tool_name, reason=", ".join(missing), next_step=next_step)
        return None

    def _ensure_shell_allowed(self, command: str) -> None:
        if self.session_mode != "plan":
            return
        lowered = command.lower()
        blocked_tokens = [
            ">",
            ">>",
            "set-content",
            "add-content",
            "out-file",
            "new-item",
            "copy-item",
            "move-item",
            "rename-item",
            "git add",
            "git commit",
            "git push",
            "pip install",
            "npm install",
        ]
        if any(token in lowered for token in blocked_tokens):
            raise PermissionError("state-changing shell commands are disabled in plan mode")

    def _enforce_permission_rules(self, name: str, arguments: dict[str, object]) -> None:
        evaluator = PermissionEvaluator(self.agent_profile.permission_rules, ask_callback=self.confirm_callback)
        subject = self._permission_subject(name, arguments)
        subject_type = self._permission_subject_type(name)
        default = "allow"
        evaluator.enforce(name, subject=subject, default=default, subject_type=subject_type)

    def _permission_subject(self, name: str, arguments: dict[str, object]) -> str:
        if name in {"run_shell", "bash"}:
            return str(arguments.get("command", "*"))
        if name in {"read_file", "write_file", "edit", "multiedit", "preview_patch", "list_workspace_files", "ls", "glob", "grep"}:
            return str(arguments.get("path", arguments.get("pattern", "*")))
        if name == "apply_patch":
            patch_id = str(arguments.get("patch_id", ""))
            pending = self.pending_patches.get(patch_id)
            if pending is not None:
                return pending.path
            return patch_id or "*"
        if name == "task":
            return str(arguments.get("subagent_type", "*"))
        if name == "skill":
            return str(arguments.get("name", "*"))
        if name in {"todo", "todowrite", "question", "batch"}:
            return name
        if name.startswith("plugin."):
            return name
        return name

    def _permission_subject_type(self, name: str) -> str:
        if name in {"run_shell", "bash"}:
            return "command"
        if name in {"read_file", "write_file", "edit", "multiedit", "preview_patch", "apply_patch", "list_workspace_files", "ls", "glob", "grep"}:
            return "path"
        if name == "task":
            return "subagent"
        if name == "skill":
            return "skill"
        return "tool"

    def _apply_target_path(self, arguments: dict[str, object]) -> str:
        patch_id = str(arguments.get("patch_id", ""))
        pending = self.pending_patches.get(patch_id)
        return pending.path if pending is not None else ""

    def _path_matches_candidates(self, target_path: str) -> bool:
        if not self.evidence_state.candidate_files:
            return False
        resolved_target = self._normalize_path(target_path)
        return any(self._normalize_path(item) == resolved_target for item in self.evidence_state.candidate_files if item)

    def _path_was_observed(self, target_path: str) -> bool:
        if not self.evidence_state.observed_files:
            return False
        resolved_target = self._normalize_path(target_path)
        return any(self._normalize_path(item) == resolved_target for item in self.evidence_state.observed_files if item)

    def _is_preview_target_relevant(self, target_path: str) -> bool:
        if self._path_matches_candidates(target_path) or self._path_was_observed(target_path):
            return True
        normalized = self._normalize_path(target_path)
        filename = Path(normalized).name.lower()
        patch_plan = (self.evidence_state.patch_plan or "").lower()
        if filename and filename in patch_plan:
            return True
        symbol_hints = [item.lower() for item in self.evidence_state.candidate_symbols]
        return any(hint and (hint in filename or filename.startswith(hint)) for hint in symbol_hints)

    def _normalize_path(self, path_text: str) -> str:
        path = self.config.resolved_workspace / path_text if not Path(path_text).is_absolute() else Path(path_text)
        return str(path.resolve())

    def _evidence_error(self, tool_name: str, missing: list[str], *, next_step: str) -> str:
        phase = self.evidence_state.phase
        missing_text = ", ".join(missing) if missing else "none"
        return "\n".join(
            [
                f"{tool_name} is blocked by evidence requirements.",
                f"Current phase: {phase}",
                f"Missing evidence: {missing_text}",
                f"Candidate files: {', '.join(self.evidence_state.candidate_files) or 'none'}",
                f"Candidate symbols: {', '.join(self.evidence_state.candidate_symbols) or 'none'}",
                f"Root cause: {self.evidence_state.root_cause or 'none'}",
                f"Confidence: {self.evidence_state.confidence:.2f}",
                f"Patch plan: {self.evidence_state.patch_plan or 'none'}",
                f"Next step: {next_step}.",
            ]
        )

    def _recoverable_block(self, tool_name: str, *, reason: str, next_step: str) -> ToolResult:
        short = "\n".join(
            [
                f"{tool_name} blocked: recoverable_blocked",
                f"phase={self.evidence_state.phase}",
                f"reason={reason}",
                f"next={next_step}",
            ]
        )
        debug = self._evidence_error(tool_name, [reason], next_step=next_step)
        return ToolResult(
            tool=tool_name,
            ok=False,
            content=short,
            metadata={"block_kind": "recoverable_blocked", "debug": debug},
        )

    def _unavailable_tool_message(self, name: str) -> str:
        if name == "apply_patch":
            if self.session_mode == "plan":
                return "apply_patch is not available in plan mode."
            if self.evidence_state.phase == "propose_patch":
                return self._recoverable_block(
                    "apply_patch",
                    reason="phase must be apply_patch and a previewed patch_id must exist",
                    next_step="preview the change, then update evidence to apply_patch before applying it",
                ).content
            if self.evidence_state.phase == "localize":
                return self._recoverable_block(
                    "apply_patch",
                    reason=", ".join(self.evidence_state.missing_for_write()),
                    next_step="finish localization, then record a patch plan and move to apply_patch",
                ).content
        if name in {"write_file", "edit", "multiedit"} and self.evidence_state.phase == "propose_patch":
            return self._recoverable_block(
                name,
                reason="phase must be apply_patch for direct writes",
                next_step="preview the change first or move to apply_patch with a concrete patch plan",
            ).content
        if name in {"write_file", "edit", "multiedit"} and self.evidence_state.phase == "localize":
            return self._recoverable_block(
                name,
                reason=", ".join(self.evidence_state.missing_for_write()),
                next_step="finish localization and patch planning before attempting a direct file write",
            ).content
        if name == "preview_patch" and self.evidence_state.phase in {"localize", "validate", "done"}:
            return self._recoverable_block(
                "preview_patch",
                reason=", ".join(self.evidence_state.missing_for_preview()),
                next_step="use update_evidence to move into propose_patch with a concrete patch plan",
            ).content
        return f"{name} is not available for the current agent/mode"

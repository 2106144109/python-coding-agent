from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Literal

from dotenv import dotenv_values, load_dotenv
from pydantic import BaseModel, ConfigDict, Field, ValidationError


load_dotenv(override=True)


GLOBAL_CONFIG_HOME_ENV = "CODING_AGENT_HOME"
DEFAULT_GLOBAL_CONFIG_DIR = ".coding-agent"


class ConfigError(Exception):
    pass


class ProviderConfig(BaseModel):
    api_key_env: str = "OPENAI_API_KEY"
    model: str = "gpt-4.1-mini"
    base_url: str | None = None
    fallback_models: list[str] = Field(default_factory=list)
    max_retries: int = 2
    retry_base_delay_seconds: float = 0.5


class WorkspaceConfig(BaseModel):
    root: str = "."
    session_dir: str = ".agent_sessions"
    storage_backend: Literal["json", "sqlite"] = "json"


class RuntimeConfig(BaseModel):
    max_turns: int = 8
    max_tool_output_chars: int = 8000
    command_timeout_seconds: int = 20
    stream_output: bool = True
    doom_loop_threshold: int = 3
    continue_loop_on_deny: bool = False
    max_compactions_per_run: int = 1
    context_window_tokens: int = 64000
    compaction_trigger_ratio: float = 0.70
    agent_name: str = "build"
    include_workspace_tree: bool = False
    max_workspace_tree_entries: int = 40
    disabled_tools: list[str] = Field(default_factory=list)
    strict_visible_tools: bool = False
    enable_evidence_gating: bool = True
    require_post_edit_validation: bool = False
    enable_context_compaction: bool = True
    max_parallel_tools: int = 4
    max_consecutive_doom_blocks: int = 3
    enable_doom_loop: bool = True
    max_total_tokens: int = 0
    max_total_steps: int = 0
    enforce_preflight_budget: bool = False
    max_output_tokens_per_call: int = 0
    min_output_tokens_for_call: int = 256
    enable_candidate_patch_tracking: bool = False
    verifier_mode: Literal["off", "self_reflect", "independent_judge_only", "independent_repair"] = "off"
    verifier_max_invocations: int = 1
    verifier_max_repairs: int = 1
    verifier_stagnation_bash_turns: int = 6
    verifier_blind_edit_steps: int = 6
    verifier_budget_reserve_tokens: int = 100000
    verifier_step_reserve: int = 6
    verifier_max_steps: int = 8
    repair_max_steps: int = 6
    verifier_isolated_workspace: bool = True


class PermissionsConfig(BaseModel):
    confirm_policy: str = "always"
    rules: list[dict[str, Any]] = Field(default_factory=list)


class LoggingConfig(BaseModel):
    usage_summary: bool = True


class SandboxConfig(BaseModel):
    backend: Literal["host", "docker"] = "host"
    docker_image: str = "python:3.12-slim"
    memory_limit: str = "512m"
    cpu_limit: str = "1.0"
    pids_limit: int = 128
    network_mode: str = "none"
    read_only_root: bool = True
    workspace_mount: str = "/workspace"
    fallback_to_host: bool = False
    shell_executable: str = "/bin/sh"
    env_setup_command: str | None = None
    tmpfs_mount: str = "/tmp:rw,noexec,nosuid,size=64m"


class CustomToolConfig(BaseModel):
    name: str
    description: str
    parameters: dict[str, Any]
    command: list[str]
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    passthrough_workspace: bool = True
    timeout_seconds: int = 30


class MCPServerConfig(BaseModel):
    name: str
    command: list[str]
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    timeout_seconds: int = 30


class PluginConfig(BaseModel):
    name: str
    path: str
    enabled: bool = True


class ToolsConfig(BaseModel):
    custom: list[CustomToolConfig] = Field(default_factory=list)
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)


class ProjectConfig(BaseModel):
    provider: ProviderConfig = Field(default_factory=ProviderConfig)
    workspace: WorkspaceConfig = Field(default_factory=WorkspaceConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    permissions: PermissionsConfig = Field(default_factory=PermissionsConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    agents: dict[str, dict[str, Any]] = Field(default_factory=dict)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    plugins: list[PluginConfig] = Field(default_factory=list)


class AgentConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    model_name: str = Field(default="gpt-4.1-mini", alias="MODEL_NAME")
    openai_base_url: str | None = Field(default=None, alias="OPENAI_BASE_URL")
    fallback_models: list[str] = Field(default_factory=list)
    max_retries: int = Field(default=2, alias="LLM_MAX_RETRIES")
    retry_base_delay_seconds: float = Field(default=0.5, alias="LLM_RETRY_BASE_DELAY")
    workspace_dir: Path = Field(default=Path("."), alias="WORKSPACE_DIR")
    session_dir: Path = Field(default=Path(".agent_sessions"), alias="SESSION_DIR")
    storage_backend: Literal["json", "sqlite"] = Field(default="json", alias="STORAGE_BACKEND")
    max_turns: int = Field(default=8, alias="MAX_TURNS")
    max_tool_output_chars: int = Field(default=8000, alias="MAX_TOOL_OUTPUT_CHARS")
    command_timeout_seconds: int = Field(default=20, alias="COMMAND_TIMEOUT_SECONDS")
    stream_output: bool = Field(default=True, alias="STREAM_OUTPUT")
    confirm_policy: str = Field(default="always", alias="CONFIRM_POLICY")
    doom_loop_threshold: int = Field(default=3, alias="DOOM_LOOP_THRESHOLD")
    continue_loop_on_deny: bool = Field(default=False, alias="CONTINUE_LOOP_ON_DENY")
    max_compactions_per_run: int = Field(default=1, alias="MAX_COMPACTIONS_PER_RUN")
    context_window_tokens: int = Field(default=64000, alias="CONTEXT_WINDOW_TOKENS")
    compaction_trigger_ratio: float = Field(default=0.70, alias="COMPACTION_TRIGGER_RATIO")
    agent_name: str = Field(default="build", alias="AGENT_NAME")
    agent_profile_file: Path | None = Field(default=None, alias="AGENT_PROFILE_FILE")
    global_instruction_file: Path | None = Field(default=None, alias="GLOBAL_INSTRUCTION_FILE")
    extra_instruction_files: str = Field(default="", alias="EXTRA_INSTRUCTION_FILES")
    extra_system_prompt: str = Field(default="", alias="EXTRA_SYSTEM_PROMPT")
    skill_paths: str = Field(default="", alias="SKILL_PATHS")
    skill_urls: str = Field(default="", alias="SKILL_URLS")
    include_workspace_tree: bool = Field(default=False, alias="INCLUDE_WORKSPACE_TREE")
    max_workspace_tree_entries: int = Field(default=40, alias="MAX_WORKSPACE_TREE_ENTRIES")
    disabled_tools: list[str] = Field(default_factory=list)
    strict_visible_tools: bool = Field(default=False, alias="STRICT_VISIBLE_TOOLS")
    enable_evidence_gating: bool = Field(default=True, alias="ENABLE_EVIDENCE_GATING")
    require_post_edit_validation: bool = Field(default=False, alias="REQUIRE_POST_EDIT_VALIDATION")
    enable_context_compaction: bool = Field(default=True, alias="ENABLE_CONTEXT_COMPACTION")
    max_parallel_tools: int = Field(default=4, alias="MAX_PARALLEL_TOOLS")
    max_consecutive_doom_blocks: int = Field(default=3, alias="MAX_CONSECUTIVE_DOOM_BLOCKS")
    enable_doom_loop: bool = Field(default=True, alias="ENABLE_DOOM_LOOP")
    max_total_tokens: int = Field(default=0, alias="MAX_TOTAL_TOKENS")
    max_total_steps: int = Field(default=0, alias="MAX_TOTAL_STEPS")
    enforce_preflight_budget: bool = Field(default=False, alias="ENFORCE_PREFLIGHT_BUDGET")
    max_output_tokens_per_call: int = Field(default=0, alias="MAX_OUTPUT_TOKENS_PER_CALL")
    min_output_tokens_for_call: int = Field(default=256, alias="MIN_OUTPUT_TOKENS_FOR_CALL")
    enable_candidate_patch_tracking: bool = Field(default=False, alias="ENABLE_CANDIDATE_PATCH_TRACKING")
    verifier_mode: Literal["off", "self_reflect", "independent_judge_only", "independent_repair"] = Field(
        default="off",
        alias="VERIFIER_MODE",
    )
    verifier_max_invocations: int = Field(default=1, alias="VERIFIER_MAX_INVOCATIONS")
    verifier_max_repairs: int = Field(default=1, alias="VERIFIER_MAX_REPAIRS")
    verifier_stagnation_bash_turns: int = Field(default=6, alias="VERIFIER_STAGNATION_BASH_TURNS")
    verifier_blind_edit_steps: int = Field(default=6, alias="VERIFIER_BLIND_EDIT_STEPS")
    verifier_budget_reserve_tokens: int = Field(default=100000, alias="VERIFIER_BUDGET_RESERVE_TOKENS")
    verifier_step_reserve: int = Field(default=6, alias="VERIFIER_STEP_RESERVE")
    verifier_max_steps: int = Field(default=8, alias="VERIFIER_MAX_STEPS")
    repair_max_steps: int = Field(default=6, alias="REPAIR_MAX_STEPS")
    verifier_isolated_workspace: bool = Field(default=True, alias="VERIFIER_ISOLATED_WORKSPACE")
    usage_summary: bool = Field(default=True, alias="USAGE_SUMMARY")
    project_config_path: Path | None = None
    project_agents: dict[str, dict[str, Any]] = Field(default_factory=dict)
    global_permission_rules: list[dict[str, Any]] = Field(default_factory=list)
    custom_tools: list[CustomToolConfig] = Field(default_factory=list)
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)
    plugins: list[PluginConfig] = Field(default_factory=list)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)

    @classmethod
    def load(
        cls,
        *,
        config_path: str | Path | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> AgentConfig:
        env_data = _load_env_defaults()
        global_path, project_path = _resolve_project_config_path(config_path)
        project = _load_project_config(global_path, project_path)
        merged: dict[str, Any] = dict(env_data)
        _apply_project_defaults(merged, project)
        if project_path is not None:
            merged["project_config_path"] = project_path
        merged["project_agents"] = project.agents
        merged["global_permission_rules"] = project.permissions.rules
        merged["custom_tools"] = [item.model_copy(deep=True) for item in project.tools.custom]
        merged["mcp_servers"] = [item.model_copy(deep=True) for item in project.tools.mcp_servers]
        merged["plugins"] = [item.model_copy(deep=True) for item in project.plugins]
        merged["sandbox"] = project.sandbox.model_copy(deep=True)
        if overrides:
            merged.update({key: value for key, value in overrides.items() if value is not None})
        try:
            return cls.model_validate(merged)
        except ValidationError as exc:
            raise ConfigError(str(exc)) from exc

    @property
    def resolved_workspace(self) -> Path:
        return self.workspace_dir.resolve()

    @property
    def effective_openai_base_url(self) -> str | None:
        if self.openai_base_url:
            return self.openai_base_url
        lowered = self.model_name.lower()
        if "deepseek" in lowered:
            return "https://api.deepseek.com"
        return None

    @property
    def resolved_session_dir(self) -> Path:
        base = self.session_dir if self.session_dir.is_absolute() else self.resolved_workspace / self.session_dir
        return base.resolve()

    @property
    def resolved_global_instruction_file(self) -> Path | None:
        return self._resolve_optional_path(self.global_instruction_file)

    @property
    def resolved_agent_profile_file(self) -> Path | None:
        return self._resolve_optional_path(self.agent_profile_file)

    @property
    def parsed_extra_instruction_files(self) -> list[Path]:
        return _parse_path_list(self.extra_instruction_files, self.resolved_workspace)

    @property
    def parsed_extra_instruction_urls(self) -> list[str]:
        return _parse_url_list(self.extra_instruction_files)

    @property
    def parsed_skill_paths(self) -> list[Path]:
        return _parse_path_list(self.skill_paths, self.resolved_workspace)

    @property
    def parsed_skill_urls(self) -> list[str]:
        return _parse_url_list(self.skill_urls)

    def _resolve_optional_path(self, path: Path | None) -> Path | None:
        if path is None:
            return None
        return path.resolve() if path.is_absolute() else (self.resolved_workspace / path).resolve()


class RunResult(BaseModel):
    command: str
    returncode: int
    stdout: str
    stderr: str
    truncated: bool = False


class ToolResult(BaseModel):
    tool: str
    ok: bool
    content: str
    metadata: dict[str, object] = Field(default_factory=dict)


EvidencePhase = Literal[
    "localize",
    "propose_patch",
    "apply_patch",
    "validate",
    "done",
]

EVIDENCE_LOCALIZE_PHASES: tuple[EvidencePhase, ...] = ("localize",)
EVIDENCE_PREVIEW_PHASES: tuple[EvidencePhase, ...] = ("propose_patch", "apply_patch")
EVIDENCE_WRITE_PHASES: tuple[EvidencePhase, ...] = ("apply_patch",)


class EvidenceState(BaseModel):
    phase: EvidencePhase = "localize"
    candidate_files: list[str] = Field(default_factory=list)
    observed_files: list[str] = Field(default_factory=list)
    candidate_symbols: list[str] = Field(default_factory=list)
    root_cause: str | None = None
    confidence: float = 0.0
    verification_plan: list[str] = Field(default_factory=list)
    patch_plan: str | None = None
    modifications_applied: bool = False
    validation_complete: bool = False
    validation_summary: str | None = None

    def missing_for_preview(self) -> list[str]:
        missing: list[str] = []
        if self.phase not in EVIDENCE_PREVIEW_PHASES:
            missing.append("phase must be propose_patch or apply_patch")
        if not self.root_cause:
            missing.append("root_cause")
        if not self.patch_plan:
            missing.append("patch_plan")
        return missing

    def missing_for_write(self) -> list[str]:
        missing: list[str] = []
        if self.phase not in EVIDENCE_WRITE_PHASES:
            missing.append("phase must be apply_patch")
        if not self.candidate_files:
            missing.append("candidate_files")
        if not self.root_cause:
            missing.append("root_cause")
        if self.confidence < 0.7:
            missing.append(f"confidence >= 0.7 (current: {self.confidence:.2f})")
        if not self.patch_plan:
            missing.append("patch_plan")
        return missing

    def requires_validation(self) -> bool:
        return self.modifications_applied and not self.validation_complete


class PendingPatch(BaseModel):
    patch_id: str
    path: str
    old_text: str
    new_text: str
    replace_all: bool
    diff: str
    base_sha256: str = ""
    evidence_phase: EvidencePhase = "localize"
    confidence: float = 0.0
    root_cause: str | None = None
    patch_plan: str | None = None


class AppliedPatch(BaseModel):
    patch_id: str
    path: str
    before_content: str
    after_content: str
    before_sha256: str
    after_sha256: str
    diff: str


class PromptContext(BaseModel):
    session_id: str
    agent_name: str
    confirm_policy: Literal["always", "never"] | str
    session_mode: Literal["build", "plan"]
    mode_switched: bool = False
    previous_mode: Literal["build", "plan"] | None = None
    max_steps_reached: bool = False
    tool_repeat_warning: str | None = None
    blocked_reason: str | None = None
    enable_evidence_gating: bool = True
    evidence: EvidenceState = Field(default_factory=EvidenceState)


class SessionState(BaseModel):
    mode: Literal["build", "plan"] = "build"
    agent_name: str | None = None
    parent_session_id: str | None = None
    messages: list[dict[str, object]] = Field(default_factory=list)
    evidence: EvidenceState = Field(default_factory=EvidenceState)

#加载环境配置，返回一个普通字典。
def _load_env_defaults() -> dict[str, Any]:
    raw: dict[str, Any] = {}
    global_dir = _resolve_global_config_dir()
    env_paths = [global_dir / ".env", Path.cwd() / ".env"]
    for path in env_paths:
        if not path.exists() or not path.is_file():
            continue
        raw.update({key: value for key, value in dotenv_values(path).items() if value is not None})
    raw.update({key: value for key, value in os.environ.items() if value is not None})
    return raw


def _resolve_global_config_dir() -> Path:
    configured = os.environ.get(GLOBAL_CONFIG_HOME_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path.home() / DEFAULT_GLOBAL_CONFIG_DIR).resolve()


def _resolve_project_config_path(config_path: str | Path | None) -> tuple[Path | None, Path | None]:
    global_path = _find_config_in_directory(_resolve_global_config_dir())
    if config_path is not None:
        path = Path(config_path)
        return global_path, path.resolve()
    return global_path, _find_config_in_directory(Path.cwd())


def _find_config_in_directory(directory: Path) -> Path | None:
    for candidate_name in ("coding-agent.json", "coding-agent.jsonc"):
        candidate = directory / candidate_name
        if candidate.exists() and candidate.is_file():
            return candidate.resolve()
    return None


def _load_project_config(global_path: Path | None, project_path: Path | None) -> ProjectConfig:
    merged = _merge_dicts(_read_project_config_data(global_path), _read_project_config_data(project_path))
    if not merged:
        return ProjectConfig()
    try:
        return ProjectConfig.model_validate(merged)
    except ValidationError as exc:
        path = project_path or global_path
        raise ConfigError(f"Invalid project config {path}: {exc}") from exc

#作用是读取一个项目配置 JSON 文件，并返回普通 dict
def _read_project_config_data(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Unable to read config file: {path}") from exc
    try:
        data = json.loads(_strip_json_comments(raw))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in config file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Invalid JSON in config file {path}: root value must be an object")
    return data

#@作用是读取一个项目配置 JSON 文件，并返回普通 dict
def _merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    if not base:
        return dict(override)
    merged = dict(base)
    for key, value in override.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = _merge_dicts(existing, value)
        else:
            merged[key] = value
    return merged

#作用是把 ProjectConfig 里的配置项转换成 AgentConfig 使用的键，并写入 target 字典。
def _apply_project_defaults(target: dict[str, Any], project: ProjectConfig) -> None:
    target["MODEL_NAME"] = project.provider.model
    target["OPENAI_BASE_URL"] = project.provider.base_url
    target["fallback_models"] = list(project.provider.fallback_models)
    target["LLM_MAX_RETRIES"] = project.provider.max_retries
    target["LLM_RETRY_BASE_DELAY"] = project.provider.retry_base_delay_seconds
    api_key = os.environ.get(project.provider.api_key_env, "")
    if api_key:
        target["OPENAI_API_KEY"] = api_key
    target["WORKSPACE_DIR"] = project.workspace.root
    target["SESSION_DIR"] = project.workspace.session_dir
    target["STORAGE_BACKEND"] = project.workspace.storage_backend
    target["MAX_TURNS"] = project.runtime.max_turns
    target["MAX_TOOL_OUTPUT_CHARS"] = project.runtime.max_tool_output_chars
    target["COMMAND_TIMEOUT_SECONDS"] = project.runtime.command_timeout_seconds
    target["STREAM_OUTPUT"] = project.runtime.stream_output
    target["CONFIRM_POLICY"] = project.permissions.confirm_policy
    target["DOOM_LOOP_THRESHOLD"] = project.runtime.doom_loop_threshold
    target["CONTINUE_LOOP_ON_DENY"] = project.runtime.continue_loop_on_deny
    target["MAX_COMPACTIONS_PER_RUN"] = project.runtime.max_compactions_per_run
    target["CONTEXT_WINDOW_TOKENS"] = project.runtime.context_window_tokens
    target["COMPACTION_TRIGGER_RATIO"] = project.runtime.compaction_trigger_ratio
    target["AGENT_NAME"] = project.runtime.agent_name
    target["INCLUDE_WORKSPACE_TREE"] = project.runtime.include_workspace_tree
    target["MAX_WORKSPACE_TREE_ENTRIES"] = project.runtime.max_workspace_tree_entries
    target["disabled_tools"] = list(project.runtime.disabled_tools)
    target["STRICT_VISIBLE_TOOLS"] = project.runtime.strict_visible_tools
    target["ENABLE_EVIDENCE_GATING"] = project.runtime.enable_evidence_gating
    target["REQUIRE_POST_EDIT_VALIDATION"] = project.runtime.require_post_edit_validation
    target["ENABLE_CONTEXT_COMPACTION"] = project.runtime.enable_context_compaction
    target["MAX_PARALLEL_TOOLS"] = max(1, project.runtime.max_parallel_tools)
    target["MAX_CONSECUTIVE_DOOM_BLOCKS"] = max(1, project.runtime.max_consecutive_doom_blocks)
    target["ENABLE_DOOM_LOOP"] = project.runtime.enable_doom_loop
    target["MAX_TOTAL_TOKENS"] = max(0, project.runtime.max_total_tokens)
    target["MAX_TOTAL_STEPS"] = max(0, project.runtime.max_total_steps)
    target["ENFORCE_PREFLIGHT_BUDGET"] = project.runtime.enforce_preflight_budget
    target["MAX_OUTPUT_TOKENS_PER_CALL"] = max(0, project.runtime.max_output_tokens_per_call)
    target["MIN_OUTPUT_TOKENS_FOR_CALL"] = max(1, project.runtime.min_output_tokens_for_call)
    target["ENABLE_CANDIDATE_PATCH_TRACKING"] = project.runtime.enable_candidate_patch_tracking
    target["VERIFIER_MODE"] = project.runtime.verifier_mode
    target["VERIFIER_MAX_INVOCATIONS"] = max(0, project.runtime.verifier_max_invocations)
    target["VERIFIER_MAX_REPAIRS"] = max(0, project.runtime.verifier_max_repairs)
    target["VERIFIER_STAGNATION_BASH_TURNS"] = max(1, project.runtime.verifier_stagnation_bash_turns)
    target["VERIFIER_BLIND_EDIT_STEPS"] = max(1, project.runtime.verifier_blind_edit_steps)
    target["VERIFIER_BUDGET_RESERVE_TOKENS"] = max(0, project.runtime.verifier_budget_reserve_tokens)
    target["VERIFIER_STEP_RESERVE"] = max(0, project.runtime.verifier_step_reserve)
    target["VERIFIER_MAX_STEPS"] = max(1, project.runtime.verifier_max_steps)
    target["REPAIR_MAX_STEPS"] = max(1, project.runtime.repair_max_steps)
    target["VERIFIER_ISOLATED_WORKSPACE"] = project.runtime.verifier_isolated_workspace
    target["USAGE_SUMMARY"] = project.logging.usage_summary


def _parse_path_list(value: str, workspace: Path) -> list[Path]:
    result: list[Path] = []
    for item in value.split(";"):
        current = item.strip()
        if not current or current.startswith("http://") or current.startswith("https://"):
            continue
        path = Path(current)
        result.append(path.resolve() if path.is_absolute() else (workspace / path).resolve())
    return result


def _parse_url_list(value: str) -> list[str]:
    result: list[str] = []
    for item in value.split(";"):
        current = item.strip()
        if current.startswith("http://") or current.startswith("https://"):
            result.append(current)
    return result

#
def _strip_json_comments(raw: str) -> str:
    lines: list[str] = []
    for line in raw.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("//"):
            continue
        lines.append(line)
    return "\n".join(lines)

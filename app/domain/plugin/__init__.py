from __future__ import annotations

import importlib.util
import threading
from pathlib import Path
from types import ModuleType
from typing import Any

from pydantic import BaseModel

from app.config import PluginConfig, ToolResult
from app.tool_context import ToolContext


class PluginInfo(BaseModel):
    name: str
    path: str
    enabled: bool
    loaded: bool
    description: str | None = None
    version: str | None = None
    tool_count: int = 0
    error: str | None = None


class PluginToolSpec(BaseModel):
    plugin_name: str
    name: str
    description: str
    parameters: dict[str, Any]


class PluginHookContext(BaseModel):
    name: str
    workspace: str
    path: str


class _LoadedPlugin:
    def __init__(self, info: PluginInfo, module: ModuleType) -> None:
        self.info = info
        self.module = module


class PluginManager:
    def __init__(self, configs: list[PluginConfig], workspace: Path) -> None:
        self.workspace = workspace
        self._configs = {item.name: item for item in configs}
        self._loaded: dict[str, _LoadedPlugin] = {}
        self._errors: dict[str, str | None] = {item.name: None for item in configs}
        self._lock = threading.RLock()
        for item in configs:
            if item.enabled:
                self.load(item.name)

    def list_status(self) -> list[PluginInfo]:
        result: list[PluginInfo] = []
        for name, config in sorted(self._configs.items()):
            loaded = self._loaded.get(name)
            manifest = _manifest_dict(loaded.module) if loaded is not None else {}
            result.append(
                PluginInfo(
                    name=name,
                    path=str(self._resolve_path(config.path)),
                    enabled=config.enabled,
                    loaded=loaded is not None,
                    description=_safe_string(manifest.get("description")),
                    version=_safe_string(manifest.get("version")),
                    tool_count=len(_tool_entries(manifest)) if loaded is not None else 0,
                    error=self._errors.get(name),
                )
            )
        return result

    def load(self, name: str) -> PluginInfo:
        with self._lock:
            config = self._require_config(name)
            try:
                module = self._load_module(config)
                self._call_optional_hook(module, "on_load", self._hook_context(config))
                info = PluginInfo(
                    name=name,
                    path=str(self._resolve_path(config.path)),
                    enabled=config.enabled,
                    loaded=True,
                    description=_safe_string(_manifest_dict(module).get("description")),
                    version=_safe_string(_manifest_dict(module).get("version")),
                    tool_count=len(_tool_entries(_manifest_dict(module))),
                    error=None,
                )
                self._loaded[name] = _LoadedPlugin(info, module)
                self._errors[name] = None
                return info
            except Exception as exc:
                self._loaded.pop(name, None)
                self._errors[name] = str(exc)
                return PluginInfo(
                    name=name,
                    path=str(self._resolve_path(config.path)),
                    enabled=config.enabled,
                    loaded=False,
                    tool_count=0,
                    error=str(exc),
                )

    def unload(self, name: str) -> PluginInfo:
        with self._lock:
            config = self._require_config(name)
            loaded = self._loaded.pop(name, None)
            if loaded is not None:
                self._call_optional_hook(loaded.module, "on_unload", self._hook_context(config))
            self._errors[name] = None
            return PluginInfo(
                name=name,
                path=str(self._resolve_path(config.path)),
                enabled=config.enabled,
                loaded=False,
                tool_count=0,
                error=None,
            )

    def reload(self, name: str) -> PluginInfo:
        with self._lock:
            self.unload(name)
            return self.load(name)

    def tool_specs(self) -> list[PluginToolSpec]:
        specs: list[PluginToolSpec] = []
        for loaded in self._loaded.values():
            manifest = _manifest_dict(loaded.module)
            for tool_name, entry in _tool_entries(manifest).items():
                specs.append(
                    PluginToolSpec(
                        plugin_name=loaded.info.name,
                        name=str(tool_name),
                        description=str(entry.get("description", f"Plugin tool from {loaded.info.name}")),
                        parameters=entry.get("parameters", {"type": "object", "properties": {}}),
                    )
                )
        return specs

    def list_tools(self, name: str) -> list[dict[str, Any]]:
        loaded = self._loaded.get(name)
        if loaded is None:
            if name not in self._configs:
                raise KeyError(f"Unknown plugin: {name}")
            return []
        manifest = _manifest_dict(loaded.module)
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            }
            for spec in self.tool_specs()
            if spec.plugin_name == name
        ]

    def apply_tool_definition(self, tool_name: str, spec: dict[str, Any]) -> dict[str, Any]:
        updated = {
            "type": spec.get("type", "function"),
            "function": dict(spec.get("function", {})),
        }
        for loaded in list(self._loaded.values()):
            hook = _hook_entries(_manifest_dict(loaded.module)).get("tool_definition")
            if not callable(hook):
                continue
            try:
                result = hook(tool_name, updated)
                if isinstance(result, dict):
                    updated = {
                        "type": result.get("type", updated.get("type", "function")),
                        "function": dict(result.get("function", updated.get("function", {}))),
                    }
            except Exception as exc:
                self._errors[loaded.info.name] = str(exc)
        return updated

    def dispatch_event(self, event: dict[str, Any]) -> None:
        for loaded in list(self._loaded.values()):
            hook = _hook_entries(_manifest_dict(loaded.module)).get("event")
            if callable(hook):
                try:
                    hook(event)
                except Exception as exc:
                    self._errors[loaded.info.name] = str(exc)

    def execute_tool(self, full_name: str, arguments: dict[str, object], context: ToolContext) -> ToolResult:
        parts = full_name.split(".", 2)
        if len(parts) != 3 or parts[0] != "plugin":
            return ToolResult(tool=full_name, ok=False, content=f"invalid plugin tool name: {full_name}", metadata=dict(context.metadata))
        plugin_name, tool_name = parts[1], parts[2]
        loaded = self._loaded.get(plugin_name)
        if loaded is None:
            return ToolResult(tool=full_name, ok=False, content=f"plugin not loaded: {plugin_name}", metadata=dict(context.metadata))
        entry = _tool_entries(_manifest_dict(loaded.module)).get(tool_name)
        if entry is None:
            return ToolResult(tool=full_name, ok=False, content=f"unknown plugin tool: {tool_name}", metadata=dict(context.metadata))
        executor = entry.get("execute")
        if not callable(executor):
            return ToolResult(tool=full_name, ok=False, content=f"plugin tool is not callable: {tool_name}", metadata=dict(context.metadata))
        result = executor(arguments, context)
        if isinstance(result, ToolResult):
            return result
        if isinstance(result, dict):
            return ToolResult(
                tool=full_name,
                ok=bool(result.get("ok", True)),
                content=str(result.get("content", "")),
                metadata={**dict(context.metadata), **(result.get("metadata") or {})},
            )
        return ToolResult(tool=full_name, ok=True, content=str(result), metadata=dict(context.metadata))

    def close(self) -> None:
        for name in list(self._loaded):
            self.unload(name)

    def _require_config(self, name: str) -> PluginConfig:
        config = self._configs.get(name)
        if config is None:
            raise KeyError(f"Unknown plugin: {name}")
        return config

    def _resolve_path(self, path_text: str) -> Path:
        path = Path(path_text)
        return path.resolve() if path.is_absolute() else (self.workspace / path).resolve()

    def _load_module(self, config: PluginConfig) -> ModuleType:
        path = self._resolve_path(config.path)
        spec = importlib.util.spec_from_file_location(f"coding_agent_plugin_{config.name}", path)
        if spec is None or spec.loader is None:
            raise ImportError(f"unable to load plugin spec: {path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _hook_context(self, config: PluginConfig) -> PluginHookContext:
        return PluginHookContext(
            name=config.name,
            workspace=str(self.workspace),
            path=str(self._resolve_path(config.path)),
        )

    def _call_optional_hook(self, module: ModuleType, hook_name: str, payload: PluginHookContext) -> None:
        hook = _hook_entries(_manifest_dict(module)).get(hook_name)
        if callable(hook):
            hook(payload.model_dump())


def build_plugin_manager(configs: list[PluginConfig], workspace: Path) -> PluginManager:
    return PluginManager(configs, workspace)


def _manifest_dict(module: ModuleType) -> dict[str, Any]:
    plugin = getattr(module, "PLUGIN", None)
    return plugin if isinstance(plugin, dict) else {}


def _tool_entries(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    tools = manifest.get("tools", {})
    return tools if isinstance(tools, dict) else {}


def _hook_entries(manifest: dict[str, Any]) -> dict[str, Any]:
    hooks = manifest.get("hooks", {})
    return hooks if isinstance(hooks, dict) else {}


def _safe_string(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None

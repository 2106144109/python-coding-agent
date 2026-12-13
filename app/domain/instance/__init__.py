from __future__ import annotations

import hashlib
from pathlib import Path

from pydantic import BaseModel

from app.config import AgentConfig
from app.domain.mcp import MCPManager, build_mcp_manager
from app.domain.plugin import PluginManager, build_plugin_manager
from app.domain.project import ProjectInfo, inspect_project
from app.domain.pty import PtyManager
from app.domain.question import QuestionStore
from app.domain.runtime.events import RuntimeEvent, RuntimeEventBroker, get_runtime_event_broker
from app.domain.task import TaskStore
from app.domain.todo import TodoStore
from app.domain.worktree import WorktreeManager


class ProjectInstanceInfo(BaseModel):
    id: str
    directory: str
    worktree: str
    session_dir: str
    project_config_path: str | None = None


class ProjectInstanceRuntime:
    def __init__(
        self,
        *,
        info: ProjectInstanceInfo,
        events: RuntimeEventBroker,
        project: ProjectInfo,
        questions: QuestionStore,
        todos: TodoStore,
        tasks: TaskStore,
        pty: PtyManager,
        worktrees: WorktreeManager,
        mcp: MCPManager,
        plugins: PluginManager,
    ) -> None:
        self.info = info
        self.events = events
        self.project = project
        self.questions = questions
        self.todos = todos
        self.tasks = tasks
        self.pty = pty
        self.worktrees = worktrees
        self.mcp = mcp
        self.plugins = plugins
        self._plugin_listener = self._dispatch_plugin_event
        self.events.add_listener(self._plugin_listener)

    def close(self) -> None:
        self.events.remove_listener(self._plugin_listener)
        self.pty.close()
        self.mcp.close()
        self.plugins.close()

    def _dispatch_plugin_event(self, event: RuntimeEvent) -> None:
        self.plugins.dispatch_event(event.model_dump())


def build_instance_info(config: AgentConfig) -> ProjectInstanceInfo:
    workspace = config.resolved_workspace
    digest = hashlib.sha1(str(workspace).encode("utf-8")).hexdigest()[:12]
    return ProjectInstanceInfo(
        id=f"instance-{digest}",
        directory=str(workspace),
        worktree=str(workspace),
        session_dir=str(config.resolved_session_dir),
        project_config_path=str(config.project_config_path) if config.project_config_path else None,
    )


def build_instance_runtime(config: AgentConfig) -> ProjectInstanceRuntime:
    info = build_instance_info(config)
    events = get_runtime_event_broker()
    return ProjectInstanceRuntime(
        info=info,
        events=events,
        project=inspect_project(info.directory, config_path=info.project_config_path),
        questions=QuestionStore(config.resolved_session_dir),
        todos=TodoStore(config.resolved_session_dir),
        tasks=TaskStore(config.resolved_session_dir),
        pty=PtyManager(events=events),
        worktrees=WorktreeManager(config.resolved_workspace, config.resolved_session_dir),
        mcp=build_mcp_manager(config.mcp_servers, config.resolved_workspace),
        plugins=build_plugin_manager(config.plugins, config.resolved_workspace),
    )


def path_within_instance(instance: ProjectInstanceInfo, path: str | Path) -> bool:
    candidate = Path(path).resolve()
    directory = Path(instance.directory).resolve()
    worktree = Path(instance.worktree).resolve()
    return _is_within(directory, candidate) or _is_within(worktree, candidate)


def _is_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False

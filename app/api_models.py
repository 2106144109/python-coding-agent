from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from app.domain.instance import ProjectInstanceInfo
from app.domain.mcp import MCPServerStatus
from app.domain.plugin import PluginInfo
from app.domain.pty import PtyInfo, PtySnapshotResult
from app.domain.project import ProjectInfo
from app.domain.question import QuestionRequest
from app.domain.runtime.events import SessionStatusInfo
from app.domain.task import TaskInfo
from app.domain.todo import TodoState
from app.domain.worktree import WorktreeInfo
from app.domain.session import SessionInfo, SessionMessagePage, SessionRecord


class RunRequest(BaseModel):
    prompt: str
    session_id: str = "default"
    mode: Literal["build", "plan"] | None = None
    stream: bool = False
    confirm_policy: Literal["always", "never"] | None = None
    reset_session: bool = False


class ResumeSessionRequest(BaseModel):
    user_input: str
    mode: Literal["build", "plan"] | None = None
    stream: bool = False
    confirm_policy: Literal["always", "never"] | None = None


class RunResponse(BaseModel):
    session_id: str
    result: str
    info: SessionInfo


class SessionListResponse(BaseModel):
    sessions: list[SessionInfo]


class SessionRecordResponse(BaseModel):
    session: SessionRecord


class SessionMessagesResponse(BaseModel):
    page: SessionMessagePage


class ResetSessionResponse(BaseModel):
    session_id: str
    cleared: bool


class AbortSessionResponse(BaseModel):
    session_id: str
    abort_requested: bool


class ForkSessionRequest(BaseModel):
    session_id: str | None = None
    title: str | None = None
    include_messages: bool = True


class ForkSessionResponse(BaseModel):
    session: SessionRecord


class RetrySessionRequest(BaseModel):
    mode: Literal["build", "plan"] | None = None
    stream: bool = False
    confirm_policy: Literal["always", "never"] | None = None


class SessionStatusResponse(BaseModel):
    statuses: dict[str, SessionStatusInfo]


class InstanceResponse(BaseModel):
    instance: ProjectInstanceInfo


class PtyCreateRequest(BaseModel):
    command: str | None = None
    cwd: str | None = None
    title: str | None = None
    cols: int = 80
    rows: int = 24


class PtyUpdateRequest(BaseModel):
    title: str | None = None
    cols: int | None = None
    rows: int | None = None


class PtyWriteRequest(BaseModel):
    data: str
    append_newline: bool = False


class PtyResizeRequest(BaseModel):
    cols: int
    rows: int


class PtyListResponse(BaseModel):
    sessions: list[PtyInfo]


class PtyResponse(BaseModel):
    pty: PtyInfo


class PtySnapshotResponse(BaseModel):
    snapshot: PtySnapshotResult


class PtyDeleteResponse(BaseModel):
    removed: bool


class PtyAttachResponse(BaseModel):
    events: list[dict[str, object]]


class QuestionListResponse(BaseModel):
    questions: list[QuestionRequest]


class QuestionReplyRequest(BaseModel):
    answer: str


class QuestionResponse(BaseModel):
    question: QuestionRequest


class TodoResponse(BaseModel):
    todo: TodoState


class ProjectResponse(BaseModel):
    project: ProjectInfo


class WorktreeCreateRequest(BaseModel):
    name: str | None = None
    bootstrap_command: str | None = None


class WorktreeListResponse(BaseModel):
    worktrees: list[WorktreeInfo]


class WorktreeResponse(BaseModel):
    worktree: WorktreeInfo


class WorktreeDeleteResponse(BaseModel):
    removed: bool


class MCPStatusListResponse(BaseModel):
    servers: list[MCPServerStatus]


class MCPStatusResponse(BaseModel):
    server: MCPServerStatus


class MCPItemsResponse(BaseModel):
    items: list[dict[str, object]]


class PluginStatusListResponse(BaseModel):
    plugins: list[PluginInfo]


class PluginStatusResponse(BaseModel):
    plugin: PluginInfo


class PluginItemsResponse(BaseModel):
    items: list[dict[str, object]]


class TUICommandRequest(BaseModel):
    command: str
    payload: dict[str, object] = {}


class TUICommandResponse(BaseModel):
    accepted: bool
    event_id: int


class TaskListResponse(BaseModel):
    tasks: list[TaskInfo]


class TaskResponse(BaseModel):
    task: TaskInfo

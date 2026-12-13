from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.config import EvidenceState
from app.message_v2 import AssistantMessage, Message, UserMessage, utc_now_iso


class SessionSummary(BaseModel):
    additions: int = 0
    deletions: int = 0
    files: int = 0
    tool_calls: int = 0
    diffs: list[dict[str, Any]] = Field(default_factory=list)


class SessionUsage(BaseModel):
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int = 0
    estimated_cost_usd: float = 0.0
    models: list[str] = Field(default_factory=list)
    providers: list[str] = Field(default_factory=list)


class SessionInfo(BaseModel):
    id: str
    title: str
    directory: str
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    parent_session_id: str | None = None
    agent_name: str | None = None
    mode: str = "build"
    summary: SessionSummary | None = None
    usage: SessionUsage | None = None
    evidence: EvidenceState = Field(default_factory=EvidenceState)
    awaiting_input: bool = False
    pending_question_id: str | None = None
    pending_question: str | None = None
    abort_requested: bool = False


class SessionRecord(BaseModel):
    info: SessionInfo
    messages: list[UserMessage | AssistantMessage] = Field(default_factory=list)


class SessionMessagePage(BaseModel):
    session_id: str
    messages: list[UserMessage | AssistantMessage] = Field(default_factory=list)
    next_before: str | None = None
    next_after: str | None = None
    has_more_before: bool = False
    has_more_after: bool = False


class SessionStore:
    def __init__(self, root: Path, workspace: Path | None = None) -> None:
        self.root = root
        self.workspace = workspace
        self.root.mkdir(parents=True, exist_ok=True)
#根据 session_id 读取一个完整的 session 记录。
    def load_record(self, session_id: str) -> SessionRecord:
        path = self._path_for(session_id)
        if not path.exists():
            return SessionRecord(
                info=SessionInfo(
                    id=session_id,
                    title=f"New session - {session_id}",
                    directory=str((self.workspace or self.root).resolve()),
                )
            )
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            legacy_messages = _upgrade_legacy_messages(raw)
            return SessionRecord(
                info=SessionInfo(
                    id=session_id,
                    title=f"New session - {session_id}",
                    directory=str((self.workspace or self.root).resolve()),
                ),
                messages=legacy_messages,
            )
        record = SessionRecord.model_validate(raw)
        if record.info.id != session_id:
            record.info.id = session_id
        return record
#把一个 session 记录保存到磁盘文件里。
    def save_record(self, session_id: str, record: SessionRecord) -> None:
        record.info.updated_at = utc_now_iso()
        path = self._path_for(session_id)
        path.write_text(record.model_dump_json(indent=2), encoding="utf-8")
#从磁盘中加载一个session记录
    def load_messages(self, session_id: str) -> list[Message]:
        return self.load_record(session_id).messages
#只更新某个 session 的消息列表，然后保存整个 session。
    def save_messages(self, session_id: str, messages: list[Message]) -> None:
        record = self.load_record(session_id)
        record.messages = messages
        self.save_record(session_id, record)
#在一个 session 里追加一条消息，先加载整个 session 记录，修改消息列表，然后保存回磁盘。
    def append_message(self, session_id: str, message: Message) -> Message:
        record = self.load_record(session_id)
        record.messages.append(message)
        self.save_record(session_id, record)
        return message
#更新某个 session 里的指定消息；如果找不到，就追加为新消息。
    def update_message(self, session_id: str, message: Message) -> Message:
        record = self.load_record(session_id)
        for index, existing in enumerate(record.messages):
            if existing.id == message.id:
                record.messages[index] = message
                self.save_record(session_id, record)
                return message
        record.messages.append(message)
        self.save_record(session_id, record)
        return message
#查找一个 session 里的指定消息，如果找不到就返回 None。
    def get_message(self, session_id: str, message_id: str) -> Message | None:
        record = self.load_record(session_id)
        for message in record.messages:
            if message.id == message_id:
                return message
        return None
#更新某个 session 的摘要信息。
    def set_summary(self, session_id: str, summary: SessionSummary) -> None:
        record = self.load_record(session_id)
        record.info.summary = summary
        self.save_record(session_id, record)
#删除某个 session 的持久化文件，相当于清空这个会话。
    def clear(self, session_id: str) -> None:
        path = self._path_for(session_id)
        if path.exists():
            path.unlink()
#从一个已有 session 复制出一个新的 session。
    def fork_session(
        self,
        source_session_id: str,
        target_session_id: str,
        *,
        title: str | None = None,
        include_messages: bool = True,
    ) -> SessionRecord:
        source = self.load_record(source_session_id)
        if not source.messages and source.info.title.startswith("New session - "):
            raise KeyError(f"Unknown session: {source_session_id}")
        if self._path_for(target_session_id).exists():
            raise FileExistsError(f"Session already exists: {target_session_id}")
        forked = SessionRecord.model_validate(source.model_dump())
        forked.info.id = target_session_id
        forked.info.parent_session_id = source_session_id
        forked.info.title = title or f"Fork of {source.info.title}"
        forked.info.awaiting_input = False
        forked.info.pending_question_id = None
        forked.info.pending_question = None
        forked.info.abort_requested = False
        if not include_messages:
            forked.messages = []
        self.save_record(target_session_id, forked)
        return forked
#给某个会话打上“请求中止”的标记，并把这个状态保存到会话文件里。
    def request_abort(self, session_id: str) -> SessionInfo:
        record = self.load_record(session_id)
        if not record.messages and record.info.title.startswith("New session - "):
            raise KeyError(f"Unknown session: {session_id}")
        record.info.abort_requested = True
        self.save_record(session_id, record)
        return record.info
#检查某个会话是否有“中止请求”，如果有，就消费掉这个请求并返回 True。
    def consume_abort(self, session_id: str) -> bool:
        record = self.load_record(session_id)
        if not record.info.abort_requested:
            return False
        record.info.abort_requested = False
        self.save_record(session_id, record)
        return True
#重试上一条用户输入”做准备。
    def prepare_retry(self, session_id: str) -> str:
        record = self.load_record(session_id)
        if not record.messages and record.info.title.startswith("New session - "):
            raise KeyError(f"Unknown session: {session_id}")
        last_user_index = -1
        retry_text = ""
        for index in range(len(record.messages) - 1, -1, -1):
            message = record.messages[index]
            if isinstance(message, UserMessage):
                retry_text = _collect_user_message_text(message)
                last_user_index = index
                break
        if last_user_index < 0 or not retry_text:
            raise ValueError(f"Session has no retryable user message: {session_id}")
        record.messages = record.messages[:last_user_index]
        record.info.awaiting_input = False
        record.info.pending_question_id = None
        record.info.pending_question = None
        record.info.abort_requested = False
        self.save_record(session_id, record)
        return retry_text

#分页读取某个 session 的消息列表，返回一页消息，以及是否还能继续向前/向后翻页的信息。
    def list_message_page(
        self,
        session_id: str,
        *,
        limit: int = 20,
        before: str | None = None,
        after: str | None = None,
    ) -> SessionMessagePage:
        record = self.load_record(session_id)
        if not record.messages and record.info.title.startswith("New session - "):
            raise KeyError(f"Unknown session: {session_id}")
        messages = record.messages
        total = len(messages)
        bounded_limit = max(1, min(int(limit), 200))
        start = 0
        end = total
        if before:
            index = self._find_message_index(messages, before)
            end = index if index >= 0 else total
            start = max(0, end - bounded_limit)
        elif after:
            index = self._find_message_index(messages, after)
            start = (index + 1) if index >= 0 else 0
            end = min(total, start + bounded_limit)
        else:
            start = max(0, total - bounded_limit)
            end = total
        page_messages = messages[start:end]
        return SessionMessagePage(
            session_id=session_id,
            messages=page_messages,
            next_before=messages[start].id if start > 0 and page_messages else None,
            next_after=messages[end - 1].id if end < total and page_messages else None,
            has_more_before=start > 0,
            has_more_after=end < total,
        )
#列出某个 session 的所有子会话。
    def list_children(self, parent_session_id: str) -> list[SessionInfo]:
        result: list[SessionInfo] = []
        for path in self.root.glob("*.json"):
            try:
                record = SessionRecord.model_validate(json.loads(path.read_text(encoding="utf-8")))
            except Exception:
                continue
            if record.info.parent_session_id == parent_session_id:
                result.append(record.info)
        return sorted(result, key=lambda item: item.updated_at, reverse=True)

#列出当前存储目录里的所有 session，并按最近更新时间倒序排列。
    def list_sessions(self) -> list[SessionInfo]:
        result: list[SessionInfo] = []
        for path in self.root.glob("*.json"):
            try:
                record = SessionRecord.model_validate(json.loads(path.read_text(encoding="utf-8")))
            except Exception:
                continue
            result.append(record.info)
        return sorted(result, key=lambda item: item.updated_at, reverse=True)

#根据 session_id 生成一个安全的文件路径，防止路径穿越攻击等安全问题。
    def _path_for(self, session_id: str) -> Path:
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", session_id).strip("._") or "default"
        return self.root / f"{safe_name}.json"

#在消息列表里查找指定 ID 的消息，返回它的索引位置；如果找不到，就返回 -1。
    def _find_message_index(self, messages: list[Message], message_id: str) -> int:
        for index, message in enumerate(messages):
            if message.id == message_id:
                return index
        return -1


def _upgrade_legacy_messages(messages: list[dict[str, Any]]) -> list[Message]:
    upgraded: list[Message] = []
    last_assistant: AssistantMessage | None = None
    for item in messages:
        role = item.get("role")
        if role == "user":
            upgraded.append(
                UserMessage(
                    agent_name="build",
                    model_name="unknown",
                    parts=[] if not item.get("content") else [_legacy_text_part(str(item.get("content", "")))],
                )
            )
            last_assistant = None
            continue
        if role == "assistant":
            assistant = AssistantMessage(
                parent_id=upgraded[-1].id if upgraded and isinstance(upgraded[-1], UserMessage) else "",
                agent_name="build",
                model_name="unknown",
                parts=[] if not item.get("content") else [_legacy_text_part(str(item.get("content", "")))],
            )
            upgraded.append(assistant)
            last_assistant = assistant
            continue
        if role == "tool" and last_assistant is not None:
            continue
    return upgraded


def _legacy_text_part(text: str):
    from app.message_v2 import TextPart

    return TextPart(text=text)


def _collect_user_message_text(message: UserMessage) -> str:
    parts = [part.text for part in message.parts if getattr(part, "type", "") == "text" and getattr(part, "text", "")]
    return "\n".join(parts).strip()


def build_session_store(
    root: Path,
    workspace: Path | None = None,
    *,
    backend: str = "json",
) -> SessionStore:
    if backend == "sqlite":
        from app.domain.session.sqlite_store import SQLiteSessionStore

        return SQLiteSessionStore(root, workspace=workspace)  # type: ignore[return-value]
    return SessionStore(root, workspace=workspace)

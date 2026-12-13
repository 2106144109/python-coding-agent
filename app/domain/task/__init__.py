from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from app.message_v2 import utc_now_iso


TaskStatus = Literal["pending", "running", "completed", "failed"]


class TaskInfo(BaseModel):
    id: str
    parent_session_id: str
    child_session_id: str
    title: str
    prompt: str
    subagent_type: str
    mode: str
    status: TaskStatus = "pending"
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    result: str | None = None
    error: str | None = None


class TaskStore:
    def __init__(self, session_root: Path) -> None:
        self.root = session_root
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "_tasks.json"

    def list(self, *, parent_session_id: str | None = None) -> list[TaskInfo]:
        items = self._load()
        if parent_session_id is not None:
            items = [item for item in items if item.parent_session_id == parent_session_id]
        return sorted(items, key=lambda item: item.updated_at, reverse=True)

    def get(self, task_id: str) -> TaskInfo | None:
        for item in self._load():
            if item.id == task_id:
                return item
        return None

    def save(self, task: TaskInfo) -> TaskInfo:
        items = self._load()
        task.updated_at = utc_now_iso()
        for index, existing in enumerate(items):
            if existing.id == task.id:
                items[index] = task
                self._save(items)
                return task
        items.append(task)
        self._save(items)
        return task

    def start_or_resume(
        self,
        *,
        task_id: str,
        parent_session_id: str,
        child_session_id: str,
        title: str,
        prompt: str,
        subagent_type: str,
        mode: str,
    ) -> TaskInfo:
        existing = self.get(task_id)
        if existing is not None:
            existing.parent_session_id = parent_session_id
            existing.child_session_id = child_session_id
            existing.title = title
            existing.prompt = prompt
            existing.subagent_type = subagent_type
            existing.mode = mode
            existing.status = "running"
            existing.error = None
            return self.save(existing)
        return self.save(
            TaskInfo(
                id=task_id,
                parent_session_id=parent_session_id,
                child_session_id=child_session_id,
                title=title,
                prompt=prompt,
                subagent_type=subagent_type,
                mode=mode,
                status="running",
            )
        )

    def mark_completed(self, task_id: str, result: str) -> TaskInfo:
        task = self._require(task_id)
        task.status = "completed"
        task.result = result
        task.error = None
        return self.save(task)

    def mark_failed(self, task_id: str, error: str) -> TaskInfo:
        task = self._require(task_id)
        task.status = "failed"
        task.error = error
        return self.save(task)

    def _require(self, task_id: str) -> TaskInfo:
        task = self.get(task_id)
        if task is None:
            raise KeyError(f"Unknown task: {task_id}")
        return task

    def _load(self) -> list[TaskInfo]:
        if not self.path.exists():
            return []
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        return [TaskInfo.model_validate(item) for item in raw]

    def _save(self, items: list[TaskInfo]) -> None:
        self.path.write_text(json.dumps([item.model_dump() for item in items], indent=2), encoding="utf-8")


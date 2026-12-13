from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel


class TodoItem(BaseModel):
    content: str
    status: str = "pending"


class TodoState(BaseModel):
    session_id: str
    items: list[TodoItem]


class TodoStore:
    def __init__(self, session_root: Path) -> None:
        self.root = session_root
        self.root.mkdir(parents=True, exist_ok=True)

    def get(self, session_id: str) -> TodoState:
        path = self._path(session_id)
        if not path.exists():
            return TodoState(session_id=session_id, items=[])
        return TodoState.model_validate(json.loads(path.read_text(encoding="utf-8")))

    def write(self, session_id: str, items: list[dict[str, str]]) -> TodoState:
        normalized = TodoState(
            session_id=session_id,
            items=[
                TodoItem(
                    content=str(item.get("content", "")).strip(),
                    status=str(item.get("status", "pending")).strip() or "pending",
                )
                for item in items
                if str(item.get("content", "")).strip()
            ],
        )
        self._path(session_id).write_text(normalized.model_dump_json(indent=2), encoding="utf-8")
        return normalized

    def _path(self, session_id: str) -> Path:
        return self.root / f"_todo_{session_id}.json"

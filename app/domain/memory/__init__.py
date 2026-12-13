from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from app.message_v2 import utc_now_iso

MemoryCategory = Literal["command", "architecture", "pitfall", "convention", "fact"]


class MemoryEntry(BaseModel):
    key: str
    category: MemoryCategory = "fact"
    content: str
    updated_at: str = Field(default_factory=utc_now_iso)
    source_session_id: str | None = None


class ProjectMemoryRecord(BaseModel):
    version: int = 1
    entries: list[MemoryEntry] = Field(default_factory=list)


class ProjectMemoryStore:
    """Cross-session project-level memory persisted under session_dir.

    Stores durable repository facts (test commands, build entrypoints,
    known pitfalls, conventions) so new sessions do not rediscover them
    from scratch.
    """

    def __init__(self, session_root: Path, *, max_entries: int = 50) -> None:
        self.session_root = session_root
        self.path = session_root / "project_memory.json"
        self.max_entries = max(1, max_entries)
        self._lock = threading.Lock()

    def load(self) -> ProjectMemoryRecord:
        if not self.path.exists():
            return ProjectMemoryRecord()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return ProjectMemoryRecord.model_validate(raw)
        except Exception:
            return ProjectMemoryRecord()

    def save(self, record: ProjectMemoryRecord) -> None:
        self.session_root.mkdir(parents=True, exist_ok=True)
        self.path.write_text(record.model_dump_json(indent=2), encoding="utf-8")

    def list_entries(self, category: str | None = None) -> list[MemoryEntry]:
        entries = self.load().entries
        if category:
            return [item for item in entries if item.category == category]
        return entries

    def upsert(
        self,
        key: str,
        content: str,
        *,
        category: MemoryCategory = "fact",
        source_session_id: str | None = None,
    ) -> MemoryEntry:
        clean_key = key.strip()
        clean_content = content.strip()
        if not clean_key:
            raise ValueError("memory key must be non-empty")
        if not clean_content:
            raise ValueError("memory content must be non-empty")

        with self._lock:
            record = self.load()
            entry = MemoryEntry(
                key=clean_key,
                category=category,
                content=clean_content,
                updated_at=utc_now_iso(),
                source_session_id=source_session_id,
            )
            remaining = [item for item in record.entries if item.key != clean_key]
            remaining.append(entry)
            if len(remaining) > self.max_entries:
                remaining = remaining[-self.max_entries :]
            record.entries = remaining
            self.save(record)
            return entry

    def delete(self, key: str) -> bool:
        clean_key = key.strip()
        with self._lock:
            record = self.load()
            before = len(record.entries)
            record.entries = [item for item in record.entries if item.key != clean_key]
            if len(record.entries) == before:
                return False
            self.save(record)
            return True

    def render_prompt_block(self, max_entries: int = 12) -> str:
        entries = self.list_entries()
        if not entries:
            return ""
        selected = entries[-max_entries:]
        lines = ["<project_memory>"]
        for item in selected:
            lines.append(f"- [{item.category}] {item.key}: {item.content}")
        lines.append("</project_memory>")
        return "\n".join(lines)


__all__ = ["MemoryCategory", "MemoryEntry", "ProjectMemoryRecord", "ProjectMemoryStore"]

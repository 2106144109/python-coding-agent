from __future__ import annotations

import json
import uuid
from pathlib import Path

from pydantic import BaseModel, Field


class QuestionRequest(BaseModel):
    id: str
    session_id: str
    question: str
    context: str | None = None
    tool_call_id: str | None = None
    created_at: str
    status: str = "pending"
    answer: str | None = None


class QuestionReplyResult(BaseModel):
    request: QuestionRequest
    answered: bool


class QuestionStore:
    def __init__(self, session_root: Path) -> None:
        self.root = session_root
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "_questions.json"

    def create(self, session_id: str, question: str, context: str | None = None, tool_call_id: str | None = None) -> QuestionRequest:
        data = self._load()
        request = QuestionRequest(
            id=f"question-{uuid.uuid4().hex[:8]}",
            session_id=session_id,
            question=question,
            context=context or None,
            tool_call_id=tool_call_id or None,
            created_at=_utc_now_iso(),
        )
        data.append(request)
        self._save(data)
        return request

    def list(self, *, session_id: str | None = None, status: str | None = None) -> list[QuestionRequest]:
        items = self._load()
        if session_id is not None:
            items = [item for item in items if item.session_id == session_id]
        if status is not None:
            items = [item for item in items if item.status == status]
        return items

    def get(self, request_id: str) -> QuestionRequest | None:
        for item in self._load():
            if item.id == request_id:
                return item
        return None

    def reply(self, request_id: str, answer: str) -> QuestionReplyResult:
        items = self._load()
        for index, item in enumerate(items):
            if item.id != request_id:
                continue
            updated = item.model_copy(update={"status": "answered", "answer": answer})
            items[index] = updated
            self._save(items)
            return QuestionReplyResult(request=updated, answered=True)
        raise KeyError(f"Unknown question request: {request_id}")

    def reject(self, request_id: str) -> QuestionReplyResult:
        items = self._load()
        for index, item in enumerate(items):
            if item.id != request_id:
                continue
            updated = item.model_copy(update={"status": "rejected"})
            items[index] = updated
            self._save(items)
            return QuestionReplyResult(request=updated, answered=False)
        raise KeyError(f"Unknown question request: {request_id}")

    def latest_pending_for_session(self, session_id: str) -> QuestionRequest | None:
        pending = self.list(session_id=session_id, status="pending")
        return pending[-1] if pending else None

    def _load(self) -> list[QuestionRequest]:
        if not self.path.exists():
            return []
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        return [QuestionRequest.model_validate(item) for item in raw]

    def _save(self, items: list[QuestionRequest]) -> None:
        self.path.write_text(json.dumps([item.model_dump() for item in items], indent=2), encoding="utf-8")


def _utc_now_iso() -> str:
    from app.message_v2 import utc_now_iso

    return utc_now_iso()

from __future__ import annotations

import json
import threading
import time
from typing import Any, Iterator, Literal

from pydantic import BaseModel, Field


SessionStatusType = Literal["idle", "busy", "awaiting_input", "error"]


class SessionStatusInfo(BaseModel):
    type: SessionStatusType
    updated_at: float = Field(default_factory=lambda: time.time())
    detail: str | None = None


class RuntimeEvent(BaseModel):
    id: int
    type: str
    timestamp: float = Field(default_factory=lambda: time.time())
    properties: dict[str, Any] = Field(default_factory=dict)


class RuntimeEventBroker:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._events: list[RuntimeEvent] = []
        self._next_id = 1
        self._session_status: dict[str, SessionStatusInfo] = {}
        self._listeners: list[Any] = []

    def publish(self, event_type: str, **properties: Any) -> RuntimeEvent:
        with self._condition:
            event = RuntimeEvent(id=self._next_id, type=event_type, properties=properties)
            self._next_id += 1
            self._events.append(event)
            if len(self._events) > 512:
                self._events = self._events[-512:]
            self._condition.notify_all()
        for listener in list(self._listeners):
            listener(event)
        return event

    def set_session_status(self, session_id: str, status: SessionStatusType, detail: str | None = None) -> SessionStatusInfo:
        info = SessionStatusInfo(type=status, detail=detail)
        self._session_status[session_id] = info
        self.publish("session.status", session_id=session_id, status=info.model_dump())
        return info

    def list_session_status(self) -> dict[str, SessionStatusInfo]:
        return dict(self._session_status)

    def recent_events(self, limit: int = 50) -> list[RuntimeEvent]:
        return list(self._events[-limit:])

    def add_listener(self, listener: Any) -> None:
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: Any) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def stream(self, *, after_id: int = 0, heartbeat_seconds: float = 10.0) -> Iterator[str]:
        cursor = after_id
        while True:
            pending = [event for event in self._events if event.id > cursor]
            if pending:
                for event in pending:
                    cursor = event.id
                    yield self._encode_sse(event)
                continue
            with self._condition:
                notified = self._condition.wait(timeout=heartbeat_seconds)
            if not notified:
                yield "event: heartbeat\ndata: {}\n\n"

    @staticmethod
    def _encode_sse(event: RuntimeEvent) -> str:
        return f"id: {event.id}\nevent: {event.type}\ndata: {json.dumps(event.model_dump(), ensure_ascii=False)}\n\n"


_BROKER = RuntimeEventBroker()


def get_runtime_event_broker() -> RuntimeEventBroker:
    return _BROKER

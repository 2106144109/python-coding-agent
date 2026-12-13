from __future__ import annotations

import queue
import os
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from app.domain.runtime.events import RuntimeEventBroker, get_runtime_event_broker


PtyStatus = Literal["running", "exited"]
PtyTransportStatus = Literal["idle", "attached"]


class PtyInfo(BaseModel):
    id: str
    title: str
    command: str
    cwd: str
    status: PtyStatus
    pid: int | None = None
    cursor: int = 0
    exit_code: int | None = None
    cols: int = 80
    rows: int = 24
    buffer_start_cursor: int = 0
    subscriber_count: int = 0
    transport_status: PtyTransportStatus = "idle"
    created_at: float = 0.0
    updated_at: float = 0.0


class PtySnapshotResult(BaseModel):
    id: str
    start_cursor: int
    cursor: int
    output: str
    status: PtyStatus
    exit_code: int | None = None


class PtyFrameResult(BaseModel):
    type: str
    payload: dict[str, Any] = {}


class _PtySubscriber:
    def __init__(self, subscriber_id: str, cursor: int) -> None:
        self.id = subscriber_id
        self.cursor = cursor
        self.connected_at = time.time()
        self.events: queue.Queue[dict[str, Any] | None] = queue.Queue()


class _PtySession:
    def __init__(self, info: PtyInfo, process: subprocess.Popen[str]) -> None:
        self.info = info
        self.process = process
        self.buffer = ""
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.closed = False
        self.subscribers: dict[str, _PtySubscriber] = {}


class PtyManager:
    def __init__(self, events: RuntimeEventBroker | None = None) -> None:
        self._sessions: dict[str, _PtySession] = {}
        self._lock = threading.Lock()
        self._events = events or get_runtime_event_broker()

    def list(self) -> list[PtyInfo]:
        with self._lock:
            return [session.info.model_copy(deep=True) for session in self._sessions.values()]

    def get(self, pty_id: str) -> PtyInfo | None:
        with self._lock:
            session = self._sessions.get(pty_id)
            if session is None:
                return None
            self._refresh_status(session)
            return session.info.model_copy(deep=True)

    def create(
        self,
        command: str | None = None,
        cwd: str | None = None,
        title: str | None = None,
        cols: int = 80,
        rows: int = 24,
    ) -> PtyInfo:
        cwd_path = Path(cwd or os.getcwd()).resolve()
        resolved_command = command or _default_shell()
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        process = subprocess.Popen(
            resolved_command,
            cwd=str(cwd_path),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            shell=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
        pty_id = f"pty-{uuid.uuid4().hex[:8]}"
        now = time.time()
        info = PtyInfo(
            id=pty_id,
            title=title or f"Terminal {pty_id[-4:]}",
            command=resolved_command,
            cwd=str(cwd_path),
            status="running",
            pid=process.pid,
            cols=max(20, int(cols)),
            rows=max(5, int(rows)),
            created_at=now,
            updated_at=now,
        )
        session = _PtySession(info, process)
        with self._lock:
            self._sessions[pty_id] = session
        self._events.publish("pty.created", info=info.model_dump())
        self._start_reader(session)
        self._start_waiter(session)
        return info.model_copy(deep=True)

    def update(self, pty_id: str, *, title: str | None = None, cols: int | None = None, rows: int | None = None) -> PtyInfo:
        session = self._require_session(pty_id)
        with session.lock:
            if title is not None and title.strip():
                session.info.title = title.strip()
            if cols is not None:
                session.info.cols = max(20, int(cols))
            if rows is not None:
                session.info.rows = max(5, int(rows))
            session.info.updated_at = time.time()
        self._events.publish("pty.updated", info=session.info.model_dump())
        return session.info.model_copy(deep=True)

    def write(self, pty_id: str, data: str, append_newline: bool = False) -> PtyInfo:
        session = self._require_session(pty_id)
        self._refresh_status(session)
        if session.info.status != "running" or session.process.stdin is None:
            raise ValueError(f"PTY session is not running: {pty_id}")
        payload = data + ("\n" if append_newline else "")
        session.process.stdin.write(payload)
        session.process.stdin.flush()
        session.info.updated_at = time.time()
        self._events.publish("pty.input", pty_id=pty_id, size=len(payload))
        return session.info.model_copy(deep=True)

    def snapshot(self, pty_id: str, cursor: int = 0, wait_for_output: bool = False, timeout_seconds: float = 0.0) -> PtySnapshotResult:
        session = self._require_session(pty_id)
        self._refresh_status(session)
        with session.lock:
            absolute_end = session.info.buffer_start_cursor + len(session.buffer)
            start = max(session.info.buffer_start_cursor, min(cursor, absolute_end))
            relative_start = start - session.info.buffer_start_cursor
            if wait_for_output and relative_start >= len(session.buffer) and session.info.status == "running":
                session.condition.wait(timeout=max(0.0, timeout_seconds))
                self._refresh_status(session)
                absolute_end = session.info.buffer_start_cursor + len(session.buffer)
                start = max(session.info.buffer_start_cursor, min(cursor, absolute_end))
                relative_start = start - session.info.buffer_start_cursor
            output = session.buffer[relative_start:]
            next_cursor = session.info.buffer_start_cursor + len(session.buffer)
        return PtySnapshotResult(
            id=pty_id,
            start_cursor=start,
            cursor=next_cursor,
            output=output,
            status=session.info.status,
            exit_code=session.info.exit_code,
        )

    def read(self, pty_id: str, cursor: int = 0, wait_for_output: bool = False, timeout_seconds: float = 0.0) -> PtySnapshotResult:
        return self.snapshot(pty_id, cursor=cursor, wait_for_output=wait_for_output, timeout_seconds=timeout_seconds)

    def resize(self, pty_id: str, cols: int, rows: int) -> PtyInfo:
        info = self.update(pty_id, cols=cols, rows=rows)
        self._events.publish("pty.resized", pty_id=pty_id, cols=info.cols, rows=info.rows)
        return info

    def interrupt(self, pty_id: str) -> PtyInfo:
        session = self._require_session(pty_id)
        self._refresh_status(session)
        if session.info.status != "running":
            return session.info.model_copy(deep=True)
        if os.name == "nt":
            try:
                session.process.send_signal(signal.CTRL_BREAK_EVENT)
            except Exception:
                session.process.terminate()
        else:
            session.process.send_signal(signal.SIGINT)
        session.info.updated_at = time.time()
        self._events.publish("pty.interrupt", pty_id=pty_id)
        return session.info.model_copy(deep=True)

    def connect(self, pty_id: str, cursor: int = 0, heartbeat_seconds: float = 10.0):
        session = self._require_session(pty_id)
        subscriber_id = f"sub-{uuid.uuid4().hex[:8]}"
        with session.lock:
            start_cursor = max(session.info.buffer_start_cursor, cursor)
            subscriber = _PtySubscriber(subscriber_id, start_cursor)
            session.subscribers[subscriber_id] = subscriber
            session.info.subscriber_count = len(session.subscribers)
            session.info.transport_status = "attached"
            session.info.updated_at = time.time()
        self._events.publish("pty.connected", pty_id=pty_id, subscriber_id=subscriber_id, cursor=start_cursor)
        try:
            replay = self.snapshot(pty_id, cursor=start_cursor)
            if replay.output:
                subscriber.cursor = replay.cursor
                yield {
                    "type": "pty.output",
                    "pty_id": pty_id,
                    "subscriber_id": subscriber_id,
                    "start_cursor": replay.start_cursor,
                    "cursor": replay.cursor,
                    "output": replay.output,
                    "status": replay.status,
                    "exit_code": replay.exit_code,
                    "replay": True,
                }
            elif replay.status == "exited":
                yield {
                    "type": "pty.exited",
                    "pty_id": pty_id,
                    "subscriber_id": subscriber_id,
                    "start_cursor": replay.start_cursor,
                    "cursor": replay.cursor,
                    "status": replay.status,
                    "exit_code": replay.exit_code,
                }
                return

            while True:
                try:
                    item = subscriber.events.get(timeout=max(0.05, heartbeat_seconds))
                except queue.Empty:
                    current = self.get(pty_id)
                    yield {
                        "type": "heartbeat",
                        "pty_id": pty_id,
                        "subscriber_id": subscriber_id,
                        "start_cursor": subscriber.cursor,
                        "cursor": current.cursor if current is not None else subscriber.cursor,
                    }
                    continue
                if item is None:
                    break
                if item["type"] == "pty.output":
                    subscriber.cursor = int(item["cursor"])
                yield item
                if item["type"] in {"pty.exited", "pty.deleted"}:
                    break
        finally:
            with session.lock:
                session.subscribers.pop(subscriber_id, None)
                session.info.subscriber_count = len(session.subscribers)
                session.info.transport_status = "attached" if session.subscribers else "idle"
                session.info.updated_at = time.time()
            self._events.publish("pty.disconnected", pty_id=pty_id, subscriber_id=subscriber_id)

    def attach(self, pty_id: str, cursor: int = 0, heartbeat_seconds: float = 10.0):
        yield from self.connect(pty_id, cursor=cursor, heartbeat_seconds=heartbeat_seconds)

    def handle_connect_frame(self, pty_id: str, frame: dict[str, Any]) -> PtyFrameResult | None:
        frame_type = str(frame.get("type", "")).strip().lower()
        if not frame_type:
            return PtyFrameResult(type="pty.error", payload={"message": "missing frame type"})
        if frame_type == "ping":
            return PtyFrameResult(type="pty.pong", payload={"pty_id": pty_id})
        if frame_type == "input":
            data = str(frame.get("data", ""))
            append_newline = bool(frame.get("append_newline", False))
            info = self.write(pty_id, data, append_newline=append_newline)
            return PtyFrameResult(type="pty.ack", payload={"pty_id": pty_id, "action": "input", "cursor": info.cursor})
        if frame_type == "resize":
            cols = int(frame.get("cols", 80))
            rows = int(frame.get("rows", 24))
            info = self.resize(pty_id, cols, rows)
            return PtyFrameResult(
                type="pty.ack",
                payload={"pty_id": pty_id, "action": "resize", "cols": info.cols, "rows": info.rows},
            )
        if frame_type == "interrupt":
            info = self.interrupt(pty_id)
            return PtyFrameResult(type="pty.ack", payload={"pty_id": pty_id, "action": "interrupt", "status": info.status})
        if frame_type == "snapshot":
            cursor = int(frame.get("cursor", 0))
            result = self.snapshot(pty_id, cursor)
            return PtyFrameResult(type="pty.snapshot", payload=result.model_dump())
        if frame_type == "close":
            return PtyFrameResult(type="pty.close", payload={"pty_id": pty_id})
        return PtyFrameResult(type="pty.error", payload={"message": f"unsupported frame type: {frame_type}"})

    def remove(self, pty_id: str) -> bool:
        with self._lock:
            session = self._sessions.pop(pty_id, None)
        if session is None:
            return False
        session.closed = True
        try:
            if session.process.poll() is None:
                session.process.terminate()
                session.process.wait(timeout=1)
        except Exception:
            pass
        for stream in (session.process.stdin, session.process.stdout, session.process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
        with session.lock:
            self._refresh_status(session)
            session.condition.notify_all()
            for subscriber in session.subscribers.values():
                subscriber.events.put({"type": "pty.deleted", "pty_id": pty_id, "cursor": session.info.cursor})
                subscriber.events.put(None)
            session.subscribers.clear()
            session.info.subscriber_count = 0
            session.info.transport_status = "idle"
            session.info.updated_at = time.time()
        self._events.publish("pty.deleted", pty_id=pty_id)
        return True

    def close(self) -> None:
        with self._lock:
            pty_ids = list(self._sessions.keys())
        for pty_id in pty_ids:
            self.remove(pty_id)

    def _require_session(self, pty_id: str) -> _PtySession:
        with self._lock:
            session = self._sessions.get(pty_id)
        if session is None:
            raise KeyError(f"Unknown PTY session: {pty_id}")
        return session

    def _start_reader(self, session: _PtySession) -> None:
        def reader() -> None:
            stdout = session.process.stdout
            if stdout is None:
                return
            while True:
                try:
                    chunk = stdout.read(1)
                except ValueError:
                    break
                if chunk == "":
                    break
                with session.lock:
                    start_cursor = session.info.buffer_start_cursor + len(session.buffer)
                    session.buffer += chunk
                    if len(session.buffer) > 1024 * 1024:
                        excess = len(session.buffer) - 1024 * 1024
                        session.buffer = session.buffer[excess:]
                        session.info.buffer_start_cursor += excess
                    session.info.cursor = session.info.buffer_start_cursor + len(session.buffer)
                    session.info.updated_at = time.time()
                    event = {
                        "type": "pty.output",
                        "pty_id": session.info.id,
                        "start_cursor": start_cursor,
                        "cursor": session.info.cursor,
                        "output": chunk,
                        "status": session.info.status,
                        "exit_code": session.info.exit_code,
                        "replay": False,
                    }
                    for subscriber in session.subscribers.values():
                        subscriber.events.put(event)
                    session.condition.notify_all()
                self._events.publish("pty.output", pty_id=session.info.id, cursor=session.info.cursor, chunk=chunk)

        threading.Thread(target=reader, name=f"{session.info.id}-reader", daemon=True).start()

    def _start_waiter(self, session: _PtySession) -> None:
        def waiter() -> None:
            exit_code = session.process.wait()
            with session.lock:
                self._refresh_status(session, exit_code=exit_code)
                session.info.updated_at = time.time()
                event = {
                    "type": "pty.exited",
                    "pty_id": session.info.id,
                    "start_cursor": session.info.cursor,
                    "cursor": session.info.cursor,
                    "status": session.info.status,
                    "exit_code": session.info.exit_code,
                }
                for subscriber in session.subscribers.values():
                    subscriber.events.put(event)
                    subscriber.events.put(None)
                session.condition.notify_all()
            self._events.publish("pty.exited", pty_id=session.info.id, exit_code=exit_code)

        threading.Thread(target=waiter, name=f"{session.info.id}-waiter", daemon=True).start()

    def _refresh_status(self, session: _PtySession, exit_code: int | None = None) -> None:
        code = session.process.poll() if exit_code is None else exit_code
        if code is None:
            session.info.status = "running"
            return
        session.info.status = "exited"
        session.info.exit_code = int(code)


_PTY_MANAGER = PtyManager()


def get_pty_manager() -> PtyManager:
    return _PTY_MANAGER


def _default_shell() -> str:
    if os.name == "nt":
        return "powershell"
    return os.environ.get("SHELL", "bash")

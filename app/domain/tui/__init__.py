from __future__ import annotations

import os
import queue
import threading
import time
from typing import Any

from app.domain.service import EventStreamSession, LocalServiceClient, LocalServiceManager, ServiceClientError


class _PtyLiveState:
    def __init__(self) -> None:
        self.pty_id: str | None = None
        self.cursor = 0
        self.output = ""
        self.connected = False
        self.transport = "snapshot"
        self.last_error: str | None = None
        self._session = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def switch(self, client: LocalServiceClient, pty_id: str | None) -> None:
        if pty_id == self.pty_id:
            return
        self.close()
        self.pty_id = pty_id
        self.cursor = 0
        self.output = ""
        self.last_error = None
        self.transport = "snapshot"
        if not pty_id:
            return
        try:
            session = client.connect_pty_websocket(pty_id, 0)
        except ServiceClientError as exc:
            self.last_error = str(exc)
            return
        self._session = session
        self.connected = True
        self.transport = "websocket"
        self._stop.clear()
        self._thread = threading.Thread(target=self._reader_loop, name=f"tui-pty-{pty_id}", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self.connected = False
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
        self._session = None
        self._thread = None
        self.transport = "snapshot"

    def snapshot_sync(self, client: LocalServiceClient) -> None:
        if not self.pty_id or self.connected:
            return
        try:
            payload = client.snapshot_pty(self.pty_id, self.cursor)
        except ServiceClientError as exc:
            self.last_error = str(exc)
            return
        info = payload.get("snapshot", {})
        if not info:
            return
        with self._lock:
            self.output += str(info.get("output", ""))
            self.cursor = int(info.get("cursor", self.cursor))

    def send_input(self, client: LocalServiceClient, data: str, append_newline: bool = True) -> None:
        if self.connected and self._session is not None:
            self._session.send_frame({"type": "input", "data": data, "append_newline": append_newline})
            return
        client.write_pty(self.pty_id or "", {"data": data, "append_newline": append_newline})

    def resize(self, client: LocalServiceClient, cols: int, rows: int) -> None:
        if self.connected and self._session is not None:
            self._session.send_frame({"type": "resize", "cols": cols, "rows": rows})
            return
        client.resize_pty(self.pty_id or "", {"cols": cols, "rows": rows})

    def interrupt(self, client: LocalServiceClient) -> None:
        if self.connected and self._session is not None:
            self._session.send_frame({"type": "interrupt"})
            return
        client.interrupt_pty(self.pty_id or "")

    def read_output(self) -> tuple[str, int, str, str | None]:
        with self._lock:
            return self.output, self.cursor, self.transport, self.last_error

    def _reader_loop(self) -> None:
        while not self._stop.is_set() and self._session is not None:
            try:
                frame = self._session.recv_frame()
            except Exception as exc:
                self.connected = False
                self.transport = "snapshot"
                self.last_error = str(exc)
                break
            self._apply_frame(frame)

    def _apply_frame(self, frame: dict[str, Any]) -> None:
        frame_type = str(frame.get("type", ""))
        payload = frame.get("payload", frame)
        if not isinstance(payload, dict):
            payload = {}
        if frame_type == "pty.output":
            with self._lock:
                self.output += str(payload.get("output", frame.get("output", "")))
                self.cursor = int(payload.get("cursor", frame.get("cursor", self.cursor)))
            return
        if frame_type == "pty.snapshot":
            with self._lock:
                self.output += str(payload.get("output", ""))
                self.cursor = int(payload.get("cursor", self.cursor))
            return
        if frame_type in {"pty.exited", "pty.deleted", "pty.close"}:
            self.connected = False
            self.transport = "snapshot"
            with self._lock:
                self.cursor = int(payload.get("cursor", frame.get("cursor", self.cursor)))
            return
        if frame_type == "pty.error":
            self.last_error = str(payload.get("message", "pty error"))


class _RuntimeEventReader:
    def __init__(self, client: LocalServiceClient) -> None:
        self._client = client
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_event_id = 0
        self._session: EventStreamSession | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="tui-events", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
        self._session = None

    def next_event(self, timeout: float = 0.0) -> dict[str, Any] | None:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._session = self._client.open_event_stream(self._last_event_id)
                while not self._stop.is_set():
                    event = self._session.recv_event()
                    event_id = event.get("id")
                    if isinstance(event_id, int) and event_id > self._last_event_id:
                        self._last_event_id = event_id
                    self._queue.put(event)
            except Exception as exc:
                self._queue.put({"event": "tui.stream.error", "data": {"message": str(exc)}})
                time.sleep(0.5)
            finally:
                if self._session is not None:
                    try:
                        self._session.close()
                    except Exception:
                        pass
                self._session = None


class _InputReader:
    def __init__(self) -> None:
        self._queue: queue.Queue[str] = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.prompt = "tui> "

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="tui-input", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()

    def next_input(self, timeout: float = 0.0) -> str | None:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                value = input(self.prompt)
            except (EOFError, KeyboardInterrupt):
                self._queue.put("/quit")
                return
            self._queue.put(value.strip())


class _TUIControllerState:
    def __init__(self, default_session: str) -> None:
        self.active_session = default_session
        self.active_pty: str | None = None
        self.show_sessions = True
        self.notice: str | None = None
        self.last_event: str | None = None

    def apply_control_command(self, command: str, payload: dict[str, Any]) -> bool:
        if command == "open_session":
            session_id = str(payload.get("session_id", "")).strip()
            if session_id:
                self.active_session = session_id
                self.show_sessions = False
            return True
        if command == "open_pty":
            pty_id = str(payload.get("pty_id", "")).strip()
            if pty_id:
                self.active_pty = pty_id
            return True
        if command == "show_sessions":
            self.show_sessions = True
            return True
        if command == "refresh":
            return True
        if command == "notice":
            message = str(payload.get("message", "")).strip()
            self.notice = message or None
            return True
        return False


def run_tui(base_url: str, default_session: str = "default", *, config_path: str | None = None, auto_start: bool = True) -> int:
    manager = LocalServiceManager(base_url, config_path=config_path)
    try:
        started = manager.ensure_running(auto_start=auto_start)
    except ServiceClientError as exc:
        print(f"[tui] {exc}")
        print("[tui] start the local service first: coding-agent serve --host 127.0.0.1 --port 8000")
        return 1

    client = LocalServiceClient(base_url)
    health = client.health()
    if started:
        print(f"[tui] started local service at {base_url}")
    print(f"[tui] connected to {base_url} ({health.get('status', 'unknown')})")

    controller = _TUIControllerState(default_session)
    active_pty_state = _PtyLiveState()
    events = _RuntimeEventReader(client)
    inputs = _InputReader()
    events.start()
    inputs.start()
    session_record: dict[str, Any] | None = None
    sessions_payload: dict[str, Any] | None = None
    pty_payload: dict[str, Any] | None = None
    dirty = True
    last_refresh_at = 0.0
    try:
        while True:
            event = events.next_event(timeout=0.05)
            while event is not None:
                dirty = _apply_runtime_event(controller, event) or dirty
                event = events.next_event(timeout=0.0)

            user_input = inputs.next_input(timeout=0.0)
            if user_input is not None:
                should_exit = _handle_user_input(client, controller, active_pty_state, session_record, user_input)
                dirty = True
                if should_exit:
                    return 0

            inputs.prompt = "answer> " if _awaiting_input(session_record) else "tui> "

            if dirty or (time.time() - last_refresh_at) >= 1.0:
                session_record = _safe_get_session(client, controller.active_session)
                sessions_payload = _safe_list_sessions(client)
                pty_payload = _safe_list_pty(client)
                active_pty_state.switch(client, controller.active_pty)
                active_pty_state.snapshot_sync(client)
                active_pty_output, _, active_pty_transport, active_pty_error = active_pty_state.read_output()
                _clear_screen()
                print(
                    render_dashboard(
                        controller.active_session,
                        session_record,
                        sessions_payload,
                        pty_payload=pty_payload,
                        active_pty=controller.active_pty,
                        active_pty_output=active_pty_output,
                        active_pty_transport=active_pty_transport,
                        active_pty_error=active_pty_error,
                        show_sessions=controller.show_sessions,
                        notice=controller.notice,
                        last_event=controller.last_event,
                    )
                )
                dirty = False
                last_refresh_at = time.time()
    finally:
        events.close()
        inputs.close()
        active_pty_state.close()


def render_dashboard(
    active_session: str,
    session_record: dict[str, Any] | None,
    sessions_payload: dict[str, Any] | None,
    *,
    pty_payload: dict[str, Any] | None = None,
    active_pty: str | None = None,
    active_pty_output: str = "",
    active_pty_transport: str = "snapshot",
    active_pty_error: str | None = None,
    show_sessions: bool,
    notice: str | None = None,
    last_event: str | None = None,
) -> str:
    lines = [
        "Coding Agent TUI",
        f"Active session: {active_session}",
        f"Active pty: {active_pty or '<none>'}",
        "Commands: /sessions /open <id> /new <id> /reset /retry /abort /fork [id] /back /refresh /help /quit",
        "PTY: /pty /pty-new [command] /pty-open <id> /pty-send <text> /pty-read /pty-attach /pty-resize <cols> <rows> /pty-interrupt",
        "",
    ]
    if notice:
        lines.append(f"Notice: {notice}")
    if last_event:
        lines.append(f"Last event: {last_event}")
    if notice or last_event:
        lines.append("")
    if show_sessions:
        lines.append("Sessions")
        lines.extend(_render_sessions(sessions_payload))
        lines.append("")
        lines.append("PTY Sessions")
        lines.extend(_render_ptys(pty_payload))
    lines.append("")
    if active_pty:
        lines.append("Active PTY Output")
        lines.append(f"  transport={active_pty_transport}")
        if active_pty_error:
            lines.append(f"  transport_error={active_pty_error}")
        lines.extend(_render_pty_output(active_pty_output))
        lines.append("")
    lines.append("Conversation")
    lines.extend(_render_conversation(session_record))
    return "\n".join(lines)


def _apply_runtime_event(controller: _TUIControllerState, event: dict[str, Any]) -> bool:
    event_name = str(event.get("event", "")).strip()
    controller.last_event = event_name or controller.last_event
    payload = event.get("data", {})
    if not isinstance(payload, dict):
        payload = {}
    if event_name == "heartbeat":
        return False
    if event_name == "tui.stream.error":
        controller.notice = str(payload.get("message", "event stream error"))
        return True
    if event_name == "tui.command":
        command = str(payload.get("properties", {}).get("command", payload.get("command", ""))).strip()
        control_payload = payload.get("properties", {}).get("payload", payload.get("payload", {}))
        if not isinstance(control_payload, dict):
            control_payload = {}
        return controller.apply_control_command(command, control_payload)
    return True


def _safe_get_session(client: LocalServiceClient, session_id: str) -> dict[str, Any] | None:
    try:
        return client.get_session(session_id)
    except ServiceClientError:
        return None


def _safe_list_sessions(client: LocalServiceClient) -> dict[str, Any] | None:
    try:
        return client.list_sessions()
    except ServiceClientError:
        return None


def _safe_list_pty(client: LocalServiceClient) -> dict[str, Any] | None:
    try:
        return client.list_pty_sessions()
    except ServiceClientError:
        return None


def _awaiting_input(session_record: dict[str, Any] | None) -> bool:
    if not session_record:
        return False
    info = session_record.get("session", {}).get("info", {})
    return bool(info.get("awaiting_input"))


def _render_sessions(sessions_payload: dict[str, Any] | None) -> list[str]:
    if not sessions_payload:
        return ["  <service unavailable>"]
    sessions = sessions_payload.get("sessions", [])
    if not sessions:
        return ["  <no sessions>"]
    lines: list[str] = []
    for item in sessions[:12]:
        waiting = " waiting" if item.get("awaiting_input") else ""
        lines.append(f"  {item.get('id')}  {item.get('mode')}{waiting}")
    return lines


def _render_ptys(pty_payload: dict[str, Any] | None) -> list[str]:
    if not pty_payload:
        return ["  <service unavailable>"]
    sessions = pty_payload.get("sessions", [])
    if not sessions:
        return ["  <no pty sessions>"]
    lines: list[str] = []
    for item in sessions[:8]:
        lines.append(f"  {item.get('id')}  {item.get('status')}  {item.get('title')}")
    return lines


def _render_conversation(session_record: dict[str, Any] | None) -> list[str]:
    if not session_record:
        return ["  <new session>"]
    info = session_record.get("session", {}).get("info", {})
    lines = [f"  mode={info.get('mode', 'build')}"]
    if info.get("awaiting_input"):
        lines.append(f"  pending question: {info.get('pending_question') or 'question requested'}")
    messages = session_record.get("session", {}).get("messages", [])
    if not messages:
        lines.append("  <no messages>")
        return lines
    for message in messages[-8:]:
        role = message.get("role", "unknown")
        text = _extract_last_text(message) or _extract_tool_summary(message)
        if not text:
            continue
        preview = text.replace("\n", " ").strip()
        lines.append(f"  [{role}] {preview[:180]}")
    return lines


def _render_pty_output(output: str) -> list[str]:
    if not output.strip():
        return ["  <no output yet>"]
    lines = output.splitlines()[-12:]
    return [f"  {line}" for line in lines]


def _extract_last_text(message: dict[str, Any]) -> str:
    parts = message.get("parts", [])
    texts = [part.get("text", "") for part in parts if part.get("type") == "text" and part.get("text")]
    return "\n".join(texts).strip()


def _extract_tool_summary(message: dict[str, Any]) -> str:
    parts = message.get("parts", [])
    snippets: list[str] = []
    for part in parts:
        if part.get("type") != "tool":
            continue
        tool = part.get("tool", "tool")
        state = part.get("state", {})
        output = state.get("output") or state.get("error") or ""
        snippets.append(f"{tool}: {str(output)[:120]}")
    return "\n".join(snippets).strip()


def _clear_screen() -> None:
    if os.name == "nt":
        os.system("cls")
    else:
        print("\033[2J\033[H", end="")


def _handle_user_input(
    client: LocalServiceClient,
    controller: _TUIControllerState,
    active_pty_state: _PtyLiveState,
    session_record: dict[str, Any] | None,
    user_input: str,
) -> bool:
    if not user_input:
        return False
    if user_input in {"/quit", "/exit"}:
        return True
    if user_input == "/help":
        controller.show_sessions = True
        controller.notice = None
        return False
    if user_input == "/refresh":
        return False
    if user_input == "/sessions":
        controller.show_sessions = True
        return False
    if user_input == "/pty":
        controller.show_sessions = True
        return False
    if user_input.startswith("/pty-new"):
        command = user_input.split(" ", 1)[1].strip() if " " in user_input else None
        try:
            created = client.create_pty({"command": command} if command else {})
            controller.active_pty = created.get("pty", {}).get("id")
            controller.notice = f"opened PTY {controller.active_pty}"
        except ServiceClientError as exc:
            controller.notice = str(exc)
        return False
    if user_input.startswith("/pty-open "):
        controller.active_pty = user_input.split(" ", 1)[1].strip() or controller.active_pty
        return False
    if user_input.startswith("/pty-send "):
        if not controller.active_pty:
            controller.notice = "no active pty"
            return False
        data = user_input.split(" ", 1)[1]
        try:
            active_pty_state.send_input(client, data, append_newline=True)
        except ServiceClientError as exc:
            controller.notice = str(exc)
        return False
    if user_input.startswith("/pty-resize "):
        if not controller.active_pty:
            controller.notice = "no active pty"
            return False
        parts = user_input.split()
        if len(parts) != 3:
            controller.notice = "usage: /pty-resize <cols> <rows>"
            return False
        try:
            active_pty_state.resize(client, int(parts[1]), int(parts[2]))
        except (ServiceClientError, ValueError) as exc:
            controller.notice = str(exc)
        return False
    if user_input == "/pty-interrupt":
        if not controller.active_pty:
            controller.notice = "no active pty"
            return False
        try:
            active_pty_state.interrupt(client)
        except ServiceClientError as exc:
            controller.notice = str(exc)
        return False
    if user_input == "/pty-read":
        controller.notice = "active PTY output is already live in the dashboard"
        return False
    if user_input == "/pty-attach":
        controller.notice = "dashboard keeps the PTY transport alive when possible"
        return False
    if user_input.startswith("/open "):
        controller.active_session = user_input.split(" ", 1)[1].strip() or controller.active_session
        controller.show_sessions = False
        return False
    if user_input.startswith("/new "):
        controller.active_session = user_input.split(" ", 1)[1].strip() or controller.active_session
        controller.show_sessions = False
        return False
    if user_input == "/back":
        controller.show_sessions = True
        return False
    if user_input == "/reset":
        try:
            client.reset(controller.active_session)
            controller.notice = f"reset session: {controller.active_session}"
        except ServiceClientError as exc:
            controller.notice = str(exc)
        return False
    if user_input == "/retry":
        try:
            response = client.retry(controller.active_session, {"stream": False})
            controller.notice = str(response.get("result", ""))
        except ServiceClientError as exc:
            controller.notice = str(exc)
        return False
    if user_input == "/abort":
        try:
            client.abort(controller.active_session)
            controller.notice = f"abort requested for {controller.active_session}"
        except ServiceClientError as exc:
            controller.notice = str(exc)
        return False
    if user_input.startswith("/fork"):
        suffix = user_input.split(" ", 1)[1].strip() if " " in user_input else ""
        payload = {"session_id": suffix} if suffix else {}
        try:
            response = client.fork_session(controller.active_session, payload)
            session_info = response.get("session", {}).get("info", {})
            controller.active_session = session_info.get("id", controller.active_session)
            controller.show_sessions = False
            controller.notice = f"forked into {controller.active_session}"
        except ServiceClientError as exc:
            controller.notice = str(exc)
        return False
    return _submit_message(client, controller.active_session, session_record, user_input, controller)


def _submit_message(
    client: LocalServiceClient,
    session_id: str,
    session_record: dict[str, Any] | None,
    user_input: str,
    controller: _TUIControllerState,
) -> bool:
    try:
        if _awaiting_input(session_record):
            response = client.answer(session_id, {"user_input": user_input, "stream": False})
        elif session_record is None:
            response = client.run({"prompt": user_input, "session_id": session_id, "stream": False})
        else:
            response = client.resume(session_id, {"user_input": user_input, "stream": False})
        controller.notice = str(response.get("result", ""))
        return False
    except ServiceClientError as exc:
        controller.notice = str(exc)
        return False

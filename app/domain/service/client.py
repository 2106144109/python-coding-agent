from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

try:
    import websocket
except ModuleNotFoundError:  # pragma: no cover - optional transport dependency
    websocket = None


class ServiceClientError(Exception):
    pass


class PtyWebSocketSession:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def send_frame(self, frame: dict[str, Any]) -> None:
        self._connection.send(json.dumps(frame, ensure_ascii=False))

    def recv_frame(self) -> dict[str, Any]:
        payload = self._connection.recv()
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8", errors="replace")
        return json.loads(payload)

    def close(self) -> None:
        self._connection.close()


class EventStreamSession:
    def __init__(self, response: Any) -> None:
        self._response = response
        self._closed = False

    def recv_event(self) -> dict[str, Any]:
        event_name = ""
        data_lines: list[str] = []
        event_id: int | None = None
        while True:
            raw = self._response.readline()
            if raw in {b"", ""}:
                raise EOFError("event stream closed")
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            line = raw.rstrip("\r\n")
            if not line:
                payload = json.loads("\n".join(data_lines) or "{}")
                return {"id": event_id, "event": event_name or payload.get("type", ""), "data": payload}
            if line.startswith("id:"):
                try:
                    event_id = int(line[3:].strip())
                except ValueError:
                    event_id = None
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._response.close()


class LocalServiceClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def health(self) -> dict[str, Any]:
        return self._request_json("GET", "/health")

    def instance(self) -> dict[str, Any]:
        return self._request_json("GET", "/instance")

    def project(self) -> dict[str, Any]:
        return self._request_json("GET", "/project")

    def list_mcp_servers(self) -> dict[str, Any]:
        return self._request_json("GET", "/mcp")

    def connect_mcp_server(self, name: str) -> dict[str, Any]:
        return self._request_json("POST", f"/mcp/{urllib.parse.quote(name, safe='')}/connect")

    def disconnect_mcp_server(self, name: str) -> dict[str, Any]:
        return self._request_json("POST", f"/mcp/{urllib.parse.quote(name, safe='')}/disconnect")

    def restart_mcp_server(self, name: str) -> dict[str, Any]:
        return self._request_json("POST", f"/mcp/{urllib.parse.quote(name, safe='')}/restart")

    def list_mcp_tools(self, name: str) -> dict[str, Any]:
        return self._request_json("GET", f"/mcp/{urllib.parse.quote(name, safe='')}/tools")

    def list_mcp_prompts(self, name: str) -> dict[str, Any]:
        return self._request_json("GET", f"/mcp/{urllib.parse.quote(name, safe='')}/prompts")

    def list_mcp_resources(self, name: str) -> dict[str, Any]:
        return self._request_json("GET", f"/mcp/{urllib.parse.quote(name, safe='')}/resources")

    def list_plugins(self) -> dict[str, Any]:
        return self._request_json("GET", "/plugins")

    def load_plugin(self, name: str) -> dict[str, Any]:
        return self._request_json("POST", f"/plugins/{urllib.parse.quote(name, safe='')}/load")

    def unload_plugin(self, name: str) -> dict[str, Any]:
        return self._request_json("POST", f"/plugins/{urllib.parse.quote(name, safe='')}/unload")

    def reload_plugin(self, name: str) -> dict[str, Any]:
        return self._request_json("POST", f"/plugins/{urllib.parse.quote(name, safe='')}/reload")

    def list_plugin_tools(self, name: str) -> dict[str, Any]:
        return self._request_json("GET", f"/plugins/{urllib.parse.quote(name, safe='')}/tools")

    def list_sessions(self) -> dict[str, Any]:
        return self._request_json("GET", "/sessions")

    def list_tasks(self, session_id: str | None = None) -> dict[str, Any]:
        suffix = ""
        if session_id is not None:
            suffix = f"?session_id={urllib.parse.quote(session_id, safe='')}"
        return self._request_json("GET", f"/tasks{suffix}")

    def get_task(self, task_id: str) -> dict[str, Any]:
        return self._request_json("GET", f"/tasks/{urllib.parse.quote(task_id, safe='')}")

    def list_session_status(self) -> dict[str, Any]:
        return self._request_json("GET", "/sessions/status")

    def list_questions(self, session_id: str | None = None, status: str | None = "pending") -> dict[str, Any]:
        query: list[str] = []
        if session_id is not None:
            query.append(f"session_id={urllib.parse.quote(session_id, safe='')}")
        if status is not None:
            query.append(f"status={urllib.parse.quote(status, safe='')}")
        suffix = f"?{'&'.join(query)}" if query else ""
        return self._request_json("GET", f"/questions{suffix}")

    def reply_question(self, request_id: str, answer: str) -> dict[str, Any]:
        return self._request_json("POST", f"/questions/{urllib.parse.quote(request_id, safe='')}/reply", {"answer": answer})

    def reject_question(self, request_id: str) -> dict[str, Any]:
        return self._request_json("POST", f"/questions/{urllib.parse.quote(request_id, safe='')}/reject")

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self._request_json("GET", f"/sessions/{urllib.parse.quote(session_id, safe='')}")

    def list_session_messages(
        self,
        session_id: str,
        *,
        limit: int = 20,
        before: str | None = None,
        after: str | None = None,
    ) -> dict[str, Any]:
        query = [f"limit={int(limit)}"]
        if before is not None:
            query.append(f"before={urllib.parse.quote(before, safe='')}")
        if after is not None:
            query.append(f"after={urllib.parse.quote(after, safe='')}")
        suffix = f"?{'&'.join(query)}" if query else ""
        return self._request_json("GET", f"/sessions/{urllib.parse.quote(session_id, safe='')}/messages{suffix}")

    def get_todo(self, session_id: str) -> dict[str, Any]:
        return self._request_json("GET", f"/sessions/{urllib.parse.quote(session_id, safe='')}/todo")

    def fork_session(self, session_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request_json("POST", f"/sessions/{urllib.parse.quote(session_id, safe='')}/fork", payload or {})

    def abort(self, session_id: str) -> dict[str, Any]:
        return self._request_json("POST", f"/sessions/{urllib.parse.quote(session_id, safe='')}/abort")

    def events(self, last_event_id: int = 0) -> str:
        request = urllib.request.Request(
            f"{self.base_url}/events?last_event_id={last_event_id}",
            headers={"Accept": "text/event-stream"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise ServiceClientError(f"HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise ServiceClientError(f"service unavailable: {exc.reason}") from exc
        except OSError as exc:
            raise ServiceClientError(f"service unavailable: {exc}") from exc

    def open_event_stream(self, last_event_id: int = 0) -> EventStreamSession:
        request = urllib.request.Request(
            f"{self.base_url}/events?last_event_id={last_event_id}",
            headers={"Accept": "text/event-stream"},
            method="GET",
        )
        try:
            response = urllib.request.urlopen(request, timeout=30)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise ServiceClientError(f"HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise ServiceClientError(f"service unavailable: {exc.reason}") from exc
        except OSError as exc:
            raise ServiceClientError(f"service unavailable: {exc}") from exc
        return EventStreamSession(response)

    def send_tui_command(self, command: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request_json("POST", "/tui/commands", {"command": command, "payload": payload or {}})

    def list_pty_sessions(self) -> dict[str, Any]:
        return self._request_json("GET", "/pty")

    def list_worktrees(self) -> dict[str, Any]:
        return self._request_json("GET", "/worktrees")

    def create_worktree(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request_json("POST", "/worktrees", payload or {})

    def reset_worktree(self, name: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request_json("POST", f"/worktrees/{urllib.parse.quote(name, safe='')}/reset", payload or {})

    def delete_worktree(self, name: str) -> dict[str, Any]:
        return self._request_json("DELETE", f"/worktrees/{urllib.parse.quote(name, safe='')}")

    def create_pty(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request_json("POST", "/pty", payload or {})

    def get_pty(self, pty_id: str) -> dict[str, Any]:
        return self._request_json("GET", f"/pty/{urllib.parse.quote(pty_id, safe='')}")

    def update_pty(self, pty_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json("PUT", f"/pty/{urllib.parse.quote(pty_id, safe='')}", payload)

    def snapshot_pty(self, pty_id: str, cursor: int = 0) -> dict[str, Any]:
        return self._request_json("GET", f"/pty/{urllib.parse.quote(pty_id, safe='')}/snapshot?cursor={cursor}")

    def read_pty(self, pty_id: str, cursor: int = 0) -> dict[str, Any]:
        return self.snapshot_pty(pty_id, cursor)

    def connect_pty(self, pty_id: str, cursor: int = 0) -> str:
        request = urllib.request.Request(
            f"{self.base_url}/pty/{urllib.parse.quote(pty_id, safe='')}/connect?cursor={cursor}",
            headers={"Accept": "text/event-stream"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise ServiceClientError(f"HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise ServiceClientError(f"service unavailable: {exc.reason}") from exc
        except OSError as exc:
            raise ServiceClientError(f"service unavailable: {exc}") from exc

    def attach_pty(self, pty_id: str, cursor: int = 0) -> str:
        return self.connect_pty(pty_id, cursor)

    def connect_pty_websocket(self, pty_id: str, cursor: int = 0) -> PtyWebSocketSession:
        if websocket is None:
            raise ServiceClientError("websocket-client is not installed in the current environment")
        base = self.base_url
        if base.startswith("https://"):
            ws_base = "wss://" + base[len("https://") :]
        elif base.startswith("http://"):
            ws_base = "ws://" + base[len("http://") :]
        else:
            ws_base = base
        url = f"{ws_base}/pty/{urllib.parse.quote(pty_id, safe='')}/connect?cursor={cursor}"
        try:
            connection = websocket.create_connection(url, timeout=15)
        except Exception as exc:
            raise ServiceClientError(f"websocket unavailable: {exc}") from exc
        return PtyWebSocketSession(connection)

    def write_pty(self, pty_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json("POST", f"/pty/{urllib.parse.quote(pty_id, safe='')}/write", payload)

    def resize_pty(self, pty_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.update_pty(pty_id, payload)

    def interrupt_pty(self, pty_id: str) -> dict[str, Any]:
        return self._request_json("POST", f"/pty/{urllib.parse.quote(pty_id, safe='')}/interrupt")

    def delete_pty(self, pty_id: str) -> dict[str, Any]:
        return self._request_json("DELETE", f"/pty/{urllib.parse.quote(pty_id, safe='')}")

    def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json("POST", "/runs", payload)

    def resume(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json("POST", f"/sessions/{urllib.parse.quote(session_id, safe='')}/resume", payload)

    def retry(self, session_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request_json("POST", f"/sessions/{urllib.parse.quote(session_id, safe='')}/retry", payload or {})

    def answer(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json("POST", f"/sessions/{urllib.parse.quote(session_id, safe='')}/answer", payload)

    def reset(self, session_id: str) -> dict[str, Any]:
        return self._request_json("POST", f"/sessions/{urllib.parse.quote(session_id, safe='')}/reset")

    def _request_json(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise ServiceClientError(f"HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise ServiceClientError(f"service unavailable: {exc.reason}") from exc
        except OSError as exc:
            raise ServiceClientError(f"service unavailable: {exc}") from exc

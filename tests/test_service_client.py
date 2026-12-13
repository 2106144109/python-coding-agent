from __future__ import annotations

import json
import unittest
from email.message import Message
from unittest.mock import patch

from app.domain.service import LocalServiceClient, LocalServiceManager, ServiceClientError


class _FakeHTTPResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.headers = Message()
        self.headers["Content-Type"] = "application/json; charset=utf-8"

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def readline(self):
        return b""

    def close(self) -> None:
        return None


class _FakeEventResponse:
    def __init__(self, lines: list[str]) -> None:
        self._lines = [line.encode("utf-8") for line in lines]

    def readline(self):
        if not self._lines:
            return b""
        return self._lines.pop(0)

    def close(self) -> None:
        return None


class _FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, payload: str) -> None:
        self.sent.append(payload)

    def recv(self) -> str:
        return json.dumps({"type": "pty.ack", "payload": {"action": "ping"}})

    def close(self) -> None:
        return None


class ServiceClientTests(unittest.TestCase):
    def test_client_builds_expected_requests(self) -> None:
        seen: list[tuple[str, str, str | None]] = []

        def fake_urlopen(request, timeout=0):
            body = None if request.data is None else request.data.decode("utf-8")
            seen.append((request.method, request.full_url, body))
            return _FakeHTTPResponse({"ok": True})

        client = LocalServiceClient("http://127.0.0.1:8000")
        with patch("app.domain.service.client.urllib.request.urlopen", side_effect=fake_urlopen):
            client.health()
            client.instance()
            client.project()
            client.list_mcp_servers()
            client.connect_mcp_server("demo")
            client.disconnect_mcp_server("demo")
            client.restart_mcp_server("demo")
            client.list_mcp_tools("demo")
            client.list_mcp_prompts("demo")
            client.list_mcp_resources("demo")
            client.list_plugins()
            client.load_plugin("demo")
            client.unload_plugin("demo")
            client.reload_plugin("demo")
            client.list_plugin_tools("demo")
            client.list_session_status()
            client.list_tasks("demo")
            client.get_task("task-1")
            client.list_questions("demo")
            client.reply_question("question-1", "README.md")
            client.reject_question("question-2")
            client.get_session("demo")
            client.list_session_messages("demo", limit=5, before="msg_1")
            client.fork_session("demo", {"session_id": "demo-fork"})
            client.abort("demo")
            client.send_tui_command("refresh", {"source": "test"})
            client.list_pty_sessions()
            client.list_worktrees()
            client.create_worktree({"name": "feature-a", "bootstrap_command": "python -V"})
            client.reset_worktree("feature-a", {"bootstrap_command": "python -V"})
            client.delete_worktree("feature-a")
            client.create_pty({"command": "powershell"})
            client.get_pty("pty-1234")
            client.update_pty("pty-1234", {"title": "Demo PTY", "cols": 100})
            client.snapshot_pty("pty-1234", 3)
            client.read_pty("pty-1234", 3)
            client.connect_pty("pty-1234", 4)
            client.attach_pty("pty-1234", 4)
            client.write_pty("pty-1234", {"data": "echo hi", "append_newline": True})
            client.resize_pty("pty-1234", {"cols": 120, "rows": 40})
            client.interrupt_pty("pty-1234")
            client.delete_pty("pty-1234")
            client.get_todo("demo")
            client.run({"prompt": "hi", "session_id": "demo"})
            client.retry("demo", {"stream": False})
            client.answer("demo", {"user_input": "reply"})

        self.assertEqual(seen[0], ("GET", "http://127.0.0.1:8000/health", None))
        self.assertEqual(seen[1], ("GET", "http://127.0.0.1:8000/instance", None))
        self.assertEqual(seen[2], ("GET", "http://127.0.0.1:8000/project", None))
        self.assertEqual(seen[3], ("GET", "http://127.0.0.1:8000/mcp", None))
        self.assertIn("/mcp/demo/connect", seen[4][1])
        self.assertIn("/mcp/demo/disconnect", seen[5][1])
        self.assertIn("/mcp/demo/restart", seen[6][1])
        self.assertIn("/mcp/demo/tools", seen[7][1])
        self.assertIn("/mcp/demo/prompts", seen[8][1])
        self.assertIn("/mcp/demo/resources", seen[9][1])
        self.assertEqual(seen[10], ("GET", "http://127.0.0.1:8000/plugins", None))
        self.assertIn("/plugins/demo/load", seen[11][1])
        self.assertIn("/plugins/demo/unload", seen[12][1])
        self.assertIn("/plugins/demo/reload", seen[13][1])
        self.assertIn("/plugins/demo/tools", seen[14][1])
        self.assertEqual(seen[15], ("GET", "http://127.0.0.1:8000/sessions/status", None))
        self.assertIn("/tasks?session_id=demo", seen[16][1])
        self.assertIn("/tasks/task-1", seen[17][1])
        self.assertIn("/questions?session_id=demo&status=pending", seen[18][1])
        self.assertIn("/questions/question-1/reply", seen[19][1])
        self.assertIn("/questions/question-2/reject", seen[20][1])
        self.assertEqual(seen[21], ("GET", "http://127.0.0.1:8000/sessions/demo", None))
        self.assertIn("/sessions/demo/messages?limit=5&before=msg_1", seen[22][1])
        self.assertIn("/sessions/demo/fork", seen[23][1])
        self.assertIn("/sessions/demo/abort", seen[24][1])
        self.assertIn("/tui/commands", seen[25][1])
        self.assertEqual(seen[26], ("GET", "http://127.0.0.1:8000/pty", None))
        self.assertEqual(seen[27], ("GET", "http://127.0.0.1:8000/worktrees", None))
        self.assertIn("/worktrees", seen[28][1])
        self.assertIn('"bootstrap_command": "python -V"', seen[28][2] or "")
        self.assertIn("/worktrees/feature-a/reset", seen[29][1])
        self.assertIn('"bootstrap_command": "python -V"', seen[29][2] or "")
        self.assertEqual(seen[30], ("DELETE", "http://127.0.0.1:8000/worktrees/feature-a", None))
        self.assertIn("/pty", seen[31][1])
        self.assertIn("/pty/pty-1234", seen[32][1])
        self.assertIn("/pty/pty-1234", seen[33][1])
        self.assertIn("/pty/pty-1234/snapshot?cursor=3", seen[34][1])
        self.assertIn("/pty/pty-1234/snapshot?cursor=3", seen[35][1])
        self.assertIn("/pty/pty-1234/connect?cursor=4", seen[36][1])
        self.assertIn("/pty/pty-1234/connect?cursor=4", seen[37][1])
        self.assertIn("/pty/pty-1234/write", seen[38][1])
        self.assertIn("/pty/pty-1234", seen[39][1])
        self.assertEqual(seen[39][0], "PUT")
        self.assertIn("/pty/pty-1234/interrupt", seen[40][1])
        self.assertEqual(seen[41], ("DELETE", "http://127.0.0.1:8000/pty/pty-1234", None))
        self.assertEqual(seen[42], ("GET", "http://127.0.0.1:8000/sessions/demo/todo", None))
        self.assertEqual(seen[43][0], "POST")
        self.assertIn("/runs", seen[43][1])
        self.assertIn('"prompt": "hi"', seen[43][2] or "")
        self.assertIn("/sessions/demo/retry", seen[44][1])
        self.assertIn("/sessions/demo/answer", seen[45][1])

    def test_client_raises_service_error_on_transport_failure(self) -> None:
        client = LocalServiceClient("http://127.0.0.1:8000")
        with patch("app.domain.service.client.urllib.request.urlopen", side_effect=OSError("boom")):
            with self.assertRaises(ServiceClientError):
                client.health()

    def test_websocket_client_builds_ws_url_and_frames(self) -> None:
        if getattr(__import__("app.domain.service.client", fromlist=["websocket"]), "websocket", None) is None:
            self.skipTest("websocket-client is not installed in the current environment")
        fake = _FakeWebSocket()
        with patch("app.domain.service.client.websocket.create_connection", return_value=fake) as create_connection:
            client = LocalServiceClient("http://127.0.0.1:8000")
            session = client.connect_pty_websocket("pty-1234", 7)
            session.send_frame({"type": "ping"})
            reply = session.recv_frame()
            session.close()

        create_connection.assert_called_once()
        self.assertIn("ws://127.0.0.1:8000/pty/pty-1234/connect?cursor=7", create_connection.call_args.args[0])
        self.assertIn('"type": "ping"', fake.sent[0])
        self.assertEqual(reply["type"], "pty.ack")

    def test_event_stream_session_parses_sse_frames(self) -> None:
        client = LocalServiceClient("http://127.0.0.1:8000")
        fake_response = _FakeEventResponse(
            [
                "id: 12\n",
                "event: tui.command\n",
                'data: {"type":"tui.command","properties":{"command":"refresh","payload":{"source":"test"}}}\n',
                "\n",
            ]
        )
        with patch("app.domain.service.client.urllib.request.urlopen", return_value=fake_response):
            session = client.open_event_stream(11)
            event = session.recv_event()
            session.close()

        self.assertEqual(event["id"], 12)
        self.assertEqual(event["event"], "tui.command")
        self.assertEqual(event["data"]["properties"]["command"], "refresh")

    def test_service_manager_starts_process_when_service_is_missing(self) -> None:
        health_calls = {"count": 0}

        def fake_health():
            health_calls["count"] += 1
            if health_calls["count"] == 1:
                raise ServiceClientError("down")
            return {"status": "ok"}

        with patch("app.domain.service.manager.LocalServiceClient.health", side_effect=fake_health), patch(
            "app.domain.service.manager.subprocess.Popen"
        ) as popen:
            started = LocalServiceManager("http://127.0.0.1:8123").ensure_running(auto_start=True, timeout_seconds=0.5)

        self.assertTrue(started)
        self.assertTrue(popen.called)


if __name__ == "__main__":
    unittest.main()

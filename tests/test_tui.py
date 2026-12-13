from __future__ import annotations

import unittest

from app.domain.tui import _PtyLiveState, _TUIControllerState, _apply_runtime_event, render_dashboard


class TUITests(unittest.TestCase):
    def test_render_dashboard_includes_sessions_and_messages(self) -> None:
        output = render_dashboard(
            "demo",
            {
                "session": {
                    "info": {"mode": "build", "awaiting_input": True, "pending_question": "Pick a file?"},
                    "messages": [
                        {"role": "user", "parts": [{"type": "text", "text": "inspect repo"}]},
                        {"role": "assistant", "parts": [{"type": "text", "text": "Need more detail."}]},
                    ],
                }
            },
            {"sessions": [{"id": "demo", "mode": "build", "awaiting_input": True}]},
            pty_payload={"sessions": [{"id": "pty-1", "status": "running", "title": "Terminal 0001"}]},
            active_pty="pty-1",
            active_pty_output="line one\nline two",
            active_pty_transport="websocket",
            show_sessions=True,
            notice="synced",
            last_event="session.status",
        )

        self.assertIn("Coding Agent TUI", output)
        self.assertIn("pending question: Pick a file?", output)
        self.assertIn("[assistant] Need more detail.", output)
        self.assertIn("demo  build waiting", output)
        self.assertIn("pty-1  running  Terminal 0001", output)
        self.assertIn("Active PTY Output", output)
        self.assertIn("transport=websocket", output)
        self.assertIn("line two", output)
        self.assertIn("Notice: synced", output)
        self.assertIn("Last event: session.status", output)

    def test_live_state_applies_websocket_frames(self) -> None:
        state = _PtyLiveState()
        state._apply_frame({"type": "pty.output", "payload": {"output": "hello", "cursor": 5}})
        state._apply_frame({"type": "pty.snapshot", "payload": {"output": " world", "cursor": 11}})
        output, cursor, transport, error = state.read_output()

        self.assertEqual(output, "hello world")
        self.assertEqual(cursor, 11)
        self.assertEqual(transport, "snapshot")
        self.assertIsNone(error)

    def test_runtime_event_applies_tui_control_command(self) -> None:
        controller = _TUIControllerState("default")
        changed = _apply_runtime_event(
            controller,
            {
                "event": "tui.command",
                "data": {
                    "type": "tui.command",
                    "properties": {
                        "command": "open_session",
                        "payload": {"session_id": "demo"},
                    },
                },
            },
        )

        self.assertTrue(changed)
        self.assertEqual(controller.active_session, "demo")
        self.assertFalse(controller.show_sessions)


if __name__ == "__main__":
    unittest.main()

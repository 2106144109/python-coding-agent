from __future__ import annotations

import time
import unittest

from app.domain.pty import PtyManager


class PtyRuntimeTests(unittest.TestCase):
    def test_create_write_read_remove_cycle(self) -> None:
        manager = PtyManager()
        info = manager.create(command="python -i", title="Python REPL")
        self.assertEqual(info.status, "running")
        self.assertEqual(info.transport_status, "idle")

        manager.write(info.id, "print('hello from pty')", append_newline=True)
        deadline = time.time() + 5
        output = ""
        cursor = 0
        while time.time() < deadline:
            result = manager.snapshot(info.id, cursor)
            output += result.output
            cursor = result.cursor
            if "hello from pty" in output:
                break
            time.sleep(0.1)

        self.assertIn("hello from pty", output)
        self.assertTrue(manager.remove(info.id))

    def test_resize_interrupt_and_attach_stream(self) -> None:
        manager = PtyManager()
        info = manager.create(command="python -i", title="Python REPL", cols=100, rows=30)

        resized = manager.resize(info.id, 120, 40)
        self.assertEqual(resized.cols, 120)
        self.assertEqual(resized.rows, 40)
        renamed = manager.update(info.id, title="Renamed PTY")
        self.assertEqual(renamed.title, "Renamed PTY")

        manager.write(info.id, "print('attach test')", append_newline=True)
        stream = manager.connect(info.id, 0, heartbeat_seconds=0.2)
        deadline = time.time() + 5
        seen_output = ""
        while time.time() < deadline:
            event = next(stream)
            if event["type"] == "pty.output":
                seen_output += event["output"]
                if "attach test" in seen_output:
                    break
        self.assertIn("attach test", seen_output)
        attached = manager.get(info.id)
        self.assertIsNotNone(attached)
        self.assertEqual(attached.transport_status, "attached")
        self.assertEqual(attached.subscriber_count, 1)
        stream.close()
        time.sleep(0.05)
        detached = manager.get(info.id)
        self.assertIsNotNone(detached)
        self.assertEqual(detached.transport_status, "idle")
        self.assertEqual(detached.subscriber_count, 0)

        interrupted = manager.interrupt(info.id)
        self.assertIn(interrupted.status, {"running", "exited"})
        self.assertTrue(manager.remove(info.id))

    def test_multiple_subscribers_receive_live_output_and_cleanup(self) -> None:
        manager = PtyManager()
        info = manager.create(command="python -i", title="Python REPL")
        deadline = time.time() + 5
        cursor = 0
        while time.time() < deadline:
            snapshot = manager.snapshot(info.id, cursor)
            cursor = snapshot.cursor
            if snapshot.output.endswith(">>> "):
                break
            time.sleep(0.05)

        primary = manager.connect(info.id, cursor, heartbeat_seconds=0.2)
        secondary = manager.connect(info.id, cursor, heartbeat_seconds=0.2)

        manager.write(info.id, "print('fanout test')", append_newline=True)

        outputs = {"primary": "", "secondary": ""}
        deadline = time.time() + 5
        while time.time() < deadline and not all("fanout test" in value for value in outputs.values()):
            for label, stream in (("primary", primary), ("secondary", secondary)):
                event = next(stream)
                if event["type"] == "pty.output":
                    outputs[label] += event["output"]
            if all("fanout test" in value for value in outputs.values()):
                break

        self.assertTrue(all("fanout test" in value for value in outputs.values()))
        state = manager.get(info.id)
        self.assertIsNotNone(state)
        self.assertEqual(state.subscriber_count, 2)

        primary.close()
        secondary.close()
        time.sleep(0.05)
        state = manager.get(info.id)
        self.assertIsNotNone(state)
        self.assertEqual(state.subscriber_count, 0)
        self.assertEqual(state.transport_status, "idle")
        self.assertTrue(manager.remove(info.id))

    def test_connect_frame_protocol_controls_pty_runtime(self) -> None:
        manager = PtyManager()
        info = manager.create(command="python -i", title="Python REPL")

        ping = manager.handle_connect_frame(info.id, {"type": "ping"})
        self.assertIsNotNone(ping)
        self.assertEqual(ping.type, "pty.pong")

        write_ack = manager.handle_connect_frame(info.id, {"type": "input", "data": "print('ws frame')", "append_newline": True})
        self.assertIsNotNone(write_ack)
        self.assertEqual(write_ack.type, "pty.ack")
        self.assertEqual(write_ack.payload["action"], "input")

        resize_ack = manager.handle_connect_frame(info.id, {"type": "resize", "cols": 110, "rows": 35})
        self.assertIsNotNone(resize_ack)
        self.assertEqual(resize_ack.payload["action"], "resize")

        snapshot = manager.handle_connect_frame(info.id, {"type": "snapshot", "cursor": 0})
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot.type, "pty.snapshot")

        close = manager.handle_connect_frame(info.id, {"type": "close"})
        self.assertIsNotNone(close)
        self.assertEqual(close.type, "pty.close")
        self.assertTrue(manager.remove(info.id))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from app.message_v2 import TextPart, UserMessage
from app.domain.session import SessionStore


class SessionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-session-tests-"))
        self.store = SessionStore(self.tempdir, workspace=self.tempdir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_save_and_load_structured_record(self) -> None:
        record = self.store.load_record("demo")
        record.info.agent_name = "build"
        record.messages = [UserMessage(agent_name="build", model_name="demo", parts=[TextPart(text="hello")])]

        self.store.save_record("demo", record)
        loaded = self.store.load_record("demo")

        self.assertEqual(loaded.info.id, "demo")
        self.assertEqual(loaded.info.agent_name, "build")
        self.assertEqual(loaded.messages[0].parts[0].text, "hello")

    def test_fork_retry_abort_and_message_pagination(self) -> None:
        record = self.store.load_record("demo")
        record.messages = [
            UserMessage(agent_name="build", model_name="demo", parts=[TextPart(text="first")]),
            UserMessage(agent_name="build", model_name="demo", parts=[TextPart(text="second")]),
        ]
        self.store.save_record("demo", record)

        forked = self.store.fork_session("demo", "demo-fork")
        self.assertEqual(forked.info.parent_session_id, "demo")
        self.assertEqual(len(forked.messages), 2)

        page = self.store.list_message_page("demo", limit=1)
        self.assertEqual(len(page.messages), 1)
        self.assertTrue(page.has_more_before)

        retry_prompt = self.store.prepare_retry("demo")
        self.assertEqual(retry_prompt, "second")
        trimmed = self.store.load_record("demo")
        self.assertEqual(len(trimmed.messages), 1)

        info = self.store.request_abort("demo")
        self.assertTrue(info.abort_requested)
        self.assertTrue(self.store.consume_abort("demo"))
        self.assertFalse(self.store.consume_abort("demo"))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from app.message_v2 import AssistantMessage, StepFinishPart, TextPart, ToolPart, ToolStateCompleted, UserMessage
from app.domain.session import SessionStore
from app.session_compaction import SessionCompactionService
from app.session_summary import SessionSummaryService


class SessionServicesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-service-tests-"))
        self.store = SessionStore(self.tempdir, workspace=self.tempdir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_summary_counts_tools_and_paths(self) -> None:
        user = UserMessage(agent_name="build", model_name="demo", parts=[TextPart(text="change config")])
        assistant = AssistantMessage(
            parent_id=user.id,
            agent_name="build",
            model_name="demo",
            cost=0.0012,
            latency_ms=321,
            tokens={
                "input_tokens": 120,
                "output_tokens": 30,
                "total_tokens": 150,
                "model_name": "gpt-4.1-mini",
                "provider_family": "openai",
            },
            parts=[
                ToolPart(
                    call_id="call_1",
                    tool="write_file",
                    state=ToolStateCompleted(
                        input={"path": "config.txt"},
                        output="ok",
                        title="write_file",
                        metadata={"path": "config.txt"},
                    ),
                    metadata={"path": "config.txt"},
                ),
                StepFinishPart(
                    reason="tool",
                    tokens={"input_tokens": 120, "output_tokens": 30, "total_tokens": 150},
                    cost=0.0012,
                    latency_ms=321,
                ),
            ],
        )
        record = self.store.load_record("demo")
        record.messages = [user, assistant]
        self.store.save_record("demo", record)

        summary = SessionSummaryService(self.store).summarize("demo")

        self.assertEqual(summary.tool_calls, 1)
        self.assertEqual(summary.files, 1)
        self.assertGreaterEqual(summary.additions, 1)
        usage = self.store.load_record("demo").info.usage
        self.assertIsNotNone(usage)
        self.assertEqual(usage.calls, 1)
        self.assertEqual(usage.total_tokens, 150)
        self.assertEqual(usage.latency_ms, 321)
        self.assertAlmostEqual(usage.estimated_cost_usd, 0.0012)

    def test_compaction_replaces_older_messages_with_compaction_message(self) -> None:
        record = self.store.load_record("demo")
        record.messages = [
            UserMessage(agent_name="build", model_name="demo", parts=[TextPart(text=f"user {i}")])
            for i in range(10)
        ]
        self.store.save_record("demo", record)

        result = SessionCompactionService(self.store).compact("demo", auto=True, overflow=True, keep_recent=4)
        compacted = self.store.load_record("demo")

        self.assertEqual(result, "continue")
        self.assertLess(len(compacted.messages), 10)
        self.assertEqual(compacted.messages[0].role, "user")
        self.assertEqual(compacted.messages[0].parts[0].type, "compaction")


if __name__ == "__main__":
    unittest.main()

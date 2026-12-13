from __future__ import annotations

import json
import unittest

from app.message_v2 import (
    AssistantMessage,
    TextPart,
    ToolPart,
    ToolStateCompleted,
    UserMessage,
    message_to_chat_records,
)


class MessageV2Tests(unittest.TestCase):
    def test_message_to_chat_records_keeps_tool_exchange(self) -> None:
        user = UserMessage(agent_name="build", model_name="demo", parts=[TextPart(text="inspect config")])
        assistant = AssistantMessage(
            parent_id=user.id,
            agent_name="build",
            model_name="demo",
            parts=[
                TextPart(text="Reading the file."),
                ToolPart(
                    call_id="call_1",
                    tool="read_file",
                    state=ToolStateCompleted(
                        input={"path": "README.md"},
                        output="path: README.md\nhello",
                        title="read_file",
                        metadata={"path": "README.md"},
                    ),
                    metadata={"path": "README.md"},
                ),
            ],
        )

        records = message_to_chat_records([user, assistant])

        self.assertEqual(records[0], {"role": "user", "content": "inspect config"})
        self.assertEqual(records[1]["role"], "assistant")
        self.assertEqual(records[1]["tool_calls"][0]["function"]["name"], "read_file")
        self.assertEqual(records[2]["role"], "tool")
        payload = json.loads(records[2]["content"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["metadata"]["path"], "README.md")


if __name__ == "__main__":
    unittest.main()

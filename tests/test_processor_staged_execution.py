from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from app.config import AgentConfig, EvidenceState
from app.domain.runtime.events import get_runtime_event_broker
from app.domain.runtime.processor import SessionProcessor
from app.domain.session import SessionStore
from app.domain.tool import ToolRegistry
from app.agents import get_agent_profile


class SequenceLLMClient:
    def __init__(self, config: AgentConfig, replies: list[dict[str, object]]) -> None:
        self.config = config
        self.replies = list(replies)

    def complete(
        self,
        system_parts,
        messages,
        tools,
        agent_profile,
        stream=False,
        on_text_delta=None,
        tool_choice="auto",
    ):
        if not self.replies:
            raise AssertionError("No more fake LLM replies configured")
        reply = dict(self.replies.pop(0))
        reply.setdefault(
            "usage",
            {
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
                "latency_ms": 1,
                "estimated_cost_usd": 0.0,
                "model_name": agent_profile.model_name or self.config.model_name,
                "provider_family": "openai",
            },
        )
        return reply


class ProcessorStagedExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-processor-stage-tests-"))
        (self.tempdir / "demo.txt").write_text("hello old\n", encoding="utf-8")
        self.config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=self.tempdir, MAX_TURNS=6)
        self.sessions = SessionStore(self.config.resolved_session_dir, workspace=self.tempdir)
        self.tools = ToolRegistry(self.config, confirm_policy="never", session_mode="build")
        self.profile = get_agent_profile(self.config, "build")

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _processor(self, replies: list[dict[str, object]]) -> SessionProcessor:
        llm = SequenceLLMClient(self.config, replies)
        return SessionProcessor(self.config, llm, self.tools, self.sessions, self.profile)

    def test_blocked_write_does_not_terminate_run(self) -> None:
        replies = [
            {
                "mode": "tool",
                "tool_call_id": "call_write",
                "tool_name": "write_file",
                "tool_arguments": {"path": "demo.txt", "content": "updated\n"},
                "message": "Trying to write too early.",
            },
            {
                "mode": "tool",
                "tool_call_id": "call_evidence",
                "tool_name": "update_evidence",
                "tool_arguments": {
                    "phase": "propose_patch",
                    "candidate_files": ["demo.txt"],
                    "candidate_symbols": ["demo.txt"],
                    "root_cause": "The greeting string is outdated.",
                    "confidence": 0.9,
                    "verification_plan": ["Read demo.txt"],
                    "patch_plan": "Replace old with new.",
                },
                "message": "Collecting missing evidence.",
            },
            {"mode": "final", "message": "Ready to preview a patch next."},
        ]
        processor = self._processor(replies)

        result = processor.run(
            request="Update demo.txt safely.",
            session_id="blocked-write",
            previous_mode="build",
            active_mode="build",
            stream=False,
        )

        self.assertEqual(result, "Ready to preview a patch next.")
        record = self.sessions.load_record("blocked-write")
        tool_names = [
            part.tool
            for message in record.messages
            if hasattr(message, "parts")
            for part in getattr(message, "parts", [])
            if getattr(part, "type", "") == "tool"
        ]
        self.assertIn("write_file", tool_names)
        self.assertIn("update_evidence", tool_names)

    def test_blocked_preview_becomes_recoverable_feedback_and_loop_continues(self) -> None:
        replies = [
            {
                "mode": "tool",
                "tool_call_id": "call_preview",
                "tool_name": "preview_patch",
                "tool_arguments": {"path": "demo.txt", "old_text": "old", "new_text": "new"},
                "message": "Trying to preview too early.",
            },
            {
                "mode": "tool",
                "tool_call_id": "call_evidence",
                "tool_name": "update_evidence",
                "tool_arguments": {
                    "phase": "propose_patch",
                    "candidate_files": ["demo.txt"],
                    "candidate_symbols": ["demo.txt"],
                    "root_cause": "The greeting string is outdated.",
                    "confidence": 0.9,
                    "verification_plan": ["Read demo.txt"],
                    "patch_plan": "Replace old with new.",
                },
                "message": "Refining the patch plan.",
            },
            {"mode": "final", "message": "Patch planning is ready."},
        ]
        processor = self._processor(replies)

        result = processor.run(
            request="Prepare a patch safely.",
            session_id="blocked-preview",
            previous_mode="build",
            active_mode="build",
            stream=False,
        )

        self.assertEqual(result, "Patch planning is ready.")
        record = self.sessions.load_record("blocked-preview")
        blocked_messages = [
            part.state.error
            for message in record.messages
            if hasattr(message, "parts")
            for part in getattr(message, "parts", [])
            if getattr(part, "type", "") == "tool" and getattr(part, "tool", "") == "preview_patch" and hasattr(part.state, "error")
        ]
        self.assertTrue(any("recoverable_blocked" in text for text in blocked_messages))

    def test_final_answer_is_blocked_until_validation_finishes(self) -> None:
        record = self.sessions.load_record("needs-validation")
        record.info.evidence = EvidenceState(
            phase="validate",
            candidate_files=["demo.txt"],
            candidate_symbols=["demo.txt"],
            root_cause="The greeting string was patched.",
            confidence=0.9,
            verification_plan=["Read demo.txt", "Confirm new greeting"],
            patch_plan="Replace old with new.",
            modifications_applied=True,
            validation_complete=False,
        )
        self.sessions.save_record("needs-validation", record)
        replies = [
            {"mode": "final", "message": "All done."},
            {
                "mode": "tool",
                "tool_call_id": "call_validate",
                "tool_name": "update_evidence",
                "tool_arguments": {
                    "phase": "done",
                    "validation_summary": "Read demo.txt and confirmed the greeting was updated to new.",
                },
                "message": "Recording validation.",
            },
            {"mode": "final", "message": "Validation is complete and the run is done."},
        ]
        processor = self._processor(replies)

        result = processor.run(
            request="Finish the change.",
            session_id="needs-validation",
            previous_mode="build",
            active_mode="build",
            stream=False,
        )

        self.assertEqual(result, "Validation is complete and the run is done.")
        updated = self.sessions.load_record("needs-validation").info.evidence
        self.assertEqual(updated.phase, "done")
        self.assertTrue(updated.validation_complete)
        self.assertIn("confirmed the greeting", updated.validation_summary or "")

    def test_question_tool_pauses_run_and_marks_session_waiting(self) -> None:
        broker = get_runtime_event_broker()
        replies = [
            {
                "mode": "tool",
                "tool_call_id": "call_question",
                "tool_name": "question",
                "tool_arguments": {"question": "Which file should I edit?", "context": "I found two candidates."},
                "message": "Need clarification.",
            }
        ]
        processor = self._processor(replies)

        result = processor.run(
            request="Continue carefully.",
            session_id="awaiting-input",
            previous_mode="build",
            active_mode="build",
            stream=False,
        )

        self.assertIn("awaiting_user_input", result)
        record = self.sessions.load_record("awaiting-input")
        self.assertTrue(record.info.awaiting_input)
        self.assertEqual(record.info.pending_question, "Which file should I edit?")
        self.assertEqual(broker.list_session_status()["awaiting-input"].type, "awaiting_input")
        self.assertTrue(any(event.type == "session.question.asked" for event in broker.recent_events()))

    def test_abort_request_stops_processor_at_next_step_boundary(self) -> None:
        record = self.sessions.load_record("abort-demo")
        record.info.abort_requested = True
        self.sessions.save_record("abort-demo", record)
        replies = [
            {"mode": "final", "message": "This should not be returned."},
        ]
        processor = self._processor(replies)

        result = processor.run(
            request="Stop this run.",
            session_id="abort-demo",
            previous_mode="build",
            active_mode="build",
            stream=False,
        )

        self.assertEqual(result, "Run aborted.")
        updated = self.sessions.load_record("abort-demo")
        self.assertFalse(updated.info.abort_requested)


if __name__ == "__main__":
    unittest.main()

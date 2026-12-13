from __future__ import annotations

import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.agents import get_agent_profile
from app.config import AgentConfig, ToolResult
from app.domain.provider import LLMClient
from app.domain.runtime.hooks import (
    DoomLoopDetector,
    RuntimeHook,
    StepContext,
    ToolCallRequest,
)
from app.domain.runtime.processor import SessionProcessor
from app.domain.runtime.scheduler import execute_waves, partition_waves
from app.domain.session import SessionStore
from app.domain.tool import ToolRegistry
from app.message_v2 import AssistantMessage, ToolPart, message_to_chat_records


class SequenceLLMClient:
    def __init__(self, replies: list[dict[str, object]]) -> None:
        self.replies = list(replies)
        self.seen_messages: list[list[dict[str, object]]] = []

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
        self.seen_messages.append(list(messages))
        if not self.replies:
            raise AssertionError("No more fake LLM replies configured")
        reply = dict(self.replies.pop(0))
        reply.setdefault(
            "usage",
            {
                "input_tokens": 10,
                "output_tokens": 5,
                "total_tokens": 15,
                "latency_ms": 2,
                "estimated_cost_usd": 0.0,
                "model_name": agent_profile.model_name or "test-model",
                "provider_family": "openai",
            },
        )
        return reply


class RecordingHook(RuntimeHook):
    def __init__(self, block_tool_name: str | None = None) -> None:
        self.events: list[str] = []
        self.block_tool_name = block_tool_name

    def before_run(self, session_id: str, request: str) -> None:
        self.events.append(f"before_run:{session_id}")

    def before_step(self, ctx: StepContext) -> None:
        self.events.append(f"before_step:{ctx.step}")

    def before_llm(self, ctx: StepContext, prompt, messages, tools) -> None:
        self.events.append(f"before_llm:{ctx.step}")

    def after_llm(self, ctx: StepContext, reply) -> None:
        self.events.append(f"after_llm:{ctx.step}")

    def before_tool(self, ctx: StepContext, call: ToolCallRequest) -> ToolResult | None:
        self.events.append(f"before_tool:{call.tool_name}")
        if self.block_tool_name and call.tool_name == self.block_tool_name:
            return ToolResult(tool=call.tool_name, ok=False, content=f"denied by hook: {call.tool_name}")
        return None

    def after_tool(self, ctx: StepContext, call: ToolCallRequest, result: ToolResult) -> None:
        self.events.append(f"after_tool:{call.tool_name}:{result.ok}")

    def after_run(self, session_id: str, final_output: str, status: str) -> None:
        self.events.append(f"after_run:{status}")


class WaveSchedulerTests(unittest.TestCase):
    def test_partition_waves_groups_consecutive_reads_and_barriers_writes(self) -> None:
        safe_tools = {"read_file", "grep", "ls"}
        calls = [
            ToolCallRequest(call_id="c1", tool_name="read_file", arguments={"path": "a.py"}),
            ToolCallRequest(call_id="c2", tool_name="grep", arguments={"pattern": "foo"}),
            ToolCallRequest(call_id="c3", tool_name="edit", arguments={"path": "a.py"}),
            ToolCallRequest(call_id="c4", tool_name="read_file", arguments={"path": "b.py"}),
            ToolCallRequest(call_id="c5", tool_name="ls", arguments={"path": "."}),
        ]

        waves = partition_waves(calls, lambda name: name in safe_tools)

        self.assertEqual(len(waves), 3)
        self.assertTrue(waves[0].parallel)
        self.assertEqual([c.call_id for c in waves[0].calls], ["c1", "c2"])
        self.assertFalse(waves[1].parallel)
        self.assertEqual([c.call_id for c in waves[1].calls], ["c3"])
        self.assertTrue(waves[2].parallel)
        self.assertEqual([c.call_id for c in waves[2].calls], ["c4", "c5"])

    def test_execute_waves_runs_parallel_wave_concurrently_and_preserves_order(self) -> None:
        calls = [
            ToolCallRequest(call_id="c1", tool_name="read_file", arguments={"path": "a.py"}),
            ToolCallRequest(call_id="c2", tool_name="read_file", arguments={"path": "b.py"}),
        ]
        waves = partition_waves(calls, lambda _: True)
        barrier = threading.Barrier(2, timeout=2.0)

        def _exec(call: ToolCallRequest) -> ToolResult:
            barrier.wait()  # Would time out if execution were serial
            if call.call_id == "c1":
                time.sleep(0.05)
            return ToolResult(tool=call.tool_name, ok=True, content=f"done:{call.call_id}")

        results = execute_waves(waves, _exec, max_workers=2)
        self.assertEqual([c.call_id for c, _ in results], ["c1", "c2"])
        self.assertEqual([r.content for _, r in results], ["done:c1", "done:c2"])

    def test_execute_waves_short_circuit_fills_remaining_tool_call_ids(self) -> None:
        calls = [
            ToolCallRequest(call_id="c1", tool_name="read_file", arguments={}),
            ToolCallRequest(call_id="c2", tool_name="question", arguments={}),
            ToolCallRequest(call_id="c3", tool_name="read_file", arguments={}),
        ]
        waves = partition_waves(calls, lambda name: name == "read_file")
        executed_ids: list[str] = []

        def _exec(call: ToolCallRequest) -> ToolResult:
            executed_ids.append(call.call_id)
            return ToolResult(tool=call.tool_name, ok=True, content=f"ok:{call.call_id}")

        def _short_circuit(call: ToolCallRequest, result: ToolResult) -> str | None:
            if call.tool_name == "question":
                return "Skipped after pause"
            return None

        results = execute_waves(waves, _exec, should_short_circuit=_short_circuit)
        self.assertEqual(executed_ids, ["c1", "c2"])
        self.assertEqual([c.call_id for c, _ in results], ["c1", "c2", "c3"])
        self.assertFalse(results[2][1].ok)
        self.assertTrue(results[2][1].metadata.get("skipped"))
        self.assertEqual(results[2][1].content, "Skipped after pause")


class DoomLoopDetectorTests(unittest.TestCase):
    def test_detects_exact_repeat(self) -> None:
        detector = DoomLoopDetector(exact_threshold=3)
        history = [
            ("read_file", {"path": "a.py"}, True),
            ("read_file", {"path": "a.py"}, True),
        ]
        match = detector.check(history, "read_file", {"path": "a.py"})
        self.assertIsNotNone(match)
        self.assertEqual(match.kind, "exact_repeat")
        self.assertEqual(match.count, 3)

    def test_detects_ab_ab_oscillation(self) -> None:
        detector = DoomLoopDetector(exact_threshold=3)
        history = [
            ("edit", {"path": "a.py", "old": "x", "new": "y"}, True),
            ("bash", {"command": "pytest"}, False),
            ("edit", {"path": "a.py", "old": "x", "new": "y"}, True),
        ]
        match = detector.check(history, "bash", {"command": "pytest"})
        self.assertIsNotNone(match)
        self.assertEqual(match.kind, "oscillation")

    def test_detects_consecutive_error_streak_even_with_varied_args(self) -> None:
        detector = DoomLoopDetector(exact_threshold=3, error_streak_threshold=3)
        history = [
            ("apply_patch", {"patch_id": "p1"}, False),
            ("apply_patch", {"patch_id": "p2"}, False),
            ("apply_patch", {"patch_id": "p3"}, False),
        ]
        match = detector.check(history, "apply_patch", {"patch_id": "p4"})
        self.assertIsNotNone(match)
        self.assertEqual(match.kind, "error_streak")

    def test_does_not_trigger_on_normal_varied_calls(self) -> None:
        detector = DoomLoopDetector(exact_threshold=3)
        history = [
            ("read_file", {"path": "a.py"}, True),
            ("grep", {"pattern": "foo"}, True),
            ("read_file", {"path": "b.py"}, True),
        ]
        self.assertIsNone(detector.check(history, "read_file", {"path": "c.py"}))


class ProcessorParallelAndHooksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-loop-upgrade-tests-"))
        (self.tempdir / "a.py").write_text("VALUE_A = 1\n", encoding="utf-8")
        (self.tempdir / "b.py").write_text("VALUE_B = 2\n", encoding="utf-8")
        self.config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=self.tempdir, MAX_TURNS=6)
        self.sessions = SessionStore(self.config.resolved_session_dir, workspace=self.tempdir)
        self.tools = ToolRegistry(self.config, confirm_policy="never", session_mode="build")
        self.profile = get_agent_profile(self.config, "build")

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_parallel_read_files_merge_observed_files_and_preserve_protocol_invariant(self) -> None:
        llm = SequenceLLMClient(
            [
                {
                    "mode": "tool",
                    "message": "Reading both files in parallel.",
                    "tool_calls": [
                        {"tool_call_id": "call_a", "tool_name": "read_file", "tool_arguments": {"path": "a.py"}},
                        {"tool_call_id": "call_b", "tool_name": "read_file", "tool_arguments": {"path": "b.py"}},
                    ],
                },
                {"mode": "final", "message": "Read both a.py and b.py."},
            ]
        )
        hook = RecordingHook()
        processor = SessionProcessor(self.config, llm, self.tools, self.sessions, self.profile, hooks=[hook])

        result = processor.run(
            request="Inspect a.py and b.py",
            session_id="parallel-reads",
            previous_mode="build",
            active_mode="build",
            stream=False,
        )

        self.assertEqual(result, "Read both a.py and b.py.")
        record = self.sessions.load_record("parallel-reads")
        # Both files must be recorded in observed_files without lost updates
        observed_names = {Path(p).name for p in record.info.evidence.observed_files}
        self.assertEqual(observed_names, {"a.py", "b.py"})

        # Second LLM turn must see 1 assistant message with 2 tool_calls and 2 matching tool messages
        second_turn_messages = llm.seen_messages[1]
        assistant_tool_msg = [m for m in second_turn_messages if m.get("role") == "assistant" and m.get("tool_calls")][0]
        tool_msgs = [m for m in second_turn_messages if m.get("role") == "tool"]
        self.assertEqual([c["id"] for c in assistant_tool_msg["tool_calls"]], ["call_a", "call_b"])
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["call_a", "call_b"])

        # Hooks fired in lifecycle order
        self.assertEqual(hook.events[0], "before_run:parallel-reads")
        self.assertEqual(hook.events[-1], "after_run:completed")
        self.assertIn("before_step:0", hook.events)
        self.assertIn("after_llm:0", hook.events)

    def test_before_tool_hook_can_block_tool_and_short_circuit_remaining_calls(self) -> None:
        llm = SequenceLLMClient(
            [
                {
                    "mode": "tool",
                    "message": "Trying shell then reading.",
                    "tool_calls": [
                        {"tool_call_id": "call_sh", "tool_name": "run_shell", "tool_arguments": {"command": "echo hi"}},
                        {"tool_call_id": "call_read", "tool_name": "read_file", "tool_arguments": {"path": "a.py"}},
                    ],
                }
            ]
        )
        hook = RecordingHook(block_tool_name="run_shell")
        processor = SessionProcessor(self.config, llm, self.tools, self.sessions, self.profile, hooks=[hook])

        result = processor.run(
            request="Run shell then read",
            session_id="hook-block",
            previous_mode="build",
            active_mode="build",
            stream=False,
        )

        self.assertIn("denied by hook: run_shell", result)
        record = self.sessions.load_record("hook-block")
        chat_records = message_to_chat_records(record.messages)
        tool_msgs = [m for m in chat_records if m.get("role") == "tool"]
        # Even though call_read was skipped after call_sh was denied, both tool_call_ids are present
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["call_sh", "call_read"])
        self.assertIn("Skipped", tool_msgs[1]["content"])


class ProviderMultiToolCallTests(unittest.TestCase):
    def test_complete_once_preserves_all_tool_calls(self) -> None:
        config = AgentConfig(OPENAI_API_KEY="test-key", MODEL_NAME="gpt-4.1-mini")
        client = LLMClient(config)
        profile = get_agent_profile(config, "build")
        fake_response = SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="Reading files",
                        tool_calls=[
                            SimpleNamespace(id="c1", function=SimpleNamespace(name="read_file", arguments='{"path": "a.py"}')),
                            SimpleNamespace(id="c2", function=SimpleNamespace(name="read_file", arguments='{"path": "b.py"}')),
                        ],
                    )
                )
            ],
        )
        client.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: fake_response))
        )

        reply = client.complete(["sys"], [{"role": "user", "content": "hi"}], [], profile, stream=False)

        self.assertEqual(reply["mode"], "tool")
        self.assertEqual(reply["tool_name"], "read_file")  # backward-compatible top-level field
        self.assertEqual(len(reply["tool_calls"]), 2)
        self.assertEqual([c["tool_call_id"] for c in reply["tool_calls"]], ["c1", "c2"])
        self.assertEqual(reply["tool_calls"][1]["tool_arguments"], {"path": "b.py"})

    def test_complete_streaming_preserves_all_tool_calls_in_index_order(self) -> None:
        config = AgentConfig(OPENAI_API_KEY="test-key", MODEL_NAME="gpt-4.1-mini")
        client = LLMClient(config)
        profile = get_agent_profile(config, "build")
        chunks = [
            SimpleNamespace(
                usage=None,
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            tool_calls=[
                                SimpleNamespace(index=0, id="c1", function=SimpleNamespace(name="read_file", arguments='{"path":')),
                                SimpleNamespace(index=1, id="c2", function=SimpleNamespace(name="grep", arguments='{"pattern": "x"}')),
                            ],
                        )
                    )
                ],
            ),
            SimpleNamespace(
                usage=None,
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            tool_calls=[
                                SimpleNamespace(index=0, id=None, function=SimpleNamespace(name=None, arguments='"a.py"}')),
                            ],
                        )
                    )
                ],
            ),
        ]
        client.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: iter(chunks)))
        )

        reply = client.complete(["sys"], [{"role": "user", "content": "hi"}], [], profile, stream=True)

        self.assertEqual(reply["mode"], "tool")
        self.assertEqual(len(reply["tool_calls"]), 2)
        self.assertEqual(reply["tool_calls"][0], {"tool_call_id": "c1", "tool_name": "read_file", "tool_arguments": {"path": "a.py"}})
        self.assertEqual(reply["tool_calls"][1], {"tool_call_id": "c2", "tool_name": "grep", "tool_arguments": {"pattern": "x"}})


if __name__ == "__main__":
    unittest.main()

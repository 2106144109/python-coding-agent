from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from app.agents import AgentProfile
from app.config import AgentConfig, PromptContext, ToolResult
from app.domain.provider import LLMClient
from app.domain.runtime.budget import TokenBudget
from app.domain.runtime.events import get_runtime_event_broker
from app.domain.runtime.hooks import (
    DoomLoopDetector,
    HookRunner,
    RuntimeHook,
    StepContext,
    ToolCallRequest,
)
from app.domain.runtime.scheduler import execute_waves, partition_waves
from app.domain.session import SessionRecord, SessionStore
from app.domain.tool import ToolRegistry
from app.message_v2 import (
    AssistantMessage,
    StepFinishPart,
    StepStartPart,
    TextPart,
    ToolPart,
    ToolStateCompleted,
    ToolStateError,
    UserMessage,
    message_to_chat_records,
    utc_now_iso,
)
from app.prompt_builder import build_system_prompt
from app.session_compaction import SessionCompactionService
from app.session_summary import SessionSummaryService


@dataclass
class ProcessorState:
    session_id: str
    previous_mode: Literal["build", "plan"] | None
    active_mode: Literal["build", "plan"]
    mode_switched: bool
    blocked_reason: str | None = None
    tool_repeat_warning: str | None = None
    compactions: int = 0
    post_edit_validated: bool = True
    post_edit_validation_nudges: int = 0
    consecutive_doom_blocks: int = 0
    cooldown_tools: set[str] = field(default_factory=set)


class SessionProcessor:
    def __init__(
        self,
        config: AgentConfig,
        llm: LLMClient,
        tools: ToolRegistry,
        sessions: SessionStore,
        agent_profile: AgentProfile,
        *,
        hooks: list[RuntimeHook] | None = None,
        max_parallel_tools: int = 4,
        token_budget: TokenBudget | None = None,
    ) -> None:
        self.config = config
        self.llm = llm
        self.tools = tools
        self.sessions = sessions
        self.agent_profile = agent_profile
        self.compaction = SessionCompactionService(sessions)
        self.summary = SessionSummaryService(sessions)
        self.events = get_runtime_event_broker()
        self.hooks = HookRunner(hooks)
        self.doom_loop = DoomLoopDetector(exact_threshold=config.doom_loop_threshold)
        self.max_parallel_tools = max(1, max_parallel_tools)
        self.token_budget = token_budget if token_budget is not None else (
            TokenBudget(config.max_total_tokens) if config.max_total_tokens > 0 else None
        )
        self._evidence_lock = threading.Lock()
        self._history_lock = threading.Lock()

    def run(
        self,
        request: str,
        session_id: str,
        previous_mode: Literal["build", "plan"] | None,
        active_mode: Literal["build", "plan"],
        stream: bool,
        on_text_delta: Callable[[str], None] | None = None,
    ) -> str:
        self.events.set_session_status(session_id, "busy", detail=f"agent={self.agent_profile.name}")
        self.events.publish("session.run.started", session_id=session_id, mode=active_mode, agent=self.agent_profile.name)
        self.hooks.before_run(session_id, request)
        try:
            record = self.sessions.load_record(session_id)
            state = ProcessorState(
                session_id=session_id,
                previous_mode=previous_mode,
                active_mode=active_mode,
                mode_switched=previous_mode != active_mode,
            )
            record.info.mode = active_mode
            record.info.agent_name = self.agent_profile.name
            record.info.awaiting_input = False
            record.info.pending_question = None
            self.sessions.save_record(session_id, record)

            user_message = UserMessage(
                agent_name=self.agent_profile.name,
                model_name=self.agent_profile.model_name or self.config.model_name,
                system=self.config.extra_system_prompt or None,
                parts=[TextPart(text=request)],
            )
            self.sessions.append_message(session_id, user_message)
            self.events.publish("session.message.user", session_id=session_id, text=request)

            max_steps = self.agent_profile.max_steps or self.config.max_turns
            for step in range(max_steps):
                step_ctx = StepContext(
                    session_id=session_id,
                    step=step,
                    max_steps=max_steps,
                    active_mode=active_mode,
                    agent_name=self.agent_profile.name,
                )
                self.hooks.before_step(step_ctx)

                if self._consume_abort(session_id):
                    return self._finish_run(session_id, "Run aborted.", status="aborted", publish_aborted=True)

                if self.token_budget is not None and self.token_budget.exhausted:
                    snap = self.token_budget.snapshot()
                    msg = (
                        f"Stopped after reaching cumulative token budget "
                        f"({snap['total_tokens']}/{snap['max_total_tokens']} tokens)."
                    )
                    self.events.publish("session.budget.exhausted", session_id=session_id, **snap)
                    return self._finish_run(session_id, msg, status="token_budget_exhausted")

                self.tools.tools_locked = step == max_steps - 1
                record = self.sessions.load_record(session_id)
                self.tools.set_evidence_state(
                    record.info.evidence,
                    persist_callback=lambda evidence, sid=session_id: self._persist_evidence(sid, evidence),
                )
                prompt = self._build_prompt(state, max_steps_reached=self.tools.tools_locked, evidence=record.info.evidence)
                chat_messages = message_to_chat_records(record.messages)
                active_tools = self.tools.describe()
                if self.config.enable_doom_loop and state.cooldown_tools and not self.tools.tools_locked:
                    filtered_tools = [
                        item
                        for item in active_tools
                        if isinstance(item.get("function"), dict)
                        and item["function"].get("name") not in state.cooldown_tools
                    ]
                    if filtered_tools:
                        active_tools = filtered_tools
                    state.cooldown_tools.clear()
                self.hooks.before_llm(step_ctx, prompt, chat_messages, active_tools)
                try:
                    reply = self.llm.complete(
                        prompt,
                        chat_messages,
                        active_tools,
                        self.agent_profile,
                        stream=stream,
                        on_text_delta=on_text_delta,
                        tool_choice="none" if not active_tools else "auto",
                    )
                except Exception as exc:
                    if (
                        self.config.enable_context_compaction
                        and self._is_context_overflow(exc)
                        and state.compactions < self.config.max_compactions_per_run
                    ):
                        self.compaction.compact(session_id, auto=True, overflow=True)
                        state.compactions += 1
                        state.tool_repeat_warning = "The conversation was compacted because the context became too large."
                        self.events.publish("session.compacted", session_id=session_id, reason="context_overflow", count=state.compactions)
                        continue
                    self.hooks.on_error(step_ctx, exc)
                    self.events.set_session_status(session_id, "error", detail=str(exc))
                    self.events.publish("session.run.failed", session_id=session_id, error=str(exc))
                    self.hooks.after_run(session_id, str(exc), "error")
                    raise

                self.hooks.after_llm(step_ctx, reply)
                mode = str(reply.get("mode", "final"))
                message = str(reply.get("message", "")).strip()
                usage = self._reply_usage(reply)
                if self.token_budget is not None and usage:
                    if isinstance(usage, dict):
                        self.token_budget.record(
                            input_tokens=int(usage.get("input_tokens", 0) or 0),
                            output_tokens=int(usage.get("output_tokens", 0) or 0),
                            total_tokens=int(usage.get("total_tokens", 0) or 0),
                        )
                    else:
                        self.token_budget.record(
                            input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
                            output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
                            total_tokens=int(getattr(usage, "total_tokens", 0) or 0),
                        )

                if mode == "final" and self.config.enable_evidence_gating and record.info.evidence.requires_validation():
                    state.blocked_reason = self._validation_block_message(record)
                    state.tool_repeat_warning = (
                        "Validation is required before the final answer. Inspect the modified files, "
                        "run verification commands, and update evidence to phase=done with a validation summary."
                    )
                    gate_call = ToolCallRequest(call_id="validation-gate", tool_name="validation_gate", arguments={})
                    gate_result = ToolResult(tool="validation_gate", ok=False, content=state.blocked_reason)
                    blocked_message = self._build_tools_message(
                        parent_id=user_message.id,
                        assistant_text=message,
                        executed_calls=[(gate_call, gate_result)],
                        usage=usage,
                    )
                    self.sessions.append_message(session_id, blocked_message)
                    self.summary.summarize(session_id)
                    self.events.publish("session.validation.blocked", session_id=session_id, detail=state.blocked_reason)
                    continue

                if (
                    mode == "final"
                    and not self.config.enable_evidence_gating
                    and self.config.require_post_edit_validation
                    and record.info.evidence.modifications_applied
                    and not state.post_edit_validated
                    and not self.tools.tools_locked
                    and state.post_edit_validation_nudges < 1
                ):
                    state.post_edit_validation_nudges += 1
                    state.blocked_reason = (
                        "Post-edit verification required: run targeted repository tests (pytest or ./tests/runtests.py) "
                        "AND verify both the reported bug case and edge cases (e.g., via `python -c \"... assert ...\"`) "
                        "before finishing. If tests fail, fix the code or use revert_patch(patch_id=...)."
                    )
                    gate_call = ToolCallRequest(call_id="validation-gate", tool_name="validation_gate", arguments={})
                    gate_result = ToolResult(tool="validation_gate", ok=False, content=state.blocked_reason)
                    blocked_message = self._build_tools_message(
                        parent_id=user_message.id,
                        assistant_text=message,
                        executed_calls=[(gate_call, gate_result)],
                        usage=usage,
                    )
                    self.sessions.append_message(session_id, blocked_message)
                    self.summary.summarize(session_id)
                    self.events.publish("session.validation.blocked", session_id=session_id, detail=state.blocked_reason)
                    continue

                if self.tools.tools_locked and self.config.enable_evidence_gating and record.info.evidence.requires_validation():
                    result = self._validation_block_message(record)
                    return self._finish_run(session_id, result, status="validation_required")

                if self.tools.tools_locked and (mode != "final" or self._contains_dsml(message) or self._looks_incomplete(message)):
                    final_message = self._force_final_response(session_id, request)
                    assistant = self._build_final_message(session_id, user_message.id, final_message, usage)
                    self.sessions.append_message(session_id, assistant)
                    self.summary.summarize(session_id)
                    self.events.publish("session.message.assistant", session_id=session_id, text=final_message)
                    output = final_message or "Stopped after reaching MAX_TURNS without a final answer."
                    return self._finish_run(session_id, output, status="forced_final")

                if mode == "final":
                    assistant = self._build_final_message(session_id, user_message.id, message, usage)
                    self.sessions.append_message(session_id, assistant)
                    self.summary.summarize(session_id)
                    self.events.publish("session.message.assistant", session_id=session_id, text=message)
                    output = message or "No final response produced."
                    return self._finish_run(session_id, output, status="completed")

                tool_calls = self._extract_tool_calls(reply)
                for call in tool_calls:
                    self.events.publish(
                        "session.tool.requested",
                        session_id=session_id,
                        tool=call.tool_name,
                        arguments=call.arguments,
                    )

                state.tool_repeat_warning = None
                tool_history = self._extract_tool_history(record)
                aborted_during_wave = False
                pending_question_result: ToolResult | None = None
                hard_block_reason: str | None = None
                doom_blocked_reason: str | None = None

                def _run_one_call(call: ToolCallRequest) -> ToolResult:
                    nonlocal doom_blocked_reason
                    # 1. Pre-tool hook guard
                    hook_override = self.hooks.before_tool(step_ctx, call)
                    if hook_override is not None:
                        self.hooks.after_tool(step_ctx, call, hook_override)
                        return hook_override

                    # 2. Doom loop detection (exact repeat, A-B-A-B oscillation, error streak)
                    if self.config.enable_doom_loop:
                        with self._history_lock:
                            doom_match = self.doom_loop.check(tool_history, call.tool_name, call.arguments)
                    else:
                        doom_match = None
                    if doom_match is not None:
                        state.tool_repeat_warning = doom_match.reason
                        guard_result = self.tools.guard_doom_loop(
                            call.tool_name,
                            call.arguments,
                            reason=doom_match.reason,
                        )
                        if guard_result is not None:
                            doom_blocked_reason = guard_result.content
                            state.blocked_reason = guard_result.content
                            with self._history_lock:
                                state.cooldown_tools.add(call.tool_name)
                            self.events.publish(
                                "session.tool.blocked",
                                session_id=session_id,
                                tool=call.tool_name,
                                detail=guard_result.content,
                            )
                            with self._history_lock:
                                tool_history.append((call.tool_name, call.arguments, False))
                            self.hooks.after_tool(step_ctx, call, guard_result)
                            return guard_result

                    # 3. Execute tool via ToolRegistry
                    tool_context = self.tools.make_context(session_id, chat_messages)
                    result = self.tools.execute(call.tool_name, call.arguments, tool_context)
                    if result.ok:
                        state.blocked_reason = None
                    with self._history_lock:
                        tool_history.append((call.tool_name, call.arguments, result.ok))
                    self.hooks.after_tool(step_ctx, call, result)
                    return result

                def _check_short_circuit(call: ToolCallRequest, result: ToolResult) -> str | None:
                    nonlocal aborted_during_wave, pending_question_result, hard_block_reason
                    if self._consume_abort(session_id):
                        aborted_during_wave = True
                        return "Skipped because the run was aborted."
                    if call.tool_name == "question" and result.ok:
                        pending_question_result = result
                        return "Skipped because the session paused to ask the user a question."
                    if doom_blocked_reason is not None and not self.config.continue_loop_on_deny:
                        hard_block_reason = doom_blocked_reason
                        return f"Skipped because earlier tool {call.tool_name} triggered doom-loop protection."
                    if not result.ok and not self.config.continue_loop_on_deny and self._is_blocking_result(result):
                        block_kind = str(result.metadata.get("block_kind", "")) if result.metadata else ""
                        if block_kind != "recoverable_blocked" and call.tool_name not in {
                            "write_file",
                            "edit",
                            "multiedit",
                            "apply_patch",
                            "preview_patch",
                            "validation_gate",
                        }:
                            hard_block_reason = result.content
                            return f"Skipped because earlier tool {call.tool_name} was blocked."
                    return None

                waves = partition_waves(tool_calls, self.tools.is_concurrency_safe)
                executed = execute_waves(
                    waves,
                    _run_one_call,
                    max_workers=self.max_parallel_tools,
                    should_short_circuit=_check_short_circuit,
                )

                assistant = self._build_tools_message(
                    parent_id=user_message.id,
                    assistant_text=message,
                    executed_calls=executed,
                    usage=usage,
                )
                self.sessions.append_message(session_id, assistant)
                self.summary.summarize(session_id)

                for call, tool_result in executed:
                    if not tool_result.metadata.get("skipped"):
                        self.events.publish(
                            "session.tool.completed" if tool_result.ok else "session.tool.failed",
                            session_id=session_id,
                            tool=call.tool_name,
                            detail=tool_result.content,
                        )

                if aborted_during_wave:
                    last_tool = executed[-1][0].tool_name if executed else ""
                    return self._finish_run(session_id, "Run aborted.", status="aborted", publish_aborted=True, aborted_tool=last_tool)

                if pending_question_result is not None:
                    question = str(pending_question_result.metadata.get("question", "")).strip()
                    self._set_pending_question(session_id, question)
                    self.events.set_session_status(session_id, "awaiting_input", detail=question or None)
                    self.events.publish("session.question.asked", session_id=session_id, question=question)
                    self.hooks.after_run(session_id, pending_question_result.content, "awaiting_input")
                    return pending_question_result.content

                if hard_block_reason is not None:
                    return self._finish_run(session_id, self._blocked_summary(hard_block_reason), status="blocked")

                # Update post-edit lightweight validation tracking & doom-loop circuit breaker
                non_skipped = [(c, r) for c, r in executed if not r.metadata.get("skipped")]
                only_doom_blocked = bool(non_skipped) and all(r.tool == "doom_loop" for _, r in non_skipped)
                if only_doom_blocked:
                    state.consecutive_doom_blocks += 1
                    if state.consecutive_doom_blocks >= self.config.max_consecutive_doom_blocks:
                        reason = doom_blocked_reason or state.blocked_reason or "Repeated doom-loop tool denials exceeded retry limit."
                        return self._finish_run(session_id, self._blocked_summary(reason), status="blocked")
                else:
                    state.consecutive_doom_blocks = 0

                for call, tool_result in non_skipped:
                    if not tool_result.ok:
                        continue
                    if call.tool_name in {"edit", "multiedit", "write_file", "apply_patch"}:
                        state.post_edit_validated = False
                        state.post_edit_validation_nudges = 0
                    elif call.tool_name in {"revert_patch", "run_unittest"}:
                        state.post_edit_validated = True
                    elif call.tool_name in {"bash", "run_shell"}:
                        cmd_text = str(call.arguments.get("command", "")).lower()
                        out_text = (tool_result.content or "").lower()
                        has_test_runner = any(tok in cmd_text for tok in ("pytest", "runtests", "unittest", "tox"))
                        has_assert_probe = ("python -c" in cmd_text or "python3 -c" in cmd_text) and "assert" in cmd_text
                        piped_test_failed = any(
                            marker in out_text
                            for marker in (
                                "failed (",
                                "\nfailed ",
                                "failures=",
                                "errors=",
                                "assertionerror:",
                                "traceback (most recent call last)",
                            )
                        )
                        if self.config.sandbox.backend != "docker" or (
                            (has_test_runner or has_assert_probe)
                            and "py_compile" not in cmd_text
                            and not piped_test_failed
                        ):
                            state.post_edit_validated = True

                # Recoverable write/finalization blocks feed guidance back into the next turn
                for call, tool_result in executed:
                    if not tool_result.ok and not self.config.continue_loop_on_deny and self._is_blocking_result(tool_result):
                        state.blocked_reason = tool_result.content
                        block_kind = str(tool_result.metadata.get("block_kind", "")) if tool_result.metadata else ""
                        if block_kind == "recoverable_blocked" or call.tool_name in {
                            "write_file",
                            "edit",
                            "multiedit",
                            "apply_patch",
                            "preview_patch",
                            "validation_gate",
                        }:
                            state.tool_repeat_warning = (
                                "The previous write or finalization attempt was blocked. "
                                "Collect the missing evidence, then continue with the next tool call."
                            )

            result = "Stopped after reaching MAX_TURNS without a final answer."
            return self._finish_run(session_id, result, status="max_turns")
        except Exception as exc:
            if self.events.list_session_status().get(session_id, None) is None or self.events.list_session_status()[session_id].type != "error":
                self.events.set_session_status(session_id, "error", detail="processor_error")
                self.hooks.after_run(session_id, str(exc), "error")
            raise

    def _finish_run(
        self,
        session_id: str,
        output: str,
        *,
        status: str,
        publish_aborted: bool = False,
        aborted_tool: str | None = None,
    ) -> str:
        self._mark_idle(session_id, detail=status)
        if publish_aborted:
            payload: dict[str, object] = {"session_id": session_id}
            if aborted_tool:
                payload["tool"] = aborted_tool
            self.events.publish("session.run.aborted", **payload)
        self.hooks.after_run(session_id, output, status)
        return output

    def _extract_tool_calls(self, reply: dict[str, object]) -> list[ToolCallRequest]:
        raw_calls = reply.get("tool_calls")
        if isinstance(raw_calls, list) and raw_calls:
            parsed: list[ToolCallRequest] = []
            for idx, item in enumerate(raw_calls):
                if not isinstance(item, dict):
                    continue
                name = str(item.get("tool_name", "")).strip()
                args = item.get("tool_arguments", {})
                if not isinstance(args, dict):
                    args = {}
                call_id = str(item.get("tool_call_id", "")).strip() or f"call-{name}-{idx}"
                parsed.append(ToolCallRequest(call_id=call_id, tool_name=name, arguments=args))
            if parsed:
                return parsed

        tool_name = str(reply.get("tool_name", "")).strip()
        tool_arguments = reply.get("tool_arguments", {})
        if not isinstance(tool_arguments, dict):
            tool_arguments = {}
        tool_call_id = str(reply.get("tool_call_id", "")).strip() or f"call-{tool_name}"
        return [ToolCallRequest(call_id=tool_call_id, tool_name=tool_name, arguments=tool_arguments)]

    def _extract_tool_history(self, record: SessionRecord) -> list[tuple[str, dict[str, object], bool]]:
        history: list[tuple[str, dict[str, object], bool]] = []
        for message in record.messages:
            if not isinstance(message, AssistantMessage):
                continue
            for part in message.parts:
                if not isinstance(part, ToolPart):
                    continue
                if isinstance(part.state, ToolStateCompleted):
                    history.append((part.tool, dict(part.state.input), True))
                elif isinstance(part.state, ToolStateError):
                    history.append((part.tool, dict(part.state.input), False))
        return history

    def _build_prompt(self, state: ProcessorState, max_steps_reached: bool, evidence) -> list[str]:
        return build_system_prompt(
            self.config,
            PromptContext(
                session_id=state.session_id,
                agent_name=self.config.agent_name,
                confirm_policy=self.tools.confirm_policy,
                session_mode=state.active_mode,
                mode_switched=state.mode_switched,
                previous_mode=state.previous_mode,
                max_steps_reached=max_steps_reached,
                tool_repeat_warning=state.tool_repeat_warning,
                blocked_reason=state.blocked_reason,
                enable_evidence_gating=self.config.enable_evidence_gating,
                evidence=evidence,
            ),
        )

    def _build_final_message(self, session_id: str, parent_id: str, message: str, usage: dict[str, object]) -> AssistantMessage:
        parts = [StepStartPart()]
        if message:
            parts.append(TextPart(text=message))
        parts.append(StepFinishPart(reason="stop", tokens=self._usage_tokens(usage), cost=self._usage_cost(usage), latency_ms=self._usage_latency(usage)))
        return AssistantMessage(
            parent_id=parent_id,
            agent_name=self.agent_profile.name,
            model_name=self.agent_profile.model_name or self.config.model_name,
            path={"cwd": str(self.config.resolved_workspace), "root": str(self.config.resolved_workspace)},
            completed_at=utc_now_iso(),
            finish="stop",
            cost=self._usage_cost(usage),
            latency_ms=self._usage_latency(usage),
            tokens=self._usage_tokens(usage),
            parts=parts,
        )

    def _build_tools_message(
        self,
        parent_id: str,
        assistant_text: str,
        executed_calls: list[tuple[ToolCallRequest, ToolResult]],
        usage: dict[str, object],
    ) -> AssistantMessage:
        parts: list[object] = [StepStartPart()]
        if assistant_text:
            parts.append(TextPart(text=assistant_text))

        all_ok = True
        first_error: str | None = None
        for call, tool_result in executed_calls:
            if tool_result.ok:
                state = ToolStateCompleted(
                    input=dict(call.arguments),
                    output=tool_result.content,
                    title=call.tool_name,
                    metadata=tool_result.metadata,
                )
            else:
                all_ok = False
                if first_error is None:
                    first_error = tool_result.content
                state = ToolStateError(
                    input=dict(call.arguments),
                    error=tool_result.content,
                    metadata=tool_result.metadata,
                )
            parts.append(
                ToolPart(
                    call_id=call.call_id or f"call-{call.tool_name}",
                    tool=call.tool_name,
                    state=state,
                    metadata=tool_result.metadata,
                )
            )

        finish_reason = "tool" if all_ok else "error"
        parts.append(
            StepFinishPart(
                reason=finish_reason,
                tokens=self._usage_tokens(usage),
                cost=self._usage_cost(usage),
                latency_ms=self._usage_latency(usage),
            )
        )
        return AssistantMessage(
            parent_id=parent_id,
            agent_name=self.agent_profile.name,
            model_name=self.agent_profile.model_name or self.config.model_name,
            path={"cwd": str(self.config.resolved_workspace), "root": str(self.config.resolved_workspace)},
            completed_at=utc_now_iso(),
            finish=finish_reason,
            cost=self._usage_cost(usage),
            latency_ms=self._usage_latency(usage),
            tokens=self._usage_tokens(usage),
            error=None if all_ok else {"message": first_error or "tool execution failed"},
            parts=parts,
        )

    def _is_blocking_result(self, result: ToolResult) -> bool:
        lowered = result.content.lower()
        return (
            "denied" in lowered
            or "requires approval" in lowered
            or "rejected" in lowered
            or "disabled in plan mode" in lowered
            or "recoverable_blocked" in lowered
            or "call preview_patch first" in lowered
            or "validation is required" in lowered
        )

    def _blocked_summary(self, reason: str) -> str:
        return f"Stopped because the iteration loop became blocked: {reason}"

    def _is_context_overflow(self, exc: Exception) -> bool:
        text = str(exc).lower()
        return "maximum context length" in text or "context length" in text or "prompt is too long" in text

    def _force_final_response(self, session_id: str, request: str) -> str:
        record = self.sessions.load_record(session_id)
        evidence_lines: list[str] = []
        for message in record.messages:
            if not isinstance(message, AssistantMessage):
                continue
            for part in message.parts:
                if not isinstance(part, ToolPart):
                    continue
                if isinstance(part.state, ToolStateCompleted):
                    evidence_lines.append(f"Tool: {part.tool}\n{part.state.output[:2000].strip()}")
                elif isinstance(part.state, ToolStateError):
                    evidence_lines.append(f"Tool error: {part.tool}\n{part.state.error[:500]}")
        evidence = "\n\n".join(evidence_lines[-6:]) or "No tool evidence was gathered."
        forced_prompt = [
            "You are a terminal-first Python coding agent.",
            "You are in the final response stage.",
            "Do not call tools.",
            "Do not describe what you will do next.",
            "Answer the user's request directly using only the evidence provided.",
            "If the evidence is incomplete, say what you were able to confirm and what remains uncertain.",
        ]
        forced_messages = [
            {
                "role": "user",
                "content": "\n\n".join(
                    [
                        f"Original request:\n{request}",
                        f"Collected evidence:\n{evidence}",
                        "Respond with the answer now. Do not ask to inspect more files.",
                    ]
                ),
            }
        ]
        reply = self.llm.complete(forced_prompt, forced_messages, [], self.agent_profile, stream=False, on_text_delta=None, tool_choice="none")
        content = str(reply.get("message", "")).strip()
        stripped = self._strip_dsml(content).strip()
        if stripped and not self._looks_incomplete(stripped):
            return stripped
        return self._fallback_summary(record, request)

    def _contains_dsml(self, content: str) -> bool:
        lowered = content.lower()
        return (
            "dsml" in lowered
            and ("invoke" in lowered or "tool_calls" in lowered or "function_calls" in lowered)
        ) or bool(
            re.search(
                r"<[^<>\n/]*(?:invoke|tool_calls|function_calls)\b",
                content,
                flags=re.IGNORECASE,
            )
        )

    def _strip_dsml(self, content: str) -> str:
        stripped = re.sub(
            r"<[^<>\n/]*(?:tool_calls|function_calls)[^>]*>.*?</[^<>\n/]*(?:tool_calls|function_calls)>",
            "",
            content,
            flags=re.DOTALL | re.IGNORECASE,
        )
        return re.sub(
            r"<[^<>\n/]*invoke\b[^>]*>.*?</[^<>\n/]*invoke>",
            "",
            stripped,
            flags=re.DOTALL | re.IGNORECASE,
        )

    def _looks_incomplete(self, content: str) -> bool:
        lowered = content.strip().lower()
        return lowered.startswith(("let me ", "now let me ", "i'll ", "i will ", "first, let me ", "i need to ")) or lowered in {
            "",
            "no final response produced.",
        }

    def _fallback_summary(self, record: SessionRecord, request: str) -> str:
        read_paths: list[str] = []
        for message in record.messages:
            if not isinstance(message, AssistantMessage):
                continue
            for part in message.parts:
                if not isinstance(part, ToolPart):
                    continue
                path = part.metadata.get("path")
                if isinstance(path, str) and path not in read_paths:
                    read_paths.append(path)
        lines = [f"I reached the tool budget before producing a normal final answer for: {request}", "I was able to inspect these files:"]
        lines.extend(f"- {path}" for path in read_paths[:10])
        if len(lines) == 2:
            lines.append("- none")
        return "\n".join(lines)

    def _validation_block_message(self, record: SessionRecord) -> str:
        evidence = record.info.evidence
        return (
            "Validation is required before the final answer. Record validation_summary and move evidence to done."
            if evidence.requires_validation()
            else ""
        )

    def _reply_usage(self, reply: dict[str, object]) -> dict[str, object]:
        usage = reply.get("usage", {})
        return usage if isinstance(usage, dict) else {}

    def _usage_tokens(self, usage: dict[str, object]) -> dict[str, object]:
        return {
            "input_tokens": int(usage.get("input_tokens", 0) or 0),
            "output_tokens": int(usage.get("output_tokens", 0) or 0),
            "total_tokens": int(usage.get("total_tokens", 0) or 0),
        }

    def _usage_cost(self, usage: dict[str, object]) -> float:
        return float(usage.get("estimated_cost_usd", 0.0) or 0.0)

    def _usage_latency(self, usage: dict[str, object]) -> int:
        return int(usage.get("latency_ms", 0) or 0)

    def _persist_evidence(self, session_id: str, evidence) -> object:
        """Thread-safe evidence persistence with union-merge of observed_files.

        Prevents lost updates when multiple read_file calls run concurrently in a
        parallel wave and each appends its path to observed_files.
        """
        with self._evidence_lock:
            record = self.sessions.load_record(session_id)
            merged_observed = list(record.info.evidence.observed_files)
            for path in evidence.observed_files:
                if path not in merged_observed:
                    merged_observed.append(path)
            merged = evidence.model_copy(update={"observed_files": merged_observed})
            record.info.evidence = merged
            self.sessions.save_record(session_id, record)
            self.tools.evidence_state = merged.model_copy(deep=True)
            return record.info.evidence

    def _set_pending_question(self, session_id: str, question: str) -> None:
        record = self.sessions.load_record(session_id)
        record.info.awaiting_input = True
        latest_request_id = None
        try:
            from app.domain.question import QuestionStore

            pending = QuestionStore(self.sessions.root).latest_pending_for_session(session_id)
            latest_request_id = pending.id if pending is not None else None
        except Exception:
            latest_request_id = None
        record.info.pending_question_id = latest_request_id
        record.info.pending_question = question or None
        self.sessions.save_record(session_id, record)

    def _mark_idle(self, session_id: str, detail: str | None = None) -> None:
        self.events.set_session_status(session_id, "idle", detail=detail)
        self.events.publish("session.run.completed", session_id=session_id, detail=detail)

    def _consume_abort(self, session_id: str) -> bool:
        try:
            return self.sessions.consume_abort(session_id)
        except Exception:
            return False

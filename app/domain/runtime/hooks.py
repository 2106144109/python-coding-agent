from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Literal

from app.config import ToolResult


@dataclass(frozen=True)
class ToolCallRequest:
    call_id: str
    tool_name: str
    arguments: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class StepContext:
    session_id: str
    step: int
    max_steps: int
    active_mode: Literal["build", "plan"]
    agent_name: str


@dataclass(frozen=True)
class DoomLoopMatch:
    kind: Literal["exact_repeat", "oscillation", "error_streak"]
    count: int
    reason: str


class RuntimeHook:
    """Extension points around the SessionProcessor lifecycle.

    Subclasses can override any subset of methods to implement tracing,
    proactive compaction, cost budgets, or custom tool guards without
    bloating SessionProcessor.run().
    """

    def before_run(self, session_id: str, request: str) -> None:
        return None

    def before_step(self, ctx: StepContext) -> None:
        return None

    def before_llm(
        self,
        ctx: StepContext,
        prompt: list[str],
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> None:
        return None

    def after_llm(self, ctx: StepContext, reply: dict[str, object]) -> None:
        return None

    def before_tool(self, ctx: StepContext, call: ToolCallRequest) -> ToolResult | None:
        """Return a ToolResult to short-circuit execution (e.g., guard/block)."""
        return None

    def after_tool(self, ctx: StepContext, call: ToolCallRequest, result: ToolResult) -> None:
        return None

    def on_error(self, ctx: StepContext, error: Exception) -> None:
        return None

    def after_run(self, session_id: str, final_output: str, status: str) -> None:
        return None


class HookRunner:
    """Safely dispatches lifecycle events to registered RuntimeHooks."""

    def __init__(self, hooks: list[RuntimeHook] | None = None) -> None:
        self._hooks: list[RuntimeHook] = list(hooks or [])

    def add(self, hook: RuntimeHook) -> None:
        self._hooks.append(hook)

    def before_run(self, session_id: str, request: str) -> None:
        for hook in self._hooks:
            try:
                hook.before_run(session_id, request)
            except Exception:
                continue

    def before_step(self, ctx: StepContext) -> None:
        for hook in self._hooks:
            try:
                hook.before_step(ctx)
            except Exception:
                continue

    def before_llm(
        self,
        ctx: StepContext,
        prompt: list[str],
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> None:
        for hook in self._hooks:
            try:
                hook.before_llm(ctx, prompt, messages, tools)
            except Exception:
                continue

    def after_llm(self, ctx: StepContext, reply: dict[str, object]) -> None:
        for hook in self._hooks:
            try:
                hook.after_llm(ctx, reply)
            except Exception:
                continue

    def before_tool(self, ctx: StepContext, call: ToolCallRequest) -> ToolResult | None:
        for hook in self._hooks:
            result = hook.before_tool(ctx, call)
            if result is not None:
                return result
        return None

    def after_tool(self, ctx: StepContext, call: ToolCallRequest, result: ToolResult) -> None:
        for hook in self._hooks:
            try:
                hook.after_tool(ctx, call, result)
            except Exception:
                continue

    def on_error(self, ctx: StepContext, error: Exception) -> None:
        for hook in self._hooks:
            try:
                hook.on_error(ctx, error)
            except Exception:
                continue

    def after_run(self, session_id: str, final_output: str, status: str) -> None:
        for hook in self._hooks:
            try:
                hook.after_run(session_id, final_output, status)
            except Exception:
                continue


def canonical_signature(tool_name: str, arguments: dict[str, object]) -> tuple[str, str]:
    normalized_args: dict[str, object] | object = arguments
    if tool_name in {"bash", "run_shell"} and isinstance(arguments, dict) and isinstance(arguments.get("command"), str):
        cmd = re.sub(r"\s+", " ", arguments["command"]).strip()
        # Normalize trivial stderr/cat wrapper suffixes so wrapper tweaks cannot evade loop detection.
        while True:
            stripped = re.sub(r"(?:\s*(?:2>&1|\|\s*cat)\s*|;+\s*)$", "", cmd).strip()
            if stripped == cmd:
                break
            cmd = stripped
        normalized_args = {**arguments, "command": cmd}
    try:
        serialized = json.dumps(normalized_args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except TypeError:
        serialized = repr(normalized_args)
    return (tool_name, serialized)


class DoomLoopDetector:
    """Detects three classes of runaway tool loops:

    1. exact_repeat: A -> A -> A (identical tool + identical arguments)
    2. oscillation: A -> B -> A -> B or A -> B -> C -> A -> B -> C
    3. error_streak: N consecutive failed calls on the same tool
    """

    def __init__(
        self,
        exact_threshold: int = 3,
        max_cycle_length: int = 3,
        cycle_repeats: int = 2,
        error_streak_threshold: int | None = None,
    ) -> None:
        self.exact_threshold = max(2, exact_threshold)
        self.max_cycle_length = max(2, max_cycle_length)
        self.cycle_repeats = max(2, cycle_repeats)
        self.error_streak_threshold = error_streak_threshold or max(self.exact_threshold + 1, 4)

    def check(
        self,
        history: list[tuple[str, dict[str, object], bool]],
        incoming_tool: str,
        incoming_args: dict[str, object],
    ) -> DoomLoopMatch | None:
        incoming_sig = canonical_signature(incoming_tool, incoming_args)
        sigs = [canonical_signature(tool, args) for tool, args, _ in history]

        # 1. Consecutive identical (tool, args) calls
        exact_count = 1
        for prev_sig in reversed(sigs):
            if prev_sig == incoming_sig:
                exact_count += 1
            else:
                break
        if exact_count >= self.exact_threshold:
            return DoomLoopMatch(
                kind="exact_repeat",
                count=exact_count,
                reason=(
                    f"The model is attempting to call {incoming_tool} with the same arguments repeatedly "
                    f"({exact_count} times including this attempt). Gather different evidence or explain why another retry is necessary."
                ),
            )

        # 2. Periodic oscillation (e.g. A -> B -> A -> B or A -> B -> C -> A -> B -> C)
        full_seq = [*sigs, incoming_sig]
        for period in range(2, self.max_cycle_length + 1):
            needed = period * self.cycle_repeats
            if len(full_seq) < needed:
                continue
            window = full_seq[-needed:]
            pattern = window[:period]
            if len(set(pattern)) < 2:
                continue
            if all(window[i * period : (i + 1) * period] == pattern for i in range(1, self.cycle_repeats)):
                cycle_names = " -> ".join(item[0] for item in pattern)
                return DoomLoopMatch(
                    kind="oscillation",
                    count=self.cycle_repeats,
                    reason=(
                        f"Detected oscillating tool loop ({cycle_names}) repeated {self.cycle_repeats} times "
                        f"with identical arguments. Change strategy or summarize the blocker instead of repeating."
                    ),
                )

        # 2b. Edit <-> revert_patch thrashing (patch_id differs on every edit, bypassing exact-arg oscillation)
        edit_tools = {"edit", "multiedit", "write_file", "apply_patch"}
        if incoming_tool == "revert_patch" and len(history) >= 3:
            tail_tools = [t for t, _, _ in history[-3:]]
            if tail_tools[0] in edit_tools and tail_tools[1] == "revert_patch" and tail_tools[2] in edit_tools:
                return DoomLoopMatch(
                    kind="oscillation",
                    count=2,
                    reason=(
                        "Detected alternating edit -> revert_patch loop without running tests. "
                        "Inspect the code or run a test/probe before editing or reverting again."
                    ),
                )

        # 3. Consecutive error streak on non-shell tools (shell exit-1 from grep/pytest/repro probes is normal TDD)
        if incoming_tool not in {"bash", "run_shell"}:
            streak = 0
            for tool, _, ok in reversed(history):
                if tool == incoming_tool and not ok:
                    streak += 1
                else:
                    break
            if streak >= self.error_streak_threshold:
                return DoomLoopMatch(
                    kind="error_streak",
                    count=streak + 1,
                    reason=(
                        f"Tool {incoming_tool} has failed {streak} times consecutively. "
                        f"Inspect the error output and adjust your approach before calling {incoming_tool} again."
                    ),
                )

        return None

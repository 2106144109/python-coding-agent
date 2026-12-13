from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.domain.runtime.events import get_runtime_event_broker
from app.domain.runtime.hooks import RuntimeHook, StepContext
from app.domain.session import SessionRecord, SessionStore
from app.message_v2 import (
    AssistantMessage,
    CompactionPart,
    TextPart,
    ToolPart,
    ToolStateCompleted,
    ToolStateError,
    UserMessage,
    message_to_chat_records,
    utc_now_iso,
)

# Small state-control tools are never pruned during Layer 2 output clearing.
PRUNE_EXEMPT_TOOLS = frozenset({"update_evidence", "apply_patch", "revert_patch", "memory_write", "question"})


@dataclass(frozen=True)
class PruneResult:
    pruned_count: int
    saved_tokens: int
    skipped_reason: str | None = None


def estimate_text_tokens(text: str) -> int:
    """Fast deterministic token estimator handling both ASCII (~4 chars/tok) and CJK (~1.5 chars/tok)."""
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_chars = len(text) - non_ascii
    return max(1, int(ascii_chars / 4.0 + non_ascii / 1.5))


def estimate_context_tokens(system_parts: list[str], chat_messages: list[dict[str, Any]]) -> int:
    total = sum(estimate_text_tokens(part) + 8 for part in system_parts)
    for msg in chat_messages:
        total += 6  # per-message role/framing overhead
        content = msg.get("content")
        if isinstance(content, str):
            total += estimate_text_tokens(content)
        tool_calls = msg.get("tool_calls")
        if tool_calls:
            total += estimate_text_tokens(json.dumps(tool_calls, ensure_ascii=False))
    return total


class SessionCompactionService:
    """Multi-tier SOTA context compaction service (OpenCode / Claude Code / Factory patterns).

    - Layer 2 (`prune_tool_outputs`): Backward-scanning, non-destructive tool output
      pruning with a recency protection window (`protect_tokens`) and KV-cache
      hysteresis (`min_savings_tokens`). Zero LLM cost, zero hallucination.
    - Layer 3 (`compact`): Structured state-preserving summarization with incremental
      merging of prior compaction anchors, authoritative EvidenceState reconciliation,
      modified artifact tracking, and rejected/failed approaches preservation.
      Supports non-destructive append-only anchor insertion so raw audit logs remain intact.
    """

    def __init__(
        self,
        sessions: SessionStore,
        *,
        summarizer: Callable[[str], str] | None = None,
    ) -> None:
        self.sessions = sessions
        self.summarizer = summarizer

    def prune_tool_outputs(
        self,
        session_id: str,
        *,
        protect_tokens: int = 4000,
        min_output_chars: int = 400,
        min_savings_tokens: int = 200,
    ) -> PruneResult:
        """Layer 2: Backward-scan active history and stamp `compacted_at` on bulky old tool outputs.

        Raw outputs remain untouched on disk for audit/replay; `message_to_chat_records`
        renders pruned tool parts as lightweight breadcrumbs.
        """
        record = self.sessions.load_record(session_id)
        active_start = self._latest_compaction_index(record.messages)
        protected_so_far = 0
        candidates: list[tuple[ToolStateCompleted, int]] = []

        # Backward scan from newest to oldest (stopping at latest compaction anchor)
        for message in reversed(record.messages[active_start:]):
            if not isinstance(message, AssistantMessage):
                continue
            for part in reversed(message.parts):
                if not isinstance(part, ToolPart) or not isinstance(part.state, ToolStateCompleted):
                    continue
                if part.state.compacted_at is not None:
                    continue
                out_tokens = estimate_text_tokens(part.state.output)
                if protected_so_far < protect_tokens:
                    protected_so_far += out_tokens
                    continue
                if part.tool in PRUNE_EXEMPT_TOOLS or len(part.state.output) < min_output_chars:
                    continue
                saved = max(0, out_tokens - 35)  # breadcrumb takes ~35 tokens
                if saved > 0:
                    candidates.append((part.state, saved))

        total_saved = sum(saved for _, saved in candidates)
        if not candidates:
            return PruneResult(pruned_count=0, saved_tokens=0, skipped_reason="no_eligible_tool_outputs")
        if total_saved < min_savings_tokens:
            # KV-Cache hysteresis (OpenCode PRUNE_MINIMUM): skip tiny savings to avoid prefix-cache churn
            return PruneResult(pruned_count=0, saved_tokens=0, skipped_reason="below_min_savings_threshold")

        stamp = utc_now_iso()
        for state, _ in candidates:
            state.compacted_at = stamp
        self.sessions.save_record(session_id, record)
        return PruneResult(pruned_count=len(candidates), saved_tokens=total_saved)

    def compact(
        self,
        session_id: str,
        auto: bool,
        overflow: bool = False,
        keep_recent: int = 6,
        non_destructive: bool = False,
    ) -> str:
        """Layer 3: Structured state-preserving summarization.

        When `non_destructive=True`, inserts the compaction anchor before the
        recent tail without deleting earlier messages from the append-only log;
        `message_to_chat_records` renders strictly from the latest anchor onward.
        """
        record = self.sessions.load_record(session_id)
        active_start = self._latest_compaction_index(record.messages)
        active = record.messages[active_start:]
        if len(active) <= keep_recent + 2:
            return "stop"

        earlier = active[:-keep_recent]
        recent = active[-keep_recent:]
        summary_body = self._build_structured_summary(record, earlier, overflow=overflow)

        compaction_message = UserMessage(
            agent_name=record.info.agent_name or "build",
            model_name="system",
            parts=[
                CompactionPart(auto=auto, overflow=overflow),
                TextPart(text=summary_body, metadata={"synthetic": True}),
            ],
            summary={
                "title": "Compacted conversation",
                "body": summary_body,
            },
        )
        if non_destructive:
            prefix = record.messages[:active_start]
            record.messages = [*prefix, *earlier, compaction_message, *recent]
        else:
            record.messages = [compaction_message, *recent]
        self.sessions.save_record(session_id, record)
        return "continue"

    def _latest_compaction_index(self, messages: list[UserMessage | AssistantMessage]) -> int:
        anchor = 0
        for idx, msg in enumerate(messages):
            if isinstance(msg, UserMessage) and any(isinstance(p, CompactionPart) for p in msg.parts):
                anchor = idx
        return anchor

    def _build_structured_summary(
        self,
        record: SessionRecord,
        earlier: list[UserMessage | AssistantMessage],
        *,
        overflow: bool,
    ) -> str:
        prior_goal, prior_rejected = self._extract_prior_compaction(earlier)
        first_goal = prior_goal or self._extract_original_goal(earlier)

        lines = [
            "<compacted_context>",
            f"Compacted messages: {len(earlier)} (overflow_triggered={'yes' if overflow else 'no'})",
        ]

        # 1. Preserve original user goal (incrementally carried across compactions)
        if first_goal:
            lines.append(f"Original goal: {first_goal[:400]}")

        # 2. Authoritative EvidenceState reconciliation (Factory pattern: never rely on fuzzy summary)
        ev = record.info.evidence
        lines.append(f"Evidence phase: {ev.phase} (confidence={ev.confidence:.2f})")
        if ev.observed_files:
            lines.append(f"Observed files: {', '.join(ev.observed_files[:15])}")
        if ev.candidate_files:
            lines.append(f"Candidate files: {', '.join(ev.candidate_files[:15])}")
        if ev.candidate_symbols:
            lines.append(f"Candidate symbols: {', '.join(ev.candidate_symbols[:15])}")
        if ev.root_cause:
            lines.append(f"Root cause: {ev.root_cause}")
        if ev.patch_plan:
            lines.append(f"Patch plan: {ev.patch_plan}")
        if ev.verification_plan:
            lines.append(f"Verification plan: {', '.join(ev.verification_plan[:6])}")
        if ev.validation_summary:
            lines.append(f"Validation summary: {ev.validation_summary}")

        # 3. Artifacts modified + earlier tools + rejected/failed approaches
        tool_names: list[str] = []
        modified_files: list[str] = []
        rejected_approaches: list[str] = list(prior_rejected)
        transcript_chunks: list[str] = []

        for message in earlier:
            if not isinstance(message, AssistantMessage):
                continue
            for part in message.parts:
                if isinstance(part, TextPart) and part.text.strip():
                    transcript_chunks.append(f"assistant: {part.text.strip()[:200]}")
                elif isinstance(part, ToolPart):
                    if part.tool not in tool_names:
                        tool_names.append(part.tool)
                    if isinstance(part.state, ToolStateError):
                        err_line = f"{part.tool}: {part.state.error.splitlines()[0][:180]}"
                        if err_line not in rejected_approaches:
                            rejected_approaches.append(err_line)
                    elif isinstance(part.state, ToolStateCompleted):
                        if part.tool in {"apply_patch", "edit", "multiedit", "write_file"}:
                            path_val = str(part.state.metadata.get("path") or part.state.input.get("path") or "").strip()
                            if path_val and path_val not in modified_files:
                                modified_files.append(path_val)
                        transcript_chunks.append(f"tool[{part.tool}]: {part.state.output[:160]}")

        if modified_files:
            lines.append(f"Modified files: {', '.join(modified_files[:12])}")
        if tool_names:
            lines.append(f"Tools used earlier: {', '.join(tool_names[:12])}")
        if rejected_approaches:
            lines.append("Rejected/failed approaches (avoid repeating):")
            for err in rejected_approaches[-5:]:
                lines.append(f"  - {err}")

        # 4. Optional LLM narrative summary of earlier turns (graceful fallback on failure)
        if callable(self.summarizer) and transcript_chunks:
            try:
                digest = self.summarizer("\n".join(transcript_chunks[-20:])).strip()
                if digest:
                    lines.append(f"Summary of earlier findings:\n{digest[:1200]}")
            except Exception:
                pass

        lines.append("</compacted_context>")
        return "\n".join(lines)

    def _extract_prior_compaction(self, earlier: list[UserMessage | AssistantMessage]) -> tuple[str, list[str]]:
        prior_goal = ""
        prior_rejected: list[str] = []
        for message in earlier:
            if not isinstance(message, UserMessage) or not any(isinstance(p, CompactionPart) for p in message.parts):
                continue
            for part in message.parts:
                if not isinstance(part, TextPart):
                    continue
                goal_match = re.search(r"^Original goal:\s*(.+)$", part.text, flags=re.MULTILINE)
                if goal_match:
                    prior_goal = goal_match.group(1).strip()
                in_rejected = False
                for line in part.text.splitlines():
                    if line.startswith("Rejected/failed approaches"):
                        in_rejected = True
                        continue
                    if in_rejected:
                        if line.startswith("  - "):
                            item = line[4:].strip()
                            if item and item not in prior_rejected:
                                prior_rejected.append(item)
                        else:
                            in_rejected = False
        return prior_goal, prior_rejected

    def _extract_original_goal(self, earlier: list[UserMessage | AssistantMessage]) -> str:
        for message in earlier:
            if not isinstance(message, UserMessage):
                continue
            for part in message.parts:
                if isinstance(part, TextPart) and not part.metadata.get("synthetic") and part.text.strip():
                    return part.text.strip()
        return ""


class ContextBudgetHook(RuntimeHook):
    """3-Tier progressive context manager plugged into RuntimeHook.before_llm().

    Cascade order (KV-cache friendly watermark triggers):
      1. Below prune watermark -> do nothing (preserve prefix KV-cache).
      2. Layer 2 (>= prune_ratio) -> backward-scan non-destructive tool output pruning.
      3. Layer 3 (still >= compact_ratio after pruning) -> non-destructive structured
         anchor compaction (keeps raw audit log intact while shrinking LLM input).
    """

    def __init__(
        self,
        sessions: SessionStore,
        *,
        context_window_tokens: int = 64000,
        trigger_ratio: float = 0.70,
        compact_ratio: float | None = None,
        protect_tokens: int | None = None,
        min_prune_savings: int = 200,
        max_compactions_per_run: int = 2,
        keep_recent: int = 6,
        summarizer: Callable[[str], str] | None = None,
    ) -> None:
        self.sessions = sessions
        self.compaction = SessionCompactionService(sessions, summarizer=summarizer)
        self.context_window_tokens = max(512, context_window_tokens)
        self.prune_ratio = min(0.90, max(0.1, trigger_ratio))
        self.compact_ratio = (
            min(0.95, max(self.prune_ratio, compact_ratio))
            if compact_ratio is not None
            else min(0.92, self.prune_ratio + 0.15)
        )
        # Default protection window scales sensibly with context window
        self.protect_tokens = (
            max(100, protect_tokens)
            if protect_tokens is not None
            else min(8000, max(250, int(self.context_window_tokens * 0.15)))
        )
        self.min_prune_savings = max(50, min_prune_savings)
        self.max_compactions_per_run = max(0, max_compactions_per_run)
        self.keep_recent = max(2, keep_recent)
        self.prunes_done = 0
        self.pruned_tool_outputs = 0
        self.tokens_saved_by_prune = 0
        self.compactions_done = 0
        self.last_estimated_tokens = 0
        self.events = get_runtime_event_broker()

    def before_run(self, session_id: str, request: str) -> None:
        self.prunes_done = 0
        self.pruned_tool_outputs = 0
        self.tokens_saved_by_prune = 0
        self.compactions_done = 0
        self.last_estimated_tokens = 0

    def before_llm(
        self,
        ctx: StepContext,
        prompt: list[str],
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> None:
        estimated = estimate_context_tokens(prompt, messages)
        self.last_estimated_tokens = estimated
        prune_threshold = int(self.context_window_tokens * self.prune_ratio)
        compact_threshold = int(self.context_window_tokens * self.compact_ratio)
        if estimated < prune_threshold:
            return

        # Layer 2: Zero-cost backward-scanning non-destructive tool output pruning
        prune_res = self.compaction.prune_tool_outputs(
            ctx.session_id,
            protect_tokens=self.protect_tokens,
            min_savings_tokens=self.min_prune_savings,
        )
        if prune_res.pruned_count > 0:
            self.prunes_done += 1
            self.pruned_tool_outputs += prune_res.pruned_count
            self.tokens_saved_by_prune += prune_res.saved_tokens
            reloaded = self.sessions.load_record(ctx.session_id)
            messages[:] = message_to_chat_records(reloaded.messages)
            estimated = estimate_context_tokens(prompt, messages)
            self.last_estimated_tokens = estimated
            self.events.publish(
                "session.pruned",
                session_id=ctx.session_id,
                tier="layer2_tool_prune",
                pruned_count=prune_res.pruned_count,
                saved_tokens=prune_res.saved_tokens,
                remaining_tokens=estimated,
            )

        # Layer 3: Escalate to non-destructive structured anchor compaction ONLY if still above compact_threshold
        if estimated < compact_threshold or self.compactions_done >= self.max_compactions_per_run:
            return
        status = self.compaction.compact(
            ctx.session_id,
            auto=True,
            overflow=False,
            keep_recent=self.keep_recent,
            non_destructive=True,
        )
        if status == "continue":
            self.compactions_done += 1
            reloaded = self.sessions.load_record(ctx.session_id)
            messages[:] = message_to_chat_records(reloaded.messages)
            self.last_estimated_tokens = estimate_context_tokens(prompt, messages)
            self.events.publish(
                "session.compacted",
                session_id=ctx.session_id,
                tier="layer3_structured_anchor",
                reason="proactive_budget",
                estimated_tokens=self.last_estimated_tokens,
                threshold=compact_threshold,
                count=self.compactions_done,
            )


__all__ = [
    "ContextBudgetHook",
    "PRUNE_EXEMPT_TOOLS",
    "PruneResult",
    "SessionCompactionService",
    "estimate_context_tokens",
    "estimate_text_tokens",
]

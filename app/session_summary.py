from __future__ import annotations

from collections import Counter

from app.message_v2 import AssistantMessage, Message, ToolPart, ToolStateCompleted, ToolStateError, UserMessage
from app.domain.session import SessionStore, SessionSummary, SessionUsage


class SessionSummaryService:
    def __init__(self, sessions: SessionStore) -> None:
        self.sessions = sessions

#统计一个 session 的概要信息，并把统计结果写回 session。
    def summarize(self, session_id: str) -> SessionSummary:
        messages = self.sessions.load_messages(session_id)
        files: set[str] = set()
        tool_calls = 0
        additions = 0
        deletions = 0
        diffs: list[dict[str, object]] = []

        for message in messages:
            if not isinstance(message, AssistantMessage):
                continue
            for part in message.parts:
                if not isinstance(part, ToolPart):
                    continue
                tool_calls += 1
                metadata = dict(part.metadata)
                path = metadata.get("path")
                if isinstance(path, str) and path:
                    files.add(path)
                if isinstance(part.state, ToolStateCompleted):
                    if part.tool in {"write_file", "apply_patch"}:
                        additions += 1
                    if part.tool == "preview_patch":
                        diffs.append(
                            {
                                "tool": part.tool,
                                "path": path,
                                "patch_id": metadata.get("patch_id"),
                            }
                        )
                elif isinstance(part.state, ToolStateError):
                    diffs.append({"tool": part.tool, "error": part.state.error})

        summary = SessionSummary(
            additions=additions,
            deletions=deletions,
            files=len(files),
            tool_calls=tool_calls,
            diffs=diffs[:20],
        )
        self.sessions.set_summary(session_id, summary)
        self._summarize_session_usage(session_id, messages)
        self._summarize_latest_user_message(session_id, messages)
        return summary

#统计一个 session 里所有 assistant 回复的用量信息，并保存到 record.info.usage
    def _summarize_session_usage(self, session_id: str, messages: list[Message]) -> None:
        input_tokens = 0
        output_tokens = 0
        total_tokens = 0
        latency_ms = 0
        estimated_cost_usd = 0.0
        models: list[str] = []
        providers: list[str] = []
        calls = 0

        for message in messages:
            if not isinstance(message, AssistantMessage):
                continue
            if message.tokens or message.cost or message.latency_ms:
                calls += 1
            input_tokens += int(message.tokens.get("input_tokens", 0) or 0)
            output_tokens += int(message.tokens.get("output_tokens", 0) or 0)
            total_tokens += int(message.tokens.get("total_tokens", 0) or 0)
            latency_ms += int(message.latency_ms or 0)
            estimated_cost_usd += float(message.cost or 0.0)

            model_name = message.tokens.get("model_name")
            if isinstance(model_name, str) and model_name and model_name not in models:
                models.append(model_name)
            provider = message.tokens.get("provider_family")
            if isinstance(provider, str) and provider and provider not in providers:
                providers.append(provider)

        record = self.sessions.load_record(session_id)
        record.info.usage = SessionUsage(
            calls=calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            latency_ms=latency_ms,
            estimated_cost_usd=round(estimated_cost_usd, 8),
            models=models,
            providers=providers,
        )
        self.sessions.save_record(session_id, record)

#给最新一条用户消息生成一个摘要，并把这个摘要写回 session。
    def _summarize_latest_user_message(self, session_id: str, messages: list[Message]) -> None:
        latest_user = next((message for message in reversed(messages) if isinstance(message, UserMessage)), None)
        if latest_user is None:
            return
        text = "\n".join(
            part.text
            for part in latest_user.parts
            if hasattr(part, "text")
        ).strip()
        tool_counts = Counter(
            part.tool
            for message in messages
            if isinstance(message, AssistantMessage)
            for part in message.parts
            if isinstance(part, ToolPart)
        )
        latest_user.summary = {
            "title": text.splitlines()[0][:120] if text else None,
            "body": text[:500] if text else None,
            "tool_counts": dict(tool_counts),
        }
        self.sessions.update_message(session_id, latest_user)

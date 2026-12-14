from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from app.agents import get_agent_profile
from app.config import AgentConfig
from app.domain.observability import TraceHook
from app.domain.provider import LLMClient
from app.domain.runtime.budget import TokenBudget
from app.domain.runtime.hooks import RuntimeHook
from app.domain.runtime.processor import SessionProcessor
from app.domain.session import SessionInfo, SessionStore, build_session_store
from app.domain.tool import ToolRegistry
from app.session_compaction import ContextBudgetHook


class CodingAgent:
    def __init__(
        self,
        config: AgentConfig,
        confirm_policy: str | None = None,
        confirm_callback: Callable[[str], bool] | None = None,
        session_mode: Literal["build", "plan"] | None = None,
        hooks: list[RuntimeHook] | None = None,
        llm: LLMClient | None = None,
        token_budget: TokenBudget | None = None,
    ) -> None:
        self.config = config
        self.session_mode = session_mode
        self._injected_token_budget = token_budget
        self.active_token_budget = token_budget if token_budget is not None else (
            TokenBudget(config.max_total_tokens) if config.max_total_tokens > 0 else None
        )
        self.agent_profile = get_agent_profile(config, config.agent_name)
        self.tools = ToolRegistry(
            config,
            confirm_policy=confirm_policy,
            confirm_callback=confirm_callback,
            session_mode="build" if session_mode is None else session_mode,
        )
        self.tools.agent_profile = self.agent_profile
        self.llm = llm if llm is not None else LLMClient(config)
        self.sessions = build_session_store(
            config.resolved_session_dir,
            workspace=config.resolved_workspace,
            backend=config.storage_backend,
        )
        self.hooks: list[RuntimeHook] = list(hooks or [])
        if config.enable_context_compaction and not any(isinstance(h, ContextBudgetHook) for h in self.hooks):
            self.hooks.append(
                ContextBudgetHook(
                    self.sessions,
                    context_window_tokens=config.context_window_tokens,
                    trigger_ratio=config.compaction_trigger_ratio,
                    max_compactions_per_run=config.max_compactions_per_run,
                )
            )
        if not any(isinstance(h, TraceHook) for h in self.hooks):
            self.hooks.append(TraceHook(trace_dir=config.resolved_session_dir / "traces"))
        self.processor = SessionProcessor(
            config,
            self.llm,
            self.tools,
            self.sessions,
            self.agent_profile,
            hooks=self.hooks,
            max_parallel_tools=config.max_parallel_tools,
            token_budget=self.active_token_budget,
        )

#执行一次 agent 请求。
    def run(
        self,
        request: str,
        session_id: str = "default",
        stream: bool | None = None,
        on_text_delta: Callable[[str], None] | None = None,
    ) -> str:
        record = self.sessions.load_record(session_id)
        previous_mode = record.info.mode if record.info.mode in {"build", "plan"} else "build"
        active_mode = self.session_mode or previous_mode
        record.info.mode = active_mode
        record.info.agent_name = self.agent_profile.name
        use_stream = self.config.stream_output if stream is None else stream
        self.sessions.save_record(session_id, record)
        self.tools.session_mode = active_mode
        self.tools.tools_locked = False
        self.tools.agent_profile = self.agent_profile
        self.active_token_budget = (
            self._injected_token_budget
            if self._injected_token_budget is not None
            else (TokenBudget(self.config.max_total_tokens) if self.config.max_total_tokens > 0 else None)
        )
        self.processor = SessionProcessor(
            self.config,
            self.llm,
            self.tools,
            self.sessions,
            self.agent_profile,
            hooks=self.hooks,
            max_parallel_tools=self.config.max_parallel_tools,
            token_budget=self.active_token_budget,
        )
        return self.processor.run(
            request=request,
            session_id=session_id,
            previous_mode=previous_mode,
            active_mode=active_mode,
            stream=use_stream,
            on_text_delta=on_text_delta,
        )

    def clear_session(self, session_id: str) -> None:
        self.sessions.clear(session_id)

    def request_abort(self, session_id: str) -> SessionInfo:
        return self.sessions.request_abort(session_id)

    def fork_session(
        self,
        source_session_id: str,
        target_session_id: str,
        *,
        title: str | None = None,
        include_messages: bool = True,
    ):
        return self.sessions.fork_session(
            source_session_id,
            target_session_id,
            title=title,
            include_messages=include_messages,
        )

    def prepare_retry(self, session_id: str) -> str:
        return self.sessions.prepare_retry(session_id)

    def get_session_info(self, session_id: str) -> SessionInfo:
        return self.sessions.load_record(session_id).info

    def get_runtime_stats(self) -> dict[str, object]:
        stats: dict[str, object] = {
            "prunes_done": 0,
            "pruned_tool_outputs": 0,
            "tokens_saved_by_prune": 0,
            "compactions_done": 0,
            "trace_metrics": {},
        }
        for hook in self.hooks:
            if isinstance(hook, ContextBudgetHook):
                stats["prunes_done"] = hook.prunes_done
                stats["pruned_tool_outputs"] = hook.pruned_tool_outputs
                stats["tokens_saved_by_prune"] = hook.tokens_saved_by_prune
                stats["compactions_done"] = hook.compactions_done
            elif isinstance(hook, TraceHook):
                stats["trace_metrics"] = dict(hook.metrics)
        if self.active_token_budget is not None:
            stats["token_budget"] = self.active_token_budget.snapshot()
        return stats


__all__ = ["CodingAgent", "LLMClient"]     

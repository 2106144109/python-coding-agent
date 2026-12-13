from __future__ import annotations

import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from app.config import ToolResult
from app.domain.runtime.hooks import RuntimeHook, StepContext, ToolCallRequest
from app.message_v2 import utc_now_iso

SpanKind = Literal["run", "step", "llm_call", "tool_call", "error"]


class TraceSpan(BaseModel):
    trace_id: str
    span_id: str = Field(default_factory=lambda: f"span_{uuid.uuid4().hex[:12]}")
    parent_span_id: str | None = None
    session_id: str
    kind: SpanKind
    name: str
    started_at: str = Field(default_factory=utc_now_iso)
    ended_at: str = Field(default_factory=utc_now_iso)
    duration_ms: int = 0
    status: str = "ok"
    attributes: dict[str, Any] = Field(default_factory=dict)


class TraceExporter(Protocol):
    def export(self, span: TraceSpan) -> None: ...


class JsonlTraceExporter:
    """Thread-safe local JSONL trace exporter (zero external dependencies)."""

    def __init__(self, trace_dir: Path) -> None:
        self.trace_dir = trace_dir
        self._lock = threading.Lock()

    def path_for(self, session_id: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in (session_id or "default"))
        return self.trace_dir / f"{safe}.jsonl"

    def export(self, span: TraceSpan) -> None:
        with self._lock:
            self.trace_dir.mkdir(parents=True, exist_ok=True)
            path = self.path_for(span.session_id)
            with path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(span.model_dump_json() + "\n")


class LangFuseTraceExporter:
    """Optional LangFuse exporter that degrades silently when unconfigured.

    Activates only when `langfuse` is installed AND `LANGFUSE_PUBLIC_KEY` /
    `LANGFUSE_SECRET_KEY` are present in the environment.
    """

    def __init__(self) -> None:
        self._client: Any = None
        if os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"):
            try:
                from langfuse import Langfuse  # type: ignore[import-not-found]

                self._client = Langfuse()
            except Exception:
                self._client = None

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def export(self, span: TraceSpan) -> None:
        if self._client is None:
            return
        try:
            trace = self._client.trace(id=span.trace_id, session_id=span.session_id, name="coding-agent-run")
            if span.kind == "llm_call":
                trace.generation(
                    id=span.span_id,
                    name=span.name,
                    model=span.attributes.get("model_name"),
                    usage={
                        "input": span.attributes.get("input_tokens", 0),
                        "output": span.attributes.get("output_tokens", 0),
                        "total": span.attributes.get("total_tokens", 0),
                    },
                    metadata=span.attributes,
                )
            else:
                trace.span(
                    id=span.span_id,
                    name=span.name,
                    status_message=span.status,
                    metadata=span.attributes,
                )
        except Exception:
            return


class TraceHook(RuntimeHook):
    """Production RuntimeHook recording end-to-end spans across an agent run.

    Plugs cleanly into SessionProcessor via RuntimeHook without touching
    core orchestration logic. Emits spans to local JSONL and optionally LangFuse.
    """

    def __init__(
        self,
        exporters: list[TraceExporter] | None = None,
        *,
        trace_dir: Path | None = None,
        enable_langfuse: bool = True,
    ) -> None:
        resolved: list[TraceExporter] = list(exporters or [])
        if trace_dir is not None:
            resolved.append(JsonlTraceExporter(trace_dir))
        if enable_langfuse:
            lf = LangFuseTraceExporter()
            if lf.enabled:
                resolved.append(lf)
        self.exporters = resolved
        self._lock = threading.Lock()
        self.trace_id: str = ""
        self.run_span_id: str | None = None
        self._run_started_at: str = ""
        self._run_t0: float = 0.0
        self._llm_starts: dict[int, tuple[str, float]] = {}
        self._tool_starts: dict[str, tuple[str, float]] = {}
        self.spans: list[TraceSpan] = []
        self.metrics: dict[str, Any] = {}

    def before_run(self, session_id: str, request: str) -> None:
        with self._lock:
            self.trace_id = f"trace_{uuid.uuid4().hex[:12]}"
            self.run_span_id = f"span_{uuid.uuid4().hex[:12]}"
            self._run_started_at = utc_now_iso()
            self._run_t0 = time.perf_counter()
            self._llm_starts.clear()
            self._tool_starts.clear()
            self.spans = []
            self.metrics = {
                "session_id": session_id,
                "request_preview": request[:200],
                "steps": 0,
                "llm_calls": 0,
                "tool_calls": 0,
                "failed_tool_calls": 0,
                "skipped_tool_calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "estimated_cost_usd": 0.0,
                "retry_attempts": 0,
                "fallbacks": 0,
                "duration_ms": 0,
                "status": "running",
            }

    def before_step(self, ctx: StepContext) -> None:
        with self._lock:
            self.metrics["steps"] = max(int(self.metrics.get("steps", 0)), ctx.step + 1)

    def before_llm(
        self,
        ctx: StepContext,
        prompt: list[str],
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> None:
        with self._lock:
            self._llm_starts[ctx.step] = (utc_now_iso(), time.perf_counter())

    def after_llm(self, ctx: StepContext, reply: dict[str, object]) -> None:
        with self._lock:
            started_at, t0 = self._llm_starts.pop(ctx.step, (utc_now_iso(), time.perf_counter()))
            duration_ms = int((time.perf_counter() - t0) * 1000)
            usage = reply.get("usage", {})
            if not isinstance(usage, dict):
                usage = {}
            in_tok = int(usage.get("input_tokens", 0) or 0)
            out_tok = int(usage.get("output_tokens", 0) or 0)
            tot_tok = int(usage.get("total_tokens", in_tok + out_tok) or 0)
            cost = float(usage.get("estimated_cost_usd", 0.0) or 0.0)
            retries = int(usage.get("retry_attempts", 0) or 0)
            fallback_from = usage.get("fallback_from")

            self.metrics["llm_calls"] = int(self.metrics.get("llm_calls", 0)) + 1
            self.metrics["input_tokens"] = int(self.metrics.get("input_tokens", 0)) + in_tok
            self.metrics["output_tokens"] = int(self.metrics.get("output_tokens", 0)) + out_tok
            self.metrics["total_tokens"] = int(self.metrics.get("total_tokens", 0)) + tot_tok
            self.metrics["estimated_cost_usd"] = round(float(self.metrics.get("estimated_cost_usd", 0.0)) + cost, 8)
            self.metrics["retry_attempts"] = int(self.metrics.get("retry_attempts", 0)) + retries
            if fallback_from:
                self.metrics["fallbacks"] = int(self.metrics.get("fallbacks", 0)) + 1

            span = TraceSpan(
                trace_id=self.trace_id or f"trace_{ctx.session_id}",
                parent_span_id=self.run_span_id,
                session_id=ctx.session_id,
                kind="llm_call",
                name=f"llm.{usage.get('model_name', 'unknown')}",
                started_at=started_at,
                ended_at=utc_now_iso(),
                duration_ms=duration_ms,
                status="ok",
                attributes={
                    "step": ctx.step,
                    "mode": reply.get("mode", "final"),
                    "model_name": usage.get("model_name"),
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "total_tokens": tot_tok,
                    "estimated_cost_usd": cost,
                    "retry_attempts": retries,
                    "fallback_from": fallback_from,
                },
            )
            self._record_span(span)

    def before_tool(self, ctx: StepContext, call: ToolCallRequest) -> ToolResult | None:
        with self._lock:
            self._tool_starts[call.call_id] = (utc_now_iso(), time.perf_counter())
        return None

    def after_tool(self, ctx: StepContext, call: ToolCallRequest, result: ToolResult) -> None:
        with self._lock:
            started_at, t0 = self._tool_starts.pop(call.call_id, (utc_now_iso(), time.perf_counter()))
            duration_ms = int((time.perf_counter() - t0) * 1000)
            skipped = bool(result.metadata.get("skipped"))
            self.metrics["tool_calls"] = int(self.metrics.get("tool_calls", 0)) + 1
            if skipped:
                self.metrics["skipped_tool_calls"] = int(self.metrics.get("skipped_tool_calls", 0)) + 1
            elif not result.ok:
                self.metrics["failed_tool_calls"] = int(self.metrics.get("failed_tool_calls", 0)) + 1

            status = "skipped" if skipped else ("ok" if result.ok else "error")
            span = TraceSpan(
                trace_id=self.trace_id or f"trace_{ctx.session_id}",
                parent_span_id=self.run_span_id,
                session_id=ctx.session_id,
                kind="tool_call",
                name=f"tool.{call.tool_name}",
                started_at=started_at,
                ended_at=utc_now_iso(),
                duration_ms=duration_ms,
                status=status,
                attributes={
                    "step": ctx.step,
                    "call_id": call.call_id,
                    "tool": call.tool_name,
                    "ok": result.ok,
                    "skipped": skipped,
                    "output_chars": len(result.content),
                    "error_preview": "" if result.ok else result.content[:200],
                },
            )
            self._record_span(span)

    def on_error(self, ctx: StepContext, error: Exception) -> None:
        with self._lock:
            span = TraceSpan(
                trace_id=self.trace_id or f"trace_{ctx.session_id}",
                parent_span_id=self.run_span_id,
                session_id=ctx.session_id,
                kind="error",
                name=f"error.{type(error).__name__}",
                started_at=utc_now_iso(),
                ended_at=utc_now_iso(),
                duration_ms=0,
                status="error",
                attributes={"step": ctx.step, "error": str(error)[:400]},
            )
            self._record_span(span)

    def after_run(self, session_id: str, final_output: str, status: str) -> None:
        with self._lock:
            duration_ms = int((time.perf_counter() - self._run_t0) * 1000) if self._run_t0 else 0
            self.metrics["duration_ms"] = duration_ms
            self.metrics["status"] = status
            span = TraceSpan(
                trace_id=self.trace_id or f"trace_{session_id}",
                span_id=self.run_span_id or f"span_{uuid.uuid4().hex[:12]}",
                parent_span_id=None,
                session_id=session_id,
                kind="run",
                name="agent.run",
                started_at=self._run_started_at or utc_now_iso(),
                ended_at=utc_now_iso(),
                duration_ms=duration_ms,
                status=status,
                attributes=dict(self.metrics),
            )
            self._record_span(span)

    def _record_span(self, span: TraceSpan) -> None:
        self.spans.append(span)
        for exporter in self.exporters:
            try:
                exporter.export(span)
            except Exception:
                continue


__all__ = [
    "JsonlTraceExporter",
    "LangFuseTraceExporter",
    "TraceExporter",
    "TraceHook",
    "TraceSpan",
]

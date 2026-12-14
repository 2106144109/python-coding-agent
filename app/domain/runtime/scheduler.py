from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from app.config import ToolResult
from app.domain.runtime.hooks import ToolCallRequest


@dataclass(frozen=True)
class ExecutionWave:
    """A batch of tool calls scheduled together.

    - parallel=True: consecutive concurrency-safe (read-only) tool calls run concurrently.
    - parallel=False: a single stateful/mutating tool call acting as a serial barrier.
    """

    calls: list[ToolCallRequest]
    parallel: bool


def partition_waves(
    calls: list[ToolCallRequest],
    is_concurrency_safe: Callable[[str], bool],
) -> list[ExecutionWave]:
    """Partition tool calls into execution waves while preserving model order.

    Waves execute strictly serially with respect to each other; calls inside a
    parallel wave execute concurrently and their results are collected in order.
    """
    waves: list[ExecutionWave] = []
    read_batch: list[ToolCallRequest] = []

    def _flush_reads() -> None:
        nonlocal read_batch
        if read_batch:
            waves.append(ExecutionWave(calls=read_batch, parallel=len(read_batch) > 1))
            read_batch = []

    for call in calls:
        if is_concurrency_safe(call.tool_name):
            read_batch.append(call)
        else:
            _flush_reads()
            waves.append(ExecutionWave(calls=[call], parallel=False))

    _flush_reads()
    return waves


def execute_waves(
    waves: list[ExecutionWave],
    executor_fn: Callable[[ToolCallRequest], ToolResult],
    *,
    max_workers: int = 4,
    should_short_circuit: Callable[[ToolCallRequest, ToolResult], str | None] | None = None,
) -> list[tuple[ToolCallRequest, ToolResult]]:
    """Execute waves in order, returning a 1:1 result for every ToolCallRequest.

    If `should_short_circuit` returns a non-empty skip reason after any call,
    all remaining waves are skipped and still populated with a ToolResult(ok=False)
    so the LLM protocol invariant (1 tool result per tool_call_id) is never violated.
    """
    results: list[tuple[ToolCallRequest, ToolResult]] = []
    skip_reason: str | None = None

    for wave in waves:
        if skip_reason is not None:
            for call in wave.calls:
                results.append(
                    (
                        call,
                        ToolResult(
                            tool=call.tool_name,
                            ok=False,
                            content=skip_reason,
                            metadata={"skipped": True},
                        ),
                    )
                )
            continue

        if wave.parallel and len(wave.calls) > 1 and max_workers > 1:
            workers = max(1, min(max_workers, len(wave.calls)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(executor_fn, call) for call in wave.calls]
                wave_results = [(call, future.result()) for call, future in zip(wave.calls, futures)]
            for call, tool_result in wave_results:
                results.append((call, tool_result))
                if skip_reason is None and should_short_circuit is not None:
                    skip_reason = should_short_circuit(call, tool_result)
        else:
            for call in wave.calls:
                if skip_reason is not None:
                    results.append(
                        (
                            call,
                            ToolResult(
                                tool=call.tool_name,
                                ok=False,
                                content=skip_reason,
                                metadata={"skipped": True},
                            ),
                        )
                    )
                    continue
                tool_result = executor_fn(call)
                results.append((call, tool_result))
                if should_short_circuit is not None:
                    skip_reason = should_short_circuit(call, tool_result)

    return results

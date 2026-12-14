from __future__ import annotations

import threading
from typing import Any


class TokenBudget:
    """Thread-safe cumulative token budget shared across a primary agent and subagents."""

    def __init__(self, max_total_tokens: int = 0) -> None:
        self.max_total_tokens = max(0, int(max_total_tokens))
        self._lock = threading.Lock()
        self.input_tokens = 0
        self.output_tokens = 0
        self.total_tokens = 0
        self.calls = 0

    @property
    def enabled(self) -> bool:
        return self.max_total_tokens > 0

    @property
    def exhausted(self) -> bool:
        if not self.enabled:
            return False
        with self._lock:
            return self.total_tokens >= self.max_total_tokens

    @property
    def remaining(self) -> int | None:
        if not self.enabled:
            return None
        with self._lock:
            return max(0, self.max_total_tokens - self.total_tokens)

    def record(
        self,
        input_tokens: int = 0,
        output_tokens: int = 0,
        total_tokens: int = 0,
    ) -> int:
        inc_in = max(0, int(input_tokens or 0))
        inc_out = max(0, int(output_tokens or 0))
        inc_tot = max(0, int(total_tokens or 0)) or (inc_in + inc_out)
        with self._lock:
            self.input_tokens += inc_in
            self.output_tokens += inc_out
            self.total_tokens += inc_tot
            self.calls += 1
            return self.total_tokens

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            remaining = max(0, self.max_total_tokens - self.total_tokens) if self.max_total_tokens > 0 else None
            return {
                "max_total_tokens": self.max_total_tokens,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "total_tokens": self.total_tokens,
                "remaining_tokens": remaining,
                "calls": self.calls,
                "exhausted": self.max_total_tokens > 0 and self.total_tokens >= self.max_total_tokens,
            }

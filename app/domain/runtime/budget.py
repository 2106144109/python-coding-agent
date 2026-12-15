from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class BudgetReservation:
    """Active pre-call reservation held while an LLM request is in flight."""

    reservation_id: str
    reserved_tokens: int
    estimated_input_tokens: int
    max_output_tokens: int | None
    role: str = "primary"


class TokenBudget:
    """Thread-safe cumulative token, step, and cost budget shared across primary & subagents.

    Supports atomic pre-call reservations so concurrent callers (e.g. parent + subagents
    or parallel verification branches) can never double-spend remaining token/step budget.
    """

    def __init__(
        self,
        max_total_tokens: int = 0,
        *,
        max_total_steps: int = 0,
        max_output_tokens_per_call: int = 0,
        min_output_tokens: int = 256,
    ) -> None:
        self.max_total_tokens = max(0, int(max_total_tokens))
        self.max_total_steps = max(0, int(max_total_steps))
        self.max_output_tokens_per_call = max(0, int(max_output_tokens_per_call))
        self.min_output_tokens = max(1, int(min_output_tokens))
        self._lock = threading.Lock()
        self.input_tokens = 0
        self.output_tokens = 0
        self.total_tokens = 0
        self.calls = 0
        self.steps = 0
        self.estimated_cost_usd = 0.0
        self._active_reservations: dict[str, int] = {}
        self._by_role: dict[str, dict[str, Any]] = {}

    @property
    def enabled(self) -> bool:
        return self.max_total_tokens > 0 or self.max_total_steps > 0

    @property
    def token_limit_enabled(self) -> bool:
        return self.max_total_tokens > 0

    @property
    def reserved_tokens(self) -> int:
        with self._lock:
            return sum(self._active_reservations.values())

    @property
    def active_reservation_count(self) -> int:
        with self._lock:
            return len(self._active_reservations)

    @property
    def exhausted(self) -> bool:
        with self._lock:
            if self.max_total_tokens > 0 and (self.total_tokens + sum(self._active_reservations.values())) >= self.max_total_tokens:
                return True
            if self.max_total_steps > 0 and (self.steps + len(self._active_reservations)) >= self.max_total_steps:
                return True
            return False

    @property
    def remaining(self) -> int | None:
        if self.max_total_tokens <= 0:
            return None
        with self._lock:
            return max(0, self.max_total_tokens - self.total_tokens - sum(self._active_reservations.values()))

    @property
    def remaining_steps(self) -> int | None:
        if self.max_total_steps <= 0:
            return None
        with self._lock:
            return max(0, self.max_total_steps - self.steps - len(self._active_reservations))

    def reserve(
        self,
        estimated_input_tokens: int,
        *,
        requested_max_tokens: int | None = None,
        min_output_tokens: int | None = None,
        role: str = "primary",
    ) -> BudgetReservation | None:
        """Atomically reserve budget before an LLM call.

        Returns a BudgetReservation with clamped `max_output_tokens`, or None if
        remaining tokens or steps are insufficient to execute safely.
        """
        est_in = max(0, int(estimated_input_tokens or 0))
        floor_out = self.min_output_tokens if min_output_tokens is None else max(1, int(min_output_tokens))
        req_out = int(requested_max_tokens) if (requested_max_tokens is not None and int(requested_max_tokens) > 0) else None

        with self._lock:
            if self.max_total_steps > 0 and (self.steps + len(self._active_reservations)) >= self.max_total_steps:
                return None

            allowed_out: int | None = req_out
            if self.max_output_tokens_per_call > 0:
                allowed_out = (
                    min(allowed_out, self.max_output_tokens_per_call)
                    if allowed_out is not None
                    else self.max_output_tokens_per_call
                )

            reserved_amount = 0
            if self.max_total_tokens > 0:
                available = self.max_total_tokens - self.total_tokens - sum(self._active_reservations.values())
                headroom_for_output = available - est_in
                if available <= 0 or headroom_for_output < floor_out:
                    return None
                allowed_out = (
                    min(allowed_out, headroom_for_output)
                    if allowed_out is not None
                    else headroom_for_output
                )
                if allowed_out < floor_out:
                    return None
                reserved_amount = est_in + allowed_out

            res_id = f"res_{uuid.uuid4().hex[:12]}"
            self._active_reservations[res_id] = reserved_amount
            return BudgetReservation(
                reservation_id=res_id,
                reserved_tokens=reserved_amount,
                estimated_input_tokens=est_in,
                max_output_tokens=allowed_out,
                role=role,
            )

    def release(self, reservation: BudgetReservation | None) -> None:
        """Release an unused reservation (e.g. when an LLM call raises an exception)."""
        if reservation is None:
            return
        with self._lock:
            self._active_reservations.pop(reservation.reservation_id, None)

    def commit(
        self,
        reservation: BudgetReservation | None,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        total_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        count_step: bool = True,
        role: str | None = None,
    ) -> int:
        """Release any held reservation and commit actual LLM usage atomically."""
        inc_in = max(0, int(input_tokens or 0))
        inc_out = max(0, int(output_tokens or 0))
        inc_tot = max(0, int(total_tokens or 0)) or (inc_in + inc_out)
        inc_cost = max(0.0, float(estimated_cost_usd or 0.0))
        eff_role = role or (reservation.role if reservation is not None else "primary")

        with self._lock:
            if reservation is not None:
                self._active_reservations.pop(reservation.reservation_id, None)
            self.input_tokens += inc_in
            self.output_tokens += inc_out
            self.total_tokens += inc_tot
            self.estimated_cost_usd = round(self.estimated_cost_usd + inc_cost, 10)
            self.calls += 1
            if count_step:
                self.steps += 1
            bucket = self._by_role.setdefault(
                eff_role,
                {"calls": 0, "steps": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "estimated_cost_usd": 0.0},
            )
            bucket["calls"] += 1
            if count_step:
                bucket["steps"] += 1
            bucket["input_tokens"] += inc_in
            bucket["output_tokens"] += inc_out
            bucket["total_tokens"] += inc_tot
            bucket["estimated_cost_usd"] = round(bucket["estimated_cost_usd"] + inc_cost, 10)
            return self.total_tokens

    def record(
        self,
        input_tokens: int = 0,
        output_tokens: int = 0,
        total_tokens: int = 0,
        *,
        estimated_cost_usd: float = 0.0,
        count_step: bool = True,
        role: str = "primary",
    ) -> int:
        return self.commit(
            None,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            estimated_cost_usd=estimated_cost_usd,
            count_step=count_step,
            role=role,
        )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            reserved = sum(self._active_reservations.values())
            rem_tok = max(0, self.max_total_tokens - self.total_tokens - reserved) if self.max_total_tokens > 0 else None
            rem_steps = (
                max(0, self.max_total_steps - self.steps - len(self._active_reservations))
                if self.max_total_steps > 0
                else None
            )
            exhausted = (
                (self.max_total_tokens > 0 and (self.total_tokens + reserved) >= self.max_total_tokens)
                or (self.max_total_steps > 0 and (self.steps + len(self._active_reservations)) >= self.max_total_steps)
            )
            return {
                "max_total_tokens": self.max_total_tokens,
                "max_total_steps": self.max_total_steps,
                "max_output_tokens_per_call": self.max_output_tokens_per_call,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "total_tokens": self.total_tokens,
                "reserved_tokens": reserved,
                "remaining_tokens": rem_tok,
                "calls": self.calls,
                "steps": self.steps,
                "remaining_steps": rem_steps,
                "estimated_cost_usd": round(self.estimated_cost_usd, 8),
                "exhausted": exhausted,
                "by_role": {k: dict(v) for k, v in self._by_role.items()},
            }

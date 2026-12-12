"""Shared experiment budget ledger, per-trial cost/tool guards, and limit resolution."""
from __future__ import annotations

import threading
from typing import Optional

from .models import (
    BudgetExceededError,
    BudgetOptInError,
    Limits,
    Task,
    ToolBudgetExceeded,
    TrialLimitExceeded,
)


def _resolve_effective_limits(trial_limits: Limits, task: Task) -> Limits:
    """Merge caller-specified Limits overrides with per-task budget defaults."""
    raw_time = trial_limits.time_s if trial_limits.time_s is not None else task.budget.get("max_wall_seconds")
    raw_cost = trial_limits.cost_usd if trial_limits.cost_usd is not None else task.budget.get("max_model_cost_usd")
    raw_tools = (
        trial_limits.max_tool_calls if trial_limits.max_tool_calls is not None else task.budget.get("max_tool_calls")
    )
    raw_attempts = (
        trial_limits.max_attempts if trial_limits.max_attempts is not None else task.budget.get("max_attempts")
    )
    return Limits(
        time_s=None if raw_time is None else float(raw_time),
        tokens=None if trial_limits.tokens is None else int(trial_limits.tokens),
        cost_usd=None if raw_cost is None else float(raw_cost),
        steps=None if trial_limits.steps is None else int(trial_limits.steps),
        max_tool_calls=None if raw_tools is None else int(raw_tools),
        max_attempts=None if raw_attempts is None else int(raw_attempts),
    )


class _ExperimentBudget:
    """Thread-safe cumulative budget ledger shared across all trials in an experiment."""

    def __init__(self, total_budget_usd: Optional[float]):
        self.total_budget_usd = None if total_budget_usd is None else float(total_budget_usd)
        self._lock = threading.Lock()
        self._spent_usd = 0.0
        self._exhausted = False

    @property
    def spent_usd(self) -> float:
        with self._lock:
            return self._spent_usd

    @property
    def exhausted(self) -> bool:
        with self._lock:
            return self._exhausted

    def add_cost(self, cost_usd: float) -> float:
        amount = float(cost_usd)
        with self._lock:
            self._spent_usd += amount
            spent = self._spent_usd
            if self.total_budget_usd is not None:
                if spent > self.total_budget_usd:
                    self._exhausted = True
                    raise BudgetExceededError("Budget exceeded")
                if amount > 0.0 and spent >= self.total_budget_usd:
                    self._exhausted = True
            return spent


class BudgetGuard:
    """Enforces opt-in gating, shared USD budget, per-trial USD limits, and tool batch caps."""

    def __init__(
        self,
        total_budget_usd: Optional[float] = None,
        opt_in: bool = False,
        use_doubles: bool = True,
        max_tool_calls: Optional[int] = None,
        max_trial_cost_usd: Optional[float] = None,
        _shared_budget: Optional[_ExperimentBudget] = None,
    ):
        self._shared_budget = _shared_budget or _ExperimentBudget(total_budget_usd)
        self.total_budget_usd = self._shared_budget.total_budget_usd
        self.opt_in = opt_in
        self.use_doubles = use_doubles
        self.max_tool_calls = max_tool_calls
        self.max_trial_cost_usd = None if max_trial_cost_usd is None else float(max_trial_cost_usd)
        self.trial_spent_usd = 0.0
        self.attempted_tool_calls = 0
        self.executed_tool_calls = 0

    @property
    def spent_usd(self) -> float:
        return self._shared_budget.spent_usd

    @property
    def exhausted(self) -> bool:
        return self._shared_budget.exhausted

    def check_real_run(self) -> None:
        if self.use_doubles:
            return
        if not self.opt_in:
            raise BudgetOptInError("Real runs require explicit opt-in")
        if self.total_budget_usd is None:
            raise BudgetOptInError("Real runs require a stated budget")

    def add_cost(self, cost_usd: float) -> None:
        amount = float(cost_usd)
        self.trial_spent_usd += amount
        self._shared_budget.add_cost(amount)
        if self.max_trial_cost_usd is not None and self.trial_spent_usd > self.max_trial_cost_usd:
            raise TrialLimitExceeded(
                f"Per-trial cost limit {self.max_trial_cost_usd} USD exceeded ({self.trial_spent_usd:.6f} USD)"
            )

    def propose_batch(self, batch_size: int) -> None:
        """Count every proposed call in a batch and reject the entire batch on overrun."""
        if batch_size < 0:
            raise ValueError("batch_size must be non-negative")
        self.attempted_tool_calls += batch_size
        if self.max_tool_calls is not None and self.attempted_tool_calls > self.max_tool_calls:
            raise ToolBudgetExceeded(
                f"Tool batch of {batch_size} pushed attempted calls to {self.attempted_tool_calls} > {self.max_tool_calls}"
            )

    def record_executed(self, count: int = 1) -> None:
        self.executed_tool_calls += count

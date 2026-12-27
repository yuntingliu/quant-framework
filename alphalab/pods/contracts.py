"""Shared value objects for the Pod Shop."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

TRADING_DAYS = 252
STAMP_DUTY_CUT = pd.Timestamp("2023-08-28")


@dataclass(frozen=True)
class CostModel:
    """Cost of trading, as a share of the traded value.

    Stamp duty is paid only by the seller. China halved it on 28 August 2023.
    """

    commission: float = 0.00025
    slippage: float = 0.0010
    stamp_duty_before: float = 0.0010
    stamp_duty_after: float = 0.0005

    def rates(self, day: pd.Timestamp) -> tuple[float, float]:
        """Return the (buy, sell) cost rates in force on ``day``."""

        base = self.commission + self.slippage
        duty = self.stamp_duty_after if day >= STAMP_DUTY_CUT else self.stamp_duty_before
        return base, base + duty


FREE = CostModel(0.0, 0.0, 0.0, 0.0)


@dataclass(frozen=True)
class DeskRules:
    """Every number the central desk uses. Nothing is learned from real pod results."""

    review_sessions: int = 21
    lookback: int = 504
    min_history: int = 126
    prior_skill: float = 0.5
    conviction: float = 1.0
    copycat_correlation: float = 0.70
    warn_drawdown: float = 1.0
    cut_drawdown: float = 1.5
    bench_reviews: int = 6
    max_share: float = 0.25

    def __post_init__(self) -> None:
        if min(self.review_sessions, self.lookback, self.min_history, self.bench_reviews) < 1:
            raise ValueError("review, lookback, history and bench lengths must be at least 1")
        if self.min_history > self.lookback:
            raise ValueError("min_history cannot exceed lookback")
        if self.prior_skill <= 0 or self.conviction < 0:
            raise ValueError("prior_skill must be positive and conviction non-negative")
        if not 0 < self.copycat_correlation <= 1:
            raise ValueError("copycat_correlation must be in (0, 1]")
        if not 0 < self.warn_drawdown <= self.cut_drawdown:
            raise ValueError("drawdown limits must satisfy 0 < warn <= cut")
        if not 0 < self.max_share <= 1:
            raise ValueError("max_share must be in (0, 1]")


__all__ = ["CostModel", "DeskRules", "FREE", "STAMP_DUTY_CUT", "TRADING_DAYS"]

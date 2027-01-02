"""Run the real pods as one fund under different ways of sharing out the money."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from .book import BookResult, market_returns, run_alone, run_book
from .contracts import TRADING_DAYS, CostModel, DeskRules
from .desk import STATUS_NAMES, DeskState, review
from .market import Market
from .planted import POLICIES


@dataclass(frozen=True)
class PodDecisions:
    """What every pod asked for at each weekly decision."""

    pods: tuple[str, ...]
    days: pd.DatetimeIndex
    targets: np.ndarray

    def positions(self, market: Market) -> np.ndarray:
        return np.array([market.position(day) for day in self.days])

    def keep(self, names: Sequence[str]) -> PodDecisions:
        index = [self.pods.index(name) for name in names]
        return PodDecisions(tuple(names), self.days, self.targets[:, index])


def review_points(days: pd.DatetimeIndex) -> np.ndarray:
    """The last weekly decision of each month is also a desk review."""

    series = pd.Series(range(len(days)), index=days)
    return series.groupby(days.to_period("M")).max().to_numpy()


def desk_shares(active: pd.DataFrame, decisions: PodDecisions, market: Market, policy: str,
                rules: DeskRules) -> tuple[np.ndarray, list[dict[str, Any]]]:
    """Fund shares at every weekly decision; ``nan`` where the desk did not meet."""

    count = len(decisions.pods)
    shares = np.full((len(decisions.days), count), np.nan)
    shares[0] = 1.0 / count
    values = active.to_numpy()[None]
    state = DeskState.fresh(1, count)
    log = []
    positions = decisions.positions(market)
    for number, k in enumerate(review_points(decisions.days)):
        # Everything up to and including the decision close, and nothing later.
        known = values[:, : positions[k] + 1]
        if policy == "desk":
            verdict = review(known, number, state, rules)
            shares[k] = verdict.shares[0]
            log.append({
                "date": f"{decisions.days[k]:%Y-%m-%d}",
                "pods": [{
                    "pod": pod, "share": float(verdict.shares[0, p]),
                    "measured_skill": float(verdict.measured[0, p]),
                    "doubted_skill": float(verdict.skill[0, p]),
                    "drawdown": float(verdict.drawdown[0, p]),
                    "seat_size": int(verdict.seats[0, p]),
                    "status": STATUS_NAMES[int(verdict.status[0, p])],
                } for p, pod in enumerate(decisions.pods)],
            })
        else:
            shares[k] = POLICIES[policy](known, number, state, rules)[0]
    return shares, log


@dataclass(frozen=True)
class FundRun:
    alone: pd.DataFrame
    market: pd.Series
    books: Mapping[str, BookResult]
    shares: Mapping[str, np.ndarray]
    log: list[dict[str, Any]]

    @property
    def active(self) -> pd.DataFrame:
        return self.alone.sub(self.market, axis=0)


def run_fund(market: Market, decisions: PodDecisions, rules: DeskRules, costs: CostModel,
             policies: Sequence[str] = ("equal", "calm", "chase", "desk"), *,
             record_trades: bool = False) -> FundRun:
    positions = decisions.positions(market)
    alone = run_alone(market, decisions.targets, positions, costs, decisions.pods)
    yardstick = market_returns(market)
    active = alone.sub(yardstick, axis=0)
    books, shares, log = {}, {}, []
    for policy in policies:
        shares[policy], entries = desk_shares(active, decisions, market, policy, rules)
        log = entries or log
        books[policy] = run_book(market, decisions.targets, shares[policy], positions, costs,
                                 pods=decisions.pods,
                                 record_trades=record_trades and policy == "desk")
    books["separate"] = run_book(market, decisions.targets, shares["equal"], positions, costs,
                                 pods=decisions.pods, crossing=False)
    return FundRun(alone, yardstick, books, shares, log)


def performance(returns: pd.Series, yardstick: pd.Series) -> dict[str, float]:
    years = len(returns) / TRADING_DAYS
    equity = np.r_[1.0, (1 + returns.to_numpy()).cumprod()]
    active = returns - yardstick
    swing = float(active.std(ddof=1) * np.sqrt(TRADING_DAYS))
    return {
        "annual_return": float(equity[-1] ** (1 / years) - 1),
        "volatility": float(returns.std(ddof=1) * np.sqrt(TRADING_DAYS)),
        "max_drawdown": float((1 - equity / np.maximum.accumulate(equity)).max()),
        "active_return": float(active.mean() * TRADING_DAYS),
        "active_volatility": swing,
        "skill": float(active.mean() * TRADING_DAYS / swing) if swing > 0 else 0.0,
    }


def paired_interval(first: pd.Series, second: pd.Series, *, draws: int = 5000, block: int = 21,
                    seed: int = 7) -> dict[str, float]:
    """Yearly return difference with a moving-block bootstrap interval on paired days."""

    gap = (first - second).to_numpy()
    rng = np.random.default_rng(seed)
    blocks = int(np.ceil(len(gap) / block))
    starts = rng.integers(0, len(gap) - block + 1, (draws, blocks))
    index = (starts[:, :, None] + np.arange(block)).reshape(draws, -1)[:, : len(gap)]
    means = gap[index].mean(axis=1) * TRADING_DAYS
    return {"gain": float(gap.mean() * TRADING_DAYS), "low": float(np.quantile(means, 0.025)),
            "high": float(np.quantile(means, 0.975)), "chance_positive": float((means > 0).mean())}


__all__ = ["FundRun", "PodDecisions", "desk_shares", "paired_interval", "performance",
           "review_points", "run_fund"]

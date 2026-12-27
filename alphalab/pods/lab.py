"""The lie detector: fake pods with known skill, trading real prices through the real book.

A skilled fake pod is allowed a faint, controlled glimpse of next week's returns. That is
cheating, and it is the point: we know exactly who has skill, so we can mark the desk. These
pods exist only here and can never join the fund.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .contracts import CostModel, DeskRules
from .fund import FundRun, PodDecisions, performance, run_fund
from .library import HOLDINGS, INVESTED
from .market import Market, weekly_decisions

NAMES = ("Atlas", "Birch", "Cobalt", "Dune", "Ember", "Flint", "Grove", "Harbor")


@dataclass(frozen=True)
class LabSetup:
    pods: int = 8
    skilled: int = 3
    glimpse: float = 0.01
    memory: float = 0.95


@dataclass(frozen=True)
class LabFund:
    decisions: PodDecisions
    skilled: np.ndarray


def next_week(market: Market, positions: np.ndarray) -> np.ndarray:
    """Open-to-open return each decision would earn. Future data, for the lab only."""

    prices = pd.DataFrame(market.open).ffill().to_numpy()
    entry = positions + 1
    leave = np.r_[entry[1:], len(prices) - 1]
    return prices[leave] / prices[entry] - 1.0


def _standardise(values: np.ndarray) -> np.ndarray:
    ranks = np.argsort(np.argsort(values, axis=-1), axis=-1).astype(float)
    ranks -= ranks.mean(axis=-1, keepdims=True)
    return ranks / ranks.std(axis=-1, keepdims=True)


def make_fund(market: Market, seed: int, setup: LabSetup = LabSetup()) -> LabFund:
    rng = np.random.default_rng(seed)
    days = weekly_decisions(market.sessions)
    positions = np.array([market.position(day) for day in days])
    keep = positions + 1 < len(market.sessions)
    days, positions = days[keep], positions[keep]
    weeks, stocks = len(days), len(market.symbols)
    skilled = np.zeros(setup.pods, dtype=bool)
    skilled[rng.permutation(setup.pods)[: setup.skilled]] = True
    future = _standardise(np.nan_to_num(next_week(market, positions)))
    targets = np.zeros((weeks, setup.pods, stocks))
    live = np.isfinite(market.close[positions])
    for p in range(setup.pods):
        opinion = np.zeros((weeks, stocks))
        opinion[0] = rng.standard_normal(stocks)
        fresh = np.sqrt(1 - setup.memory**2)
        for k in range(1, weeks):
            opinion[k] = setup.memory * opinion[k - 1] + fresh * rng.standard_normal(stocks)
        if skilled[p]:
            opinion = np.sqrt(1 - setup.glimpse**2) * opinion + setup.glimpse * future
        ranked = np.argsort(np.where(live, -opinion, np.inf), axis=1)[:, :HOLDINGS]
        np.put_along_axis(targets[:, p], ranked, INVESTED / HOLDINGS, axis=1)
    return LabFund(PodDecisions(NAMES[: setup.pods], days, targets), skilled)


def mark_fund(market: Market, seed: int, rules: DeskRules, costs: CostModel,
              setup: LabSetup = LabSetup()) -> tuple[dict, FundRun, LabFund]:
    """One fund's result: did the money find the skill?"""

    drawn = make_fund(market, seed, setup)
    run = run_fund(market, drawn.decisions, rules, costs)
    active = run.active
    first_year = active.iloc[:252].mean().to_numpy()
    overall = active.mean().to_numpy()
    row = {
        "seed": seed,
        "best_after_one_year_is_skilled": bool(drawn.skilled[first_year.argmax()]),
        "best_overall_is_skilled": bool(drawn.skilled[overall.argmax()]),
        "skilled_pod_skill": float((active.mean() / active.std())[drawn.skilled].mean() * 252**0.5),
        "lucky_pod_skill": float((active.mean() / active.std())[~drawn.skilled].mean() * 252**0.5),
    }
    for policy, shares in run.shares.items():
        met = shares[np.isfinite(shares).all(axis=1)]
        row[f"{policy}_money_with_skill"] = float(met[-12:, drawn.skilled].sum(axis=1).mean())
    for policy, book in run.books.items():
        result = performance(book.returns, run.market)
        row[f"{policy}_active_return"] = result["active_return"]
        row[f"{policy}_skill"] = result["skill"]
    return row, run, drawn


__all__ = ["LabFund", "LabSetup", "NAMES", "make_fund", "mark_fund", "next_week"]

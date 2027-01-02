"""The hiring test for a new pod, including one an AI agent has just written.

The agent may propose any AlphaLab strategy. It cannot hire it: these fixed checks decide,
and passing only earns a place on the waiting list, never money.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from alphalab.dataio import DataEngine
from alphalab.strategy.engine import StrategyBacktestResult, run_strategy_backtest
from alphalab.strategy.repository import StrategyRepository

from .book import market_returns, run_alone
from .contracts import FREE, TRADING_DAYS, CostModel, DeskRules
from .market import Market, load_market

MINIMUM_DECISIONS = 20
COPY_LIMIT = 0.70
COST_LIMIT = 0.10


def _decisions(run: StrategyBacktestResult, market: Market) -> tuple[np.ndarray, np.ndarray]:
    column = {symbol: i for i, symbol in enumerate(market.symbols)}
    rows, days = [], []
    for item in run.executions:
        target = np.zeros(len(market.symbols))
        for symbol, weight in item["target_weights"].items():
            target[column[symbol]] = float(weight)
        rows.append(target)
        days.append(market.position(item["decision_date"]))
    return np.array(days, dtype=int), np.array(rows)[:, None, :] if rows else np.empty((0, 1, 0))


def _check(name: str, passed: bool, found: str, why: str) -> dict[str, Any]:
    return {"check": name, "passed": bool(passed), "found": found, "why": why}


def interview(repository: StrategyRepository, project_id: str, engine: DataEngine,
              colleagues: pd.DataFrame, start: str, end: str, rules: DeskRules,
              costs: CostModel | None = None) -> dict[str, Any]:
    """Backtest a candidate and test it against the fund's existing pods.

    ``colleagues`` holds the existing pods' daily returns on their own money.
    """

    costs = costs or CostModel()
    warmup = f"{pd.Timestamp(start) - pd.Timedelta(days=400):%Y-%m-%d}"
    market = load_market(engine, warmup, end).between(start, end)
    run = run_strategy_backtest(repository, project_id, start, end, engine,
                                execution_data_policy="illustrative")
    days, targets = _decisions(run, market)
    checks = [_check("trades enough", len(days) >= MINIMUM_DECISIONS, f"{len(days)} decisions",
                     f"Fewer than {MINIMUM_DECISIONS} decisions cannot be judged.")]
    legal = len(days) > 0 and targets.min() >= 0 and targets.sum(axis=2).max() <= 1 + 1e-9
    checks.append(_check("no borrowing or short selling", legal,
                         f"at most {targets.sum(axis=2).max():.0%} invested" if len(days) else "no trades",
                         "The fund only buys shares, with its own money."))
    result: dict[str, Any] = {"project_id": project_id, "start": start, "end": end}
    if not (checks[0]["passed"] and legal):
        return result | {"verdict": "reject", "checks": checks, "record": None}

    # Hide the last third of history and run again. A strategy that cannot see the future
    # must make exactly the same earlier decisions.
    cut = market.sessions[int(len(market.sessions) * 2 / 3)]
    short = run_strategy_backtest(repository, project_id, start, f"{cut:%Y-%m-%d}", engine,
                                  execution_data_policy="illustrative")
    earlier = {item["decision_date"]: item["target_weights"] for item in short.executions}
    later = {item["decision_date"]: item["target_weights"] for item in run.executions}
    # The final week of the short run may close early, which is a calendar effect.
    shared = sorted(earlier)[:-1]
    changed = sum(earlier[day] != later.get(day) for day in shared)
    checks.append(_check("cannot see the future", changed == 0,
                         f"{changed} of {len(shared)} earlier decisions changed",
                         "Hiding later data must not change earlier decisions."))

    alone = run_alone(market, targets, days, costs, ("candidate",))["candidate"]
    gross = run_alone(market, targets, days, FREE, ("candidate",))["candidate"]
    yardstick = market_returns(market)
    active = alone - yardstick
    years = len(active) / TRADING_DAYS
    swing = float(active.std(ddof=1) * np.sqrt(TRADING_DAYS))
    measured = float(active.mean() * TRADING_DAYS / swing) if swing > 0 else 0.0
    trust = rules.prior_skill**2 / (rules.prior_skill**2 + 1 / years)
    drag = float((gross - alone).mean() * TRADING_DAYS)
    checks.append(_check("trading cost is bearable", drag <= COST_LIMIT, f"{drag:.1%} a year",
                         f"Costs above {COST_LIMIT:.0%} a year would eat any realistic skill."))
    others = colleagues.sub(yardstick, axis=0).reindex(active.index).corrwith(active).dropna()
    closest = others.idxmax() if len(others) else None
    overlap = float(others.max()) if len(others) else 0.0
    checks.append(_check("not a copycat", overlap < COPY_LIMIT,
                         f"{overlap:.2f} with {closest}" if closest else "no colleagues to compare",
                         f"A correlation of {COPY_LIMIT} or more is a bet the fund already has."))
    passed = all(item["passed"] for item in checks)
    return result | {
        "verdict": "waiting list" if passed else "reject",
        "checks": checks,
        "record": {
            "years": round(years, 2), "measured_skill": round(measured, 3),
            "doubted_skill": round(measured * trust, 3), "trust": round(trust, 3),
            "yearly_gain_over_market": round(float(active.mean() * TRADING_DAYS), 4),
            "yearly_swing_against_market": round(swing, 4), "yearly_trading_cost": round(drag, 4),
            "correlations": {str(k): round(float(v), 3) for k, v in others.items()},
        },
        "money_given": 0.0,
        "note": ("Passing means the pod may start a paper record. The desk gives no money until "
                 "that record exists, and this backtest is not proof of skill."),
    }


__all__ = ["interview"]

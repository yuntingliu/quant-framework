"""One trading book for many pods, with every yuan traced to a pod.

Each pod keeps its own sub-account. When pods trade, the fund first crosses opposite orders
inside the house and sends only the remainder to the market. Crossed shares change hands at
the same opening price for both pods, so nobody is favoured, and only the market order costs
money. Three identities hold on every session and are checked, not assumed:

* pod accounts add up to the fund;
* the fund equals its starting money plus price gains minus costs;
* what the pods would have paid alone equals what the fund paid plus what crossing saved.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .contracts import CostModel
from .market import Market

EPSILON = 1e-12


@dataclass
class BookResult:
    sessions: pd.DatetimeIndex
    pods: tuple[str, ...]
    fund: np.ndarray
    pod_equity: np.ndarray
    pod_gain: np.ndarray
    pod_cost: np.ndarray
    flows: np.ndarray
    traded_alone: np.ndarray
    traded_market: np.ndarray
    cost_alone: np.ndarray
    cost_market: np.ndarray
    blocked: np.ndarray
    trades: list[dict] = field(default_factory=list)

    @property
    def returns(self) -> pd.Series:
        values = np.r_[1.0, self.fund]
        return pd.Series(values[1:] / values[:-1] - 1.0, index=self.sessions, name="fund")

    @property
    def equity(self) -> pd.Series:
        return pd.Series(self.fund, index=self.sessions, name="fund")


def run_book(
    market: Market,
    targets: np.ndarray,
    shares: np.ndarray,
    decisions: np.ndarray,
    costs: CostModel,
    *,
    pods: tuple[str, ...],
    crossing: bool = True,
    record_trades: bool = False,
) -> BookResult:
    """Trade the fund.

    ``decisions`` holds session positions, ``targets[k, p]`` the stock weights pod ``p`` wanted
    at decision ``k``, and ``shares[k, p]`` the slice of the fund the desk gave it (``nan``
    leaves the pod's money alone). A decision made at one close trades at the next open.
    """

    days, stocks = market.open.shape
    count = len(pods)
    if targets.shape != (len(decisions), count, stocks) or shares.shape != (len(decisions), count):
        raise ValueError("targets and shares must match decisions x pods (x stocks)")
    if (targets < -EPSILON).any() or (targets.sum(axis=2) > 1 + 1e-9).any():
        raise ValueError("pod targets must be long-only and at most fully invested")
    trade_on = {int(day) + 1: k for k, day in enumerate(decisions)}

    held = np.zeros((count, stocks))
    cash = np.zeros(count)
    cash[:] = 1.0 / count
    last = np.full(stocks, np.nan)
    shape = (days, count)
    result = BookResult(
        market.sessions, pods, np.zeros(days), np.zeros(shape), np.zeros(shape), np.zeros(shape),
        np.zeros(shape), np.zeros(days), np.zeros(days), np.zeros(days), np.zeros(days),
        np.zeros(days))

    for day in range(days):
        opening, closing = market.open[day], market.close[day]
        printed = np.isfinite(opening)
        gain = np.zeros(count)
        # Carry each stock from its last known price, so a missing bar delays a move
        # instead of deleting it.
        known = printed & np.isfinite(last)
        factor = np.ones(stocks)
        factor[known] = opening[known] / last[known]
        moved = held * (factor - 1.0)
        held += moved
        gain += moved.sum(axis=1)
        last[printed] = opening[printed]

        if day in trade_on:
            k = trade_on[day]
            worth = cash + held.sum(axis=1)
            fund = worth.sum()
            wanted_share = shares[k]
            if np.isfinite(wanted_share).all():
                if (wanted_share < -EPSILON).any() or abs(wanted_share.sum() - 1.0) > 1e-9:
                    raise ValueError("desk shares must be non-negative and sum to one")
                flow = wanted_share * fund - worth
                cash += flow
                worth = worth + flow
                result.flows[day] = flow
            order = targets[k] * worth[:, None] - held
            allowed = np.where(order > 0, market.can_buy[day], market.can_sell[day])
            result.blocked[day] = np.abs(order[~allowed]).sum()
            order = np.where(allowed, order, 0.0)
            order[np.abs(order) < EPSILON] = 0.0
            buy_rate, sell_rate = costs.rates(market.sessions[day])
            order = _affordable(order, cash, buy_rate, sell_rate)
            alone = np.where(order > 0, order * buy_rate, -order * sell_rate)
            gross = np.abs(order).sum(axis=0)
            net = order.sum(axis=0)
            if crossing:
                market_cost = np.where(net > 0, net * buy_rate, -net * sell_rate)
                total_alone = alone.sum(axis=0)
                scale = np.divide(market_cost, total_alone, out=np.zeros(stocks),
                                  where=total_alone > 0)
                paid = (alone * scale).sum(axis=1)
                traded = np.abs(net).sum()
            else:
                market_cost = alone.sum(axis=0)
                paid = alone.sum(axis=1)
                traded = gross.sum()
            held += order
            cash -= order.sum(axis=1) + paid
            result.pod_cost[day] = paid
            result.traded_alone[day] = gross.sum()
            result.traded_market[day] = traded
            result.cost_alone[day] = alone.sum()
            result.cost_market[day] = market_cost.sum()
            if cash.sum() < -1e-9 * max(fund, 1.0):
                raise ValueError(f"the fund ran out of cash on {market.sessions[day]:%Y-%m-%d}")
            if record_trades:
                for stock in np.flatnonzero(gross > 0):
                    result.trades.append({
                        "session": day, "stock": int(stock), "orders": order[:, stock].copy(),
                        "net": float(net[stock]), "cost": float(market_cost[stock])})

        factor = np.ones(stocks)
        factor[printed] = closing[printed] / opening[printed]
        moved = held * (factor - 1.0)
        held += moved
        gain += moved.sum(axis=1)
        last[printed] = closing[printed]
        result.pod_gain[day] = gain
        result.pod_equity[day] = cash + held.sum(axis=1)
        result.fund[day] = result.pod_equity[day].sum()

    check_book(result)
    return result


def _affordable(order: np.ndarray, cash: np.ndarray, buy_rate: float, sell_rate: float) -> np.ndarray:
    """Shrink purchases when a stock that cannot be sold leaves too little money."""

    buying, selling = np.where(order > 0, order, 0.0), np.where(order < 0, -order, 0.0)
    money = cash + selling.sum(axis=1) * (1 - sell_rate)
    bill = buying.sum(axis=1) * (1 + buy_rate)
    scale = np.clip(np.divide(money, bill, out=np.ones_like(bill), where=bill > 0), 0.0, 1.0)
    buying = buying * scale[:, None]
    # Money the desk moved out of a pod may still be tied up in a stock it cannot sell.
    total = buying.sum() * (1 + buy_rate)
    if total > max(money.sum(), 0.0):
        buying = buying * (max(money.sum(), 0.0) / total)
    return buying - selling


def check_book(result: BookResult, tolerance: float = 1e-9) -> None:
    """Raise if any accounting identity fails."""

    start = 1.0 / len(result.pods)
    explained = start + np.cumsum(result.pod_gain - result.pod_cost + result.flows, axis=0)
    if np.abs(explained - result.pod_equity).max() > tolerance:
        raise AssertionError("a pod account does not equal its gains, costs and transfers")
    if np.abs(result.flows.sum(axis=1)).max() > tolerance:
        raise AssertionError("desk transfers created or destroyed money")
    if np.abs(result.pod_cost.sum(axis=1) - result.cost_market).max() > tolerance:
        raise AssertionError("pods were not charged exactly what the fund paid")
    if (result.cost_market - result.cost_alone).max() > tolerance:
        raise AssertionError("crossing made trading more expensive")


def run_alone(market: Market, targets: np.ndarray, decisions: np.ndarray,
              costs: CostModel, pods: tuple[str, ...]) -> pd.DataFrame:
    """Daily return of each pod on its own money, whether or not the desk funds it.

    The desk judges pods on these paper accounts, so a benched pod can earn its way back.
    """

    columns = {}
    nothing = np.full((len(decisions), 1), np.nan)
    for p, name in enumerate(pods):
        columns[name] = run_book(market, targets[:, [p]], nothing, decisions, costs,
                                 pods=(name,)).returns
    return pd.DataFrame(columns)


def market_returns(market: Market) -> pd.Series:
    """Equal amounts in every stock, reset weekly and free of cost: the yardstick for skill."""

    from .contracts import FREE
    from .market import weekly_decisions

    decisions = np.array([market.position(day) for day in weekly_decisions(market.sessions)])
    decisions = decisions[decisions + 1 < len(market.sessions)]
    live = np.isfinite(market.close[decisions])
    targets = (live / live.sum(axis=1, keepdims=True))[:, None, :]
    open_market = market.without_limits()
    result = run_book(open_market, targets, np.full((len(decisions), 1), np.nan), decisions, FREE,
                      pods=("market",))
    return result.returns.rename("market")


__all__ = ["BookResult", "check_book", "market_returns", "run_alone", "run_book"]

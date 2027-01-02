"""The trading book for pods that trade on different days.

``book.run_book`` is locked with the study and moves every pod at every decision. Strategies people
bring themselves may trade daily, weekly or monthly, so here each pod trades only when it decides.
If the desk moves money in between, a pod's existing holdings are scaled and nothing else changes.
When all pods decide together this gives exactly the locked book's answer, and a test says so.
"""

from __future__ import annotations

import numpy as np

from .book import EPSILON, BookResult, _affordable, check_book
from .contracts import CostModel
from .market import Market


def run_mixed_book(market: Market, targets: np.ndarray, decided: np.ndarray, shares: np.ndarray,
                   decisions: np.ndarray, costs: CostModel, *, pods: tuple[str, ...],
                   crossing: bool = True) -> BookResult:
    """``decided[k, p]`` says whether pod ``p`` made a new choice at decision ``k``."""

    days, stocks = market.open.shape
    count = len(pods)
    if targets.shape != (len(decisions), count, stocks):
        raise ValueError("targets must match decisions x pods x stocks")
    if decided.shape != (len(decisions), count) or shares.shape != decided.shape:
        raise ValueError("decided and shares must match decisions x pods")
    if (targets < -EPSILON).any() or (targets.sum(axis=2) > 1 + 1e-9).any():
        raise ValueError("pod targets must be long-only and at most fully invested")
    trade_on = {int(day) + 1: k for k, day in enumerate(decisions)}
    held, cash = np.zeros((count, stocks)), np.full(count, 1.0 / count)
    last = np.full(stocks, np.nan)
    wide = (days, count)
    out = BookResult(market.sessions, pods, np.zeros(days), *(np.zeros(wide) for _ in range(4)),
                     *(np.zeros(days) for _ in range(5)))

    def reprice(prices: np.ndarray) -> np.ndarray:
        """Move holdings to new prices. A stock without a price keeps its last value."""

        known = np.isfinite(prices) & np.isfinite(last)
        change = np.zeros(stocks)
        change[known] = prices[known] / last[known] - 1.0
        moved = held * change
        held[:] = held + moved
        printed = np.isfinite(prices)
        last[printed] = prices[printed]
        return moved.sum(axis=1)

    for day in range(days):
        gain = reprice(market.open[day])
        if day in trade_on:
            k = trade_on[day]
            before = cash + held.sum(axis=1)
            worth, fund = before, before.sum()
            if np.isfinite(shares[k]).all():
                if (shares[k] < -EPSILON).any() or abs(shares[k].sum() - 1.0) > 1e-9:
                    raise ValueError("desk shares must be non-negative and sum to one")
                flow = shares[k] * fund - before
                cash += flow
                worth = before + flow
                out.flows[day] = flow
            scale = np.divide(worth, before, out=np.ones(count), where=before > EPSILON)
            order = np.where(decided[k][:, None], targets[k] * worth[:, None] - held,
                             held * (scale - 1.0)[:, None])
            allowed = np.where(order > 0, market.can_buy[day], market.can_sell[day])
            out.blocked[day] = np.abs(order[~allowed]).sum()
            order = np.where(allowed & (np.abs(order) >= EPSILON), order, 0.0)
            buy, sell = costs.rates(market.sessions[day])
            order = _affordable(order, cash, buy, sell)
            alone = np.where(order > 0, order * buy, -order * sell)
            net, total = order.sum(axis=0), alone.sum(axis=0)
            bill = np.where(net > 0, net * buy, -net * sell) if crossing else total
            part = np.divide(bill, total, out=np.zeros(stocks), where=total > 0)
            paid = (alone * part).sum(axis=1)
            held += order
            cash -= order.sum(axis=1) + paid
            out.pod_cost[day] = paid
            out.traded_alone[day] = np.abs(order).sum()
            out.traded_market[day] = np.abs(net).sum() if crossing else out.traded_alone[day]
            out.cost_alone[day], out.cost_market[day] = alone.sum(), bill.sum()
            if cash.sum() < -1e-9 * max(fund, 1.0):
                raise ValueError(f"the fund ran out of cash on {market.sessions[day]:%Y-%m-%d}")
        gain += reprice(market.close[day])
        out.pod_gain[day] = gain
        out.pod_equity[day] = cash + held.sum(axis=1)
        out.fund[day] = out.pod_equity[day].sum()
    check_book(out)
    return out


__all__ = ["run_mixed_book"]

"""Random markets and a second, deliberately different trading book to check the first."""

from __future__ import annotations

import numpy as np
import pandas as pd

from alphalab.pods.contracts import CostModel
from alphalab.pods.market import Market, build_market, weekly_decisions


def random_bars(seed: int, days: int = 60, stocks: int = 8, holes: float = 0.0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2023-07-03", periods=days)
    rows = []
    for s in range(stocks):
        price = 10.0 * (1 + s)
        for day, date in enumerate(dates):
            opening = price * float(np.exp(rng.normal(0, 0.012)))
            closing = opening * float(np.exp(rng.normal(0, 0.015)))
            price = closing
            if day > 0 and rng.random() < holes:
                continue
            rows.append({"date": date, "symbol": f"{600000 + s}.SH", "open": opening,
                         "close": closing})
    return pd.DataFrame(rows)


def random_market(seed: int, **kwargs) -> Market:
    return build_market(random_bars(seed, **kwargs))


def random_plan(market: Market, seed: int, pods: int = 3):
    rng = np.random.default_rng(seed + 1000)
    days = weekly_decisions(market.sessions)
    positions = np.array([market.position(day) for day in days])
    positions = positions[positions + 1 < len(market.sessions)]
    count = len(positions)
    targets = np.zeros((count, pods, len(market.symbols)))
    for k in range(count):
        for p in range(pods):
            chosen = rng.choice(len(market.symbols), 3, replace=False)
            targets[k, p, chosen] = 0.98 / 3
    shares = np.full((count, pods), np.nan)
    for k in range(0, count, 3):
        shares[k] = rng.dirichlet(np.ones(pods))
    return positions, targets, shares


def share_count_book(market: Market, targets, shares, decisions, costs: CostModel,
                     crossing: bool = True, decided=None) -> np.ndarray:
    """Fund value from share counts and prices, stock by stock, with plain Python loops."""

    pods = targets.shape[1]
    units = [dict() for _ in range(pods)]
    cash = [1.0 / pods] * pods
    seen: dict[int, float] = {}
    trade = {int(d) + 1: k for k, d in enumerate(decisions)}
    out = []
    for day in range(len(market.sessions)):
        for s in range(len(market.symbols)):
            if np.isfinite(market.open[day, s]):
                seen[s] = market.open[day, s]
        if day in trade:
            k = trade[day]
            before = [cash[p] + sum(u * seen[s] for s, u in units[p].items()) for p in range(pods)]
            worth = list(before)
            fund = sum(worth)
            if np.isfinite(shares[k]).all():
                for p in range(pods):
                    cash[p] += shares[k, p] * fund - worth[p]
                    worth[p] = shares[k, p] * fund
            buy, sell = costs.rates(market.sessions[day])
            wants = []
            for p in range(pods):
                want = {}
                for s in range(len(market.symbols)):
                    if s not in seen:
                        continue
                    owned = units[p].get(s, 0.0)
                    if decided is None or decided[k, p]:
                        change = targets[k, p, s] * worth[p] / seen[s] - owned
                    else:
                        change = owned * (worth[p] / before[p] - 1)
                    if change > 0 and not market.can_buy[day, s]:
                        continue
                    if change < 0 and not market.can_sell[day, s]:
                        continue
                    want[s] = change
                wants.append(want)
            money, bills = [], []
            for p in range(pods):
                raised = sum(-c * seen[s] * (1 - sell) for s, c in wants[p].items() if c < 0)
                bill = sum(c * seen[s] * (1 + buy) for s, c in wants[p].items() if c > 0)
                money.append(cash[p] + raised)
                scale = min(1.0, max(0.0, money[p] / bill)) if bill > 0 else 1.0
                wants[p] = {s: c * (scale if c > 0 else 1.0) for s, c in wants[p].items()}
                bills.append(bill * scale)
            if sum(bills) > max(sum(money), 0):
                scale = max(sum(money), 0) / sum(bills)
                wants = [{s: c * (scale if c > 0 else 1.0) for s, c in w.items()} for w in wants]
            for s in range(len(market.symbols)):
                changes = [w.get(s, 0.0) for w in wants]
                single = [abs(c) * seen.get(s, 0.0) * (buy if c > 0 else sell) for c in changes]
                net = sum(changes) * seen.get(s, 0.0)
                bill = abs(net) * (buy if net > 0 else sell) if crossing else sum(single)
                for p, change in enumerate(changes):
                    if change == 0:
                        continue
                    units[p][s] = units[p].get(s, 0.0) + change
                    cash[p] -= change * seen[s]
                    if sum(single) > 0:
                        cash[p] -= bill * single[p] / sum(single)
        for s in range(len(market.symbols)):
            if np.isfinite(market.close[day, s]):
                seen[s] = market.close[day, s]
        out.append(sum(cash) + sum(u * seen[s] for book in units for s, u in book.items()))
    return np.array(out)


class CompleteStocks:
    """The bundled data without stocks that have missing bars."""

    def __init__(self, engine, keep):
        self.engine, self.keep = engine, keep

    def _filter(self, frame):
        return frame.loc[frame["symbol"].isin(self.keep)].reset_index(drop=True)

    def get_bars(self, *args, **kwargs):
        return self._filter(self.engine.get_bars(*args, **kwargs))

    def get_instruments(self, *args, **kwargs):
        return self._filter(self.engine.get_instruments(*args, **kwargs))

    def get_instrument_master(self, *args, **kwargs):
        return self._filter(self.engine.get_instrument_master(*args, **kwargs))

    def get_symbols(self, *args, **kwargs):
        return [s for s in self.engine.get_symbols(*args, **kwargs) if s in self.keep]

    def __getattr__(self, name):
        if name.startswith("__") or name in {"engine", "keep"}:
            raise AttributeError(name)
        return getattr(self.engine, name)

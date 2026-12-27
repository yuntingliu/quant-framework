"""Daily prices for the fund, with missing bars and price limits made explicit."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

LIMIT_TOLERANCE = 0.002


@dataclass(frozen=True)
class Market:
    """Aligned session x stock arrays. ``nan`` means the stock printed no bar that day."""

    sessions: pd.DatetimeIndex
    symbols: tuple[str, ...]
    open: np.ndarray
    close: np.ndarray
    can_buy: np.ndarray
    can_sell: np.ndarray

    def position(self, day: Any) -> int:
        return int(self.sessions.get_loc(pd.Timestamp(day)))

    def between(self, start: Any, end: Any) -> Market:
        keep = (self.sessions >= pd.Timestamp(start)) & (self.sessions <= pd.Timestamp(end))
        return Market(self.sessions[keep], self.symbols, self.open[keep], self.close[keep],
                      self.can_buy[keep], self.can_sell[keep])

    def without_limits(self) -> Market:
        traded = np.isfinite(self.open)
        return Market(self.sessions, self.symbols, self.open, self.close, traded, traded)


def daily_limit(symbol: str) -> float:
    """20% on ChiNext and STAR, 10% on the main boards."""

    return 0.20 if symbol.startswith(("300", "301", "688", "689")) else 0.10


def build_market(bars: pd.DataFrame) -> Market:
    frame = bars.loc[:, ["date", "symbol", "open", "close"]].copy()
    frame["date"] = pd.to_datetime(frame["date"])
    if frame.duplicated(["date", "symbol"]).any():
        raise ValueError("bars contain duplicate stock sessions")
    opens = frame.pivot(index="date", columns="symbol", values="open").sort_index()
    closes = frame.pivot(index="date", columns="symbol", values="close").reindex_like(opens)
    opens = opens.where(opens > 0)
    closes = closes.where(closes > 0)
    complete = opens.notna() & closes.notna()
    opens, closes = opens.where(complete), closes.where(complete)
    # A stock that opens at its daily limit has no one on the other side of the trade.
    previous = closes.ffill().shift()
    move = (opens / previous - 1.0).to_numpy()
    limits = np.array([daily_limit(symbol) for symbol in opens.columns]) - LIMIT_TOLERANCE
    traded = complete.to_numpy()
    with np.errstate(invalid="ignore"):
        can_buy = traded & ~(move >= limits)
        can_sell = traded & ~(move <= -limits)
    return Market(opens.index, tuple(map(str, opens.columns)), opens.to_numpy(float),
                  closes.to_numpy(float), can_buy, can_sell)


def load_market(engine: Any, start: str, end: str) -> Market:
    bars = engine.get_bars(engine.get_symbols("all"), start, end, fields=["open", "close"],
                           strict=False, use_cache=False)
    if bars.empty:
        raise ValueError("no market bars in the requested window")
    return build_market(bars)


def weekly_decisions(sessions: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Last session of every week, matching ``Weekly.last_trading_day``."""

    series = pd.Series(sessions, index=sessions)
    return pd.DatetimeIndex(series.groupby(sessions.to_period("W-SUN")).max().to_numpy())


__all__ = ["Market", "build_market", "daily_limit", "load_market", "weekly_decisions"]

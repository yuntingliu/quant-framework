"""A missing price must not erase a held stock's return."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from alphalab.strategy.engine import run_strategy_backtest
from alphalab.strategy.repository import StrategyRepository
from tests.strategy.test_sdk_v1 import _daily_universe_strategy_source, _PartialExecutionDataEngine


@pytest.mark.parametrize(
    "gap",
    [None, "bar before the fall", "two bars before the fall", "open on the day of the fall",
     "close before the fall"],
)
def test_missing_prices_do_not_erase_a_held_stocks_return(tmp_path: Path, gap):
    """A and B are each held at 10% and halve on the same day, with or without a gap in A."""

    engine = _PartialExecutionDataEngine()
    engine.dates = pd.bdate_range("2024-01-01", periods=8)
    fall = 5
    price_fields = [f"{raw}{name}" for raw in ("", "raw_") for name in ("open", "high", "low", "close")]
    bars = pd.DataFrame(
        [
            {
                "date": date,
                "symbol": symbol,
                **dict.fromkeys(price_fields, 10.0 if number < fall else 5.0),
                "volume": 1_000_000.0,
                "amount": 1_000_000_000.0,
                "is_suspended": False,
                "is_st": False,
                "limit_up": 0.0,
                "limit_down": 0.0,
            }
            for number, date in enumerate(engine.dates)
            for symbol in ("A", "B")
        ]
    )
    stock, date = bars["symbol"].eq("A"), bars["date"]
    if gap == "bar before the fall":
        bars = bars[~(stock & date.eq(engine.dates[fall - 1]))]
    elif gap == "two bars before the fall":
        bars = bars[~(stock & date.isin(engine.dates[fall - 2 : fall]))]
    elif gap == "open on the day of the fall":
        bars.loc[stock & date.eq(engine.dates[fall]), ["open", "raw_open"]] = float("nan")
    elif gap == "close before the fall":
        bars.loc[stock & date.eq(engine.dates[fall - 1]), ["close", "raw_close"]] = float("nan")
    engine.bars = bars.reset_index(drop=True)

    repository = StrategyRepository(tmp_path / "gap.db")
    try:
        repository.create_project("gap", name="gap", source=_daily_universe_strategy_source())
        result = run_strategy_backtest(repository, "gap", "2024-01-01", "2024-01-10", engine)
    finally:
        repository.close()

    assert (1.0 + result.returns).prod() - 1.0 == pytest.approx(-0.10, abs=2e-3)

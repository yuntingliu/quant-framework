from __future__ import annotations

import pandas as pd
import pytest

from alphalab.analytics.robustness import equal_weight_benchmark, robustness_report
from alphalab.strategy.config import StrategyConfig


class _BenchmarkEngine:
    def __init__(self) -> None:
        self.sessions = pd.bdate_range("2024-01-01", periods=5)
        self.bars = pd.DataFrame(
            [
                {
                    "date": date,
                    "symbol": symbol,
                    "open": price,
                    "close": price,
                }
                for symbol, prices in {
                    "A": [10.0, 11.0, 12.0, 13.0, 14.0],
                    "B": [20.0, 18.0, 18.0, 18.0, 18.0],
                }.items()
                for date, price in zip(self.sessions, prices, strict=True)
            ]
        )

    def get_bars(self, symbols, start, end, **kwargs):
        return self.bars.loc[
            self.bars["symbol"].isin(symbols)
            & self.bars["date"].between(pd.Timestamp(start), pd.Timestamp(end))
        ].copy()

    def get_instruments(self, as_of_date=None):
        return pd.DataFrame(
            {
                "symbol": ["A", "B"],
                "listed_date": [self.sessions[0], self.sessions[2]],
                "de_listed_date": [pd.NaT, pd.NaT],
            }
        )


def test_daily_equal_weight_benchmark_is_vectorized_and_listing_aware():
    engine = _BenchmarkEngine()
    result = equal_weight_benchmark(
        engine,
        ["A", "B"],
        str(engine.sessions[0].date()),
        str(engine.sessions[-1].date()),
        frequency="daily",
        execution_price="next_open",
    )

    assert list(result.index) == list(engine.sessions[1:4])
    assert result.iloc[0] == 12.0 / 11.0 - 1.0
    assert result.iloc[1] == 13.0 / 12.0 - 1.0
    assert result.iloc[2] == ((14.0 / 13.0 - 1.0) + 0.0) / 2.0


def _drifting_run():
    """One purchase at the default 10% cap. The stock then rises, so its closing weight passes 10%."""

    dates = pd.bdate_range("2024-01-01", periods=5)
    returns = pd.Series([0.0, 0.0, 0.01, 0.01, 0.01], index=dates)
    weights = pd.DataFrame({"A": [0.0, 0.10, 0.11, 0.12, 0.13]}, index=dates)
    trade = {
        "entry_date": "2024-01-02",
        "target_weights": {"A": 0.10},
        "turnover": 0.10,
        "traded_weight": 0.10,
    }
    config = StrategyConfig(name="drift")
    return returns, weights, trade, config


def _check(report, name):
    return next(item for item in report["checks"] if item["name"] == name)


def test_price_drift_is_neither_a_trade_nor_a_broken_cap():
    returns, weights, trade, config = _drifting_run()
    report = robustness_report(returns, returns * 0, weights, config, executions=[trade])

    assert _check(report, "max_weight")["passed"]
    assert report["turnover"]["average"] == pytest.approx(0.10 / 5)
    free, stressed = report["cost_sensitivity"]["10"], report["cost_sensitivity"]["50"]
    # One trade of 10% of the portfolio: 40 more basis points cost 0.04%.
    gap = (1 + free["total_return"]) - (1 + stressed["total_return"])
    assert gap == pytest.approx(0.10 * 0.0040, rel=0.05)


def test_a_target_above_the_cap_still_fails():
    returns, weights, trade, config = _drifting_run()
    trade["target_weights"] = {"A": 0.12}
    report = robustness_report(returns, returns * 0, weights, config, executions=[trade])

    assert not _check(report, "max_weight")["passed"]


@pytest.mark.parametrize("executions", [None, [], [{"entry_date": "2024-01-02"}]])
def test_runs_without_complete_trade_records_keep_the_weight_based_estimate(executions):
    returns, weights, _, config = _drifting_run()
    report = robustness_report(returns, returns * 0, weights, config, executions=executions)

    assert not _check(report, "max_weight")["passed"]
    assert report["turnover"]["average"] == pytest.approx(0.13 / 5)

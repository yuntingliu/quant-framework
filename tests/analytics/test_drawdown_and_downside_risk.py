"""Losses count from the starting capital, and steady losses count as risk."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from alphalab.analytics.metrics import PerformanceMetrics
from alphalab.validation.builtins import DEFAULT_VALIDATION_SOURCE
from alphalab.validation.runtime import execute_validation
from apps.api.services.market_analytics_service import _drawdown_series


def _validate(returns: pd.Series) -> dict:
    return execute_validation(
        DEFAULT_VALIDATION_SOURCE,
        returns=returns,
        benchmark_returns=returns * 0,
        weights=pd.DataFrame({"A": 0.5}, index=returns.index),
        factor_returns=pd.DataFrame(),
        executions=[],
        settings={},
        run_diagnostics={},
    )


@pytest.mark.parametrize(
    ("returns", "expected"),
    [
        ([-0.20, 0.05, 0.05, 0.05], -0.20),
        ([0.10, -0.50, 0.10], -0.50),
        ([0.01, 0.02, 0.03], 0.0),
    ],
)
def test_drawdown_counts_from_the_starting_capital(returns, expected):
    series = pd.Series(returns, index=pd.bdate_range("2024-01-01", periods=len(returns)))
    outputs = _validate(series)

    assert PerformanceMetrics.summarize(series, 252)["max_drawdown"] == pytest.approx(expected)
    assert _drawdown_series(series).min() == pytest.approx(expected)
    assert outputs["performance"]["max_drawdown"] == pytest.approx(expected)
    assert outputs["risk"]["max_drawdown"] == pytest.approx(expected)


def test_a_steady_loss_has_downside_risk():
    dates = pd.bdate_range("2024-01-01", periods=60)
    losing = _validate(pd.Series(-0.01, index=dates))["risk"]
    winning = _validate(pd.Series(0.01, index=dates))["risk"]

    assert losing["downside_volatility_annualized"] == pytest.approx(0.01 * np.sqrt(252))
    assert winning["downside_volatility_annualized"] == 0.0

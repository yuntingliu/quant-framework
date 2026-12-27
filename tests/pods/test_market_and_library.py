from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from alphalab.pods.library import FOUNDING_PODS, HOLDINGS, INVESTED, pod
from alphalab.pods.market import build_market, daily_limit, weekly_decisions
from alphalab.strategy.source import inspect_strategy_source

from .helpers import random_bars


@pytest.mark.parametrize("spec", FOUNDING_PODS, ids=lambda spec: spec.id)
def test_every_pod_is_a_valid_alphalab_strategy(spec):
    inspection = inspect_strategy_source(spec.source)
    kinds = {item.kind for item in inspection.entrypoints}
    assert {"universe", "factor", "signal", "portfolio", "execution"} <= kinds
    assert spec.idea in spec.source


def test_pods_keep_cash_for_costs():
    assert INVESTED < 1
    assert repr(INVESTED / HOLDINGS) in pod("value").source
    with pytest.raises(KeyError):
        pod("astrology")


def test_limits_follow_the_board():
    assert [daily_limit(s) for s in ("600000.SH", "300750.SZ", "688012.SH", "000001.SZ")] == [
        0.10, 0.20, 0.20, 0.10]


def test_a_bar_without_an_open_counts_as_missing():
    bars = random_bars(1, days=5, stocks=2)
    bars.loc[bars.index[2], "open"] = np.nan
    market = build_market(bars)
    assert np.isnan(market.open[2, 0]) and np.isnan(market.close[2, 0])
    assert not market.can_buy[2, 0] and not market.can_sell[2, 0]


def test_weekly_decisions_use_the_last_open_day_of_each_week():
    days = pd.DatetimeIndex(["2024-02-05", "2024-02-06", "2024-02-08", "2024-02-19", "2024-02-20"])
    assert list(weekly_decisions(days)) == [pd.Timestamp("2024-02-08"), pd.Timestamp("2024-02-20")]

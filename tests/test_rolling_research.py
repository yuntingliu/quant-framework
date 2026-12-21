import numpy as np
import pandas as pd
import pytest

from examples.rolling_research import growth, select, simulate, study


def test_costs_charge_entry_and_drift():
    x = np.array([[1., 1.], [2., 1.]])
    path = simulate(x, x, np.full_like(x, .5))
    np.testing.assert_allclose(path, [[1.5, 1], [1, 1 / 3]])
    np.testing.assert_allclose(growth(path, 0), [1.5, 1])
    np.testing.assert_allclose(growth(path, 10), [1.5 * .999, 1 - .001 / 3])


def test_shortlist_and_tie_order():
    scores = {5: 1, 10: 1, 20: .5}
    assert select(scores, {5: 0, 10: 1, 20: 2}, 20) == 10
    assert select(scores, scores, 20) == 5


def panel():
    dates = pd.bdate_range("2021-07-01", "2025-12-31")
    return pd.DataFrame(dict(date=dates, symbol="A", open=10., close=10.))


def test_flat_market_and_uninvested_cash():
    result = study(panel(), ["A"])
    assert len(result["choices"]) == 12
    assert all(v == [5] * 48 for v in result["choices"].values())
    for key in ("Hold", "Equal daily"):
        assert growth(np.array(result["paths"][key]), 4.5).prod() == pytest.approx(.99955)
    assert growth(np.array(result["paths"]["2/20"]), 20).prod() == 1


def test_future_prices_cannot_change_prior_choices():
    prices = panel()
    prices.loc[prices.date >= "2024-01-01", "close"] = 12
    before = study(panel(), ["A"])
    after = study(prices, ["A"])
    for key in before["choices"]:
        assert before["choices"][key][:25] == after["choices"][key][:25]
    assert before["paths"]["2/20"] != after["paths"]["2/20"]


def test_missing_prices_rejected():
    prices = panel()
    prices.loc[450, "open"] = np.nan
    with pytest.raises(ValueError, match="invalid price"):
        study(prices, ["A"])

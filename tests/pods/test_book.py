from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from alphalab.pods.book import check_book, market_returns, run_book
from alphalab.pods.contracts import FREE, CostModel
from alphalab.pods.market import build_market

from .helpers import random_market, random_plan, share_count_book

COSTS = CostModel()


def flat_market(prices: dict[str, list[float]], skip: set[tuple[str, int]] = frozenset()):
    days = pd.bdate_range("2024-01-01", periods=len(next(iter(prices.values()))))
    return build_market(pd.DataFrame([
        {"date": day, "symbol": symbol, "open": row[i], "close": row[i]}
        for symbol, row in prices.items() for i, day in enumerate(days) if (symbol, i) not in skip]))


def test_opposite_orders_cross_inside_the_fund():
    market = flat_market({"600000.SH": [10.0] * 6, "600001.SH": [10.0] * 6})
    first, second = [1.0, 0.0], [0.0, 1.0]
    targets = 0.9 * np.array([[first, second], [second, first]])
    nothing = np.full((2, 2), np.nan)
    flat = CostModel(0.001, 0, 0, 0)
    shared = run_book(market, targets, nothing, np.array([0, 2]), flat, pods=("a", "b"))
    apart = run_book(market, targets, nothing, np.array([0, 2]), flat, pods=("a", "b"),
                     crossing=False)
    # The pods swap portfolios on day 3: alone that is four orders. Together only a sliver
    # reaches the market, because the first day's costs left each pod slightly smaller.
    assert shared.traded_alone[3] == pytest.approx(1.8, rel=1e-2)
    assert shared.traded_market[3] < 0.001
    assert shared.cost_market[3] < 1e-6
    assert apart.cost_market[3] == pytest.approx(0.0018, rel=1e-2)
    assert shared.fund[-1] > apart.fund[-1]


def test_missing_bar_delays_a_loss_and_never_deletes_it():
    falling = [10.0, 10.0, 10.0, 10.0, 5.0, 5.0]
    targets = np.full((1, 1, 1), 0.5)
    nothing = np.full((1, 1), np.nan)
    whole = flat_market({"600000.SH": falling}).without_limits()
    holed = flat_market({"600000.SH": falling, "600001.SH": [1.0] * 6},
                        skip={("600000.SH", 3)}).without_limits()
    complete = run_book(whole, targets, nothing, np.array([0]), FREE, pods=("a",))
    gap = run_book(holed, np.array([[[0.5, 0.0]]]), nothing, np.array([0]), FREE, pods=("a",))
    assert complete.fund[-1] == pytest.approx(0.75)
    assert gap.fund[-1] == pytest.approx(0.75)


def test_nobody_can_buy_a_stock_that_opens_at_its_limit():
    market = flat_market({"600000.SH": [10.0, 11.0, 11.0], "300001.SZ": [10.0, 11.0, 11.0]})
    result = run_book(market, np.array([[[0.4, 0.4]]]), np.full((1, 1), np.nan), np.array([0]),
                      FREE, pods=("a",))
    names = dict(zip(market.symbols, market.can_buy[1]))
    assert names == {"600000.SH": False, "300001.SZ": True}
    assert result.blocked[1] == pytest.approx(0.4)


def test_stamp_duty_is_paid_only_by_sellers_and_halved_in_2023():
    assert COSTS.rates(pd.Timestamp("2023-08-25")) == pytest.approx((0.00125, 0.00225))
    assert COSTS.rates(pd.Timestamp("2023-08-28")) == pytest.approx((0.00125, 0.00175))


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize("crossing", [True, False])
def test_book_matches_an_independent_share_count_book(seed, crossing):
    market = random_market(seed, holes=0.05 if seed % 2 else 0.0)
    decisions, targets, shares = random_plan(market, seed)
    book = run_book(market, targets, shares, decisions, COSTS, pods=("a", "b", "c"),
                    crossing=crossing)
    other = share_count_book(market, targets, shares, decisions, COSTS, crossing)
    np.testing.assert_allclose(book.fund, other, atol=1e-10)


@pytest.mark.parametrize("seed", range(6))
def test_savings_explain_the_whole_gap_between_shared_and_separate_books(seed):
    market = random_market(seed)
    decisions, targets, _ = random_plan(market, seed)
    nothing = np.full((len(decisions), 3), np.nan)
    shared = run_book(market, targets, nothing, decisions, COSTS, pods=("a", "b", "c"))
    apart = run_book(market, targets, nothing, decisions, COSTS, pods=("a", "b", "c"),
                     crossing=False)
    assert (shared.traded_market <= shared.traded_alone + 1e-12).all()
    assert (shared.cost_market <= shared.cost_alone + 1e-12).all()
    assert shared.fund[-1] >= apart.fund[-1]


def test_a_broken_ledger_is_caught():
    market = random_market(3)
    decisions, targets, shares = random_plan(market, 3)
    book = run_book(market, targets, shares, decisions, COSTS, pods=("a", "b", "c"))
    book.pod_cost[decisions[1] + 1, 0] += 1e-6
    with pytest.raises(AssertionError):
        check_book(book)


@pytest.mark.parametrize("bad, message", [
    (lambda t, s: (t * -1, s), "long-only"),
    (lambda t, s: (t * 1.5, s), "fully invested"),
    (lambda t, s: (t, np.full_like(s, 0.5)), "sum to one"),
    (lambda t, s: (t[:, :2], s), "must match"),
])
def test_impossible_plans_are_refused(bad, message):
    market = random_market(4)
    decisions, targets, shares = random_plan(market, 4)
    targets, shares = bad(targets, shares)
    with pytest.raises(ValueError, match=message):
        run_book(market, targets, shares, decisions, COSTS, pods=("a", "b", "c"))


def test_yardstick_is_the_average_stock():
    market = flat_market({"600000.SH": [10, 10, 10, 10, 10, 10, 10, 11.0],
                          "600001.SH": [10, 10, 10, 10, 10, 10, 10, 10.0]})
    assert market_returns(market).iloc[-1] == pytest.approx(0.05)


def test_duplicate_bars_are_refused():
    bars = pd.DataFrame({"date": ["2024-01-01"] * 2, "symbol": ["600000.SH"] * 2,
                         "open": [1.0, 1.0], "close": [1.0, 1.0]})
    with pytest.raises(ValueError, match="duplicate"):
        build_market(bars)

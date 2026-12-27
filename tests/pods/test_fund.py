from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from alphalab.dataio import create_default_engine
from alphalab.pods import study
from alphalab.pods.book import run_book
from alphalab.pods.contracts import CostModel, DeskRules
from alphalab.pods.fund import PodDecisions, paired_interval, performance, review_points, run_fund
from alphalab.pods.lab import LabSetup, make_fund, mark_fund
from alphalab.pods.library import pod
from alphalab.pods.market import Market, load_market
from alphalab.strategy.engine import run_strategy_backtest
from alphalab.strategy.repository import StrategyRepository

from .helpers import random_market

RULES = DeskRules(min_history=63, conviction=4.0, max_share=0.6)


@pytest.fixture(scope="module")
def market() -> Market:
    return random_market(21, days=260, stocks=40)


@pytest.fixture(scope="module")
def drawn(market):
    return make_fund(market, 5, LabSetup(pods=4, skilled=2, glimpse=0.3))


def test_fund_books_share_the_same_pods(market, drawn):
    run = run_fund(market, drawn.decisions, RULES, CostModel())
    assert set(run.books) == {"equal", "calm", "chase", "desk", "separate"}
    assert run.books["equal"].fund[-1] >= run.books["separate"].fund[-1]
    met = run.shares["desk"][np.isfinite(run.shares["desk"]).all(axis=1)]
    np.testing.assert_allclose(met.sum(axis=1), 1.0)
    assert len(run.log) == len(review_points(drawn.decisions.days))


def test_future_prices_cannot_change_past_money(market, drawn):
    """Rewrite every price after a cut-off. Nothing on or before it may move."""

    cut = 180
    opened, closed = market.open.copy(), market.close.copy()
    rng = np.random.default_rng(1)
    shock = np.exp(rng.normal(0, 0.1, opened[cut:].shape))
    opened[cut:] *= shock
    closed[cut:] *= shock[::-1]
    other = Market(market.sessions, market.symbols, opened, closed, market.can_buy, market.can_sell)
    first = run_fund(market, drawn.decisions, RULES, CostModel())
    second = run_fund(other, drawn.decisions, RULES, CostModel())
    for name in first.books:
        np.testing.assert_array_equal(first.books[name].fund[:cut], second.books[name].fund[:cut])
    assert first.books["desk"].fund[-1] != second.books["desk"].fund[-1]


def test_a_strong_fake_pod_is_found(market):
    row, run, drawn = mark_fund(market, 5, RULES, CostModel(),
                                LabSetup(pods=4, skilled=1, glimpse=0.6))
    assert row["best_overall_is_skilled"]
    assert row["desk_money_with_skill"] > 0.25
    assert row["desk_active_return"] > row["equal_active_return"]


def test_without_a_glimpse_the_future_is_not_used(market):
    opened = market.open.copy()
    opened[100:] *= 3.0
    other = Market(market.sessions, market.symbols, opened, market.close, market.can_buy,
                   market.can_sell)
    setup = LabSetup(pods=3, skilled=1, glimpse=0.0)
    np.testing.assert_array_equal(make_fund(market, 1, setup).decisions.targets,
                                  make_fund(other, 1, setup).decisions.targets)


def test_reviews_are_monthly():
    days = pd.DatetimeIndex(["2024-01-05", "2024-01-26", "2024-02-02", "2024-02-23", "2024-03-01"])
    assert list(review_points(days)) == [1, 3, 4]


def test_interval_covers_a_known_gap():
    days = pd.bdate_range("2020-01-01", periods=1000)
    noise = pd.Series(np.random.default_rng(3).normal(0, 0.005, 1000), index=days)
    gap = paired_interval(noise + 0.0004, noise * 0)
    assert gap["low"] < 0.0004 * 252 < gap["high"]
    same = paired_interval(noise, noise)
    assert same["gain"] == same["low"] == same["high"] == 0


def test_performance_starts_from_the_money_put_in():
    days = pd.bdate_range("2024-01-01", periods=3)
    lost = pd.Series([-0.2, 0.0, 0.0], index=days)
    assert performance(lost, lost * 0)["max_drawdown"] == pytest.approx(0.2)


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


def test_book_reproduces_alphalabs_own_engine(tmp_path):
    """Same pod, same prices, same costs: two engines, one answer."""

    start, end = "2024-01-02", "2024-06-28"
    engine = create_default_engine()
    full = load_market(engine, "2023-06-01", end)
    keep = {s for s, ok in zip(full.symbols, np.isfinite(full.open).all(axis=0)) if ok}
    engine = CompleteStocks(engine, keep)
    market = load_market(engine, start, end).without_limits()
    repository = StrategyRepository(tmp_path / "pods.db")
    try:
        repository.create_project("pod-reversal", name="Reversal", source=pod("reversal").source,
                                  settings={"lookback_days": 30, "portfolio_value": 1e7})
        run = run_strategy_backtest(repository, "pod-reversal", start, end, engine,
                                    execution_data_policy="illustrative")
    finally:
        repository.close()
    days = np.array([market.position(item["decision_date"]) for item in run.executions])
    targets = np.zeros((len(days), 1, len(market.symbols)))
    for k, item in enumerate(run.executions):
        for symbol, weight in item["target_weights"].items():
            targets[k, 0, market.symbols.index(symbol)] = weight
    book = run_book(market, targets, np.full((len(days), 1), np.nan), days,
                    CostModel(0.00125, 0, 0, 0), pods=("reversal",))
    np.testing.assert_allclose(book.returns.to_numpy(), run.returns.to_numpy(), atol=1e-12)


def test_saved_decisions_round_trip(market, drawn):
    table = pd.DataFrame([
        {"date": "2024-01-05", "pod": "momentum", "weight": 0.4, "stocks": " ".join(market.symbols[:2])},
        {"date": "2024-01-05", "pod": "value", "weight": 0.0, "stocks": np.nan}])
    read = study.to_decisions(table, market)
    assert isinstance(read, PodDecisions)
    assert read.targets[0, read.pods.index("momentum")].sum() == pytest.approx(0.8)
    assert read.targets[0, read.pods.index("value")].sum() == 0


def test_holdout_refuses_to_run_after_a_locked_file_changes(tmp_path):
    files = {name: study._hash(name) for name in study.LOCKED}
    (tmp_path / "frozen.json").write_text(json.dumps({"files": files}))
    assert study.assert_frozen(tmp_path)["files"] == files
    files["desk.py"] = "0" * 64
    (tmp_path / "frozen.json").write_text(json.dumps({"files": files}))
    with pytest.raises(SystemExit, match="desk.py"):
        study.assert_frozen(tmp_path)


def test_freezing_again_after_the_holdout_is_refused(tmp_path):
    (tmp_path / "holdout").mkdir()
    (tmp_path / "holdout" / "summary.json").write_text("{}")
    with pytest.raises(SystemExit, match="opened"):
        study.freeze(tmp_path)

"""Funds built from any saved strategies."""

from __future__ import annotations

import threading
import time

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from alphalab.dataio import create_default_engine
from alphalab.pods import custom, runs
from alphalab.pods.book import run_book
from alphalab.pods.contracts import CostModel
from alphalab.pods.custom import (
    FundError,
    Member,
    build_fund,
    combine,
    find_members,
    findings,
    member_decisions,
    ready_decisions,
)
from alphalab.pods.library import FOUNDING_PODS
from alphalab.pods.market import load_market
from alphalab.pods.mixed import run_mixed_book
from alphalab.pods.runs import FundRuns
from alphalab.strategy.repository import StrategyRepository
from apps.api.main import app

from .helpers import random_market, random_plan, share_count_book

COSTS = CostModel()
PODS = ("a", "b", "c")
READY = [Member("ready:" + pod.id, pod.name, pod.source,
                {"lookback_days": 130, "portfolio_value": 1e7}, True) for pod in FOUNDING_PODS]
BY_ID = {member.id: member for member in READY}


def schedule(count: int, seed: int) -> np.ndarray:
    """One pod trades every time, one every second time and one at random."""

    rng = np.random.default_rng(seed)
    decided = np.ones((count, 3), dtype=bool)
    decided[:, 1] = np.arange(count) % 2 == 0
    decided[1:, 2] = rng.random(count - 1) < 0.4
    return decided


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("crossing", [True, False])
def test_same_schedule_gives_the_locked_books_answer(seed, crossing):
    market = random_market(seed, holes=0.05)
    positions, targets, shares = random_plan(market, seed)
    locked = run_book(market, targets, shares, positions, COSTS, pods=PODS, crossing=crossing)
    mixed = run_mixed_book(market, targets, np.ones(shares.shape, bool), shares, positions, COSTS,
                           pods=PODS, crossing=crossing)
    np.testing.assert_allclose(mixed.fund, locked.fund, rtol=1e-13)
    np.testing.assert_allclose(mixed.pod_equity, locked.pod_equity, rtol=1e-12)
    np.testing.assert_allclose(mixed.cost_market, locked.cost_market, atol=1e-15)


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize("crossing", [True, False])
def test_mixed_schedules_match_a_book_kept_in_share_counts(seed, crossing):
    market = random_market(seed, holes=0.05)
    positions, targets, shares = random_plan(market, seed)
    decided = schedule(len(positions), seed)
    mixed = run_mixed_book(market, targets, decided, shares, positions, COSTS, pods=PODS,
                           crossing=crossing)
    other = share_count_book(market, targets, shares, positions, COSTS, crossing, decided)
    np.testing.assert_allclose(mixed.fund, other, rtol=1e-10)


def test_a_pod_that_did_not_decide_does_not_trade():
    market = random_market(3)
    positions, targets, shares = random_plan(market, 3)
    decided = np.zeros(shares.shape, bool)
    decided[0] = True
    result = run_mixed_book(market, targets, decided, np.full(shares.shape, np.nan), positions,
                            COSTS, pods=PODS)
    assert np.count_nonzero(result.traded_alone) == 1


def test_strategies_keep_their_own_days():
    market = random_market(1)
    days, symbol = market.sessions, market.symbols[0]
    weekly = [(f"{days[i]:%Y-%m-%d}", {symbol: 0.5}) for i in (0, 5, 10)]
    monthly = [(f"{days[5]:%Y-%m-%d}", {symbol: 0.9})]
    plan, decided = combine(market, ("weekly", "monthly"), [weekly, monthly])
    assert decided.tolist() == [[True, False], [True, True], [True, False]]
    assert plan.targets[1, 1, 0] == 0.9 and plan.targets[0, 1].sum() == 0
    with pytest.raises(FundError, match="not in the sample data"):
        combine(market, ("a", "b"), [weekly, [(weekly[0][0], {"999999.SH": 0.1})]])


def test_saved_choices_equal_a_fresh_run_of_the_same_pods():
    """A period that starts mid-week, so a wrong slice would show."""

    start, end = "2023-03-15", "2023-07-20"
    sessions = load_market(create_default_engine(), "2023-01-01", end).sessions
    for pod in ("ready:reversal", "ready:value"):
        fresh = member_decisions(BY_ID[pod], start, end)
        saved = ready_decisions(pod.removeprefix("ready:"), start, end, sessions)
        assert [day for day, _ in fresh] == [day for day, _ in saved]
        for (_, a), (_, b) in zip(fresh, saved):
            assert a.keys() == b.keys()
            assert a == pytest.approx(b)


@pytest.fixture(scope="module")
def fund():
    return build_fund([BY_ID["ready:value"], BY_ID["ready:earnings_yield"],
                       BY_ID["ready:reversal"]], "2022-01-04", "2023-12-29")


def test_a_fund_of_ready_made_pods(fund):
    assert fund["pairs"][0]["first"] == "Value" and fund["pairs"][0]["second"] == "Earnings yield"
    assert fund["findings"][0]["kind"] == "copies"
    assert 1 < fund["separate_bets"] < 3
    assert fund["crossing"]["saved_per_year"] > 0
    assert fund["funds"]["equal"]["annual_return"] > fund["funds"]["separate"]["annual_return"]
    assert sum(item["desk_share"] for item in fund["strategies"]) == pytest.approx(1, abs=1e-3)
    assert fund["desk"]["judged"]
    sizes = {len(values) for values in fund["paths"].values()}
    assert len(sizes) == 1 and fund["paths"]["dates"][-1] == fund["end"]


def test_later_prices_change_nothing_earlier(fund):
    shorter = build_fund([BY_ID["ready:value"], BY_ID["ready:earnings_yield"],
                          BY_ID["ready:reversal"]], "2022-01-04", "2022-12-30")
    days = shorter["paths"]["dates"][:-2]
    for name in ("equal", "desk", "separate", "market"):
        assert fund["paths"][name][:len(days)] == shorter["paths"][name][:len(days)]


def test_a_saved_strategy_joins_ready_made_pods(tmp_path):
    repository = StrategyRepository(tmp_path / "mine.db")
    try:
        members = find_members(repository, ["sdk-v1-default", "ready:quality"])
    finally:
        repository.close()
    steps = []
    result = build_fund(members, "2024-01-02", "2024-04-30",
                        progress=lambda done, total: steps.append((done, total)))
    mine, ready = result["strategies"]
    assert not mine["ready_made"] and ready["ready_made"]
    assert mine["decisions"] < ready["decisions"]
    assert steps == [(1, 2), (2, 2)]
    # Four months is too short for the desk to judge anyone.
    assert not result["desk"]["judged"] and result["findings"][-1]["kind"] == "too_short"


def test_unusable_requests_say_what_to_change(tmp_path):
    repository = StrategyRepository(tmp_path / "none.db")
    try:
        for ids, words in ((["ready:value"], "between 2 and 10"),
                           (["ready:value", "ready:value"], "only once"),
                           (["ready:value", "missing"], "no saved strategy"),
                           (["ready:value", "ready:astrology"], "no saved strategy")):
            with pytest.raises(FundError, match=words):
                find_members(repository, ids)
    finally:
        repository.close()
    pair = [BY_ID["ready:value"], BY_ID["ready:quality"]]
    with pytest.raises(FundError, match="dates between"):
        build_fund(pair, "2020-01-01", "2023-01-01")
    with pytest.raises(FundError, match="60 trading days"):
        build_fund(pair, "2024-01-02", "2024-02-02")
    broken = Member("broken", "Broken idea", "this is not python", {}, False)
    with pytest.raises(FundError, match="Broken idea could not run"):
        build_fund([broken, pair[0]], "2024-01-02", "2024-06-28")


def test_strategies_that_trade_at_the_close_are_refused(monkeypatch):
    class Run:
        executions = [{"activation": "next_session_close", "decision_date": "2024-01-05",
                       "target_weights": {}}]

    monkeypatch.setattr(custom, "run_strategy_backtest", lambda *a, **k: Run)
    closing = Member("closing", "Closing bell", FOUNDING_PODS[0].source, {"lookback_days": 131},
                     False)
    with pytest.raises(FundError, match="closing price"):
        member_decisions(closing, "2024-01-02", "2024-06-28")


@pytest.mark.parametrize("low, high, judged, count, kind", [
    (0.01, 0.05, True, 3, "desk_better"), (-0.05, -0.01, True, 3, "desk_worse"),
    (-0.05, 0.05, True, 3, "desk_unproven"), (0.01, 0.05, False, 3, "too_short"),
    (0.0, 0.0, True, 2, "two_only")])
def test_the_desk_is_only_praised_when_its_whole_range_is_above_zero(low, high, judged, count, kind):
    rows = findings({
        "strategies": [None] * count, "pairs": [], "separate_bets": 1.1,
        "crossing": {"trading_avoided": 0.0, "saved_per_year": 0.0},
        "desk": {"judged": judged, "versus_equal": {"gain": 0.0, "low": low, "high": high}}})
    assert [row["kind"] for row in rows] == ["few_bets", "no_crossing", kind]


def wait_for(answer, seconds=5):
    limit = time.monotonic() + seconds
    while not answer():
        assert time.monotonic() < limit
        time.sleep(0.01)


def test_the_same_question_joins_the_running_fund():
    gate, calls = threading.Event(), []

    def slow(members, start, end, progress):
        calls.append(start)
        progress(1, 2)
        gate.wait(5)
        return {"answer": 42}

    queue = FundRuns(slow)
    pair = [BY_ID["ready:value"], BY_ID["ready:quality"]]
    first = queue.submit(pair, "2024-01-02", "2024-12-31")
    again = queue.submit(pair, "2024-01-02", "2024-12-31")
    assert first["id"] == again["id"]
    wait_for(lambda: queue.get(first["id"])["done"] == 1)
    assert queue.get(first["id"], wait=0.05)["status"] == "running"
    gate.set()
    done = queue.get(first["id"], wait=5)
    assert done["status"] == "succeeded" and done["result"] == {"answer": 42}
    assert len(calls) == 1 and "question" not in done


def test_failures_are_explained_and_can_be_retried():
    def fails(members, start, end, progress):
        raise FundError("Closing bell trades at the closing price.") if start else OSError("/secret")

    queue = FundRuns(fails)
    pair = [BY_ID["ready:value"], BY_ID["ready:quality"]]
    first = queue.submit(pair, "x", "y")
    assert queue.get(first["id"], 5)["error"] == "Closing bell trades at the closing price."
    assert queue.submit(pair, "x", "y")["id"] != first["id"]
    hidden = queue.get(queue.submit(pair, "", "y")["id"], 5)
    assert hidden["status"] == "failed" and "secret" not in hidden["error"]


def test_http_journey(monkeypatch):
    monkeypatch.setattr(runs, "RUNS", FundRuns())
    client = TestClient(app)
    listed = client.get("/api/fund/strategies").json()
    assert sum(item["ready_made"] for item in listed["strategies"]) == 10
    body = {"strategy_ids": ["ready:value", "ready:quality"], "start": "2024-01-02",
            "end": "2024-06-28"}
    assert client.post("/api/fund/runs", json=body).status_code == 422  # no consent
    body["confirm_python_execution"] = True
    started = client.post("/api/fund/runs", json=body)
    assert started.status_code == 202
    done = client.get(f"/api/fund/runs/{started.json()['id']}", params={"wait": 25}).json()
    assert done["status"] == "succeeded"
    tool = client.post("/api/agent/data-tools/fund.build/invoke", json={"input": body}).json()
    assert tool["result"]["separate_bets"] == done["result"]["separate_bets"]
    assert "paths" not in tool["result"]
    wrong = client.post("/api/fund/runs", json=body | {"strategy_ids": ["ready:value", "nope"]})
    assert wrong.status_code == 422 and "no saved strategy" in wrong.json()["detail"]
    assert client.get("/api/fund/runs/unknown").status_code == 404
    assert pd.Timestamp(done["result"]["end"]) == pd.Timestamp("2024-06-28")

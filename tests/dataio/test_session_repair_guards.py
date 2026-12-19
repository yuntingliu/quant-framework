"""Stale plans and job success must not authorize or verify trades by themselves."""

from dataclasses import replace

import pandas as pd
import pytest

from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.repair import RepairPlan, execute_repair, plan_repair
from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.session_coverage import SESSION_RULE

A, B = "000001.SZ", "600000.SH"
MON, TUE, WED, THU, FRI = DAYS = tuple(f"2024-03-{d}" for d in range(11, 16))


def _bars(keys):
    frame = pd.DataFrame(list(keys), columns=["symbol", "date"])
    frame["date"] = pd.to_datetime(frame["date"])
    for field in ("open", "high", "low", "close", "raw_close", "volume", "amount"):
        frame[field] = 10.0
    return frame


def _state(store, symbol, day, value):
    row = _bars([(symbol, day)])[["symbol", "date"]]
    row["paused"] = pd.array([value], dtype="boolean")
    store.write("rq.paused", row)


@pytest.fixture
def market(tmp_path):
    scope = ResearchScope(project_id="repair", symbols=(A, B), start=MON, end=FRI)
    store = RuntimeStore(tmp_path)
    keys = [(symbol, day) for symbol in scope.symbols for day in DAYS]
    store.write("rq.bars", _bars(k for k in keys if k not in {(A, TUE), (A, THU)}))
    store.write("rq.paused", _bars(keys)[["symbol", "date"]].assign(paused=False))
    return store, scope


def _run(store, scope, effect, **kwargs):
    plan = RepairPlan.from_dict(plan_repair(evaluate(scope, store=store)).to_dict())
    assert [s.start for s in plan.steps] == [TUE, THU]
    calls = []

    def submit(request):
        calls.append(request["start"])
        effect(request["start"])
        return {"id": f"fake-{len(calls)}"}

    outcome = execute_repair(
        plan, store=store, submit=submit, wait=lambda _: {"status": "succeeded"}, **kwargs
    )
    return outcome, calls


def test_bar_remedies_never_expand_empty_symbols_or_cross_as_of(market):
    store, scope = market
    payload = evaluate(scope, store=store).to_dict()
    payload["scope"]["as_of"] = WED
    first, second = [f for f in payload["findings"] if f["rule"] == SESSION_RULE]
    first["remedy"]["symbols"] = ["999999.SZ"]
    assert not plan_repair(payload).steps
    first["remedy"].update(symbols=[A], end=FRI)
    [step] = plan_repair(payload).steps
    assert (step.symbols, step.start, step.end) == ((A,), TUE, WED)
    assert second["remedy"]["start"] == THU
    payload["evaluated_rules"] = []
    assert not plan_repair(payload).steps


@pytest.mark.parametrize("change", ["filled", "suspended", "unknown", "pre_listing"])
def test_stale_confirmation_does_not_submit(market, change):
    store, scope = market
    plan = plan_repair(evaluate(scope, store=store))
    if change == "filled":
        store.write("rq.bars", _bars([(A, TUE)]))
    elif change == "pre_listing":
        store.write(
            "rq.instruments",
            pd.DataFrame({"snapshot_date": [FRI], "symbol": [A], "listed_date": [WED]}),
        )
    else:
        _state(store, A, TUE, True if change == "suspended" else None)
    calls = []
    result = execute_repair(plan, store=store, submit=calls.append)
    assert not calls
    assert result.stopped and [s.status for s in result.steps] == ["failed", "skipped"]


def test_recheck_before_each_submission(market):
    store, scope = market

    def effect(day):
        store.write("rq.bars", _bars([(A, day)]))
        _state(store, A, THU, True)

    result, calls = _run(store, scope, effect)
    assert calls == [TUE]
    assert result.stopped and [s.status for s in result.steps] == ["succeeded", "failed"]


@pytest.mark.parametrize("state, filled", [(None, True), (True, True), (True, False)])
def test_job_cannot_replace_open_evidence_with_suspension_or_null(market, state, filled):
    store, scope = market

    def effect(day):
        if filled:
            store.write("rq.bars", _bars([(A, day)]))
        _state(store, A, day, state)

    result, calls = _run(store, scope, effect)
    assert calls == [TUE]
    assert result.stopped and [s.status for s in result.steps] == ["failed", "skipped"]


@pytest.mark.parametrize("failure", ["exception", "not_evaluated"])
def test_failed_recheck_stops_later_jobs(market, failure):
    store, scope = market

    def recheck(current):
        if failure == "exception":
            raise OSError("unreadable")
        return replace(evaluate(current, store=store), evaluated_rules=())

    result, calls = _run(
        store, scope, lambda day: store.write("rq.bars", _bars([(A, day)])), recheck=recheck
    )
    assert calls == [TUE]
    assert result.stopped and [s.status for s in result.steps] == ["failed", "skipped"]


def test_unrelated_unknown_state_does_not_invalidate_repaired_keys(market):
    store, scope = market
    _state(store, B, TUE, None)
    result, calls = _run(store, scope, lambda day: store.write("rq.bars", _bars([(A, day)])))
    assert calls == [TUE, THU]
    assert result.status == "succeeded" and result.status_after == "partial"
    assert all(s.resolved for s in result.steps)


def test_unconfirmed_job_stops_the_remaining_steps(market):
    store, scope = market
    plan = plan_repair(evaluate(scope, store=store))

    def wait(_):
        raise OSError("unreachable")

    result = execute_repair(plan, store=store, submit=lambda _: {"id": "fake"}, wait=wait)
    assert result.stopped and [s.status for s in result.steps] == ["failed", "skipped"]


def test_legacy_catalog_plan_cannot_bypass_session_confirmation(market):
    store, scope = market
    plan = plan_repair(evaluate(scope, store=store))
    broad = replace(plan.steps[0], rules=("coverage.dates",), start=MON, end=FRI)
    calls = []
    result = execute_repair(replace(plan, steps=(broad,)), store=store, submit=calls.append)
    assert not calls and result.stopped
    assert result.steps[0].status == "failed"


@pytest.mark.parametrize("price", [0.0, float("nan"), float("inf")])
def test_placeholder_prices_are_not_verified_as_repaired(market, price):
    store, scope = market

    def effect(day):
        store.write("rq.bars", _bars([(A, day)]).assign(raw_close=price))

    result, calls = _run(store, scope, effect)
    assert calls == [TUE]
    assert result.stopped and [s.status for s in result.steps] == ["failed", "skipped"]

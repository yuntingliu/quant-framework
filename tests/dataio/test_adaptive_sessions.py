"""Exact session targets, bounded execution, and stored-report compatibility."""

from __future__ import annotations

import json
from dataclasses import replace

import pandas as pd
import pytest

from alphalab.dataio import session_coverage
from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.repair import RepairPlan, execute_repair, plan_repair
from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.session_coverage import SESSION_RULE, market_sessions

A, B = "600000.SH", "000001.SZ"
DAYS = market_sessions(pd.Timestamp("2014-10-01"), pd.Timestamp("2025-12-31"))[0]
DATES = DAYS.strftime("%Y-%m-%d").tolist()


def _sample(root, holes, *, size=244, unknown=(), paused=(), symbols=(A, B)):
    store = RuntimeStore(root)
    keys = [(s, i) for s in symbols for i in range(size)]
    bars = pd.DataFrame([(s, DAYS[i]) for s, i in keys], columns=["symbol", "date"])
    flags = bars.assign(paused=[k in paused for k in keys])
    for col in ("open", "low", "high", "close", "raw_close", "volume", "amount"):
        bars[col] = 1.0
    store.write("rq.bars", bars.loc[[k not in holes for k in keys]])
    store.write("rq.paused", flags.loc[[k not in unknown for k in keys]])
    return store, ResearchScope("adaptive", symbols, DATES[0], DATES[size - 1]), bars


def _targets(plan):
    steps = list(plan.iter_steps()) if hasattr(plan, "iter_steps") else plan.steps
    targets = [
        (symbol, i)
        for step in steps
        if step.dataset == "bars"
        for symbol in step.symbols
        for i in range(DATES.index(step.start), DATES.index(step.end) + 1)
    ]
    assert len(targets) == len(set(targets))
    return set(targets)


@pytest.mark.parametrize("count", [1, 99, 100, 101, 500, 1001])
def test_discrete_keys_survive_storage_and_batching(tmp_path, count):
    holes = {(s, 2 * i + 1) for s in (A, B) for i in range(count)}
    store, scope, _ = _sample(tmp_path, holes, size=count * 2 + 1)
    report = evaluate(scope, store=store)
    record = json.loads(json.dumps(report.to_dict(), allow_nan=False))
    plan = plan_repair(record)
    assert _targets(plan) == holes
    assert report.status == "blocked"
    if count <= 100:
        assert len(plan.steps) == count
        assert "batches" not in plan.to_dict()
    else:
        assert not plan.steps and len(plan.batches) == (count + 99) // 100
        stored = RepairPlan.from_dict(json.loads(json.dumps(plan.to_dict())))
        assert stored.digest == plan.digest and _targets(stored) == holes
        assert all(len(batch) <= 100 for batch in stored.batches)
        assert [s for i in range(len(plan.batches)) for s in plan.for_batch(i).steps] == list(
            plan.iter_steps()
        )
        assert execute_repair(plan, store=store).stopped


def test_two_categories_conflict_and_cutoff(tmp_path):
    known = {(A, i) for i in range(1, 243, 2)}
    unknown = {(B, i) for i in range(1, 243, 2)}
    conflict = (A, 3)
    store, scope, _ = _sample(tmp_path, known | unknown, unknown=unknown)
    [p] = store.catalog.files("rq.paused", start=DAYS[3], end=DAYS[3])
    states = pd.read_parquet(p)
    extra = states.loc[states.date.eq(DAYS[3]) & states.symbol.eq(A)].assign(paused=True)
    pd.concat([states, extra]).to_parquet(p, index=False)
    store.write(
        "rq.instruments",
        pd.DataFrame(
            {
                "symbol": [A],
                "snapshot_date": [DAYS[230]],
                "listed_date": [DAYS[160]],
                "retrieved_at": [DAYS[232]],
            }
        ),
    )
    report = evaluate(replace(scope, as_of=DATES[231], symbols=(A, B, "X.US")), store=store)
    expected = {(A, i) for i in range(1, 232, 2)} - {conflict}
    assert _targets(plan_repair(report, include_warnings=True)) == expected
    summary = report.data_version["session_coverage"]
    assert (summary["missing_keys"], summary["unknown_keys"]) == (115, 117)
    assert not report.complete and report.status == "blocked"
    assert len([f for f in report.findings if f.evidence.get("ranges")]) == 2


def test_runs_across_window_and_year_with_lifetime_and_suspension(tmp_path):
    year = next(i for i in range(1, 100) if DAYS[i].year != DAYS[i - 1].year)
    holes = {(B, i) for i in range(1, 240, 2)} | {(A, i) for i in range(1, 245)}
    paused = {(A, 129)}
    store, scope, _ = _sample(tmp_path, holes, size=246, paused=paused)
    store.write(
        "rq.instruments",
        pd.DataFrame(
            {
                "symbol": [A],
                "snapshot_date": [DAYS[245]],
                "listed_date": [DAYS[0]],
                "de_listed_date": [DAYS[192]],
            }
        ),
    )
    report = evaluate(scope, store=store)
    plan = plan_repair(report)
    assert _targets(plan) == {(s, i) for s, i in holes - paused if s == B or i < 192}
    assert 1 < year < 128
    assert any(s.start == DATES[1] and s.end == DATES[128] for s in plan.iter_steps())
    assert report.data_version["session_coverage"]["suspended_without_bar"] == 1


def test_long_run_is_one_request(tmp_path):
    holes = {(s, i) for s in (A, B) for i in range(1, 1002)}
    store, scope, _ = _sample(tmp_path, holes, size=1003)
    plan = plan_repair(evaluate(scope, store=store))
    assert len(plan.steps) == 1 and _targets(plan) == holes


def test_detail_budget_is_explicit_and_category_local(tmp_path, monkeypatch):
    known = {(A, 2)}
    unknown = {(B, i) for i in range(1, 235, 2)}
    store, scope, _ = _sample(tmp_path, known | unknown, unknown=unknown)
    monkeypatch.setattr(session_coverage, "MAX_DETAIL_RANGES", 105)
    report = evaluate(scope, store=store)
    assert not report.complete and _targets(plan_repair(report)) == known
    assert report.data_version["session_coverage"]["incomplete"] == ["unknown_keys"]
    assert any("budget" in f.message and f.rule == SESSION_RULE for f in report.findings)
    store, scope, _ = _sample(tmp_path / "confirmed", unknown)
    report = evaluate(scope, store=store)
    assert report.status == "blocked" and not report.complete and not _targets(plan_repair(report))
    assert report.data_version["session_coverage"]["incomplete"] == ["missing_keys"]


@pytest.mark.parametrize("effect", ["ok", "unchanged", "invalid_ohlc", "stale"])
def test_batch_has_the_same_live_guards_as_legacy_steps(tmp_path, effect):
    holes = {(A, 2 * i + 1) for i in range(101)}
    store, scope, bars = _sample(tmp_path, holes)
    plan = plan_repair(evaluate(scope, store=store))
    last = plan.for_batch(1)
    assert len(last.steps) == 1
    calls = []
    if effect == "stale":
        store.write("rq.paused", bars.iloc[[201]][["date", "symbol"]].assign(paused=True))

    def submit(request):
        calls.append(request)
        if effect != "unchanged":
            row = bars.iloc[[201]].copy()
            if effect == "invalid_ohlc":
                row["high"] = 0.5
            store.write("rq.bars", row)
        return {"id": "offline"}

    old = RepairPlan.from_dict(last.to_dict())
    outcome = execute_repair(
        old, store=store, submit=submit, wait=lambda _: {"status": "succeeded"}
    )
    assert len(calls) == int(effect != "stale")
    assert outcome.status == ("succeeded" if effect == "ok" else "failed")
    assert outcome.stopped == (effect != "ok")
    with pytest.raises(ValueError):
        plan.for_batch(-1)


def test_legacy_plan_cannot_exceed_the_task_budget(tmp_path):
    store, scope, _ = _sample(tmp_path, {(A, 1)}, size=4)
    plan = plan_repair(evaluate(scope, store=store))
    old = replace(plan, steps=plan.steps * 101)
    result = execute_repair(old, store=store, submit=lambda _: pytest.fail("must not submit"))
    assert result.stopped and result.status == "failed" and "budget" in result.message


def test_adaptive_scan_does_not_reread_partitions(tmp_path, monkeypatch):
    from alphalab.dataio import readiness

    store, scope, _ = _sample(tmp_path, {(A, i) for i in range(1, 242, 2)})
    ctx = readiness._Context(store, scope)
    counts = []
    collect = ctx.collect

    def read_once(dataset, *args, **kwargs):
        counts.append(dataset)
        return collect(dataset, *args, **kwargs)

    monkeypatch.setattr(ctx, "collect", read_once)
    readiness._rule_session_coverage(ctx)
    assert ctx.session_evidence["segmented"]
    assert counts == ["rq.bars", "rq.paused"]
    limited = evaluate(replace(scope, max_rows=1), store=store)
    assert not limited.complete and limited.status != "ready"
    assert not limited.data_version["session_coverage"]["scan_complete"]


@pytest.mark.parametrize("kind", ["zero", "ohlc", "suspended"])
def test_corrupt_requested_bars_do_not_pass_or_trigger_a_download(tmp_path, kind):
    store, scope, bars = _sample(tmp_path, set(), size=4)
    scope = replace(scope, fields={"rq.bars": ("open", "high", "low", "close", "volume")})
    if kind == "suspended":
        store.write("rq.paused", bars.iloc[[1]][["date", "symbol"]].assign(paused=True))
    else:
        bars.loc[1, "open" if kind == "zero" else "high"] = 0 if kind == "zero" else 0.5
        store.write("rq.bars", bars)
    report = evaluate(scope, store=store)
    assert any(f.rule == "coverage.fields" and f.level == "blocked" for f in report.findings)
    assert not list(plan_repair(report, include_warnings=True).iter_steps())


@pytest.mark.parametrize("dataset", ["rq.instruments", "rq.paused"])
def test_numeric_future_retrieval_does_not_authorize_or_excuse_a_gap(tmp_path, dataset):
    holes = {(A, i) for i in range(1, 242, 2)}
    store, scope, _ = _sample(tmp_path, holes)
    old = plan_repair(evaluate(scope, store=store)).for_batch(0)
    if dataset == "rq.instruments":
        store.write(
            dataset,
            pd.DataFrame(
                {
                    "symbol": [A],
                    "snapshot_date": [DAYS[243]],
                    "listed_date": [DAYS[120]],
                    "retrieved_at": [20250312],
                }
            ),
        )
        assert _targets(plan_repair(evaluate(scope, store=store))) == holes
    else:
        for path in store.catalog.files(dataset):
            pd.read_parquet(path).assign(retrieved_at=20250312).to_parquet(path, index=False)
        report = evaluate(scope, store=store)
        assert report.data_version["session_coverage"]["unknown_keys"] == len(holes)
        assert not _targets(plan_repair(report))
        result = execute_repair(old, store=store, submit=lambda _: pytest.fail("future evidence"))
        assert result.stopped


def test_incomplete_ohlc_still_checks_observable_bounds(tmp_path):
    store, scope, bars = _sample(tmp_path, {(A, 1)}, size=3)
    plan = plan_repair(evaluate(scope, store=store))

    def submit(_):
        [path] = store.catalog.files("rq.bars")
        bars.drop(columns="open").assign(high=0.5).to_parquet(path, index=False)
        return {"id": "invalid"}

    result = execute_repair(
        plan, store=store, submit=submit, wait=lambda _: {"status": "succeeded"}
    )
    assert result.status == "failed" and result.stopped

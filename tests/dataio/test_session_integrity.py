"""Minimal live-readiness regression cases, using disposable local data only."""

from __future__ import annotations

import json
from dataclasses import replace

import pandas as pd
import pytest

from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.repair import execute_repair, plan_repair
from alphalab.dataio.runtime import RuntimeStore


@pytest.fixture
def market(tmp_path):
    store = RuntimeStore(tmp_path)
    scope = ResearchScope("integrity", ("600000.SH",), "2024-03-11", "2024-03-15")
    bars = pd.DataFrame({"symbol": scope.symbols[0], "date": pd.date_range(scope.start, scope.end)})
    for column in ("open", "high", "low", "close", "raw_close", "volume", "amount"):
        bars[column] = 10.0
    store.write("rq.bars", bars)
    store.write("rq.paused", bars[["symbol", "date"]].assign(paused=False))
    [path] = store.catalog.files("rq.bars")
    return scope, store, bars, path


@pytest.mark.parametrize(
    "value,all_rows", [(float("inf"), True), (float("inf"), False), (0.0, False)]
)
def test_invalid_close_blocks_and_report_is_strict_json(market, value, all_rows):
    scope, store, bars, path = market
    bars.loc[slice(None) if all_rows else 2, "close"] = value
    bars.to_parquet(path, index=False)
    report = evaluate(scope, store=store)
    json.dumps(report.to_dict(), allow_nan=False)
    assert report.status == "blocked"


@pytest.mark.parametrize("column", ["field", "value"])
def test_malformed_only_factor_partition_returns_report(market, column):
    scope, store, bars, _ = market
    scope = replace(scope, fields={"rq.daily_factors": ("roe",)})
    factors = bars[["date", "symbol"]].assign(field="roe", value=1.0)
    store.write("rq.daily_factors", factors.drop(columns=column))
    report = evaluate(scope, store=store)
    assert report.status != "ready"
    assert any(f.rule == "schema.partitions" for f in report.findings)


def test_duplicate_daily_keys_with_different_times_are_blocked(market):
    scope, store, bars, path = market
    duplicate = bars.iloc[[2]].copy()
    duplicate["date"] += pd.Timedelta(hours=15)
    duplicate["close"] = duplicate["raw_close"] = duplicate["high"] = 11.0
    pd.concat([bars, duplicate], ignore_index=True).to_parquet(path, index=False)
    report = evaluate(scope, store=store)
    assert report.status == "blocked"
    assert any(f.rule == "keys.duplicates" and f.level == "blocked" for f in report.findings)
    assert not plan_repair(report).steps


@pytest.mark.parametrize(
    "value", [None, float("inf"), float("-inf")], ids=["absent", "positive_inf", "negative_inf"]
)
def test_unusable_required_volume_stops_later_repairs(market, value):
    scope, store, bars, path = market
    scope = replace(scope, fields={"rq.bars": ("volume",)})
    bars.drop([1, 3]).to_parquet(path, index=False)
    plan = plan_repair(evaluate(scope, store=store))
    assert len(plan.steps) == 2
    calls = []

    def submit(request):
        calls.append(request["start"])
        target = bars.loc[bars["date"].eq(pd.Timestamp(request["start"]))].copy()
        if value is None:
            target = target.drop(columns="volume")
        else:
            target["volume"] = value
        store.write("rq.bars", target)
        return {"id": "mock"}

    outcome = execute_repair(
        plan, store=store, submit=submit, wait=lambda _: {"status": "succeeded"}
    )
    assert calls == ["2024-03-12"]
    assert outcome.stopped and outcome.status == "failed"
    assert [step.status for step in outcome.steps] == ["failed", "skipped"]


@pytest.mark.parametrize("kind", ["int", "mixed", "timezone", "hour", "utc"])
def test_catalog_and_session_keys_use_same_local_day(market, kind):
    scope, store, bars, path = market
    dates = bars.date
    if kind == "int":
        bars["date"] = dates.dt.strftime("%Y%m%d").astype(int)
    elif kind == "mixed":
        bars["date"] = dates.dt.strftime("%Y-%m-%d")
        bars.loc[2, "date"] = "20240313"
    elif kind in {"timezone", "utc"}:
        local = dates.dt.tz_localize("Asia/Shanghai")
        bars["date"] = local if kind == "timezone" else local.dt.tz_convert("UTC")
    else:
        bars = bars.iloc[:1].copy()
        bars["date"] += pd.Timedelta(hours=15)
        scope = replace(scope, end=scope.start, as_of=scope.start)
    bars.to_parquet(path, index=False)
    report = evaluate(scope, store=store)
    assert report.status == "ready"
    assert not plan_repair(report).steps


def test_bad_date_is_not_a_confirmed_gap(market):
    scope, store, bars, path = market
    bars["date"] = bars.date.dt.strftime("%Y-%m-%d")
    bars.loc[2, "date"] = "2024-03-00"
    bars.to_parquet(path, index=False)
    report = evaluate(scope, store=store)
    assert not report.complete
    assert not plan_repair(report).steps


@pytest.mark.parametrize("column", ["close", "raw_close", "volume"])
def test_nonfinite_required_column_is_unusable(market, column):
    scope, store, bars, path = market
    bars[column] = float("inf")
    bars.to_parquet(path, index=False)
    scope = replace(scope, fields={"rq.bars": (column,)})
    report = evaluate(scope, store=store)
    assert report.status == "blocked"
    assert not plan_repair(report).steps
    json.dumps(report.to_dict(), allow_nan=False)

"""Scope, partition and evidence boundaries for session coverage."""

from dataclasses import replace

import pandas as pd
import pytest

from alphalab.dataio import readiness
from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.repair import plan_repair
from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.session_coverage import SESSION_RULE, market_sessions

A = "000001.SZ"
MON, TUE, WED = "2024-03-11", "2024-03-12", "2024-03-13"
SCOPE = ResearchScope("session-boundaries", (A,), MON, WED)


def _rows(*dates):
    return pd.DataFrame({"date": pd.to_datetime(dates), "symbol": A})


def _write_bars(store, *dates):
    bars = _rows(*dates)
    for column in ("open", "high", "low", "close", "volume", "amount", "raw_close"):
        bars[column] = 10.0
    store.write("rq.bars", bars)


def test_mixed_venues_cannot_trigger_catalog_wide_bar_repair(tmp_path):
    store = RuntimeStore(tmp_path)
    store.write("rq.paused", _rows(MON, TUE, WED).assign(paused=[True, False, False]))
    scope = replace(SCOPE, symbols=(A, "EXAMPLE.US", "BAD.SH"), as_of=TUE)
    report = evaluate(scope, store=store)
    assert not report.complete
    [step] = plan_repair(report).steps
    assert (step.symbols, step.start, step.end) == ((A,), TUE, TUE)
    assert report.data_version["session_coverage"]["candidate_keys"] == 2


def test_no_catalog_bars_when_suspended_throughout(tmp_path):
    store = RuntimeStore(tmp_path)
    store.write("rq.paused", _rows(MON, TUE, WED).assign(paused=True))
    report = evaluate(SCOPE, store=store)
    assert report.status == "ready" and report.complete
    assert report.data_version["session_coverage"]["suspended_without_bar"] == 3
    assert not plan_repair(report).steps


def test_future_keys_do_not_spend_the_budget_or_poison_prices(tmp_path):
    store = RuntimeStore(tmp_path)
    _write_bars(store, MON, TUE, WED)
    store.write("rq.paused", _rows(MON, TUE, WED).assign(paused=False))
    [path] = store.catalog.files("rq.bars")
    bars = pd.read_parquet(path)
    later = bars.loc[bars.date.eq(pd.Timestamp(WED))].assign(raw_close=0.0)
    pd.concat([bars, later], ignore_index=True).to_parquet(path)
    # Two sessions each for the grid, bar keys, suspension and price checks.
    report = evaluate(replace(SCOPE, as_of=TUE, max_rows=8), store=store)
    assert report.status == "ready" and report.complete
    assert report.data_version["session_coverage"]["observed_keys"] == 2


def test_too_large_grid_does_not_consume_other_rules_budget(tmp_path, monkeypatch):
    store = RuntimeStore(tmp_path)
    _write_bars(store, MON, TUE, WED)
    store.write("rq.paused", _rows(MON, TUE, WED).assign(paused=False))
    monkeypatch.setattr(readiness, "MAX_SESSION_KEYS", 2)
    report = evaluate(replace(SCOPE, max_rows=9), store=store)
    [finding] = report.findings
    assert finding.rule == SESSION_RULE and finding.evidence["keys"] == 3
    assert report.status == "partial" and not plan_repair(report).steps


@pytest.mark.parametrize("column", ["date", "symbol", "raw_close"])
def test_incomplete_bar_partition_never_triggers_bulk_repair(tmp_path, column):
    store = RuntimeStore(tmp_path)
    _write_bars(store, MON, TUE, WED)
    store.write("rq.paused", _rows(MON, TUE, WED).assign(paused=False))
    [path] = store.catalog.files("rq.bars")
    pd.read_parquet(path).drop(columns=[column]).to_parquet(path)
    scope = replace(SCOPE, fields={"rq.bars": (column,)})
    report = evaluate(scope, store=store)
    assert not report.complete and any(f.rule == "schema.partitions" for f in report.findings)
    assert not plan_repair(report, include_warnings=True).steps


def test_unreadable_partition_does_not_look_like_absent_prices(tmp_path):
    store = RuntimeStore(tmp_path)
    _write_bars(store, MON)
    store.write("rq.paused", _rows(MON, TUE, WED).assign(paused=False))
    [path] = store.catalog.files("rq.bars")
    path.write_bytes(b"invalid parquet")
    report = evaluate(SCOPE, store=store)
    assert not report.complete and SESSION_RULE not in report.evaluated_rules
    assert not plan_repair(report).steps


@pytest.mark.parametrize(
    "retrieved_at,expected",
    [("2024-03-13 15:59:59", "ready"), ("2024-03-13 16:00:00", "partial")],
)
def test_backfilled_reference_snapshot_respects_shanghai_cutoff(tmp_path, retrieved_at, expected):
    store = RuntimeStore(tmp_path)
    _write_bars(store, TUE, WED)
    store.write("rq.paused", _rows(TUE, WED).assign(paused=False))
    store.write(
        "rq.instruments",
        pd.DataFrame(
            {
                "symbol": [A],
                "snapshot_date": [TUE],
                "listed_date": [TUE],
                "retrieved_at": [pd.Timestamp(retrieved_at)],
            }
        ),
    )
    report = evaluate(SCOPE, store=store)
    assert report.status == expected
    assert not plan_repair(report).steps


def test_case_and_local_filename_do_not_break_coverage(tmp_path):
    store = RuntimeStore(tmp_path)
    _write_bars(store, MON, TUE, WED)
    store.write("rq.paused", _rows(MON, TUE, WED).assign(paused=False))
    [path] = store.catalog.files("rq.bars")
    pd.read_parquet(path).assign(symbol=A.lower()).to_parquet(path)
    path.rename(path.with_name("行情.parquet"))
    report = evaluate(SCOPE, store=store)
    assert report.status == "ready" and report.complete


def test_date_range_uses_exchange_closures_including_makeup_weekends():
    # SSE 2024 holiday notice. Feb 18 was a working Sunday, not a trading day.
    days, _ = market_sessions(pd.Timestamp("2024-02-08"), pd.Timestamp("2024-02-19"))
    assert list(days.strftime("%Y-%m-%d")) == ["2024-02-08", "2024-02-19"]
    days, _ = market_sessions(pd.Timestamp("2025-01-27"), pd.Timestamp("2025-02-05"))
    assert list(days.strftime("%Y-%m-%d")) == ["2025-01-27", "2025-02-05"]

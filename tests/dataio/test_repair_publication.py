"""Offline supplier faults must not alter trusted bars or checkpoint a failed step."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.repair import execute_repair, plan_repair
from alphalab.dataio.rq_sync import RQAcquirer
from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.sync import RQSyncService

A, B = "600000.SH", "600001.SH"
DATES = ("2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08")


def _market(root, *, days=DATES, holes=(1,)):
    store = RuntimeStore(root)
    scope = ResearchScope("repair", (A,), days[0], days[-1])
    bars = pd.DataFrame({"symbol": A, "date": pd.to_datetime(days)})
    for name in ("open", "close", "raw_open", "raw_close"):
        bars[name] = 9.0
    for prefix in ("", "raw_"):
        bars[prefix + "low"] = 8.0
        bars[prefix + "high"] = 10.0
    bars["volume"] = 3.0
    bars["amount"] = 2700.0
    store.write("rq.bars", pd.concat([bars.drop(list(holes)), bars.assign(symbol=B)]))
    store.write("rq.paused", bars[["date", "symbol"]].assign(paused=False))
    plan = plan_repair(evaluate(scope, store=store))
    assert plan.steps
    return store, scope, plan, bars


class _Vendor:
    """Real RQ adapters and a fake get_price, with independent raw and adjusted legs."""

    def __init__(self, fault="ok", *, fail_date=None):
        self.fault = fault
        self.fail_date = fail_date
        self.calls = []

    def connect(self):
        return self

    def get_price(self, identifiers, *, start_date, end_date, adjust_type, **kwargs):
        self.calls.append((tuple(identifiers), start_date, end_date, adjust_type))
        raw = adjust_type == "none"
        fault = self.fault if self.fail_date in {None, start_date} else "ok"
        dates = list(pd.bdate_range(start_date, end_date))
        if fault in {"extra_date", "extra_raw"} and (raw or fault == "extra_date"):
            dates.append(pd.Timestamp(DATES[0]))
        if fault == "extra_symbol":
            identifiers = identifiers + ["600001.XSHG"]
        if fault == "weekend":
            dates.append(pd.Timestamp("2024-01-06"))
        if fault == "missing":
            dates.pop()
        if fault == "bad_date":
            dates.append(pd.NaT)
        frame = pd.DataFrame(
            dict(open=10.0, high=11.0, low=9.0, close=10.0, volume=500.0, total_turnover=5000.0),
            index=pd.MultiIndex.from_product([identifiers, dates], names=["order_book_id", "date"]),
        )
        if fault in {"duplicate", "conflict"} and raw:
            duplicate = frame.iloc[:1].copy()
            if fault == "conflict":
                duplicate["close"] = 10.5
            frame = pd.concat([frame, duplicate])
        if fault == "no_raw_close" and raw:
            del frame["close"]
        if fault == "no_volume" and not raw:
            del frame["volume"]
        if isinstance(fault, tuple) and raw == fault[0]:
            frame[fault[1]] = fault[2]
        return frame


def _run(store, plan, vendor, *, chunk_days=366):
    service = RQSyncService(store.root, acquirer=RQAcquirer(vendor, retries=1))

    def submit(request):
        job = store.operations.create_job({**request, "bar_chunk_days": chunk_days})
        return service.run(job)

    return execute_repair(plan, store=store, submit=submit, wait=store.operations.get_job)


def _files(store):
    return {path.name + str(path.parent): path.read_bytes() for path in store.catalog.files("rq.bars")}


def _checkpoints(store):
    with sqlite3.connect(store.operations.path) as db:
        return db.execute("SELECT checkpoint FROM sync_checkpoints WHERE dataset_id='rq.bars'").fetchall()


@pytest.mark.parametrize(
    "fault",
    [
        "extra_date", "extra_symbol", "extra_raw", "missing", "bad_date", "conflict", "duplicate",
        "no_raw_close", "no_volume",
        (True, "high", 8.0), (False, "high", 8.0), (True, "open", 8.0), (False, "close", 12.0),
        (False, "low", 0), (True, "low", -1), (False, "volume", -1),
        (False, "total_turnover", -1), (False, "open", float("nan")),
        (True, "close", float("inf")), (False, "volume", -float("inf")),
    ],
)
def test_invalid_step_is_never_published(tmp_path, fault):
    store, scope, plan, _ = _market(tmp_path, holes=(1, 2))
    before = _files(store)
    vendor = _Vendor(fault)
    outcome = _run(store, plan, vendor)
    assert outcome.stopped and outcome.status == "failed"
    assert _files(store) == before
    assert _checkpoints(store) == []
    report = evaluate(scope, store=store)
    assert report.status == "blocked" and plan_repair(report).steps == plan.steps
    assert len(vendor.calls) == 2
    with sqlite3.connect(store.operations.path) as db:
        row = db.execute("SELECT report_json FROM quality_runs WHERE status='failed'").fetchone()
        assert row and outcome.steps[0].job_id in row[0]


def test_non_trading_day_in_authorized_interval_rejected(tmp_path):
    days = (*DATES, "2024-01-09")
    store, _, plan, _ = _market(tmp_path, days=days, holes=(3, 4))
    before = _files(store)
    result = _run(store, plan, _Vendor("weekend"))
    assert result.stopped and _files(store) == before


def test_chunked_success_preserves_other_keys_and_blocks_stale_replay(tmp_path):
    store, scope, plan, _ = _market(tmp_path, holes=(1, 2))
    before = store.read("rq.bars")
    vendor = _Vendor()
    result = _run(store, plan, vendor, chunk_days=1)
    assert result.status == "succeeded" and len(vendor.calls) == 4
    assert evaluate(scope, store=store).status == "ready"
    after = store.read("rq.bars")
    key = ["date", "symbol"]
    assert not after.duplicated(key).any()
    pd.testing.assert_frame_equal(
        before.set_index(key), after.set_index(key).loc[before.set_index(key).index], check_exact=True
    )
    assert len(after) == len(before) + 2
    assert _checkpoints(store) == [("complete",)]
    assert _run(store, plan, vendor).stopped and len(vendor.calls) == 4


def test_multi_step_stops_after_failure_and_retries_only_remaining_gaps(tmp_path):
    days = (*DATES, "2024-01-09", "2024-01-10")
    store, scope, plan, _ = _market(tmp_path, days=days, holes=(1, 3, 5))
    result = _run(store, plan, _Vendor("extra_date", fail_date=days[3]))
    assert [step.status for step in result.steps] == ["succeeded", "failed", "skipped"]
    assert _checkpoints(store) == [("complete",)]
    assert store.read("rq.bars").query("symbol == @A")["close"].tolist() == [9, 10, 9, 9, 9]
    remaining = plan_repair(evaluate(scope, store=store))
    assert [step.start for step in remaining.steps] == [days[3], days[5]]
    assert _run(store, remaining, _Vendor()).status == "succeeded"
    assert evaluate(scope, store=store).status == "ready"


@pytest.mark.parametrize("effect", ["extra", "invalid", "partial", "empty", "split", "failure"])
def test_injected_runtime_writer_must_also_match_the_step(tmp_path, effect):
    store, _, plan, bars = _market(tmp_path, holes=(1, 2))
    before = _files(store)

    def submit(request):
        target = bars.iloc[[1, 2]].copy()
        if effect == "extra":
            target = pd.concat([target, bars.iloc[[0]].assign(close=9.5)])
        if effect == "invalid":
            target["high"] = 8
        if effect == "split":
            store.write("rq.bars", target.iloc[:1])
            target = target.iloc[1:]
        if effect != "empty":
            store.write("rq.bars", target.iloc[:1] if effect == "partial" else target)
        return {"id": "offline"}

    outcome = execute_repair(
        plan, store=store, submit=submit,
        wait=lambda _: {"status": "failed" if effect == "failure" else "succeeded"},
    )
    if effect == "split":
        assert outcome.status == "succeeded"
    else:
        assert outcome.status == "failed" and _files(store) == before


def test_partial_publication_rolls_back_both_months(monkeypatch, tmp_path):
    days = ("2024-01-30", "2024-01-31", "2024-02-01", "2024-02-02")
    store, scope, plan, _ = _market(tmp_path, days=days, holes=(1, 2))
    before = _files(store)
    second = sorted(store.catalog.files("rq.bars"))[1]
    replace = Path.replace

    def interrupt(self, target):
        if target == second:
            raise OSError("second partition unavailable")
        return replace(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        result = _run(store, plan, _Vendor())
    assert result.status == "failed" and _files(store) == before
    assert _checkpoints(store) == []
    assert _run(store, plan, _Vendor()).status == "succeeded"
    assert evaluate(scope, store=store).status == "ready"


def test_quality_failure_leaves_no_checkpoint_or_data(monkeypatch, tmp_path):
    store, _, plan, _ = _market(tmp_path)
    before = _files(store)
    monkeypatch.setattr("alphalab.dataio.sync.validate_dataset", lambda *a, **k: {"status": "failed"})
    assert _run(store, plan, _Vendor()).status == "failed"
    assert _files(store) == before and not _checkpoints(store)


def test_later_chunk_failure_cannot_commit_first_chunk(tmp_path):
    store, _, plan, _ = _market(tmp_path, holes=(1, 2))
    before = _files(store)
    vendor = _Vendor("missing", fail_date=DATES[2])
    assert _run(store, plan, vendor, chunk_days=1).status == "failed"
    assert _files(store) == before and not _checkpoints(store)


def test_normal_sync_rejects_unrequested_symbol_even_on_valid_date(tmp_path):
    store, _, _, _ = _market(tmp_path)
    before = _files(store)
    job = store.operations.create_job({
        "datasets": ["bars"], "symbols": [A], "force": True, "start": DATES[1], "end": DATES[1],
    })
    service = RQSyncService(tmp_path, acquirer=RQAcquirer(_Vendor("extra_symbol"), retries=1))
    assert service.run(job)["status"] == "failed"
    assert _files(store) == before


def test_optional_integer_metadata_cannot_be_rounded_by_concat(tmp_path):
    store, _, plan, _ = _market(tmp_path)
    before = store.read("rq.bars").assign(reference=2**53 + 1)
    [path] = store.catalog.files("rq.bars")
    before.to_parquet(path, index=False)
    assert store.read("rq.bars")["reference"].iloc[0].item() == 2**53 + 1
    assert _run(store, plan, _Vendor()).status == "succeeded"
    values = store.read("rq.bars")["reference"].dropna()
    assert len(values) == len(before)
    assert all(int(value) == 2**53 + 1 for value in values)


def test_process_death_leaves_valid_month_and_requires_fresh_plan(tmp_path):
    days = ("2024-01-30", "2024-01-31", "2024-02-01", "2024-02-02")
    store, scope, original, _ = _market(tmp_path, days=days, holes=(1, 2))
    first = sorted(store.catalog.files("rq.bars"))[0]
    child = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import test_repair_publication as t
store = t.RuntimeStore(sys.argv[2])
scope = t.ResearchScope('repair', (t.A,), '2024-01-30', '2024-02-02')
plan = t.plan_repair(t.evaluate(scope, store=store))
replace = Path.replace
def die(self, target):
    result = replace(self, target)
    if target == Path(sys.argv[3]):
        os._exit(17)
    return result
Path.replace = die
t._run(store, plan, t._Vendor())
"""
    result = subprocess.run(
        [sys.executable, "-c", child, str(Path(__file__).parent), str(tmp_path), str(first)],
        timeout=30, check=False,
    )
    assert result.returncode == 17 and not _checkpoints(store)
    assert not store.operations.recover_jobs()
    assert store.operations.list_jobs()[0]["status"] == "interrupted"
    assert _run(store, original, _Vendor()).stopped
    fresh = plan_repair(evaluate(scope, store=store))
    assert [(step.start, step.end) for step in fresh.steps] == [(days[2], days[2])]
    assert _run(store, fresh, _Vendor()).status == "succeeded"
    after = store.read("rq.bars")
    assert after.query("symbol == @A")["close"].tolist() == [9, 10, 10, 9]
    assert after.query("symbol == @B")["close"].tolist() == [9, 9, 9, 9]
    assert evaluate(scope, store=store).status == "ready"

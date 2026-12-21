"""Scope and read-back guarantees beyond the daily price dataset."""

from dataclasses import replace

import pandas as pd
import pytest

from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.repair import RepairPlan, execute_repair, plan_repair
from alphalab.dataio.rq_sync import RQAcquirer
from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.sync import RQSyncService, SyncRequest

A, B = "600000.SH", "600001.SH"
IDX_A, IDX_B = "000016.SH", "000300.SH"
START, END = "2024-01-02", "2024-01-08"
SCOPE = ResearchScope("scope", (A,), START, END)
DATES = pd.bdate_range(START, END, name="date")


@pytest.fixture
def store(tmp_path):
    runtime = RuntimeStore(tmp_path)
    bars = pd.DataFrame({"symbol": A, "date": DATES})
    for field in ("open", "high", "low", "close", "raw_close", "volume", "amount"):
        bars[field] = 10.
    runtime.write("rq.bars", bars)
    runtime.write("rq.paused", bars[["date", "symbol"]].assign(paused=False))
    return runtime


class Replay:
    def __init__(self, fault):
        self.fault = fault

    def connect(self):
        return self

    def index_components(self, index, date):
        if self.fault == "missing_index" and index == "000016.XSHG":
            return []
        if self.fault == "missing_date" and date == END:
            return []
        return ["600000.XSHG", "600001.XSHG"]

    def get_factor(self, ids, field, **kwargs):
        frame = pd.DataFrame(2., index=DATES, columns=ids)
        if self.fault == "extra_symbol":
            frame["600001.XSHG"] = 5.
        if self.fault == "extra_day":
            frame.loc[pd.Timestamp("2024-01-09")] = 5.
        return frame


def _run(store, scope, fault):
    plan = plan_repair(evaluate(scope, store=store))
    assert plan.steps
    service = RQSyncService(store.root, acquirer=RQAcquirer(Replay(fault), retries=1))

    def submit(request):
        return service.run(store.operations.create_job(request))

    return execute_repair(plan, store=store, submit=submit, wait=store.operations.get_job)


@pytest.mark.parametrize("fault", ["ok", "missing_index", "missing_date"])
def test_all_requested_index_snapshots_must_be_present(store, fault):
    scope = replace(SCOPE, fields={"rq.index_components": ("symbol",)}, indexes=(IDX_A, IDX_B))
    result = _run(store, scope, fault)
    if fault == "ok":
        assert result.status == "succeeded"
        assert set(store.read("rq.index_components").index_symbol) == {IDX_A, IDX_B}
    else:
        assert result.stopped and result.status == "failed"
        assert not store.catalog.files("rq.index_components")


def test_repair_only_the_missing_index_and_verify_the_index_identity(store):
    scope = replace(SCOPE, fields={"rq.index_components": ("symbol",)}, indexes=(IDX_A, IDX_B))
    store.write("rq.index_components", pd.DataFrame(dict(date=[START, END], symbol=A, index_symbol=IDX_B)))
    report = evaluate(scope, store=store)
    plan = RepairPlan.from_dict(plan_repair(report).to_dict())
    [step] = plan.steps
    assert step.to_request()["index_symbols"] == [IDX_A]
    result = execute_repair(
        plan, store=store, submit=lambda _: {"id": "job"}, wait=lambda _: {"status": "succeeded"}
    )
    assert result.stopped and not result.steps[0].resolved


@pytest.mark.parametrize("fault", ["ok", "extra_symbol", "extra_day"])
def test_factor_scope_guard_precedes_publication(store, fault):
    scope = replace(SCOPE, fields={"rq.daily_factors": ("roe",)})
    old = pd.DataFrame(dict(symbol=B, date=DATES, field="roe", value=1.))
    store.write("rq.daily_factors", old)
    result = _run(store, scope, fault)
    current = store.read("rq.daily_factors")
    pd.testing.assert_frame_equal(current.loc[current.symbol.eq(B)].reset_index(drop=True), old)
    if fault == "ok":
        assert result.status == "succeeded" and result.status_after == "ready"
    else:
        assert result.stopped and result.status == "failed"
        assert len(current) == len(old)


@pytest.mark.parametrize("count", [1, 5])
def test_daily_recheck_rejects_partial_recovery_even_if_only_warning_remains(store, count):
    scope = replace(SCOPE, fields={"rq.daily_factors": ("roe",)})
    plan = plan_repair(evaluate(scope, store=store))

    def submit(_):
        store.write("rq.daily_factors", pd.DataFrame(dict(symbol=A, date=DATES[:count], field="roe", value=1.)))
        return {"id": "job"}

    result = execute_repair(plan, store=store, submit=submit, wait=lambda _: {"status": "succeeded"})
    assert result.status == ("succeeded" if count == 5 else "failed")


@pytest.mark.parametrize("dataset", ["market-state", "daily-factors", "fundamentals", "quarter"])
def test_nonbar_sync_rejects_wrong_dimensions_before_write(store, dataset):
    class Adapter:
        def market_state_chunks(self, *args, **kwargs):
            keys = pd.DataFrame(dict(symbol=A, date=DATES))
            yield keys.assign(paused=True), keys.assign(symbol=B, is_st=True)

        def daily_factor_chunks(self, *args, **kwargs):
            yield pd.DataFrame(dict(symbol=A, date=DATES, field="eps", value=1.))

        def financials(self, *args, **kwargs):
            return pd.DataFrame([dict(
                symbol=A if dataset == "quarter" else B,
                quarter="2023q4" if dataset == "quarter" else "2024q1",
                info_date=pd.Timestamp(END), if_adjusted=0,
            )])

    request = SyncRequest(
        datasets=["fundamentals" if dataset == "quarter" else dataset],
        symbols=[A], daily_factors=["roe"], start=START, end=END, force=True,
    )
    job = store.operations.create_job(request.model_dump(mode="json"))
    assert RQSyncService(store.root, acquirer=Adapter()).run(job)["status"] == "failed"
    assert not store.read("rq.paused").paused.any()
    for ds in ("rq.is_st", "rq.daily_factors", "rq.financials.income"):
        assert not store.catalog.files(ds)

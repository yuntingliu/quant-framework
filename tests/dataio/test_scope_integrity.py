"""Offline regressions for scope isolation, bar validity and repair routing."""

from dataclasses import replace

import pandas as pd
import pytest

from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.repair import RepairPlan, plan_repair
from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.sync import SyncRequest, build_sync_plan

CODE = "600000.SH"
DAYS = ("2024-01-02", "2024-01-03", "2024-01-04")
SCOPE = ResearchScope("isolation", (CODE,), DAYS[0], DAYS[-1])


def _seed(root, gap=False, paused=False, **overrides):
    store = RuntimeStore(root)
    keys = pd.DataFrame({"symbol": CODE, "date": DAYS})
    bars = keys.assign(open=9., high=10., low=8., close=9., raw_close=9., amount=90., volume=10.)
    inputs = {
        "rq.bars": (bars.drop(index=1) if gap else bars).assign(**overrides),
        "rq.paused": keys.assign(paused=paused),
        "rq.instruments": pd.DataFrame([dict(
            symbol=CODE, snapshot_date=DAYS[0], listed_date="2020-01-01", de_listed_date=None
        )]),
    }
    for ds, frame in inputs.items():
        folder = store.catalog.path(ds)
        folder.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(folder / "part.parquet", index=False)
    return store


@pytest.mark.parametrize("dataset", ["rq.bars", "rq.paused", "rq.instruments"])
@pytest.mark.parametrize("separate", [False, True])
@pytest.mark.parametrize("gap", [False, True])
def test_unrelated_bad_date_preserves_exact_decision(tmp_path, dataset, separate, gap):
    store = _seed(tmp_path, gap)
    path = store.catalog.path(dataset) / "part.parquet"
    df = pd.read_parquet(path)
    column = "snapshot_date" if dataset == "rq.instruments" else "date"
    bad = df.iloc[:1].assign(symbol="600001.SH", **{column: "BAD"})
    if separate:
        bad[["symbol", column]].to_parquet(path.with_name("other.parquet"), index=False)
    else:
        pd.concat([df, bad]).to_parquet(path, index=False)
    report = evaluate(SCOPE, store=store)
    assert report.complete and report.status == ("blocked" if gap else "ready")
    assert [(s.symbols, s.start, s.end) for s in plan_repair(report).iter_steps()] == (
        [((CODE,), DAYS[1], DAYS[1])] if gap else []
    )


@pytest.mark.parametrize("symbol", [CODE, None, " ", "???"])
def test_bad_or_unattributed_row_cannot_authorize(tmp_path, symbol):
    store = _seed(tmp_path, gap=True)
    path = store.catalog.path("rq.bars") / "part.parquet"
    df = pd.read_parquet(path)
    bad = df.iloc[:1].assign(symbol=symbol, date="BAD" if symbol == CODE else DAYS[1])
    pd.concat([df, bad]).to_parquet(path, index=False)
    report = evaluate(SCOPE, store=store)
    assert not report.complete and report.status != "ready"
    assert not list(plan_repair(report).iter_steps())


@pytest.mark.parametrize("field,value", [
    ("high", 7.), ("open", 11.), ("close", 7.), ("volume", -1.),
    ("amount", -1.), ("high", float("inf")), ("low", float("-inf")),
    ("open", float("nan")), ("low", 0.), ("low", -1.), ("raw_close", None),
])
def test_bad_prices_block_even_with_implicit_fields(tmp_path, field, value):
    store = _seed(tmp_path, **{field: value})
    report = evaluate(SCOPE, store=store)
    assert report.status == "blocked"
    assert not list(plan_repair(report, include_warnings=True).iter_steps())


@pytest.mark.parametrize("paused,expected", [(True, "ready"), (False, "warning"), (None, "partial")])
def test_no_turnover_is_not_a_gap(tmp_path, paused, expected):
    store = _seed(tmp_path, paused=paused, volume=0., amount=0.)
    report = evaluate(SCOPE, store=store)
    assert report.status == expected
    assert not list(plan_repair(report, include_warnings=True).iter_steps())
    strict = ResearchScope.from_dict({**SCOPE.to_dict(), "require_trading": True})
    checked = evaluate(strict, store=store)
    assert checked.status != "ready" and not checked.complete
    assert not list(plan_repair(checked, include_warnings=True).iter_steps())


def test_positive_turnover_conflicts_with_suspension(tmp_path):
    assert evaluate(SCOPE, store=_seed(tmp_path, paused=True)).status == "blocked"


@pytest.mark.parametrize("indexes", [(), ("000016.SH",), ("000016.SH", "399006.SZ")])
def test_explicit_index_survives_storage_and_sync(tmp_path, indexes):
    store = RuntimeStore(tmp_path)
    scope = replace(SCOPE, fields={"rq.index_components": ("symbol",)}, indexes=indexes)
    plan = RepairPlan.from_dict(plan_repair(evaluate(scope, store=store)).to_dict())
    if not indexes:
        assert not plan.steps and plan.skipped
        return
    [step] = plan.steps
    req = SyncRequest(**step.to_request())
    assert build_sync_plan(req, root=tmp_path)["steps"][0]["indexes"] == list(indexes)


@pytest.mark.parametrize("dataset", ["rq.daily_factors", "canonical.fundamentals"])
def test_non_bar_repairs_respect_decision_day(tmp_path, dataset):
    scope = replace(SCOPE, fields={dataset: ("roe",)}, as_of=DAYS[1])
    plan = plan_repair(evaluate(scope, store=RuntimeStore(tmp_path)))
    assert plan.steps
    for step in plan.iter_steps():
        req = SyncRequest(**step.to_request())
        assert req.symbols == [CODE] and step.end == DAYS[1]
        if dataset == "rq.daily_factors":
            assert req.daily_factors == ["roe"]


@pytest.mark.parametrize("mode", ["implicit", "explicit", "partial"])
def test_optional_raw_range_can_coexist_with_legacy_schema(tmp_path, mode):
    store = _seed(tmp_path)
    path = store.catalog.path("rq.bars") / "part.parquet"
    df = pd.read_parquet(path)
    for field, value in {"raw_open": 9., "raw_high": 10., "raw_low": 8.}.items():
        df.loc[1, field] = value
    if mode == "partial":
        df.loc[1, "raw_high"] = float("nan")
    df.to_parquet(path, index=False)
    scope = replace(SCOPE, fields={"rq.bars": ("raw_high",)}) if mode == "explicit" else SCOPE
    report = evaluate(scope, store=store)
    if mode == "implicit":
        assert report.status == "ready"
    elif mode == "partial":
        assert report.status == "blocked"
    else:
        assert report.status != "ready"


def test_invalid_target_outside_other_rows_date_bounds(tmp_path):
    store = _seed(tmp_path, gap=True)
    path = store.catalog.path("rq.bars") / "uncertain.parquet"
    pd.DataFrame({"symbol": [CODE, "600001.SH"], "date": ["BAD", "2020-04-01"]}).to_parquet(path)
    report = evaluate(SCOPE, store=store)
    assert not report.complete and not list(plan_repair(report).iter_steps())


def test_strict_scope_requires_evidence_even_when_no_bars_expected(tmp_path):
    store = RuntimeStore(tmp_path)
    store.write("rq.paused", pd.DataFrame({"symbol": CODE, "date": pd.to_datetime(DAYS), "paused": True}))
    assert evaluate(SCOPE, store=store).status == "ready"
    strict = evaluate(replace(SCOPE, require_trading=True), store=store)
    assert not strict.complete and strict.status != "ready"
    assert not list(plan_repair(strict).iter_steps())

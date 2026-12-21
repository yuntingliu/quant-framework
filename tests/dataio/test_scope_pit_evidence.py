"""Research evidence must be available, applicable and scoped before accepting it."""

from dataclasses import replace

import pandas as pd
import pytest

from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.repair import plan_repair
from alphalab.dataio.runtime import RuntimeStore

CODE, OTHER = "600000.SH", "600001.SH"
DAY = "2024-01-04"
INDEX = "000016.SH"
SCOPE = ResearchScope("evidence", (CODE,), DAY, DAY)
CANONICAL = "canonical.fundamentals"


def _put(store, dataset, rows):
    folder = store.catalog.path(dataset)
    folder.mkdir(exist_ok=True, parents=True)
    rows.to_parquet(folder / f"part-{len(list(folder.glob('*.parquet')))}.parquet", index=False)


def _market(root, day=DAY, **extra):
    store = RuntimeStore(root)
    keys = pd.DataFrame(dict(symbol=[CODE], date=[day]))
    _put(store, "rq.bars", keys.assign(
        open=10., high=11., low=9., close=10., raw_close=10., volume=10., amount=100., **extra
    ))
    _put(store, "rq.paused", keys.assign(paused=False))
    return store


@pytest.mark.parametrize("problem", [
    "control", "missing", "future", "unknown", "invalid", "revised", "before_period_end", "no_flags",
])
def test_both_statements_need_original_disclosures(tmp_path, problem):
    store = _market(tmp_path)
    scope = replace(SCOPE, fields={CANONICAL: ("roe",)})
    quarter = "2024q1" if problem == "before_period_end" else "2023q4"
    keys = pd.DataFrame(dict(symbol=[CODE], quarter=[quarter]))
    _put(store, CANONICAL, keys.assign(available_date=DAY, roe=0.1))
    income_flag = None if problem == "no_flags" else 0
    _put(store, "rq.financials.income", keys.assign(info_date="2024-01-03", if_adjusted=income_flag))
    if problem != "missing":
        flag = {"unknown": None, "invalid": "unknown", "revised": 1}.get(problem, income_flag)
        _put(store, "rq.financials.balance", keys.assign(
            info_date="2024-01-05" if problem == "future" else "2024-01-03", if_adjusted=flag
        ))
    report = evaluate(scope, store=store)
    if problem == "control":
        assert report.status == "ready" and report.complete
    else:
        assert not report.complete and report.status != "ready"
        assert any(f.rule == "pit.available_date" and f.level == "not_evaluated" for f in report.findings)
    assert not list(plan_repair(report, include_warnings=True).iter_steps())


def test_implicit_dependencies_are_versioned(tmp_path):
    store = _market(tmp_path)
    report = evaluate(replace(SCOPE, fields={CANONICAL: ("roe",)}, indexes=(INDEX,)), store=store)
    assert {"rq.financials.income", "rq.financials.balance", "rq.index_components"} <= set(
        report.data_version["datasets"]
    )


@pytest.mark.parametrize("field,symbol", [("is_st", OTHER), ("unknown", CODE), ("is_st", CODE)])
def test_required_flag_is_checked_on_scoped_keys(tmp_path, field, symbol):
    store = _market(tmp_path)
    _put(store, "rq.is_st", pd.DataFrame(dict(date=[DAY], symbol=[symbol], is_st=[False])))
    report = evaluate(replace(SCOPE, fields={"rq.is_st": (field,)}), store=store)
    if symbol == CODE and field == "is_st":
        assert report.status == "ready"
    else:
        assert not report.complete and report.status != "ready"
        assert not list(plan_repair(report, include_warnings=True).iter_steps())


@pytest.mark.parametrize("dataset", ["rq.bars", "rq.paused", "rq.instruments"])
def test_missing_date_column_in_identifiably_unrelated_partition(tmp_path, dataset):
    store = _market(tmp_path)
    _put(store, dataset, pd.DataFrame(dict(symbol=[OTHER])))
    assert evaluate(SCOPE, store=store).status == "ready"
    _put(store, dataset, pd.DataFrame(dict(symbol=[CODE])))
    report = evaluate(SCOPE, store=store)
    assert not report.complete and not list(plan_repair(report).iter_steps())


def test_weekend_row_cannot_establish_trading(tmp_path):
    weekend = "2024-01-06"
    scope = ResearchScope.from_dict({
        **SCOPE.to_dict(), "start": weekend, "end": weekend, "as_of": weekend, "require_trading": True
    })
    report = evaluate(scope, store=_market(tmp_path, weekend))
    assert not report.complete and report.status != "ready"
    assert not list(plan_repair(report).iter_steps())


@pytest.mark.parametrize("dataset", ["rq.bars", "rq.index_components", "rq.daily_factors"])
@pytest.mark.parametrize("fetched", ["2024-01-04T15:59:59Z", "2024-01-04T16:00:00Z", "BAD"])
def test_retrieval_cutoff_never_turns_stored_data_into_a_download(tmp_path, dataset, fetched):
    extra = {"retrieved_at": fetched}
    store = _market(tmp_path, **(extra if dataset == "rq.bars" else {}))
    scope = SCOPE
    keys = pd.DataFrame(dict(symbol=[CODE], date=[DAY]))
    if dataset == "rq.index_components":
        _put(store, dataset, keys.assign(index_symbol=INDEX, **extra))
        scope = replace(scope, indexes=(INDEX,), fields={dataset: ("symbol",)})
    elif dataset == "rq.daily_factors":
        _put(store, dataset, keys.assign(field="roe", value=0.1, **extra))
        scope = replace(scope, fields={dataset: ("roe",)})
    report = evaluate(scope, store=store)
    if fetched == "2024-01-04T15:59:59Z":
        assert report.status == "ready"
    else:
        assert not report.complete and report.status != "ready"
    assert not list(plan_repair(report, include_warnings=True).iter_steps())

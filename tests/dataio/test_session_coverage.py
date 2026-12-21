"""Trading-session coverage and verified, range-specific repairs for Issue #14."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.repair import execute_repair, plan_repair
from alphalab.dataio.runtime import RuntimeStore

A, B = "000001.SZ", "600000.SH"
MON, TUE, WED, THU, FRI = (f"2024-03-{d}" for d in range(11, 16))
WEEK = (MON, TUE, WED, THU, FRI)
RULE = "coverage.sessions"


def _scope(**options):
    return ResearchScope(
        **{"project_id": "session-tests", "symbols": (A, B), "start": MON, "end": FRI, **options}
    )


def _bars(keys):
    frame = pd.DataFrame(list(keys), columns=["symbol", "date"])
    frame["date"] = pd.to_datetime(frame["date"])
    for field in ("open", "high", "low", "close", "raw_close", "volume", "amount"):
        frame[field] = 10.0
    return frame


def _market(root: Path, missing=(), *, sessions=WEEK, states=None, symbols=(A, B)):
    store = RuntimeStore(root)
    all_keys = [(symbol, day) for symbol in symbols for day in sessions]
    store.write("rq.bars", _bars(key for key in all_keys if key not in missing))
    flags = _bars(all_keys)[["symbol", "date"]]
    flags["paused"] = pd.array(
        [(states or {}).get(key, False) for key in all_keys], dtype="boolean"
    )
    if states is None:
        # Reproduce the original probe: both bars and state rows disappear.
        flags = flags.loc[[k not in missing for k in all_keys]]
    store.write("rq.paused", flags)
    return store


def _session_findings(report):
    return [item for item in report.findings if item.rule == RULE]


@pytest.mark.parametrize("symbols", [(A,), (A, B)], ids=["one_symbol", "all_symbols"])
def test_internal_hole_cannot_pass_as_ready(tmp_path, symbols):
    store = _market(tmp_path, [(s, WED) for s in symbols])
    report = evaluate(_scope(), store=store)
    assert report.status == "partial", report.to_dict()
    assert not report.complete
    [gap] = _session_findings(report)
    assert gap.level == "not_evaluated"
    assert gap.evidence["start"] == gap.evidence["end"] == WED
    assert gap.evidence["symbols"] == sorted(symbols)
    assert gap.evidence["unknown_keys"] == len(symbols)
    assert not plan_repair(report, include_warnings=True).steps


def test_confirmed_open_gets_only_the_missing_symbol_and_date(tmp_path):
    report = evaluate(_scope(), store=_market(tmp_path, [(A, WED)], states={}))
    assert report.status == "blocked"
    [gap] = _session_findings(report)
    assert gap.evidence["missing_keys"] == 1
    [step] = plan_repair(report).steps
    assert step.to_request() == {
        "datasets": ["bars"],
        "symbols": [A],
        "force": True,
        "start": WED,
        "end": WED,
    }


def test_holiday_and_weekend_are_outside_the_denominator(tmp_path):
    # April 4-5 (Qingming) and the weekend are not XSHG sessions.
    dates = ("2024-04-03", "2024-04-08")
    store = _market(tmp_path, sessions=dates)
    report = evaluate(_scope(start=dates[0], end=dates[1]), store=store)
    assert report.status == "ready"
    assert report.data_version["session_coverage"]["candidate_keys"] == 4
    assert not plan_repair(report).steps


@pytest.mark.parametrize(
    "state, expected", [(True, "ready"), (None, "partial"), (False, "blocked")]
)
def test_suspension_has_three_states(tmp_path, state, expected):
    report = evaluate(_scope(), store=_market(tmp_path, [(A, WED)], states={(A, WED): state}))
    assert report.status == expected
    assert bool(plan_repair(report).steps) == (state is False)


def test_null_flag_with_a_bar_does_not_prove_executability(tmp_path):
    report = evaluate(_scope(), store=_market(tmp_path, states={(A, WED): None}))
    assert report.status == "partial"
    assert not _session_findings(report)
    assert any(f.rule == "execution.partial_state" for f in report.findings)


def test_contradictory_suspension_rows_do_not_authorize_repairs(tmp_path):
    store = _market(tmp_path, [(A, WED)], states={})
    [file] = store.catalog.files("rq.paused")
    flags = pd.read_parquet(file)
    extra = flags[flags["date"].eq(pd.Timestamp(WED)) & flags["symbol"].eq(A)]
    pd.concat([flags, extra.assign(paused=True)], ignore_index=True).to_parquet(file)
    report = evaluate(_scope(), store=store)
    assert report.status == "partial"
    assert not plan_repair(report).steps


def test_other_symbols_and_later_sessions_do_not_change_scope(tmp_path):
    store = _market(tmp_path, [(A, FRI), (B, TUE)], states={})
    report = evaluate(_scope(symbols=(A,), as_of=THU), store=store)
    assert report.status == "ready"
    assert report.data_version["session_coverage"]["end"] == THU
    assert report.data_version["session_coverage"]["candidate_keys"] == 4


def _snapshot(store, when=FRI):
    store.write(
        "rq.instruments",
        pd.DataFrame(
            {
                "snapshot_date": [when, when],
                "symbol": [A, B],
                "listed_date": [TUE, MON],
                "de_listed_date": [None, THU],
            }
        ),
    )


def test_lifecycle_is_inclusive_and_uses_only_available_snapshots(tmp_path):
    store = _market(tmp_path, [(A, MON), (B, FRI)])
    _snapshot(store)
    report = evaluate(_scope(), store=store)
    assert report.status == "ready"
    assert report.data_version["session_coverage"]["candidate_keys"] == 8
    earlier = evaluate(_scope(as_of=THU), store=store)
    assert earlier.status == "partial"
    [gap] = _session_findings(earlier)
    assert gap.evidence["symbols"] == [A] and gap.evidence["start"] == MON


def test_pre_listing_and_post_delisting_bars_are_not_silently_dropped(tmp_path):
    store = _market(tmp_path)
    _snapshot(store)
    report = evaluate(_scope(), store=store)
    [finding] = _session_findings(report)
    assert finding.evidence["outside_lifetime"] == 2
    assert report.status == "blocked"
    assert not plan_repair(report).steps


def test_whole_symbol_absence_is_visible_even_when_another_is_complete(tmp_path):
    report = evaluate(_scope(), store=_market(tmp_path, symbols=(A,)))
    assert report.status == "partial"
    [finding] = _session_findings(report)
    assert finding.evidence["symbols"] == [B]
    assert finding.evidence["unknown_keys"] == 5
    assert not plan_repair(report).steps


def test_unsupported_market_does_not_hide_supported_symbol_gap(tmp_path):
    report = evaluate(
        _scope(symbols=(A, "EXAMPLE.US")), store=_market(tmp_path, [(A, WED)], states={})
    )
    assert not report.complete and report.status == "blocked"
    [step] = plan_repair(report).steps
    assert step.symbols == (A,)


def test_no_weekday_fallback_outside_coverage(tmp_path):
    report = evaluate(_scope(start="1998-01-01"), store=_market(tmp_path))
    [finding] = _session_findings(report)
    assert finding.level == "not_evaluated"
    assert not plan_repair(report).steps


def test_grid_spends_budget_before_allocation(tmp_path):
    report = evaluate(
        _scope(symbols=tuple(f"{n:06}.SZ" for n in range(1, 1001)), max_rows=200),
        store=_market(tmp_path),
    )
    [finding] = _session_findings(report)
    assert finding.level == "not_evaluated"
    assert finding.evidence["scanned_rows"] >= 5000
    assert not plan_repair(report).steps


def test_ranges_group_only_identical_intervals(tmp_path):
    gaps = [(A, MON), (A, TUE), (B, MON), (B, TUE), (A, FRI)]
    report = evaluate(_scope(), store=_market(tmp_path, gaps, states={}))
    steps = plan_repair(report).steps
    assert [(s.start, s.end, s.symbols) for s in steps] == [(MON, TUE, (A, B)), (FRI, FRI, (A,))]


def test_disjoint_repairs_recheck_the_specific_range(tmp_path):
    store = _market(tmp_path, [(A, TUE), (A, THU)], states={})
    plan = plan_repair(evaluate(_scope(), store=store))
    calls = []

    def submit(request):
        calls.append(request["start"])
        store.write("rq.bars", _bars([(A, request["start"])]))
        return {"id": str(len(calls))}

    outcome = execute_repair(
        plan, store=store, submit=submit, wait=lambda _: {"status": "succeeded"}
    )
    assert outcome.status == "succeeded" and outcome.status_after == "ready"
    assert calls == [TUE, THU] and all(s.resolved for s in outcome.steps)


@pytest.mark.parametrize("after", ["unchanged", "lost_state", "budget"])
def test_unverified_success_stops_the_next_request(tmp_path, after):
    store = _market(tmp_path, [(A, TUE), (A, THU)], states={})
    plan = plan_repair(evaluate(_scope(), store=store))

    def recheck(scope):
        if after == "lost_state":
            flags = pd.DataFrame(
                {"date": [TUE], "symbol": [A], "paused": pd.array([None], dtype="boolean")}
            )
            store.write("rq.paused", flags)
        return evaluate(_scope(max_rows=1) if after == "budget" else scope, store=store)

    outcome = execute_repair(
        plan,
        store=store,
        submit=lambda _: {"id": "job"},
        wait=lambda _: {"status": "succeeded"},
        recheck=recheck,
    )
    assert outcome.status == "failed" and outcome.stopped
    assert [s.status for s in outcome.steps] == ["failed", "skipped"]


def test_calendar_offline_failure_is_explicit(tmp_path, monkeypatch):
    from alphalab.dataio import session_coverage

    def unavailable():
        raise ImportError("no calendar")

    monkeypatch.setattr(session_coverage, "_calendar", unavailable)
    report = evaluate(_scope(), store=_market(tmp_path, [(A, WED)], states={}))
    assert report.status == "partial" and not report.complete
    assert not plan_repair(report).steps


def test_catalog_without_bars_does_not_request_suspended_sessions(tmp_path):
    store = RuntimeStore(tmp_path)
    store.write(
        "rq.paused",
        pd.DataFrame(
            {
                "symbol": [A, A],
                "date": [MON, TUE],
                "paused": [True, False],
            }
        ),
    )
    report = evaluate(_scope(symbols=(A,), end=TUE), store=store)
    [step] = plan_repair(report).steps
    assert (step.start, step.end, step.symbols) == (TUE, TUE, (A,))


def test_many_disjoint_holes_have_bounded_evidence_and_no_broad_repair(tmp_path):
    from alphalab.dataio.session_coverage import MAX_RANGES, market_sessions

    days, _ = market_sessions(pd.Timestamp("2024-01-01"), pd.Timestamp("2024-12-31"))
    labels = tuple(days.strftime("%Y-%m-%d"))
    gaps = [(A, d) for d in labels[1::2]]
    assert len(gaps) > MAX_RANGES
    scope = _scope(start=labels[0], end=labels[-1], symbols=(A,))
    report = evaluate(
        scope, store=_market(tmp_path, gaps, states={}, sessions=labels, symbols=(A,))
    )
    [finding] = _session_findings(report)
    assert finding.evidence["truncated"] and finding.evidence["missing_keys"] == len(gaps)
    assert report.status == "blocked" and not plan_repair(report).steps

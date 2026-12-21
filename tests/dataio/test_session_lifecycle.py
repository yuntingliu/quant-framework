"""Session coverage at instrument boundaries and with unreliable evidence."""

from __future__ import annotations

import pandas as pd
import pytest

from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.repair import plan_repair
from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.session_coverage import audit_sessions, known_states

SYMBOL = "600000.SH"
DAYS = pd.date_range("2024-03-11", periods=5)


@pytest.mark.parametrize("terminal_bar", [False, True])
def test_delisting_day_is_optional_but_previous_session_is_required(tmp_path, terminal_bar):
    store = RuntimeStore(tmp_path)
    prices = pd.DataFrame({"symbol": SYMBOL, "date": DAYS})
    for field in ("open", "high", "low", "close", "volume", "amount", "raw_close"):
        prices[field] = 10.0
    store.write("rq.bars", prices.iloc[[1, 3] if terminal_bar else [1]])
    store.write("rq.paused", prices[["date", "symbol"]].assign(paused=False))
    store.write(
        "rq.instruments",
        pd.DataFrame(
            {
                "symbol": [SYMBOL],
                "snapshot_date": [DAYS[4]],
                "listed_date": [DAYS[1]],
                "de_listed_date": [DAYS[3]],
            }
        ),
    )
    report = evaluate(
        ResearchScope("lifecycle", (SYMBOL,), "2024-03-11", "2024-03-15"), store=store
    )
    summary = report.data_version["session_coverage"]
    assert summary["candidate_keys"] == 2 + int(terminal_bar)
    assert summary["outside_lifetime"] == 0
    assert summary["missing_keys"] == 1
    [step] = plan_repair(report).steps
    assert step.start == step.end == "2024-03-13"
    assert step.symbols == (SYMBOL,)


def _audit(snapshots):
    flags = pd.DataFrame({"symbol": SYMBOL, "__date": DAYS, "paused": False})
    instruments = pd.DataFrame(snapshots, columns=["__date", "listed_date", "de_listed_date"])
    instruments["symbol"] = SYMBOL
    return audit_sessions((SYMBOL,), DAYS, pd.DataFrame(), known_states(flags), instruments)


def test_duplicate_snapshot_and_compact_dates_preserve_ipo_session():
    current = (DAYS[4], 20240312, 20240314)
    summary, [gap], uncertain = _audit([(DAYS[2], 20240311, None), current, current])
    assert not uncertain
    assert summary["missing_keys"] == 2
    assert (gap.start, gap.end) == ("2024-03-12", "2024-03-13")


@pytest.mark.parametrize("end", [pd.NaT, "0000-00-00", "2999-12-31"])
def test_unknown_delisting_dates_preserve_the_active_interval(end):
    summary, [gap], uncertain = _audit([(DAYS[4], DAYS[1], end)])
    assert not uncertain
    assert summary["missing_keys"] == 4
    assert (gap.start, gap.end) == ("2024-03-12", "2024-03-15")


@pytest.mark.parametrize(
    "snapshots",
    [
        [(DAYS[4], DAYS[1], None), (DAYS[4], DAYS[2], None)],
        [(DAYS[4], DAYS[3], DAYS[1])],
        [(DAYS[4], None, 20240230)],
        [(DAYS[4], None, 2024)],
    ],
)
def test_ambiguous_lifetime_cannot_excuse_or_authorize_missing_bars(snapshots):
    summary, confirmed, [gap] = _audit(snapshots)
    assert not confirmed
    assert summary["ambiguous_lifetimes"] == 1
    assert summary["ambiguous_lifetime_examples"] == [SYMBOL]
    assert summary["unknown_keys"] == len(DAYS)
    assert gap.symbols == (SYMBOL,)


def test_only_reliable_boolean_flags_can_authorize_price_repairs():
    rows = [
        (DAYS[0], False),
        (DAYS[0], False),
        (DAYS[1], False),
        (DAYS[1], None),
        (DAYS[2], False),
        (DAYS[2], True),
        (DAYS[3], 0),
        (DAYS[4], "False"),
    ]
    flags = pd.DataFrame(rows, columns=["__date", "paused"]).assign(symbol=SYMBOL)
    summary, [confirmed], [uncertain] = audit_sessions(
        (SYMBOL,), DAYS, pd.DataFrame(), known_states(flags), pd.DataFrame()
    )
    assert summary["missing_keys"] == 1 and summary["unknown_keys"] == 4
    assert confirmed.start == confirmed.end == "2024-03-11"
    assert (uncertain.start, uncertain.end) == ("2024-03-12", "2024-03-15")

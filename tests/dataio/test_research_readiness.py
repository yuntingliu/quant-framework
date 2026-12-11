"""Research-scope readiness: seeded defects, scope isolation, and evidence."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest

from alphalab.dataio.catalog import DataCatalog
from alphalab.dataio.fundamentals import build_canonical_fundamentals
from alphalab.dataio.readiness import ReadinessReport, ResearchScope, evaluate
from alphalab.dataio.runtime import RuntimeStore

SYMBOLS = ("000001.SZ", "600000.SH")
START = "2021-01-04"
END = "2024-05-31"


def _bars(symbols: tuple[str, ...] = SYMBOLS) -> pd.DataFrame:
    dates = pd.bdate_range(START, END)
    frame = pd.DataFrame(
        [(date, symbol) for date in dates for symbol in symbols], columns=["date", "symbol"]
    )
    for column in ("open", "high", "low", "close", "raw_open", "raw_high", "raw_low", "raw_close"):
        frame[column] = 10.0
    frame["volume"] = 1000.0
    frame["amount"] = 10000.0
    return frame


def _statements(
    symbols: tuple[str, ...] = SYMBOLS,
    late: dict[tuple[str, str], str] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    late = late or {}
    income_rows: list[dict] = []
    balance_rows: list[dict] = []
    for symbol in symbols:
        for year in (2021, 2022, 2023):
            for quarter, month in ((1, "04-28"), (2, "08-29"), (3, "10-28"), (4, "04-20")):
                info = f"{year + 1}-{month}" if quarter == 4 else f"{year}-{month}"
                label = f"{year}q{quarter}"
                info = late.get((symbol, label), info)
                income_rows.append(
                    {
                        "symbol": symbol,
                        "quarter": label,
                        "info_date": info,
                        "if_adjusted": 0,
                        "revenue": 100.0,
                        "operating_revenue": 100.0,
                        "cost_of_goods_sold": 60.0,
                        "gross_profit": 40.0,
                        "net_profit_parent_company": 10.0,
                    }
                )
                balance_rows.append(
                    {
                        "symbol": symbol,
                        "quarter": label,
                        "info_date": info,
                        "if_adjusted": 0,
                        "total_assets": 1000.0,
                        "total_liabilities": 400.0,
                        "equity_parent_company": 600.0,
                        "paid_in_capital": 100.0,
                    }
                )
    return pd.DataFrame(income_rows), pd.DataFrame(balance_rows)


def _market(
    tmp_path: Path,
    *,
    symbols: tuple[str, ...] = SYMBOLS,
    factor_fields: tuple[str, ...] = ("market_cap",),
    snapshot: str = "2024-04-19",
    late: dict[tuple[str, str], str] | None = None,
) -> RuntimeStore:
    store = RuntimeStore(tmp_path)
    bars = _bars(symbols)
    store.write("rq.bars", bars)
    store.write("rq.paused", bars[["date", "symbol"]].assign(paused=False))
    factors = pd.concat(
        [
            bars[["date", "symbol"]].assign(field=name, value=1.0)
            for name in factor_fields
        ],
        ignore_index=True,
    )
    store.write("rq.daily_factors", factors)
    income, balance = _statements(symbols, late)
    store.write("rq.financials.income", income)
    store.write("rq.financials.balance", balance)
    store.write("canonical.fundamentals", build_canonical_fundamentals(income, balance, bars))
    store.write(
        "rq.index_components",
        pd.DataFrame(
            [
                {"date": snapshot, "index_symbol": "000300.SH", "symbol": symbol}
                for symbol in symbols
            ]
        ),
    )
    return store


def _scope(**overrides) -> ResearchScope:
    values = {
        "project_id": "readiness-tests",
        "symbols": SYMBOLS,
        "start": "2023-01-01",
        "end": "2024-04-21",
        "as_of": "2024-04-21",
        "fields": {
            "rq.daily_factors": ("market_cap",),
            "canonical.fundamentals": ("roe",),
        },
        "indexes": ("000300.SH",),
    }
    values.update(overrides)
    return ResearchScope(**values)


def _findings(report: ReadinessReport) -> list[dict]:
    return [finding.to_dict() for finding in report.findings]


def _rules(report: ReadinessReport) -> set[str]:
    return {finding["rule"] for finding in _findings(report)}


def test_healthy_scope_is_ready(tmp_path: Path) -> None:
    store = _market(tmp_path)
    report = evaluate(_scope(), store=store)

    assert report.status == "ready", _findings(report)
    assert report.complete is True
    assert report.findings == ()
    assert report.evaluated_rules
    assert report.scope["symbols"] == list(SYMBOLS)


def test_missing_field_is_blocked_with_minimal_remedy(tmp_path: Path) -> None:
    store = _market(tmp_path)
    scope = _scope(fields={"rq.daily_factors": ("market_cap", "roe")})
    report = evaluate(scope, store=store)

    blocked = [
        item for item in _findings(report)
        if item["rule"] == "coverage.fields" and item["level"] == "blocked"
    ]
    assert blocked, _findings(report)
    remedy = blocked[0]["remedy"]
    assert remedy["datasets"] == ["daily-factors"]
    assert remedy["fields"] == ["roe"]
    assert set(remedy["symbols"]) == set(SYMBOLS)
    assert remedy["start"] == "2023-01-01"
    assert remedy["end"] == "2024-04-21"
    assert report.status == "blocked"


def test_unrelated_symbol_gap_does_not_pollute_the_scope(tmp_path: Path) -> None:
    store = _market(tmp_path, symbols=(*SYMBOLS, "300750.SZ"))

    report = evaluate(_scope(), store=store)
    assert report.status == "ready", _findings(report)


def test_late_disclosure_is_a_warning_with_evidence(tmp_path: Path) -> None:
    store = _market(tmp_path, late={("000001.SZ", "2023q1"): "2023-07-15"})

    report = evaluate(_scope(), store=store)
    findings = [item for item in _findings(report) if item["rule"] == "pit.late_disclosure"]
    assert findings and findings[0]["level"] == "warning"
    assert findings[0]["evidence"]["samples"][0]["lag_days"] > 30
    assert report.status == "warning"


def test_revised_statement_is_reported_but_not_blocking(tmp_path: Path) -> None:
    store = _market(tmp_path)
    income = store.read("rq.financials.income")
    revision = income.iloc[[0]].copy()
    revision["info_date"] = "2024-04-10"
    revision["if_adjusted"] = 1
    revision["net_profit_parent_company"] = 5.0
    store.write("rq.financials.income", pd.concat([income, revision], ignore_index=True))

    report = evaluate(_scope(), store=store)
    findings = [item for item in _findings(report) if item["rule"] == "pit.revision_present"]
    assert findings and findings[0]["level"] == "warning"
    assert findings[0]["evidence"]["rows"] == 1
    assert not any(item["level"] == "blocked" for item in _findings(report))


def test_future_constituent_snapshot_blocks_the_scope(tmp_path: Path) -> None:
    store = _market(tmp_path, snapshot="2024-06-30")

    report = evaluate(_scope(), store=store)
    findings = [
        item for item in _findings(report) if item["rule"] == "universe.future_constituent"
    ]
    assert findings and findings[0]["level"] == "blocked"
    assert findings[0]["evidence"]["index"] == "000300.SH"


def test_canonical_row_from_a_later_vintage_is_blocked(tmp_path: Path) -> None:
    store = _market(tmp_path)
    canonical = store.read("canonical.fundamentals")
    target = canonical.index[
        canonical["symbol"].eq("000001.SZ") & canonical["quarter"].eq("2023q3")
    ]
    canonical.loc[target, "available_date"] = pd.Timestamp("2024-01-15")
    store.write("canonical.fundamentals", canonical)

    report = evaluate(_scope(), store=store)
    assert "pit.first_disclosure" in _rules(report)
    assert report.status == "blocked"


def test_old_schema_partition_is_reported(tmp_path: Path) -> None:
    store = _market(tmp_path)
    files = DataCatalog(tmp_path).files("rq.bars", start="2023-03-01", end="2023-03-31")
    assert files
    legacy = pd.read_parquet(files[0]).drop(columns=["raw_close"])
    legacy.to_parquet(files[0], index=False)

    report = evaluate(_scope(fields={"rq.bars": ("close",)}), store=store)
    findings = [item for item in _findings(report) if item["rule"] == "schema.partitions"]
    assert findings
    assert "raw_close" in findings[0]["evidence"]["missing_columns"]
    assert findings[0]["evidence"]["schema_fingerprint"]


def test_duplicate_keys_are_blocked(tmp_path: Path) -> None:
    store = _market(tmp_path)
    files = DataCatalog(tmp_path).files("rq.daily_factors", start="2023-02-01", end="2023-02-28")
    assert files
    frame = pd.read_parquet(files[0])
    frame = pd.concat([frame, frame.iloc[[0]]], ignore_index=True)
    frame.to_parquet(files[0], index=False)

    report = evaluate(_scope(), store=store)
    findings = [item for item in _findings(report) if item["rule"] == "keys.duplicates"]
    assert findings and findings[0]["level"] == "blocked"


def test_malformed_canonical_partition_still_returns_a_report(tmp_path: Path) -> None:
    store = _market(tmp_path)
    files = DataCatalog(tmp_path).files("canonical.fundamentals")
    assert files
    for path in files:
        frame = pd.read_parquet(path).drop(columns=["quarter"])
        frame.to_parquet(path, index=False)

    report = evaluate(_scope(), store=store)

    pit = [item for item in _findings(report) if item["rule"] == "pit.available_date"]
    assert pit and pit[0]["level"] == "not_evaluated"
    assert "quarter" in pit[0]["message"]
    assert "schema.partitions" in _rules(report)
    assert report.status == "blocked"


def test_adjustment_jump_is_reported_with_samples(tmp_path: Path) -> None:
    store = _market(tmp_path)
    bars = store.read("rq.bars")
    mask = bars["symbol"].eq("000001.SZ") & bars["date"].eq(pd.Timestamp("2023-06-01"))
    bars.loc[mask, "close"] = 13.0
    store.write("rq.bars", bars)

    report = evaluate(_scope(), store=store)

    findings = [item for item in _findings(report) if item["rule"] == "prices.adjustment"]
    assert findings and findings[0]["level"] == "warning"
    sample = findings[0]["evidence"]["samples"][0]
    assert sample["date"] == "2023-06-01"
    assert sample["ratio_change"] > 0.2


def test_quarterly_range_may_lag_the_research_window(tmp_path: Path) -> None:
    store = _market(tmp_path)

    report = evaluate(_scope(end="2024-05-31"), store=store)

    dates = [
        item
        for item in _findings(report)
        if item["rule"] == "coverage.dates"
        and item["evidence"].get("dataset") == "canonical.fundamentals"
    ]
    assert dates == []
    assert report.status == "ready", _findings(report)


def test_scan_budget_turns_into_not_evaluated(tmp_path: Path) -> None:
    store = _market(tmp_path)
    report = evaluate(_scope(max_rows=10), store=store)

    assert report.unevaluated_rules
    assert report.complete is False
    assert report.status == "partial"
    assert any(item["level"] == "not_evaluated" for item in _findings(report))


def test_report_is_deterministic_and_round_trips(tmp_path: Path) -> None:
    store = _market(tmp_path)
    first = evaluate(_scope(), store=store)
    second = evaluate(_scope(), store=store)

    assert first.digest == second.digest
    payload = first.to_dict()
    restored = ReadinessReport.from_dict(payload)
    assert restored.to_dict() == payload


def test_scope_rejects_invalid_contracts() -> None:
    with pytest.raises(ValueError, match="symbols"):
        _scope(symbols=())
    with pytest.raises(ValueError, match="start"):
        _scope(start="2024-05-01", end="2024-01-01")
    with pytest.raises(ValueError, match="as_of"):
        _scope(as_of="2024-05-01")
    with pytest.raises(ValueError, match="unknown dataset"):
        _scope(fields={"rq.unknown": ("close",)})


def test_scope_digest_is_stable_and_sensitive() -> None:
    base = _scope()
    assert base.digest == replace(base).digest
    assert base.digest != _scope(start="2023-02-01").digest

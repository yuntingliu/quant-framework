"""Research-scope data readiness: PIT audits, partition checks, and evidence.

The catalog answers "does this dataset have files and rows". This module answers
the research question: given an explicit universe, date range, field set, and
decision date, is the stored data usable, and if not, what exactly is missing.

Every check returns findings with a level (``blocked``, ``warning``, or
``not_evaluated``), a scope-limited evidence payload, and - when the gap is
repairable - the minimal sync request that would close it. Rules never read
information that was unavailable at the decision time.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from alphalab.dataio.catalog import DATASETS, market_dates
from alphalab.dataio.fundamentals import DISCLOSURE_LAG_DAYS
from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.session_coverage import (
    MAX_RANGES,
    MAX_SESSION_KEYS,
    SESSION_RULE,
    CalendarUnavailable,
    Gap,
    audit_sessions,
    known_states,
    market_sessions,
)

Level = Literal["blocked", "warning", "not_evaluated"]
Status = Literal["ready", "warning", "partial", "blocked"]

# Bump one entry when a rule's meaning changes so stored reports stay comparable.
_RULE_VERSIONS: dict[str, int] = {
    "coverage.fields": 6,
    "coverage.dates": 3,
    SESSION_RULE: 6,
    "keys.duplicates": 3,
    "schema.partitions": 3,
    "pit.available_date": 2,
    "pit.first_disclosure": 2,
    "pit.revision_present": 1,
    "pit.late_disclosure": 2,
    "universe.future_constituent": 3,
    "prices.adjustment": 3,
    "prices.integrity": 1,
    "execution.partial_state": 5,
}
RULE_VERSION = "readiness-v1:" + hashlib.sha256(
    json.dumps(_RULE_VERSIONS, sort_keys=True).encode("utf-8")
).hexdigest()[:12]

_SYNC_DATASET: dict[str, str] = {
    "rq.instruments": "instruments",
    "rq.bars": "bars",
    "rq.paused": "market-state",
    "rq.is_st": "market-state",
    "rq.daily_factors": "daily-factors",
    "rq.index_components": "index-components",
    "rq.financials.income": "fundamentals",
    "rq.financials.balance": "fundamentals",
    "canonical.fundamentals": "fundamentals",
    "runtime.factor_returns": "factors",
}

_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "rq.instruments": ("snapshot_date", "symbol", "listed_date", "de_listed_date"),
    "rq.bars": ("date", "symbol", "open", "high", "low", "close", "volume", "amount", "raw_close"),
    "rq.paused": ("date", "symbol", "paused"),
    "rq.is_st": ("date", "symbol", "is_st"),
    "rq.daily_factors": ("date", "symbol", "field", "value"),
    "rq.index_components": ("date", "index_symbol", "symbol"),
    "rq.financials.income": ("symbol", "quarter", "info_date", "if_adjusted"),
    "rq.financials.balance": ("symbol", "quarter", "info_date", "if_adjusted"),
    "canonical.fundamentals": ("symbol", "quarter", "available_date"),
    "runtime.factor_returns": ("date", "MKT", "SMB", "HML", "MOM", "RMW", "rf"),
}

_QUARTER_DEADLINES = {1: 30, 2: 62, 3: 31, 4: 120}
_DATE_TOLERANCE_DAYS = 7
_MEMBERSHIP_WARN_DAYS = 45
_ADJUSTMENT_JUMP = 0.20


class _BudgetExceeded(RuntimeError):
    """Raised when a rule scans past the configured row budget."""


class _InvalidPartition(ValueError):
    """A partition cannot establish the keys needed by a rule."""


class ScanBudget:
    """Bound one readiness evaluation to a deterministic amount of work."""

    def __init__(self, max_rows: int) -> None:
        if max_rows <= 0:
            raise ValueError("max_rows must be positive")
        self.max_rows = max_rows
        self.rows = 0
        self.files = 0

    def spend(self, rows: int, files: int = 0) -> None:
        self.rows += rows
        self.files += files
        if self.rows > self.max_rows:
            raise _BudgetExceeded(
                f"scanned more than {self.max_rows} rows; narrow the scope or raise the budget"
            )


@dataclass(frozen=True)
class ResearchScope:
    """An explicit research contract: who, when, which fields, which rules."""

    project_id: str
    symbols: tuple[str, ...]
    start: str
    end: str
    as_of: str | None = None
    fields: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    indexes: tuple[str, ...] = ()
    max_rows: int = 2_000_000
    require_trading: bool = False

    def __post_init__(self) -> None:
        project = str(self.project_id).strip()
        if not project:
            raise ValueError("project_id must not be empty")
        symbols = tuple(
            dict.fromkeys(
                str(value).strip().upper() for value in self.symbols if str(value).strip()
            )
        )
        if not symbols:
            raise ValueError("symbols must not be empty")
        start = _iso_date(self.start)
        end = _iso_date(self.end)
        if start > end:
            raise ValueError("start must not be after end")
        as_of = _iso_date(self.as_of) if self.as_of else end
        if as_of > end:
            raise ValueError("as_of must not be after end")
        fields: dict[str, tuple[str, ...]] = {}
        for dataset, names in dict(self.fields).items():
            dataset = str(dataset).strip()
            if dataset not in DATASETS:
                raise ValueError(f"unknown dataset in fields: {dataset}")
            cleaned = tuple(
                dict.fromkeys(str(name).strip() for name in names if str(name).strip())
            )
            if not cleaned:
                raise ValueError(f"fields[{dataset}] must not be empty")
            fields[dataset] = cleaned
        indexes = tuple(
            dict.fromkeys(str(value).strip().upper() for value in self.indexes if str(value).strip())
        )
        if not isinstance(self.require_trading, bool):
            raise ValueError("require_trading must be a boolean")
        if isinstance(self.max_rows, bool) or not isinstance(self.max_rows, int):
            raise ValueError("max_rows must be an integer")
        if self.max_rows <= 0:
            raise ValueError("max_rows must be positive")
        object.__setattr__(self, "project_id", project)
        object.__setattr__(self, "symbols", symbols)
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)
        object.__setattr__(self, "as_of", as_of)
        object.__setattr__(self, "fields", fields)
        object.__setattr__(self, "indexes", indexes)

    @property
    def datasets(self) -> tuple[str, ...]:
        """Datasets this scope reads, derived from the declared field set."""

        return tuple(sorted({*self.fields, "rq.bars"}))

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "symbols": list(self.symbols),
            "start": self.start,
            "end": self.end,
            "as_of": self.as_of,
            "fields": {dataset: list(names) for dataset, names in sorted(self.fields.items())},
            "indexes": list(self.indexes),
            "max_rows": self.max_rows,
            "require_trading": self.require_trading,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ResearchScope:
        return cls(
            project_id=value["project_id"],
            symbols=tuple(value.get("symbols") or ()),
            start=value["start"],
            end=value["end"],
            as_of=value.get("as_of"),
            fields={
                str(dataset): tuple(names)
                for dataset, names in (value.get("fields") or {}).items()
            },
            indexes=tuple(value.get("indexes") or ()),
            max_rows=int(value.get("max_rows", 2_000_000)),
            require_trading=value.get("require_trading", False),
        )

    @property
    def digest(self) -> str:
        payload = json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Finding:
    rule: str
    level: Level
    message: str
    evidence: Mapping[str, Any] = field(default_factory=dict)
    remedy: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "rule": self.rule,
            "level": self.level,
            "message": self.message,
            "evidence": dict(self.evidence),
        }
        if self.remedy is not None:
            payload["remedy"] = dict(self.remedy)
        return payload


@dataclass(frozen=True)
class ReadinessReport:
    scope: Mapping[str, Any]
    status: Status
    complete: bool
    findings: tuple[Finding, ...]
    evaluated_rules: tuple[str, ...]
    unevaluated_rules: tuple[Mapping[str, Any], ...]
    data_version: Mapping[str, Any]
    checked_at: str
    rule_version: str = RULE_VERSION
    report_id: str = ""

    @property
    def counts(self) -> dict[str, int]:
        counts = {"blocked": 0, "warning": 0, "not_evaluated": 0}
        for finding in self.findings:
            counts[finding.level] += 1
        return counts

    @property
    def digest(self) -> str:
        payload = {
            "scope": dict(self.scope),
            "rule_version": self.rule_version,
            "findings": [finding.to_dict() for finding in self.findings],
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
        ).hexdigest()[:16]

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "digest": self.digest,
            "rule_version": self.rule_version,
            "checked_at": self.checked_at,
            "status": self.status,
            "complete": self.complete,
            "counts": self.counts,
            "scope": dict(self.scope),
            "data_version": dict(self.data_version),
            "findings": [finding.to_dict() for finding in self.findings],
            "evaluated_rules": list(self.evaluated_rules),
            "unevaluated_rules": [dict(item) for item in self.unevaluated_rules],
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ReadinessReport:
        findings = tuple(
            Finding(
                rule=str(item["rule"]),
                level=item["level"],
                message=str(item["message"]),
                evidence=dict(item.get("evidence") or {}),
                remedy=item.get("remedy"),
            )
            for item in value.get("findings") or ()
        )
        return cls(
            scope=dict(value.get("scope") or {}),
            status=value.get("status", "partial"),
            complete=bool(value.get("complete", False)),
            findings=findings,
            evaluated_rules=tuple(value.get("evaluated_rules") or ()),
            unevaluated_rules=tuple(value.get("unevaluated_rules") or ()),
            data_version=dict(value.get("data_version") or {}),
            checked_at=str(value.get("checked_at") or ""),
            rule_version=str(value.get("rule_version") or RULE_VERSION),
            report_id=str(value.get("report_id") or ""),
        )


class _Context:
    """Per-evaluation state: scope, store, budget, and shared joins."""

    def __init__(self, store: RuntimeStore, scope: ResearchScope) -> None:
        self.store = store
        self.scope = scope
        self.budget = ScanBudget(scope.max_rows)
        self.symbols = frozenset(scope.symbols)
        self.start = pd.Timestamp(scope.start)
        self.as_of = pd.Timestamp(scope.as_of or scope.end)
        self.end = min(pd.Timestamp(scope.end), self.as_of)
        self._disclosures: pd.DataFrame | None = None
        self._canonical: pd.DataFrame | None = None
        self._bar_keys: pd.DataFrame | None = None
        self._index_snapshots: pd.DataFrame | None = None
        self._states: pd.DataFrame | None = None
        self._prices: pd.DataFrame | None = None
        self.session_evidence: dict[str, Any] = {}

    # -- bounded readers ---------------------------------------------------
    def frames(
        self,
        dataset: str,
        columns: Sequence[str],
        *,
        start: pd.Timestamp | None = None,
        end: pd.Timestamp | None = None,
        dataset_symbols: bool = True,
    ) -> Iterator[pd.DataFrame]:
        """Yield bounded, scope-filtered frames without concatenating history."""

        spec = DATASETS[dataset]
        lower = start if start is not None else self.start
        upper = end if end is not None else self.end
        date_column = spec.date_column
        for path in self.store.catalog.files(dataset, start=lower, end=upper):
            self.budget.spend(0, files=1)
            with pq.ParquetFile(path) as parquet:
                available = set(parquet.schema_arrow.names)
                if "symbol" in spec.key_columns and "symbol" not in available:
                    raise _InvalidPartition(f"Missing symbol key in {dataset}/{path.name}")
                selected = [name for name in dict.fromkeys(columns) if name in available]
                if date_column in available and date_column not in selected:
                    selected.append(date_column)
                if "retrieved_at" in available and "retrieved_at" not in selected:
                    selected.append("retrieved_at")
                if dataset_symbols and "symbol" not in selected and "symbol" in available:
                    selected.append("symbol")
                # Bound projection memory even for a sparse scope in a large partition.
                for batch in parquet.iter_batches(columns=selected, batch_size=65_536):
                    frame = batch.to_pandas()
                    if dataset == "rq.index_components" and self.scope.indexes:
                        if "index_symbol" not in frame or "symbol" not in frame:
                            raise _InvalidPartition(f"Missing index membership keys in {path.name}")
                        indexes = frame["index_symbol"].astype("string").str.strip().str.upper()
                        frame = frame.assign(index_symbol=indexes).loc[indexes.isin(self.scope.indexes)]
                    if dataset_symbols and "symbol" in frame:
                        codes = frame["symbol"].astype("string").str.strip().str.upper()
                        if dataset in {"rq.bars", "rq.paused", "rq.instruments"}:
                            # Only exclude a row if its owner can be established.
                            unique = codes.drop_duplicates()
                            if not unique.str.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", na=False).all():
                                raise _InvalidPartition(f"Unattributed symbol in {dataset}/{path.name}")
                        frame = frame.assign(symbol=codes).loc[codes.isin(self.symbols)]
                        if frame.empty:
                            continue
                    if date_column:
                        if date_column not in frame:
                            raise _InvalidPartition(f"Missing date key in {dataset}/{path.name}")
                        if date_column in {"date", "snapshot_date"}:
                            dates = market_dates(frame[date_column])
                            if dates.isna().any() and dataset in {"rq.bars", "rq.paused", "rq.instruments"}:
                                raise _InvalidPartition(f"Invalid market date in {dataset}/{path.name}")
                        else:
                            dates = pd.to_datetime(frame[date_column], errors="coerce").dt.normalize()
                        frame = frame.assign(__date=dates).loc[dates.between(lower, upper)]
                    if frame.empty:
                        continue
                    self.budget.spend(len(frame))
                    # Reference flags and instrument snapshots select visible vintages
                    # separately. Never turn a late observation into a new download.
                    if "retrieved_at" in frame and dataset not in {"rq.paused", "rq.instruments"}:
                        if len(self._available(frame)) != len(frame):
                            raise _InvalidPartition(
                                f"Late or invalid retrieval time in {dataset}/{path.name}"
                            )
                    yield frame

    def collect(self, dataset: str, columns: Sequence[str], **kwargs: Any) -> pd.DataFrame:
        frames = list(self.frames(dataset, columns, **kwargs))
        if not frames:
            return pd.DataFrame(columns=list(columns))
        return pd.concat(frames, ignore_index=True)

    def index_snapshots(self) -> pd.DataFrame:
        """A snapshot can be valid even if no portfolio symbol is a constituent."""
        if self._index_snapshots is None:
            frame = self.collect(
                "rq.index_components", ("date", "index_symbol", "symbol"),
                start=min(self.start, self.as_of - timedelta(days=800)),
                end=self.as_of + timedelta(days=800), dataset_symbols=False,
            )
            if frame.empty:
                frame["__date"] = pd.NaT
            valid = frame["symbol"].astype("string").str.strip().ne("")
            self._index_snapshots = frame.loc[valid, ["index_symbol", "__date"]].drop_duplicates()
        return self._index_snapshots

    def bar_keys(self) -> pd.DataFrame:
        """Observed (date, symbol) bars in the scope; not a reference calendar."""

        if self._bar_keys is None:
            self._bar_keys = self.collect(
                "rq.bars", ("date", "symbol", "volume", "amount"), dataset_symbols=True
            )
        return self._bar_keys

    def prices(self) -> pd.DataFrame:
        if self._prices is None:
            columns = (*_REQUIRED_COLUMNS["rq.bars"], "raw_open", "raw_high", "raw_low")
            self._prices = self.collect("rq.bars", columns)
        return self._prices

    def _available(self, frame: pd.DataFrame) -> pd.DataFrame:
        """Retrieval timestamps are UTC unless offset-aware. Keep legacy undated rows."""
        if "retrieved_at" not in frame:
            return frame
        values = frame["retrieved_at"]
        if not pd.api.types.is_datetime64_any_dtype(values):
            values = values.astype("string").str.strip().str.replace(
                r"^(\d{8})\.0+$", r"\1", regex=True
            )
        fetched = pd.to_datetime(values, format="ISO8601", errors="coerce", utc=True)
        day = fetched.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None).dt.normalize()
        return frame.loc[frame["retrieved_at"].isna() | day.le(self.as_of)]

    def suspension_states(self) -> pd.DataFrame:
        if self._states is None:
            flags = self.collect("rq.paused", ("date", "symbol", "paused", "retrieved_at"))
            self._states = known_states(self._available(flags))
        return self._states

    def instruments(self) -> pd.DataFrame:
        """Keep all ties at the latest snapshot available by the decision date."""
        latest = pd.DataFrame()
        for batch in self.frames(
            "rq.instruments",
            ("snapshot_date", "symbol", "listed_date", "de_listed_date", "retrieved_at"),
            start=pd.Timestamp("1990-01-01"),
            end=self.as_of,
        ):
            # The vendor adapter labels today's reference data with a requested
            # snapshot date, and records actual retrieval in naive UTC.
            batch = self._available(batch)
            if batch.empty:
                continue
            if not latest.empty:
                batch = pd.concat([latest, batch], ignore_index=True)
            newest = batch.groupby("symbol")["__date"].transform("max")
            latest = batch.loc[batch["__date"].eq(newest)]
        return latest

    def canonical(self) -> pd.DataFrame:
        if self._canonical is None:
            fields = tuple(self.scope.fields.get("canonical.fundamentals", ()))
            columns = ["symbol", "quarter", "available_date", *fields]
            self._canonical = self.collect("canonical.fundamentals", columns)
        return self._canonical

    def disclosures(self) -> pd.DataFrame:
        """Original and revised statement vintages for the scoped symbols."""

        if self._disclosures is None:
            parts = []
            for dataset in ("rq.financials.income", "rq.financials.balance"):
                rows = self.collect(
                    dataset,
                    ("symbol", "quarter", "info_date", "if_adjusted"),
                    start=pd.Timestamp("1990-01-01"),
                    end=self.as_of,
                )
                if not rows.empty:
                    parts.append(rows.assign(dataset=dataset))
            self._disclosures = (
                pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
            )
            required = {"symbol", "quarter", "info_date", "if_adjusted"}
            if not self._disclosures.empty and not required.issubset(self._disclosures.columns):
                # A malformed partition is reported by schema.partitions; PIT
                # rules treat the staging as unavailable instead of raising.
                self._disclosures = pd.DataFrame()
        return self._disclosures


def _iso_date(value: str | pd.Timestamp) -> str:
    stamp = pd.Timestamp(value)
    if pd.isna(stamp):
        raise ValueError(f"invalid date: {value!r}")
    return stamp.strftime("%Y-%m-%d")


def _quarter_end(quarter: str) -> pd.Timestamp | None:
    text = str(quarter).strip().lower()
    if len(text) != 6 or text[4] != "q" or not text[:4].isdigit() or text[5] not in "1234":
        return None
    year = int(text[:4])
    month = int(text[5]) * 3
    return pd.Timestamp(year=year, month=month, day=1) + pd.offsets.MonthEnd(0)


def _missing_columns(frame: pd.DataFrame, columns: Iterable[str]) -> list[str]:
    return sorted(set(columns) - set(frame.columns))


def _sync_token(dataset: str) -> str:
    return _SYNC_DATASET.get(dataset, "bars")


def _remedy(
    dataset: str,
    *,
    symbols: Iterable[str],
    start: str,
    end: str,
    fields: Iterable[str] = (),
) -> dict[str, Any]:
    return {
        "dataset": _sync_token(dataset),
        "datasets": [_sync_token(dataset)],
        "symbols": sorted({str(symbol) for symbol in symbols}),
        "start": start,
        "end": end,
        "fields": sorted({str(name) for name in fields}),
    }


# -- rules -----------------------------------------------------------------


def _usable_bar_values(name: str, series: pd.Series) -> pd.Series:
    """Use the same required-field contract on first read and after a sync."""
    numeric = {
        "open", "high", "low", "close", "volume", "amount",
        "raw_close", "raw_open", "raw_high", "raw_low",
    }
    if name in numeric or pd.api.types.is_numeric_dtype(series):
        if pd.api.types.is_bool_dtype(series) or pd.api.types.is_datetime64_any_dtype(series):
            return pd.Series(False, index=series.index)
        values = pd.to_numeric(series, errors="coerce")
        valid = np.isfinite(values)
        if name in numeric:
            valid &= values.ge(0) if name in {"volume", "amount"} else values.gt(0)
        return valid.fillna(False)
    return series.notna()


def _invalid_ohlc(frame: pd.DataFrame) -> int:
    """Compare prices only within the same adjustment convention."""
    invalid = pd.Series(False, index=frame.index)
    for prefix in ("", "raw_"):
        values = {
            name: pd.to_numeric(frame[prefix + name], errors="coerce")
            for name in ("open", "high", "low", "close") if prefix + name in frame
        }
        for name in ("open", "close", "high"):
            if name not in values:
                continue
            if "low" in values:
                invalid |= values[name].lt(values["low"])
            if "high" in values and name != "high":
                invalid |= values[name].gt(values["high"])
    return int(invalid.sum())


def _rule_coverage_fields(ctx: _Context) -> list[Finding] | None:
    if not ctx.scope.fields:
        return None
    findings: list[Finding] = []
    bars = ctx.bar_keys()
    expected = len(bars)
    for dataset, required in sorted(ctx.scope.fields.items()):
        if dataset == "rq.daily_factors":
            frame = ctx.collect("rq.daily_factors", ("date", "symbol", "field", "value"))
            if frame.empty:
                findings.append(
                    Finding(
                        "coverage.fields",
                        "blocked",
                        "No daily factor rows exist in the requested scope",
                        {"dataset": dataset, "fields": list(required), "rows": 0},
                        _remedy(dataset, symbols=ctx.symbols, start=ctx.scope.start, end=ctx.end.date().isoformat(), fields=required),
                    )
                )
                continue
            missing = _missing_columns(frame, ("symbol", "field", "value"))
            if missing:
                findings.append(
                    Finding(
                        "coverage.fields", "blocked", "Daily factor inputs are missing",
                        {"dataset": dataset, "missing_columns": missing},
                    )
                )
                continue
            observed = {str(value) for value in frame["field"].dropna().unique()}
            values = pd.to_numeric(frame["value"], errors="coerce")
            valid = frame.loc[np.isfinite(values).fillna(False)]
            for name in required:
                if name not in observed:
                    findings.append(
                        Finding(
                            "coverage.fields",
                            "blocked",
                            f"Daily factor {name!r} is absent from the stored data",
                            {"dataset": dataset, "field": name, "covered": 0, "expected": expected},
                            _remedy(dataset, symbols=ctx.symbols, start=ctx.scope.start, end=ctx.end.date().isoformat(), fields=[name]),
                        )
                    )
                    continue
                present = valid.loc[valid["field"].eq(name), ["__date", "symbol"]]
                covered = (
                    len(present.drop_duplicates().merge(bars, on=["__date", "symbol"])) if expected else len(present)
                )
                coverage = covered / expected if expected else 0.0
                level = "blocked" if coverage <= 0 else ("warning" if coverage < 0.98 else None)
                if level:
                    findings.append(
                        Finding(
                            "coverage.fields",
                            level,
                            f"Daily factor {name!r} covers {coverage:.1%} of scoped bar keys",
                            {
                                "dataset": dataset,
                                "field": name,
                                "covered": covered,
                                "expected": expected,
                                "coverage": round(coverage, 4),
                            },
                            _remedy(dataset, symbols=ctx.symbols, start=ctx.scope.start, end=ctx.end.date().isoformat(), fields=[name]),
                        )
                    )
        elif dataset in {"rq.is_st", "rq.paused"}:
            flag = "paused" if dataset == "rq.paused" else "is_st"
            if flag == "paused":
                flags = ctx.suspension_states()
            else:
                rows = ctx.collect(dataset, ("date", "symbol", flag))
                flags = known_states(rows.rename(columns={flag: "paused"}))
            covered = len(bars.merge(flags, on=["symbol", "__date"])) if expected else 0
            if set(required) - {"symbol", "date", flag} or not expected or covered != expected:
                findings.append(Finding(
                    "coverage.fields", "not_evaluated", "Cannot verify all required market-state fields",
                    {"dataset": dataset, "fields": list(required), "covered": covered, "expected": expected},
                ))
        elif dataset == "canonical.fundamentals":
            frame = ctx.canonical()
            if frame.empty:
                findings.append(
                    Finding(
                        "coverage.fields",
                        "blocked",
                        "No canonical fundamentals exist in the requested scope",
                        {"dataset": dataset, "fields": list(required), "rows": 0},
                        _remedy(dataset, symbols=ctx.symbols, start=ctx.scope.start, end=ctx.end.date().isoformat(), fields=required),
                    )
                )
                continue
            missing = _missing_columns(frame, required)
            for name in missing:
                findings.append(
                    Finding(
                        "coverage.fields",
                        "blocked",
                        f"Canonical field {name!r} is absent from the stored schema",
                        {"dataset": dataset, "field": name, "reason": "missing_column"},
                        _remedy(dataset, symbols=ctx.symbols, start=ctx.scope.start, end=ctx.end.date().isoformat(), fields=required),
                    )
                )
            covered_symbols = {str(value).upper() for value in frame["symbol"].dropna().unique()}
            uncovered = sorted(ctx.symbols - covered_symbols)
            if uncovered:
                findings.append(
                    Finding(
                        "coverage.fields",
                        "blocked",
                        f"No canonical fundamentals for {len(uncovered)} scoped symbols",
                        {"dataset": dataset, "symbols": uncovered[:20], "symbol_count": len(uncovered)},
                        _remedy(dataset, symbols=uncovered, start=ctx.scope.start, end=ctx.end.date().isoformat(), fields=required),
                    )
                )
            for name in required:
                if name in missing:
                    continue
                values = pd.to_numeric(frame[name], errors="coerce")
                coverage = float(values.notna().mean()) if len(frame) else 0.0
                if coverage < 1.0:
                    level = "blocked" if coverage <= 0 else "warning"
                    findings.append(
                        Finding(
                            "coverage.fields",
                            level,
                            f"Canonical field {name!r} is non-null for {coverage:.1%} of scoped rows",
                            {
                                "dataset": dataset,
                                "field": name,
                                "coverage": round(coverage, 4),
                                "rows": len(frame),
                            },
                            _remedy(dataset, symbols=ctx.symbols, start=ctx.scope.start, end=ctx.end.date().isoformat(), fields=[name]),
                        )
                    )
        elif dataset == "rq.bars":
            frame = ctx.collect("rq.bars", ("date", "symbol", *required))
            # Only the session rule can justify an exact bar request. An
            # empty slice can also mean every security was suspended.
            if frame.empty:
                continue
            invalid = _invalid_ohlc(frame)
            if invalid:
                findings.append(Finding(
                    "coverage.fields", "blocked", "Inconsistent OHLC prices",
                    {"dataset": dataset, "rows": invalid},
                ))
            for name in required:
                if name not in frame.columns:
                    findings.append(
                        Finding(
                            "coverage.fields",
                            "blocked",
                            f"Bar field {name!r} is absent from the stored schema",
                            {"dataset": dataset, "field": name},
                        )
                    )
                    continue
                coverage = float(_usable_bar_values(name, frame[name]).mean())
                if coverage < 1.0:
                    findings.append(
                        Finding(
                            "coverage.fields",
                            "blocked" if coverage <= 0 else "warning",
                            f"Bar field {name!r} is usable for {coverage:.1%} of scoped rows",
                            {"dataset": dataset, "field": name, "coverage": round(coverage, 4), "rows": len(frame)},
                        )
                    )
        elif not (
            dataset == "rq.index_components" and ctx.scope.indexes
            and set(required) <= set(_REQUIRED_COLUMNS[dataset])
        ):
            findings.append(Finding(
                "coverage.fields", "not_evaluated", "No scoped coverage rule for these fields",
                {"dataset": dataset, "fields": list(required)},
            ))
    return findings


# Quarterly statements are only stored once their report is disclosed, so a
# canonical range legitimately lags the requested research range by up to one
# annual reporting deadline plus the publication lag.
_REPORTING_LAG_DAYS = max(_QUARTER_DEADLINES.values()) + DISCLOSURE_LAG_DAYS


def _date_tolerance(dataset: str) -> int:
    if dataset == "canonical.fundamentals" or dataset.startswith("rq.financials."):
        return _REPORTING_LAG_DAYS
    return _DATE_TOLERANCE_DAYS


def _rule_coverage_dates(ctx: _Context) -> list[Finding] | None:
    findings: list[Finding] = []
    for dataset in ctx.scope.datasets:
        tolerance = _date_tolerance(dataset)
        if dataset == "rq.index_components" and ctx.scope.indexes:
            snapshots = ctx.index_snapshots()
            current = snapshots.loc[snapshots["__date"].between(ctx.start, ctx.end)]
            ranges = current.groupby("index_symbol")["__date"].agg(["min", "max"])
            missing = [
                index for index in ctx.scope.indexes
                if index not in ranges.index
                or ranges.at[index, "min"] > ctx.start + timedelta(days=tolerance)
                or ranges.at[index, "max"] < ctx.end - timedelta(days=tolerance)
            ]
            if missing:
                remedy = _remedy(
                    dataset, symbols=ctx.symbols, start=ctx.scope.start, end=ctx.end.date().isoformat()
                )
                findings.append(Finding(
                    "coverage.dates", "blocked", "Missing index snapshot coverage",
                    {"dataset": dataset, "indexes": missing}, {**remedy, "indexes": missing},
                ))
            continue
        status = ctx.store.catalog.status(dataset)
        # Session checks select exact bar repairs. A catalog-wide request could
        # otherwise include suspended days and override the point-in-time cutoff.
        if dataset == "rq.bars":
            if status["status"] not in {"ready", "missing"}:
                findings.append(
                    Finding(
                        "coverage.dates",
                        "blocked",
                        f"Dataset {dataset} is {status['status']}",
                        {"dataset": dataset, "status": status["status"]},
                    )
                )
            continue
        if status["status"] != "ready":
            findings.append(
                Finding(
                    "coverage.dates",
                    "blocked",
                    f"Dataset {dataset} is {status['status']}",
                    {"dataset": dataset, "status": status["status"]},
                    _remedy(dataset, symbols=ctx.symbols, start=ctx.scope.start, end=ctx.end.date().isoformat()),
                )
            )
            continue
        start = pd.Timestamp(status["date_start"]) if status.get("date_start") else None
        end = pd.Timestamp(status["date_end"]) if status.get("date_end") else None
        if start is None or end is None:
            findings.append(
                Finding(
                    "coverage.dates",
                    "not_evaluated",
                    f"Dataset {dataset} has no usable date range",
                    {"dataset": dataset},
                )
            )
            continue
        if start > ctx.start + timedelta(days=tolerance):
            findings.append(
                Finding(
                    "coverage.dates",
                    "blocked",
                    f"Dataset {dataset} starts at {start:%Y-%m-%d}, after the requested {ctx.scope.start}",
                    {
                        "dataset": dataset,
                        "required_start": ctx.scope.start,
                        "actual_start": f"{start:%Y-%m-%d}",
                    },
                    _remedy(dataset, symbols=ctx.symbols, start=ctx.scope.start, end=ctx.end.date().isoformat()),
                )
            )
        if end < ctx.end - timedelta(days=tolerance):
            findings.append(
                Finding(
                    "coverage.dates",
                    "blocked",
                    f"Dataset {dataset} ends at {end:%Y-%m-%d}, before the requested {ctx.end.date().isoformat()}",
                    {
                        "dataset": dataset,
                        "required_end": ctx.end.date().isoformat(),
                        "actual_end": f"{end:%Y-%m-%d}",
                    },
                    _remedy(dataset, symbols=ctx.symbols, start=ctx.scope.start, end=ctx.end.date().isoformat()),
                )
            )
    return findings


def _rule_session_coverage(ctx: _Context) -> list[Finding]:
    end = min(ctx.as_of, ctx.end)
    symbols = tuple(sorted(s for s in ctx.symbols if re.fullmatch(r"[0-9]{6}\.(SH|SZ)", s)))
    unsupported = sorted(ctx.symbols.difference(symbols))
    findings: list[Finding] = []
    if unsupported:
        findings.append(
            Finding(
                SESSION_RULE,
                "not_evaluated",
                "No reference calendar for these symbols",
                {"symbols": unsupported[:20], "symbol_count": len(unsupported), "dataset": "rq.bars"},
            )
        )
    if not symbols:
        return findings
    try:
        days, source = market_sessions(ctx.start, end)
    except CalendarUnavailable as exc:
        return findings + [
            Finding(SESSION_RULE, "not_evaluated", str(exc), {"dataset": "rq.bars"})
        ]
    ctx.session_evidence = {**source, "scan_complete": days.empty, "windows": 0}
    if days.empty:
        return findings
    # Reserve work before allocating a symbol-by-session grid.
    cells = len(days) * len(symbols)
    if cells > MAX_SESSION_KEYS:
        return findings + [
            Finding(
                SESSION_RULE,
                "not_evaluated",
                f"Session grid exceeds {MAX_SESSION_KEYS:,} keys; narrow the scope",
                {"keys": cells, "dataset": "rq.bars", "calendar": source},
            )
        ]
    ctx.budget.spend(cells)
    counts, confirmed, uncertain = audit_sessions(
        symbols, days, ctx.bar_keys(), ctx.suspension_states(), ctx.instruments()
    )
    ctx.session_evidence = {**source, **counts}
    evidence = {"dataset": "rq.bars", "calendar": source, **counts}
    if counts.get("ambiguous_lifetimes"):
        findings.append(
            Finding(
                SESSION_RULE,
                "not_evaluated",
                "Invalid or conflicting listing dates in the latest available snapshot",
                {**evidence, "dataset": "rq.instruments"},
            )
        )
    if counts["outside_lifetime"]:
        findings.append(
            Finding(
                SESSION_RULE,
                "blocked",
                "Observed bars conflict with the dated listing interval",
                evidence,
            )
        )
    categories: tuple[tuple[str, list[Gap], Level, str], ...] = (
        ("missing_keys", confirmed, "blocked", "Trading confirmed but bars missing"),
        (
            "unknown_keys",
            uncertain,
            "not_evaluated",
            "Absent bars with uncertain trading state or listing interval",
        ),
    )
    for key, gaps, level, reason in categories:
        if counts[key] and not gaps:
            message = f"{reason}. Detail budget exceeded for {key} across the scope, narrow it"
            detail = {**evidence, "truncated": True, "category": key}
            findings.append(Finding(SESSION_RULE, level, message, detail))
            if level == "blocked":
                findings.append(Finding(SESSION_RULE, "not_evaluated", message, detail))
            continue
        if len(gaps) > MAX_RANGES:
            # The old inline finding list stays bounded. Persist lossless detail
            # once per category and never give the summary a broad remedy.
            spans = [
                {"symbols": list(g.symbols), "start": g.start, "end": g.end} for g in gaps
            ]
            findings.append(
                Finding(
                    SESSION_RULE,
                    level,
                    f"{reason} in {len(gaps)} ranges (see segmented evidence)",
                    {**evidence, "category": key, "truncated": True, "ranges": spans},
                )
            )
            continue
        for gap in gaps:
            detail = {**evidence, "symbols": list(gap.symbols), "start": gap.start, "end": gap.end}
            remedy = None
            if level == "blocked":
                remedy = _remedy("rq.bars", symbols=gap.symbols, start=gap.start, end=gap.end)
            findings.append(
                Finding(
                    SESSION_RULE,
                    level,
                    f"{reason}: {gap.start}..{gap.end} ({', '.join(gap.symbols[:3])}"
                    f"{' ...' if len(gap.symbols) > 3 else ''})",
                    detail,
                    remedy,
                )
            )
    return findings


def _rule_keys_duplicates(ctx: _Context) -> list[Finding]:
    findings: list[Finding] = []
    for dataset in ctx.scope.datasets:
        spec = DATASETS[dataset]
        frame = ctx.bar_keys() if dataset == "rq.bars" else ctx.collect(dataset, spec.key_columns)
        if frame.empty:
            continue
        keys = [name for name in spec.key_columns if name in frame.columns]
        if len(keys) != len(spec.key_columns):
            continue
        key_values = ["__date", "symbol"] if dataset == "rq.bars" else keys
        duplicates = int(frame.duplicated(key_values).sum())
        if duplicates:
            findings.append(
                Finding(
                    "keys.duplicates",
                    "blocked",
                    f"Dataset {dataset} contains {duplicates} duplicate primary keys in scope",
                    {"dataset": dataset, "duplicate_rows": duplicates, "keys": list(keys)},
                )
            )
    return findings


def _rule_schema_partitions(ctx: _Context) -> list[Finding]:
    findings: list[Finding] = []
    for dataset in ctx.scope.datasets:
        required = _REQUIRED_COLUMNS.get(dataset)
        if not required:
            continue
        key_columns = DATASETS[dataset].key_columns
        reported = 0
        for path in ctx.store.catalog.files(dataset, start=ctx.start, end=ctx.end):
            ctx.budget.spend(0, files=1)
            names = set(pq.ParquetFile(path).schema_arrow.names)
            missing = sorted(set(required) - names)
            if not missing:
                continue
            if "symbol" in names and dataset in {"rq.bars", "rq.paused", "rq.instruments"}:
                with pq.ParquetFile(path) as parquet:
                    if not any(
                        batch.column(0).to_pandas().astype("string").str.strip().str.upper()
                        .isin(ctx.symbols).any()
                        for batch in parquet.iter_batches(columns=["symbol"], batch_size=65_536)
                    ):
                        continue
            level: Level = "blocked" if set(key_columns) - names else "warning"
            fingerprint = hashlib.sha256(
                json.dumps(sorted(names), ensure_ascii=True).encode("utf-8")
            ).hexdigest()[:12]
            findings.append(
                Finding(
                    "schema.partitions",
                    level,
                    f"Partition {path.name} of {dataset} misses columns {missing}",
                    {
                        "dataset": dataset,
                        "partition": str(path.relative_to(ctx.store.root)),
                        "missing_columns": missing,
                        "schema_fingerprint": fingerprint,
                    },
                    None if dataset == "rq.bars" else _remedy(
                        dataset, symbols=ctx.symbols, start=ctx.scope.start, end=ctx.end.date().isoformat()
                    ),
                )
            )
            reported += 1
            if reported >= 10:
                break
    return findings


_CANONICAL_JOIN_COLUMNS = ("symbol", "quarter", "available_date")
_DISCLOSURE_JOIN_COLUMNS = ("symbol", "quarter", "info_date", "if_adjusted")


def _disclosure_join(ctx: _Context) -> tuple[pd.DataFrame | None, str | None]:
    """Canonical rows joined to the earliest original disclosure per statement.

    A canonical row is only usable when both statements it depends on were
    disclosed, so the reference date is the later of the two first disclosures.
    A malformed partition returns a reason instead of raising, so one bad
    dataset does not hide the rest of the report.
    """

    canonical = ctx.canonical()
    if canonical.empty:
        return None, "No canonical fundamentals exist in the requested scope"
    missing = [name for name in _CANONICAL_JOIN_COLUMNS if name not in canonical.columns]
    if missing:
        return None, f"Canonical fundamentals are missing columns {missing}"
    disclosures = ctx.disclosures()
    if disclosures.empty:
        return None, "Statement staging is unavailable, so disclosure timing cannot be verified"
    missing = [name for name in _DISCLOSURE_JOIN_COLUMNS if name not in disclosures.columns]
    if missing:
        return None, f"Statement staging is missing columns {missing}"
    frame = disclosures.copy()
    frame["info_date"] = pd.to_datetime(frame["info_date"], errors="coerce")
    frame["quarter"] = frame["quarter"].astype(str).str.lower()
    frame["symbol"] = frame["symbol"].astype(str).str.upper()
    # Match the builder's two-statement inner join. An unknown revision flag
    # cannot establish an original vintage, even when the other side is valid.
    original = frame.loc[pd.to_numeric(frame["if_adjusted"], errors="coerce").eq(0)]
    first = original.groupby(["symbol", "quarter", "dataset"], as_index=False)["info_date"].min()
    first = first.groupby(["symbol", "quarter"])["info_date"].agg(["min", "max", "count"])
    period_end = pd.to_datetime(first.index.get_level_values("quarter").map(_quarter_end))
    valid = first["count"].eq(2) & first["min"].ge(period_end)
    first["original_date"] = first["max"].where(valid)
    rows = canonical.copy()
    rows["symbol"] = rows["symbol"].astype(str).str.upper()
    rows["quarter"] = rows["quarter"].astype(str).str.lower()
    rows["available_date"] = pd.to_datetime(rows["available_date"], errors="coerce")
    merged = rows.merge(first[["original_date"]], on=["symbol", "quarter"], how="left")
    return merged, None


def _rule_pit_available_date(ctx: _Context) -> list[Finding] | None:
    if "canonical.fundamentals" not in ctx.scope.fields:
        return None
    merged, reason = _disclosure_join(ctx)
    if merged is None:
        return [
            Finding(
                "pit.available_date",
                "not_evaluated",
                reason or "Statement staging is unavailable, so disclosure timing cannot be verified",
                {"canonical_rows": len(ctx.canonical())},
            )
        ]
    findings: list[Finding] = []
    comparable = merged.dropna(subset=["available_date", "original_date"])
    unverifiable = int(merged["original_date"].isna().sum())
    if unverifiable:
        findings.append(
            Finding(
                "pit.available_date",
                "not_evaluated",
                f"{unverifiable} canonical rows lack a valid pair of original disclosures",
                {"canonical_rows": len(merged), "unverifiable": unverifiable},
            )
        )
    early = comparable.loc[comparable["available_date"].le(comparable["original_date"])]
    if not early.empty:
        findings.append(
            Finding(
                "pit.available_date",
                "blocked",
                f"{len(early)} canonical rows claim availability on or before the disclosure date",
                {
                    "rows": len(early),
                    "samples": [
                        {
                            "symbol": str(row.symbol),
                            "quarter": str(row.quarter),
                            "available_date": f"{row.available_date:%Y-%m-%d}",
                            "disclosure_date": f"{row.original_date:%Y-%m-%d}",
                        }
                        for row in early.head(5).itertuples()
                    ],
                },
            )
        )
    later = comparable.loc[comparable["available_date"].gt(comparable["original_date"] + timedelta(days=31))]
    if not later.empty:
        findings.append(
            Finding(
                "pit.available_date",
                "warning",
                f"{len(later)} canonical rows become available more than 31 days after disclosure",
                {"rows": len(later), "sample_symbols": sorted(later["symbol"].unique())[:10]},
            )
        )
    return findings


def _rule_pit_first_disclosure(ctx: _Context) -> list[Finding] | None:
    if "canonical.fundamentals" not in ctx.scope.fields:
        return None
    merged, reason = _disclosure_join(ctx)
    if merged is None:
        if not reason:
            return []
        return [
            Finding(
                "pit.first_disclosure",
                "not_evaluated",
                reason,
                {"canonical_rows": len(ctx.canonical())},
            )
        ]
    comparable = merged.dropna(subset=["available_date", "original_date"])
    lag_one_day = comparable.loc[
        comparable["available_date"].gt(
            comparable["original_date"] + timedelta(days=DISCLOSURE_LAG_DAYS + 1)
        )
    ]
    if lag_one_day.empty:
        return []
    return [
        Finding(
            "pit.first_disclosure",
            "blocked",
            f"{len(lag_one_day)} canonical rows may be built from a later statement vintage",
            {
                "rows": len(lag_one_day),
                "samples": [
                    {
                        "symbol": str(row.symbol),
                        "quarter": str(row.quarter),
                        "available_date": f"{row.available_date:%Y-%m-%d}",
                        "original_date": f"{row.original_date:%Y-%m-%d}",
                    }
                    for row in lag_one_day.head(5).itertuples()
                ],
            },
        )
    ]


def _rule_pit_revision_present(ctx: _Context) -> list[Finding] | None:
    if "canonical.fundamentals" not in ctx.scope.fields:
        return None
    disclosures = ctx.disclosures()
    if disclosures.empty:
        return None
    adjusted = pd.to_numeric(disclosures["if_adjusted"], errors="coerce").fillna(0).eq(1)
    revisions = disclosures.loc[adjusted]
    if revisions.empty:
        return []
    return [
        Finding(
            "pit.revision_present",
            "warning",
            f"{len(revisions)} revised statement rows exist for scoped symbols",
            {
                "rows": len(revisions),
                "samples": [
                    {"symbol": str(row.symbol), "quarter": str(row.quarter), "info_date": str(row.info_date)[:10]}
                    for row in revisions.head(5).itertuples()
                ],
            },
        )
    ]


def _rule_pit_late_disclosure(ctx: _Context) -> list[Finding] | None:
    if "canonical.fundamentals" not in ctx.scope.fields:
        return None
    disclosures = ctx.disclosures()
    if disclosures.empty:
        return None
    frame = disclosures.copy()
    frame["info_date"] = pd.to_datetime(frame["info_date"], errors="coerce")
    frame["quarter"] = frame["quarter"].astype(str).str.lower()
    frame = frame.loc[pd.to_numeric(frame["if_adjusted"], errors="coerce").eq(0)]
    frame = frame.dropna(subset=["info_date"])
    frame["period_end"] = frame["quarter"].map(_quarter_end)
    frame = frame.dropna(subset=["period_end"])
    if frame.empty:
        return None
    frame["lag_days"] = (frame["info_date"] - frame["period_end"]).dt.days
    frame["deadline"] = frame["quarter"].str[-1].astype(int).map(_QUARTER_DEADLINES)
    late = frame.loc[frame["lag_days"].gt(frame["deadline"])]
    if late.empty:
        return []
    worst = late.sort_values("lag_days", ascending=False).head(5)
    return [
        Finding(
            "pit.late_disclosure",
            "warning",
            f"{len(late)} statement rows were disclosed after their reporting deadline",
            {
                "rows": len(late),
                "samples": [
                    {
                        "symbol": str(row.symbol),
                        "quarter": str(row.quarter),
                        "info_date": f"{row.info_date:%Y-%m-%d}",
                        "lag_days": int(row.lag_days),
                    }
                    for row in worst.itertuples()
                ],
            },
        )
    ]


def _rule_universe_future_constituent(ctx: _Context) -> list[Finding] | None:
    if not ctx.scope.indexes:
        return None
    findings: list[Finding] = []
    frame = ctx.index_snapshots()
    for index in ctx.scope.indexes:
        scoped = frame.loc[
            frame["index_symbol"].eq(index) & frame["__date"].ge(ctx.as_of - timedelta(days=800))
        ]
        if scoped.empty:
            findings.append(
                Finding(
                    "universe.future_constituent",
                    "not_evaluated",
                    f"No constituent snapshots exist for {index}",
                    {"index": index},
                )
            )
            continue
        dates = scoped["__date"]
        eligible = dates.loc[dates.le(ctx.as_of)]
        later = dates.loc[dates.gt(ctx.as_of)]
        if eligible.empty and not later.empty:
            findings.append(
                Finding(
                    "universe.future_constituent",
                    "blocked",
                    f"Only future constituent snapshots exist for {index}",
                    {"index": index, "as_of": ctx.scope.as_of, "next_snapshot": f"{later.min():%Y-%m-%d}"},
                )
            )
            continue
        if eligible.empty:
            findings.append(
                Finding(
                    "universe.future_constituent",
                    "not_evaluated",
                    f"Constituent snapshots for {index} have no usable date",
                    {"index": index},
                )
            )
            continue
        age = int((ctx.as_of - eligible.max()).days)
        if age > _MEMBERSHIP_WARN_DAYS:
            findings.append(
                Finding(
                    "universe.future_constituent",
                    "warning",
                    f"Constituent snapshot for {index} is {age} days older than the decision date",
                    {"index": index, "snapshot": f"{eligible.max():%Y-%m-%d}", "age_days": age},
                )
            )
    return findings


def _rule_prices_integrity(ctx: _Context) -> list[Finding]:
    frame = ctx.prices()
    if frame.empty:
        return []
    # Use the existing price scan, even for a contract with no explicit fields.
    # Legacy rows may carry only raw_close. Concatenating a newer partition
    # creates three all-null range cells for each such row. Treat a partially
    # populated raw range as invalid, while preserving explicit field checks.
    invalid_fields = [
        name for name in _REQUIRED_COLUMNS["rq.bars"][2:] if name in frame
        and not _usable_bar_values(name, frame[name]).all()
    ]
    optional = ("raw_open", "raw_high", "raw_low")
    present = [name for name in optional if name in frame]
    if present:
        active = frame[present].notna().any(axis=1)
        if active.any():
            invalid_fields.extend(
                name for name in optional
                if name not in frame or not _usable_bar_values(name, frame.loc[active, name]).all()
            )
    inconsistent = _invalid_ohlc(frame)
    findings: list[Finding] = []
    if inconsistent or invalid_fields:
        findings.append(Finding(
            "prices.integrity", "blocked", "Invalid bar values or inconsistent OHLC prices",
            {"dataset": "rq.bars", "invalid_fields": invalid_fields, "inconsistent": inconsistent},
        ))
    return findings


def _rule_prices_adjustment(ctx: _Context) -> list[Finding]:
    frame = ctx.prices()
    if frame.empty:
        return []
    findings: list[Finding] = []
    missing = _missing_columns(frame, ("close", "raw_close"))
    if missing:
        return [
            Finding(
                "prices.adjustment",
                "not_evaluated",
                "Price adjustment inputs are missing",
                {"dataset": "rq.bars", "missing_columns": missing},
            )
        ]
    close = pd.to_numeric(frame["close"], errors="coerce")
    raw = pd.to_numeric(frame["raw_close"], errors="coerce")
    ratio = close / raw.where(raw.gt(0))
    usable = (np.isfinite(ratio) & ratio.gt(0)).fillna(False)
    invalid = int((~usable).sum())
    if invalid:
        findings.append(
            Finding(
                "prices.adjustment",
                "blocked",
                f"{invalid} bar rows have an unusable adjusted/raw price ratio",
                {"rows": invalid},
            )
        )
    working = frame.assign(ratio=ratio).loc[usable].sort_values(["symbol", "__date"])
    working["change"] = working.groupby("symbol")["ratio"].pct_change().abs()
    jumps = working.loc[np.isfinite(working["change"]) & working["change"].gt(_ADJUSTMENT_JUMP)]
    if not jumps.empty:
        findings.append(
            Finding(
                "prices.adjustment",
                "warning",
                f"{len(jumps)} sessions change the adjusted/raw ratio by more than "
                f"{_ADJUSTMENT_JUMP:.0%}; corporate-action data is unavailable to confirm the cause",
                {
                    "rows": len(jumps),
                    "samples": [
                        {
                            "symbol": str(record["symbol"]),
                            "date": pd.Timestamp(record["__date"]).strftime("%Y-%m-%d"),
                            "ratio_change": round(float(record["change"]), 4),
                        }
                        for record in jumps.head(5)[["symbol", "__date", "change"]].to_dict(
                            "records"
                        )
                    ],
                },
            )
        )
    return findings


def _rule_execution_partial_state(ctx: _Context) -> list[Finding]:
    bars = ctx.bar_keys()
    if ctx.scope.require_trading and not ctx.session_evidence.get("observed_keys"):
        return [Finding(
            "execution.partial_state", "not_evaluated", "No in-session bars demonstrate trading activity",
            {"bar_keys": len(bars)},
        )]
    if bars.empty:
        return []
    paused = ctx.suspension_states()
    if paused.empty:
        return [
            Finding(
                "execution.partial_state",
                "not_evaluated",
                "No suspension state exists in scope; execution outcomes are not evaluable",
                {"bar_keys": len(bars)},
            )
        ]
    merged = bars.merge(paused[["__date", "symbol", "paused"]], on=["__date", "symbol"], how="left")
    covered = int(merged["paused"].notna().sum())
    findings: list[Finding] = []
    rule = "execution.partial_state"
    if covered < len(merged):
        coverage = covered / len(merged)
        findings.append(Finding(
            rule, "not_evaluated", f"Suspension state covers {coverage:.1%} of scoped bar keys",
            {"covered": covered, "required": len(merged), "coverage": round(coverage, 4)},
        ))
    halted = merged["paused"].eq(True).fillna(False)
    trading = merged["paused"].eq(False).fillna(False)
    suspended = int(halted.sum()) + ctx.session_evidence.get("suspended_without_bar", 0)
    if ctx.scope.require_trading and suspended:
        findings.append(Finding(
            rule, "not_evaluated", "Suspended sessions cannot demonstrate trade execution",
            {"suspended": suspended},
        ))
    for column in ("volume", "amount"):
        if column not in merged:
            if ctx.scope.require_trading:
                findings.append(Finding(
                    rule, "not_evaluated", f"No {column} evidence for execution", {"field": column}
                ))
            continue
        values = pd.to_numeric(merged[column], errors="coerce")
        conflict = halted & values.gt(0)
        if conflict.any():
            findings.append(Finding(
                "coverage.fields" if column in ctx.scope.fields.get("rq.bars", ()) else rule,
                "blocked", f"Positive {column} during suspension",
                {"field": column, "rows": int(conflict.sum())},
            ))
        zero = trading & values.eq(0)
        if zero.any():
            findings.append(Finding(
                rule, "not_evaluated" if ctx.scope.require_trading else "warning",
                f"Non-suspended bars with zero {column} do not establish tradability",
                {"field": column, "rows": int(zero.sum()),
                 "samples": merged.loc[zero, ["symbol", "__date"]].head(5).astype(str).to_dict("records")},
            ))
    return findings


_RULES: dict[str, Any] = {
    "coverage.fields": _rule_coverage_fields,
    "coverage.dates": _rule_coverage_dates,
    SESSION_RULE: _rule_session_coverage,
    "keys.duplicates": _rule_keys_duplicates,
    "schema.partitions": _rule_schema_partitions,
    "pit.available_date": _rule_pit_available_date,
    "pit.first_disclosure": _rule_pit_first_disclosure,
    "pit.revision_present": _rule_pit_revision_present,
    "pit.late_disclosure": _rule_pit_late_disclosure,
    "universe.future_constituent": _rule_universe_future_constituent,
    "prices.adjustment": _rule_prices_adjustment,
    "prices.integrity": _rule_prices_integrity,
    "execution.partial_state": _rule_execution_partial_state,
}


def _data_version(
    store: RuntimeStore, datasets: Iterable[str], session_evidence: dict[str, Any]
) -> dict[str, Any]:
    entries: dict[str, Any] = {}
    for dataset in sorted(datasets):
        files = store.catalog.files(dataset)
        digest = hashlib.sha256()
        for path in files:
            stat = path.stat()
            relative = path.relative_to(store.root).as_posix()
            digest.update(f"{relative}:{stat.st_size}:{stat.st_mtime_ns}\n".encode("utf-8"))
        entries[dataset] = {"files": len(files), "digest": digest.hexdigest()[:16]}
    sources = {"datasets": entries, "session_coverage": session_evidence}
    aggregate = hashlib.sha256(
        json.dumps(sources, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    return {**sources, "aggregate": aggregate}


def evaluate(
    scope: ResearchScope,
    *,
    root: str | Path | None = None,
    store: RuntimeStore | None = None,
    now: datetime | None = None,
) -> ReadinessReport:
    """Evaluate one research scope and return a self-describing report."""

    runtime = store if store is not None else RuntimeStore(root)
    context = _Context(runtime, scope)
    findings: list[Finding] = []
    evaluated: list[str] = []
    unevaluated: list[dict[str, Any]] = []
    for name in sorted(_RULES):
        try:
            result = _RULES[name](context)
        except (_InvalidPartition, pa.ArrowInvalid, OSError) as exc:
            # Corrupt evidence cannot prove a missing session or justify a sync.
            reason = str(exc) if isinstance(exc, _InvalidPartition) else "Unreadable partition"
            findings.append(Finding(name, "not_evaluated", reason, {"error": type(exc).__name__}))
            unevaluated.append({"rule": name, "reason": reason})
            continue
        except _BudgetExceeded as exc:
            findings.append(
                Finding(
                    name,
                    "not_evaluated",
                    f"Scan budget exceeded: {exc}",
                    {"scanned_rows": context.budget.rows, "max_rows": scope.max_rows},
                )
            )
            unevaluated.append({"rule": name, "reason": f"scan budget exceeded ({context.budget.rows} rows)"})
            continue
        if result is None:
            continue
        evaluated.append(name)
        for finding in result:
            findings.append(finding)
            if finding.level == "not_evaluated":
                unevaluated.append({"rule": name, "reason": finding.message})
    findings.sort(key=lambda item: (item.rule, item.level, item.message))
    blocked = any(item.level == "blocked" for item in findings)
    warning = any(item.level == "warning" for item in findings)
    status: Status = "blocked" if blocked else "warning" if warning else "partial" if unevaluated else "ready"
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    inputs = {*scope.datasets, "rq.paused", "rq.instruments"}
    if scope.indexes:
        inputs.add("rq.index_components")
    if "canonical.fundamentals" in scope.fields:
        inputs.update(("rq.financials.income", "rq.financials.balance"))
    return ReadinessReport(
        scope=scope.to_dict(),
        status=status,
        complete=not unevaluated,
        findings=tuple(findings),
        evaluated_rules=tuple(evaluated),
        unevaluated_rules=tuple(unevaluated),
        data_version=_data_version(runtime, inputs, context.session_evidence),
        checked_at=stamp,
    )


__all__ = [
    "Finding",
    "ReadinessReport",
    "ResearchScope",
    "RULE_VERSION",
    "ScanBudget",
    "evaluate",
]


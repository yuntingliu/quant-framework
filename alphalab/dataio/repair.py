"""Minimal, verifiable repair plans for readiness gaps.

A readiness report says what is missing. A repair plan turns the repairable
findings into the smallest set of sync requests, executes them, and then
re-reads the actual data instead of trusting the job's success status.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

from alphalab.dataio.errors import DataLoadError, DataValidationError
from alphalab.dataio.readiness import (
    ReadinessReport,
    ResearchScope,
    _Context,
    _invalid_ohlc,
    _rule_session_coverage,
    _usable_bar_values,
    evaluate,
)
from alphalab.dataio.rq_frames import check_bar_bounds
from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.session_coverage import SESSION_RULE, market_sessions

_TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}
MAX_REPAIR_STEPS = 100
MAX_BAR_SYMBOLS = 1_000
_DEFAULT_SYNC_FIELDS = ("market_cap", "roe")
_DATASETS_BY_SYNC: dict[str, frozenset[str]] = {
    "daily-factors": frozenset({"rq.daily_factors"}),
    "fundamentals": frozenset(
        {"canonical.fundamentals", "rq.financials.income", "rq.financials.balance"}
    ),
    "bars": frozenset({"rq.bars"}),
    "market-state": frozenset({"rq.paused", "rq.is_st"}),
    "index-components": frozenset({"rq.index_components"}),
    "instruments": frozenset({"rq.instruments"}),
    "factors": frozenset({"runtime.factor_returns"}),
}


@dataclass(frozen=True)
class RepairStep:
    id: str
    rules: tuple[str, ...]
    dataset: str
    symbols: tuple[str, ...]
    start: str
    end: str
    fields: tuple[str, ...]
    reason: str
    levels: tuple[str, ...] = ("blocked",)
    indexes: tuple[str, ...] = ()

    def to_request(self) -> dict[str, Any]:
        request: dict[str, Any] = {
            "datasets": [self.dataset],
            "symbols": list(self.symbols),
            "start": self.start,
            "end": self.end,
            "force": True,
        }
        if self.dataset == "index-components":
            if not self.indexes:
                raise ValueError("Refresh this plan with explicit index symbols")
            request["index_symbols"] = list(self.indexes)
        if self.dataset == "daily-factors":
            request["daily_factors"] = list(self.fields or _DEFAULT_SYNC_FIELDS)
        return request

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "rules": list(self.rules),
            "dataset": self.dataset,
            "symbols": list(self.symbols),
            "start": self.start,
            "end": self.end,
            "fields": list(self.fields),
            "reason": self.reason,
            "levels": list(self.levels),
            **({"indexes": list(self.indexes)} if self.indexes else {}),
        }


@dataclass(frozen=True)
class RepairPlan:
    report_id: str
    scope: Mapping[str, Any]
    status_before: str
    steps: tuple[RepairStep, ...]
    skipped: tuple[Mapping[str, Any], ...]
    warnings: tuple[str, ...]
    created_at: str
    batches: tuple[tuple[RepairStep, ...], ...] = ()

    def iter_steps(self) -> Iterator[RepairStep]:
        """Inspect all targets, including those requiring batch selection."""
        yield from self.steps
        for batch in self.batches:
            yield from batch

    def preview(self) -> dict[str, Any]:
        """Summarize exact bar targets separately from other dataset requests."""
        steps = tuple(self.iter_steps())
        sessions = pd.DatetimeIndex([])
        if any(step.dataset == "bars" for step in steps):
            sessions, _ = market_sessions(
                pd.Timestamp(self.scope["start"]), pd.Timestamp(self.scope["as_of"])
            )

        def summary(group: tuple[RepairStep, ...]) -> dict[str, Any]:
            targets = 0
            for step in group:
                if step.dataset == "bars":
                    first, stop = sessions.slice_locs(step.start, step.end)
                    targets += len(step.symbols) * int(stop - first)
            return {
                "steps": len(group), "targets": targets,
                "symbols": len({code for step in group for code in step.symbols}),
                "datasets": sorted({step.dataset for step in group}),
                "start": min((step.start for step in group), default=""),
                "end": max((step.end for step in group), default=""),
            }

        return {**summary(steps), "digest": self.digest, "batches": [summary(b) for b in self.batches]}

    def for_batch(self, index: int | None) -> RepairPlan:
        """Select one zero-based batch from a stored plan."""
        if not self.batches:
            raise ValueError("This plan has no batches. Omit batch_index")
        if index is None or not 0 <= index < len(self.batches):
            raise ValueError(f"Select batch_index in [0, {len(self.batches)})")
        return replace(
            self, steps=self.batches[index], batches=(),
            warnings=(*self.warnings, f"Selected batch {index + 1} of {len(self.batches)}"),
        )

    @property
    def digest(self) -> str:
        payload = {
            "report_id": self.report_id,
            "scope": dict(self.scope),
            "steps": [step.to_dict() for step in self.iter_steps()],
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
        ).hexdigest()[:16]

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "digest": self.digest,
            "scope": dict(self.scope),
            "status_before": self.status_before,
            **({"batches": [[s.to_dict() for s in b] for b in self.batches]} if self.batches else {}),
            "steps": [step.to_dict() for step in self.steps],
            "skipped": [dict(item) for item in self.skipped],
            "warnings": list(self.warnings),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> RepairPlan:
        def decode(items):
            return tuple(
                RepairStep(
                    id=str(item["id"]),
                    rules=tuple(item.get("rules") or ()),
                    dataset=str(item["dataset"]),
                    symbols=tuple(item.get("symbols") or ()),
                    start=str(item["start"]),
                    end=str(item["end"]),
                    fields=tuple(item.get("fields") or ()),
                    reason=str(item.get("reason") or ""),
                    levels=tuple(item.get("levels") or ("blocked",)),
                    indexes=tuple(item.get("indexes") or ()),
                )
                for item in items
            )

        return cls(
            report_id=str(value.get("report_id") or ""),
            scope=dict(value.get("scope") or {}),
            status_before=str(value.get("status_before") or "blocked"),
            steps=decode(value.get("steps") or ()),
            batches=tuple(decode(batch) for batch in value.get("batches") or ()),
            skipped=tuple(value.get("skipped") or ()),
            warnings=tuple(value.get("warnings") or ()),
            created_at=str(value.get("created_at") or ""),
        )


@dataclass(frozen=True)
class RepairStepOutcome:
    step_id: str
    status: str
    job_id: str | None = None
    message: str = ""
    resolved: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "status": self.status,
            "job_id": self.job_id,
            "message": self.message,
            "resolved": self.resolved,
        }


@dataclass(frozen=True)
class RepairOutcome:
    status: str
    stopped: bool
    steps: tuple[RepairStepOutcome, ...]
    status_before: str
    status_after: str | None
    message: str
    report_after: Mapping[str, Any] | None = None
    plan: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "stopped": self.stopped,
            "status_before": self.status_before,
            "status_after": self.status_after,
            "message": self.message,
            "steps": [step.to_dict() for step in self.steps],
            "report_after": dict(self.report_after) if self.report_after else None,
            "plan": dict(self.plan),
        }


def _normalize(value: Any) -> str:
    return str(value).strip()


def _repair_findings(payload: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """Only a complete, confirmed session category can supply segmented remedies."""
    for finding in payload.get("findings") or ():
        evidence = finding.get("evidence") or {}
        if (
            finding.get("rule") == SESSION_RULE
            and finding.get("level") == "blocked"
            and evidence.get("category") == "missing_keys"
            and "missing_keys" not in (evidence.get("incomplete") or ())
            and evidence.get("ranges")
        ):
            for span in evidence["ranges"]:
                yield {**finding, "remedy": {**span, "dataset": "bars"}}
        else:
            yield finding


def plan_repair(
    report: ReadinessReport | Mapping[str, Any],
    *,
    include_warnings: bool = False,
    now: datetime | None = None,
) -> RepairPlan:
    """Build the smallest plan that addresses every blocked finding.

    Warnings describe usable data, so they are not repaired unless the caller
    opts in: a warning that survives a resync (a suspended day with no bar, for
    example) would otherwise stop the plan before later blockers are fixed.
    """

    payload = report.to_dict() if isinstance(report, ReadinessReport) else dict(report)
    scope = ResearchScope.from_dict(payload["scope"])
    scope_symbols = set(scope.symbols)
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    skipped: list[dict[str, Any]] = []
    warnings: list[str] = []
    for finding in _repair_findings(payload):
        level = finding.get("level")
        remedy = finding.get("remedy")
        if level == "not_evaluated":
            skipped.append(
                {"rule": finding.get("rule"), "reason": "condition could not be evaluated"}
            )
            continue
        if level == "warning" and not include_warnings:
            skipped.append(
                {
                    "rule": finding.get("rule"),
                    "reason": "warning only; pass include_warnings to repair it",
                }
            )
            continue
        if level not in {"blocked", "warning"}:
            skipped.append({"rule": finding.get("rule"), "reason": f"unknown level {level!r}"})
            continue
        if not remedy:
            skipped.append(
                {"rule": finding.get("rule"), "reason": "no automatic repair is defined"}
            )
            continue
        dataset = _normalize(remedy.get("dataset") or (remedy.get("datasets") or [""])[0])
        if not dataset:
            skipped.append({"rule": finding.get("rule"), "reason": "remedy has no dataset"})
            continue
        if finding.get("rule") == SESSION_RULE and (
            level != "blocked"
            or SESSION_RULE not in (payload.get("evaluated_rules") or ())
            or dataset != "bars"
            or not remedy.get("start")
            or not remedy.get("end")
        ):
            skipped.append({"rule": SESSION_RULE, "reason": "no confirmed session interval"})
            continue
        symbols = {
            str(symbol).upper()
            for symbol in remedy.get("symbols") or ()
            if str(symbol).strip()
        }
        outside = sorted(symbols - scope_symbols)
        if outside:
            warnings.append(
                f"{finding.get('rule')}: dropped out-of-scope symbols {outside[:5]}"
            )
            symbols -= set(outside)
        if not symbols:
            if dataset == "bars" or finding.get("rule") == SESSION_RULE:
                skipped.append(
                    {"rule": finding.get("rule"), "reason": "no in-scope symbols for bar repair"}
                )
                continue
            symbols = set(scope.symbols)
        start = max(str(remedy.get("start") or scope.start), scope.start)
        end = min(str(remedy.get("end") or scope.end), scope.as_of or scope.end)
        indexes = ()
        if dataset == "index-components":
            requested = remedy.get("indexes", scope.indexes)
            indexes = tuple(index for index in scope.indexes if index in requested)
            if not indexes:
                skipped.append({"rule": finding.get("rule"), "reason": "no explicit index symbols"})
                continue
        if start > end:
            skipped.append(
                {"rule": finding.get("rule"), "reason": "gap lies outside the scope dates"}
            )
            continue
        fields = tuple(
            sorted({str(name) for name in remedy.get("fields") or () if str(name).strip()})
        )
        if dataset == "daily-factors" and not fields:
            fields = scope.fields.get("rq.daily_factors", ())
        key = (dataset, start, end)
        entry = grouped.setdefault(
            key,
            {
                "dataset": dataset,
                "start": start,
                "end": end,
                "symbols": set(),
                "indexes": set(),
                "fields": set(),
                "rules": set(),
                "levels": set(),
                "reasons": [],
            },
        )
        entry["symbols"].update(symbols)
        entry["indexes"].update(indexes)
        entry["fields"].update(fields)
        entry["rules"].add(str(finding.get("rule")))
        entry["levels"].add(str(level))
        entry["reasons"].append(str(finding.get("message") or ""))
    steps: list[RepairStep] = []
    ordered = sorted(
        grouped.items(),
        key=lambda item: (
            0 if "blocked" in item[1]["levels"] else 1,
            item[0][0],
            item[0][1],
            item[0][2],
        ),
    )
    for (dataset, start, end), entry in ordered:
        symbols = tuple(sorted(entry["symbols"]))
        fields = tuple(sorted(entry["fields"]))
        indexes = tuple(index for index in scope.indexes if index in entry["indexes"])
        levels = tuple(sorted(entry["levels"]))
        limit = MAX_BAR_SYMBOLS if dataset == "bars" else len(symbols)
        for offset in range(0, len(symbols), limit):
            chunk = symbols[offset : offset + limit]
            step_id = hashlib.sha256(
                json.dumps(
                    [dataset, start, end, list(chunk), list(fields), list(levels), *indexes],
                    ensure_ascii=True,
                ).encode("utf-8")
            ).hexdigest()[:12]
            steps.append(
                RepairStep(
                    id=step_id,
                    rules=tuple(sorted(entry["rules"])),
                    dataset=dataset,
                    symbols=chunk,
                    start=start,
                    end=end,
                    fields=fields,
                    reason="; ".join(dict.fromkeys(entry["reasons"])),
                    levels=levels,
                    indexes=indexes,
                )
            )
    batches = ()
    if len(steps) > MAX_REPAIR_STEPS:
        batches = tuple(
            tuple(steps[i : i + MAX_REPAIR_STEPS]) for i in range(0, len(steps), MAX_REPAIR_STEPS)
        )
        warnings.append(f"Execution is limited to one of {len(batches)} batches at a time")
        steps = []
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    return RepairPlan(
        report_id=str(payload.get("report_id") or ""),
        scope=scope.to_dict(),
        status_before=str(payload.get("status") or "blocked"),
        steps=tuple(steps),
        skipped=tuple(skipped),
        warnings=tuple(dict.fromkeys(warnings)),
        created_at=stamp,
        batches=batches,
    )


def _default_submit(store: RuntimeStore) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    """Refuse active work before initializing the manager and its recovery path."""

    manager = None

    def submit(request: Mapping[str, Any]) -> Mapping[str, Any]:
        nonlocal manager
        active = [
            job
            for job in store.operations.list_jobs(limit=100)
            if job["status"] in {"queued", "running"}
        ]
        if active:
            raise DataLoadError(
                "An RQ sync job is already active: "
                f"{active[0]['id']}; wait for it to finish before repairing"
            )
        # A no-op plan or an already active job never needs the live provider stack.
        from alphalab.dataio.sync import SyncJobManager, SyncRequest

        if manager is None:
            manager = SyncJobManager(store.root)
        return manager.submit(SyncRequest(**dict(request)), repair=True)

    return submit


def _default_wait(
    store: RuntimeStore, timeout_seconds: float, poll_seconds: float
) -> Callable[[str], Mapping[str, Any]]:
    def wait(job_id: str) -> Mapping[str, Any]:
        deadline = time.monotonic() + timeout_seconds
        while True:
            job = store.operations.get_job(job_id) or {}
            if job.get("status") in _TERMINAL:
                return job
            if time.monotonic() >= deadline:
                return {**job, "status": "timeout"}
            time.sleep(poll_seconds)

    return wait


def _session_matches(
    store: RuntimeStore, scope: ResearchScope, step: RepairStep, *, restored: bool
) -> bool:
    """Recheck this exact set of security-days, preserving the original decision date."""

    if (
        step.dataset != "bars"
        or not step.symbols
        or not set(step.symbols).issubset(scope.symbols)
        or not scope.start <= step.start <= step.end <= (scope.as_of or scope.end)
    ):
        return False
    ctx = _Context(store, replace(scope, start=step.start, symbols=step.symbols))
    # Restrict price and state reads while keeping instrument snapshots up to as_of.
    ctx.end = pd.Timestamp(step.end)
    findings = _rule_session_coverage(ctx)
    if not restored:
        # A stored plan can outlive both its missing bars and its trading evidence.
        return any(
            f.level == "blocked"
            and f.remedy
            and f.remedy.get("start") == step.start
            and f.remedy.get("end") == step.end
            and tuple(f.remedy.get("symbols", ())) == step.symbols
            for f in findings
        )
    if findings:
        return False
    days, _ = market_sessions(ctx.start, ctx.end)
    expected = len(days) * len(step.symbols)
    if not expected or ctx.session_evidence.get("observed_keys") != expected:
        return False
    # A bar alone does not prove the original open-market evidence still exists.
    bars = ctx.bar_keys()
    states = ctx.suspension_states()
    open_keys = states["__date"].isin(days) & states["paused"].eq(False)
    if bars["__date"].isin(days).sum() != expected or open_keys.sum() != expected:
        return False
    # A successful write can still contain placeholder prices. Only judge
    # the sessions targeted by this step, even if the wider report is partial.
    required = (*_BAR_FIELDS, *scope.fields.get("rq.bars", ()))
    columns = _RAW_RANGE
    prices = ctx.collect("rq.bars", ("date", "symbol", *columns, *required))
    if not {"close", "raw_close", "__date", *required} <= set(prices):
        return False
    prices = prices.loc[prices["__date"].isin(days)]
    if _invalid_ohlc(prices) or any(
        not _usable_bar_values(name, prices[name]).all() for name in required
    ):
        return False
    for column in columns:
        if column in prices and not _usable_bar_values(column, prices[column]).all():
            return False
    return len(prices) == expected


_BAR_FIELDS = ("open", "high", "low", "close", "raw_close", "volume", "amount")
_RAW_RANGE = ("raw_open", "raw_high", "raw_low")


def validate_bar_values(
    frame: pd.DataFrame, *, required: tuple[str, ...] = (), provider: bool = True
) -> None:
    """Require both OHLC legs from RQ, allowing legacy stores with only raw_close."""
    fields = {*_BAR_FIELDS, *required}
    if provider or set(_RAW_RANGE).intersection(frame):
        fields.update(_RAW_RANGE)
    if not fields.issubset(frame):
        raise DataValidationError("BAR_SCHEMA: missing required bar fields")
    if _invalid_ohlc(frame) or any(
        not _usable_bar_values(name, frame[name]).all() for name in fields
    ):
        raise DataValidationError("BAR_VALUES: invalid OHLC, activity or required field")


def publish_bar_repair(
    store: RuntimeStore,
    scope: ResearchScope,
    step: RepairStep,
    frame: pd.DataFrame,
    *,
    provider: bool,
) -> None:
    """An authorized step is a rectangle of symbols and exchange sessions."""
    check_bar_bounds(frame, step.symbols, step.start, step.end)
    days, _ = market_sessions(pd.Timestamp(step.start), pd.Timestamp(step.end))
    expected = len(step.symbols) * len(days)
    # Uniqueness + membership + cardinality gives exact equality without a large key set.
    if not expected or len(frame) != expected or not pd.to_datetime(frame["date"]).isin(days).all():
        raise DataValidationError(f"BAR_TARGETS: expected {expected} keys, got {len(frame)}")
    validate_bar_values(frame, required=scope.fields.get("rq.bars", ()), provider=provider)
    with (
        store.dataset_lock("rq.bars"),
        store.dataset_read_lock("rq.instruments"),
        store.dataset_read_lock("rq.paused"),
    ):
        # A successful request can be delayed, or race an independent dataset writer.
        if not _session_matches(store, scope, step, restored=False):
            raise DataLoadError("BAR_STALE: trading evidence or gap changed before publication")
        with store._insert_repair_bars(frame):
            if not _session_matches(store, scope, step, restored=True):
                raise DataLoadError("BAR_READBACK: could not verify the stored targets")


def _daily_factors_match(store: RuntimeStore, scope: ResearchScope, step: RepairStep) -> bool:
    """Reporting thresholds are not acceptance thresholds for a requested field."""
    ctx = _Context(store, replace(scope, start=step.start, symbols=step.symbols))
    ctx.end = pd.Timestamp(step.end)
    keys = ["symbol", "__date"]
    bars = ctx.bar_keys()
    frame = ctx.collect("rq.daily_factors", ("date", "symbol", "field", "value"))
    if bars.empty or frame.empty or bars.duplicated(keys).any():
        return False
    targets = pd.MultiIndex.from_frame(bars[keys])
    for name in step.fields:
        rows = frame.loc[frame["field"].eq(name)]
        values = pd.to_numeric(rows["value"], errors="coerce")
        if rows.duplicated(keys).any() or not np.isfinite(values).fillna(False).all():
            return False
        if not targets.isin(pd.MultiIndex.from_frame(rows[keys])).all():
            return False
    return bool(step.fields)


def _unresolved(report: ReadinessReport, step: RepairStep) -> bool:
    """True when a finding this step was meant to fix is still present."""

    rules = set(step.rules)
    levels = set(step.levels)
    allowed = _DATASETS_BY_SYNC.get(step.dataset, frozenset())
    step_symbols = set(step.symbols)
    if SESSION_RULE in rules and SESSION_RULE not in report.evaluated_rules:
        return True
    if step.dataset == "index-components" and "coverage.dates" not in report.evaluated_rules:
        return True
    for finding in report.findings:
        if finding.rule not in rules:
            continue
        if finding.rule == SESSION_RULE:
            # Verify only this interval, and never accept a loss of state as a repair.
            first = finding.evidence.get("start")
            last = finding.evidence.get("end")
            if first and last and (last < step.start or first > step.end):
                continue
            # Scope-wide summaries cannot identify a particular failing key.
            # _session_matches checks the step's own symbols and dates separately.
            if not first and (
                finding.evidence.get("truncated") or finding.evidence.get("outside_lifetime")
            ):
                continue
        elif finding.level not in levels:
            continue
        evidence = finding.evidence or {}
        dataset = evidence.get("dataset")
        if dataset and allowed and dataset not in allowed:
            continue
        symbols = {
            str(value).upper()
            for value in evidence.get("symbols") or ()
            if isinstance(value, str)
        }
        if symbols and not symbols & step_symbols:
            continue
        return True
    return False


def execute_repair(
    plan: RepairPlan,
    *,
    root: str | None = None,
    store: RuntimeStore | None = None,
    submit: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    wait: Callable[[str], Mapping[str, Any]] | None = None,
    recheck: Callable[[ResearchScope], ReadinessReport] | None = None,
    timeout_seconds: float = 600.0,
    poll_seconds: float = 0.25,
) -> RepairOutcome:
    """Run a plan once, verifying the stored data after each successful job."""

    runtime = store if store is not None else RuntimeStore(root)
    scope = ResearchScope.from_dict(plan.scope)
    submit = submit or _default_submit(runtime)
    wait = wait or _default_wait(runtime, timeout_seconds, poll_seconds)
    recheck = recheck or (lambda current: evaluate(current, store=runtime))
    oversized = any(
        step.dataset == "bars" and len(step.symbols) > MAX_BAR_SYMBOLS for step in plan.steps
    )
    if plan.batches or len(plan.steps) > MAX_REPAIR_STEPS or oversized:
        return RepairOutcome(
            status="failed",
            stopped=True,
            steps=(),
            status_before=plan.status_before,
            status_after=plan.status_before,
            message="Execution budget exceeded. Select one batch or regenerate the plan",
        )
    if not plan.steps:
        return RepairOutcome(
            status="nothing_to_repair",
            stopped=False,
            steps=(),
            status_before=plan.status_before,
            status_after=plan.status_before,
            message="No repairable findings were found",
            plan=plan.to_dict(),
        )
    outcomes: list[RepairStepOutcome] = []
    stopped = False
    report_after: ReadinessReport | None = None
    for step in plan.steps:
        if stopped:
            outcomes.append(
                RepairStepOutcome(
                    step_id=step.id,
                    status="skipped",
                    message="A previous step failed; repair stopped",
                )
            )
            continue
        try:
            # Older stored reports can contain catalog-wide bar remedies.
            # Apply the same live evidence check before honoring any of them.
            if (step.dataset == "bars" or SESSION_RULE in step.rules) and not _session_matches(
                runtime, scope, step, restored=False
            ):
                raise DataLoadError("The confirmed trading gap changed; refresh the repair plan")
            if step.dataset != "bars" and (
                not step.symbols
                or not set(step.symbols).issubset(scope.symbols)
                or not scope.start <= step.start <= step.end <= (scope.as_of or scope.end)
                or not set(step.indexes).issubset(scope.indexes)
            ):
                raise DataLoadError("Repair step exceeds the original research scope")
            request = step.to_request()
            staged: list[pd.DataFrame] = []
            if step.dataset == "bars":
                request.update(
                    bar_repair_as_of=scope.as_of,
                    bar_repair_fields=list(scope.fields.get("rq.bars", ())),
                    bar_repair_max_rows=scope.max_rows,
                )
            with runtime.stage_bar_writes(staged) if step.dataset == "bars" else nullcontext():
                job = dict(submit(request))
        except Exception as exc:  # noqa: BLE001 - surfaced as a failed step
            outcomes.append(
                RepairStepOutcome(
                    step_id=step.id,
                    status="failed",
                    message=f"Could not submit the repair job: {exc}",
                )
            )
            stopped = True
            continue
        job_id = str(job.get("id") or "")
        try:
            with runtime.stage_bar_writes(staged) if step.dataset == "bars" else nullcontext():
                final = dict(wait(job_id)) if job_id else {"status": "failed"}
        except Exception as exc:  # noqa: BLE001 - never continue an unconfirmed job
            final = {"status": "failed", "error": f"Could not verify job ({type(exc).__name__})"}
        status = str(final.get("status") or "failed")
        if status == "timeout":
            outcomes.append(
                RepairStepOutcome(
                    step_id=step.id,
                    status="timeout",
                    job_id=job_id or None,
                    message=(
                        f"Repair job {job_id} is still running; the data was not verified. "
                        "Wait for it to finish and re-run the readiness report."
                    ),
                )
            )
            stopped = True
            continue
        if status != "succeeded":
            outcomes.append(
                RepairStepOutcome(
                    step_id=step.id,
                    status="failed",
                    job_id=job_id or None,
                    message=f"Repair job ended as {status}: {final.get('error') or ''}".strip(),
                )
            )
            stopped = True
            continue
        try:
            if staged:
                publish_bar_repair(
                    runtime, scope, step, pd.concat(staged, ignore_index=True), provider=False
                )
            report_after = recheck(scope)
            verified = not _unresolved(report_after, step)
            if verified and step.dataset == "bars":
                verified = _session_matches(runtime, scope, step, restored=True)
            if verified and step.dataset == "daily-factors" and "rq.daily_factors" in scope.fields:
                verified = _daily_factors_match(runtime, scope, step)
            failure = "The job succeeded but the required data is still missing or unverified"
        except Exception as exc:  # noqa: BLE001 - failed reads must stop later submissions
            verified = False
            failure = f"Could not verify the stored data ({type(exc).__name__})"
        if not verified:
            outcomes.append(
                RepairStepOutcome(
                    step_id=step.id,
                    status="failed",
                    job_id=job_id or None,
                    message=failure,
                )
            )
            stopped = True
            continue
        outcomes.append(
            RepairStepOutcome(
                step_id=step.id,
                status="succeeded",
                job_id=job_id or None,
                message="Repair verified against the stored data",
                resolved=True,
            )
        )
    failed = any(item.status == "failed" for item in outcomes)
    timed_out = any(item.status == "timeout" for item in outcomes)
    status = "timeout" if timed_out and not failed else "failed" if failed else "succeeded"
    return RepairOutcome(
        status=status,
        stopped=stopped,
        steps=tuple(outcomes),
        status_before=plan.status_before,
        status_after=report_after.status if report_after is not None else None,
        message=(
            "Repair verified; re-run the readiness report"
            if status == "succeeded"
            else "Repair timed out; the submitted job is still running"
            if status == "timeout"
            else "Repair stopped; the remaining gaps need manual attention"
        ),
        report_after=report_after.to_dict() if report_after is not None else None,
        plan=plan.to_dict(),
    )


__all__ = [
    "RepairOutcome",
    "RepairPlan",
    "RepairStep",
    "RepairStepOutcome",
    "execute_repair",
    "plan_repair",
]

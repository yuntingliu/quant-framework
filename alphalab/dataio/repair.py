"""Minimal, verifiable repair plans for readiness gaps.

A readiness report says what is missing. A repair plan turns the repairable
findings into the smallest set of sync requests, executes them, and then
re-reads the actual data instead of trusting the job's success status.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from alphalab.dataio.errors import DataLoadError
from alphalab.dataio.readiness import ReadinessReport, ResearchScope, evaluate
from alphalab.dataio.runtime import RuntimeStore

_TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}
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

    def to_request(self) -> dict[str, Any]:
        request: dict[str, Any] = {
            "datasets": [self.dataset],
            "symbols": list(self.symbols),
            "start": self.start,
            "end": self.end,
            "force": True,
        }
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

    @property
    def digest(self) -> str:
        payload = {
            "report_id": self.report_id,
            "scope": dict(self.scope),
            "steps": [step.to_dict() for step in self.steps],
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
            "steps": [step.to_dict() for step in self.steps],
            "skipped": [dict(item) for item in self.skipped],
            "warnings": list(self.warnings),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> RepairPlan:
        return cls(
            report_id=str(value.get("report_id") or ""),
            scope=dict(value.get("scope") or {}),
            status_before=str(value.get("status_before") or "blocked"),
            steps=tuple(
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
                )
                for item in value.get("steps") or ()
            ),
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
    for finding in payload.get("findings") or ():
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
            symbols = set(scope.symbols)
        start = max(str(remedy.get("start") or scope.start), scope.start)
        end = min(str(remedy.get("end") or scope.end), scope.end)
        if start > end:
            skipped.append(
                {"rule": finding.get("rule"), "reason": "gap lies outside the scope dates"}
            )
            continue
        fields = tuple(
            sorted({str(name) for name in remedy.get("fields") or () if str(name).strip()})
        )
        key = (dataset, start, end)
        entry = grouped.setdefault(
            key,
            {
                "dataset": dataset,
                "start": start,
                "end": end,
                "symbols": set(),
                "fields": set(),
                "rules": set(),
                "levels": set(),
                "reasons": [],
            },
        )
        entry["symbols"].update(symbols)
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
        levels = tuple(sorted(entry["levels"]))
        step_id = hashlib.sha256(
            json.dumps(
                [dataset, start, end, list(symbols), list(fields), list(levels)],
                ensure_ascii=True,
            ).encode("utf-8")
        ).hexdigest()[:12]
        steps.append(
            RepairStep(
                id=step_id,
                rules=tuple(sorted(entry["rules"])),
                dataset=dataset,
                symbols=symbols,
                start=start,
                end=end,
                fields=fields,
                reason="; ".join(dict.fromkeys(entry["reasons"])),
                levels=levels,
            )
        )
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    return RepairPlan(
        report_id=str(payload.get("report_id") or ""),
        scope=scope.to_dict(),
        status_before=str(payload.get("status") or "blocked"),
        steps=tuple(steps),
        skipped=tuple(skipped),
        warnings=tuple(dict.fromkeys(warnings)),
        created_at=stamp,
    )


def _default_submit(store: RuntimeStore) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    """Submit through one lazily built manager, refusing to disturb active work.

    ``SyncJobManager`` requeues every ``queued``/``running`` job it finds when it
    is constructed, so building one while a job is in flight would execute that
    job a second time. Refuse instead, and let the caller retry after it ends.
    """

    from alphalab.dataio.sync import SyncJobManager, SyncRequest

    manager: SyncJobManager | None = None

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
        if manager is None:
            manager = SyncJobManager(store.root)
        return manager.submit(SyncRequest(**dict(request)))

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


def _unresolved(report: ReadinessReport, step: RepairStep) -> bool:
    """True when a finding this step was meant to fix is still present."""

    rules = set(step.rules)
    levels = set(step.levels)
    allowed = _DATASETS_BY_SYNC.get(step.dataset, frozenset())
    step_symbols = set(step.symbols)
    for finding in report.findings:
        if finding.rule not in rules or finding.level not in levels:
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
            job = dict(submit(step.to_request()))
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
        final = dict(wait(job_id)) if job_id else {"status": "failed"}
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
        report_after = recheck(scope)
        if _unresolved(report_after, step):
            outcomes.append(
                RepairStepOutcome(
                    step_id=step.id,
                    status="failed",
                    job_id=job_id or None,
                    message="The job succeeded but the required data is still missing",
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

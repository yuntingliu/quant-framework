"""Minimal repair plans: scope clamping, verification, and stop conditions."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from alphalab.dataio.readiness import Finding, ReadinessReport
from alphalab.dataio.repair import execute_repair, plan_repair
from alphalab.dataio.runtime import RuntimeStore

SCOPE = {
    "project_id": "repair-tests",
    "symbols": ["000001.SZ", "600000.SH"],
    "start": "2023-01-01",
    "end": "2024-04-21",
    "as_of": "2024-04-21",
    "fields": {},
    "indexes": [],
    "max_rows": 2_000_000,
}


def _report(findings: list[Finding], status: str = "blocked") -> ReadinessReport:
    return ReadinessReport(
        scope=SCOPE,
        status=status,
        complete=False,
        findings=tuple(findings),
        evaluated_rules=("coverage.fields",),
        unevaluated_rules=(),
        data_version={},
        checked_at="2026-01-01T00:00:00+00:00",
        report_id="report-1",
    )


def _field_finding(symbols: list[str], fields: list[str]) -> Finding:
    return Finding(
        rule="coverage.fields",
        level="blocked",
        message="field missing",
        evidence={"dataset": "rq.daily_factors"},
        remedy={
            "dataset": "daily-factors",
            "datasets": ["daily-factors"],
            "symbols": symbols,
            "start": "2023-01-01",
            "end": "2024-04-21",
            "fields": fields,
        },
    )


def _warning_finding() -> Finding:
    return Finding(
        rule="coverage.fields",
        level="warning",
        message="bar volume covers 96% of scoped keys",
        evidence={"dataset": "rq.bars"},
        remedy={
            "dataset": "bars",
            "symbols": ["000001.SZ"],
            "start": "2023-01-01",
            "end": "2024-04-21",
        },
    )


def test_plan_groups_findings_and_skips_manual_ones() -> None:
    report = _report(
        [
            _field_finding(["000001.SZ", "600000.SH"], ["roe"]),
            Finding(
                rule="universe.future_constituent",
                level="blocked",
                message="only future snapshots",
                evidence={"index": "000300.SH"},
            ),
        ]
    )
    plan = plan_repair(report)

    assert len(plan.steps) == 1
    step = plan.steps[0]
    assert step.dataset == "daily-factors"
    assert step.symbols == ("000001.SZ", "600000.SH")
    assert step.fields == ("roe",)
    assert step.start == "2023-01-01" and step.end == "2024-04-21"
    assert plan.skipped and plan.skipped[0]["rule"] == "universe.future_constituent"
    assert plan.status_before == "blocked"


def test_plan_drops_out_of_scope_symbols_and_clamps_dates() -> None:
    report = _report(
        [
            Finding(
                rule="coverage.fields",
                level="blocked",
                message="field missing",
                evidence={},
                remedy={
                    "dataset": "daily-factors",
                    "symbols": ["000001.SZ", "999999.SZ"],
                    "start": "2020-01-01",
                    "end": "2025-12-31",
                    "fields": ["roe"],
                },
            )
        ]
    )
    plan = plan_repair(report)

    assert plan.steps[0].symbols == ("000001.SZ",)
    assert plan.steps[0].start == "2023-01-01"
    assert plan.steps[0].end == "2024-04-21"
    assert plan.warnings


def test_plan_is_empty_for_not_evaluated_only_reports() -> None:
    report = _report(
        [
            Finding(
                rule="prices.adjustment",
                level="not_evaluated",
                message="no corporate-action data",
                evidence={},
            )
        ],
        status="partial",
    )
    plan = plan_repair(report)

    assert plan.steps == ()
    assert plan.skipped


@dataclass
class _Recorder:
    requests: list[dict]
    statuses: list[str]

    def submit(self, request: dict) -> dict:
        self.requests.append(dict(request))
        return {"id": f"job-{len(self.requests)}"}

    def wait(self, job_id: str) -> dict:
        status = self.statuses.pop(0) if self.statuses else "succeeded"
        return {"id": job_id, "status": status}


def test_repair_verifies_stored_data_and_requests_only_the_gap() -> None:
    report = _report([_field_finding(["000001.SZ"], ["roe"])])
    plan = plan_repair(report)
    recorder = _Recorder(requests=[], statuses=["succeeded"])
    healed = _report([], status="ready")

    outcome = execute_repair(
        plan, store=object(), submit=recorder.submit, wait=recorder.wait, recheck=lambda scope: healed
    )

    assert outcome.status == "succeeded"
    assert outcome.stopped is False
    assert outcome.steps[0].resolved is True
    assert recorder.requests[0]["datasets"] == ["daily-factors"]
    assert recorder.requests[0]["symbols"] == ["000001.SZ"]
    assert recorder.requests[0]["daily_factors"] == ["roe"]
    assert recorder.requests[0]["force"] is True


def test_successful_job_with_missing_data_is_a_failure() -> None:
    report = _report([_field_finding(["000001.SZ"], ["roe"])])
    plan = plan_repair(report)
    recorder = _Recorder(requests=[], statuses=["succeeded"])

    outcome = execute_repair(
        plan,
        store=object(),
        submit=recorder.submit,
        wait=recorder.wait,
        recheck=lambda scope: report,
    )

    assert outcome.status == "failed"
    assert outcome.steps[0].status == "failed"
    assert "still missing" in outcome.steps[0].message


def test_failed_job_stops_the_remaining_steps() -> None:
    second = Finding(
        rule="coverage.fields",
        level="blocked",
        message="canonical missing",
        evidence={},
        remedy={
            "dataset": "fundamentals",
            "symbols": ["600000.SH"],
            "start": "2023-01-01",
            "end": "2024-04-21",
            "fields": ["roe"],
        },
    )
    report = _report([_field_finding(["000001.SZ"], ["roe"]), second])
    plan = plan_repair(report)
    assert len(plan.steps) == 2
    recorder = _Recorder(requests=[], statuses=["failed"])

    outcome = execute_repair(
        plan, store=object(), submit=recorder.submit, wait=recorder.wait, recheck=lambda scope: report
    )

    assert outcome.status == "failed"
    assert outcome.stopped is True
    assert len(recorder.requests) == 1
    assert outcome.steps[1].status == "skipped"


def test_no_repairable_findings_short_circuits() -> None:
    plan = plan_repair(_report([], status="ready"))

    outcome = execute_repair(plan, store=object(), submit=lambda request: {}, wait=lambda job: {})

    assert outcome.status == "nothing_to_repair"
    assert outcome.steps == ()


def test_a_step_is_verified_against_its_own_dataset() -> None:
    daily = _field_finding(["000001.SZ"], ["roe"])
    canonical = Finding(
        rule="coverage.fields",
        level="blocked",
        message="canonical missing",
        evidence={"dataset": "canonical.fundamentals", "symbols": ["600000.SH"]},
        remedy={"dataset": "fundamentals", "symbols": ["600000.SH"], "fields": ["roe"]},
    )
    plan = plan_repair(_report([daily, canonical]))
    assert len(plan.steps) == 2
    recorder = _Recorder(requests=[], statuses=["succeeded", "succeeded"])

    outcome = execute_repair(
        plan,
        store=object(),
        submit=recorder.submit,
        wait=recorder.wait,
        recheck=lambda scope: _report([canonical]),
    )

    assert outcome.steps[0].status == "succeeded"
    assert outcome.steps[0].resolved is True


def test_warnings_are_not_repaired_by_default() -> None:
    report = _report([_warning_finding(), _field_finding(["600000.SH"], ["roe"])])

    plan = plan_repair(report)

    assert [step.dataset for step in plan.steps] == ["daily-factors"]
    assert any(
        item["rule"] == "coverage.fields" and "include_warnings" in item["reason"]
        for item in plan.skipped
    )


def test_include_warnings_plans_them_after_blocked_steps() -> None:
    report = _report([_warning_finding(), _field_finding(["600000.SH"], ["roe"])])

    plan = plan_repair(report, include_warnings=True)

    assert [step.dataset for step in plan.steps] == ["daily-factors", "bars"]
    assert plan.steps[0].levels == ("blocked",)
    assert plan.steps[1].levels == ("warning",)


def test_persistent_warning_does_not_stop_a_blocked_step() -> None:
    warning = _warning_finding()
    report = _report([warning, _field_finding(["600000.SH"], ["roe"])])
    plan = plan_repair(report)
    recorder = _Recorder(requests=[], statuses=["succeeded"])

    outcome = execute_repair(
        plan,
        store=object(),
        submit=recorder.submit,
        wait=recorder.wait,
        recheck=lambda scope: _report([warning], status="warning"),
    )

    assert outcome.status == "succeeded"
    assert outcome.steps[0].resolved is True
    assert len(recorder.requests) == 1


def test_repair_refuses_to_requeue_an_active_sync_job(tmp_path) -> None:
    store = RuntimeStore(tmp_path)
    job_id = store.operations.create_job({"source": "rq", "datasets": ["bars"]})
    store.operations.update_job(job_id, status="running", message="API manager is syncing")
    plan = plan_repair(_report([_field_finding(["000001.SZ"], ["roe"])]))

    outcome = execute_repair(
        plan,
        store=store,
        wait=lambda job: {"status": "succeeded"},
    )

    assert outcome.status == "failed"
    assert "already active" in outcome.steps[0].message
    job = store.operations.get_job(job_id)
    assert job is not None
    assert job["status"] == "running"
    assert job["message"] == "API manager is syncing"


def test_timeout_reports_the_job_as_still_running() -> None:
    plan = plan_repair(_report([_field_finding(["000001.SZ"], ["roe"])]))

    outcome = execute_repair(
        plan,
        store=object(),
        submit=lambda request: {"id": "job-1"},
        wait=lambda job_id: {"id": job_id, "status": "timeout"},
        recheck=lambda scope: _report([], status="ready"),
    )

    assert outcome.status == "timeout"
    assert outcome.steps[0].status == "timeout"
    assert "still running" in outcome.steps[0].message
    assert outcome.steps[0].job_id == "job-1"


def test_interrupted_repairs_are_marked(tmp_path) -> None:
    store = RuntimeStore(tmp_path)
    repair_id = store.operations.create_repair("report-1", {"steps": []}, status="running")

    assert store.operations.mark_interrupted_repairs() == 1

    record = store.operations.get_repair(repair_id)
    assert record is not None
    assert record["status"] == "interrupted"
    assert record["finished_at"]


def test_plan_rejects_symbols_outside_scope() -> None:
    report = _report(
        [
            Finding(
                rule="coverage.fields",
                level="blocked",
                message="gap",
                evidence={},
                remedy={"dataset": "daily-factors", "symbols": ["999999.SZ"]},
            )
        ]
    )
    plan = plan_repair(report)
    assert plan.steps[0].symbols == ("000001.SZ", "600000.SH")
    assert plan.warnings


def test_plan_digest_is_stable() -> None:
    report = _report([_field_finding(["000001.SZ"], ["roe"])])
    first = plan_repair(report)
    second = plan_repair(report)
    assert first.digest == second.digest


@pytest.mark.parametrize("dataset", ["daily-factors", "fundamentals", "bars"])
def test_request_shape_per_dataset(dataset: str) -> None:
    report = _report(
        [
            Finding(
                rule="coverage.fields",
                level="blocked",
                message="gap",
                evidence={},
                remedy={"dataset": dataset, "symbols": ["000001.SZ"], "fields": ["roe"]},
            )
        ]
    )
    request = plan_repair(report).steps[0].to_request()
    assert request["datasets"] == [dataset]
    if dataset == "daily-factors":
        assert request["daily_factors"] == ["roe"]

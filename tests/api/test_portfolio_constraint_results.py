"""Portfolio-constraint evidence through jobs, stored Runs, and the results API (#19, C4/C5)."""

from __future__ import annotations

import re
import time

from alphalab.sdk.v1.constraints import PortfolioConstraintSet
from alphalab.strategy.sdk_runtime import SdkRuntimeError
from apps.api.services import result_service, strategy_service
from apps.api.services.backtest_job_service import BacktestJobManager

FINGERPRINT = re.compile(r"[a-f0-9]{64}")


def _wait(manager: BacktestJobManager, job_id: str) -> dict:
    deadline = time.monotonic() + 5
    job = manager.get(job_id)
    while job is not None and job["status"] in {"queued", "running"} and time.monotonic() < deadline:
        time.sleep(0.01)
        job = manager.get(job_id)
    assert job is not None
    return job


def test_failed_job_keeps_the_structured_constraint_violation(tmp_path) -> None:
    details = {
        "code": "PORTFOLIO_CONSTRAINT_VIOLATION",
        "stage": "target",
        "as_of": "2024-04-30",
        "message": "portfolio constraints failed: project/house_tech_cap/62: fail",
        "checks": {
            "checks": [
                {
                    "layer": "project",
                    "constraint_id": "house_tech_cap",
                    "subject": "62",
                    "stage": "target",
                    "status": "fail",
                    "actual": 0.5,
                    "upper": 0.3,
                    "slack": -0.2,
                }
            ],
            "truncated": False,
            "omitted_passing_checks": 0,
            "omitted_by_constraint": [],
        },
    }

    def run(*_args, **_kwargs):
        raise SdkRuntimeError(details["message"], phase="output", details=details)

    manager = BacktestJobManager(tmp_path / "jobs.db", runner=run)
    try:
        submitted = manager.submit(
            {
                "project_id": "constrained",
                "start_date": "2024-04-01",
                "end_date": "2024-08-30",
                "profile": "runtime",
                "revision": 1,
            }
        )
        job = _wait(manager, submitted["id"])
    finally:
        manager.shutdown()

    assert job["status"] == "failed"
    assert job["error_code"] == "PORTFOLIO_CONSTRAINT_VIOLATION"
    assert job["error_details"]["stage"] == "target"
    failing = job["error_details"]["checks"]["checks"][0]
    assert (failing["constraint_id"], failing["subject"], failing["actual"]) == (
        "house_tech_cap",
        "62",
        0.5,
    )


def test_project_backtest_exposes_constraint_evidence_through_the_api(
    monkeypatch, constraint_backtest_kit
) -> None:
    kit = constraint_backtest_kit
    rule = kit.project_rule(0.60)
    monkeypatch.setattr(strategy_service, "_engine", lambda _profile: kit.engine())
    repository = strategy_service.repository()
    try:
        repository.create_project(
            "api-constrained",
            name="API constrained",
            source=kit.strategy(),
            settings={"portfolio_constraints": rule},
        )
    finally:
        repository.close()

    result = strategy_service.run_project_backtest(
        "api-constrained", "2024-04-01", "2024-08-30", "runtime"
    )

    summary = result_service.get_backtest_summary(result["id"])
    assert summary is not None
    constraints = summary["portfolio_constraints"]
    assert constraints["target"]["decisions"] >= 4
    assert constraints["target"]["checks"]["fail"] == 0
    assert constraints["project_constraint_set_sha256"] == (
        PortfolioConstraintSet.from_dict(rule).constraint_set_sha256
    )
    assert all(FINGERPRINT.fullmatch(value) for value in constraints["strategy_constraint_set_sha256"])
    assert summary["portfolio_constraint_rejection_count"] == 0

    page = result_service.get_backtest_event_page(
        result["id"], kind="constraints", offset=0, limit=100
    )
    assert page is not None
    rows = page["rows"]
    targets = [row for row in rows if (row.get("portfolio_constraints") or {}).get("stage") == "target"]
    planned = [row for row in rows if row.get("kind") == "planned_constraint_check"]
    assert targets and planned
    assert not any(row.get("kind") == "constraint_data_snapshot" for row in rows)
    assert constraints["data_versions"] >= 1 and constraints["data_version_mismatches"] == []
    for row in targets:
        evidence = row["portfolio_constraints"]
        # Fingerprints stay readable, so a stored Run can be re-checked against
        # data rebuilt from the same store.
        assert FINGERPRINT.fullmatch(evidence["data_version"])
        assert FINGERPRINT.fullmatch(evidence["constraint_set_sha256"]["project"])
        rebuilt = kit.rebuilt_constraint_data(evidence["as_of"])
        assert rebuilt.data_version == evidence["data_version"]
    assert all(not row["plan_blocked"] for row in planned)


def test_newest_constraint_page_mixes_target_and_planned_checks(monkeypatch) -> None:
    import pandas as pd

    # 120 decisions, each executed at the next session's open.
    days = [day.date().isoformat() for day in pd.bdate_range("2024-01-01", periods=121)]
    events = [
        {"date": day, "event": "session_close", "portfolio_constraints": {"stage": "target", "as_of": day}}
        for day in days[:-1]
    ]
    executions = [
        {
            "decision_date": decision,
            "entry_date": entry,
            "activation": "next_session_open",
            "portfolio_constraints": {"stage": "planned", "as_of": entry},
        }
        for decision, entry in zip(days[:-1], days[1:])
    ]
    record = {"id": "long_run", "events": events, "executions": executions}
    monkeypatch.setattr(result_service, "get_backtest", lambda _id: record)

    newest = result_service.get_backtest_event_page(
        "long_run", kind="constraints", offset=0, limit=100, order="desc"
    )
    rows = newest["rows"]
    assert newest["total"] == 240 and newest["order"] == "desc"
    assert rows[0]["kind"] == "planned_constraint_check" and rows[0]["date"] == days[-1]
    assert [row["date"] for row in rows[:12]] == sorted(
        (row["date"] for row in rows[:12]), reverse=True
    )
    stages = [(row.get("kind"), (row.get("portfolio_constraints") or {}).get("stage")) for row in rows[:12]]
    assert ("planned_constraint_check", "planned") in stages
    assert (None, "target") in stages

    # In time order the stages interleave: each open execution precedes that
    # day's close decision.
    oldest = result_service.get_backtest_event_page(
        "long_run", kind="constraints", offset=0, limit=100
    )
    first_planned = next(
        index for index, row in enumerate(oldest["rows"]) if row.get("kind") == "planned_constraint_check"
    )
    assert first_planned == 1
    assert [row["date"] for row in oldest["rows"][1:3]] == [days[1], days[1]]
    assert oldest["rows"][2]["portfolio_constraints"]["stage"] == "target"

"""Bounded serialization of one decision's constraint checks (contract 14.3)."""

from __future__ import annotations

import json

import pytest

from alphalab.sdk.v1.constraints import (
    MAX_CHECK_RECORD_BYTES,
    PASSING_CHECKS_KEPT,
    ConstraintCheck,
    constraint_check_record,
)


def _check(
    subject: str,
    actual: float,
    *,
    constraint_id: str = "name_risk",
    stage: str = "target",
    layer: str = "project",
    upper: float = 0.05,
) -> ConstraintCheck:
    return ConstraintCheck.from_bounds(
        actual=actual,
        lower=None,
        upper=upper,
        tolerance=1e-6,
        layer=layer,
        constraint_id=constraint_id,
        kind="risk_budget",
        stage=stage,
        subject=subject,
        constraint_set_sha256="0" * 64,
        data_version="1" * 64,
    )


def _size(record: dict) -> int:
    return len(json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True).encode())


def _per_security_checks(count: int, *, constraint_id: str = "name_risk") -> list[ConstraintCheck]:
    # Passing per-security checks with actual 0.0000 ... 0.0399; the largest are closest to 0.05.
    return [
        _check(f"S{index:04d}", 0.0001 * (index % 400), constraint_id=constraint_id)
        for index in range(count)
    ]


def test_small_records_keep_every_check() -> None:
    checks = [_check("AAA", 0.03), _check("BBB", 0.07)]

    record = constraint_check_record(checks)

    assert record == {
        "checks": [check.to_dict() for check in checks],
        "truncated": False,
        "omitted_passing_checks": 0,
        "omitted_by_constraint": [],
    }


def test_large_records_keep_failures_and_the_closest_passing_checks() -> None:
    passing = _per_security_checks(400) + _per_security_checks(400, constraint_id="other_risk")
    failing = _check("FAIL1", 0.09)
    improved = ConstraintCheck(
        layer="project",
        constraint_id="name_risk",
        kind="risk_budget",
        stage="planned",
        subject="IMPR1",
        actual=0.06,
        reference=0.08,
        lower=None,
        upper=0.05,
        tolerance=1e-6,
        slack=-0.01,
        status="improved",
        constraint_set_sha256="0" * 64,
    )
    undefined = ConstraintCheck(
        layer="strategy",
        constraint_id="name_risk",
        kind="risk_budget",
        stage="target",
        subject="UNDEF",
        actual=None,
        lower=None,
        upper=0.05,
        tolerance=1e-6,
        slack=None,
        status="not_evaluated",
        reason_code="RISK_UNDEFINED",
        constraint_set_sha256="0" * 64,
    )
    checks = [*passing[:200], failing, *passing[200:], improved, undefined]
    assert _size({"checks": [check.to_dict() for check in checks]}) > MAX_CHECK_RECORD_BYTES

    record = constraint_check_record(checks)

    assert record["truncated"] is True
    assert _size(record) <= MAX_CHECK_RECORD_BYTES
    kept = record["checks"]
    assert {item["subject"] for item in kept if item["status"] != "pass"} == {
        "FAIL1",
        "IMPR1",
        "UNDEF",
    }
    for constraint_id in ("name_risk", "other_risk"):
        kept_passing = [
            item
            for item in kept
            if item["status"] == "pass" and item["constraint_id"] == constraint_id
        ]
        assert len(kept_passing) == PASSING_CHECKS_KEPT
        # The five largest actual values have the smallest slack under the 0.05 cap.
        assert sorted(item["actual"] for item in kept_passing) == pytest.approx(
            [0.0395, 0.0396, 0.0397, 0.0398, 0.0399]
        )
    assert record["omitted_passing_checks"] == 2 * (400 - PASSING_CHECKS_KEPT)
    assert record["omitted_by_constraint"] == [
        {"layer": "project", "constraint_id": "name_risk", "stage": "target", "omitted": 395},
        {"layer": "project", "constraint_id": "other_risk", "stage": "target", "omitted": 395},
    ]
    # Kept checks keep their input order.
    positions = {check.subject + check.constraint_id: index for index, check in enumerate(checks)}
    order = [positions[item["subject"] + item["constraint_id"]] for item in kept]
    assert order == sorted(order)


def test_each_layer_and_stage_keeps_its_own_closest_checks() -> None:
    target = _per_security_checks(300)
    planned = [
        _check(check.subject, check.actual, stage="planned") for check in _per_security_checks(300)
    ]

    record = constraint_check_record(target + planned)

    stages = [item["stage"] for item in record["checks"]]
    assert stages.count("target") == PASSING_CHECKS_KEPT
    assert stages.count("planned") == PASSING_CHECKS_KEPT
    assert [entry["stage"] for entry in record["omitted_by_constraint"]] == ["planned", "target"]


def test_equal_slack_is_broken_by_subject() -> None:
    checks = [_check(f"S{index:04d}", 0.04) for index in reversed(range(400))]

    record = constraint_check_record(checks)

    assert sorted(item["subject"] for item in record["checks"]) == [
        "S0000",
        "S0001",
        "S0002",
        "S0003",
        "S0004",
    ]


def test_failures_that_cannot_fit_raise_instead_of_being_dropped() -> None:
    failures = [_check(f"F{index:03d}", 0.09) for index in range(10)]

    with pytest.raises(ValueError, match="must be kept"):
        constraint_check_record(failures, max_bytes=1_000)


def test_custom_bound_and_input_validation() -> None:
    checks = _per_security_checks(20)

    record = constraint_check_record(checks, max_bytes=4_000)

    assert record["truncated"] is True
    assert _size(record) <= 4_000
    with pytest.raises(ValueError):
        constraint_check_record(checks, max_bytes=0)
    with pytest.raises(ValueError):
        constraint_check_record(checks, max_bytes=True)
    with pytest.raises(TypeError):
        constraint_check_record([{"subject": "AAA"}])


def test_records_are_plain_json() -> None:
    record = constraint_check_record(_per_security_checks(400))

    assert json.loads(json.dumps(record)) == record

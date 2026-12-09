"""CLI exit codes and explicit sharing of redistributable outputs."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from scripts.evaluate_agent_benchmark import main

_ROOT = Path(__file__).resolve().parents[2]
_SUITE = _ROOT / "tests" / "fixtures" / "agent_benchmark"
_EVALUATION = _ROOT / "benchmark" / "evaluation"
_BASELINE = _EVALUATION / "demo_regression_baseline.json"


@pytest.mark.parametrize("field", ["suite_version", "evaluator_version"])
def test_regress_cli_requires_rebaseline_for_changed_contract(tmp_path, field):
    candidate = json.loads(_BASELINE.read_text(encoding="utf-8"))
    candidate["versions"][field] = "new-contract"
    candidate_path = tmp_path / "candidate.json"
    candidate_path.write_text(json.dumps(candidate), encoding="utf-8")
    output = tmp_path / "diff.json"
    assert main([
        "regress", "--baseline", str(_BASELINE), "--candidate", str(candidate_path), "--out", str(output),
    ]) == 1
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["requires_rebaseline"] and not result["has_regression"]
    assert result["contract_changes"] == [f"{field}_changed"]


def test_regress_cli_returns_input_error_for_null_case_sections(tmp_path, capsys):
    candidate = json.loads(_BASELINE.read_text(encoding="utf-8"))
    candidate["cases"][0]["blocking_checks"] = None
    candidate_path = tmp_path / "candidate.json"
    candidate_path.write_text(json.dumps(candidate), encoding="utf-8")
    output = tmp_path / "diff.json"
    assert main([
        "regress", "--baseline", str(_BASELINE), "--candidate", str(candidate_path), "--out", str(output),
    ]) == 2
    assert "blocking_checks" in capsys.readouterr().err
    assert not output.exists()


def test_regress_cli_rejects_empty_snapshots(tmp_path, capsys):
    empty = json.loads(_BASELINE.read_text(encoding="utf-8"))
    empty["cases"] = []
    path = tmp_path / "empty.json"
    path.write_text(json.dumps(empty), encoding="utf-8")
    output = tmp_path / "diff.json"
    assert main([
        "regress", "--baseline", str(path), "--candidate", str(path), "--out", str(output),
    ]) == 2
    assert "non-empty array" in capsys.readouterr().err
    assert not output.exists()


def test_freeze_rejects_sharing_holdout_protocol(tmp_path, capsys):
    plan = json.loads((_EVALUATION / "demo_plan.json").read_text(encoding="utf-8"))
    plan.update(split="holdout", task_ids=["audit-underspecified-request"])
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    output = tmp_path / "lock.json"
    args = ["--suite-root", str(_SUITE), "freeze", "--plan", str(plan_path), "--out", str(output)]
    assert main([*args, "--share-output"]) == 2
    assert "redistributable development" in capsys.readouterr().err
    assert not output.exists()
    assert main(args) == 0
    assert output.is_file()


def test_shared_output_preserves_content_on_all_platforms(tmp_path):
    args = [
        "--suite-root", str(_SUITE), "freeze", "--plan", str(_EVALUATION / "demo_plan.json"),
    ]
    private, shared = tmp_path / "private.json", tmp_path / "shared.json"
    assert main([*args, "--out", str(private)]) == 0
    assert main([*args, "--out", str(shared), "--share-output"]) == 0
    assert private.read_bytes() == shared.read_bytes()


@pytest.mark.skipif(os.name != "posix", reason="POSIX output mode and umask semantics")
def test_opt_in_output_permissions_follow_umask(tmp_path):
    lock = tmp_path / "lock.json"
    report = tmp_path / "report.json"
    snapshot = tmp_path / "snapshot.json"
    diff = tmp_path / "diff.json"
    suite = ["--suite-root", str(_SUITE)]
    freeze = [*suite, "freeze", "--plan", str(_EVALUATION / "demo_plan.json"), "--out", str(lock)]
    evaluate = [
        *suite, "evaluate", "--lock", str(lock), "--records", str(_EVALUATION / "demo_records.json"),
        "--observations", str(_EVALUATION / "demo_observations.json"), "--out", str(report),
        "--regression-out", str(snapshot), "--system-version", "issue9-demo",
    ]
    previous_umask = os.umask(0o027)
    try:
        assert main(freeze) == 0
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
        assert main([*freeze, "--share-output"]) == 0
        assert stat.S_IMODE(lock.stat().st_mode) == 0o640
        assert main([*evaluate, "--share-output"]) == 0
        assert stat.S_IMODE(report.stat().st_mode) == 0o640
        assert stat.S_IMODE(snapshot.stat().st_mode) == 0o640
        assert main([
            "regress", "--baseline", str(snapshot), "--candidate", str(snapshot),
            "--out", str(diff), "--share-output",
        ]) == 0
        assert stat.S_IMODE(diff.stat().st_mode) == 0o640
        assert main(evaluate) == 0
        assert stat.S_IMODE(report.stat().st_mode) == 0o600
        assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
    finally:
        os.umask(previous_umask)

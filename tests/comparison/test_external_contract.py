from __future__ import annotations

import json
from pathlib import Path

import pytest

from apps.api.services.comparison.evaluation_protocol import read_json
from apps.api.services.comparison.external_contract import (
    contract_plan,
    validate_trial_record_shape,
)
from scripts.check_external_benchmark_compat import main

_ROOT = Path(__file__).resolve().parents[2]
_DEMO = _ROOT / "benchmark" / "evaluation"
_SUITE = _ROOT / "tests" / "fixtures" / "agent_benchmark"


def test_issue8_record_shape_is_accepted_and_missing_fields_are_rejected():
    record = read_json(_DEMO / "demo_records.json")[0]
    summary = validate_trial_record_shape(record)
    assert summary["trial_id"] == record["trial_id"]
    assert summary["status"] == "completed"
    for field in ("trial_id", "conditions", "execution", "is_complete"):
        broken = {key: value for key, value in record.items() if key != field}
        with pytest.raises(ValueError, match="missing fields"):
            validate_trial_record_shape(broken)
    unknown = {**record, "unexpected": True}
    with pytest.raises(ValueError, match="unknown fields"):
        validate_trial_record_shape(unknown)


def test_external_contract_plan_uses_every_dev_task_once():
    manifest = read_json(_SUITE / "benchmark" / "manifest.json")
    plan = contract_plan(manifest)
    dev = [
        entry["task_id"] for entry in manifest["tasks"] if entry["split"] == "dev"
    ]
    assert plan["task_ids"] == dev
    assert len(plan["task_ids"]) == len(set(plan["task_ids"]))
    assert plan["repetitions"] == 1
    assert plan["source_class"] == "synthetic"


def test_compat_cli_checks_a_suite_and_neutral_records(tmp_path, capsys):
    output = tmp_path / "contract.json"
    assert main([
        "--suite-root", str(_SUITE),
        "--records", str(_DEMO / "demo_records.json"),
        "--out", str(output),
    ]) == 0
    assert "External contract compatible" in capsys.readouterr().out
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["suite"]["task_set"] == "issue9-offline-fixtures"
    assert report["suite"]["dev_tasks"] == 7
    assert report["records"]["count"] == 8
    assert "factor_implementation" in report["suite"]["categories"]
    assert "risk_execution" in report["suite"]["categories"]


def test_compat_cli_reports_a_missing_suite(tmp_path, capsys):
    assert main(["--suite-root", str(tmp_path)]) == 2
    assert "manifest.json" in capsys.readouterr().err

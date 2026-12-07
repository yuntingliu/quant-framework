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
_ISSUE8_EXPORT = _ROOT / "tests" / "fixtures" / "issue8_contract" / "trial_record_5683d27.json"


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
    assert "Suite identity and runtime metadata check passed" in capsys.readouterr().out
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["suite"]["task_set"] == "issue9-offline-fixtures"
    assert report["suite"]["dev_tasks"] == 7
    assert report["records"]["count"] == 8
    assert report["records"]["check_mode"] == "suite_identity"
    assert report["records"]["status"] == "checked"
    assert "factor_implementation" in report["suite"]["categories"]
    assert "risk_execution" in report["suite"]["categories"]


def test_compat_cli_reports_a_missing_suite(tmp_path, capsys):
    assert main(["--suite-root", str(tmp_path)]) == 2
    assert "manifest.json" in capsys.readouterr().err


def test_pinned_issue8_serializer_export_is_shape_only(capsys):
    # This is TrialRecord.to_dict() from Issue #8 PR #39, commit 5683d27,
    # with fixed synthetic identifiers and defaults; no adapter was run.
    record = read_json(_ISSUE8_EXPORT)
    assert validate_trial_record_shape(record)["status"] == "pending"
    args = ["--suite-root", str(_SUITE), "--records", str(_ISSUE8_EXPORT)]
    assert main(args) == 2
    assert "outside the frozen development suite" in capsys.readouterr().err
    assert main([*args, "--shape-only"]) == 0
    assert "scoring compatibility was not checked" in capsys.readouterr().out


@pytest.mark.parametrize(("field", "value", "error"), [
    ("task_id", "not-in-suite", "outside the frozen development suite"),
    ("task_category", "not-a-category", "task category differs"),
    ("config", "X", "base configuration"),
    ("execution.status", "banana", "unknown execution.status"),
    ("reproducibility.repetition_index", -1, "repetition_index"),
    ("reproducibility.repetition_count", 0, "repetition_count"),
    ("reproducibility.task_version", "wrong-version", "task version differs"),
])
def test_compat_cli_rejects_bogus_metadata_unless_explicitly_shape_only(
    tmp_path, capsys, field, value, error,
):
    record = read_json(_DEMO / "demo_records.json")[0]
    if "." in field:
        section, key = field.split(".")
        record[section][key] = value
    else:
        record[field] = value
    path = tmp_path / "records.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    args = ["--suite-root", str(_SUITE), "--records", str(path)]
    assert main(args) == 2
    assert error in capsys.readouterr().err
    output = tmp_path / "contract.json"
    assert main([*args, "--shape-only", "--out", str(output)]) == 0
    assert "scoring compatibility was not checked" in capsys.readouterr().out
    assert read_json(output)["records"]["check_mode"] == "shape_only"


def test_compat_cli_rejects_duplicate_records(tmp_path, capsys):
    record = read_json(_DEMO / "demo_records.json")[0]
    path = tmp_path / "records.json"
    path.write_text(json.dumps([record, record]), encoding="utf-8")
    assert main(["--suite-root", str(_SUITE), "--records", str(path)]) == 2
    assert "Duplicate neutral trial record" in capsys.readouterr().err


def test_compat_cli_with_no_record_files_reports_unchecked(tmp_path, capsys):
    output = tmp_path / "contract.json"
    assert main(["--suite-root", str(_SUITE), "--out", str(output)]) == 0
    assert "record compatibility was not checked" in capsys.readouterr().out
    assert read_json(output)["records"]["status"] == "not_checked"

from __future__ import annotations

import hashlib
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
_ISSUE8_LATEST_EXPORT = _ROOT / "tests" / "fixtures" / "issue8_contract" / "trial_record_7d7d67a.json"
_ISSUE8_ALIGNED_EXPORT = _ROOT / "tests" / "fixtures" / "issue8_contract" / "trial_record_aligned.json"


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


def test_current_pinned_issue8_serializer_export_includes_execution_mode(capsys):
    # Constructed by calling the actual TrialRecord.to_dict() from PR #39
    # commit 7d7d67a550501fad5937f4a337bdeea28c036ff1, using only the isolated
    # Config/Status/TrialRecord classes and fixed synthetic identifiers.
    # No runner, adapter, or provider was instantiated.
    record = read_json(_ISSUE8_LATEST_EXPORT)
    summary = validate_trial_record_shape(record)
    assert summary["execution_mode"] == "bookkeeping_only"
    args = ["--suite-root", str(_SUITE), "--records", str(_ISSUE8_LATEST_EXPORT)]
    assert main(args) == 2
    assert "outside the frozen development suite" in capsys.readouterr().err
    assert main([*args, "--shape-only"]) == 0


def test_current_aligned_issue8_export_passes_strict_suite_identity(capsys):
    record = read_json(_ISSUE8_ALIGNED_EXPORT)
    summary = validate_trial_record_shape(record)
    assert summary["task_id"] == "data-pit-leak-crosscheck"
    assert summary["task_category"] == "data_diagnostics"
    assert summary["execution_mode"] == "bookkeeping_only"
    assert summary["status"] == "not_run_bookkeeping"
    assert summary["is_complete"] is True
    args = ["--suite-root", str(_SUITE), "--records", str(_ISSUE8_ALIGNED_EXPORT)]
    assert main(args) == 0
    assert "Suite identity and runtime metadata check passed" in capsys.readouterr().out


@pytest.mark.parametrize("status", ["not_run_bookkeeping", "skipped"])
def test_bookkeeping_status_requires_top_level_mode(tmp_path, capsys, status):
    record = read_json(_ISSUE8_ALIGNED_EXPORT)
    record["execution"]["status"] = status
    del record["execution_mode"]
    path = tmp_path / "record.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    args = ["--suite-root", str(_SUITE), "--records", str(path)]
    assert main(args) == 2
    error = capsys.readouterr().err
    assert f"{status} requires top-level execution_mode=bookkeeping_only" in error
    assert main([*args, "--shape-only"]) == 0


def test_current_issue8_budget_unscheduled_status_is_recognized(tmp_path):
    record = read_json(_DEMO / "demo_records.json")[0]
    record["execution_mode"] = "live"
    record["execution"]["status"] = "not_run_budget"
    record["reproducibility"]["task_version"] = None
    path = tmp_path / "record.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert main(["--suite-root", str(_SUITE), "--records", str(path)]) == 0
    record["execution_mode"] = "unknown-mode"
    with pytest.raises(ValueError, match="execution_mode"):
        validate_trial_record_shape(record)


@pytest.mark.parametrize(("field", "value", "error"), [
    ("task_id", "not-in-suite", "outside the frozen development suite"),
    ("task_category", "not-a-category", "task category differs"),
    ("config", "X", "base configuration"),
    ("adapter_type", "conexus", "adapter_type differs"),
    ("execution.status", "banana", "unknown execution.status"),
    ("reproducibility.repetition_index", -1, "repetition_index"),
    ("reproducibility.repetition_count", 0, "repetition_count"),
    ("reproducibility.task_version", "wrong-version", "task version differs"),
    ("reproducibility.runner_request_sha256", "0" * 64, "Runner request digest"),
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


def test_issue65_request_digest_checked_against_suite_prompt(tmp_path):
    record = read_json(_ISSUE8_ALIGNED_EXPORT)
    directory = _SUITE / "benchmark/tasks/dev" / record["task_id"]
    request = read_json(directory / "task.json")["request"]
    prompt = (directory / request["prompt_file"]).read_text(encoding="utf-8")
    path = tmp_path / "runner.json"
    for text, expected in [(prompt, 0), (prompt + " changed", 2)]:
        payload = {"task_id": record["task_id"], "user_request": text, "as_of_date": request["as_of_date"]}
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        record["reproducibility"]["task_version"] = hashlib.sha256(encoded).hexdigest()
        path.write_text(json.dumps(record), encoding="utf-8")
        assert main(["--suite-root", str(_SUITE), "--records", str(path)]) == expected


def test_legacy_skipped_with_bookkeeping_mode_remains_compatible(tmp_path):
    record = read_json(_ISSUE8_ALIGNED_EXPORT)
    record["execution"]["status"] = "skipped"
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert main(["--suite-root", str(_SUITE), "--records", str(path)]) == 0

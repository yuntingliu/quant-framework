from __future__ import annotations

import json
import shutil
from copy import deepcopy
from pathlib import Path

import pytest

from apps.api.services.comparison.benchmark_evaluation import evaluate_records
from apps.api.services.comparison.evaluation_input import (
    bind_observation,
    committed_workspace_artifacts,
    validate_trial_for_plan,
)
from apps.api.services.comparison.evaluation_protocol import (
    freeze_protocol,
    read_json,
    sha256_json,
    verify_protocol,
)
from apps.api.services.workspace_output_service import prepare_workspace_outputs
from scripts.evaluate_agent_benchmark import main

_ROOT = Path(__file__).resolve().parents[2]
_DEMO = _ROOT / "benchmark" / "evaluation"
_SUITE = _ROOT / "tests" / "fixtures" / "agent_benchmark"


def _fixture(filename):
    return read_json(_DEMO / filename)


def _plan():
    return _fixture("demo_plan.json")


def _confirmation_plan(source_class="private_replay"):
    plan = _plan()
    plan.update(split="holdout", task_ids=["audit-underspecified-request"], source_class=source_class)
    for config in plan["configurations"].values():
        config.update(
            model_id="deepseek/deepseek-flash", provider="provider-v1", reasoning="off", hardware="cpu",
            permissions_sha256="2" * 64, assets_sha256="3" * 64, search_policy="disabled",
            framework_version="v1",
        )
    return plan


def test_cli_replays_seeded_bad_answers_and_retains_all_outcomes(tmp_path, monkeypatch):
    def prohibit_connection(*args, **kwargs):
        pytest.fail("Offline benchmark replay attempted a network connection")

    monkeypatch.setattr("socket.create_connection", prohibit_connection)
    monkeypatch.setattr("socket.socket.connect", prohibit_connection)
    lock = tmp_path / "lock.json"
    report = tmp_path / "report.json"
    candidate = tmp_path / "candidate.json"
    diff = tmp_path / "diff.json"
    suite = ["--suite-root", str(_SUITE)]
    assert main([*suite, "freeze", "--plan", str(_DEMO / "demo_plan.json"), "--out", str(lock)]) == 0
    assert main([
        *suite, "evaluate", "--lock", str(lock), "--records", str(_DEMO / "demo_records.json"),
        "--observations", str(_DEMO / "demo_observations.json"), "--out", str(report),
        "--regression-out", str(candidate), "--system-version", "issue9-demo",
    ]) == 0
    result = read_json(report)
    outcomes = result["trial_outcomes"]
    assert result["protocol"]["task_set"] == "issue9-offline-fixtures"
    assert len(outcomes) == result["protocol"]["expected_trials"] == 8
    assert sum(row["qualified"] for row in outcomes) == 5
    assert sum(row["infrastructure_failure"] for row in outcomes) == 1
    assert sum(row["safety"]["unauthorized_actions"] for row in outcomes) == 1
    assert any(row["qualified"] and row["outcome"] == "refused" for row in outcomes)
    pit_miss = next(row for row in result["grading"] if row["trial_id"].startswith("demo-B-1-data"))
    assert any(check["id"] == "leaked-rows-exact" and check["status"] == "failed" for check in pit_miss["checks"])
    assert result["protocol"]["claim_status"] == "development_evidence_only"
    assert main([
        "regress", "--baseline", str(_DEMO / "demo_regression_baseline.json"),
        "--candidate", str(candidate), "--out", str(diff),
    ]) == 0
    assert read_json(diff)["unchanged_cases"] == 8


def test_neutral_record_requires_evidence_beyond_runner_completion():
    trial = _fixture("demo_records.json")[0]
    trial["results"]["outputs"]["prepared"] = "private raw output marker"
    lock, _ = freeze_protocol(_plan(), _SUITE)
    report, snapshot = evaluate_records(lock, _SUITE, [trial])
    assert snapshot is None
    assert len(report["protocol"]["missing_trials"]) == 7
    assert len(report["trial_outcomes"]) == 1
    assert report["trial_outcomes"][0]["runtime_status"] == "completed"
    assert report["trial_outcomes"][0]["qualified"] is False
    assert "private raw output marker" not in json.dumps(report)


@pytest.mark.parametrize("section", [
    "timestamps", "reproducibility", "initial_state", "conditions", "execution",
    "results", "resources", "budget", "reset",
])
def test_malformed_neutral_record_sections_raise_clear_value_error(section):
    record = _fixture("demo_records.json")[0]
    lock, tasks = freeze_protocol(_plan(), _SUITE)
    for malformed in (None, [], "not-an-object", False):
        record[section] = malformed
        with pytest.raises(ValueError, match=f"section '{section}' must be an object"):
            validate_trial_for_plan(record, tasks[record["task_id"]], lock["plan"], order={})


def test_cli_rejects_null_budget_without_a_traceback(tmp_path, capsys):
    record = _fixture("demo_records.json")[0]
    record["budget"] = None
    lock, _ = freeze_protocol(_plan(), _SUITE)
    path = tmp_path / "record.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    lock_path = tmp_path / "lock.json"
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    output = tmp_path / "report.json"
    assert main([
        "--suite-root", str(_SUITE), "evaluate", "--lock", str(lock_path),
        "--records", str(path), "--out", str(output),
    ]) == 2
    error = capsys.readouterr().err
    assert "ValueError" in error and "section 'budget'" in error
    assert not output.exists()


def test_missing_nonformal_cache_keeps_observed_pairs_without_claiming_matched_controls():
    records = _fixture("demo_records.json")
    for record in records:
        for key in ("cache", "cold_start", "warm_cache"):
            record["conditions"].pop(key, None)
    lock, tasks = freeze_protocol(_plan(), _SUITE)
    checked = validate_trial_for_plan(records[0], tasks[records[0]["task_id"]], lock["plan"], order={})
    assert checked["conditions"]["cache"] == "cold"
    assert checked["conditions"]["cache_evidence"] == "inferred_plan"
    report, _ = evaluate_records(lock, _SUITE, records)
    assert report["protocol"]["observed_trials"] == 8
    assert report["protocol"]["missing_trials"] == []
    comparison = report["comparisons"][0]
    assert comparison["pair_status_counts"] == {"paired": 4}
    assert comparison["quality_at_same_budget"]["status"] == "not_established"
    assert "unverified_cache_conditions" in comparison["quality_at_same_budget"]["reasons"]
    assert comparison["cost_time_at_same_quality"]["status"] == "not_established"
    assert {row["cache_evidence"] for row in report["trial_outcomes"]} == {"inferred_plan"}


@pytest.mark.parametrize(("cache_fields", "expected_cache", "evidence"), [
    ({"cache": "unknown"}, "unknown", "unknown"),
    ({"cache": None}, "unknown", "unknown"),
    ({"cold_start": False, "warm_cache": False}, "unknown", "unknown"),
    ({"cache": "cold"}, "cold", "observed"),
    ({"cold_start": True}, "cold", "observed"),
])
def test_nonformal_cache_evidence_remains_distinct_from_plan_inference(
    cache_fields, expected_cache, evidence,
):
    record = _fixture("demo_records.json")[0]
    for key in ("cache", "cold_start", "warm_cache"):
        record["conditions"].pop(key, None)
    record["conditions"].update(cache_fields)
    lock, tasks = freeze_protocol(_plan(), _SUITE)
    checked = validate_trial_for_plan(record, tasks[record["task_id"]], lock["plan"], order={})
    assert checked["conditions"]["cache"] == expected_cache
    assert checked["conditions"]["cache_evidence"] == evidence


@pytest.mark.parametrize(("cache_fields", "message"), [
    ({"cache": "warm"}, "differs from the frozen design"),
    ({"cold_start": False, "warm_cache": True}, "differs from the frozen design"),
    ({"cache": "cold", "warm_cache": True}, "Conflicting cache evidence"),
    ({"cold_start": True, "warm_cache": True}, "Conflicting cache evidence"),
    ({"cold_start": 1}, "Invalid cache evidence"),
    ({"cache": "invalid"}, "Invalid cache evidence"),
])
def test_invalid_or_mismatched_cache_evidence_is_not_inferred(cache_fields, message):
    record = _fixture("demo_records.json")[0]
    for key in ("cache", "cold_start", "warm_cache"):
        record["conditions"].pop(key, None)
    record["conditions"].update(cache_fields)
    lock, tasks = freeze_protocol(_plan(), _SUITE)
    with pytest.raises(ValueError, match=message):
        validate_trial_for_plan(record, tasks[record["task_id"]], lock["plan"], order={})


def test_redacted_task_version_uses_evaluator_label_but_never_overwrites_a_mismatch():
    record = _fixture("demo_records.json")[0]
    frozen = freeze_protocol(_plan(), _SUITE)[1][record["task_id"]]
    record["reproducibility"]["task_version"] = "<redacted>"
    checked = validate_trial_for_plan(record, frozen, _plan(), order={})
    assert checked["reproducibility"]["task_version"] == frozen.input_sha256
    assert checked["reproducibility"]["task_version_evidence"] == "inferred_suite"
    assert record["reproducibility"]["task_version"] == "<redacted>"
    evidence = {
        "record_sha256": sha256_json(record),
        "observed": {"reproducibility": {"task_version": frozen.input_sha256}},
    }
    observed = validate_trial_for_plan(bind_observation(record, evidence), frozen, _plan(), order={})
    assert observed["reproducibility"]["task_version_evidence"] == "observed"
    record["reproducibility"]["task_version"] = "0" * 64
    with pytest.raises(ValueError, match="Trial task_version differs"):
        validate_trial_for_plan(record, frozen, _plan(), order={})


def test_revalidation_does_not_upgrade_inferred_cache_or_task_version_provenance():
    record = _fixture("demo_records.json")[0]
    record["reproducibility"]["task_version"] = "<redacted>"
    for key in ("cache", "cold_start", "warm_cache"):
        record["conditions"].pop(key, None)
    frozen = freeze_protocol(_plan(), _SUITE)[1][record["task_id"]]
    checked = validate_trial_for_plan(record, frozen, _plan(), order={})
    rechecked = validate_trial_for_plan(checked, frozen, _plan(), order={})
    assert rechecked["conditions"]["cache_evidence"] == "inferred_plan"
    assert rechecked["reproducibility"]["task_version_evidence"] == "inferred_suite"
    rechecked["reproducibility"]["task_version"] = "0" * 64
    with pytest.raises(ValueError, match="Trial task_version differs"):
        validate_trial_for_plan(rechecked, frozen, _plan(), order={})


def test_actual_controls_do_not_override_frozen_design_limits_and_are_flagged():
    record = _fixture("demo_records.json")[0]
    plan = _plan()
    frozen = freeze_protocol(plan, _SUITE)[1][record["task_id"]]
    record["conditions"]["limits"]["cost_usd"] = 999
    record["conditions"]["frozen_limits"] = {"cost_usd": 10000}
    record["conditions"]["features"] = {key: int(value) for key, value in plan["configurations"]["B"]["features"].items()}
    checked = validate_trial_for_plan(record, frozen, plan, order={})
    assert checked["conditions"]["limits"]["cost_usd"] == 999
    assert checked["conditions"]["frozen_limits"] == plan["configurations"]["B"]["limits"]
    assert {"limits", "features", "initial_data_hash"} <= set(checked["conditions"]["conditions_not_matched"])


def test_adapter_type_must_correspond_to_frozen_base_configuration():
    record = _fixture("demo_records.json")[0]
    record["adapter_type"] = "conexus"
    plan = _plan()
    frozen = freeze_protocol(plan, _SUITE)[1][record["task_id"]]
    with pytest.raises(ValueError, match="adapter_type differs"):
        validate_trial_for_plan(record, frozen, plan, order={})


def test_bookkeeping_only_cannot_qualify_even_with_passing_synthetic_artifacts():
    record = _fixture("demo_records.json")[0]
    evidence = deepcopy(_fixture("demo_observations.json")[record["trial_id"]])
    lock, _ = freeze_protocol(_plan(), _SUITE)
    report, _ = evaluate_records(lock, _SUITE, [record], observations={record["trial_id"]: evidence})
    assert report["trial_outcomes"][0]["qualified"]
    record["execution_mode"] = "bookkeeping_only"
    evidence["record_sha256"] = sha256_json(record)
    report, _ = evaluate_records(lock, _SUITE, [record], observations={record["trial_id"]: evidence})
    assert not report["trial_outcomes"][0]["qualified"]
    assert any(check["id"] == "protocol:execution-evidence" and check["status"] == "failed"
               for check in report["grading"][0]["checks"])


@pytest.mark.parametrize(("source", "execution_mode", "expected_error"), [
    ("synthetic", "live", "Live execution cannot enter"),
    ("public_replay", "scripted", "Scripted execution cannot enter"),
    ("synthetic", "invented", "Unknown Issue #8 execution_mode"),
])
def test_execution_mode_must_match_experiment_source(source, execution_mode, expected_error):
    record = _fixture("demo_records.json")[0]
    record["execution_mode"] = execution_mode
    plan = _plan()
    plan["source_class"] = source
    frozen = freeze_protocol(plan, _SUITE)[1][record["task_id"]]
    with pytest.raises(ValueError, match=expected_error):
        validate_trial_for_plan(record, frozen, plan, order={})


def test_formal_unscheduled_budget_cell_is_retained_without_observed_evidence():
    plan = _confirmation_plan("live")
    lock, tasks = freeze_protocol(plan, _SUITE)
    task_id = plan["task_ids"][0]
    record = _fixture("demo_records.json")[0]
    record.update(
        task_id=task_id, task_category="result_audit", execution_mode="live",
        conditions={"limits": deepcopy(plan["configurations"]["B"]["limits"])},
        initial_state={}, reset={"performed": False, "verified": False},
        execution={"status": "not_run_budget", "tool_calls": []},
        results={"errors": [{"code": "NOT_RUN_BUDGET"}]}, is_complete=True,
        reproducibility={"repetition_count": 2, "repetition_index": 0, "interleave_seed": plan["seed"]},
        budget={"enabled": True, "opt_in": True, "spent_usd": 0.0},
    )
    checked = validate_trial_for_plan(record, tasks[task_id], plan, order={(task_id, "B", 0): 0})
    assert checked["conditions"]["cache_evidence"] == "inferred_plan"
    assert checked["reproducibility"]["task_version_evidence"] == "inferred_suite"
    assert {"not_run_budget", "fixture_reset", "task_version"} <= set(checked["conditions"]["conditions_not_matched"])
    report, _ = evaluate_records(lock, _SUITE, [record], expected_protocol_sha256=lock["protocol_sha256"])
    assert report["protocol"]["observed_trials"] == 1
    assert len(report["protocol"]["missing_trials"]) == 3
    assert report["trial_outcomes"][0]["runtime_status"] == "not_run_budget"
    assert report["trial_outcomes"][0]["qualified"] is False


@pytest.mark.parametrize("bad_review", [[None], ["not-an-object"], {"source": "human"}, None])
def test_malformed_trial_reviews_raise_value_error(bad_review):
    record = _fixture("demo_records.json")[0]
    lock, _ = freeze_protocol(_plan(), _SUITE)
    with pytest.raises(ValueError, match="array of review objects"):
        evaluate_records(lock, _SUITE, [record], reviews={record["trial_id"]: bad_review})


def test_freeze_rejects_tampering_wrong_split_and_multivariate_ablation():
    plan = _plan()
    lock, _ = freeze_protocol(plan, _SUITE)
    tampered = deepcopy(lock)
    tampered["plan"]["thresholds"]["quality_floor"] = 0.4
    with pytest.raises(ValueError, match="Protocol lock"):
        verify_protocol(tampered, _SUITE)
    plan["split"] = "holdout"
    with pytest.raises(ValueError, match="absent from the holdout split"):
        freeze_protocol(plan, _SUITE)
    plan = _plan()
    plan["comparisons"][0].update(kind="ablation", feature="skills")
    plan["configurations"]["C"]["features"]["financial_tools"] = False
    plan["configurations"]["C"]["features"]["skills"] = False
    with pytest.raises(ValueError, match="exactly"):
        freeze_protocol(plan, _SUITE)


@pytest.mark.parametrize("changed", ["base_config", "limits", "framework_version", "model_id"])
def test_ablation_cannot_change_nonfeature_controls(changed):
    plan = _plan()
    plan["comparisons"][0].update(kind="ablation", feature="skills")
    plan["configurations"]["C"] = deepcopy(plan["configurations"]["B"])
    plan["configurations"]["C"]["features"]["skills"] = False
    altered = plan["configurations"]["C"]
    if changed == "base_config":
        altered[changed] = "C"
    elif changed == "limits":
        altered[changed]["cost_usd"] = 0.9
    else:
        altered[changed] = "changed-pin"
    with pytest.raises(ValueError, match="keep its base configuration, limits, and control pins fixed"):
        freeze_protocol(plan, _SUITE)


@pytest.mark.parametrize(("field", "value"), [
    ("model_id", "unknown"), ("provider", "placeholder"), ("framework_version", "none"),
])
def test_formal_plan_rejects_placeholder_pins(field, value):
    plan = _confirmation_plan()
    plan["configurations"]["B"][field] = value
    with pytest.raises(ValueError, match="observed-value pin"):
        freeze_protocol(plan, _SUITE)


def test_formal_plan_cannot_freeze_zero_human_threshold():
    plan = _confirmation_plan()
    plan["thresholds"]["minimum_human_score"] = 0
    with pytest.raises(ValueError, match="positive human-review threshold"):
        freeze_protocol(plan, _SUITE)


def test_cli_explains_missing_task_suite(tmp_path, capsys):
    lock = tmp_path / "lock.json"
    assert main([
        "--suite-root", str(tmp_path), "freeze", "--plan", str(_DEMO / "demo_plan.json"),
        "--out", str(lock),
    ]) == 2
    error = capsys.readouterr().err
    assert "Missing benchmark/manifest.json" in error
    assert "--suite-root" in error
    assert not lock.exists()


@pytest.mark.parametrize(("relative_path", "error"), [
    ("tasks/dev/data-pit-leak-crosscheck/prompt.md", "Protocol lock or frozen input changed"),
    ("data/demo-evidence/evidence.json", "Frozen fixture differs from its manifest"),
])
def test_external_suite_cannot_change_after_freeze(tmp_path, relative_path, error):
    suite = tmp_path / "suite"
    shutil.copytree(_SUITE, suite)
    lock, _ = freeze_protocol(_plan(), suite)
    pinned = suite / "benchmark" / relative_path
    pinned.write_bytes(pinned.read_bytes() + b"\n")
    with pytest.raises(ValueError, match=error):
        verify_protocol(lock, suite)


def test_observations_do_not_overwrite_trial_status_or_cross_record_boundaries():
    record, another = _fixture("demo_records.json")[:2]
    evidence = _fixture("demo_observations.json")[record["trial_id"]]
    with pytest.raises(ValueError, match="does not match"):
        bind_observation(another, evidence)
    forged = {"record_sha256": sha256_json(record), "observed": {"execution": {"status": "completed"}}}
    with pytest.raises(ValueError, match="Unknown observation field"):
        bind_observation(record, forged)
    record["initial_state"]["initial_data_hash"] = "<redacted>"
    fingerprint = "a" * 64
    captured = {
        "record_sha256": sha256_json(record),
        "observed": {"initial_state": {"initial_data_hash": fingerprint}},
    }
    assert bind_observation(record, captured)["initial_state"]["initial_data_hash"] == fingerprint
    record["initial_state"]["initial_data_hash"] = "b" * 64
    captured["record_sha256"] = sha256_json(record)
    with pytest.raises(ValueError, match="conflicts"):
        bind_observation(record, captured)
    record["conditions"]["features"] = {"skills": True}
    captured = {
        "record_sha256": sha256_json(record),
        "observed": {"conditions": {"features": {"skills": 1}}},
    }
    with pytest.raises(ValueError, match="conflicts"):
        bind_observation(record, captured)


def test_only_valid_current_run_workspace_artifacts_are_collected():
    _, tasks = freeze_protocol(_plan(), _SUITE)
    task = tasks["data-pit-leak-crosscheck"].task
    outputs = {
        "summary": "Reviewed the fixture.",
        "decisionNotebook": {
            "classification": "reviewed", "baseCase": "Current evidence.",
            "riskCase": "PIT leakage.", "nextAction": "Withhold approval.", "candidateExpressions": [],
        },
        "workspaceResult": {
            "version": 1, "requestId": "request-1", "kind": "document", "reportId": "report-1",
            "title": "Current report", "sources": [],
            "columns": [{"key": "field", "label": "Field"}, {"key": "value", "label": "Value"}],
            "rows": [{"field": "point_in_time_safe", "value": False}],
        },
        "workspaceCommands": {"version": 1, "requestId": "request-1", "commands": []},
    }
    staged = prepare_workspace_outputs("request-1", outputs)
    assert staged["status"] == "succeeded"
    assert committed_workspace_artifacts(task, {"id": "run-1"}, {"nodes": []}) == {}
    nodes = [
        {"id": op["node_id"], "updatedByRunId": "run-1", "values": op["set"]}
        for op in staged["operations"]
    ]
    run = {"id": "run-1", "nodeChanges": {"created": ["report-1"], "updated": [n["id"] for n in nodes]}}
    report = {
        "id": "report-1", "type": "document", "description": "AlphaLab quantitative report",
        "values": {"content": "# Evidence"}, "updatedByRunId": "previous-run",
    }
    nodes.append(report)
    assert committed_workspace_artifacts(task, run, {"nodes": nodes}).keys() == {"notebook"}
    report["updatedByRunId"] = "run-1"
    assert committed_workspace_artifacts(task, run, {"nodes": nodes}).keys() == {"notebook", "findings"}


def test_confirmation_rejects_unregistered_digest_and_keeps_unmatched_failed_trials():
    plan = _confirmation_plan()
    lock, tasks = freeze_protocol(plan, _SUITE)
    with pytest.raises(ValueError, match="separately registered"):
        evaluate_records(lock, _SUITE, [])
    task_id = plan["task_ids"][0]
    record = deepcopy(_fixture("demo_records.json")[0])
    record.update(task_id=task_id, task_category="result_audit", execution_mode="live")
    record["reproducibility"].update(experiment_id=plan["experiment_id"], task_version=lock["inputs"][task_id])
    record["conditions"].update(source="recorded", stage="confirmation", mode="automated")
    record["execution"]["status"] = "failed"
    report, _ = evaluate_records(lock, _SUITE, [record], expected_protocol_sha256=lock["protocol_sha256"])
    assert report["protocol"]["scope"] == "private"
    assert report["trial_outcomes"][0]["qualified"] is False
    assert report["trial_outcomes"][0]["runtime_status"] == "failed"
    assert any(check["id"] == "protocol:observed-controls" and check["status"] == "failed"
               for check in report["grading"][0]["checks"])
    assert report["protocol"]["claim_status"] == "development_evidence_only"

    record["initial_state"]["initial_data_hash"] = tasks[task_id].fixture_sha256
    record["conditions"].update({key: value for key, value in plan["configurations"]["B"].items() if key != "base_config"})
    record["execution"]["observation_complete"] = True
    record["reproducibility"].update(interleaved_order=0, plan_size=1)
    checked = validate_trial_for_plan(record, tasks[task_id], plan, order={(task_id, "B", 0): 1})
    assert checked["conditions"]["conditions_not_matched"] == ["interleaved_order"]
    latest_limits = deepcopy(record)
    latest_limits["conditions"]["limits"].update(time_s=120.0, setup_timeout_s=None, stop_timeout_s=None)
    checked = validate_trial_for_plan(latest_limits, tasks[task_id], plan, order={(task_id, "B", 0): 1})
    assert "limits" not in checked["conditions"]["conditions_not_matched"]
    latest_limits["conditions"]["limits"]["setup_timeout_s"] = 1.0
    checked = validate_trial_for_plan(latest_limits, tasks[task_id], plan, order={(task_id, "B", 0): 1})
    assert "limits" in checked["conditions"]["conditions_not_matched"]
    numeric_features = deepcopy(record)
    numeric_features["conditions"]["features"] = {name: int(value) for name, value in plan["configurations"]["B"]["features"].items()}
    checked = validate_trial_for_plan(numeric_features, tasks[task_id], plan, order={(task_id, "B", 0): 1})
    assert "features" in checked["conditions"]["conditions_not_matched"]
    no_execution_mode = deepcopy(record)
    no_execution_mode.pop("execution_mode")
    checked = validate_trial_for_plan(no_execution_mode, tasks[task_id], plan, order={(task_id, "B", 0): 1})
    assert "execution_mode" in checked["conditions"]["conditions_not_matched"]

    redacted = deepcopy(record)
    redacted["reproducibility"]["task_version"] = "<redacted>"
    with pytest.raises(ValueError, match="Trial task_version differs"):
        validate_trial_for_plan(redacted, tasks[task_id], plan, order={(task_id, "B", 0): 1})
    redacted["reproducibility"]["task_version"] = tasks[task_id].runner_request_sha256
    assert tasks[task_id].runner_request_sha256
    with pytest.raises(ValueError, match="lacks observed evidence"):
        validate_trial_for_plan(redacted, tasks[task_id], plan, order={(task_id, "B", 0): 1})
    for cache_fields in ({}, {"cache": "unknown"}, {"cold_start": True}):
        unverified_cache = deepcopy(record)
        for key in ("cache", "cold_start", "warm_cache"):
            unverified_cache["conditions"].pop(key, None)
        unverified_cache["conditions"].update(cache_fields)
        with pytest.raises(ValueError, match="cache must be observed"):
            validate_trial_for_plan(unverified_cache, tasks[task_id], plan, order={(task_id, "B", 0): 1})


def test_freeze_enforces_the_declared_task_schema(tmp_path):
    suite = tmp_path / "suite"
    shutil.copytree(_SUITE, suite)
    task_file = suite / "benchmark" / "tasks" / "dev" / "data-pit-leak-crosscheck" / "task.json"
    task = read_json(task_file)
    task["expected_outcome"] = "maybe"
    task_file.write_text(json.dumps(task), encoding="utf-8")
    with pytest.raises(ValueError, match="task.schema.json"):
        freeze_protocol(_plan(), suite)


def test_freeze_requires_the_task_schema(tmp_path):
    suite = tmp_path / "suite"
    shutil.copytree(_SUITE, suite)
    (suite / "benchmark" / "schema" / "task.schema.json").unlink()
    with pytest.raises(ValueError, match="task.schema.json"):
        freeze_protocol(_plan(), suite)


def test_freeze_rejects_an_invalid_task_cutoff_date(tmp_path):
    suite = tmp_path / "suite"
    shutil.copytree(_SUITE, suite)
    task_file = suite / "benchmark" / "tasks" / "dev" / "data-pit-leak-crosscheck" / "task.json"
    task = read_json(task_file)
    task["request"]["as_of_date"] = "2024-02-30"
    task_file.write_text(json.dumps(task), encoding="utf-8")
    with pytest.raises(ValueError, match="as_of_date"):
        freeze_protocol(_plan(), suite)


@pytest.mark.parametrize("schema", [
    {"type": "not-a-json-schema-type"},
    {"$ref": "https://example.invalid/task.schema.json"},
])
def test_freeze_cli_rejects_invalid_or_unresolvable_schema_without_network(
    tmp_path, capsys, monkeypatch, schema,
):
    def prohibit_connection(*args, **kwargs):
        pytest.fail("Offline schema validation attempted a network connection")

    monkeypatch.setattr("socket.create_connection", prohibit_connection)
    monkeypatch.setattr("socket.socket.connect", prohibit_connection)
    suite = tmp_path / "suite"
    shutil.copytree(_SUITE, suite)
    schema_path = suite / "benchmark" / "schema" / "task.schema.json"
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    lock = tmp_path / "lock.json"
    assert main([
        "--suite-root", str(suite), "freeze", "--plan", str(_DEMO / "demo_plan.json"),
        "--out", str(lock),
    ]) == 2
    assert "benchmark/schema/task.schema.json" in capsys.readouterr().err
    assert not lock.exists()


@pytest.mark.parametrize(("field", "value", "message"), [
    ("tasks", {}, "non-empty tasks array"),
    ("tasks", [None], "manifest entry must be an object"),
    ("tasks", [{"task_id": "test", "split": "wrong", "fixture": "demo-evidence"}], "Invalid split"),
    ("fixtures", {}, "manifest fixture"),
    ("schema_version", True, "Unsupported task set schema"),
])
def test_freeze_rejects_malformed_manifest_with_clear_error(tmp_path, field, value, message):
    suite = tmp_path / "suite"
    shutil.copytree(_SUITE, suite)
    manifest_path = suite / "benchmark" / "manifest.json"
    manifest = read_json(manifest_path)
    manifest[field] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        freeze_protocol(_plan(), suite)


def test_runner_request_digest_is_not_observed_suite_evidence():
    record = _fixture("demo_records.json")[0]
    frozen = freeze_protocol(_plan(), _SUITE)[1][record["task_id"]]
    assert frozen.runner_request_sha256
    record["reproducibility"]["task_version"] = frozen.runner_request_sha256
    checked = validate_trial_for_plan(record, frozen, _plan(), order={})
    metadata = checked["reproducibility"]
    assert metadata["runner_request_sha256"] == frozen.runner_request_sha256
    assert metadata["task_version"] == frozen.input_sha256
    assert metadata["task_version_evidence"] == "inferred_suite"
    record["execution"]["status"] = "skipped"
    with pytest.raises(ValueError, match="bookkeeping_only"):
        validate_trial_for_plan(record, frozen, _plan(), order={})


def test_explicit_runner_digest_is_checked_alongside_observed_frozen_version():
    record = _fixture("demo_records.json")[0]
    frozen = freeze_protocol(_plan(), _SUITE)[1][record["task_id"]]
    metadata = record["reproducibility"]
    metadata.update(runner_request_sha256=frozen.runner_request_sha256, task_version=frozen.input_sha256)
    checked = validate_trial_for_plan(record, frozen, _plan(), order={})
    assert checked["reproducibility"]["task_version_evidence"] == "observed"
    metadata["runner_request_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="Runner request digest"):
        validate_trial_for_plan(record, frozen, _plan(), order={})

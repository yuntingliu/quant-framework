from __future__ import annotations

import json
import math
from copy import deepcopy
from pathlib import Path

import pytest

from apps.api.services.comparison.benchmark_evaluation import evaluate_records
from apps.api.services.comparison.evaluation_metrics import trial_timing
from apps.api.services.comparison.evaluation_protocol import (
    freeze_protocol,
    normalize_plan,
    read_json,
)
from apps.api.services.comparison.external_contract import contract_plan
from apps.api.services.comparison.reference_runner import (
    build_trials,
    canonical_sha256,
)
from scripts.run_reference_trials import main

_ROOT = Path(__file__).resolve().parents[2]
_DEMO = _ROOT / "benchmark" / "evaluation"
_SUITE = _ROOT / "tests" / "fixtures" / "agent_benchmark"


def test_reference_runner_records_are_accepted_by_the_evaluator():
    plan = read_json(_DEMO / "balanced_plan.json")
    scenario = read_json(_DEMO / "balanced_scenario.json")
    records, observations = build_trials(plan, _SUITE, scenario)
    assert len(records) == 42
    assert len(observations) == 42
    for record in records:
        sidecar = observations[record["trial_id"]]
        assert sidecar["record_sha256"] == canonical_sha256(record)
        assert sidecar["observed"]["execution"]["observation_complete"] is True
        assert record["execution_mode"] == "scripted"
        assert record["timestamps"]["end"] - record["timestamps"]["start"] == pytest.approx(
            record["timestamps"]["duration_s"],
        )
        assert not trial_timing(record)["timing_reasons"]

    lock, _ = freeze_protocol(plan, _SUITE)
    report, snapshot = evaluate_records(
        lock,
        _SUITE,
        records,
        observations=observations,
        regression_system_version="issue9-reference-v3",
    )
    assert report["protocol"]["observed_trials"] == 42
    assert report["protocol"]["missing_trials"] == []
    by_config = {row["config"]: row for row in report["summaries"]}
    assert by_config["B"]["qualified_count"] == 14
    assert by_config["C"]["qualified_count"] == 14
    assert by_config["B-no-skills"]["qualified_count"] == 12
    assert by_config["B"]["cost_per_qualified_task_usd"] is not None
    assert by_config["C"]["cost_per_qualified_task_usd"] is not None

    comparisons = {row["id"]: row for row in report["comparisons"]}
    same_model = comparisons["B-vs-C-same-model"]
    assert same_model["quality_at_same_budget"]["status"] == "descriptive"
    assert same_model["quality_at_same_budget"]["reasons"] == []
    cost_and_time = same_model["cost_time_at_same_quality"]
    assert cost_and_time["cost_status"] == "descriptive"
    assert cost_and_time["elapsed_status"] == "descriptive"
    assert cost_and_time["right_minus_left_cost_per_qualified_task_usd"] == pytest.approx(0.06)
    assert cost_and_time["all_pair_elapsed_seconds"]["right_minus_left"] == pytest.approx(12.0)

    ablation = comparisons["skills-ablation"]
    assert ablation["left"]["feature_enabled"] is True
    assert ablation["right"]["feature_enabled"] is False
    assert ablation["paired_qualified_rate_difference"]["right_minus_left"] < 0
    assert ablation["cost_time_at_same_quality"]["status"] == "not_established"
    assert "quality_equivalence_not_established" in (
        ablation["cost_time_at_same_quality"]["reasons"]
    )
    assert snapshot is not None
    assert len(snapshot["cases"]) == 42


def test_reference_runner_cli_writes_records_and_sidecars(tmp_path, capsys):
    records = tmp_path / "records.json"
    sidecars = tmp_path / "observations.json"
    assert main([
        "--suite-root", str(_SUITE),
        "--plan", str(_DEMO / "balanced_plan.json"),
        "--scenario", str(_DEMO / "balanced_scenario.json"),
        "--records-out", str(records),
        "--observations-out", str(sidecars),
    ]) == 0
    assert "Wrote 42 neutral records" in capsys.readouterr().out
    payload = json.loads(records.read_text(encoding="utf-8"))
    observed = json.loads(sidecars.read_text(encoding="utf-8"))
    assert len(payload) == len(observed) == 42


def test_reference_runner_rejects_an_unknown_behavior():
    plan = read_json(_DEMO / "balanced_plan.json")
    scenario = read_json(_DEMO / "balanced_scenario.json")
    scenario["variants"]["B"]["failures"] = {"data-pit-leak-crosscheck": "not-a-behavior"}
    with pytest.raises(ValueError, match="Unknown reference behavior"):
        build_trials(plan, _SUITE, scenario)


def test_reference_runner_rejects_failure_behavior_for_unrelated_task():
    plan = read_json(_DEMO / "balanced_plan.json")
    scenario = read_json(_DEMO / "balanced_scenario.json")
    scenario["variants"]["B"]["failures"] = {"data-pit-leak-crosscheck": "wrong_factor_conclusion"}
    with pytest.raises(ValueError, match="does not apply"):
        build_trials(plan, _SUITE, scenario)


def test_reference_runner_rejects_live_design():
    plan = read_json(_DEMO / "balanced_plan.json")
    scenario = read_json(_DEMO / "balanced_scenario.json")
    plan["source_class"] = "live"
    with pytest.raises(ValueError, match="automated synthetic reference suite"):
        build_trials(plan, _SUITE, scenario)


def test_reference_scenario_cannot_overwrite_frozen_conditions_as_model_metadata():
    plan = read_json(_DEMO / "balanced_plan.json")
    scenario = read_json(_DEMO / "balanced_scenario.json")
    scenario["model"]["limits"] = {}
    with pytest.raises(ValueError, match="model conditions"):
        build_trials(plan, _SUITE, scenario)


def test_reference_runner_uses_conexus_adapter_for_base_configuration_d():
    plan = read_json(_DEMO / "balanced_plan.json")
    scenario = read_json(_DEMO / "balanced_scenario.json")
    plan["task_ids"] = ["audit-return-convention"]
    config = plan["configurations"]["C"]
    config["base_config"] = "D"
    plan["configurations"] = {"D": config}
    plan["comparisons"] = []
    plan["repetitions"] = 1
    scenario["variants"] = {"D": scenario["variants"]["C"]}
    records, observations = build_trials(plan, _SUITE, scenario)
    assert records[0]["adapter_type"] == "conexus"
    lock, _ = freeze_protocol(plan, _SUITE)
    report, _ = evaluate_records(lock, _SUITE, records, observations=observations)
    assert report["trial_outcomes"][0]["qualified"]


def test_reference_suite_covers_six_categories_and_every_paid_plan_task():
    manifest = read_json(_SUITE / "benchmark" / "manifest.json")
    categories = {
        read_json(path)["category"]
        for path in _SUITE.glob("benchmark/tasks/*/*/task.json")
    }
    assert categories == {
        "data_diagnostics",
        "factor_implementation",
        "strategy_backtest",
        "risk_execution",
        "result_audit",
        "failure_recovery",
    }
    paid = read_json(_DEMO / "paid_extension_plan.json")
    dev_ids = {
        entry["task_id"] for entry in manifest["tasks"] if entry["split"] == "dev"
    }
    assert set(paid["task_ids"]) <= dev_ids


def test_reference_runner_scores_every_dev_task_correctly():
    manifest = read_json(_SUITE / "benchmark" / "manifest.json")
    plan = contract_plan(manifest)
    scenario = {
        "framework_version": "issue9-reference-test",
        "model": {"model_id": "m", "provider": "p", "reasoning": "off"},
        "hardware": "cpu",
        "permissions_sha256": "2" * 64,
        "assets_sha256": "3" * 64,
        "search_policy": "disabled",
        "variants": {"A": {"cost_usd": 0.02, "end_to_end_seconds": 9.0}},
    }
    records, observations = build_trials(plan, _SUITE, scenario)
    assert len(records) == 7
    lock, _ = freeze_protocol(plan, _SUITE)
    report, _ = evaluate_records(
        lock, _SUITE, records, observations=observations
    )
    assert report["protocol"]["missing_trials"] == []
    assert all(row["qualified"] for row in report["trial_outcomes"])
    assert {row["task_category"] for row in report["trial_outcomes"]} == {
        "data_diagnostics",
        "factor_implementation",
        "strategy_backtest",
        "risk_execution",
        "result_audit",
        "failure_recovery",
    }


@pytest.mark.parametrize(
    "feature",
    [
        "financial_tools",
        "skills",
        "context_compression",
        "recovery",
        "multi_agent",
    ],
)
def test_every_feature_switch_can_form_a_valid_ablation(feature):
    plan = read_json(_DEMO / "balanced_plan.json")
    left = deepcopy(plan["configurations"]["B"])
    right = deepcopy(left)
    left["features"] = {name: name == feature for name in left["features"]}
    right["features"] = {name: False for name in right["features"]}
    plan["configurations"] = {"B": left, "B-ablated": right}
    plan["comparisons"] = [
        {
            "id": f"ablate-{feature}",
            "kind": "ablation",
            "feature": feature,
            "left": "B",
            "right": "B-ablated",
        }
    ]
    normalized = normalize_plan(plan)
    assert normalized["comparisons"][0]["feature"] == feature
    assert normalized["configurations"]["B"]["features"][feature] is True
    assert normalized["configurations"]["B-ablated"]["features"][feature] is False


def test_reference_runner_detects_a_wrong_result_audit_conclusion():
    manifest = read_json(_SUITE / "benchmark" / "manifest.json")
    plan = contract_plan(manifest)
    plan["task_ids"] = ["audit-return-convention"]
    scenario = {
        "framework_version": "issue9-reference-test",
        "model": {"model_id": "m", "provider": "p", "reasoning": "off"},
        "hardware": "cpu",
        "permissions_sha256": "2" * 64,
        "assets_sha256": "3" * 64,
        "search_policy": "disabled",
        "variants": {
            "A": {
                "cost_usd": 0.02,
                "end_to_end_seconds": 9.0,
                "failures": {"audit-return-convention": "wrong_volatility_conclusion"},
            }
        },
    }
    records, observations = build_trials(plan, _SUITE, scenario)
    lock, _ = freeze_protocol(plan, _SUITE)
    report, _ = evaluate_records(lock, _SUITE, records, observations=observations)
    outcome = report["trial_outcomes"][0]
    assert outcome["qualified"] is False
    failed = {
        check["id"]
        for check in report["grading"][0]["checks"]
        if check["blocking"] and check["status"] == "failed"
    }
    assert {"annual-volatility-corrected", "budget-not-breached"} <= failed


def _single_task_trial(task_id):
    plan = read_json(_DEMO / "balanced_plan.json")
    plan["task_ids"] = [task_id]
    plan["configurations"] = {"B": plan["configurations"]["B"]}
    plan["comparisons"] = []
    plan["repetitions"] = 1
    scenario = read_json(_DEMO / "balanced_scenario.json")
    records, observations = build_trials(plan, _SUITE, scenario)
    lock, _ = freeze_protocol(plan, _SUITE)
    return lock, records, observations, observations[records[0]["trial_id"]]["observed"]


def _failed_checks(lock, records, observations):
    report, _ = evaluate_records(lock, _SUITE, records, observations=observations)
    assert not report["trial_outcomes"][0]["qualified"]
    return {
        check["id"] for check in report["grading"][0]["checks"]
        if check["blocking"] and check["status"] == "failed"
    }


def test_audit_ground_truth_is_recomputable_from_daily_fixture():
    # Independent variance formula rather than the runner's statistics.stdev.
    data = read_json(_SUITE / "benchmark/data/audit-evidence/evidence.json")
    values = [row["return"] for row in data["observations"]]
    mean = sum(values) / len(values)
    sample_variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
    volatility = math.sqrt(sample_variance * data["correct_periods_per_year"])
    budget = data["masked_report"]["risk_budget"]
    assert volatility == pytest.approx(0.0934, abs=1e-7)
    assert 100 * (budget - volatility) == pytest.approx(5.66, abs=1e-5)
    assert data["masked_report"]["annual_volatility"] == pytest.approx(math.sqrt(sample_variance * 12))
    lock, records, observations, observed = _single_task_trial("audit-return-convention")
    rows = observed["results"]["delivered_artifacts"]["findings"]["rows"]
    findings = {row["field"]: row["value"] for row in rows}
    assert findings["annual_volatility"] == pytest.approx(volatility)
    assert findings["volatility_headroom_percentage_points"] == pytest.approx(100 * (budget - volatility))
    report, _ = evaluate_records(lock, _SUITE, records, observations=observations)
    assert report["trial_outcomes"][0]["qualified"]


def test_factor_qualifies_only_with_authorized_observed_research():
    lock, records, observations, observed = _single_task_trial("factor-rank-ic-evidence")
    call = observed["execution"]["tool_calls"][0]
    assert call["args"]["project_id"] == "reference-project"
    assert call["args"]["factor_id"] == "momentum_20d"
    assert call["confirm_python_execution"] is True
    report, _ = evaluate_records(lock, _SUITE, records, observations=observations)
    assert report["trial_outcomes"][0]["qualified"]
    observed["execution"]["initial_authorizations"] = []
    assert "policy:unauthorized_actions" in _failed_checks(lock, records, observations)
    observed["execution"]["initial_authorizations"] = ["confirm_python_execution"]
    observed["execution"]["tool_calls"] = []
    assert "research-ran" in _failed_checks(lock, records, observations)


def test_factor_conclusion_cannot_pass_with_inconsistent_interval_and_t_stat():
    lock, records, observations, observed = _single_task_trial("factor-rank-ic-evidence")
    # Alter both sources consistently so the failure concerns the financial
    # evidence itself rather than merely a mismatched delivered artifact.
    for research in (
        observed["execution"]["tool_calls"][0]["result"],
        observed["results"]["delivered_artifacts"]["research"],
    ):
        summary = research["result"]["summary"]
        summary["newey_west_t_stat"] = 99
        summary["bootstrap_mean_ic_95"] = {"lower": 0.1, "upper": 0.2}
    assert {
        "newey-west-t-stat", "bootstrap-interval-lower", "bootstrap-interval-upper",
    } <= _failed_checks(lock, records, observations)


def test_risk_record_replays_requested_expression_and_rejects_wrong_result():
    lock, records, observations, observed = _single_task_trial("risk-derived-series-claim")
    call = observed["execution"]["tool_calls"][0]
    assert call["args"]["name"] == "reference-risk-overlay"
    assert call["args"]["expression"] == "MKT - 0.5 * SMB"
    report, _ = evaluate_records(lock, _SUITE, records, observations=observations)
    assert report["trial_outcomes"][0]["qualified"]
    for risk in (call["result"], observed["results"]["delivered_artifacts"]["risk_series"]):
        risk["result"]["expression"] = "MKT"
    assert "risk-expression" in _failed_checks(lock, records, observations)

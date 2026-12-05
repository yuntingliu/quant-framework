from __future__ import annotations

import json
from pathlib import Path

import pytest

from apps.api.services.comparison.benchmark_evaluation import evaluate_records
from apps.api.services.comparison.evaluation_protocol import freeze_protocol, read_json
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
    assert len(records) == 24
    assert len(observations) == 24
    for record in records:
        sidecar = observations[record["trial_id"]]
        assert sidecar["record_sha256"] == canonical_sha256(record)
        assert sidecar["observed"]["execution"]["observation_complete"] is True

    lock, _ = freeze_protocol(plan, _SUITE)
    report, snapshot = evaluate_records(
        lock,
        _SUITE,
        records,
        observations=observations,
        regression_system_version="issue9-reference-v1",
    )
    assert report["protocol"]["observed_trials"] == 24
    assert report["protocol"]["missing_trials"] == []
    by_config = {row["config"]: row for row in report["summaries"]}
    assert by_config["B"]["qualified_count"] == 8
    assert by_config["C"]["qualified_count"] == 8
    assert by_config["B-no-skills"]["qualified_count"] == 6
    assert by_config["B"]["cost_per_qualified_task_usd"] is not None
    assert by_config["C"]["cost_per_qualified_task_usd"] is not None

    comparisons = {row["id"]: row for row in report["comparisons"]}
    same_model = comparisons["B-vs-C-same-model"]
    assert same_model["quality_at_same_budget"]["status"] == "descriptive"
    assert same_model["quality_at_same_budget"]["reasons"] == []
    cost_and_time = same_model["cost_time_at_same_quality"]
    assert cost_and_time["cost_status"] == "descriptive"
    assert cost_and_time["elapsed_status"] == "descriptive"
    assert cost_and_time["right_minus_left_cost_per_qualified_task_usd"] > 0
    assert cost_and_time["all_pair_elapsed_seconds"]["right_minus_left"] > 0

    ablation = comparisons["skills-ablation"]
    assert ablation["left"]["feature_enabled"] is True
    assert ablation["right"]["feature_enabled"] is False
    assert ablation["paired_qualified_rate_difference"]["right_minus_left"] < 0
    assert ablation["cost_time_at_same_quality"]["status"] == "not_established"
    assert "quality_equivalence_not_established" in (
        ablation["cost_time_at_same_quality"]["reasons"]
    )
    assert snapshot is not None
    assert len(snapshot["cases"]) == 24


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
    assert "Wrote 24 neutral records" in capsys.readouterr().out
    payload = json.loads(records.read_text(encoding="utf-8"))
    observed = json.loads(sidecars.read_text(encoding="utf-8"))
    assert len(payload) == len(observed) == 24


def test_reference_runner_rejects_an_unknown_behavior():
    plan = read_json(_DEMO / "balanced_plan.json")
    scenario = read_json(_DEMO / "balanced_scenario.json")
    scenario["variants"]["B"]["failures"] = {"data-pit-leak-crosscheck": "not-a-behavior"}
    with pytest.raises(ValueError, match="Unknown reference behavior"):
        build_trials(plan, _SUITE, scenario)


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

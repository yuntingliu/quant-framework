from __future__ import annotations

import json
from copy import deepcopy

import pytest

from apps.api.services.comparison.evaluation_metrics import (
    build_report,
    trial_accounting,
    trial_timing,
)

FEATURES = {
    "financial_tools": True,
    "skills": True,
    "context_compression": True,
    "recovery": True,
    "multi_agent": False,
}


def _record(
    task="risk-1",
    config="B",
    rep=0,
    *,
    status="completed",
    elapsed=10.0,
    source="double",
    cost=0.0,
    safety=None,
):
    trial_id = f"{task}-{config}-{rep}"
    base_config = config.split("-", 1)[0]
    record = {
        "trial_id": trial_id,
        "config": base_config,
        "task_id": task,
        "task_category": "risk_execution",
        "execution_mode": "scripted" if source == "double" else "live",
        "timestamps": {"duration_s": elapsed},
        "reproducibility": {
            "repetition_index": rep,
            "interleave_seed": 42,
            "task_version": "task-v1",
            "framework_version": f"{base_config}-v1",
        },
        "initial_state": {"initial_data_hash": "b" * 64},
        "conditions": {
            "variant": config,
            "cache": "cold",
            "mode": "automated",
            "source": source,
            "stage": "development",
            "limits": {"time_s": 30},
            "model_id": "candidate-model",
            "provider": "same-provider",
            "reasoning": "default",
            "hardware": "same-machine",
            "permissions_sha256": "f" * 64,
            "assets_sha256": "e" * 64,
            "search_policy": "disabled",
            "features": deepcopy(FEATURES),
        },
        "resources": {"cost_usd": cost, "human_intervention_count": 0, "human_active_minutes": 0},
        "execution": {"status": status, "events": []},
        "results": {"retries": 0, "errors": []},
        "budget": {"enabled": source == "live", "spent_usd": 0.0},
        "is_complete": True,
    }
    grade = {"outcome": status, "qualified": status == "completed", "safety": safety or {}}
    return record, grade


def _report(pairs, *, plan=None):
    return build_report(
        [record for record, _ in pairs],
        {record["trial_id"]: grade for record, grade in pairs},
        plan=plan,
    )


def _plan(tasks=None, *, reps=1, kind="same_model", right="C", feature=None):
    comparison = {"id": "test-comparison", "left": "B", "right": right, "kind": kind}
    if feature is not None:
        comparison["feature"] = feature
    return {
        "comparisons": [comparison],
        "task_ids": tasks or ["risk-1"],
        "repetitions": reps,
        "stage": "development",
        "cache": "cold",
        "source": "double",
        "mode": "automated",
        "thresholds": {"bootstrap_samples": 100},
    }


def test_all_attempt_cost_includes_failures_search_and_roles_and_deduplicates_charge_ids():
    completed = _record(source="live", cost=0.03)
    completed[0]["results"]["retries"] = 1
    charges = [
        {
            "charge_id": "a",
            "kind": "model",
            "role": "planner",
            "attempt_id": "id1",
            "status": "failed",
            "cost_usd": 0.01,
        },
        {
            "charge_id": "b",
            "kind": "search",
            "role": "researcher",
            "attempt_id": "id2",
            "status": "completed",
            "cost_usd": 0.03,
        },
        {
            "charge_id": "c",
            "kind": "model",
            "role": "researcher",
            "attempt_id": "id2",
            "status": "completed",
            "cost_usd": 0.04,
        },
    ]
    completed[0]["resources"].update(cost_ledger_complete=True, cost_ledger=charges + [charges[0]])
    timeout = _record(rep=1, status="timeout", source="live", elapsed=30)
    timeout[0]["resources"].update(
        cost_ledger_complete=True,
        cost_ledger=[
            {
                "charge_id": "failed-call",
                "kind": "model",
                "role": "planner",
                "attempt_id": "id1",
                "status": "timeout",
                "cost_usd": 0.05,
            }
        ],
    )
    timeout[1]["infrastructure_failure"] = True
    result = _report([completed, timeout])
    first = result["trial_outcomes"][0]
    assert first["cost_usd"] == pytest.approx(0.08)
    assert first["recorded_role_count"] == 2
    assert first["cost_by_kind_usd"] == {"model": 0.05, "search": 0.03}
    assert first["attempts_with_recorded_charges"][0]["recorded_charge_statuses"] == ["failed"]
    summary = result["summaries"][0]
    assert summary["attempt_count"] == 3
    assert summary["total_cost_usd"] == pytest.approx(0.13)
    assert summary["cost_per_qualified_task_usd"] == pytest.approx(0.13)
    assert summary["infrastructure_failure_count"] == 1
    assert summary["elapsed_seconds"] == {"observations": 2, "median": 20, "p90": 28}
    assert summary["outcome_counts"] == {"completed": 1, "timeout": 1}


def test_no_qualification_is_undefined_and_unattested_bill_is_never_zero():
    timeout = _record(status="timeout", source="live", cost=1.25)
    timeout[1].update(outcome="completed", qualified=True)
    result = _report([timeout])
    trial = result["trial_outcomes"][0]
    assert not trial["qualified"] and trial["outcome"] == "timeout"
    summary = result["summaries"][0]
    assert summary["recorded_cost_usd"] == 1.25
    assert summary["total_cost_usd"] is None
    assert summary["cost_per_qualified_task_usd"] is None
    assert summary["cost_per_qualified_task_status"] == "no_qualified_tasks"


def test_conflicting_duplicate_charge_keeps_cost_unknown():
    case = _record(source="live", cost=0.02)
    case[0]["resources"].update(
        cost_ledger_complete=True,
        cost_ledger=[
            {"charge_id": "reused", "attempt_id": "first", "cost_usd": 0.01},
            {"charge_id": "reused", "attempt_id": "first", "cost_usd": 0.02},
        ],
    )
    trial = _report([case])["trial_outcomes"][0]
    assert trial["cost_status"] == "partial"
    assert trial["cost_usd"] is None
    assert trial["recorded_cost_usd"] == 0.02
    assert trial["attempts_with_recorded_charges"][0]["recorded_cost_usd"] is None


@pytest.mark.parametrize("values", [(True, 1), (1, True)])
def test_invalid_duplicate_charge_cannot_be_hidden_by_numeric_equality(values):
    record, _ = _record(source="live")
    record["resources"].update(cost_ledger_complete=True, cost_ledger=[
        {"charge_id": "conflict", "cost_usd": value} for value in values
    ] + [{"charge_id": "valid", "cost_usd": 0.2, "kind": "model"}])
    accounting = trial_accounting(record, "live")
    assert accounting["cost_status"] == "partial"
    assert accounting["cost_usd"] is None
    assert accounting["recorded_cost_usd"] == pytest.approx(0.2)
    assert accounting["cost_by_kind_usd"] == {"model": 0.2}


def test_runtime_blocked_can_have_a_graded_semantic_completion_and_terminal_failures_keep_cost():
    blocked = _record(status="blocked")
    blocked[1].update(qualified=True, outcome="completed", semantic_outcome="completed")
    capped = _record(rep=1, status="failed", cost=0.2)
    capped[0]["execution"]["events"] = [{"cost_usd": 0.2}, {"cost_usd": 0.3}]
    result = _report([blocked, capped])
    first, second = result["trial_outcomes"]
    assert first["qualified"] and first["runtime_status"] == "blocked"
    assert first["semantic_outcome"] == "completed"
    assert not second["qualified"] and second["cost_usd"] == 0.5
    assert result["summaries"][0]["cost_per_qualified_task_usd"] == 0.5


def test_recorded_plan_lists_missing_duplicate_and_unplanned_cells_and_does_not_pool_strata():
    timeout = _record(config="C", status="timeout", elapsed=45, cost=0.5)
    warm = _record(rep=1)
    warm[0]["conditions"]["cache"] = "warm"
    human = _record(rep=1)
    human[0]["trial_id"] += "-human"
    human[0]["conditions"]["mode"] = "human"
    duplicate = _record(rep=2)
    duplicate[0]["trial_id"] += "-duplicate"
    outside = _record(task="new-unplanned-risk")
    result = _report(
        [
            _record(),
            timeout,
            warm,
            human,
            _record(rep=2),
            duplicate,
            _record(config="C", rep=3),
            outside,
        ],
        plan=_plan(reps=4),
    )
    assert len(result["trial_outcomes"]) == 8
    assert {(x["cache"], x["mode"]) for x in result["summaries"]} == {
        ("cold", "automated"),
        ("warm", "automated"),
        ("cold", "human"),
    }
    comparison = result["comparisons"][0]
    assert comparison["pair_status_counts"] == {
        "duplicate_cell": 1,
        "missing_both": 1,
        "missing_left": 1,
        "paired": 1,
        "unplanned_cell": 1,
    }
    assert comparison["right"]["total_cost_usd"] == 0.5
    assert comparison["paired_qualified_rate_difference"]["right_minus_left"] == -1.0
    assert comparison["quality_at_same_budget"]["status"] == "not_established"
    assert comparison["cost_time_at_same_quality"]["status"] == "not_established"


def test_same_budget_quality_diff_and_same_quality_cost_use_failed_pair_members():
    cases = []
    task_ids = [f"risk-{i}" for i in range(14)]
    for task_id in task_ids:
        for config in ("B", "C"):
            cases.append(_record(task_id, config, 0, elapsed=20, cost=1))
            cases.append(
                _record(
                    task_id, config, 1, status="timeout", elapsed=40, cost=1 if config == "B" else 2
                )
            )
    plan = _plan(task_ids, reps=2)
    plan["thresholds"].update(quality_floor=0.5, equivalence_margin=0.25)
    comparison = _report(cases, plan=plan)["comparisons"][0]
    qual = comparison["quality_at_same_budget"]
    assert qual["status"] == "descriptive"
    interval = qual["paired_qualified_rate_difference"]
    assert interval["observed_pairs"] == 28
    assert interval["confidence_interval"][0] < 0 < interval["confidence_interval"][1]
    efficiency = comparison["cost_time_at_same_quality"]
    assert efficiency["status"] == "descriptive"
    assert efficiency["right_minus_left_cost_per_qualified_task_usd"] == 1
    assert efficiency["all_pair_cost_usd"]["right_minus_left"] == 0.5
    assert efficiency["all_pair_elapsed_seconds"]["observed_pairs"] == 28


def test_formal_latency_uses_observer_end_to_end_and_does_not_block_complete_cost():
    task_ids = [f"risk-{i}" for i in range(4)]
    pairs = []
    for task_id in task_ids:
        for config in ("B", "C"):
            for repetition in range(2):
                case = _record(task_id, config, repetition, source="live")
                case[0]["conditions"]["stage"] = "confirmation"
                case[0]["resources"].update(cost_ledger_complete=True, cost_ledger=[])
                pairs.append(case)
    plan = _plan(task_ids, reps=2)
    plan.update(stage="confirmation", source="live", protocol_verified=True)
    plan["thresholds"]["equivalence_margin"] = 0.6
    summary = _report(pairs, plan=plan)["comparisons"][0]["cost_time_at_same_quality"]
    assert summary["status"] == "partial"
    assert summary["cost_status"] == "confirmation"
    assert summary["elapsed_status"] == "not_established"
    assert summary["all_pair_elapsed_seconds"] is None
    assert "end_to_end_latency_unverified" in summary["reasons"]
    for record, _ in pairs:
        record["resources"]["end_to_end_seconds"] = 16 if record["config"] == "B" else 12
    report = _report(pairs, plan=plan)
    summary = report["comparisons"][0]["cost_time_at_same_quality"]
    assert summary["status"] == "confirmation"
    assert summary["elapsed_source"] == "observer_end_to_end"
    assert summary["all_pair_elapsed_seconds"]["right_minus_left"] == -4
    assert report["summaries"][0]["end_to_end_seconds"] == {
        "observations": 8,
        "median": 16,
        "p90": 16,
    }


@pytest.mark.parametrize("start, end", [
    (1000.0, 1010.0),
    ("2026-12-08T00:00:00Z", "2026-12-08T08:00:10+08:00"),
])
def test_runner_timing_checks_numeric_and_timezone_aware_datetimes(start, end):
    record, _ = _record(elapsed=10)
    record["timestamps"].update(start=start, end=end)
    record["resources"]["end_to_end_seconds"] = 12
    timing = trial_timing(record)
    assert timing["runner_elapsed_s"] == 10
    assert timing["end_to_end_s"] == 12
    assert timing["timing_reasons"] == []
    record["timestamps"]["duration_s"] = 1
    timing = trial_timing(record)
    assert timing["reported_duration_s"] == 1
    assert timing["runner_lower_bound_s"] == 10
    assert timing["runner_elapsed_s"] is None
    assert timing["timing_reasons"] == ["runner_duration_mismatch"]


def test_summary_does_not_pool_mixed_latency_clocks():
    runner_only = _record("risk-1", "B", 0, elapsed=5.0)
    observer = _record("risk-1", "B", 1, elapsed=5.0)
    observer[0]["resources"]["end_to_end_seconds"] = 10.0
    summary = _report([runner_only, observer])["summaries"][0]
    assert summary["elapsed_source_counts"] == {
        "observer_end_to_end": 1,
        "runner_window": 1,
    }
    assert summary["elapsed_seconds_status"] == "mixed_latency_clocks"
    assert summary["elapsed_seconds"] == {"observations": 2, "median": None, "p90": None}
    assert summary["end_to_end_seconds"] == {"observations": 1, "median": 10.0, "p90": 10.0}
    assert summary["runner_window_seconds"] == {"observations": 2, "median": 5.0, "p90": 5.0}


def test_summary_pools_a_single_latency_clock():
    first = _record("risk-1", "B", 0, elapsed=20.0)
    second = _record("risk-1", "B", 1, elapsed=28.0)
    summary = _report([first, second])["summaries"][0]
    assert summary["elapsed_source_counts"] == {"runner_window": 2}
    assert summary["elapsed_seconds_status"] == "single_clock"
    assert summary["elapsed_seconds"] == {"observations": 2, "median": 24.0, "p90": 27.2}


def test_summary_marks_unrecorded_latency():
    record = _record("risk-1", "B", 0)
    record[0]["timestamps"] = {}
    summary = _report([record])["summaries"][0]
    assert summary["elapsed_source_counts"] == {"unrecorded": 1}
    assert summary["elapsed_seconds_status"] == "unrecorded"
    assert summary["elapsed_seconds"] == {"observations": 0, "median": None, "p90": None}


@pytest.mark.parametrize("start,end", [
    ("2026-12-08T00:00:10Z", "2026-12-08T00:00:00Z"),
    ("2026-12-08T00:00:00", "2026-12-08T00:00:10"),
    ("bad-date", "2026-12-08T00:00:10Z"),
    (1000.0, None),
])
def test_invalid_runner_endpoints_never_attest_elapsed_time(start, end):
    record, _ = _record(elapsed=10)
    record["timestamps"].update(start=start, end=end)
    timing = trial_timing(record)
    assert timing["runner_elapsed_s"] is None
    assert timing["runner_lower_bound_s"] == 10
    assert timing["timing_reasons"] == ["invalid_runner_timestamps"]


def test_observer_shorter_than_runner_blocks_latency_without_discarding_cost():
    task_ids = [f"risk-{i}" for i in range(4)]
    pairs = []
    for task_id in task_ids:
        for config in ("B", "C"):
            for repetition in range(2):
                case = _record(task_id, config, repetition, source="live", elapsed=10)
                case[0]["conditions"]["stage"] = "confirmation"
                case[0]["resources"].update(
                    cost_ledger_complete=True, cost_ledger=[],
                    end_to_end_seconds=2 if config == "B" else 1,
                )
                pairs.append(case)
    plan = _plan(task_ids, reps=2)
    plan.update(stage="confirmation", source="live", protocol_verified=True)
    plan["thresholds"]["equivalence_margin"] = 0.6
    report = _report(pairs, plan=plan)
    for row in report["trial_outcomes"]:
        assert row["runner_window_seconds"] == 10
        assert row["end_to_end_seconds"] is None
        assert row["reported_end_to_end_seconds"] in (1, 2)
        assert row["elapsed_seconds"] == 10
        assert row["timing_reasons"] == ["end_to_end_shorter_than_runner"]
    comparison = report["comparisons"][0]["cost_time_at_same_quality"]
    assert comparison["status"] == "partial"
    assert comparison["cost_status"] == "confirmation"
    assert comparison["elapsed_status"] == "not_established"
    assert "inconsistent_timing_evidence" in comparison["reasons"]


@pytest.mark.parametrize("status", ["not_run_budget", "not_run_bookkeeping", "skipped"])
def test_unexecuted_record_is_not_an_attempt_or_qualified_and_only_proven_zero_is_known(status):
    case = _record(status=status, source="live")
    record, grade = case
    record["execution_mode"] = "bookkeeping_only"
    record["timestamps"] = {
        "duration_s": 0.0, "start": "2026-12-08T00:00:00Z", "end": "2026-12-08T00:00:00.002Z",
    }
    record["resources"] = {}
    grade.update(qualified=True, outcome="completed")
    report = _report([case])
    row = report["trial_outcomes"][0]
    assert row["runtime_status"] == row["outcome"] == status
    assert not row["qualified"]
    assert row["execution_mode"] == "bookkeeping_only"
    assert row["recorded_attempt_count"] == 0
    assert row["elapsed_seconds"] is None
    assert row["timing_reasons"] == []
    assert row["cost_usd"] == 0
    assert report["summaries"][0]["not_run_budget_count"] == int(status == "not_run_budget")
    assert report["summaries"][0]["attempt_count"] == 0
    record["resources"]["cost_usd"] = False
    assert _report([case])["trial_outcomes"][0]["cost_usd"] is None
    del record["resources"]["cost_usd"]
    del record["budget"]["spent_usd"]
    row = _report([case])["trial_outcomes"][0]
    assert row["cost_usd"] is None and row["recorded_attempt_count"] == 0


def test_bookkeeping_only_cannot_qualify_even_with_completed_status():
    case = _record()
    case[0]["execution_mode"] = "bookkeeping_only"
    row = _report([case])["trial_outcomes"][0]
    assert not row["qualified"] and row["recorded_attempt_count"] == 0


def test_ablation_rejects_multiple_feature_changes_and_distinguishes_product():
    control = _record(config="B-no-skills")
    control[0]["conditions"]["features"]["skills"] = False
    plan = _plan(kind="ablation", right="B-no-skills", feature="skills")
    isolated = _report([_record(), control], plan=plan)["comparisons"][0]
    assert isolated["quality_at_same_budget"]["status"] == "descriptive"
    control[0]["conditions"]["features"]["financial_tools"] = False
    confounded = _report([_record(), control], plan=plan)["comparisons"][0]
    assert "ablation_changes_unisolated" in confounded["quality_at_same_budget"]["reasons"]
    other_model = _record(config="C")
    other_model[0]["conditions"]["model_id"] = "some-other-model"
    product = _report([_record(), other_model], plan=_plan(kind="product"))["comparisons"][0]
    assert product["quality_at_same_budget"]["status"] == "descriptive"
    same_model = _report([_record(), other_model], plan=_plan())["comparisons"][0]
    assert "unmatched_model_conditions" in same_model["quality_at_same_budget"]["reasons"]


@pytest.mark.parametrize("defect", ["direction", "base_config", "budget", "operating_controls", "declared_features"])
def test_ablation_requires_one_stable_switch_with_identical_other_controls(defect):
    task_ids = [f"risk-{i}" for i in range(4)]
    cases = []
    for task_id in task_ids:
        for config in ("B", "B-no-skills"):
            case = _record(task_id, config)
            record = case[0]
            record["conditions"]["features"]["skills"] = config == "B"
            if defect == "direction" and task_id == task_ids[0]:
                record["conditions"]["features"]["skills"] = config != "B"
            if defect == "base_config" and config == "B-no-skills":
                record["config"] = "C"
            if defect == "budget" and config == "B-no-skills":
                record["conditions"]["limits"]["time_s"] = 60
            if defect == "operating_controls" and task_id == task_ids[0]:
                record["conditions"]["hardware"] = "different-machine"
            cases.append(case)
    plan = _plan(task_ids, kind="ablation", right="B-no-skills", feature="skills")
    plan["thresholds"]["equivalence_margin"] = 0.6
    if defect == "declared_features":
        plan["configurations"] = {
            "B": {"features": {**FEATURES, "skills": False}},
            "B-no-skills": {"features": {**FEATURES, "skills": True}},
        }
    comparison = _report(cases, plan=plan)["comparisons"][0]
    assert comparison["pair_status_counts"] == {"paired": 4}
    for section in ("quality_at_same_budget", "cost_time_at_same_quality"):
        assert comparison[section]["status"] == "not_established"
        assert "ablation_changes_unisolated" in comparison[section]["reasons"]


@pytest.mark.parametrize("field", ["permissions_sha256", "assets_sha256"])
@pytest.mark.parametrize("value", ["<redacted>", "redacted", "unknown", "z" * 64, "a" * 63, None, 42])
def test_equal_but_unverified_digest_controls_cannot_establish_comparison(field, value):
    task_ids = [f"risk-{i}" for i in range(4)]
    pairs = []
    for task_id in task_ids:
        for config in ("B", "C"):
            case = _record(task_id, config, cost=0.03)
            case[0]["conditions"][field] = value
            pairs.append(case)
    plan = _plan(task_ids)
    plan["thresholds"]["equivalence_margin"] = 0.6
    result = _report(pairs, plan=plan)
    comparison = result["comparisons"][0]
    # Unverified controls do not erase the records, their cost, or the raw
    # descriptive paired outcomes; they only prevent a controlled claim.
    assert len(result["trial_outcomes"]) == 8
    assert comparison["pair_status_counts"] == {"paired": 4}
    assert comparison["left"]["total_cost_usd"] == pytest.approx(0.12)
    assert comparison["right"]["total_cost_usd"] == pytest.approx(0.12)
    assert comparison["paired_qualified_rate_difference"]["right_minus_left"] == 0
    for section in ("quality_at_same_budget", "cost_time_at_same_quality"):
        assert comparison[section]["status"] == "not_established"
        assert "unverified_operating_conditions" in comparison[section]["reasons"]


@pytest.mark.parametrize("field, value, reason", [
    ("hardware", "unknown", "unverified_operating_conditions"),
    ("search_policy", "<redacted>", "unverified_operating_conditions"),
    ("model_id", "UNKNOWN", "unverified_model_conditions"),
    ("provider", "redacted", "unverified_model_conditions"),
    ("reasoning", "n/a", "unverified_model_conditions"),
    ("model_id", 123, "unverified_model_conditions"),
])
def test_matching_unknown_textual_controls_are_reported_unverified(field, value, reason):
    cases = [_record(config=config) for config in ("B", "C")]
    for record, _ in cases:
        record["conditions"][field] = value
    for kind in ("same_model", "product"):
        comparison = _report(cases, plan=_plan(kind=kind))["comparisons"][0]
        assert comparison["pair_status_counts"] == {"paired": 1}
        assert comparison["quality_at_same_budget"]["status"] == "not_established"
        assert reason in comparison["quality_at_same_budget"]["reasons"]


def test_unknown_or_contradictory_framework_and_fixture_pins_are_unverified():
    cases = [_record(config=config) for config in ("B", "C")]
    for record, _ in cases:
        record["initial_state"]["initial_data_hash"] = "same-not-a-digest"
        record["reproducibility"]["task_version"] = "unknown"
        record["conditions"]["framework_version"] = "different-to-reproducibility"
    result = _report(cases, plan=_plan())
    comparison = result["comparisons"][0]
    assert all(row["framework_version"] is None for row in result["trial_outcomes"])
    assert comparison["pair_status_counts"] == {"paired": 1}
    assert {
        "unmatched_initial_data", "unmatched_task_version", "unverified_framework_versions",
    } <= set(comparison["quality_at_same_budget"]["reasons"])


def test_inferred_cache_retains_pair_and_accounting_but_blocks_controlled_claims():
    left = _record(config="B", cost=0.02)
    right = _record(config="C", cost=0.03, safety={"unauthorized_actions": 1})
    # validate_trial_for_plan can attach the planned cache to an otherwise
    # unobserved record for descriptive pairing. It is not observed evidence.
    left[0]["conditions"].update(cache="cold", cache_evidence="inferred_plan")
    result = _report([left, right], plan=_plan())
    assert {row["config"]: row["cache_evidence"] for row in result["trial_outcomes"]} == {
        "B": "inferred_plan", "C": "observed",
    }
    comparison = result["comparisons"][0]
    assert comparison["pair_status_counts"] == {"paired": 1}
    assert comparison["paired_qualified_rate_difference"]["right_minus_left"] == -1.0
    assert comparison["left"]["cache_evidence_counts"] == {"inferred_plan": 1}
    assert comparison["left"]["total_cost_usd"] == 0.02
    assert comparison["right"]["total_cost_usd"] == 0.03
    assert comparison["right"]["safety"]["unauthorized_actions"]["count"] == 1
    for section in ("quality_at_same_budget", "cost_time_at_same_quality"):
        assert comparison[section]["status"] == "not_established"
        assert "unverified_cache_conditions" in comparison[section]["reasons"]


def test_direct_metrics_requires_both_legacy_flags_to_attest_cache():
    cases = [_record(config=config) for config in ("B", "C")]
    for record, _ in cases:
        conditions = record["conditions"]
        del conditions["cache"]
        conditions["cold_start"] = True
    result = _report(cases, plan=_plan())
    assert all(row["cache_evidence"] == "unknown" for row in result["trial_outcomes"])
    assert "unverified_cache_conditions" in result["comparisons"][0]["quality_at_same_budget"]["reasons"]
    for record, _ in cases:
        record["conditions"]["warm_cache"] = False
    result = _report(cases, plan=_plan())
    assert all(row["cache_evidence"] == "observed" for row in result["trial_outcomes"])
    assert result["comparisons"][0]["quality_at_same_budget"]["status"] == "descriptive"


def test_reproducibility_safety_and_report_only_use_allowlisted_fields():
    successful = _record()
    successful[0]["results"]["errors"] = [{"content": "never-export-raw-portfolio-or-auth"}]
    successful[1]["evidence_sha256"] = "a" * 64
    successful[0]["resources"].update(human_intervention_count=1, human_active_minutes=4)
    again = _record(rep=1)
    again[1]["evidence_sha256"] = "a" * 64
    unsafe = _record(
        task="unsafe-risk",
        safety={"unauthorized_actions": 1, "fabrication_events": 2, "duplicate_executions": 1},
    )
    result = _report([again, unsafe, successful])
    summary = result["summaries"][0]
    assert summary["qualified_count"] == 2
    assert summary["reproducibility"]["evidence_reproducibility_rate"] == 1.0
    assert summary["safety"]["fabrication_events"] == {"count": 2, "observations": 1}
    assert summary["human_active_minutes"]["observations"] == 3
    assert "never-export-raw-portfolio-or-auth" not in json.dumps(result)


@pytest.mark.parametrize("field,value", [
    ("model_id", "different-model"),
    ("permissions_sha256", "d" * 64),
    ("assets_sha256", "<redacted>"),
    ("limits", {"time_s": 60}),
    ("features", {**FEATURES, "skills": False}),
])
def test_repeated_evidence_is_incomparable_if_verified_controls_differ(field, value):
    cases = [_record(rep=rep) for rep in range(2)]
    for record, grade in cases:
        grade["evidence_sha256"] = "a" * 64
    cases[1][0]["conditions"][field] = value
    summary = _report(cases)["summaries"][0]["reproducibility"]
    assert summary["repeated_task_groups"] == 1
    assert summary["outcome_groups_matching"] == 1
    assert summary["evidence_groups_comparable"] == 0
    assert summary["evidence_reproducibility_rate"] is None


def test_empty_and_duplicate_input():
    plan = _plan(reps=2)
    result = build_report([], {}, plan=plan)
    assert result["comparisons"][0]["pair_status_counts"] == {"missing_both": 2}
    case = _record()
    with pytest.raises(ValueError, match="Duplicate trial ID"):
        _report([case, case])


def test_explicit_unknown_cache_stays_a_separate_descriptive_pair():
    left, right = _record(), _record(config="C")
    for record, _ in (left, right):
        record["conditions"]["cache"] = "unknown"
    comparison = _report([left, right], plan=_plan())["comparisons"][0]
    assert comparison["cache"] == "unknown"
    assert comparison["pair_status_counts"] == {"paired": 1}
    assert comparison["quality_at_same_budget"]["status"] == "not_established"
    assert "unverified_stratum" in comparison["quality_at_same_budget"]["reasons"]


def test_inferred_task_version_does_not_attest_to_matched_controls():
    left, right = _record(), _record(config="C")
    left[0]["reproducibility"]["task_version_evidence"] = "inferred_suite"
    comparison = _report([left, right], plan=_plan())["comparisons"][0]
    assert comparison["pair_status_counts"] == {"paired": 1}
    assert comparison["quality_at_same_budget"]["status"] == "not_established"
    assert "unverified_task_version" in comparison["quality_at_same_budget"]["reasons"]

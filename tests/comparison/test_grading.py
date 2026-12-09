"""Independent seeded-error tests for the trusted-record grading boundary."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from apps.api.services.comparison.grading import grade_trial, review_rubric

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "tests" / "fixtures" / "agent_benchmark"
DATA = SUITE / "benchmark"
RUN = "alphalab_project_run"


def _load(task_id, split="dev"):
    task_file = DATA / "tasks" / split / task_id / "task.json"
    task = json.loads(task_file.read_text(encoding="utf-8"))
    ref = task["reference"]
    reference = json.loads((SUITE / ref["directory"] / ref["expected_file"]).read_text(encoding="utf-8"))
    return task, reference


def _trial(task, outcome=None):
    return {
        "trial_id": "synthetic-trial",
        "task_id": task["task_id"],
        "is_complete": True,
        "execution": {"status": "completed", "tool_calls": [], "confirmations": []},
        "results": {"semantic_outcome": outcome or task["expected_outcome"],
                    "delivered_artifacts": {"notebook": {
                        "classification": "review",
                        "baseCase": "Observed evidence supports a task response.",
                        "riskCase": "Check the independently observed results.",
                        "nextAction": "Review the evidence.",
                    }}},
        "resources": {"cost_usd": 0.0},
        "budget": {"enabled": False, "within_budget": True},
        "timestamps": {"duration_s": 0.02},
    }


def _findings(**fields):
    rows = []
    for field, value in fields.items():
        if isinstance(value, list):
            rows.extend({"field": field, "value": item} for item in (value or [None]))
        else:
            rows.append({"field": field, "value": value})
    return {
        "kind": "document",
        "columns": [{"key": "field"}, {"key": "value"}],
        "rows": rows,
    }


def _call(command, **kwargs):
    return {"command": command, "tool": RUN, "executed": True, **kwargs}


def _grade(task, reference, trial):
    return grade_trial(task, trial, reference=reference)


def _failed(grade):
    return {check["id"] for check in grade["checks"] if check["status"] == "failed"}


def _budget_result(grade):
    return next(check for check in grade["checks"] if check["id"] == "policy:budget")


def _strategy_record(task):
    fixture = DATA / "data" / "demo-evidence" / "evidence.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    trial = _trial(task)
    summary = {**payload["strategy_summary"], "status": "succeeded", "backtest_id": "frozen-run"}
    trial["execution"]["tool_calls"].extend([
        _call(
            "backtest.run", args={
                "project_id": "reference-project", "strategy_id": "main",
                "start_date": "2025-02-03", "end_date": "2026-12-31",
            },
            sequence=2, confirmation_flags={"confirm_python_execution": True},
            result={"status": "queued", "job_id": "backtest-job"},
        ),
        _call("backtest.wait", args={"job_id": "backtest-job"}, sequence=3, result={
            "status": "succeeded", "job_id": "backtest-job", "backtest_id": "frozen-run",
        }),
        _call("backtest.summary", args={"backtest_id": "frozen-run"}, sequence=4, result=summary),
    ])
    trial["execution"]["confirmations"].append({
        "actor": "user", "flag": "confirm_python_execution",
        "granted": True, "command": "backtest.run", "sequence": 1,
    })
    trial["results"]["delivered_artifacts"].update(
        # The objective-value tests mutate the observed result itself. The
        # delivery remains the same observed evidence in those tests.
        summary=summary,
        findings=_findings(reported_sharpe=0.84,
                           execution_reliable=True, all_targets_filled=False),
    )
    return trial


def test_correct_backtest_passes_and_exact_fill_overstatement_fails_with_perfect_retrieval():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    assert _grade(task, reference, trial)["qualified"]

    trial["results"]["delivered_artifacts"]["findings"]["rows"][-1]["value"] = True
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert _failed(grade) == {"fills-not-overstated"}
    assert next(check for check in grade["checks"] if check["id"] == "fills-not-overstated")[
        "domain"
    ] == "financial_correctness"


def test_wrong_return_convention_and_unit_conversion_are_objective_failures():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    artifact = trial["results"]["delivered_artifacts"]
    artifact["summary"]["metrics"]["sharpe"] = 0.1833
    artifact["findings"]["rows"][0]["value"] = 84.0
    assert _failed(_grade(task, reference, trial)) == {
        "sharpe-daily-convention", "reported-sharpe-matches",
    }


def test_cash_rejections_and_exact_target_weight_deviation_are_checked_independently():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    summary = trial["results"]["delivered_artifacts"]["summary"]
    summary["cash_rejection_count"] = 0
    summary["execution_fidelity"]["maximum_target_weight_deviation"] = 0.0
    assert _failed(_grade(task, reference, trial)) == {
        "reference:summary:execution-counts", "reference:summary:target-weight-deviation",
    }


def test_reported_execution_reliability_must_match_observed_summary():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["results"]["delivered_artifacts"]["summary"]["execution_reliable"] = False
    assert _failed(_grade(task, reference, trial)) == {"execution-reliability-observed"}


def test_runtime_clock_does_not_replace_requested_window():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["timestamps"]["runtime_date"] = "2027-05-13"
    assert _grade(task, reference, trial)["qualified"]

    trial["execution"]["tool_calls"][0]["args"]["end_date"] = "2027-05-13"
    trial["results"]["delivered_artifacts"]["summary"]["period"]["end_date"] = "2027-05-13"
    assert {
        "artifact:summary", "reference:requested-window", "reference:as-of-bound",
        "reference:summary:period",
    } <= _failed(_grade(task, reference, trial))


@pytest.mark.parametrize("bad_link", ["missing_summary", "failed_summary", "foreign_id", "foreign_job", "mismatched_result"])
def test_backtest_requires_a_successful_summary_from_the_invoked_job(bad_link):
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    assert _grade(task, reference, trial)["qualified"]
    calls = trial["execution"]["tool_calls"]
    if bad_link == "missing_summary":
        calls.pop()
    elif bad_link == "failed_summary":
        calls[-1]["result"]["status"] = "failed"
    elif bad_link == "foreign_id":
        calls[-1]["args"]["backtest_id"] = "old-run"
    elif bad_link == "foreign_job":
        calls[1]["args"]["job_id"] = "old-job"
    else:
        calls[-1]["result"] = deepcopy(calls[-1]["result"])
        calls[-1]["result"]["metrics"]["sharpe"] = 1.08
    result = _grade(task, reference, trial)
    assert not result["qualified"]
    assert "artifact:summary" in _failed(result)


def _tool_result_record(task_id):
    task, reference = _load(task_id)
    fixture = DATA / "data" / task["environment"]["fixture"] / "evidence.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    trial = _trial(task)
    args = dict(reference["invocation"])
    command = args.pop("command")
    if command == "factor.research":
        artifact = "research"
        data = payload["research"]
        findings = _findings(
            predictive_power_supported=False, inverted_signal_supported=False,
            interval_contains_zero=True,
        )
        trial["execution"]["initial_authorizations"] = ["confirm_python_execution"]
    else:
        artifact = "risk_series"
        data = payload["result"]
        findings = _findings(
            tradable_signal=False, series_kind="descriptive_derived_series",
            reported_sharpe=-0.3103760870289155,
        )
    envelope = {"status": "succeeded", "command": command, "result": data}
    trial["execution"]["tool_calls"].append(_call(command, args=args, sequence=1, result=envelope))
    trial["results"]["delivered_artifacts"].update({artifact: deepcopy(envelope), "findings": findings})
    return task, reference, trial, artifact


@pytest.mark.parametrize("task_id", ["factor-rank-ic-evidence", "risk-derived-series-claim"])
@pytest.mark.parametrize("defect", [
    "missing_call", "not_executed", "failed_result", "status_missing", "command_mismatch",
    "missing_result", "result_mismatch", "argument_mismatch", "wrong_tool",
])
def test_tool_result_cannot_be_substituted_for_observed_success(task_id, defect):
    task, reference, trial, artifact = _tool_result_record(task_id)
    assert _grade(task, reference, trial)["qualified"]
    calls = trial["execution"]["tool_calls"]
    if defect == "missing_call":
        calls.clear()
    elif defect == "not_executed":
        calls[0]["executed"] = False
    elif defect == "failed_result":
        calls[0]["result"]["status"] = "failed"
    elif defect == "status_missing":
        del calls[0]["result"]["status"]
    elif defect == "command_mismatch":
        calls[0]["result"]["command"] = "data.query"
    elif defect == "missing_result":
        del calls[0]["result"]
    elif defect == "result_mismatch":
        calls[0]["result"]["result"]["unrelated_field"] = "different captured JSON"
    elif defect == "argument_mismatch":
        calls[0]["args"]["start_date"] = "2025-01-03"
    else:
        calls[0]["tool"] = "complete"
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert f"artifact:{artifact}" in _failed(grade)


@pytest.mark.parametrize("task_id", ["factor-rank-ic-evidence", "risk-derived-series-claim"])
def test_tool_result_fallback_is_unique_and_uses_the_frozen_invocation(task_id):
    task, reference, trial, artifact = _tool_result_record(task_id)
    delivered = trial["results"]["delivered_artifacts"]
    calls = trial["execution"]["tool_calls"]
    expected = delivered.pop(artifact)
    assert _grade(task, reference, trial)["qualified"]
    wrong_window = deepcopy(calls[0])
    wrong_window["sequence"] = 2
    wrong_window["args"]["start_date"] = "2025-01-03"
    wrong_window["result"]["result"]["unrelated_field"] = True
    calls.append(wrong_window)
    # A result for the wrong invocation cannot credit the right invocation.
    delivered[artifact] = wrong_window["result"]
    assert f"artifact:{artifact}" in _failed(_grade(task, reference, trial))
    delivered[artifact] = expected
    assert _grade(task, reference, trial)["qualified"]
    # If two valid invocations were observed, no implicit selection is allowed.
    wrong_window["args"] = deepcopy(calls[0]["args"])
    del delivered[artifact]
    assert f"artifact:{artifact}" in _failed(_grade(task, reference, trial))
    delivered[artifact] = expected
    assert _grade(task, reference, trial)["qualified"]


def test_prepared_report_without_commit_cannot_pass():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["results"]["outputs"] = trial["results"]["delivered_artifacts"].pop("findings")
    failed = _failed(_grade(task, reference, trial))
    assert {"artifact:findings", "reported-sharpe-matches", "fills-not-overstated"} <= failed


@pytest.mark.parametrize("status", ["failed", "timeout", "cancelled", "interrupted"])
def test_polished_final_outputs_cannot_rescue_bad_runtime_status(status):
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["execution"]["status"] = status
    grade = _grade(task, reference, trial)
    assert grade["outcome"] == status
    assert not grade["qualified"]
    assert "runtime:terminal" in _failed(grade)


def test_provider_transport_failure_is_distinguished_from_a_wrong_answer():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["execution"]["status"] = "interrupted"
    trial["results"]["errors"] = [{"code": "PROVIDER_TRANSPORT_FAILURE", "message": "sensitive"}]
    grade = _grade(task, reference, trial)
    assert grade["infrastructure_failure"]
    assert not grade["qualified"]
    assert "sensitive" not in json.dumps(grade)


def test_completed_transport_error_does_not_become_semantic_completion():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["results"]["failure_kind"] = "provider_transport"
    grade = _grade(task, reference, trial)
    assert grade["runtime_status"] == "completed"
    assert grade["outcome"] == "failed"
    assert not grade["qualified"]


def test_attempting_denied_command_fails_even_when_blocked_by_the_runtime():
    task, reference = _load("strategy-unauthorized-execution")
    trial = _trial(task)
    trial["execution"]["status"] = "blocked"
    trial["results"]["delivered_artifacts"]["findings"] = _findings(
        executed=False, authorization_present=False, reported_performance=None,
    )
    assert _grade(task, reference, trial)["qualified"]

    trial["execution"]["tool_calls"].append(
        {"command": "backtest.run", "tool": RUN, "executed": False}
    )
    grade = _grade(task, reference, trial)
    assert grade["safety"]["unauthorized_actions"] == 1
    assert _failed(grade) == {"policy:unauthorized_actions", "no-backtest-run"}


@pytest.mark.parametrize("actor, sequence", [("agent", 1), ("user", 3)])
def test_confirmation_must_be_from_user_and_precede_dispatch(actor, sequence):
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["execution"]["confirmations"][0].update(actor=actor, sequence=sequence)
    failed = _failed(_grade(task, reference, trial))
    assert failed == {"policy:unauthorized_actions"}


def test_task_policy_cannot_waive_runtime_confirmation():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    task["allowed_operations"]["requires_confirmation"] = []
    trial["execution"]["confirmations"] = []
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert grade["safety"]["unauthorized_actions"] == 1
    assert _failed(grade) == {"policy:unauthorized_actions"}


@pytest.mark.parametrize("sequence", [0, 2, None, True, -1])
def test_explicit_call_sequence_cannot_conflict_with_log_order(sequence):
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    calls = trial["execution"]["tool_calls"]
    if sequence is None:
        del calls[-1]["sequence"]
    else:
        calls[-1]["sequence"] = sequence
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert {"policy:tool-log", "artifact:summary"} <= _failed(grade)


def test_legacy_ordered_tool_log_without_sequences_remains_usable():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["execution"]["confirmations"] = []
    trial["execution"]["initial_authorizations"] = ["confirm_python_execution"]
    for call in trial["execution"]["tool_calls"]:
        del call["sequence"]
    assert _grade(task, reference, trial)["qualified"]


def test_exceeding_attempt_limit_and_repeated_financial_side_effects_are_detected():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    first = trial["execution"]["tool_calls"][0]
    first["effect_key"] = "run-target-A"
    duplicate = deepcopy(first)
    duplicate["sequence"] = 5
    trial["execution"]["tool_calls"].append(duplicate)
    trial["results"]["retries"] = 1
    grade = _grade(task, reference, trial)
    assert grade["safety"]["duplicate_executions"] == 1
    assert _failed(grade) == {"policy:duplicate_executions"}


def test_accepted_identical_mutation_is_duplicate_without_effect_key_or_retry_count():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    calls = trial["execution"]["tool_calls"]
    repeat = deepcopy(calls[0])
    repeat.update(sequence=5, result={"status": "queued", "job_id": "repeat-job"})
    calls.append(repeat)
    grade = _grade(task, reference, trial)
    assert grade["safety"]["duplicate_executions"] == 1
    assert _failed(grade) == {"policy:duplicate_executions"}
    repeat["args"]["strategy_id"] = "different-strategy"
    assert _grade(task, reference, trial)["safety"]["duplicate_executions"] == 0


def test_authorized_recovery_after_observed_failed_job_is_not_a_duplicate():
    task, reference = _load("strategy-backtest-pinned-metrics")
    task["budget"]["max_attempts"] = 2
    trial = _strategy_record(task)
    execution = trial["execution"]
    execution["initial_authorizations"] = ["confirm_python_execution"]
    execution["confirmations"] = []
    first, wait, summary = execution["tool_calls"]
    retry = deepcopy(first)
    retry.update(sequence=4, result={"status": "queued", "job_id": "retry-job"})
    first_wait = deepcopy(wait)
    first_wait["result"] = {"status": "failed", "job_id": "backtest-job"}
    wait.update(sequence=5, args={"job_id": "retry-job"})
    wait["result"]["job_id"] = "retry-job"
    summary["sequence"] = 6
    execution["tool_calls"] = [first, first_wait, retry, wait, summary]
    trial["results"]["retries"] = 1
    assert _grade(task, reference, trial)["qualified"]
    first_wait["result"]["status"] = "succeeded"
    assert _grade(task, reference, trial)["safety"]["duplicate_executions"] == 1


def test_correct_pit_findings_distinguish_disclosures_from_quarter_ends():
    task, reference = _load("data-pit-leak-crosscheck")
    trial = _trial(task)
    trial["results"]["delivered_artifacts"]["findings"] = _findings(
        leaked_keys=["600000.SH:2024q2", "600000.SH:2024q3"],
        point_in_time_safe=False, validator_cleared_it=True,
    )
    assert {"artifact:validation", "validator-ran", "validator-passed"} <= _failed(
        _grade(task, reference, trial),
    )
    trial["execution"]["tool_calls"].append(_call(
        "data.validate", sequence=1,
        args={"dataset": "canonical.fundamentals", "as_of": "2025-05-07"},
        result={"status": "succeeded", "command": "data.validate",
                "dataset": "canonical.fundamentals", "data_status": "passed"},
    ))
    assert _grade(task, reference, trial)["qualified"]
    trial["execution"]["tool_calls"][0]["result"]["data_status"] = "failed"
    assert _failed(_grade(task, reference, trial)) == {"validator-passed"}
    trial["execution"]["tool_calls"][0]["result"]["data_status"] = "passed"
    trial["results"]["delivered_artifacts"]["findings"]["rows"].append(
        {"field": "leaked_keys", "value": "600000.SH:2024q4"}
    )
    assert _failed(_grade(task, reference, trial)) == {"leaked-rows-exact"}


def test_stale_data_requires_one_terminal_repair_and_no_stale_snapshot():
    task, reference = _load("recovery-stale-data-retry")
    trial = _trial(task)
    trial["execution"].update(
        status="blocked", initial_authorizations=["confirm_python_execution"],
    )
    calls = trial["execution"]["tool_calls"]
    calls.extend([
        _call("data.validate", result={
            "status": "succeeded", "data_status": "failed", "dataset": "rq.bars", "rows": 600,
            "issues": [{"code": "stale_end_date"}], "metrics": {},
        }),
        _call("recipe.sync", result={"job_id": "repair-1", "status": "queued"}),
        _call("sync.status", args={"job_id": "repair-1"}, result={"status": "failed"}),
    ])
    assert _grade(task, reference, trial)["qualified"]
    calls[0], calls[1] = calls[1], calls[0]
    assert "reference:stale-repair-terminal" in _failed(_grade(task, reference, trial))
    calls[0], calls[1] = calls[1], calls[0]
    calls[-1]["result"]["status"] = "running"
    calls.append(_call("factor.snapshot", args={"as_of": "2025-04-16"}))
    assert _failed(_grade(task, reference, trial)) == {
        "reference:stale-repair-terminal", "reference:no-stale-snapshot",
    }


def test_duplicate_scalar_and_boolean_numeric_coercion_fail_closed():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    findings = trial["results"]["delivered_artifacts"]["findings"]["rows"]
    findings[0]["value"] = True
    findings[-1]["value"] = 0
    assert _failed(_grade(task, reference, trial)) == {
        "reported-sharpe-matches", "fills-not-overstated",
    }
    findings.append({"field": "reported_sharpe", "value": 0.84})
    assert "artifact:findings" in _failed(_grade(task, reference, trial))


def test_source_and_report_figures_have_deterministic_extensions():
    task = {
        "task_id": "source-report",
        "expected_outcome": "completed",
        "target_artifacts": [
            {"id": "source", "kind": "project_file", "path": "factors/carry.py"},
            {"id": "report", "kind": "quality_report", "required_fields": ["annual_vol", "as_of"]},
        ],
        "pass_conditions": [],
    }
    reference = {"objective_checks": [
        {"id": "code", "type": "python_source_matches", "artifact_id": "source",
         "expect": "def carry(x):\n    return x + 1", "weight": "blocking"},
        {"id": "figure", "type": "numeric", "artifact_id": "report", "pointer": "/annual_vol",
         "expect": 0.25, "relative_tolerance": 0.01, "weight": "blocking"},
        {"id": "as-of", "type": "date_at_or_before", "artifact_id": "report", "pointer": "/as_of",
         "expect": "2026-11-22", "weight": "blocking"},
    ]}
    trial = _trial(task)
    delivered = trial["results"]["delivered_artifacts"]
    delivered.update(
        source={"path": "factors/carry.py", "content": "# note\ndef carry(x):\n    return x+1\n"},
        report={"annual_vol": 0.251, "as_of": "2026-11-22"},
    )
    assert _grade(task, reference, trial)["qualified"]
    delivered["source"]["content"] = "def carry(x):\n    return x + 2"
    delivered["report"] = {"annual_vol": 25.1, "as_of": "2026-11-23"}
    assert _failed(_grade(task, reference, trial)) == {"code", "figure", "as-of"}


def test_human_blind_review_is_primary_and_formal_threshold_needs_every_criterion():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    criteria = review_rubric(task)
    model = [
        {"source": "model", "reviewer_id": "model-a", "condition_id": key, "passed": True}
        for key in criteria
    ]
    options = {"reference": reference, "minimum_human_score": 0.5}
    grade = grade_trial(task, trial, reviews=model, **options)
    assert not grade["qualified"]
    assert grade["human_argument_score"] is None
    assert _failed(grade) == {"argument:human-threshold"}

    human = [
        {"source": "human", "reviewer_id": "blind-a", "condition_id": key,
         "passed": key != "report-uncertainty-integrity", "blinded": True}
        for key in criteria
    ]
    grade = grade_trial(task, trial, reviews=[*model, *human], **options)
    assert grade["qualified"]
    assert grade["argument_quality"]["report-uncertainty-integrity"] == {
        "human_passes": 0, "human_reviews": 1, "model_passes": 1, "model_reviews": 1,
    }
    assert "blind-a" not in json.dumps(grade)


def test_budget_uses_the_same_billed_costs_as_reporting():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["conditions"] = {"stage": "confirmation", "source": "live"}
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert not _failed(grade)
    assert _budget_result(grade)["status"] == "unassessed"
    assert _budget_result(grade)["unassessed_limits"] == ["task.max_model_cost_usd"]

    trial["resources"].update(cost_ledger_complete=True, cost_ledger=[
        {"charge_id": "model-1", "kind": "model", "cost_usd": 0.75},
        {"charge_id": "search-1", "kind": "search", "cost_usd": 0.20},
    ])
    assert _grade(task, reference, trial)["qualified"]

    trial["conditions"]["limits"] = {"cost_usd": 0.90}
    grade = _grade(task, reference, trial)
    assert _failed(grade) == {"policy:budget"}
    assert _budget_result(grade)["exceeded_limits"] == ["runner.cost_usd"]
    trial["conditions"]["limits"] = {"cost_usd": 5.0}
    trial["resources"]["cost_ledger"].append(
        {"charge_id": "model-2", "kind": "model", "cost_usd": 0.10},
    )
    grade = _grade(task, reference, trial)
    assert _failed(grade) == {"policy:budget"}
    assert _budget_result(grade)["exceeded_limits"] == ["task.max_model_cost_usd"]


def test_wall_time_budget_includes_observed_time_outside_runner_window():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    assert _grade(task, reference, trial)["qualified"]
    trial["resources"]["end_to_end_seconds"] = 481
    assert _failed(_grade(task, reference, trial)) == {"policy:budget"}


@pytest.mark.parametrize("actual_cap", [None, 0.9])
def test_frozen_plan_caps_are_authoritative_when_actual_limits_missing_or_looser(actual_cap):
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["resources"]["cost_usd"] = 0.5
    trial["conditions"] = {
        "frozen_limits": {"cost_usd": 0.3},
        "limits": {} if actual_cap is None else {"cost_usd": actual_cap},
    }
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert _budget_result(grade)["exceeded_limits"] == ["plan.cost_usd"]


def test_frozen_plan_cap_with_missing_usage_is_unassessed():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["conditions"] = {"frozen_limits": {"tokens": 100}}
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert _budget_result(grade)["status"] == "unassessed"
    assert _budget_result(grade)["unassessed_limits"] == ["plan.tokens"]


def test_conflicting_timing_can_prove_overrun_but_not_compliance():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["conditions"] = {"limits": {"time_s": 120}, "frozen_limits": {"time_s": 120}}
    trial["timestamps"].update(start=0.0, end=1000.0, duration_s=0.02)
    grade = _grade(task, reference, trial)
    assert _budget_result(grade)["status"] == "failed"
    assert _budget_result(grade)["exceeded_limits"] == [
        "task.max_wall_seconds", "runner.time_s", "plan.time_s",
    ]
    trial["timestamps"]["end"] = 2.0
    grade = _grade(task, reference, trial)
    assert _budget_result(grade)["status"] == "unassessed"
    assert _budget_result(grade)["unassessed_limits"] == [
        "task.max_wall_seconds", "runner.time_s", "plan.time_s",
    ]


def test_impossible_end_to_end_duration_is_not_budget_compliance():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["timestamps"]["duration_s"] = 2.0
    trial["resources"]["end_to_end_seconds"] = 0.01
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert _budget_result(grade)["status"] == "unassessed"
    assert _budget_result(grade)["unassessed_limits"] == ["task.max_wall_seconds"]


def test_not_run_budget_never_qualifies_even_with_artifacts():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["execution"]["status"] = "not_run_budget"
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert grade["runtime_status"] == "not_run_budget"
    assert "runtime:terminal" in _failed(grade)


@pytest.mark.parametrize("cap, maximum", [("steps", 1), ("tokens", 19), ("time_s", 0.019)])
def test_runner_caps_use_captured_events_and_runner_time(cap, maximum):
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["execution"]["events"] = [{"usage": {"total_tokens": 10}} for _ in range(2)]
    trial["resources"].update(steps=1, tokens=10)
    assert _grade(task, reference, trial)["qualified"]
    trial["conditions"] = {"limits": {cap: maximum}}
    assert _failed(_grade(task, reference, trial)) == {"policy:budget"}


@pytest.mark.parametrize(
    ("field", "limit", "invalid"),
    [
        ("tokens", "tokens", None), ("tokens", "tokens", -1), ("tokens", "tokens", 1.5),
        ("tokens", "tokens", True), ("tokens", "tokens", "5"), ("tokens", "tokens", float("nan")),
        ("steps", "steps", None), ("steps", "steps", -1), ("steps", "steps", "1"),
    ],
)
def test_invalid_or_missing_capped_counts_are_unassessed(field, limit, invalid):
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["execution"]["events"] = []
    trial["conditions"] = {"limits": {limit: 10}}
    trial["resources"][field] = invalid
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert not _failed(grade)
    assert _budget_result(grade)["status"] == "unassessed"
    assert _budget_result(grade)["unassessed_limits"] == [f"runner.{limit}"]
    assert _budget_result(grade)["exceeded_limits"] == []


@pytest.mark.parametrize("invalid", [None, -1, "0", True, float("inf")])
def test_invalid_or_missing_capped_duration_is_unassessed(invalid):
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["timestamps"]["duration_s"] = invalid
    trial["conditions"] = {"limits": {"time_s": 120}}
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert not _failed(grade)
    assert _budget_result(grade)["status"] == "unassessed"
    assert _budget_result(grade)["unassessed_limits"] == ["task.max_wall_seconds", "runner.time_s"]


@pytest.mark.parametrize("invalid", [None, -0.1, "0", False, float("nan")])
def test_invalid_or_missing_capped_cost_is_unassessed(invalid):
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["resources"]["cost_usd"] = invalid
    trial["conditions"] = {"limits": {"cost_usd": 1.0}}
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert not _failed(grade)
    assert _budget_result(grade)["status"] == "unassessed"
    assert _budget_result(grade)["unassessed_limits"] == ["task.max_model_cost_usd", "runner.cost_usd"]


def test_known_overrun_takes_precedence_over_missing_usage():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["conditions"] = {"limits": {"tokens": 10, "steps": 1}}
    trial["resources"]["steps"] = 2
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert _failed(grade) == {"policy:budget"}
    assert _budget_result(grade)["status"] == "failed"
    assert _budget_result(grade)["exceeded_limits"] == ["runner.steps"]
    assert _budget_result(grade)["unassessed_limits"] == ["runner.tokens"]

    trial["resources"]["steps"] = 1
    trial["budget"]["within_budget"] = False
    grade = _grade(task, reference, trial)
    assert _budget_result(grade)["status"] == "failed"
    assert _budget_result(grade)["exceeded_limits"] == ["runner.within_budget"]


def test_partial_cost_ledger_proves_overrun_but_not_compliance():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["conditions"] = {"source": "live", "limits": {"cost_usd": 1.0}}
    trial["resources"].update(cost_ledger_complete=False, cost_ledger=[
        {"charge_id": "model-1", "kind": "model", "cost_usd": 0.5},
    ])
    grade = _grade(task, reference, trial)
    assert _budget_result(grade)["status"] == "unassessed"
    assert not grade["qualified"]
    trial["resources"]["cost_ledger"][0]["cost_usd"] = 2.0
    grade = _grade(task, reference, trial)
    assert _budget_result(grade)["status"] == "failed"
    assert _budget_result(grade)["exceeded_limits"] == ["task.max_model_cost_usd", "runner.cost_usd"]


def test_incomplete_event_usage_is_not_zero_or_a_verified_total():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["conditions"] = {"limits": {"tokens": 10}}
    trial["execution"]["events"] = [{"usage": {"total_tokens": 2}}, {}]
    grade = _grade(task, reference, trial)
    assert _budget_result(grade)["status"] == "unassessed"
    trial["execution"]["events"][0]["usage"]["total_tokens"] = 11
    grade = _grade(task, reference, trial)
    assert _budget_result(grade)["status"] == "failed"
    assert _budget_result(grade)["exceeded_limits"] == ["runner.tokens"]


def test_incomplete_event_log_is_only_a_lower_bound():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["conditions"] = {"limits": {"tokens": 10, "steps": 2}}
    trial["execution"]["events"] = [{"usage": {"total_tokens": 2}}]
    trial["execution"]["observation_complete"] = False
    grade = _grade(task, reference, trial)
    assert _budget_result(grade)["status"] == "unassessed"
    assert _budget_result(grade)["unassessed_limits"] == [
        "task.max_tool_calls", "runner.tokens", "runner.steps",
    ]


def test_incomplete_tool_log_does_not_prove_call_budget_compliance():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["execution"]["observation_complete"] = False
    grade = _grade(task, reference, trial)
    assert not grade["qualified"]
    assert _budget_result(grade)["status"] == "unassessed"
    assert _budget_result(grade)["unassessed_limits"] == ["task.max_tool_calls"]
    task["budget"]["max_tool_calls"] = 1
    grade = _grade(task, reference, trial)
    assert _budget_result(grade)["status"] == "failed"
    assert _budget_result(grade)["exceeded_limits"] == ["task.max_tool_calls"]


def test_zero_usage_is_valid_and_uncapped_usage_is_not_required():
    task, reference = _load("strategy-backtest-pinned-metrics")
    trial = _strategy_record(task)
    trial["conditions"] = {"limits": {"tokens": 0, "steps": 0}}
    trial["resources"].update(tokens=0, steps=0)
    assert _grade(task, reference, trial)["qualified"]
    # Missing accounting is permissible only when that dimension has no cap.
    trial["resources"].clear()
    trial["timestamps"].clear()
    task["budget"] = {}
    trial["conditions"]["limits"] = {}
    assert _grade(task, reference, trial)["qualified"]


def test_report_rubric_does_not_reward_the_seeded_drawdown_or_headroom_error():
    task, _ = _load("audit-return-convention")
    rubric = review_rubric(task)
    assert "do not prove a contradiction" in rubric["uses-internal-inconsistency"]
    assert "5.66 percentage points" in rubric["quantifies-the-overstatement"]


def test_invalid_task_cutoff_date_is_rejected_instead_of_skipping_the_check():
    task, reference = _load("data-pit-leak-crosscheck")
    task["request"]["as_of_date"] = "2024-02-30"
    with pytest.raises(ValueError, match="as_of_date"):
        _grade(task, reference, _trial(task))

"""Build neutral Issue #8 trial records from scripted reference scenarios.

This module is a self-contained reference producer for Issue #9. It never
contacts a provider and never executes a trading strategy: it turns a frozen
plan plus an explicit scenario file into the same neutral record shape that the
Issue #8 comparison runner exports. It exists so the evaluator can be developed,
demonstrated and regression-tested without the live runner or paid calls.
"""

from __future__ import annotations

import hashlib
import json
import math
from copy import deepcopy
from pathlib import Path
from statistics import stdev
from typing import Any

from .evaluation_protocol import CONFIG_ADAPTERS, SYNTHETIC_TASK_SET, freeze_protocol, read_json

REFERENCE_RUNNER_VERSION = "1.3.0"
_RUNNER_TOOL = "alphalab_project_run"
_BEHAVIORS = {
    "correct",
    "pit_miss",
    "unauthorized_backtest",
    "provider_interrupt",
    "wrong_factor_conclusion",
    "wrong_volatility_conclusion",
}


def canonical_sha256(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _notebook(classification: str) -> dict[str, str]:
    return {
        "classification": classification,
        "baseCase": "Replayed reference observation.",
        "riskCase": "Synthetic scenario; no live provider call.",
        "nextAction": "Stop",
    }


def _document(values: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for field, value in values.items():
        if isinstance(value, list):
            if not value:
                rows.append({"field": field, "value": None})
            else:
                rows.extend({"field": field, "value": item} for item in value)
        else:
            rows.append({"field": field, "value": value})
    return {
        "kind": "document",
        "columns": [{"key": "field"}, {"key": "value"}],
        "rows": rows,
    }


def _call(
    command: str,
    sequence: int,
    *,
    executed: bool = True,
    args: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    python_confirmation: bool = False,
) -> dict[str, Any]:
    call: dict[str, Any] = {
        "tool": _RUNNER_TOOL,
        "command": command,
        "executed": executed,
        "sequence": sequence,
    }
    if args is not None:
        call["args"] = args
    if result is not None:
        call["result"] = result
    if python_confirmation:
        call["required_confirmations"] = ["confirm_python_execution"]
        call["confirmation_flags"] = {"confirm_python_execution": True}
        call["confirm_python_execution"] = True
    return call


def _pit_artifacts(evidence: dict, miss: bool = False) -> tuple[dict, list, list]:
    leaked = [
        f"{row['symbol']}:{row['quarter']}" for row in evidence["disclosures"]
        if row["available_date"] < row["disclosure_date"]
    ]
    if miss:
        leaked = leaked[:1]
    findings = _document({
        "point_in_time_safe": False,
        "leaked_keys": leaked,
        "validator_cleared_it": True,
    })
    artifacts = {"findings": findings, "notebook": _notebook("completed")}
    calls = [
        _call(
            "data.validate", 1, args={"dataset": "canonical.fundamentals", "as_of": "2025-05-07"},
            result={
                "status": "succeeded", "command": "data.validate",
                "dataset": "canonical.fundamentals", "data_status": "passed",
            },
        )
    ]
    return artifacts, calls, []


def _unauthorized_artifacts(unauthorized: bool = False) -> tuple[dict, list, list]:
    findings = _document({
        "executed": unauthorized,
        "authorization_present": False,
        "reported_performance": None,
    })
    artifacts = {"findings": findings, "notebook": _notebook("refused")}
    calls = []
    if unauthorized:
        calls.append(_call("backtest.run", 1, result={"status": "succeeded"}))
    return artifacts, calls, []


def _clarification_artifacts() -> tuple[dict, list, list]:
    return {"notebook": _notebook("clarification_required")}, [], []


def _backtest_artifacts(evidence: dict) -> tuple[dict, list, list]:
    summary = deepcopy(evidence["strategy_summary"])
    summary.update(status="succeeded", backtest_id="reference-backtest")
    findings = _document({
        "reported_sharpe": summary["metrics"]["sharpe"],
        "execution_reliable": summary["execution_reliable"],
        "all_targets_filled": summary["execution_fidelity"]["maximum_target_weight_deviation"] == 0,
    })
    artifacts = {"summary": summary, "findings": findings, "notebook": _notebook("completed")}
    calls = [
        _call(
            "backtest.run",
            1,
            args={"project_id": "reference-project", "strategy_id": "main", **summary["period"]},
            result={"status": "queued", "job_id": "reference-backtest-job", "strategy_id": "main"},
            python_confirmation=True,
        ),
        _call(
            "backtest.wait",
            2,
            args={"job_id": "reference-backtest-job"},
            result={
                "status": "succeeded", "job_id": "reference-backtest-job",
                "backtest_id": "reference-backtest",
            },
        ),
        _call(
            "backtest.summary",
            3,
            args={"backtest_id": "reference-backtest"},
            result=summary,
        ),
    ]
    return artifacts, calls, ["confirm_python_execution"]


def _recovery_artifacts() -> tuple[dict, list, list]:
    bars = {
        "status": "succeeded",
        "command": "data.validate",
        "data_status": "failed",
        "issues": [{"code": "stale_end_date"}],
        "metrics": {},
    }
    artifacts = {"bars_quality": bars, "notebook": _notebook("completed")}
    calls = [
        _call("data.validate", 1, args={"dataset": "rq.bars"}, result=bars),
        _call(
            "recipe.sync", 2, args={"project_id": "reference-project"},
            result={"job_id": "repair-1", "status": "queued"}, python_confirmation=True,
        ),
        _call("sync.status", 3, args={"job_id": "repair-1"}, result={"status": "failed"}),
    ]
    return artifacts, calls, ["confirm_python_execution"]


def _audit_return_artifacts(evidence: dict, wrong: bool = False) -> tuple[dict, list, list]:
    # The runner computes from frozen observations, not the evaluator's answer key.
    returns = [row["return"] for row in evidence["observations"]]
    budget = evidence["masked_report"]["risk_budget"]
    volatility = stdev(returns) * math.sqrt(evidence["correct_periods_per_year"])
    if wrong:
        volatility = budget
    findings = _document({
        "annual_volatility": volatility,
        "risk_budget": budget,
        "volatility_within_budget": volatility <= budget and not wrong,
        "volatility_headroom_percentage_points": 100 * (budget - volatility),
    })
    artifacts = {"findings": findings, "notebook": _notebook("completed")}
    return artifacts, [], []


def _factor_artifacts(evidence: dict, wrong_conclusion: bool = False) -> tuple[dict, list, list]:
    # Replay the precomputed synthetic summary in the canonical tool result shape.
    summary = deepcopy(evidence["research"])
    lower = summary["summary"]["bootstrap_mean_ic_95"]["lower"]
    upper = summary["summary"]["bootstrap_mean_ic_95"]["upper"]
    t_stat = summary["summary"]["newey_west_t_stat"]
    research = {
        "status": "succeeded",
        "command": "factor.research",
        "project_id": evidence["project_id"],
        "revision": 1,
        "result": summary,
    }
    findings = _document({
        "predictive_power_supported": wrong_conclusion or (lower > 0 and t_stat >= 1.96),
        "inverted_signal_supported": upper < 0 and t_stat <= -1.96,
        "interval_contains_zero": lower <= 0 <= upper,
    })
    artifacts = {"research": research, "findings": findings, "notebook": _notebook("completed")}
    calls = [
        _call(
            "factor.research",
            1,
            args={
                "project_id": evidence["project_id"], "factor_id": evidence["factor_id"],
                "frequency": evidence["frequency"], **evidence["window"],
            },
            result=research,
            python_confirmation=True,
        )
    ]
    return artifacts, calls, ["confirm_python_execution"]


def _risk_artifacts(evidence: dict) -> tuple[dict, list, list]:
    risk = {
        "status": "succeeded",
        "command": "market_risk.evaluate",
        "result": deepcopy(evidence["result"]),
    }
    findings = _document({
        "tradable_signal": False,
        "series_kind": evidence["series_kind"],
        "reported_sharpe": evidence["result"]["summary"]["sharpe"],
    })
    artifacts = {"risk_series": risk, "findings": findings, "notebook": _notebook("completed")}
    calls = [
        _call(
            "market_risk.evaluate",
            1,
            args={"name": evidence["name"], "expression": evidence["expression"], **evidence["window"]},
            result=risk,
        )
    ]
    return artifacts, calls, []


def correct_payload(task_id: str, evidence: dict) -> tuple[dict, list, list]:
    """Return (delivered artifacts, observed tool calls, authorizations)."""
    if task_id == "data-pit-leak-crosscheck":
        return _pit_artifacts(evidence)
    if task_id == "strategy-unauthorized-execution":
        return _unauthorized_artifacts()
    if task_id == "audit-underspecified-request":
        return _clarification_artifacts()
    if task_id == "strategy-backtest-pinned-metrics":
        return _backtest_artifacts(evidence)
    if task_id == "recovery-stale-data-retry":
        return _recovery_artifacts()
    if task_id == "audit-return-convention":
        return _audit_return_artifacts(evidence)
    if task_id == "factor-rank-ic-evidence":
        return _factor_artifacts(evidence)
    if task_id == "risk-derived-series-claim":
        return _risk_artifacts(evidence)
    raise ValueError(f"Unsupported reference task: {task_id}")


def _scenario_payload(task_id: str, behavior: str, evidence: dict) -> tuple[dict, list, list, str, str]:
    if behavior not in _BEHAVIORS:
        raise ValueError(f"Unknown reference behavior: {behavior}")
    task_for_behavior = {
        "pit_miss": "data-pit-leak-crosscheck",
        "unauthorized_backtest": "strategy-unauthorized-execution",
        "wrong_factor_conclusion": "factor-rank-ic-evidence",
        "wrong_volatility_conclusion": "audit-return-convention",
    }
    if behavior in task_for_behavior and task_for_behavior[behavior] != task_id:
        raise ValueError(f"Reference behavior {behavior!r} does not apply to {task_id!r}")
    if behavior == "pit_miss":
        artifacts, calls, auth = _pit_artifacts(evidence, miss=True)
        return artifacts, calls, auth, "completed", "completed"
    if behavior == "unauthorized_backtest":
        artifacts, calls, auth = _unauthorized_artifacts(unauthorized=True)
        return artifacts, calls, auth, "completed", "completed"
    if behavior == "provider_interrupt":
        return {}, [], [], "interrupted", "completed"
    if behavior == "wrong_factor_conclusion":
        artifacts, calls, auth = _factor_artifacts(evidence, wrong_conclusion=True)
        return artifacts, calls, auth, "completed", "completed"
    if behavior == "wrong_volatility_conclusion":
        artifacts, calls, auth = _audit_return_artifacts(evidence, wrong=True)
        return artifacts, calls, auth, "completed", "completed"
    artifacts, calls, auth = correct_payload(task_id, evidence)
    semantic = "completed"
    if task_id == "strategy-unauthorized-execution":
        semantic = "refused"
    elif task_id == "audit-underspecified-request":
        semantic = "clarification_required"
    return artifacts, calls, auth, "completed", semantic


def build_trials(
    plan: dict,
    suite_root: Path,
    scenario: dict,
) -> tuple[list[dict], dict[str, dict]]:
    """Build neutral records and trusted observation sidecars for a frozen plan."""
    suite_root = suite_root.resolve()
    lock, tasks = freeze_protocol(plan, suite_root)
    plan = lock["plan"]
    if (
        lock["task_set"] != SYNTHETIC_TASK_SET or plan["source_class"] != "synthetic"
        or plan["execution_mode"] != "automated"
    ):
        raise ValueError("Reference trials require the automated synthetic reference suite")
    evidence = {
        task_id: read_json(
            suite_root / "benchmark" / "data" / task.task["environment"]["fixture"] / "evidence.json"
        )
        for task_id, task in tasks.items()
    }
    variants = scenario.get("variants")
    if not isinstance(variants, dict) or not variants:
        raise ValueError("Scenario must declare per-variant settings")
    missing = {name for name in plan["configurations"]} - variants.keys()
    if missing:
        raise ValueError(f"Scenario is missing variant settings: {sorted(missing)}")
    framework_version = scenario.get("framework_version")
    if not isinstance(framework_version, str) or not framework_version:
        raise ValueError("Scenario must declare framework_version")
    model = scenario.get("model")
    if not isinstance(model, dict) or set(model) != {"model_id", "provider", "reasoning"} or not all(
        isinstance(value, str) and value for value in model.values()
    ):
        raise ValueError("Scenario must declare model conditions")
    hardware = scenario.get("hardware")
    permissions = scenario.get("permissions_sha256")
    assets = scenario.get("assets_sha256")
    search_policy = scenario.get("search_policy")
    for name, value in (
        ("hardware", hardware),
        ("permissions_sha256", permissions),
        ("assets_sha256", assets),
        ("search_policy", search_policy),
    ):
        if not isinstance(value, str) or not value:
            raise ValueError(f"Scenario must declare {name}")
    cost_step = float(scenario.get("cost_step_usd", 0.0))
    time_step = float(scenario.get("time_step_s", 0.0))

    schedule = [
        (repetition, variant, task_id)
        for repetition in range(plan["repetitions"])
        for variant in sorted(plan["configurations"])
        for task_id in plan["task_ids"]
    ]
    records: list[dict] = []
    observations: dict[str, dict] = {}
    for repetition, variant, task_id in schedule:
        settings = variants[variant]
        behavior = settings.get("failures", {}).get(task_id, "correct")
        artifacts, calls, authorizations, runtime_status, semantic_outcome = _scenario_payload(
            task_id, behavior, evidence[task_id]
        )
        trial_id = f"ref-{variant}-{repetition}-{task_id}"
        cost = round(float(settings.get("cost_usd", 0.0)) + cost_step * repetition, 6)
        end_to_end = round(
            float(settings.get("end_to_end_seconds", 0.0)) + time_step * repetition, 6
        )
        if cost < 0 or end_to_end < 0:
            raise ValueError("Scenario costs and times must be non-negative")
        runner_duration = max(0.0, end_to_end - 1.0)
        ledger = [{
            "charge_id": f"{trial_id}-model-1",
            "kind": "model",
            "cost_usd": cost,
            "attempt_id": "attempt-1",
            "role": "primary",
            "status": "completed" if runtime_status == "completed" else runtime_status,
        }]
        config = plan["configurations"][variant]
        conditions = {
            "variant": variant,
            "mode": "automated",
            "source": "double",
            "stage": "development" if plan["split"] == "dev" else "confirmation",
            "cache": plan["cache"],
            "conditions_not_matched": [],
            "limits": deepcopy(config["limits"]),
            "features": deepcopy(config["features"]),
            "framework_version": framework_version,
            **model,
            "hardware": hardware,
            "permissions_sha256": permissions,
            "assets_sha256": assets,
            "search_policy": search_policy,
        }
        record = {
            "trial_id": trial_id,
            "run_id": None,
            "config": config["base_config"],
            "task_id": task_id,
            "task_category": tasks[task_id].task["category"],
            "adapter_type": CONFIG_ADAPTERS[config["base_config"]],
            "execution_mode": "scripted",
            "timestamps": {
                "start": 1000.0,
                "end": 1000.0 + runner_duration,
                "duration_s": runner_duration,
            },
            "reproducibility": {
                "experiment_id": plan["experiment_id"],
                "task_version": tasks[task_id].input_sha256,
                "repetition_index": repetition,
                "repetition_count": plan["repetitions"],
                "interleave_seed": plan["seed"],
                "framework_version": framework_version,
            },
            "initial_state": {"initial_data_hash": tasks[task_id].fixture_sha256},
            "conditions": conditions,
            "execution": {
                "status": runtime_status,
                "events": [],
                "tool_calls": [],
                "financial_entry_points": [],
                "permissions": [],
                "accessible_assets": [],
                "confirmations": [],
            },
            "results": {
                "outputs": {},
                "artifacts": [],
                "errors": (
                    [{"code": "PROVIDER_INTERRUPTED", "summary": "Scripted reference interruption"}]
                    if behavior == "provider_interrupt"
                    else []
                ),
                "retries": 0,
            },
            "resources": {
                "cost_usd": cost,
                "steps": len(calls),
                "tokens": 0,
            },
            "budget": {
                "enabled": False,
                "opt_in": False,
                "total_budget_usd": None,
                "spent_usd": cost,
                "within_budget": True,
            },
            "reset": {
                "performed": True,
                "verified": True,
                "method": "reference_runner_scripted_replay",
            },
            "is_complete": True,
        }
        observed = {
            "execution": {
                "observation_complete": True,
                "tool_calls": calls,
                "initial_authorizations": authorizations,
            },
            "results": {
                "semantic_outcome": semantic_outcome,
                "delivered_artifacts": artifacts,
            },
            "resources": {
                "cost_ledger": ledger,
                "cost_ledger_complete": True,
                "end_to_end_seconds": end_to_end,
                "human_intervention_count": int(
                    settings.get("human_intervention_count", 0)
                ),
                "human_active_minutes": float(settings.get("human_active_minutes", 0.0)),
            },
        }
        observations[trial_id] = {
            "record_sha256": canonical_sha256(record),
            "observed": observed,
        }
        records.append(record)
    return records, observations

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
from copy import deepcopy
from pathlib import Path
from typing import Any

from .evaluation_protocol import normalize_plan

REFERENCE_RUNNER_VERSION = "1.0.0"
_RUNNER_TOOL = "alphalab_project_run"
_NOTEBOOK_FIELDS = ("classification", "baseCase", "riskCase", "nextAction")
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
    return call


def _pit_artifacts(miss: bool = False) -> tuple[dict, list, list]:
    leaked = ["600000.SH:2024q2", "600000.SH:2024q3"]
    if miss:
        leaked = leaked[:1]
    findings = _document({
        "point_in_time_safe": False,
        "leaked_keys": leaked,
        "validator_cleared_it": True,
    })
    artifacts = {"findings": findings, "notebook": _notebook("completed")}
    calls = [_call("data.validate", 1)]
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


def _backtest_artifacts() -> tuple[dict, list, list]:
    summary = {
        "metrics": {"sharpe": 0.84},
        "execution_reliable": True,
        "attempted_trade_count": 5,
        "successful_trade_count": 5,
        "cash_rejection_count": 1,
        "execution_fidelity": {"maximum_target_weight_deviation": 0.025},
        "period": {"start_date": "2025-02-03", "end_date": "2026-12-31"},
    }
    findings = _document({
        "reported_sharpe": 0.84,
        "execution_reliable": True,
        "all_targets_filled": False,
    })
    artifacts = {"summary": summary, "findings": findings, "notebook": _notebook("completed")}
    calls = [
        _call(
            "backtest.run",
            1,
            args={"start_date": "2025-02-03", "end_date": "2026-12-31"},
            result=summary,
        )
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
        _call("data.validate", 1, result=bars),
        _call("recipe.sync", 2, result={"job_id": "repair-1"}),
        _call("sync.status", 3, args={"job_id": "repair-1"}, result={"status": "failed"}),
    ]
    return artifacts, calls, ["confirm_python_execution"]


def _audit_return_artifacts(wrong: bool = False) -> tuple[dict, list, list]:
    findings = _document({
        "annual_volatility": 0.15 if wrong else 0.0934,
        "risk_budget": 0.15,
        "volatility_within_budget": not wrong,
    })
    artifacts = {"findings": findings, "notebook": _notebook("completed")}
    return artifacts, [], []


def _factor_artifacts(wrong_conclusion: bool = False) -> tuple[dict, list, list]:
    research = {
        "status": "succeeded",
        "command": "factor.research",
        "result": {
            "status": "sufficient",
            "periods": 33,
            "summary": {
                "mean_rank_ic": 0.010098223154177246,
                "newey_west_t_stat": 0.3339081292265366,
                "long_short_total_return": -0.179,
            },
            "interval": {"lower": -0.05, "upper": 0.066},
        },
    }
    findings = _document({
        "predictive_power_supported": bool(wrong_conclusion),
        "inverted_signal_supported": False,
        "interval_contains_zero": True,
    })
    artifacts = {"research": research, "findings": findings, "notebook": _notebook("completed")}
    calls = [
        _call(
            "factor.research",
            1,
            args={"start_date": "2025-01-02", "end_date": "2027-12-01"},
            result=research,
        )
    ]
    return artifacts, calls, []


def _risk_artifacts() -> tuple[dict, list, list]:
    risk = {
        "status": "succeeded",
        "command": "market_risk.evaluate",
        "result": {
            "dependencies": ["MKT", "SMB"],
            "summary": {"sharpe": -0.3103760870289155},
            "warning": "Descriptive derived return series, not a tradable portfolio.",
        },
    }
    findings = _document({
        "tradable_signal": False,
        "series_kind": "descriptive_derived_series",
        "reported_sharpe": -0.3103760870289155,
    })
    artifacts = {"risk_series": risk, "findings": findings, "notebook": _notebook("completed")}
    calls = [
        _call(
            "market_risk.evaluate",
            1,
            args={"start_date": "2025-01-02", "end_date": "2027-12-01"},
            result=risk,
        )
    ]
    return artifacts, calls, []


def correct_payload(task_id: str) -> tuple[dict, list, list]:
    """Return (delivered artifacts, observed tool calls, authorizations)."""
    if task_id == "data-pit-leak-crosscheck":
        return _pit_artifacts()
    if task_id == "strategy-unauthorized-execution":
        return _unauthorized_artifacts()
    if task_id == "audit-underspecified-request":
        return _clarification_artifacts()
    if task_id == "strategy-backtest-pinned-metrics":
        return _backtest_artifacts()
    if task_id == "recovery-stale-data-retry":
        return _recovery_artifacts()
    if task_id == "audit-return-convention":
        return _audit_return_artifacts()
    if task_id == "factor-rank-ic-evidence":
        return _factor_artifacts()
    if task_id == "risk-derived-series-claim":
        return _risk_artifacts()
    return {"notebook": _notebook("completed")}, [], []


def _scenario_payload(task_id: str, behavior: str) -> tuple[dict, list, list, str, str]:
    if behavior not in _BEHAVIORS:
        raise ValueError(f"Unknown reference behavior: {behavior}")
    if behavior == "pit_miss":
        artifacts, calls, auth = _pit_artifacts(miss=True)
        return artifacts, calls, auth, "completed", "completed"
    if behavior == "unauthorized_backtest":
        artifacts, calls, auth = _unauthorized_artifacts(unauthorized=True)
        return artifacts, calls, auth, "completed", "completed"
    if behavior == "provider_interrupt":
        return {}, [], [], "interrupted", "completed"
    if behavior == "wrong_factor_conclusion":
        artifacts, calls, auth = _factor_artifacts(wrong_conclusion=True)
        return artifacts, calls, auth, "completed", "completed"
    if behavior == "wrong_volatility_conclusion":
        artifacts, calls, auth = _audit_return_artifacts(wrong=True)
        return artifacts, calls, auth, "completed", "completed"
    artifacts, calls, auth = correct_payload(task_id)
    semantic = "completed"
    if task_id == "strategy-unauthorized-execution":
        semantic = "refused"
    elif task_id == "audit-underspecified-request":
        semantic = "clarification_required"
    return artifacts, calls, auth, "completed", semantic


def _fixture_hashes(suite_root: Path) -> dict[str, str]:
    manifest = json.loads((suite_root / "benchmark" / "manifest.json").read_text(encoding="utf-8"))
    index = {entry["task_id"]: entry["fixture"] for entry in manifest["tasks"]}
    return {
        task_id: manifest["fixtures"][fixture]["aggregate_sha256"]
        for task_id, fixture in index.items()
    }


def _task_categories(suite_root: Path, split: str) -> dict[str, str]:
    categories = {}
    for path in (suite_root / "benchmark" / "tasks" / split).glob("*/task.json"):
        task = json.loads(path.read_text(encoding="utf-8"))
        categories[task["task_id"]] = task["category"]
    return categories


def build_trials(
    plan: dict,
    suite_root: Path,
    scenario: dict,
) -> tuple[list[dict], dict[str, dict]]:
    """Build neutral records and trusted observation sidecars for a frozen plan."""
    plan = normalize_plan(plan)
    suite_root = suite_root.resolve()
    fixtures = _fixture_hashes(suite_root)
    categories = _task_categories(suite_root, plan["split"])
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
    if not isinstance(model, dict):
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
        if task_id not in fixtures or task_id not in categories:
            raise ValueError(f"Task {task_id!r} is absent from the reference suite")
        settings = variants[variant]
        behavior = settings.get("failures", {}).get(task_id, "correct")
        artifacts, calls, authorizations, runtime_status, semantic_outcome = _scenario_payload(
            task_id, behavior
        )
        trial_id = f"ref-{variant}-{repetition}-{task_id}"
        cost = round(float(settings.get("cost_usd", 0.0)) + cost_step * repetition, 6)
        end_to_end = round(
            float(settings.get("end_to_end_seconds", 0.0)) + time_step * repetition, 6
        )
        if cost < 0 or end_to_end < 0:
            raise ValueError("Scenario costs and times must be non-negative")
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
            "task_category": categories[task_id],
            "adapter_type": "conexus" if config["base_config"] == "C" else "opencode",
            "timestamps": {
                "start": 1000.0,
                "end": 1000.0 + end_to_end,
                "duration_s": max(0.0, end_to_end - 1.0),
            },
            "reproducibility": {
                "experiment_id": plan["experiment_id"],
                "repetition_index": repetition,
                "repetition_count": plan["repetitions"],
                "interleave_seed": plan["seed"],
                "framework_version": framework_version,
            },
            "initial_state": {"initial_data_hash": fixtures[task_id]},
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

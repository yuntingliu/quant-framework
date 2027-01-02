"""Borrowed-contract checks for the Issue #7 task suite and Issue #8 records.

The evaluator consumes the published file contracts instead of importing the
other workstreams. These helpers make that boundary explicit and testable:
the task side is checked by freezing a minimal plan against a separately
maintained suite. The record side checks the field shape that
``TrialRecord.to_dict()`` exports and can also verify suite identity and
evaluator-recognized runtime metadata without grading or attesting controls.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .evaluation_protocol import (
    CONFIG_ADAPTERS,
    LEGACY_EXECUTION_MODE,
    TRIAL_EXECUTION_MODES,
    FrozenTask,
    validate_skip_mode,
    _id,
    _manifest_index,
    _object,
)

_RECORD_FIELDS = {
    "trial_id",
    "run_id",
    "config",
    "task_id",
    "task_category",
    "adapter_type",
    "timestamps",
    "reproducibility",
    "initial_state",
    "conditions",
    "execution",
    "results",
    "resources",
    "budget",
    "reset",
    "is_complete",
}
_OPTIONAL_RECORD_FIELDS = {"execution_mode"}
_RECORD_SECTIONS = {
    "timestamps",
    "reproducibility",
    "initial_state",
    "conditions",
    "execution",
    "results",
    "resources",
    "budget",
    "reset",
}
_IDENTITY_FIELDS = ("trial_id", "config", "task_id", "task_category", "adapter_type")
_RUNTIME_STATUSES = {
    "pending", "running", "completed", "blocked", "failed", "timeout", "cancelled", "interrupted",
    "not_run_budget", "not_run_bookkeeping", "skipped",
}


def validate_trial_record_shape(record: Any) -> dict[str, Any]:
    """Validate the neutral record fields exported by the Issue #8 runner."""
    if not isinstance(record, Mapping):
        raise ValueError("A neutral trial record must be an object")
    missing = _RECORD_FIELDS - record.keys()
    if missing:
        raise ValueError(f"Neutral trial record is missing fields: {sorted(missing)}")
    unknown = record.keys() - _RECORD_FIELDS - _OPTIONAL_RECORD_FIELDS
    if unknown:
        raise ValueError(f"Neutral trial record has unknown fields: {sorted(unknown)}")
    for field in _IDENTITY_FIELDS:
        if not isinstance(record[field], str) or not record[field]:
            raise ValueError(f"Neutral trial record needs a string {field}")
    for field in _RECORD_SECTIONS:
        if not isinstance(record[field], Mapping):
            raise ValueError(f"Neutral trial record section {field} must be an object")
    if type(record["is_complete"]) is not bool:
        raise ValueError("Neutral trial record is_complete must be a boolean")
    execution = record["execution"]
    if not isinstance(execution.get("status"), str):
        raise ValueError("Neutral trial record needs execution.status")
    if not isinstance(execution.get("tool_calls", []), list):
        raise ValueError("Neutral trial record execution.tool_calls must be an array")
    execution_mode = record.get("execution_mode", LEGACY_EXECUTION_MODE)
    if "execution_mode" in record and execution_mode not in tuple(TRIAL_EXECUTION_MODES):
        raise ValueError("Unknown Issue #8 execution_mode")
    return {
        "trial_id": record["trial_id"],
        "task_id": record["task_id"],
        "task_category": record["task_category"],
        "config": record["config"],
        "adapter_type": record["adapter_type"],
        "status": execution["status"],
        "execution_mode": execution_mode,
        "is_complete": record["is_complete"],
    }


def validate_trial_record_identity(
    record: Any, tasks: Mapping[str, FrozenTask],
) -> dict[str, Any]:
    """Verify basic scoring identity against frozen development tasks, not a trial plan."""
    summary = validate_trial_record_shape(record)
    trial_id = _id(summary["trial_id"], "trial_id")
    task_id = _id(summary["task_id"], "task_id")
    if task_id not in tasks:
        raise ValueError(f"Trial {trial_id!r} references a task outside the frozen development suite")
    frozen = tasks[task_id]
    if summary["task_category"] != frozen.task["category"]:
        raise ValueError(f"Trial {trial_id!r} task category differs from the frozen task")
    if summary["config"] not in CONFIG_ADAPTERS:
        raise ValueError(f"Trial {trial_id!r} has an unknown Issue #8 base configuration")
    if summary["adapter_type"] != CONFIG_ADAPTERS[summary["config"]]:
        raise ValueError(f"Trial {trial_id!r} adapter_type differs from the base configuration")
    if summary["status"] not in _RUNTIME_STATUSES:
        raise ValueError(
            f"Trial {trial_id!r} has an unknown execution.status "
            f"{summary['status']!r}; expected one of {sorted(_RUNTIME_STATUSES)}"
        )
    validate_skip_mode(summary["status"], summary["execution_mode"])
    reproducibility = record["reproducibility"]
    frozen.validate_request_digest(reproducibility)
    repetition = reproducibility.get("repetition_index")
    if type(repetition) is not int or repetition < 0:
        raise ValueError(f"Trial {trial_id!r} needs a nonnegative integer repetition_index")
    if "repetition_count" in reproducibility:
        count = reproducibility["repetition_count"]
        if type(count) is not int or count <= repetition:
            raise ValueError(f"Trial {trial_id!r} repetition_count does not cover repetition_index")
    if "task_version" in reproducibility and reproducibility["task_version"] not in (
        frozen.input_sha256, frozen.runner_request_sha256, "<redacted>", None,
    ):
        raise ValueError(f"Trial {trial_id!r} task version differs from the frozen task")
    return summary


def contract_plan(manifest: dict[str, Any]) -> dict[str, Any]:
    """Build a minimal, non-paid development plan over every dev task."""
    indexed = _manifest_index(_object(manifest, "task set manifest"))
    dev = [task_id for task_id, entry in indexed.items() if entry["split"] == "dev"]
    if not dev:
        raise ValueError("The external task-set manifest has no dev tasks")
    return {
        "experiment_id": "external-contract-check",
        "split": "dev",
        "task_ids": dev,
        "repetitions": 1,
        "seed": 7,
        "configurations": {
            "A": {
                "base_config": "A",
                "features": {
                    "financial_tools": False,
                    "skills": False,
                    "context_compression": False,
                    "recovery": False,
                    "multi_agent": False,
                },
                "limits": {
                    "time_s": 60,
                    "cost_usd": 0.1,
                    "tokens": 1000,
                    "steps": 10,
                },
            }
        },
        "comparisons": [],
        "cache": "cold",
        "execution_mode": "automated",
        "source_class": "synthetic",
        "thresholds": {
            "quality_floor": 0.8,
            "equivalence_margin": 0.05,
            "confidence": 0.95,
            "bootstrap_samples": 100,
            "minimum_human_score": 0.75,
        },
    }

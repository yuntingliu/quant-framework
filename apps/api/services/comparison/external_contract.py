"""Borrowed-contract checks for the Issue #7 task suite and Issue #8 records.

The evaluator consumes the published file contracts instead of importing the
other workstreams. These helpers make that boundary explicit and testable:
the task side is checked by freezing a minimal plan against a separately
maintained suite, and the record side is checked against the field shape that
``TrialRecord.to_dict()`` exports.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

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


def validate_trial_record_shape(record: Any) -> dict[str, Any]:
    """Validate the neutral record fields exported by the Issue #8 runner."""
    if not isinstance(record, Mapping):
        raise ValueError("A neutral trial record must be an object")
    missing = _RECORD_FIELDS - record.keys()
    if missing:
        raise ValueError(f"Neutral trial record is missing fields: {sorted(missing)}")
    unknown = record.keys() - _RECORD_FIELDS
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
    return {
        "trial_id": record["trial_id"],
        "task_id": record["task_id"],
        "task_category": record["task_category"],
        "config": record["config"],
        "adapter_type": record["adapter_type"],
        "status": execution["status"],
        "is_complete": record["is_complete"],
    }


def contract_plan(manifest: dict[str, Any]) -> dict[str, Any]:
    """Build a minimal, non-paid development plan over every dev task."""
    tasks = manifest.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("The external task-set manifest has no tasks")
    dev = [entry["task_id"] for entry in tasks if entry.get("split") == "dev"]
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

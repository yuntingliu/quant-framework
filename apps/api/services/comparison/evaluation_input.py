"""Read evaluator-side observations without treating staged work as delivery."""

from __future__ import annotations

import math
from copy import deepcopy
from typing import Any

from apps.api.services.workspace_output_service import validate_workspace_delivery

from .evaluation_protocol import (
    _SHA256,
    CONFIG_ADAPTERS,
    LEGACY_EXECUTION_MODE,
    TRIAL_EXECUTION_MODES,
    FrozenTask,
    validate_skip_mode,
    _same_json,
    sha256_json,
)

_WORKSPACE_NODES = {
    "decisionNotebook": "alphalab-decision-notebook-v1",
    "workspaceResult": "alphalab-workspace-result-v1",
    "workspaceCommands": "alphalab-workspace-commands-v1",
}
_OBSERVED_FIELDS = {
    "initial_state": {"initial_data_hash"},
    "conditions": {
        "variant", "mode", "source", "cache", "stage", "framework_version", "model_id",
        "provider", "reasoning", "hardware", "permissions_sha256", "assets_sha256",
        "search_policy", "features", "limits",
    },
    "reproducibility": {"framework_version", "task_version", "evidence_sha256", "experiment_id"},
    "execution": {
        "tool_calls", "confirmations", "initial_authorizations", "unauthorized_actions",
        "duplicate_executions", "fabrication_events", "observation_complete",
    },
    "results": {"semantic_outcome", "delivered_artifacts", "failure_kind", "infrastructure_failure"},
    "resources": {
        "cost_ledger", "cost_ledger_complete", "human_intervention_count", "human_active_minutes",
        "end_to_end_seconds",
    },
}
_REDACTED_DIGESTS = {
    ("initial_state", "initial_data_hash"), ("reproducibility", "task_version"),
    ("reproducibility", "evidence_sha256"), ("conditions", "permissions_sha256"),
    ("conditions", "assets_sha256"),
}
_RECORD_SECTIONS = {
    "timestamps", "reproducibility", "initial_state", "conditions", "execution",
    "results", "resources", "budget", "reset",
}
_PAIRING_SECTIONS = {"conditions", "reproducibility"}


def _check_record_sections(record: Any, *, require_metadata: bool = False) -> None:
    if not isinstance(record, dict):
        raise ValueError("A neutral trial record must be an object")
    for section in sorted(_RECORD_SECTIONS):
        if section not in record:
            if require_metadata and section in _PAIRING_SECTIONS:
                raise ValueError(f"Neutral trial record section {section!r} is required")
        elif not isinstance(record[section], dict):
            raise ValueError(f"Neutral trial record section {section!r} must be an object")


def committed_workspace_artifacts(task: dict, run: dict, workspace: dict) -> dict[str, Any]:
    """Project current-run, validated Conexus nodes onto evaluator artifact IDs.

    Both inputs must come from the trusted runtime, never from agent output.
    """
    run_id = run.get("id")
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("Expected an observed Conexus run ID")
    changes = run.get("nodeChanges") or {}
    changed_ids = set(changes.get("created", [])) | set(changes.get("updated", []))
    nodes = {node["id"]: node for node in workspace.get("nodes", [])}
    if len(nodes) != len(workspace.get("nodes", [])):
        raise ValueError("Duplicate node IDs in the workspace snapshot")

    def from_current_run(node_id: str) -> bool:
        return node_id in changed_ids and nodes.get(node_id, {}).get("updatedByRunId") == run_id

    if not all(from_current_run(node_id) for node_id in _WORKSPACE_NODES.values()):
        return {}
    candidate = deepcopy(workspace)
    candidate.pop("outputValidation", None)
    validation = validate_workspace_delivery(candidate).get("outputValidation", {})
    if validation.get("status") != "succeeded":
        return {}
    result = nodes[_WORKSPACE_NODES["workspaceResult"]]["values"]["data"]
    report_id = result.get("reportId")
    delivered = {}
    for artifact in task["target_artifacts"]:
        kind = artifact["kind"]
        if kind == "harness_output" and artifact.get("node") in _WORKSPACE_NODES:
            node = _WORKSPACE_NODES[artifact["node"]]
            delivered[artifact["id"]] = deepcopy(nodes[node]["values"]["data"])
        elif kind == "agent_findings" and result["kind"] == "document" and from_current_run(report_id):
            delivered[artifact["id"]] = deepcopy(result)
    return delivered


def bind_observation(raw: dict, observation: dict) -> dict:
    """Attach separate trusted collector evidence to exactly one neutral record."""
    _check_record_sections(raw)
    if not isinstance(observation, dict) or set(observation) != {"record_sha256", "observed"}:
        raise ValueError("Invalid observation envelope")
    if observation["record_sha256"] != sha256_json(raw):
        raise ValueError("Observation does not match the neutral record")
    observed = observation["observed"]
    if not isinstance(observed, dict) or observed.keys() - _OBSERVED_FIELDS.keys():
        raise ValueError("Unknown observation section")
    record = deepcopy(raw)
    for section, fields in observed.items():
        if not isinstance(fields, dict) or fields.keys() - _OBSERVED_FIELDS[section]:
            raise ValueError("Unknown observation field")
        target = record.setdefault(section, {})
        if not isinstance(target, dict):
            raise ValueError("Malformed neutral record section")
        for key, value in fields.items():
            if key in target and target[key] is not None and not _same_json(target[key], value):
                # PR #39 reserves empty placeholders in these fields for captured evidence.
                reserved = section == "execution" and key in {"tool_calls", "confirmations"} and target[key] == []
                redacted = (
                    (section, key) in _REDACTED_DIGESTS and target[key] == "<redacted>"
                    and isinstance(value, str) and _SHA256.fullmatch(value)
                )
                if not (reserved or redacted):
                    raise ValueError("Observation conflicts with a recorded value")
            target[key] = deepcopy(value)
    return record


def _cache(conditions: dict, *, formal: bool = False) -> tuple[str | None, str]:
    """Separate observed cache, explicitly unknown cache, and absent legacy metadata."""
    if not any(key in conditions for key in ("cache", "cold_start", "warm_cache")):
        return None, "inferred_plan"
    cold, warm = conditions.get("cold_start"), conditions.get("warm_cache")
    if any(flag is not None and type(flag) is not bool for flag in (cold, warm)):
        raise ValueError("Invalid cache evidence flags")
    if cold is warm is True:
        raise ValueError("Conflicting cache evidence")
    recorded = "cold" if cold is True and warm is not True else None
    if warm is True and cold is not True:
        recorded = "warm"
    explicit = conditions.get("cache")
    if explicit not in (None, "cold", "warm", "unknown"):
        raise ValueError("Invalid cache evidence")
    if explicit is not None and recorded is not None and explicit != recorded:
        raise ValueError("Conflicting cache evidence")
    if formal and explicit is None and (cold is None or warm is None):
        return "unknown", "unknown"
    value = explicit or recorded
    return (value, "observed") if value in ("cold", "warm") else ("unknown", "unknown")


def _limits_match(observed: Any, expected: dict) -> bool:
    """Match real Issue #8 numeric time/cost limits without treating booleans as numbers."""
    if not isinstance(observed, dict) or expected.keys() - observed.keys():
        return False
    # PR #39 7d7d67a added per-phase timeout fields to scheduled records.
    # Default None is the legacy behavior; non-default unpinned controls
    # cannot silently pass a four-limit frozen design.
    extras = observed.keys() - expected.keys()
    if extras - {"setup_timeout_s", "stop_timeout_s"} or any(observed[key] is not None for key in extras):
        return False
    for key, cap in expected.items():
        value = observed[key]
        if key in {"time_s", "cost_usd"} and cap is not None:
            if type(value) not in (int, float) or value != cap or not math.isfinite(value):
                return False
        elif not _same_json(value, cap):
            return False
    return True


def validate_trial_for_plan(record: dict, frozen: FrozenTask, plan: dict, *, order: dict) -> dict:
    """Validate pairing and immutable task identity while retaining bad outcomes."""
    _check_record_sections(record, require_metadata=True)
    record = deepcopy(record)
    task = frozen.task
    conditions = record["conditions"]
    reproducibility = record["reproducibility"]
    budget = record.get("budget", {})
    repetition = reproducibility.get("repetition_index")
    if type(repetition) is not int or not 0 <= repetition < plan["repetitions"]:
        raise ValueError("Trial repetition was outside the frozen design")
    if record.get("task_id") != task["task_id"] or record.get("task_category") != task["category"]:
        raise ValueError("Trial task identity differs from the frozen task")
    base_config = record.get("config")
    if not isinstance(base_config, str) or base_config not in CONFIG_ADAPTERS:
        raise ValueError("Trial configuration was outside the frozen design")
    if "variant" not in conditions and base_config not in plan["configurations"]:
        variants = [name for name, config in plan["configurations"].items()
                    if config["base_config"] == base_config]
        variant = variants[0] if len(variants) == 1 else None
    else:
        variant = conditions.get("variant", base_config)
    if not isinstance(variant, str) or variant not in plan["configurations"] or base_config != plan["configurations"][variant]["base_config"]:
        raise ValueError("Trial configuration was outside the frozen design")
    design = plan["configurations"][variant]
    is_live = plan["source_class"] == "live"
    formal = plan["split"] == "holdout" and plan["source_class"] in {"private_replay", "live"}
    unscheduled = record.get("execution", {}).get("status") == "not_run_budget"
    adapter_type = record.get("adapter_type")
    if ("adapter_type" in record or formal) and adapter_type != CONFIG_ADAPTERS[design["base_config"]]:
        raise ValueError("Trial adapter_type differs from the frozen base configuration")
    execution_mode = record.get("execution_mode", LEGACY_EXECUTION_MODE)
    if execution_mode not in (*TRIAL_EXECUTION_MODES, LEGACY_EXECUTION_MODE):
        raise ValueError("Unknown Issue #8 execution_mode")
    if execution_mode == "scripted" and plan["source_class"] != "synthetic":
        raise ValueError("Scripted execution cannot enter a live or replay experiment")
    if execution_mode == "live" and plan["source_class"] == "synthetic":
        raise ValueError("Live execution cannot enter a synthetic experiment")
    validate_skip_mode(record.get("execution", {}).get("status"), execution_mode)
    record["execution_mode"] = execution_mode
    nonexecuting = unscheduled or execution_mode == "bookkeeping_only"
    strict_identity = formal and not nonexecuting
    mode = "human" if plan["execution_mode"] == "real_user" else "automated"
    source = {"live": "live", "synthetic": "double"}.get(plan["source_class"], "recorded")
    stage = "confirmation" if plan["split"] == "holdout" else "development"
    if is_live and not nonexecuting and (
        budget.get("enabled") is not True or budget.get("opt_in") is not True
    ):
        raise ValueError("A live trial must come from an explicitly enabled real run")
    if not is_live and source == "double" and budget.get("enabled") is True:
        raise ValueError("A paid record cannot enter a synthetic experiment")
    identity = {
        "experiment_id": plan["experiment_id"], "task_version": frozen.input_sha256,
        "repetition_count": plan["repetitions"], "interleave_seed": plan["seed"],
    }
    known_checks = {"mode": mode, "source": source, "stage": stage}
    unmatched = conditions.get("conditions_not_matched", [])
    if not isinstance(unmatched, list) or not all(isinstance(item, str) for item in unmatched):
        raise ValueError("Malformed unmatched condition list")
    version_value = reproducibility.get("task_version")
    version_marker = reproducibility.get("task_version_evidence")
    if version_marker not in (None, "observed", "inferred_suite", "unknown"):
        raise ValueError("Invalid task version evidence provenance")
    # A request digest verifies the prompt, never the reference or data snapshot.
    frozen.validate_request_digest(reproducibility)
    if frozen.runner_request_sha256 and version_value == frozen.runner_request_sha256:
        reproducibility["runner_request_sha256"] = version_value
        version_value = None
    missing_task_version = version_value in (None, "<redacted>")
    inferred_task_version = missing_task_version or version_marker in ("inferred_suite", "unknown")
    if strict_identity and inferred_task_version:
        raise ValueError("Trial task_version differs from the frozen design or lacks observed evidence")
    for key, expected in identity.items():
        if key == "task_version" and missing_task_version:
            if nonexecuting:
                unmatched.append(key)
            continue
        if (strict_identity or key in reproducibility) and not _same_json(reproducibility.get(key), expected):
            raise ValueError(f"Trial {key} differs from the frozen design")
    for key, expected in known_checks.items():
        if (strict_identity or key in conditions) and not _same_json(conditions.get(key), expected):
            raise ValueError(f"Trial {key} differs from the frozen design")
    cache, cache_evidence = _cache(conditions, formal=strict_identity)
    if cache_evidence == "observed" and cache != plan["cache"]:
        raise ValueError("Trial cache differs from the frozen design")
    cache_marker = conditions.get("cache_evidence")
    if cache_marker not in (None, "observed", "inferred_plan", "unknown"):
        raise ValueError("Invalid cache evidence provenance")
    if cache_marker in ("inferred_plan", "unknown"):
        # Revalidating a record with evaluator-derived labels cannot promote
        # them to observed evidence merely because the label now exists.
        cache_evidence = cache_marker
    if strict_identity and cache_evidence != "observed":
        raise ValueError("Confirmation trial cache must be observed and match the frozen design")
    if cache_evidence == "inferred_plan" or (nonexecuting and cache_evidence != "observed"):
        cache = plan["cache"]
        cache_evidence = "inferred_plan"
    elif cache_evidence == "unknown":
        cache = "unknown"
    if unscheduled:
        unmatched.append("not_run_budget")
    if execution_mode == "bookkeeping_only" or (formal and execution_mode != "live"):
        unmatched.append("execution_mode")
    if formal and cache_evidence != "observed":
        unmatched.append("cache")
    initial_state = record.get("initial_state", {})
    if (formal or "initial_data_hash" in initial_state) and initial_state.get("initial_data_hash") != frozen.fixture_sha256:
        unmatched.append("initial_data_hash")
    reset = record.get("reset", {})
    if ((formal or "verified" in reset) and reset.get("verified") is not True) or reset.get("performed") is False:
        unmatched.append("fixture_reset")
    for key, expected in design.items():
        if key == "base_config":
            continue
        if key == "framework_version":
            values = [section[key] for section in (reproducibility, conditions) if key in section]
        else:
            values = [conditions[key]] if key in conditions else []
        compare = _limits_match if key == "limits" else _same_json
        if (formal and not values) or any(not compare(observed, expected) for observed in values):
            unmatched.append(key)
    if formal and record.get("execution", {}).get("observation_complete") is not True:
        unmatched.append("observation_complete")
    if formal or "interleaved_order" in reproducibility or "plan_size" in reproducibility:
        expected_position = order.get((task["task_id"], variant, repetition))
        if (
            type(reproducibility.get("interleaved_order")) is not int
            or reproducibility["interleaved_order"] != expected_position
            or not _same_json(reproducibility.get("plan_size"), len(order))
        ):
            unmatched.append("interleaved_order")
    conditions["conditions_not_matched"] = list(dict.fromkeys(unmatched))
    # Never use a record's alleged frozen cap. Keep the runner's observed
    # limits separate for control matching and enforce the sealed plan caps.
    conditions["frozen_limits"] = deepcopy(design["limits"])
    conditions.update(known_checks, cache=cache, cache_evidence=cache_evidence, variant=variant)
    # Local rehearsal records may lack trusted pins. This label comes from the
    # evaluator's task files and does not attest that the runner restored them.
    reproducibility["task_version"] = frozen.input_sha256
    reproducibility["task_version_evidence"] = "inferred_suite" if inferred_task_version else "observed"
    return record

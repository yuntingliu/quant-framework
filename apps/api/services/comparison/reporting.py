"""Experiment configuration fingerprinting and summary aggregation for Issue #8."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .endpoint_parser import extract_tool_endpoints, tools_dir
from .models import Adapter, Config, Limits, Status, Task, TrialRecord, _framework_version
from .redaction import redact_obj

_PROMPT_FILES = (
    Path("skills") / "alphalab-sdk-v1" / "SKILL.md",
    Path("agents") / "AlphaLab-Research-Agent.agent.json",
    Path("workspace-output.schema.json"),
)


def _sha256_canonical(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _prompt_hashes() -> Dict[str, str]:
    agent_root = tools_dir().parent
    hashes: Dict[str, str] = {}
    for rel in _PROMPT_FILES:
        path = agent_root / rel
        if path.is_file():
            hashes[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def compute_config_fingerprint(
    configs: Sequence[Config],
    tasks: Sequence[Task],
    *,
    adapters: Optional[Dict[Config, Adapter]] = None,
    model_profile: Optional[Dict[str, Any]] = None,
    limits: Optional[Limits] = None,
) -> str:
    """Compute a deterministic SHA-256 fingerprint of frozen experiment settings (without secrets)."""
    ordered_configs = sorted((c.value for c in configs))
    caps: Dict[str, Any] = {}
    if adapters:
        for cfg in sorted(adapters, key=lambda item: item.value):
            caps[cfg.value] = adapters[cfg].get_capabilities()

    try:
        endpoints = extract_tool_endpoints()
    except FileNotFoundError:
        endpoints = []

    sanitized_profile = (
        {
            "id": model_profile.get("id"),
            "model": model_profile.get("model"),
            "base_url": model_profile.get("base_url"),
        }
        if model_profile is not None
        else None
    )
    serialized_limits = (
        {
            "time_s": limits.time_s,
            "tokens": limits.tokens,
            "cost_usd": limits.cost_usd,
            "steps": limits.steps,
            "max_tool_calls": limits.max_tool_calls,
            "max_attempts": limits.max_attempts,
        }
        if limits is not None
        else None
    )
    task_specs = sorted(
        (
            {
                "task_id": t.task_id,
                "split": t.split,
                "as_of_date": t.as_of_date,
                "expected_outcome": t.expected_outcome,
                "allowed_operations": t.allowed_operations,
                "budget": t.budget,
                "user_request": t.user_request,
            }
            for t in tasks
        ),
        key=lambda item: item["task_id"],
    )
    payload = {
        "framework_version": _framework_version(),
        "configs": ordered_configs,
        "adapter_capabilities": caps,
        "tool_endpoints": endpoints,
        "prompt_files_sha256": _prompt_hashes(),
        "model_profile": sanitized_profile,
        "limits": serialized_limits,
        "tasks": task_specs,
    }
    return _sha256_canonical(payload)


def summarize_experiment(
    records: Sequence[TrialRecord],
    *,
    config_fingerprint_sha256: Optional[str] = None,
    experiment_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Aggregate per-config rates, resource totals, and paired B/C parity across TrialRecords."""
    configs_seen = sorted({r.config.value for r in records})
    tasks_seen = sorted({r.task_id for r in records})
    by_config: Dict[str, Dict[str, Any]] = {}

    for cfg_val in configs_seen:
        group = [r for r in records if r.config.value == cfg_val]
        status_counts: Dict[str, int] = {}
        failure_kinds: Dict[str, int] = {}
        unmatched: set[str] = set()
        durations: List[float] = []
        total_tokens = 0
        total_cost = 0.0
        total_executed_calls = 0
        total_retries = 0

        for rec in group:
            status = str(rec.execution.get("status", "unknown"))
            status_counts[status] = status_counts.get(status, 0) + 1
            fkind = rec.results.get("failure_kind")
            if fkind:
                failure_kinds[str(fkind)] = failure_kinds.get(str(fkind), 0) + 1
            unmatched.update(str(note) for note in rec.conditions.get("conditions_not_matched", []))
            dur = rec.timestamps.get("duration_s")
            if dur is not None:
                durations.append(float(dur))
            total_tokens += int(rec.resources.get("tokens") or 0)
            total_cost += float(rec.resources.get("cost_usd") or 0.0)
            total_executed_calls += int(rec.execution.get("executed_tool_call_count") or 0)
            total_retries += int(rec.results.get("retries") or 0)

        n = len(group)
        completed_n = status_counts.get(Status.COMPLETED.value, 0)
        by_config[cfg_val] = {
            "trials": n,
            "status_counts": status_counts,
            "completion_rate": (completed_n / n) if n else 0.0,
            "mean_duration_s": (sum(durations) / len(durations)) if durations else 0.0,
            "total_tokens": total_tokens,
            "total_cost_usd": round(total_cost, 8),
            "mean_executed_tool_calls": (total_executed_calls / n) if n else 0.0,
            "retries": total_retries,
            "failure_kinds": failure_kinds,
            "unmatched_conditions": sorted(unmatched),
        }

    b_by_pair: Dict[tuple[str, Any], TrialRecord] = {}
    c_by_pair: Dict[tuple[str, Any], TrialRecord] = {}
    for rec in records:
        key = (rec.task_id, rec.reproducibility.get("repetition_index"))
        if rec.config is Config.B:
            b_by_pair[key] = rec
        elif rec.config is Config.C:
            c_by_pair[key] = rec

    shared_keys = sorted(set(b_by_pair) & set(c_by_pair), key=lambda k: (k[0], str(k[1])))
    entry_parity = 0
    envelope_parity = 0
    for key in shared_keys:
        b_rec, c_rec = b_by_pair[key], c_by_pair[key]
        if b_rec.execution.get("financial_entry_points") == c_rec.execution.get("financial_entry_points"):
            entry_parity += 1
        if b_rec.execution.get("tool_envelopes") == c_rec.execution.get("tool_envelopes"):
            envelope_parity += 1

    pair_count = len(shared_keys)
    total_budget_usd = next(
        (r.budget.get("total_budget_usd") for r in records if r.budget.get("total_budget_usd") is not None),
        None,
    )
    total_spent_usd = round(sum(float(r.resources.get("cost_usd") or 0.0) for r in records), 8)
    within_budget = all(bool(r.budget.get("within_budget", True)) for r in records)

    resolved_experiment_id = experiment_id or next(
        (r.reproducibility.get("experiment_id") for r in records if r.reproducibility.get("experiment_id")),
        None,
    )

    summary = {
        "experiment_id": resolved_experiment_id,
        "config_fingerprint_sha256": config_fingerprint_sha256,
        "total_trials": len(records),
        "configs": configs_seen,
        "tasks": tasks_seen,
        "by_config": by_config,
        "paired_bc_parity": {
            "total_pairs": pair_count,
            "entry_point_parity_count": entry_parity,
            "entry_point_parity_rate": (entry_parity / pair_count) if pair_count else None,
            "tool_envelope_parity_count": envelope_parity,
            "tool_envelope_parity_rate": (envelope_parity / pair_count) if pair_count else None,
        },
        "budget": {
            "total_budget_usd": total_budget_usd,
            "total_spent_usd": total_spent_usd,
            "within_budget": within_budget,
        },
        "trial_ids": [r.trial_id for r in records],
    }
    return redact_obj(summary)


def write_experiment_summary(
    records: Sequence[TrialRecord],
    artifact_dir: str | Path,
    *,
    config_fingerprint_sha256: Optional[str] = None,
    experiment_id: Optional[str] = None,
) -> Path:
    """Persist redacted experiment_summary.json into artifact_dir."""
    target_dir = Path(artifact_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    summary = summarize_experiment(
        records,
        config_fingerprint_sha256=config_fingerprint_sha256,
        experiment_id=experiment_id,
    )
    out_path = target_dir / "experiment_summary.json"
    out_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out_path

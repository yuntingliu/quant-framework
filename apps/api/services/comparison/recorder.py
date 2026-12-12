"""Event and trial-level telemetry recorder and redacted disk persistence."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .budget import BudgetGuard
from .models import Adapter, Config, Limits, Status, Task, TrialLimitExceeded, TrialRecord
from .redaction import redact_obj


class TrialRecorder:
    """Captures normalized execution events and finalizes TrialRecord contracts."""

    def __init__(self):
        self.records: List[TrialRecord] = []
        self._counter = 0

    def start_trial(
        self,
        config: Config,
        task: Task,
        adapter_type: str,
        initial_state: Dict[str, Any],
        conditions: Dict[str, Any],
        reproducibility: Dict[str, Any],
    ) -> TrialRecord:
        self._counter += 1
        rec = TrialRecord(
            trial_id=f"trial_{int(time.time() * 1000)}_{self._counter:04d}",
            config=config,
            task_id=task.task_id,
            task_category=task.category,
            adapter_type=adapter_type,
            timestamps={"start": time.time()},
            reproducibility=reproducibility,
            initial_state=initial_state,
            conditions=conditions,
        )
        self.records.append(rec)
        return rec

    def record_event(self, rec: TrialRecord, event: Dict[str, Any]) -> None:
        rec.execution["events"].append(event)
        kind = event.get("type")
        if kind == "tool.proposed":
            calls = event.get("calls") or ([event.get("call")] if event.get("call") else [])
            rec.execution["proposed_tool_calls"].extend(calls)
            rec.execution["attempted_tool_call_count"] += len(calls)
        elif kind == "tool.executed":
            call = event.get("call") or {}
            rec.execution["executed_tool_calls"].append(call)
            rec.execution["tool_calls"].append(call)
            rec.execution["executed_tool_call_count"] += 1
            cmd = call.get("command")
            if cmd and "envelope" in event:
                rec.execution["tool_envelopes"][cmd] = event["envelope"]
                if not call.get("denied"):
                    rec.results["delivered_artifacts"][cmd] = event["envelope"]
        elif kind == "tool.denied":
            rec.execution["confirmations"].append(
                {"command": event.get("command"), "approved": False, "reason": event.get("reason")}
            )
        elif kind == "outputs.prepared":
            rec.execution["preparation_vs_delivery"]["prepared"] = bool(event.get("ok", True))
        elif kind == "outputs.delivered":
            rec.execution["preparation_vs_delivery"]["delivered"] = bool(event.get("ok", True))
            if "findings" in event:
                rec.execution["preparation_vs_delivery"]["findings"] = event["findings"]
                rec.results["delivered_artifacts"]["findings"] = event["findings"]
        elif kind == "terminal.outcome":
            outcome = str(event.get("outcome", rec.execution["terminal_outcome"]))
            rec.execution["terminal_outcome"] = outcome
            rec.results["semantic_outcome"] = outcome
        elif kind == "infra.error":
            rec.results["infrastructure_errors"].append(event.get("error", {}))
            rec.results["infrastructure_failure"] = True
            rec.results["failure_kind"] = "infrastructure"
        elif kind == "retry":
            rec.results["retries"] += 1
            rec.execution["attempts"] = 1 + rec.results["retries"]
        elif isinstance(kind, str) and kind.endswith(".llm_turn"):
            rec.resources.setdefault("cost_ledger", []).append(
                {
                    "turn": event.get("turn"),
                    "usage": event.get("usage", {}),
                    "cost_usd": float(event.get("cost_usd") or 0.0),
                }
            )

    def record_and_enforce(
        self,
        rec: TrialRecord,
        item: Dict[str, Any],
        limits: Limits,
        budget_guard: BudgetGuard,
    ) -> None:
        self.record_event(rec, item)
        if limits.max_attempts is not None and rec.execution["attempts"] > limits.max_attempts:
            raise TrialLimitExceeded(
                f"Attempts limit {limits.max_attempts} exceeded (attempts={rec.execution['attempts']})"
            )
        rec.resources["steps"] += 1
        if limits.steps is not None and rec.resources["steps"] > limits.steps:
            raise TrialLimitExceeded(f"Steps limit {limits.steps} exceeded")
        usage = item.get("usage") if isinstance(item, dict) else None
        if isinstance(usage, dict):
            if usage.get("prompt_tokens") is not None:
                rec.resources["prompt_tokens"] += int(usage["prompt_tokens"])
            if usage.get("completion_tokens") is not None:
                rec.resources["completion_tokens"] += int(usage["completion_tokens"])
            if usage.get("total_tokens") is not None:
                rec.resources["tokens"] += int(usage["total_tokens"])
        if limits.tokens is not None and rec.resources["tokens"] > limits.tokens:
            raise TrialLimitExceeded(f"Token limit {limits.tokens} exceeded")
        if isinstance(item, dict) and item.get("cost_usd") is not None:
            event_cost = float(item["cost_usd"])
            rec.resources["cost_usd"] += event_cost
            if not item.get("budget_charged"):
                budget_guard.add_cost(event_cost)
        if limits.cost_usd is not None and rec.resources["cost_usd"] > limits.cost_usd:
            raise TrialLimitExceeded(f"Cost limit {limits.cost_usd} USD exceeded")

    def finish_trial(self, rec: TrialRecord, status: Status) -> None:
        rec.execution["status"] = status.value
        if rec.execution["terminal_outcome"] == Status.PENDING.value:
            rec.execution["terminal_outcome"] = status.value
        rec.execution["observation_complete"] = True
        if rec.results.get("semantic_outcome") is None:
            rec.results["semantic_outcome"] = rec.execution["terminal_outcome"]
        rec.timestamps["end"] = time.time()
        rec.timestamps["duration_s"] = rec.timestamps["end"] - rec.timestamps["start"]
        rec.resources["end_to_end_seconds"] = rec.timestamps["duration_s"]
        rec.resources["cost_ledger_complete"] = not bool(rec.results.get("infrastructure_failure"))
        rec.is_complete = True

    def finalize_and_persist(
        self,
        rec: TrialRecord,
        status: Status,
        errors: List[Dict[str, Any]],
        *,
        stream: Any,
        adapter: Optional[Adapter],
        budget_guard: BudgetGuard,
        use_doubles: bool,
        env: Dict[str, str],
        artifact_dir: Optional[str],
    ) -> None:
        if stream is not None:
            stream.close()
            if stream.stop_timed_out:
                rec.results["infrastructure_errors"].append({"kind": "stop_timeout", "summary": "Adapter stop() exceeded bounded wait"})
        if errors:
            rec.results["errors"] = errors
            if rec.results.get("failure_kind") is None:
                code = errors[0]["code"]
                rec.results["failure_kind"] = (
                    "timeout"
                    if code == "TIMEOUT"
                    else "cancelled"
                    if code == "CANCELLED"
                    else "infrastructure"
                    if code == "INFRA_ERROR"
                    else "budget"
                    if code in {"LIMIT_EXCEEDED", "BUDGET_EXCEEDED", "BUDGET_OR_OPTIN"}
                    else "error"
                )
        if adapter is not None and stream is not None and stream.setup_completed:
            try:
                rec.execution["financial_entry_points"] = adapter.get_financial_entry_points()
            except Exception:
                pass
            try:
                adapter_isolated = bool(adapter.is_isolation_verified())
            except Exception:
                adapter_isolated = False
            rec.reset["adapter_isolation_verified"] = adapter_isolated
            rec.reset["verified"] = bool(rec.reset.get("setup_verified") and adapter_isolated)
        rec.execution["attempted_tool_call_count"] = max(
            rec.execution["attempted_tool_call_count"],
            budget_guard.attempted_tool_calls,
        )
        rec.execution["executed_tool_call_count"] = max(
            rec.execution["executed_tool_call_count"],
            budget_guard.executed_tool_calls,
        )
        rec.resources["cost_usd"] = max(float(rec.resources.get("cost_usd") or 0.0), budget_guard.trial_spent_usd)
        spent = budget_guard.spent_usd
        rec.budget = {
            "enabled": not use_doubles,
            "opt_in": budget_guard.opt_in,
            "total_budget_usd": budget_guard.total_budget_usd,
            "spent_usd": spent,
            "within_budget": budget_guard.total_budget_usd is None or spent <= budget_guard.total_budget_usd,
        }
        self.finish_trial(rec, status)
        persist_trial_record(rec, env, artifact_dir)


def persist_trial_record(rec: TrialRecord, env: Dict[str, str], artifact_dir: Optional[str]) -> None:
    target_dir = Path(artifact_dir) if artifact_dir is not None else Path(env["ALPHALAB_RUNTIME_DIR"]) / "trials"
    path = target_dir / f"{rec.trial_id}.json"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        rec.results.setdefault("artifacts", []).append({"kind": "trial_record", "path": str(path)})
        payload = redact_obj(rec.to_dict())
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        rec.results.setdefault("errors", []).append({"code": "PERSIST_FAILED", "summary": str(exc)})

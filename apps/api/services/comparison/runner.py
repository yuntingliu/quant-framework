"""Main ComparisonRunner orchestrating isolated paired trials and redacted persistence."""
from __future__ import annotations

import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

from .budget import BudgetGuard, _ExperimentBudget, _resolve_effective_limits
from .lifecycle import (
    _DONE,
    _POLL_INTERVAL_S,
    _AdapterError,
    _build_execution_plan,
    _build_trial_context,
    _EventStream,
)
from .models import (
    Adapter,
    BudgetExceededError,
    BudgetOptInError,
    Config,
    Limits,
    ModelEndpointError,
    Status,
    Task,
    ToolBudgetExceeded,
    TrialLimitExceeded,
    TrialRecord,
    _framework_version,
    _TrialCancelled,
    _TrialTimeout,
)
from .recorder import TrialRecorder
from .reset import ResetManager
from .tasks import TaskLoader


class ComparisonRunner:
    """Executes A/B/C trials across matched fixtures, permissions, limits, and shared USD budgets."""

    def __init__(self, loader: Optional[TaskLoader] = None, reset_mgr: Optional[ResetManager] = None):
        self.loader = loader or TaskLoader()
        self.recorder = TrialRecorder()
        self.reset_mgr = reset_mgr or ResetManager()
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(
        self,
        configs: List[Config],
        task_subset: Optional[List[str]] = None,
        *,
        split: Optional[str] = None,
        category: Optional[str] = None,
        repetitions: int = 1,
        interleave: bool = True,
        paired: bool = False,
        seed: Optional[int] = None,
        use_doubles: bool = True,
        budget_opt_in: bool = False,
        total_budget_usd: Optional[float] = None,
        adapters: Optional[Dict[Config, Adapter]] = None,
        limits: Optional[Limits] = None,
        cancel_event: Optional[threading.Event] = None,
        artifact_dir: Optional[str] = None,
        cleanup: bool = True,
        model_profile: Optional[Dict[str, Any]] = None,
        experiment_id: Optional[str] = None,
        write_summary: bool = False,
    ) -> List[TrialRecord]:
        trial_limits = limits or Limits()
        tasks = self.loader.load_subset(task_subset, split=split, category=category)
        plan, interleave_seed = _build_execution_plan(
            configs,
            tasks,
            repetitions=repetitions,
            interleave=interleave,
            paired=paired,
            seed=seed,
        )

        cancel = self._cancel_event if cancel_event is None else cancel_event
        if cancel_event is None:
            self._cancel_event.clear()

        all_caps = {c: adapters[c].get_capabilities() for c in configs if adapters and c in adapters}
        framework_version = _framework_version()
        shared_budget = _ExperimentBudget(total_budget_usd)
        results: List[TrialRecord] = []
        try:
            for plan_index, (rep, cfg, task) in enumerate(plan):
                if shared_budget.exhausted:
                    break
                env = self.reset_mgr.create_isolated_env(task, model_profile=None if use_doubles else model_profile)
                setup_verified = self.reset_mgr.verify_env(env)
                adapter = adapters.get(cfg) if adapters else None
                caps = all_caps.get(cfg, {})
                effective_limits = _resolve_effective_limits(trial_limits, task)
                execution_mode = "bookkeeping" if adapter is None else ("double" if use_doubles else "live")
                initial_state, conditions, reproducibility = _build_trial_context(
                    cfg,
                    task,
                    env,
                    caps,
                    all_caps,
                    effective_limits,
                    use_doubles=use_doubles,
                    model_profile=model_profile,
                    framework_version=framework_version,
                    rep=rep,
                    repetitions=repetitions,
                    plan_index=plan_index,
                    plan_size=len(plan),
                    interleave_seed=interleave_seed,
                    task_subset=task_subset,
                    paired=paired,
                    experiment_id=experiment_id,
                    execution_mode=execution_mode,
                )
                adapter_type = "opencode" if cfg in (Config.A, Config.B) else "conexus"
                rec = self.recorder.start_trial(cfg, task, adapter_type, initial_state, conditions, reproducibility)
                rec.execution["permissions"] = dict(task.allowed_operations)
                rec.reset = {
                    "performed": True,
                    "setup_verified": setup_verified,
                    "adapter_isolation_verified": False,
                    "verified": False,
                    "method": "temp_runtime_dir_fixture_restore_from_sdk-v1-default",
                }
                budget_guard = BudgetGuard(
                    total_budget_usd=total_budget_usd,
                    opt_in=budget_opt_in,
                    use_doubles=use_doubles,
                    max_tool_calls=effective_limits.max_tool_calls,
                    max_trial_cost_usd=effective_limits.cost_usd,
                    _shared_budget=shared_budget,
                )
                self._run_trial(rec, task, adapter, effective_limits, budget_guard, cancel, use_doubles, env, artifact_dir)
                results.append(rec)
                if cancel.is_set() or shared_budget.exhausted:
                    break
            if write_summary and artifact_dir is not None:
                from .reporting import compute_config_fingerprint, write_experiment_summary

                fingerprint = compute_config_fingerprint(
                    configs,
                    tasks,
                    adapters=adapters,
                    model_profile=None if use_doubles else model_profile,
                    limits=trial_limits,
                )
                write_experiment_summary(
                    results,
                    artifact_dir,
                    config_fingerprint_sha256=fingerprint,
                    experiment_id=experiment_id,
                )
        finally:
            if cleanup:
                self.reset_mgr.cleanup()
        return results

    def _run_trial(
        self,
        rec: TrialRecord,
        task: Task,
        adapter: Optional[Adapter],
        limits: Limits,
        budget_guard: BudgetGuard,
        cancel: threading.Event,
        use_doubles: bool,
        env: Dict[str, str],
        artifact_dir: Optional[str],
    ) -> None:
        status = Status.COMPLETED
        errors: List[Dict[str, Any]] = []
        stream: Optional[_EventStream] = None
        rec.resources = {
            "steps": 0,
            "tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost_usd": 0.0,
            "cost_ledger": [],
            "cost_ledger_complete": True,
            "end_to_end_seconds": 0.0,
        }
        try:
            if cancel.is_set():
                raise _TrialCancelled()
            budget_guard.check_real_run()
            if adapter is None:
                status = Status.SKIPPED
                rec.execution["terminal_outcome"] = "bookkeeping_only"
                rec.results["semantic_outcome"] = "bookkeeping_only"
            else:
                deadline = None if limits.time_s is None else time.monotonic() + float(limits.time_s)
                stream = _EventStream(adapter, task, limits, rec.initial_state, use_doubles, budget_guard).start()
                self._consume_events(rec, stream, limits, budget_guard, cancel, deadline)
        except _TrialCancelled:
            status = Status.CANCELLED
            errors.append({"code": "CANCELLED", "summary": "Trial cancelled by caller"})
        except (_TrialTimeout, TimeoutError, subprocess.TimeoutExpired) as exc:
            status = Status.TIMEOUT
            msg = (
                str(exc)
                if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) and str(exc)
                else f"Trial exceeded its {limits.time_s}s time limit"
            )
            errors.append({"code": "TIMEOUT", "summary": msg})
        except (TrialLimitExceeded, ToolBudgetExceeded) as exc:
            status = Status.FAILED
            errors.append({"code": "LIMIT_EXCEEDED", "summary": str(exc)})
        except BudgetExceededError as exc:
            status = Status.FAILED
            errors.append({"code": "BUDGET_EXCEEDED", "summary": str(exc)})
        except BudgetOptInError as exc:
            status = Status.FAILED
            errors.append({"code": "BUDGET_OR_OPTIN", "summary": str(exc)})
        except ModelEndpointError as exc:
            status = Status.FAILED
            rec.results["infrastructure_failure"] = True
            rec.results["failure_kind"] = "infrastructure"
            errors.append({"code": "INFRA_ERROR", "summary": str(exc)})
        except RuntimeError as exc:
            status = Status.FAILED
            code = "BUDGET_EXCEEDED" if "Budget exceeded" in str(exc) else "BUDGET_OR_OPTIN"
            errors.append({"code": code, "summary": str(exc)})
        except Exception as exc:
            status = Status.FAILED
            errors.append({"code": "ERROR", "summary": str(exc)})
        finally:
            self.recorder.finalize_and_persist(
                rec,
                status,
                errors,
                stream=stream,
                adapter=adapter,
                budget_guard=budget_guard,
                use_doubles=use_doubles,
                env=env,
                artifact_dir=artifact_dir,
            )

    def _consume_events(
        self,
        rec: TrialRecord,
        stream: _EventStream,
        limits: Limits,
        budget_guard: BudgetGuard,
        cancel: threading.Event,
        deadline: Optional[float],
    ) -> None:
        while True:
            if cancel.is_set():
                raise _TrialCancelled()
            wait_s = _POLL_INTERVAL_S
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _TrialTimeout()
                wait_s = min(_POLL_INTERVAL_S, remaining)
            try:
                item = stream.get(wait_s)
            except _TrialTimeout:
                if deadline is not None and time.monotonic() >= deadline:
                    raise _TrialTimeout() from None
                continue
            if deadline is not None and time.monotonic() >= deadline:
                raise _TrialTimeout()
            if item is _DONE:
                return
            if isinstance(item, _AdapterError):
                raise item.error
            self.recorder.record_and_enforce(rec, item, limits, budget_guard)

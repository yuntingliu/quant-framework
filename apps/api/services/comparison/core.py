from __future__ import annotations

import json
import os
import queue
import random
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from .redaction import redact_obj

_POLL_INTERVAL_S = 0.05
_DONE = object()
# Upper bound for the `setup` phase when neither setup_timeout_s nor time_s applies.
_SETUP_TIMEOUT_DEFAULT_S = 30.0
# Upper bound for `adapter.stop()` when neither stop_timeout_s nor time_s applies.
_STOP_TIMEOUT_DEFAULT_S = 1.0
# Tolerance for floating-point budget comparisons.
_BUDGET_EPS = 1e-9


class Config(str, Enum):
    A = "A"  # OpenCode + SDK/project docs, no financial tools
    B = "B"  # OpenCode + same financial skills and equivalent financial tools (MUST load tool JSONs)
    C = "C"  # Conexus single agent
    D = "D"  # later


class Status(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


@dataclass
class Limits:
    time_s: Optional[float] = None
    tokens: Optional[int] = None
    cost_usd: Optional[float] = None
    steps: Optional[int] = None
    # Bound the `setup` phase alone; default min(time_s remaining, _SETUP_TIMEOUT_DEFAULT_S).
    setup_timeout_s: Optional[float] = None
    # Bound `adapter.stop()` alone; default time_s, else _STOP_TIMEOUT_DEFAULT_S.
    stop_timeout_s: Optional[float] = None


@dataclass
class Task:
    task_id: str
    category: str
    difficulty: str = "medium"
    user_request: str = ""
    starting_files: List[str] = field(default_factory=list)
    permitted_operations: List[str] = field(default_factory=list)
    budget: Dict[str, Any] = field(default_factory=dict)
    required_outputs: List[str] = field(default_factory=list)
    pass_conditions: List[str] = field(default_factory=list)
    distinguish_refusal_clarification_failure: bool = True
    fixtures: Dict[str, Any] = field(default_factory=dict)


class TaskLoader:
    def __init__(self, tasks: Optional[List[Task]] = None):
        self._tasks = tasks or self._default_stubs()

    def _default_stubs(self) -> List[Task]:
        cats = ["data_diagnosis_repair", "factor_implementation", "strategy_backtesting",
                "risk_execution_explanation", "result_auditing", "failure_recovery"]
        tasks = []
        for c in cats:
            tasks.append(Task(task_id=f"stub_{c}", category=c, user_request=f"Stub task for {c}"))
        return tasks

    def load_subset(self, subset: Optional[List[str]] = None) -> List[Task]:
        if not subset:
            return list(self._tasks)
        ids = set(subset)
        return [t for t in self._tasks if t.task_id in ids]


@dataclass
class TrialRecord:
    trial_id: str
    config: Config
    task_id: str
    task_category: str
    adapter_type: str
    timestamps: Dict[str, Any] = field(default_factory=dict)
    reproducibility: Dict[str, Any] = field(default_factory=dict)
    initial_state: Dict[str, Any] = field(default_factory=dict)
    conditions: Dict[str, Any] = field(default_factory=dict)
    execution: Dict[str, Any] = field(default_factory=lambda: {"status": Status.PENDING.value, "events": [], "tool_calls": [], "financial_entry_points": [], "permissions": [], "accessible_assets": [], "confirmations": []})
    results: Dict[str, Any] = field(default_factory=lambda: {"outputs": {}, "artifacts": [], "errors": [], "retries": 0})
    resources: Dict[str, Any] = field(default_factory=dict)
    budget: Dict[str, Any] = field(default_factory=lambda: {"enabled": False, "opt_in": False, "total_budget_usd": None, "spent_usd": 0.0, "within_budget": True})
    reset: Dict[str, Any] = field(default_factory=lambda: {"performed": False, "verified": False, "method": "temp_runtime_dir_fresh_project_from_sdk-v1-default"})
    is_complete: bool = False
    # Whether the trial was bookkeeping-only, scripted, or live.
    execution_mode: str = "bookkeeping_only"

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "trial_id": self.trial_id,
            "run_id": None,
            "config": self.config.value,
            "task_id": self.task_id,
            "task_category": self.task_category,
            "adapter_type": self.adapter_type,
            "timestamps": self.timestamps,
            "reproducibility": self.reproducibility,
            "initial_state": self.initial_state,
            "conditions": self.conditions,
            "execution": self.execution,
            "results": self.results,
            "resources": self.resources,
            "budget": self.budget,
            "reset": self.reset,
            "is_complete": self.is_complete,
            "execution_mode": self.execution_mode,
        }
        return d


class Adapter(ABC):
    @abstractmethod
    def setup(self, task: Task, limits: Limits, initial_state: Dict[str, Any], use_doubles: bool) -> None:
        pass

    @abstractmethod
    def run(self, task: Task, limits: Limits, budget_guard: "BudgetGuard") -> Iterator[Dict[str, Any]]:
        pass

    @abstractmethod
    def stop(self) -> None:
        pass

    @abstractmethod
    def get_capabilities(self) -> Dict[str, Any]:
        pass

    @abstractmethod
    def get_financial_entry_points(self) -> List[Dict[str, Any]]:
        pass


class BudgetExceeded(RuntimeError):
    """Raised when total spend would exceed total_budget_usd."""


class BudgetGuard:
    """Shared spend ledger for a whole experiment.

    One instance is created per ``ComparisonRunner.run()`` call and shared by every trial,
    so ``total_budget_usd`` applies to the experiment total, not per trial. Two cost paths
    are reconciled without double-counting (see ``ComparisonRunner``): adapters charge
    through :meth:`add_cost`, and/or events carry ``cost_usd``; per trial the runner takes
    ``max(adapter_reported, event_reported)`` and charges any event-only remainder here.
    """

    def __init__(self, total_budget_usd: Optional[float] = None, opt_in: bool = False, use_doubles: bool = True):
        self.total_budget_usd = total_budget_usd
        self.opt_in = opt_in
        self.use_doubles = use_doubles
        self.spent_usd = 0.0
        # Largest single-trial cost observed so far; default per-trial reserve.
        self.max_trial_cost_usd = 0.0

    def check_real_run(self) -> None:
        if self.use_doubles:
            return
        if not self.opt_in:
            raise RuntimeError("Real runs require explicit opt-in")
        if self.total_budget_usd is None:
            raise RuntimeError("Real runs require a stated budget")

    def add_cost(self, cost_usd: float) -> None:
        self.spent_usd += float(cost_usd)
        if self.total_budget_usd is not None and self.spent_usd > self.total_budget_usd + _BUDGET_EPS:
            raise BudgetExceeded("Budget exceeded")

    def remaining_usd(self) -> Optional[float]:
        if self.total_budget_usd is None:
            return None
        return self.total_budget_usd - self.spent_usd

    def within_budget(self) -> bool:
        return self.total_budget_usd is None or self.spent_usd <= self.total_budget_usd + _BUDGET_EPS


class ResetManager:
    def __init__(self):
        self._tmpdirs = []

    def create_isolated_env(self) -> Dict[str, str]:
        td = tempfile.mkdtemp(prefix="alphalab_cmp_")
        self._tmpdirs.append(td)
        env = {
            "ALPHALAB_RUNTIME_DIR": os.path.join(td, "runtime"),
            "ALPHALAB_CACHE_DIR": os.path.join(td, "cache"),
            "CONEXUS_LOCAL_ROOT": os.path.join(td, "conexus_local"),
            "ALPHALAB_MODEL_PROVIDERS_FILE": os.path.join(td, "secrets", "model-providers.json"),
        }
        for k in ["ALPHALAB_RUNTIME_DIR", "ALPHALAB_CACHE_DIR", "CONEXUS_LOCAL_ROOT"]:
            os.makedirs(env[k], exist_ok=True)
        os.makedirs(os.path.dirname(env["ALPHALAB_MODEL_PROVIDERS_FILE"]), exist_ok=True)
        # write empty/minimal providers file
        with open(env["ALPHALAB_MODEL_PROVIDERS_FILE"], "w", encoding="utf-8") as f:
            json.dump({"profiles": [], "active_id": None}, f)
        return env

    def cleanup(self):
        import shutil
        for td in self._tmpdirs:
            try:
                shutil.rmtree(td, ignore_errors=True)
            except Exception:
                pass
        self._tmpdirs = []


class TrialRecorder:
    def __init__(self):
        self.records: List[TrialRecord] = []
        self._counter = 0

    def start_trial(self, config: Config, task: Task, adapter_type: str, initial_state: Dict[str, Any], conditions: Dict[str, Any], reproducibility: Dict[str, Any]) -> TrialRecord:
        self._counter += 1
        rec = TrialRecord(
            trial_id=f"trial_{int(time.time()*1000)}_{self._counter:04d}",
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

    def record_event(self, rec: TrialRecord, event: Dict[str, Any]):
        rec.execution["events"].append(event)

    def finish_trial(self, rec: TrialRecord, status: Status, results: Optional[Dict[str, Any]] = None, resources: Optional[Dict[str, Any]] = None):
        rec.execution["status"] = status.value
        rec.timestamps["end"] = time.time()
        rec.timestamps["duration_s"] = rec.timestamps["end"] - rec.timestamps["start"]
        if results:
            rec.results = results
        if resources:
            rec.resources = resources
        rec.is_complete = True


class _TrialCancelled(Exception):
    pass


class _TrialTimeout(Exception):
    """Time limit hit in `phase` (one of: setup, run, stop)."""

    def __init__(self, message: str = "", phase: str = "run"):
        super().__init__(message)
        self.phase = phase


class _TrialLimitExceeded(Exception):
    pass


def _has_code(errors: List[Dict[str, Any]], code: str) -> bool:
    return any(err.get("code") == code for err in errors if isinstance(err, dict))


def _adapter_observed_cache_dir(adapter: Adapter) -> Optional[str]:
    """Best-effort read of the cache path the adapter says it saw (echo for reset verification)."""
    value = getattr(adapter, "observed_cache_dir", None)
    if value:
        return str(value)
    getter = getattr(adapter, "get_observed_cache_dir", None)
    if callable(getter):
        try:
            value = getter()
            if value:
                return str(value)
        except Exception:
            pass
    for env_attr in ("observed_env", "observed_environment"):
        env = getattr(adapter, env_attr, None)
        if isinstance(env, dict):
            value = env.get("ALPHALAB_CACHE_DIR")
            if value:
                return str(value)
    env_getter = getattr(adapter, "get_observed_env", None)
    if callable(env_getter):
        try:
            env = env_getter()
            if isinstance(env, dict):
                value = env.get("ALPHALAB_CACHE_DIR")
                if value:
                    return str(value)
        except Exception:
            pass
    return None


def _call_with_timeout(fn, timeout_s: Optional[float]):
    """Run ``fn()`` in a daemon thread; return ``(completed_in_time, error)``.

    A blocked ``fn`` cannot prevent the caller from continuing; the thread is left running
    (daemon) if it does not finish in ``timeout_s``. ``timeout_s=None`` waits unbounded.
    """
    done = threading.Event()
    box: Dict[str, BaseException] = {}

    def _wrapper() -> None:
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001 - forwarded, never swallowed
            box["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=_wrapper, name="comparison-phase", daemon=True)
    thread.start()
    if timeout_s is None:
        completed = done.wait()
    else:
        completed = done.wait(max(0.0, float(timeout_s)))
    return completed, box.get("error")


class _AdapterError:
    __slots__ = ("error",)

    def __init__(self, error: BaseException):
        self.error = error


class _EventStream:
    """Consume an adapter's event generator in a worker thread.

    The runner enforces cancellation and limits from the consuming thread, so a slow or hanging
    adapter cannot block the caller. ``close()`` signals stop and joins with a bounded wait.
    """

    def __init__(self, adapter: Adapter, task: Task, limits: Limits, budget_guard: BudgetGuard):
        self._adapter = adapter
        self._task = task
        self._limits = limits
        self._budget_guard = budget_guard
        self._queue: "queue.Queue[Any]" = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._pump, name="comparison-adapter", daemon=True)

    def start(self) -> "_EventStream":
        self._thread.start()
        return self

    def _pump(self) -> None:
        try:
            for event in self._adapter.run(self._task, self._limits, self._budget_guard):
                if self._stop.is_set():
                    break
                self._queue.put(event)
        except BaseException as exc:  # forwarded to the runner, never swallowed
            self._queue.put(_AdapterError(exc))
        finally:
            self._queue.put(_DONE)

    def get(self, timeout: Optional[float]) -> Any:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            raise _TrialTimeout() from None

    def close(self) -> None:
        """Stop consuming events and join the worker; does NOT call adapter.stop()."""
        self._stop.set()
        self._thread.join(timeout=1.0)


class ComparisonRunner:
    def __init__(self, loader: Optional[TaskLoader] = None):
        self.loader = loader or TaskLoader()
        self.recorder = TrialRecorder()
        self.reset_mgr = ResetManager()
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        """Ask the current run to stop after the trial in flight."""
        self._cancel_event.set()

    def run(self, configs: List[Config], task_subset: Optional[List[str]] = None, repetitions: int = 1,
            interleave: bool = True, seed: Optional[int] = None,
            use_doubles: bool = True, budget_opt_in: bool = False,
            total_budget_usd: Optional[float] = None, adapters: Optional[Dict[Config, Adapter]] = None,
            limits: Optional[Limits] = None, cancel_event: Optional[threading.Event] = None,
            artifact_dir: Optional[str] = None, cleanup: bool = True,
            per_trial_reserve_usd: Optional[float] = None) -> List[TrialRecord]:
        trial_limits = limits or Limits()
        tasks = self.loader.load_subset(task_subset)
        # build plan
        plan = [(rep, cfg, t) for rep in range(repetitions) for cfg in configs for t in tasks]
        interleave_seed: Optional[int] = None
        if interleave:
            interleave_seed = random.randrange(0, 2**31) if seed is None else int(seed)
            random.Random(interleave_seed).shuffle(plan)
        cancel = self._cancel_event if cancel_event is None else cancel_event
        if cancel_event is None:
            self._cancel_event.clear()
        results: List[TrialRecord] = []
        # ONE shared budget ledger for the whole experiment; total_budget_usd is NOT per trial.
        budget_guard = BudgetGuard(total_budget_usd=total_budget_usd, opt_in=budget_opt_in, use_doubles=use_doubles)
        try:
            for plan_index, (rep, cfg, task) in enumerate(plan):
                # Stop scheduling trials when the remaining budget cannot cover more work.
                # Reserve = per_trial_reserve_usd if set, else largest cost observed so far.
                if budget_guard.total_budget_usd is not None:
                    reserve = (per_trial_reserve_usd if per_trial_reserve_usd is not None
                               else budget_guard.max_trial_cost_usd)
                    remaining = budget_guard.remaining_usd()
                    if remaining is not None and (remaining <= _BUDGET_EPS or remaining < reserve):
                        # Record every unscheduled trial instead of silently omitting it.
                        for rem_index in range(plan_index, len(plan)):
                            rem_rep, rem_cfg, rem_task = plan[rem_index]
                            rem_adapter = adapters.get(rem_cfg) if adapters else None
                            results.append(self._record_unscheduled_trial(
                                rem_cfg, rem_task, rem_rep, repetitions, rem_index, len(plan),
                                interleave_seed, task_subset, budget_guard, use_doubles, rem_adapter,
                                remaining, trial_limits))
                        break
                # Cancellation is checked before dispatch; a pre-cancelled trial runs nothing.
                env = self.reset_mgr.create_isolated_env()
                initial_state = {"project_id": f"cmp_{task.task_id}_{rep}", "runtime_dir": env["ALPHALAB_RUNTIME_DIR"],
                                 "initial_data_hash": "stub", "limits": {}, "data_profile": "runtime",
                                 "cache_dir": env["ALPHALAB_CACHE_DIR"],
                                 "conexus_local_root": env["CONEXUS_LOCAL_ROOT"], "model_providers_file": env["ALPHALAB_MODEL_PROVIDERS_FILE"],
                                 # complete trial environment passed to adapters (nothing else is read from the parent env)
                                 "env": dict(env), "isolated_env": dict(env)}
                conditions = {"cold_start": True, "warm_cache": False, "cache_labels": ["cold"], "conditions_not_matched": [],
                              "limits": {"time_s": trial_limits.time_s, "tokens": trial_limits.tokens, "cost_usd": trial_limits.cost_usd,
                                         "steps": trial_limits.steps, "setup_timeout_s": trial_limits.setup_timeout_s,
                                         "stop_timeout_s": trial_limits.stop_timeout_s}}
                reproducibility = {"task_subset": task_subset, "repetition_index": rep, "repetition_count": repetitions,
                                   "interleaved_order": plan_index, "plan_size": len(plan), "interleave_seed": interleave_seed}
                adapter = adapters.get(cfg) if adapters else None
                adapter_type = "opencode" if cfg in (Config.A, Config.B) else "conexus"
                rec = self.recorder.start_trial(cfg, task, adapter_type, initial_state, conditions, reproducibility)
                rec.execution_mode = "bookkeeping_only" if adapter is None else ("scripted" if use_doubles else "live")
                self._run_trial(rec, task, adapter, trial_limits, budget_guard, cancel, use_doubles, env, artifact_dir)
                results.append(rec)
                if cancel.is_set():
                    break
        finally:
            if cleanup:
                self.reset_mgr.cleanup()
        return results

    def _record_unscheduled_trial(self, config: Config, task: Task, repetition_index: int,
                                  repetition_count: int, plan_index: int, plan_size: int,
                                  interleave_seed: Optional[int], task_subset: Optional[List[str]],
                                  budget_guard: BudgetGuard, use_doubles: bool,
                                  adapter: Optional[Adapter], remaining_usd: float,
                                  trial_limits: Limits) -> TrialRecord:
        """A trial that was NOT scheduled because remaining budget cannot cover more work."""
        adapter_type = "opencode" if config in (Config.A, Config.B) else "conexus"
        initial_state = {"project_id": f"cmp_{task.task_id}_{repetition_index}", "data_profile": "runtime"}
        reproducibility = {"task_subset": task_subset, "repetition_index": repetition_index,
                           "repetition_count": repetition_count, "interleaved_order": plan_index,
                           "plan_size": plan_size, "interleave_seed": interleave_seed}
        rec = self.recorder.start_trial(config, task, adapter_type, initial_state, {}, reproducibility)
        rec.execution_mode = "bookkeeping_only" if adapter is None else ("scripted" if use_doubles else "live")
        rec.execution["status"] = "not_run_budget"
        rec.results["errors"] = [{"code": "NOT_RUN_BUDGET",
                                  "summary": ("not scheduled: remaining budget "
                                              f"{remaining_usd:.6f} USD cannot cover more work "
                                              f"(reserve; total_budget_usd={budget_guard.total_budget_usd})")}]
        rec.budget = {
            "enabled": not use_doubles,
            "opt_in": budget_guard.opt_in,
            "total_budget_usd": budget_guard.total_budget_usd,
            "spent_usd": 0.0,
            "total_spent_usd": budget_guard.spent_usd,
            "remaining_usd": remaining_usd,
            "within_budget": budget_guard.within_budget(),
        }
        rec.reset = {"performed": False, "verified": False,
                     "method": "temp_runtime_dir_fresh_project_from_sdk-v1-default",
                     "reason": "trial not scheduled; no isolated environment created"}
        rec.conditions["limits"] = {"time_s": trial_limits.time_s, "tokens": trial_limits.tokens,
                                    "cost_usd": trial_limits.cost_usd, "steps": trial_limits.steps}
        rec.timestamps["end"] = time.time()
        rec.timestamps["duration_s"] = 0.0
        rec.is_complete = True
        return rec

    def _run_trial(self, rec: TrialRecord, task: Task, adapter: Optional[Adapter], limits: Limits,
                   budget_guard: BudgetGuard, cancel: threading.Event, use_doubles: bool,
                   env: Dict[str, str], artifact_dir: Optional[str]) -> None:
        status = Status.COMPLETED
        errors: List[Dict[str, Any]] = []
        stream: Optional[_EventStream] = None
        rec.resources = {"steps": 0, "tokens": 0, "cost_usd": 0.0}
        # Field: whether this trial was bookkeeping-only, scripted, or live.
        rec.execution_mode = "bookkeeping_only" if adapter is None else ("scripted" if use_doubles else "live")
        intended_cache_dir = env.get("ALPHALAB_CACHE_DIR")
        guard_spent_at_start = budget_guard.spent_usd
        setup_completed = adapter is None
        trial_started_mono = time.monotonic()
        deadline = None if limits.time_s is None else trial_started_mono + float(limits.time_s)
        # time_s (whole-trial wall clock) covers `setup` + `run`; `stop` has its own bound.
        try:
            # Cancellation is checked BEFORE dispatch: a pre-cancelled trial must not
            # call adapter.setup() or adapter.run().
            if cancel.is_set():
                raise _TrialCancelled()
            budget_guard.check_real_run()
            if adapter is not None:
                setup_timeout = self._setup_timeout_s(limits, deadline)
                completed, setup_error = _call_with_timeout(
                    lambda: adapter.setup(task, limits, rec.initial_state, use_doubles), setup_timeout)
                if not completed:
                    raise _TrialTimeout(f"setup timed out after {setup_timeout}s", phase="setup")
                if setup_error is not None:
                    raise setup_error
                setup_completed = True
                stream = _EventStream(adapter, task, limits, budget_guard).start()
                self._consume_events(rec, stream, limits, cancel, deadline)
        except _TrialCancelled:
            status = Status.CANCELLED
            errors.append({"code": "CANCELLED", "summary": "Trial cancelled by caller"})
        except _TrialTimeout as exc:
            status = Status.TIMEOUT
            phase = getattr(exc, "phase", "run")
            summary = str(exc) or (f"Trial exceeded its {limits.time_s}s time limit" if phase == "run" else "Trial timed out")
            errors.append({"code": "TIMEOUT", "summary": summary, "phase": phase})
        except _TrialLimitExceeded as exc:
            status = Status.FAILED
            errors.append({"code": "LIMIT_EXCEEDED", "summary": str(exc)})
        except TimeoutError as exc:
            status = Status.TIMEOUT
            errors.append({"code": "TIMEOUT", "summary": str(exc) or "Adapter timed out", "phase": "run"})
        except BudgetExceeded as exc:
            status = Status.FAILED
            errors.append({"code": "BUDGET_EXCEEDED", "summary": str(exc)})
        except RuntimeError as exc:
            status = Status.FAILED
            code = "BUDGET_EXCEEDED" if "Budget exceeded" in str(exc) else "BUDGET_OR_OPTIN"
            errors.append({"code": code, "summary": str(exc)})
        except Exception as exc:
            status = Status.FAILED
            errors.append({"code": "ERROR", "summary": str(exc)})
        finally:
            # Bounded stop: a blocked adapter.stop() must not prevent the terminal record.
            if adapter is not None:
                stop_timeout = self._stop_timeout_s(limits)
                try:
                    stop_done, _stop_error = _call_with_timeout(adapter.stop, stop_timeout)
                except Exception:
                    stop_done = True
                if not stop_done:
                    status = Status.TIMEOUT
                    errors.append({"code": "TIMEOUT",
                                   "summary": f"adapter.stop() timed out after {stop_timeout}s",
                                   "phase": "stop"})
            if stream is not None:
                stream.close()
            # Reconcile the two cost-reporting paths without double-counting.
            adapter_spend = max(0.0, budget_guard.spent_usd - guard_spent_at_start)
            event_spend = float(rec.resources.get("cost_usd") or 0.0)
            trial_cost = max(adapter_spend, event_spend)
            extra = trial_cost - adapter_spend
            if extra > 0:
                budget_guard.spent_usd += extra
            budget_guard.max_trial_cost_usd = max(budget_guard.max_trial_cost_usd, trial_cost)
            if not budget_guard.within_budget() and not _has_code(errors, "BUDGET_EXCEEDED"):
                status = Status.FAILED
                errors.append({"code": "BUDGET_EXCEEDED",
                               "summary": (f"Total spend {budget_guard.spent_usd:.6f} USD exceeds "
                                           f"total budget {budget_guard.total_budget_usd} USD")})
            rec.budget = {
                "enabled": not use_doubles,
                "opt_in": budget_guard.opt_in,
                "total_budget_usd": budget_guard.total_budget_usd,
                "spent_usd": trial_cost,
                "total_spent_usd": budget_guard.spent_usd,
                "within_budget": budget_guard.within_budget(),
                "cost_sources": {
                    "adapter_reported_usd": adapter_spend,
                    "event_reported_usd": event_spend,
                    "reconciliation": "max(adapter_reported_usd, event_reported_usd); no double-counting",
                },
            }
            if errors:
                rec.results["errors"] = errors
            if adapter is not None:
                try:
                    rec.execution["financial_entry_points"] = adapter.get_financial_entry_points()
                except Exception:
                    pass
            rec.reset = self._build_reset_record(adapter, intended_cache_dir, setup_completed)
            self.recorder.finish_trial(rec, status)
            self._persist(rec, env, artifact_dir)

    @staticmethod
    def _setup_timeout_s(limits: Limits, deadline: Optional[float]) -> Optional[float]:
        """Bound for `setup`: explicit setup_timeout_s, clamped to remaining trial time."""
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        if limits.setup_timeout_s is not None:
            return limits.setup_timeout_s if remaining is None else min(limits.setup_timeout_s, remaining)
        if remaining is not None:
            return min(remaining, _SETUP_TIMEOUT_DEFAULT_S)
        return _SETUP_TIMEOUT_DEFAULT_S

    @staticmethod
    def _stop_timeout_s(limits: Limits) -> float:
        """Bound for `adapter.stop()`: explicit stop_timeout_s, else time_s, else default."""
        if limits.stop_timeout_s is not None:
            return float(limits.stop_timeout_s)
        if limits.time_s is not None:
            return float(limits.time_s)
        return _STOP_TIMEOUT_DEFAULT_S

    def _build_reset_record(self, adapter: Optional[Adapter], intended_cache_dir: Optional[str],
                            setup_completed: bool) -> Dict[str, Any]:
        """reset.verified=true ONLY after confirming the adapter actually used the intended state.

        Confirmation = the adapter echoes the isolated cache path it saw (attribute
        ``observed_cache_dir`` / ``observed_env['ALPHALAB_CACHE_DIR']`` or a
        ``get_observed_cache_dir()`` / ``get_observed_env()`` method) and it matches
        ``intended_cache_dir``. Bookkeeping-only trials (no adapter) are never verified.
        """
        record: Dict[str, Any] = {
            "performed": True,
            "verified": False,
            "method": "temp_runtime_dir_fresh_project_from_sdk-v1-default",
            "bookkeeping_only": adapter is None,
            "intended_cache_dir": intended_cache_dir,
            "observed_cache_dir": None,
            "checked": [],
        }
        checked: List[str] = []
        if adapter is None:
            checked.append("no adapter was executed; nothing about adapter state can be verified")
            record["checked"] = checked
            record["reason"] = "bookkeeping-only trial: no adapter to confirm intended state"
            return record
        observed_cache_dir = _adapter_observed_cache_dir(adapter)
        record["observed_cache_dir"] = observed_cache_dir
        checked.append("adapter.setup was called with the complete trial environment including isolated cache path")
        checked.append("adapter echoes the cache path it saw (observed_cache_dir / observed_env ALPHALAB_CACHE_DIR)")
        checked.append("observed cache path matches intended isolated cache path")
        intended_norm = os.path.normcase(os.path.abspath(intended_cache_dir)) if intended_cache_dir else None
        observed_norm = os.path.normcase(os.path.abspath(observed_cache_dir)) if observed_cache_dir else None
        cache_match = intended_norm is not None and observed_norm == intended_norm
        verified = bool(setup_completed and cache_match)
        record["verified"] = verified
        record["checked"] = checked
        if verified:
            record["reason"] = "adapter confirmed it used the intended isolated cache path"
        else:
            missing = []
            if not setup_completed:
                missing.append("adapter.setup did not complete")
            if not observed_cache_dir:
                missing.append("adapter did not echo a cache path")
            elif not cache_match:
                missing.append(f"observed cache path {observed_cache_dir!r} != intended {intended_cache_dir!r}")
            record["reason"] = "; ".join(missing) or "not verified"
        return record

    def _consume_events(self, rec: TrialRecord, stream: _EventStream, limits: Limits,
                        cancel: threading.Event, deadline: Optional[float] = None) -> None:
        while True:
            if cancel.is_set():
                raise _TrialCancelled()
            try:
                item = stream.get(_POLL_INTERVAL_S)
            except _TrialTimeout:
                if deadline is not None and time.monotonic() >= deadline:
                    raise _TrialTimeout(f"Trial exceeded its {limits.time_s}s time limit", phase="run") from None
                continue
            if deadline is not None and time.monotonic() >= deadline:
                raise _TrialTimeout(f"Trial exceeded its {limits.time_s}s time limit", phase="run")
            if item is _DONE:
                return
            if isinstance(item, _AdapterError):
                raise item.error
            self.recorder.record_event(rec, item)
            rec.resources["steps"] += 1
            if limits.steps is not None and rec.resources["steps"] > limits.steps:
                raise _TrialLimitExceeded(f"Steps limit {limits.steps} exceeded")
            usage = item.get("usage") if isinstance(item, dict) else None
            if isinstance(usage, dict) and usage.get("total_tokens") is not None:
                rec.resources["tokens"] += int(usage["total_tokens"])
            if limits.tokens is not None and rec.resources["tokens"] > limits.tokens:
                raise _TrialLimitExceeded(f"Token limit {limits.tokens} exceeded")
            if isinstance(item, dict) and item.get("cost_usd") is not None:
                rec.resources["cost_usd"] += float(item["cost_usd"])
            if limits.cost_usd is not None and rec.resources["cost_usd"] > limits.cost_usd:
                raise _TrialLimitExceeded(f"Cost limit {limits.cost_usd} USD exceeded")

    def _persist(self, rec: TrialRecord, env: Dict[str, str], artifact_dir: Optional[str]) -> None:
        target_dir = Path(artifact_dir) if artifact_dir is not None else Path(env["ALPHALAB_RUNTIME_DIR"]) / "trials"
        path = target_dir / f"{rec.trial_id}.json"
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            rec.results.setdefault("artifacts", []).append({"kind": "trial_record", "path": str(path)})
            payload = redact_obj(rec.to_dict())
            path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        except OSError as exc:
            rec.results.setdefault("errors", []).append({"code": "PERSIST_FAILED", "summary": str(exc)})

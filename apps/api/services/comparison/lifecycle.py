"""Adapter worker thread lifecycle, execution plan builder, and trial condition metadata."""
from __future__ import annotations

import queue
import random
import threading
from typing import Any, Dict, List, Optional, Tuple

from .budget import BudgetGuard
from .models import Adapter, Config, Limits, Task, _sha256_json, _TrialTimeout

_POLL_INTERVAL_S = 0.05
_DONE = object()


class _AdapterError:
    __slots__ = ("error",)

    def __init__(self, error: BaseException):
        self.error = error


def _stop_adapter_bounded(adapter: Adapter, timeout_s: float = 0.5) -> bool:
    """Invoke adapter.stop() on a daemon helper thread so a hanging stop() cannot block closure."""

    def _call_stop() -> None:
        try:
            adapter.stop()
        except Exception:
            pass

    stopper = threading.Thread(target=_call_stop, name="comparison-adapter-stop", daemon=True)
    stopper.start()
    stopper.join(timeout=timeout_s)
    return not stopper.is_alive()


class _EventStream:
    """Run adapter.setup() and adapter.run() in a worker thread with bounded stop wait."""

    def __init__(
        self,
        adapter: Adapter,
        task: Task,
        limits: Limits,
        initial_state: Dict[str, Any],
        use_doubles: bool,
        budget_guard: BudgetGuard,
        *,
        stop_timeout_s: float = 0.5,
    ):
        self._adapter = adapter
        self._task = task
        self._limits = limits
        self._initial_state = initial_state
        self._use_doubles = use_doubles
        self._budget_guard = budget_guard
        self._stop_timeout_s = float(stop_timeout_s)
        self._queue: "queue.Queue[Any]" = queue.Queue()
        self._stop = threading.Event()
        self.setup_completed = False
        self.stop_timed_out = False
        self._thread = threading.Thread(target=self._pump, name="comparison-adapter", daemon=True)

    def start(self) -> "_EventStream":
        self._thread.start()
        return self

    def _pump(self) -> None:
        try:
            if self._stop.is_set():
                return
            self._adapter.setup(self._task, self._limits, self._initial_state, self._use_doubles)
            self.setup_completed = True
            if self._stop.is_set():
                return
            for event in self._adapter.run(self._task, self._limits, self._budget_guard):
                if self._stop.is_set():
                    break
                self._queue.put(event)
        except BaseException as exc:
            self._queue.put(_AdapterError(exc))
        finally:
            self._queue.put(_DONE)

    def get(self, timeout: Optional[float]) -> Any:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            raise _TrialTimeout() from None

    def close(self) -> None:
        self._stop.set()
        stopped_cleanly = _stop_adapter_bounded(self._adapter, timeout_s=self._stop_timeout_s)
        self.stop_timed_out = not stopped_cleanly
        self._thread.join(timeout=self._stop_timeout_s)


def _unmatched_conditions(
    cfg: Config,
    caps: Dict[str, Any],
    all_caps: Dict[Config, Dict[str, Any]],
    model_profile: Optional[Dict[str, Any]],
) -> List[str]:
    notes: List[str] = []
    if not caps.get("has_financial_tools", False):
        notes.append("capability_absent:no_financial_tools")
    models = {c: item.get("model_id") for c, item in all_caps.items() if item.get("model_id")}
    if len(set(models.values())) > 1:
        notes.append("model_id_differs_across_configs")
    if model_profile is None:
        notes.append("model_unpinned:test_double_mode")
    if cfg in (Config.A, Config.B) and Config.C in all_caps:
        notes.append("harness_differs:opencode_vs_conexus")
    live_caps = {
        c: (item.get("max_tokens"), item.get("max_live_turns"))
        for c, item in all_caps.items()
        if item.get("max_tokens") is not None or item.get("max_live_turns") is not None
    }
    if len(set(live_caps.values())) > 1:
        notes.append("live_caps_differ_across_configs")
    return notes


def _build_execution_plan(
    configs: List[Config],
    tasks: List[Task],
    *,
    repetitions: int,
    interleave: bool,
    paired: bool,
    seed: Optional[int],
) -> Tuple[List[Tuple[int, Config, Task]], Optional[int]]:
    if not interleave:
        return [(rep, cfg, task) for rep in range(repetitions) for cfg in configs for task in tasks], None
    interleave_seed = random.randrange(0, 2**31) if seed is None else int(seed)
    rng = random.Random(interleave_seed)
    if paired:
        plan: List[Tuple[int, Config, Task]] = []
        for rep in range(repetitions):
            for task in tasks:
                block = list(configs)
                rng.shuffle(block)
                for cfg in block:
                    plan.append((rep, cfg, task))
        return plan, interleave_seed
    plan = [(rep, cfg, task) for rep in range(repetitions) for cfg in configs for task in tasks]
    rng.shuffle(plan)
    return plan, interleave_seed


def _build_trial_context(
    cfg: Config,
    task: Task,
    env: Dict[str, str],
    caps: Dict[str, Any],
    all_caps: Dict[Config, Dict[str, Any]],
    effective_limits: Limits,
    *,
    use_doubles: bool,
    model_profile: Optional[Dict[str, Any]],
    framework_version: str,
    rep: int,
    repetitions: int,
    plan_index: int,
    plan_size: int,
    interleave_seed: Optional[int],
    task_subset: Optional[List[str]],
    paired: bool,
    experiment_id: Optional[str],
    execution_mode: str,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    isolated_env_vars = {k: v for k, v in env.items() if not k.startswith("_")}
    initial_state = {
        "project_id": f"cmp_{task.task_id}_{rep}",
        "runtime_dir": env["ALPHALAB_RUNTIME_DIR"],
        "app_data_dir": env["ALPHALAB_APP_DATA_DIR"],
        "cache_dir": env["ALPHALAB_CACHE_DIR"],
        "fixture_id": env["_fixture_id"],
        "initial_data_hash": env["_initial_data_hash"],
        "data_profile": "runtime",
        "conexus_local_root": env["CONEXUS_LOCAL_ROOT"],
        "model_providers_file": env["ALPHALAB_MODEL_PROVIDERS_FILE"],
        "env": isolated_env_vars,
    }
    conditions = {
        "cache": "cold",
        "mode": "automated",
        "execution_mode": execution_mode,
        "source": execution_mode,
        "stage": "confirmation" if task.split == "holdout" else "development",
        "framework_version": framework_version,
        "cold_start": True,
        "warm_cache": False,
        "cache_labels": ["cold"],
        "model_id": (model_profile or {}).get("model") if not use_doubles else "test-double",
        "provider": (model_profile or {}).get("id") if not use_doubles else "test-double",
        "provider_base_url": (model_profile or {}).get("base_url") if not use_doubles else None,
        "reasoning_settings": {"temperature": 0.0} if not use_doubles else {},
        "web_search_enabled": False,
        "search_policy": "disabled",
        "has_financial_tools": caps.get("has_financial_tools", cfg is not Config.A),
        "permissions_sha256": _sha256_json(task.allowed_operations),
        "assets_sha256": _sha256_json({"fixture_id": env["_fixture_id"], "initial_data_hash": env["_initial_data_hash"]}),
        "conditions_not_matched": _unmatched_conditions(cfg, caps, all_caps, None if use_doubles else model_profile),
        "limits": {
            "time_s": effective_limits.time_s,
            "tokens": effective_limits.tokens,
            "cost_usd": effective_limits.cost_usd,
            "steps": effective_limits.steps,
            "max_tool_calls": effective_limits.max_tool_calls,
            "max_attempts": effective_limits.max_attempts,
            "max_output_tokens": caps.get("max_tokens"),
            "max_live_turns": caps.get("max_live_turns"),
        },
    }
    reproducibility = {
        "task_subset": task_subset,
        "split": task.split,
        "paired": paired,
        "repetition_index": rep,
        "repetition_count": repetitions,
        "interleaved_order": plan_index,
        "plan_size": plan_size,
        "interleave_seed": interleave_seed,
        "framework_version": framework_version,
        "task_version": _sha256_json({"task_id": task.task_id, "user_request": task.user_request, "as_of_date": task.as_of_date}),
    }
    if experiment_id is not None:
        reproducibility["experiment_id"] = experiment_id
    return initial_state, conditions, reproducibility

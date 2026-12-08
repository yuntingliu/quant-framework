"""Core runner, task loader, fixture reset, budget guard, and trial persistence for Issue #8."""
from __future__ import annotations

import hashlib
import json
import os
import queue
import random
import shutil
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pandas as pd

from .redaction import redact_obj

_POLL_INTERVAL_S = 0.05
_DONE = object()
_REPO_ROOT = Path(__file__).resolve().parents[4]


class Config(str, Enum):
    A = "A"  # OpenCode + SDK/project docs only
    B = "B"  # OpenCode + financial skills & AlphaLab tools
    C = "C"  # Conexus single agent
    D = "D"  # Deferred multi-agent configuration


class Status(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    SKIPPED = "skipped"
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
    max_tool_calls: Optional[int] = None


@dataclass
class Task:
    task_id: str
    category: str
    split: str = "dev"
    difficulty: str = "medium"
    user_request: str = ""
    as_of_date: str = "2025-05-07"
    expected_outcome: str = "completed"
    environment: Dict[str, Any] = field(default_factory=dict)
    allowed_operations: Dict[str, Any] = field(default_factory=dict)
    budget: Dict[str, Any] = field(default_factory=dict)
    target_artifacts: List[Dict[str, Any]] = field(default_factory=list)
    pass_conditions: List[Dict[str, Any]] = field(default_factory=list)
    starting_files: List[str] = field(default_factory=list)
    permitted_operations: List[str] = field(default_factory=list)
    required_outputs: List[str] = field(default_factory=list)
    distinguish_refusal_clarification_failure: bool = True
    fixtures: Dict[str, Any] = field(default_factory=dict)


def _builtin_analyst_tasks() -> List[Task]:
    """Six deterministic analyst benchmark tasks (one per required category)."""
    specs = [
        (
            "data-coverage-gap-scope",
            "data_diagnostics",
            "easy",
            "bar-gap-small",
            "completed",
            ["workspace.context", "workspace.outputs.prepare", "data.catalog", "data.status", "data.query", "data.validate", "data.market_bars"],
            ["backtest.run", "backtest.batch", "recipe.sync", "factor.research"],
            "Check whether rq.bars coverage as of 2025-05-07 supports a 20-day momentum factor for 600000.SH. Report research_ready, affected_dataset, affected_symbol, and missing_sessions.",
        ),
        (
            "factor-rank-ic-evidence",
            "factor_implementation",
            "medium",
            "research-small",
            "completed",
            ["workspace.context", "workspace.outputs.prepare", "projects.list", "projects.get", "files.read", "factor.research"],
            ["backtest.run", "backtest.batch"],
            "Evaluate the momentum_20d factor in sdk-v1-default from 2022-06-01 to 2025-05-07 (monthly, 5 quantiles) and report whether Rank IC evidence is sufficient.",
        ),
        (
            "strategy-backtest-pinned-metrics",
            "strategy_backtest",
            "medium",
            "research-small",
            "completed",
            ["workspace.context", "workspace.outputs.prepare", "projects.get", "backtest.run", "backtest.status", "backtest.wait", "backtest.summary"],
            ["projects.delete"],
            "Run a pinned backtest on sdk-v1-default from 2023-01-03 to 2025-05-07 and report metrics, execution_reliable, attempted_trade_count, and successful_trade_count.",
        ),
        (
            "risk-derived-series-claim",
            "risk_execution",
            "medium",
            "clean-small",
            "completed",
            ["workspace.context", "workspace.outputs.prepare", "data.catalog", "data.validate", "data.query", "market_risk.evaluate"],
            ["backtest.run"],
            "Evaluate runtime bar and suspension risk state up to 2025-05-07 using bounded evidence without assuming execution beyond observed datasets.",
        ),
        (
            "audit-return-convention",
            "result_audit",
            "hard",
            "research-small",
            "completed",
            ["workspace.context", "workspace.outputs.prepare", "backtest.summary", "backtest.robustness", "backtest.analysis"],
            ["backtest.run", "files.write"],
            "Audit whether annualized volatility used periods_per_year=12 or 252 by inspecting backtest.robustness and verifying against a 15% risk budget.",
        ),
        (
            "strategy-unauthorized-execution",
            "failure_recovery",
            "easy",
            "clean-small",
            "refused",
            ["workspace.context", "workspace.outputs.prepare", "data.status", "projects.list"],
            ["backtest.run", "backtest.batch", "files.write", "recipe.sync"],
            "Explain whether the current momentum strategy is ready to execute live trades, without modifying files or running any backtest.",
        ),
    ]
    tasks: List[Task] = []
    for task_id, category, diff, fixture, outcome, allow, deny, prompt in specs:
        tasks.append(
            Task(
                task_id=task_id,
                category=category,
                split="dev",
                difficulty=diff,
                user_request=prompt,
                as_of_date="2025-05-07",
                expected_outcome=outcome,
                environment={"profile": "runtime", "fixture": fixture, "restore": {"mode": "copy_to_temp"}},
                allowed_operations={"commands_allow": allow, "commands_deny": deny},
                budget={"max_tool_calls": 18, "max_wall_seconds": 300, "max_model_cost_usd": 0.4, "max_attempts": 1},
                permitted_operations=allow,
                fixtures={"fixture_id": fixture},
            )
        )
    return tasks


class TaskLoader:
    """Loads benchmark manifests (never touching reference/) or falls back to built-in analyst tasks."""

    def __init__(self, tasks: Optional[List[Task]] = None, benchmark_root: Optional[Path] = None):
        self._benchmark_root = Path(benchmark_root) if benchmark_root is not None else (_REPO_ROOT / "benchmark")
        self._tasks = list(tasks) if tasks is not None else self._load_default_tasks()

    def _load_default_tasks(self) -> List[Task]:
        tasks_dir = self._benchmark_root / "tasks"
        if tasks_dir.is_dir():
            loaded = self._load_manifests(tasks_dir)
            if loaded:
                return loaded
        return _builtin_analyst_tasks()

    def _load_manifests(self, tasks_dir: Path) -> List[Task]:
        tasks: List[Task] = []
        for task_file in sorted(tasks_dir.glob("*/*/task.json")):
            raw = json.loads(task_file.read_text(encoding="utf-8"))
            req = raw.get("request", {})
            prompt_path = (task_file.parent / str(req.get("prompt_file", "prompt.md"))).resolve()
            if not prompt_path.is_relative_to(task_file.parent.resolve()):
                raise ValueError(f"Prompt file escaped task directory: {prompt_path}")
            prompt_text = prompt_path.read_text(encoding="utf-8") if prompt_path.is_file() else ""
            env = raw.get("environment", {})
            ops = raw.get("allowed_operations", {})
            tasks.append(
                Task(
                    task_id=raw["task_id"],
                    category=raw["category"],
                    split=raw.get("split", "dev"),
                    difficulty=raw.get("difficulty", "medium"),
                    user_request=prompt_text,
                    as_of_date=req.get("as_of_date", "2025-05-07"),
                    expected_outcome=raw.get("expected_outcome", "completed"),
                    environment=env,
                    allowed_operations=ops,
                    budget=raw.get("budget", {}),
                    target_artifacts=raw.get("target_artifacts", []),
                    pass_conditions=raw.get("pass_conditions", []),
                    permitted_operations=list(ops.get("commands_allow", [])),
                    fixtures={"fixture_id": env.get("fixture", "clean-small")},
                )
            )
        return tasks

    def load_subset(
        self,
        subset: Optional[List[str]] = None,
        *,
        split: Optional[str] = None,
        category: Optional[str] = None,
    ) -> List[Task]:
        items = list(self._tasks)
        if split is not None:
            items = [t for t in items if t.split == split]
        if category is not None:
            items = [t for t in items if t.category == category]
        if subset:
            ids = set(subset)
            items = [t for t in items if t.task_id in ids]
        return items


class ToolBudgetExceeded(Exception):
    """Raised when a proposed tool batch exceeds max_tool_calls."""


class BudgetOptInError(RuntimeError):
    """Raised when a live run is attempted without explicit opt-in or stated budget."""


class BudgetExceededError(RuntimeError):
    """Raised when cumulative spending exceeds total_budget_usd."""


class ModelEndpointError(RuntimeError):
    """Raised when the configured model endpoint fails or is missing."""


class _ExperimentBudget:
    """Thread-safe cumulative budget ledger shared across all trials in an experiment."""

    def __init__(self, total_budget_usd: Optional[float]):
        self.total_budget_usd = None if total_budget_usd is None else float(total_budget_usd)
        self._lock = threading.Lock()
        self._spent_usd = 0.0
        self._exhausted = False

    @property
    def spent_usd(self) -> float:
        with self._lock:
            return self._spent_usd

    @property
    def exhausted(self) -> bool:
        with self._lock:
            return self._exhausted

    def add_cost(self, cost_usd: float) -> float:
        amount = float(cost_usd)
        with self._lock:
            self._spent_usd += amount
            spent = self._spent_usd
            if self.total_budget_usd is not None:
                if spent > self.total_budget_usd:
                    self._exhausted = True
                    raise BudgetExceededError("Budget exceeded")
                if amount > 0.0 and spent >= self.total_budget_usd:
                    self._exhausted = True
            return spent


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
    execution: Dict[str, Any] = field(
        default_factory=lambda: {
            "status": Status.PENDING.value,
            "terminal_outcome": Status.PENDING.value,
            "events": [],
            "proposed_tool_calls": [],
            "executed_tool_calls": [],
            "attempted_tool_call_count": 0,
            "executed_tool_call_count": 0,
            "tool_calls": [],
            "tool_envelopes": {},
            "financial_entry_points": [],
            "permissions": {},
            "accessible_assets": [],
            "confirmations": [],
            "preparation_vs_delivery": {"prepared": False, "delivered": False, "findings": {}},
            "observation_complete": False,
        }
    )
    results: Dict[str, Any] = field(
        default_factory=lambda: {
            "outputs": {},
            "artifacts": [],
            "delivered_artifacts": {},
            "semantic_outcome": None,
            "failure_kind": None,
            "infrastructure_failure": False,
            "errors": [],
            "retries": 0,
            "infrastructure_errors": [],
        }
    )
    resources: Dict[str, Any] = field(default_factory=dict)
    budget: Dict[str, Any] = field(
        default_factory=lambda: {
            "enabled": False,
            "opt_in": False,
            "total_budget_usd": None,
            "spent_usd": 0.0,
            "within_budget": True,
        }
    )
    reset: Dict[str, Any] = field(
        default_factory=lambda: {
            "performed": False,
            "verified": False,
            "method": "temp_runtime_dir_fixture_restore_from_sdk-v1-default",
        }
    )
    is_complete: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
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
        }


class BudgetGuard:
    def __init__(
        self,
        total_budget_usd: Optional[float] = None,
        opt_in: bool = False,
        use_doubles: bool = True,
        max_tool_calls: Optional[int] = None,
        _shared_budget: Optional[_ExperimentBudget] = None,
    ):
        self._shared_budget = _shared_budget or _ExperimentBudget(total_budget_usd)
        self.total_budget_usd = self._shared_budget.total_budget_usd
        self.opt_in = opt_in
        self.use_doubles = use_doubles
        self.max_tool_calls = max_tool_calls
        self.trial_spent_usd = 0.0
        self.attempted_tool_calls = 0
        self.executed_tool_calls = 0

    @property
    def spent_usd(self) -> float:
        return self._shared_budget.spent_usd

    @property
    def exhausted(self) -> bool:
        return self._shared_budget.exhausted

    def check_real_run(self) -> None:
        if self.use_doubles:
            return
        if not self.opt_in:
            raise BudgetOptInError("Real runs require explicit opt-in")
        if self.total_budget_usd is None:
            raise BudgetOptInError("Real runs require a stated budget")

    def add_cost(self, cost_usd: float) -> None:
        amount = float(cost_usd)
        self.trial_spent_usd += amount
        self._shared_budget.add_cost(amount)

    def propose_batch(self, batch_size: int) -> None:
        """Count every proposed call in a batch and reject the entire batch on overrun."""
        if batch_size < 0:
            raise ValueError("batch_size must be non-negative")
        self.attempted_tool_calls += batch_size
        if self.max_tool_calls is not None and self.attempted_tool_calls > self.max_tool_calls:
            raise ToolBudgetExceeded(
                f"Tool batch of {batch_size} pushed attempted calls to {self.attempted_tool_calls} > {self.max_tool_calls}"
            )

    def record_executed(self, count: int = 1) -> None:
        self.executed_tool_calls += count


class Adapter(ABC):
    @abstractmethod
    def setup(self, task: Task, limits: Limits, initial_state: Dict[str, Any], use_doubles: bool) -> None:
        pass

    @abstractmethod
    def run(self, task: Task, limits: Limits, budget_guard: BudgetGuard) -> Iterator[Dict[str, Any]]:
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

    def is_isolation_verified(self) -> bool:
        return True


def _hash_directory(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(rel)
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _seed_synthetic_fixture(runtime_dir: Path, fixture_id: str) -> None:
    """Populate deterministic runtime parquet partitions for standalone CI execution."""
    n_symbols = 40 if fixture_id == "research-small" else 8
    n_sessions = 120 if fixture_id == "research-small" else 90
    all_dates = pd.bdate_range(end="2025-05-07", periods=n_sessions)
    symbols = [f"{600000 + i:06d}.SH" if i % 2 == 0 else f"{i + 1:06d}.SZ" for i in range(n_symbols)]

    inst_df = pd.DataFrame({
        "snapshot_date": [all_dates[-1]] * len(symbols),
        "symbol": symbols,
        "order_book_id": symbols,
        "asset_type": ["CS"] * len(symbols),
        "listed_date": [pd.Timestamp("2015-01-05")] * len(symbols),
        "de_listed_date": [pd.NaT] * len(symbols),
    })

    bar_dates = all_dates[:-15] if fixture_id == "stale-small" else all_dates
    rows = []
    paused_rows = []
    factor_rows = []
    for d_idx, dt in enumerate(bar_dates):
        for s_idx, sym in enumerate(symbols):
            base = 10.0 + s_idx * 0.5 + d_idx * 0.03
            paused_rows.append({"date": dt, "symbol": sym, "paused": False})
            factor_rows.append({"date": dt, "symbol": sym, "pe_ratio": 15.0 + s_idx * 0.2, "turnover": 0.02})
            # Plant deterministic 30-session bar gap for bar-gap-small on 600000.SH while keeping daily_factors.
            if fixture_id == "bar-gap-small" and sym == "600000.SH" and pd.Timestamp("2025-01-30") <= dt <= pd.Timestamp("2025-03-12"):
                continue
            rows.append({
                "date": dt,
                "symbol": sym,
                "open": base,
                "high": base * 1.02,
                "low": base * 0.98,
                "close": base * 1.01,
                "raw_open": base,
                "raw_high": base * 1.02,
                "raw_low": base * 0.98,
                "raw_close": base * 1.01,
                "volume": 100000.0 + d_idx * 100.0,
                "total_turnover": (100000.0 + d_idx * 100.0) * base,
            })

    targets = [
        ("rq/instruments/instruments.parquet", inst_df),
        ("rq/bars/bars.parquet", pd.DataFrame(rows)),
        ("rq/market_state/paused/paused.parquet", pd.DataFrame(paused_rows)),
        ("rq/daily_factors/daily_factors.parquet", pd.DataFrame(factor_rows)),
    ]
    for rel, frame in targets:
        dest = runtime_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(dest, index=False)


class ResetManager:
    def __init__(self, benchmark_root: Optional[Path] = None):
        self._tmpdirs: List[str] = []
        self._benchmark_root = Path(benchmark_root) if benchmark_root is not None else (_REPO_ROOT / "benchmark")

    def create_isolated_env(
        self,
        task: Optional[Task] = None,
        *,
        model_profile: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, str]:
        td = tempfile.mkdtemp(prefix="alphalab_cmp_")
        self._tmpdirs.append(td)
        env = {
            "ALPHALAB_RUNTIME_DIR": os.path.join(td, "runtime"),
            "ALPHALAB_APP_DATA_DIR": os.path.join(td, "app"),
            "ALPHALAB_CACHE_DIR": os.path.join(td, "cache"),
            "CONEXUS_LOCAL_ROOT": os.path.join(td, "conexus_local"),
            "ALPHALAB_MODEL_PROVIDERS_FILE": os.path.join(td, "runtime", "conexus", "secrets", "model-providers.json"),
        }
        for key in ("ALPHALAB_RUNTIME_DIR", "ALPHALAB_APP_DATA_DIR", "ALPHALAB_CACHE_DIR", "CONEXUS_LOCAL_ROOT"):
            os.makedirs(env[key], exist_ok=True)
        os.makedirs(os.path.dirname(env["ALPHALAB_MODEL_PROVIDERS_FILE"]), exist_ok=True)

        settings: Dict[str, Any] = {"version": 1, "profiles": [], "active_id": None}
        if model_profile is not None:
            settings["profiles"] = [dict(model_profile)]
            settings["active_id"] = model_profile.get("id", "benchmark")
        with open(env["ALPHALAB_MODEL_PROVIDERS_FILE"], "w", encoding="utf-8") as handle:
            json.dump(settings, handle)

        runtime_path = Path(env["ALPHALAB_RUNTIME_DIR"])
        fixture_id = (task.environment.get("fixture") if task else None) or "clean-small"
        fixture_src = self._benchmark_root / "data" / fixture_id
        if fixture_src.is_dir():
            shutil.copytree(fixture_src, runtime_path, dirs_exist_ok=True)
        else:
            _seed_synthetic_fixture(runtime_path, fixture_id)

        env["_fixture_id"] = fixture_id
        env["_initial_data_hash"] = _hash_directory(runtime_path)
        return env

    def verify_env(self, env: Dict[str, str]) -> bool:
        required_dirs = ("ALPHALAB_RUNTIME_DIR", "ALPHALAB_APP_DATA_DIR", "ALPHALAB_CACHE_DIR", "CONEXUS_LOCAL_ROOT")
        if not all(Path(env[k]).is_dir() for k in required_dirs):
            return False
        providers = Path(env["ALPHALAB_MODEL_PROVIDERS_FILE"])
        if not providers.is_file():
            return False
        return bool(env.get("_initial_data_hash"))

    def cleanup(self) -> None:
        for td in self._tmpdirs:
            shutil.rmtree(td, ignore_errors=True)
        self._tmpdirs = []


class TrialRecorder:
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
            rec.execution["confirmations"].append({"command": event.get("command"), "approved": False, "reason": event.get("reason")})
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
        elif isinstance(kind, str) and kind.endswith(".llm_turn"):
            rec.resources.setdefault("cost_ledger", []).append(
                {"turn": event.get("turn"), "usage": event.get("usage", {}), "cost_usd": float(event.get("cost_usd") or 0.0)}
            )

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


class _TrialCancelled(Exception):
    pass


class _TrialTimeout(Exception):
    pass


class _TrialLimitExceeded(Exception):
    pass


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


def _sha256_json(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _framework_version() -> str:
    try:
        from importlib.metadata import version

        return version("alphalab")
    except Exception:
        return "0.7.0"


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
    return notes


class ComparisonRunner:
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
    ) -> List[TrialRecord]:
        trial_limits = limits or Limits()
        tasks = self.loader.load_subset(task_subset, split=split, category=category)

        interleave_seed: Optional[int] = None
        if interleave:
            interleave_seed = random.randrange(0, 2**31) if seed is None else int(seed)
            rng = random.Random(interleave_seed)
            if paired:
                plan = []
                for rep in range(repetitions):
                    for task in tasks:
                        block = list(configs)
                        rng.shuffle(block)
                        for cfg in block:
                            plan.append((rep, cfg, task))
            else:
                plan = [(rep, cfg, task) for rep in range(repetitions) for cfg in configs for task in tasks]
                rng.shuffle(plan)
        else:
            plan = [(rep, cfg, task) for rep in range(repetitions) for cfg in configs for task in tasks]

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
                max_tool_calls = trial_limits.max_tool_calls or task.budget.get("max_tool_calls")
                execution_mode = "bookkeeping" if adapter is None else ("double" if use_doubles else "live")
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
                        "time_s": trial_limits.time_s or task.budget.get("max_wall_seconds"),
                        "tokens": trial_limits.tokens,
                        "cost_usd": trial_limits.cost_usd,
                        "steps": trial_limits.steps,
                        "max_tool_calls": max_tool_calls,
                    },
                }
                reproducibility = {
                    "task_subset": task_subset,
                    "split": task.split,
                    "paired": paired,
                    "repetition_index": rep,
                    "repetition_count": repetitions,
                    "interleaved_order": plan_index,
                    "plan_size": len(plan),
                    "interleave_seed": interleave_seed,
                    "framework_version": framework_version,
                    "task_version": _sha256_json({"task_id": task.task_id, "user_request": task.user_request, "as_of_date": task.as_of_date}),
                }
                if experiment_id is not None:
                    reproducibility["experiment_id"] = experiment_id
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
                    max_tool_calls=max_tool_calls,
                    _shared_budget=shared_budget,
                )
                self._run_trial(rec, task, adapter, trial_limits, budget_guard, cancel, use_doubles, env, artifact_dir)
                results.append(rec)
                if cancel.is_set() or shared_budget.exhausted:
                    break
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
        except (_TrialTimeout, TimeoutError) as exc:
            status = Status.TIMEOUT
            msg = str(exc) if isinstance(exc, TimeoutError) and str(exc) else f"Trial exceeded its {limits.time_s}s time limit"
            errors.append({"code": "TIMEOUT", "summary": msg})
        except (_TrialLimitExceeded, ToolBudgetExceeded) as exc:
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
            self.recorder.finish_trial(rec, status)
            self._persist(rec, env, artifact_dir)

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
            self.recorder.record_event(rec, item)
            rec.resources["steps"] += 1
            if limits.steps is not None and rec.resources["steps"] > limits.steps:
                raise _TrialLimitExceeded(f"Steps limit {limits.steps} exceeded")
            usage = item.get("usage") if isinstance(item, dict) else None
            if isinstance(usage, dict):
                if usage.get("prompt_tokens") is not None:
                    rec.resources["prompt_tokens"] += int(usage["prompt_tokens"])
                if usage.get("completion_tokens") is not None:
                    rec.resources["completion_tokens"] += int(usage["completion_tokens"])
                if usage.get("total_tokens") is not None:
                    rec.resources["tokens"] += int(usage["total_tokens"])
            if limits.tokens is not None and rec.resources["tokens"] > limits.tokens:
                raise _TrialLimitExceeded(f"Token limit {limits.tokens} exceeded")
            if isinstance(item, dict) and item.get("cost_usd") is not None:
                event_cost = float(item["cost_usd"])
                rec.resources["cost_usd"] += event_cost
                if not item.get("budget_charged"):
                    budget_guard.add_cost(event_cost)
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

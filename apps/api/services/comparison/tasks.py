"""Benchmark task manifests and built-in analyst task definitions."""
from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional

from .models import _REPO_ROOT, Task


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

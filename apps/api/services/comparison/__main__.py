"""Command-line entry point for running deterministic or live A/B/C comparison experiments."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional, Sequence

from .adapters import create_adapter
from .models import Config, Limits
from .reporting import compute_config_fingerprint, summarize_experiment
from .runner import ComparisonRunner
from .tasks import TaskLoader


def _parse_configs(raw: str) -> List[Config]:
    configs: List[Config] = []
    for token in raw.split(","):
        cleaned = token.strip().upper()
        if not cleaned:
            continue
        try:
            cfg = Config(cleaned)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"Unsupported config '{cleaned}' (expected A, B, or C)") from exc
        if cfg is Config.D:
            raise argparse.ArgumentTypeError("Config D is deferred and not supported for execution")
        if cfg not in configs:
            configs.append(cfg)
    if not configs:
        raise argparse.ArgumentTypeError("At least one configuration must be specified")
    return configs


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m apps.api.services.comparison",
        description="Run paired A/B/C AlphaLab comparison experiments and emit experiment_summary.json.",
    )
    parser.add_argument("--configs", type=_parse_configs, default=_parse_configs("A,B,C"), help="Comma-separated configs (e.g. A,B,C)")
    parser.add_argument("--mode", choices=("double", "live"), default="double", help="Execution mode (default: double)")
    parser.add_argument("--tasks", nargs="+", default=None, help="Optional subset of task IDs")
    parser.add_argument("--split", default=None, help="Filter tasks by split (e.g. dev, holdout)")
    parser.add_argument("--category", default=None, help="Filter tasks by category")
    parser.add_argument("--repetitions", type=int, default=1, help="Repetitions per task/config")
    parser.add_argument("--paired", action=argparse.BooleanOptionalAction, default=True, help="Keep paired A/B/C blocks together")
    parser.add_argument("--interleave", action=argparse.BooleanOptionalAction, default=True, help="Shuffle execution order with seed")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for interleaving")
    parser.add_argument("--out", "--artifact-dir", dest="artifact_dir", default=None, help="Directory to persist trial JSONs and experiment_summary.json")
    parser.add_argument("--budget-opt-in", action="store_true", help="Explicit opt-in required for --mode live")
    parser.add_argument("--total-budget-usd", type=float, default=None, help="Total USD budget cap across all trials")
    parser.add_argument("--time-s", type=float, default=None, help="Per-trial wall-clock limit override (seconds)")
    parser.add_argument("--tokens", type=int, default=None, help="Per-trial token limit override")
    parser.add_argument("--steps", type=int, default=None, help="Per-trial event step limit override")
    parser.add_argument("--max-tool-calls", type=int, default=None, help="Per-trial tool call limit override")
    parser.add_argument("--max-cost-usd", type=float, default=None, help="Per-trial USD cost limit override")
    parser.add_argument("--max-attempts", type=int, default=None, help="Per-trial attempts limit override")
    parser.add_argument("--max-tokens", type=int, default=128, help="Max output tokens per LLM turn in live mode")
    parser.add_argument("--max-live-turns", type=int, default=3, help="Max LLM turns per trial in live mode")
    parser.add_argument("--experiment-id", default=None, help="Optional experiment identifier")
    parser.add_argument("--benchmark-root", default=None, help="Optional path to benchmark task/fixture root")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    loader = TaskLoader(benchmark_root=Path(args.benchmark_root)) if args.benchmark_root else TaskLoader()
    runner = ComparisonRunner(loader=loader)
    adapters = {
        cfg: create_adapter(cfg, max_tokens=args.max_tokens, max_live_turns=args.max_live_turns)
        for cfg in args.configs
    }
    limits = Limits(
        time_s=args.time_s,
        tokens=args.tokens,
        cost_usd=args.max_cost_usd,
        steps=args.steps,
        max_tool_calls=args.max_tool_calls,
        max_attempts=args.max_attempts,
    )
    use_doubles = args.mode == "double"
    model_profile = None
    if not use_doubles:
        from apps.api.services import model_provider_service

        model_profile = model_provider_service.active_profile()

    records = runner.run(
        args.configs,
        task_subset=args.tasks,
        split=args.split,
        category=args.category,
        repetitions=args.repetitions,
        interleave=args.interleave,
        paired=args.paired,
        seed=args.seed,
        use_doubles=use_doubles,
        budget_opt_in=args.budget_opt_in,
        total_budget_usd=args.total_budget_usd,
        adapters=adapters,
        limits=limits,
        artifact_dir=args.artifact_dir,
        model_profile=model_profile,
        experiment_id=args.experiment_id,
        write_summary=bool(args.artifact_dir),
    )
    tasks = loader.load_subset(args.tasks, split=args.split, category=args.category)
    fingerprint = compute_config_fingerprint(
        args.configs,
        tasks,
        adapters=adapters,
        model_profile=model_profile,
        limits=limits,
    )
    summary = summarize_experiment(
        records,
        config_fingerprint_sha256=fingerprint,
        experiment_id=args.experiment_id,
    )
    if args.artifact_dir:
        summary["summary_path"] = str(Path(args.artifact_dir) / "experiment_summary.json")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

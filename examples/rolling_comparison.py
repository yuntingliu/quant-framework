"""Compare moving-average selection with a fixed window on offline market data.

To add the independent 30-stock sensitivity study, run
python examples/rolling_research.py RUN_DIR/comparison.json RUN_DIR
with the bundled historical market data available. Open RUN_DIR/Research.html.
"""

import argparse
import json
import os
import time
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import mkdtemp

import numpy as np
import pandas as pd

SIGNAL = '''
@signal(id="moving_average", schedule=Daily.at("close"))
def moving_average(context, state, *, window: int = 20):
    history = context.history("close", window=window)
    scores = history.mean() * float("nan")
    if len(history) == window:
        scores = history.iloc[-1] / history.mean() - 1
    return SignalResult(selected=list(scores[scores > 0].index), scores=scores, state=state)
'''


def synthetic_bars():
    dates = pd.bdate_range("2023-11-01", "2024-12-31")
    day = np.arange(len(dates))
    close = 20 + 0.01 * day + np.sin(day / 6) + 0.45 * np.sin(day / 1.7)
    opening = np.r_[close[0], close[:-1]]
    bars = pd.DataFrame({
        "date": dates, "symbol": "000001.SZ", "open": opening, "close": close,
        "high": np.maximum(opening, close), "low": np.minimum(opening, close),
        "limit_up": opening * 1.1, "limit_down": opening * 0.9,
        "volume": 100_000_000.0, "amount": close * 100_000_000,
    })
    return bars


def sample_bars():
    data = Path(__file__).resolve().parents[1] / "data"
    manifest = json.loads((data / "manifest.json").read_text(encoding="utf-8"))
    symbols = manifest["symbols"][:3]
    if symbols != ["600519.SH", "002594.SZ", "000858.SZ"]:
        raise ValueError("Expected the original three main-board sample stocks")
    bars = pd.read_parquet(data / "market" / "bars.parquet", filters=[("symbol", "in", symbols)])
    bars = bars[bars.date.between("2023-09-01", "2024-12-31")].sort_values(["date", "symbol"])
    if (bars.duplicated(["date", "symbol"]).any() or not bars.groupby("date").size().eq(3).all()
            or bars.empty or not (bars[["open", "close", "volume", "amount"]] > 0).all().all()):
        raise ValueError("The bundled example requires a complete, liquid three-stock panel")
    # The bundle only has adjusted OHLC. Model the price bands in the same units.
    previous = bars.groupby("symbol").close.shift()
    bars["limit_up"] = previous * 1.10
    bars["limit_down"] = previous * 0.90
    return bars.loc[previous.notna()].copy()


def write_market(root, bars):
    from alphalab.dataio.runtime import RuntimeStore

    store = RuntimeStore(root)
    for field in ("open", "high", "low", "close"):
        bars["raw_" + field] = bars[field]
    store.write("rq.bars", bars)
    store.write("rq.paused", bars[["date", "symbol"]].assign(paused=False))
    store.write("rq.is_st", bars[["date", "symbol"]].assign(is_st=False))
    store.write("rq.instruments", pd.DataFrame([{
        "symbol": symbol, "asset_type": "CS", "listed_date": bars.date.min(),
        "de_listed_date": pd.NaT, "exchange": "XSHE" if symbol.endswith(".SZ") else "XSHG",
        "board_type": "MainBoard", "round_lot": 100, "snapshot_date": bars.date.min(),
    } for symbol in bars.symbol.unique()]))


def run(repo, manager, record):
    identity = record["id"]
    manager.start(identity)
    deadline = time.monotonic() + max(600, 45 * record["protocol"]["max_trials"])
    completed = 0
    while time.monotonic() < deadline:
        state = repo.get_experiment(identity)
        done = sum(t["status"] == "succeeded" for t in state["trials"])
        if done > completed:
            completed = done
            print(f"{identity[:8]}: {done}/{record['protocol']['max_trials']} trials", flush=True)
        status = state["execution"]["status"]
        if status == "succeeded":
            return state
        if status != "running":
            errors = [trial["error"] for trial in state["trials"] if trial["error"]]
            raise RuntimeError(f"{identity}: {state['execution']['error']} {errors}")
        time.sleep(0.2)
    manager.cancel(identity)
    raise TimeoutError(f"Timed out waiting for {identity}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, default="2024-01-01")
    parser.add_argument("--end", type=date.fromisoformat, default="2024-06-30",
                        help="Inclusive end in 2024 (YYYY-MM-DD)")
    parser.add_argument("--training-months", type=int, default=2)
    parser.add_argument("--validation-months", type=int, default=1)
    parser.add_argument("--test-months", type=int, default=1)
    parser.add_argument("--step-months", type=int, default=1)
    parser.add_argument("--market", choices=["synthetic", "sample"], default="synthetic")
    parser.add_argument("--windows", nargs="+", type=int, default=[10, 20])
    parser.add_argument("--fixed-window", type=int, default=20)
    parser.add_argument("--train-top-k", type=int, default=2)
    parser.add_argument("--report-only", type=Path, metavar="RUN_DIR",
                        help="Rebuild the offline report using a saved pair of experiments")
    args = parser.parse_args()
    if args.report_only:
        root = args.report_only.resolve()
        database = root / "app" / "alphalab.db"
        if not database.is_file() or not (root / "inputs.json").is_file():
            parser.error("expected inputs.json and app/alphalab.db in the run directory")
        configure_storage(root)
        from alphalab import StrategyRepository
        from apps.api.services.experiment_service import compare_walk_forward

        inputs = json.loads((root / "inputs.json").read_text(encoding="utf-8"))
        with closing(StrategyRepository(database)) as repo:
            report = compare_walk_forward(repo.get_experiment(inputs["rolling_id"]),
                                          repo.get_experiment(inputs["fixed_id"]), repo)
        save_report(root, inputs, report)
        return
    if args.start.year != 2024 or args.end.year != 2024:
        parser.error("the example covers 2024")
    if not 2 <= len(args.windows) <= 32 or len(set(args.windows)) != len(args.windows):
        parser.error("choose 2 to 32 distinct windows")
    if args.fixed_window not in args.windows or not all(2 <= n <= 40 for n in args.windows):
        parser.error("windows must be 2–40 sessions and include the fixed window")
    output = Path("outputs").resolve()
    output.mkdir(exist_ok=True)
    root = Path(mkdtemp(prefix="rolling-", dir=output))
    print(f"Market: {args.market}. Experiment database: {root}", flush=True)
    configure_storage(root)
    from alphalab import SnapshotStore, StrategyRepository
    from alphalab.strategy.experiments import RollingCalendar
    from alphalab.strategy.source import replace_registered_function
    from alphalab.validation.repository import ValidationRepository
    from apps.api.services import experiment_service
    from apps.api.services.backtest_job_service import BacktestJobManager

    try:
        calendar = RollingCalendar(
            start=args.start, end=args.end, training_months=args.training_months,
            validation_months=args.validation_months, test_months=args.test_months,
            step_months=args.step_months, candidate_count=len(args.windows), train_top_k=args.train_top_k,
        )
        plan = calendar.plan()
    except ValueError as exc:
        parser.error(str(exc))
    bars = sample_bars() if args.market == "sample" else synthetic_bars()
    write_market(root, bars)
    with closing(StrategyRepository()) as repo:
        template = repo.get_project("sdk-v1-default")["draft_source"]
        source, _ = replace_registered_function(
            template.replace("    Monthly,", "    Daily,\n    Monthly,"),
            entrypoint_id="monthly_momentum", function_source=SIGNAL,
        )
        project = repo.create_project("ma-demo", name="Moving average comparison", source=source)
        with closing(ValidationRepository(repo.path)) as validation:
            checks = validation.get_or_create(project["id"])
        common = {
            "project_id": project["id"], "base_revision": project["current_revision"],
            "validation_revision": checks["current_revision"], "selection_metric": "total_return",
            "data_manifest_id": SnapshotStore(root).capture()["id"],
        }
        candidates = [
            {"moving_average": {"window": n}, "equal_weight": {"max_weight": 0.95}}
            for n in args.windows
        ]
        fixed_plan = calendar.model_copy(update={"candidate_count": 1, "train_top_k": 1}).plan()
        # Record both protocols before observing any return.
        rolling = repo.create_experiment({**common, **plan, "candidates": candidates})
        control = candidates[args.windows.index(args.fixed_window)]
        fixed = repo.create_experiment({**common, **fixed_plan, "candidates": [control]})
        inputs = {
            "market": args.market, "symbols": sorted(bars.symbol.unique().tolist()),
            "calendar": calendar.model_dump(mode="json"), "rolling_id": rolling["id"],
            "fixed_id": fixed["id"],
        }
        (root / "inputs.json").write_text(json.dumps(inputs, indent=2), encoding="utf-8")
        jobs = BacktestJobManager()
        manager = experiment_service.ExperimentManager(jobs=jobs)
        try:
            print(f"Running {len(plan['walk_forward']['folds'])} folds...", flush=True)
            rolling = run(repo, manager, rolling)
            fixed = run(repo, manager, fixed)
        finally:
            manager.shutdown()
            jobs.shutdown()
        report = experiment_service.compare_walk_forward(rolling, fixed, repo)
    save_report(root, inputs, report)


def configure_storage(root):
    # AlphaLab resolves its storage directories at import time.
    os.environ["ALPHALAB_RUNTIME_DIR"] = str(root)
    os.environ["ALPHALAB_APP_DATA_DIR"] = str(root / "seed")


def save_report(root, inputs, report):
    report.update(inputs)
    path = root / "comparison.json"
    data = json.dumps(report, indent=2, allow_nan=False)
    path.write_text(data, encoding="utf-8")
    template = Path(__file__).with_name("rolling_report.html").read_text(encoding="utf-8")
    html = template.replace("__REPORT_JSON__", data.replace("<", "\\u003c"))
    path.with_suffix(".html").write_text(html, encoding="utf-8")
    fixed_window = report["fixed_parameters"]["moving_average"]["window"]
    print(f"Test start   Test end     MA days    Rolling    Fixed {fixed_window}d    Gap (pp)")
    for fold in report["folds"]:
        window = fold["parameters"]["moving_average"]["window"]
        print(f"{fold['test']['start']}   {fold['test']['end']} {window:>9} {fold['rolling_return']:>10.2%}"
              f" {fold['fixed_return']:>12.2%} {100 * fold['difference']:>11.2f}")
    print(f"{'Compound return':<34}{report['rolling_return']:>10.2%}"
          f" {report['fixed_return']:>12.2%} {100 * report['difference']:>11.2f}")
    print(f"Rolling beat fixed in {report['wins']} of {len(report['folds'])} test periods.")
    print("Each test starts in cash. Returns include commission and slippage.")
    print(f"Saved {path} and {path.with_suffix('.html')}")


if __name__ == "__main__":
    main()

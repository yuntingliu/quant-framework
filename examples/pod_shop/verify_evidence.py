"""Check the published results without trusting the code that produced them.

    python -m examples.pod_shop.verify_evidence

1. Rebuild the fund from share counts, one stock at a time, with the test suite's second book.
2. Recompute every desk meeting with separate scalar code written from the rules in the report.
3. Rewrite the future at random dates and confirm that no earlier money or decision moves.
4. Recompute the headline numbers from the published CSV files.
5. Run every pod through AlphaLab's own engine and compare daily returns with the fund's book.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from alphalab.dataio import create_default_engine
from alphalab.pods.book import run_book
from alphalab.pods.contracts import CostModel
from alphalab.pods.fund import run_fund
from alphalab.pods.library import FOUNDING_PODS, pod
from alphalab.pods.market import Market, load_market
from alphalab.pods.study import END, EVIDENCE, SPLIT, START, WARMUP, chosen_rules, to_decisions
from alphalab.strategy.engine import run_strategy_backtest
from alphalab.strategy.repository import StrategyRepository
from tests.pods.helpers import CompleteStocks, share_count_book


def second_desk(active: pd.DataFrame, day: pd.Timestamp, rules: dict[str, Any]) -> dict[str, float]:
    """The published rules in plain Python, sharing no code with ``alphalab.pods.desk``."""

    history = {name: list(active.loc[:day, name])[-rules["lookback"]:] for name in active}
    names, days = list(active), len(active.loc[:day])
    if days < rules["min_history"]:
        return dict.fromkeys(names, 1 / len(names))
    years = len(history[names[0]]) / 252
    trust = rules["prior_skill"] ** 2 / (rules["prior_skill"] ** 2 + 1 / years)
    swing = {n: statistics.stdev(v) * math.sqrt(252) for n, v in history.items()}
    skill = {n: statistics.fmean(v) * 252 / swing[n] * trust for n, v in history.items()}
    typical = statistics.median(swing.values())
    want = {}
    for name in names:
        group, frontier = {name}, [name]
        while frontier:
            current = frontier.pop()
            for other in names:
                if other not in group and statistics.correlation(
                        history[current], history[other]) >= rules["copycat_correlation"]:
                    group.add(other)
                    frontier.append(other)
        calm = min(2.0, max(0.5, typical / swing[name]))
        want[name] = math.exp(rules["conviction"] * skill[name]) * calm / len(group)
    fixed: dict[str, float] = {}
    while True:
        free = {n: v for n, v in want.items() if n not in fixed}
        left = 1 - rules["max_share"] * len(fixed)
        share = {n: v / sum(free.values()) * left for n, v in free.items()}
        over = [n for n, v in share.items() if v > rules["max_share"] + 1e-12]
        if not over:
            return share | fixed
        fixed |= dict.fromkeys(over, rules["max_share"])


def check_desk(folder: Path, active: pd.DataFrame, rules: dict[str, Any]) -> dict[str, Any]:
    assert rules["cut_drawdown"] >= 99, "the locked rules never bench a pod"
    log = json.loads((folder / "holdout" / "desk_log.json").read_text(encoding="utf-8"))
    worst = 0.0
    for meeting in log:
        mine = second_desk(active, pd.Timestamp(meeting["date"]), rules)
        worst = max(worst, *(abs(mine[row["pod"]] - row["share"]) for row in meeting["pods"]))
    return {"meetings": len(log), "largest_share_difference": worst}


def check_future(market: Market, decisions, trials: int = 12) -> dict[str, Any]:
    rules, costs = chosen_rules(), CostModel()
    base = run_fund(market, decisions, rules, costs, ("equal", "desk"))
    rng = np.random.default_rng(20261227)
    moved = later = 0
    for _ in range(trials):
        cut = int(rng.integers(150, len(market.sessions) - 30))
        shock = np.exp(rng.normal(0, 0.05, market.open[cut:].shape))
        opened, closed = market.open.copy(), market.close.copy()
        opened[cut:] *= shock
        closed[cut:] *= shock[::-1]
        changed = Market(market.sessions, market.symbols, opened, closed, market.can_buy, market.can_sell)
        run = run_fund(changed, decisions, rules, costs, ("equal", "desk"))
        moved += int(any((run.books[n].fund[:cut] != base.books[n].fund[:cut]).any() for n in run.books))
        known = [item for item in base.log if item["date"] < f"{market.sessions[cut]:%Y-%m-%d}"]
        moved += int(run.log[:len(known)] != known)
        later += int(run.books["desk"].fund[-1] != base.books["desk"].fund[-1])
    return {"trials": trials, "earlier_results_that_moved": moved, "later_results_that_moved": later}


def check_headlines(folder: Path) -> dict[str, Any]:
    fund = pd.read_csv(folder / "holdout" / "fund_equity.csv", index_col="date", parse_dates=True)
    told = json.loads((folder / "holdout" / "summary.json").read_text(encoding="utf-8"))
    before, after = fund.loc[:SPLIT].iloc[-1], fund.loc[fund.index > SPLIT]
    returns = pd.concat([before.to_frame().T, after]).pct_change(fill_method=None).iloc[1:]
    gaps = []
    for name in ("equal", "desk", "chase", "calm", "separate"):
        yearly = (after[name].iloc[-1] / before[name]) ** (252 / len(after)) - 1
        gaps.append(abs(yearly - told["funds"][name]["annual_return"]))
    desk = (returns["desk"] - returns["equal"]).mean() * 252
    book = (returns["equal"] - returns["separate"]).mean() * 252
    gaps += [abs(desk - told["versus_equal"]["desk"]["gain"]),
             abs(book - told["crossing"]["versus_separate"]["gain"])]
    return {"desk_gain": float(desk), "crossing_gain": float(book), "largest_gap": float(max(gaps))}


def _engine_job(args: tuple[str, bool]) -> dict[str, Any]:
    name, complete = args
    engine: Any = create_default_engine()
    if complete:
        full = load_market(engine, WARMUP, END)
        engine = CompleteStocks(engine, {
            s for s, ok in zip(full.symbols, np.isfinite(full.open).all(axis=0)) if ok})
    market = load_market(engine, WARMUP, END).between(START, END).without_limits()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        repository = StrategyRepository(Path(folder) / "pods.db")
        try:
            repository.create_project("pod-check", name=name, source=pod(name).source,
                                      settings={"lookback_days": 130, "portfolio_value": 1e7})
            run = run_strategy_backtest(repository, "pod-check", START, END, engine,
                                        execution_data_policy="illustrative")
        finally:
            repository.close()
    days = np.array([market.position(item["decision_date"]) for item in run.executions])
    targets = np.zeros((len(days), 1, len(market.symbols)))
    column = {symbol: i for i, symbol in enumerate(market.symbols)}
    for k, item in enumerate(run.executions):
        for symbol, weight in item["target_weights"].items():
            targets[k, 0, column[symbol]] = weight
    book = run_book(market, targets, np.full((len(days), 1), np.nan), days,
                    CostModel(0.00125, 0, 0, 0), pods=(name,))
    gap = (book.returns - run.returns).abs()
    return {"pod": name, "stocks": len(market.symbols), "complete_data": complete,
            "largest_daily_gap": float(gap.max()), "days_that_differ": int((gap > 1e-9).sum()),
            "engine_total": float((1 + run.returns).prod() - 1),
            "book_total": float((1 + book.returns).prod() - 1)}


def verify(folder: Path, workers: int = 2) -> dict[str, Any]:
    market = load_market(create_default_engine(), WARMUP, END).between(START, END)
    decisions = to_decisions(pd.read_csv(folder / "holdout" / "pod_decisions.csv"), market)
    rules = json.loads((folder / "frozen.json").read_text(encoding="utf-8"))["rules"]
    run = run_fund(market, decisions, chosen_rules(), CostModel())
    published = pd.read_csv(folder / "holdout" / "fund_equity.csv", index_col="date")
    other = share_count_book(market, decisions.targets, run.shares["desk"],
                             decisions.positions(market), CostModel())
    result = {
        "second_book": {"sessions": len(other), "largest_difference": float(
            np.abs(other - published["desk"].to_numpy()).max())},
        "second_desk": check_desk(folder, run.active, rules),
        "changed_future": check_future(market, decisions),
        "headlines": check_headlines(folder),
    }
    jobs = [(spec.id, complete) for complete in (True, False) for spec in FOUNDING_PODS]
    with ProcessPoolExecutor(workers) as pool:
        result["alphalab_engine"] = list(pool.map(_engine_job, jobs))
    exact = [row for row in result["alphalab_engine"] if row["complete_data"]]
    result["passed"] = bool(
        result["second_book"]["largest_difference"] < 1e-8
        and result["second_desk"]["largest_share_difference"] < 1e-8
        and result["changed_future"]["earlier_results_that_moved"] == 0
        and result["changed_future"]["later_results_that_moved"] > 0
        and result["headlines"]["largest_gap"] < 1e-6
        and max(row["largest_daily_gap"] for row in exact) < 1e-9)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--folder", type=Path, default=EVIDENCE)
    args = parser.parse_args()
    result = verify(args.folder)
    (args.folder / "verification.json").write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "alphalab_engine"}, indent=1))
    for row in result["alphalab_engine"]:
        print(row)
    raise SystemExit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()

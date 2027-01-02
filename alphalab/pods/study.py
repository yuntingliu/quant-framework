"""The Pod Shop experiment, in the order that keeps it honest.

    python -m alphalab.pods.tune                 # choose the rules on simulated funds
    python -m alphalab.pods.study develop        # real pods, 2022-2024
    python -m alphalab.pods.study lab            # fake pods with known skill, 2022-2024 prices
    python -m alphalab.pods.study freeze         # lock code, rules and predictions
    python -m alphalab.pods.study holdout        # open 2025-2026, once

``holdout`` refuses to run if any locked file has changed since ``freeze``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from alphalab.dataio import create_default_engine
from alphalab.strategy.engine import run_strategy_backtest
from alphalab.strategy.repository import StrategyRepository

from .contracts import CostModel, DeskRules
from .fund import FundRun, PodDecisions, paired_interval, performance, run_fund
from .lab import LabSetup, mark_fund
from .library import FOUNDING_PODS, PodSpec, pod
from .market import Market, load_market
from .planted import World, run_policy, score, simulate

START, SPLIT, END = "2022-01-04", "2024-12-31", "2026-07-10"
WARMUP = "2021-07-01"
RULES = Path(__file__).with_name("rules.json")
EVIDENCE = Path("examples/pod_shop/evidence")
LOCKED = ("contracts.py", "library.py", "market.py", "book.py", "desk.py", "planted.py",
          "tune.py", "fund.py", "lab.py", "study.py", "rules.json")
LAB_LEVELS = {"no skill": 0.0, "faint skill": 0.01, "clear skill": 0.02}
LAB_FUNDS = 200


def chosen_rules() -> DeskRules:
    return DeskRules(**json.loads(RULES.read_text(encoding="utf-8")))


def _write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def _run_pod(args: tuple[PodSpec, str, str]) -> tuple[str, list[tuple[str, list[str], float]]]:
    """Run one pod through AlphaLab's own backtest engine and keep only its decisions."""

    spec, start, end = args
    project = "pod-" + spec.id.replace("_", "-")
    with tempfile.TemporaryDirectory(prefix="pod-", ignore_cleanup_errors=True) as folder:
        repository = StrategyRepository(Path(folder) / "pods.db")
        try:
            repository.create_project(project, name=spec.name, source=spec.source,
                                      settings={"lookback_days": 130, "portfolio_value": 1e7})
            run = run_strategy_backtest(repository, project, start, end, create_default_engine(),
                                        execution_data_policy="illustrative")
        finally:
            repository.close()
    rows = []
    for item in run.executions:
        weights = item["target_weights"]
        rows.append((item["decision_date"], sorted(weights), float(next(iter(weights.values()), 0.0))))
    return spec.id, rows


def pod_decisions(market: Market, start: str, end: str, folder: Path | None = None,
                  workers: int = 2) -> PodDecisions:
    """Decisions of all founding pods, from the engine or from an earlier saved run."""

    saved = folder / "pod_decisions.csv" if folder else None
    if saved is not None and saved.exists():
        table = pd.read_csv(saved)
    else:
        with ProcessPoolExecutor(workers) as pool:
            results = list(pool.map(_run_pod, [(spec, start, end) for spec in FOUNDING_PODS]))
        table = pd.DataFrame([{"date": day, "pod": name, "weight": weight, "stocks": " ".join(held)}
                              for name, rows in results for day, held, weight in rows])
        if saved is not None:
            saved.parent.mkdir(parents=True, exist_ok=True)
            table.to_csv(saved, index=False)
    return to_decisions(table, market)


def to_decisions(table: pd.DataFrame, market: Market) -> PodDecisions:
    names = tuple(spec.id for spec in FOUNDING_PODS)
    days = pd.DatetimeIndex(sorted(pd.to_datetime(table["date"].unique())))
    column = {symbol: i for i, symbol in enumerate(market.symbols)}
    row = {day: i for i, day in enumerate(days)}
    targets = np.zeros((len(days), len(names), len(market.symbols)))
    for item in table.itertuples():
        held = [column[s] for s in str(item.stocks).split()] if isinstance(item.stocks, str) else []
        targets[row[pd.Timestamp(item.date)], names.index(item.pod), held] = item.weight
    return PodDecisions(names, days, targets)


def summarise(run: FundRun, start: str, end: str) -> dict[str, Any]:
    """Everything the report quotes for one period, from one continuous run."""

    window = slice(start, end)
    yardstick = run.market.loc[window]
    funds = {name: book.returns.loc[window] for name, book in run.books.items()}
    keep = (run.market.index >= pd.Timestamp(start)) & (run.market.index <= pd.Timestamp(end))
    equal = run.books["equal"]
    years = keep.sum() / 252
    worth = equal.fund[keep]
    alone, sent = equal.traded_alone[keep] / worth, equal.traded_market[keep] / worth
    saved = (equal.cost_alone[keep] - equal.cost_market[keep]) / worth
    active = run.active.loc[window]
    met = run.shares["desk"]
    return {
        "start": f"{yardstick.index[0]:%Y-%m-%d}", "end": f"{yardstick.index[-1]:%Y-%m-%d}",
        "sessions": int(keep.sum()),
        "funds": {name: performance(values, yardstick) for name, values in funds.items()},
        "market": performance(yardstick, yardstick * 0),
        "pods": {name: performance(run.alone[name].loc[window], yardstick) for name in run.alone},
        "versus_equal": {name: paired_interval(funds[name], funds["equal"])
                         for name in ("desk", "chase", "calm")},
        "crossing": {
            "traded_alone_per_year": float(alone.sum() / years),
            "traded_market_per_year": float(sent.sum() / years),
            "trading_avoided": float(1 - sent.sum() / alone.sum()),
            "saved_per_year": float(saved.sum() / years),
            "versus_separate": paired_interval(funds["equal"], funds["separate"]),
        },
        "pod_correlation": active.corr().round(4).to_dict(),
        "separate_bets": _separate_bets(active),
        "reviews": int(np.isfinite(met).all(axis=1).sum()),
    }


def _separate_bets(active: pd.DataFrame) -> float:
    values = np.linalg.eigvalsh(active.corr().to_numpy())
    share = np.clip(values / values.sum(), 1e-12, None)
    return float(np.exp(-(share * np.log(share)).sum()))


def sensitivity(market: Market, decisions: PodDecisions, rules: DeskRules, start: str,
                end: str) -> list[dict[str, Any]]:
    """Does the verdict on the desk survive other reasonable choices?"""

    base = CostModel()
    cases: list[tuple[str, Market, PodDecisions, DeskRules, CostModel]] = [
        ("base case", market, decisions, rules, base),
        ("half the trading cost", market, decisions, rules, replace(base, slippage=0.00025)),
        ("double the trading cost", market, decisions, rules, replace(base, slippage=0.00225)),
        ("ignore price limits", market.without_limits(), decisions, rules, base),
        ("shorter memory (1 year)", market, decisions, replace(rules, lookback=252), base),
        ("believe records more", market, decisions, replace(rules, prior_skill=1.0), base),
        ("cut losing pods", market, decisions,
         replace(rules, warn_drawdown=1.0, cut_drawdown=1.5), base),
        ("allow copycats", market, decisions, replace(rules, copycat_correlation=1.0), base),
    ]
    for name in decisions.pods:
        rest = [other for other in decisions.pods if other != name]
        cases.append((f"without {name}", market, decisions.keep(rest), rules, base))
    rows = []
    for label, prices, asked, used, costs in cases:
        run = run_fund(prices, asked, used, costs, ("equal", "desk"))
        window = slice(start, end)
        gap = paired_interval(run.books["desk"].returns.loc[window],
                              run.books["equal"].returns.loc[window])
        saving = paired_interval(run.books["equal"].returns.loc[window],
                                 run.books["separate"].returns.loc[window], draws=200)
        rows.append({"case": label, "desk_gain": gap["gain"], "low": gap["low"],
                     "high": gap["high"], "crossing_gain": saving["gain"]})
    return rows


def _save_run(run: FundRun, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({name: book.equity for name, book in run.books.items()}
                 | {"market": (1 + run.market).cumprod()}).round(10).rename_axis("date").to_csv(
        folder / "fund_equity.csv")
    run.alone.round(12).rename_axis("date").to_csv(folder / "pod_returns.csv")
    book = run.books["desk"]
    pd.DataFrame(book.pod_equity, index=book.sessions, columns=book.pods).round(10).rename_axis(
        "date").to_csv(folder / "desk_pod_money.csv")
    _write(folder / "desk_log.json", run.log)


def develop(out: Path) -> dict[str, Any]:
    market = load_market(create_default_engine(), WARMUP, SPLIT).between(START, SPLIT)
    decisions = pod_decisions(market, START, SPLIT, out / "development")
    rules = chosen_rules()
    run = run_fund(market, decisions, rules, CostModel())
    _save_run(run, out / "development")
    result = summarise(run, START, SPLIT) | {
        "sensitivity": sensitivity(market, decisions, rules, START, SPLIT)}
    _write(out / "development" / "summary.json", result)
    return result


def _lab_job(args: tuple[str, float, int]) -> dict[str, Any]:
    level, glimpse, seed = args
    market = _lab_market()
    row, _, _ = mark_fund(market, seed, chosen_rules(), CostModel(), LabSetup(glimpse=glimpse))
    return {"level": level} | row


_LAB: Market | None = None


def _lab_market() -> Market:
    global _LAB
    if _LAB is None:
        _LAB = load_market(create_default_engine(), WARMUP, SPLIT).between(START, SPLIT)
    return _LAB


def break_even(funds: int = 1500) -> list[dict[str, Any]]:
    """How good must skilled pods be, and how long must they last, before a desk pays?"""

    rules = chosen_rules()
    rows = []
    for years in (1, 2, 3, 5, 10):
        for gap in (0.0, 0.25, 0.5, 1.0, 1.5, 2.0):
            world = World(sessions=years * 252, skilled=(3, 5), skill=(gap, gap), unskilled=0.0,
                          breaks_per_year=(0.0, 0.0))
            drawn = simulate(world, funds, 9000 + years * 100 + int(gap * 10))
            desk = score(run_policy(drawn.active, "desk", rules))
            equal = score(run_policy(drawn.active, "equal", rules))
            gain = desk["annual"] - equal["annual"]
            rows.append({"years": years, "skill": gap, "desk_gain": float(gain.mean()),
                         "error": float(gain.std(ddof=1) / np.sqrt(funds)),
                         "desk_wins": float((gain > 0).mean())})
    return rows


def lab(out: Path, funds: int = LAB_FUNDS, workers: int = 2) -> dict[str, Any]:
    jobs = [(level, glimpse, seed) for level, glimpse in LAB_LEVELS.items() for seed in range(funds)]
    with ProcessPoolExecutor(workers) as pool:
        table = pd.DataFrame(pool.map(_lab_job, jobs, chunksize=10))
    folder = out / "lab"
    folder.mkdir(parents=True, exist_ok=True)
    table.round(8).to_csv(folder / "fake_pod_funds.csv", index=False)
    levels = {}
    for level, group in table.groupby("level", sort=False):
        gain = group.desk_active_return - group.equal_active_return
        levels[level] = {
            "funds": len(group),
            "best_after_one_year_is_skilled": float(group.best_after_one_year_is_skilled.mean()),
            "skilled_pod_skill": float(group.skilled_pod_skill.mean()),
            "lucky_pod_skill": float(group.lucky_pod_skill.mean()),
            "money_with_skill": {name: float(group[f"{name}_money_with_skill"].mean())
                                 for name in ("equal", "calm", "chase", "desk")},
            "active_return": {name: float(group[f"{name}_active_return"].mean())
                              for name in ("separate", "equal", "calm", "chase", "desk")},
            "desk_beats_equal": float((gain > 0).mean()),
            "desk_gain": float(gain.mean()),
            "desk_gain_error": float(gain.std(ddof=1) / np.sqrt(len(group))),
        }
    result = {"levels": levels, "break_even": break_even()}
    _write(folder / "summary.json", result)
    return result


def _hash(name: str) -> str:
    content = Path(__file__).with_name(name).read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(content).hexdigest()


def predictions(development: dict[str, Any]) -> list[dict[str, str]]:
    """Written down before 2025 is opened. Each is marked right or wrong by ``holdout``."""

    crossing = development["crossing"]["trading_avoided"]
    return [
        {"id": "crossing", "claim": "Crossing opposite orders avoids between "
         f"{crossing * 0.6:.0%} and {crossing * 1.4:.0%} of trading, as in 2022-2024."},
        {"id": "saving", "claim": "The shared book beats separate accounts, and the 95% range of "
         "the gain stays above zero."},
        {"id": "copycats", "claim": "Value and earnings yield still move together "
         "(correlation of at least 0.5 after removing the market)."},
        {"id": "unproven", "claim": "The desk's gain over an equal split is too uncertain to prove: "
         "its 95% range includes zero."},
        {"id": "chasing", "claim": "Backing last year's three winners swings more against the "
         "market than the desk does."},
    ]


def freeze(out: Path) -> dict[str, Any]:
    target = out / "frozen.json"
    if (out / "holdout" / "summary.json").exists():
        raise SystemExit("The holdout has been opened. Freezing again would hide that.")
    development = json.loads((out / "development" / "summary.json").read_text(encoding="utf-8"))
    payload = {
        "frozen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "periods": {"development": [START, SPLIT], "holdout": ["2025-01-02", END]},
        "rules": asdict(chosen_rules()), "costs": asdict(CostModel()),
        "files": {name: _hash(name) for name in LOCKED},
        "predictions": predictions(development),
    }
    _write(target, payload)
    return payload


def assert_frozen(out: Path) -> dict[str, Any]:
    frozen = json.loads((out / "frozen.json").read_text(encoding="utf-8"))
    changed = [name for name, digest in frozen["files"].items() if _hash(name) != digest]
    if changed:
        raise SystemExit(f"Locked files changed after freezing: {', '.join(changed)}")
    return frozen


def mark_predictions(claims: list[dict[str, str]], result: dict[str, Any],
                     development: dict[str, Any]) -> list[dict[str, Any]]:
    crossing, before = result["crossing"], development["crossing"]["trading_avoided"]
    pair = result["pod_correlation"]["value"]["earnings_yield"]
    gap = result["versus_equal"]["desk"]
    swing = {name: result["funds"][name]["active_volatility"] for name in ("desk", "chase")}
    facts = {
        "crossing": (0.6 * before <= crossing["trading_avoided"] <= 1.4 * before,
                     f"{crossing['trading_avoided']:.1%} avoided"),
        "saving": (crossing["versus_separate"]["low"] > 0,
                   f"{crossing['versus_separate']['gain']:.2%} a year "
                   f"({crossing['versus_separate']['low']:.2%} to "
                   f"{crossing['versus_separate']['high']:.2%})"),
        "copycats": (pair >= 0.5, f"correlation {pair:.2f}"),
        "unproven": (gap["low"] <= 0 <= gap["high"],
                     f"{gap['gain']:.2%} a year ({gap['low']:.2%} to {gap['high']:.2%})"),
        "chasing": (swing["chase"] > swing["desk"],
                    f"{swing['chase']:.1%} against {swing['desk']:.1%} a year"),
    }
    return [claim | {"right": bool(facts[claim["id"]][0]), "observed": facts[claim["id"]][1]}
            for claim in claims]


def holdout(out: Path) -> dict[str, Any]:
    frozen = assert_frozen(out)
    market = load_market(create_default_engine(), WARMUP, END).between(START, END)
    decisions = pod_decisions(market, START, END, out / "holdout")
    before = pd.read_csv(out / "development" / "pod_decisions.csv").fillna("")
    after = pd.read_csv(out / "holdout" / "pod_decisions.csv").fillna("")
    earlier = after.loc[after["date"] <= before["date"].max()].reset_index(drop=True)
    same = earlier.sort_values(["pod", "date"]).reset_index(drop=True).equals(
        before.sort_values(["pod", "date"]).reset_index(drop=True))
    if not same:
        raise SystemExit("Adding later data changed earlier pod decisions: a pod can see the future")
    rules = DeskRules(**frozen["rules"])
    run = run_fund(market, decisions, rules, CostModel(**frozen["costs"]), record_trades=True)
    _save_run(run, out / "holdout")
    begin = frozen["periods"]["holdout"][0]
    result = summarise(run, begin, END) | {
        "sensitivity": sensitivity(market, decisions, rules, begin, END),
        "earlier_decisions_unchanged": same, "decisions_compared": len(before)}
    development = json.loads((out / "development" / "summary.json").read_text(encoding="utf-8"))
    result["predictions"] = mark_predictions(frozen["predictions"], result, development)
    result["full_period"] = {key: value for key, value in summarise(run, START, END).items()
                             if key in ("funds", "versus_equal", "crossing", "sessions")}
    _write(out / "holdout" / "summary.json", result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("step", choices=("develop", "lab", "freeze", "holdout"))
    parser.add_argument("--out", type=Path, default=EVIDENCE)
    args = parser.parse_args()
    result = {"develop": develop, "lab": lab, "freeze": freeze, "holdout": holdout}[args.step](args.out)
    print(json.dumps(result, indent=1, ensure_ascii=False)[:6000])


__all__ = ["assert_frozen", "chosen_rules", "develop", "freeze", "holdout", "lab", "pod",
           "pod_decisions", "to_decisions"]

if __name__ == "__main__":
    main()

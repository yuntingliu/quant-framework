"""Condense the study into the one file served to the agent and the trading floor screen.

    python -m alphalab.pods.publish
"""

from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from alphalab.dataio import create_default_engine

from .contracts import CostModel
from .custom import READY_DECISIONS, real_bets
from .explore import load_active
from .fund import FundRun, run_fund
from .lab import LabSetup, mark_fund
from .library import FOUNDING_PODS
from .market import Market, load_market
from .study import END, EVIDENCE, SPLIT, START, WARMUP, chosen_rules, to_decisions
from .tools import EVIDENCE as TARGET

GAME_ROUNDS = 12
GAME_FIRST_SEED = 1000
WARNING = ("Research results on 300 Chinese stocks, 2022-2026. Past results do not predict future "
           "ones, and here they pointed the wrong way.")


def _weekly(index: pd.DatetimeIndex) -> np.ndarray:
    keep = np.arange(0, len(index), 5)
    return np.unique(np.r_[keep, len(index) - 1])


def _rounded(values: Any, digits: int = 4) -> list[float]:
    return [round(float(v), digits) for v in values]


def _meetings(run: FundRun, active: pd.DataFrame) -> list[dict[str, Any]]:
    rows = []
    for item in run.log:
        shares = np.array([pod["share"] for pod in item["pods"]])
        seen = active.loc[: item["date"]]
        rows.append({
            "date": item["date"],
            "real_bets": round(real_bets(shares, seen), 2) if len(seen) > 60 else None,
            "pods": [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in pod.items()}
                     for pod in item["pods"]]})
    return rows


def _crossing_example(run: FundRun, market: Market, names: dict[str, str]) -> dict[str, Any]:
    """The unseen-period session on which crossing saved the most market trading."""

    book = run.books["desk"]
    start = int(np.searchsorted(market.sessions, pd.Timestamp("2025-01-01")))
    avoided = (book.traded_alone - book.traded_market) / book.fund
    day = start + int(avoided[start:].argmax())
    fund = book.fund[day]
    rows = []
    for trade in (t for t in book.trades if t["session"] == day):
        orders = trade["orders"] / fund
        if orders.max() > 0 and orders.min() < 0:
            rows.append({
                "stock": market.symbols[trade["stock"]],
                "orders": {names[p]: round(float(v), 6)
                           for p, v in zip(book.pods, orders) if abs(v) > 1e-6},
                "crossed": round(float(np.abs(orders).sum() - abs(orders.sum())), 6),
                "sent": round(float(orders.sum()), 6)})
    rows.sort(key=lambda item: -item["crossed"])
    return {"date": f"{market.sessions[day]:%Y-%m-%d}",
            "wanted": round(float(book.traded_alone[day] / fund), 4),
            "sent": round(float(book.traded_market[day] / fund), 4), "stocks": rows[:8]}


def _game(market: Market) -> list[dict[str, Any]]:
    """Rounds of 'pick the skilled pod'. Seeds are consecutive, not chosen."""

    rounds = []
    for number in range(GAME_ROUNDS):
        row, run, drawn = mark_fund(market, GAME_FIRST_SEED + number, chosen_rules(), CostModel(),
                                    LabSetup(glimpse=0.01))
        path = (1 + run.active).cumprod()
        keep = _weekly(path.index)
        met = run.shares["desk"][np.isfinite(run.shares["desk"]).all(axis=1)]
        rounds.append({
            "round": number + 1, "dates": [f"{d:%Y-%m-%d}" for d in path.index[keep]],
            "first_year_points": int((keep < 252).sum()),
            "pods": [{"name": name, "path": _rounded(path[name].to_numpy()[keep], 3),
                      "skilled": bool(drawn.skilled[p]), "desk_share": round(float(met[-1, p]), 3)}
                     for p, name in enumerate(path)],
            "desk_gain": round(row["desk_active_return"] - row["equal_active_return"], 4)})
    return rounds


def build(folder: Path) -> dict[str, Any]:
    def read(path: str) -> Any:
        return json.loads((folder / path).read_text(encoding="utf-8"))

    frozen, development, unseen = (read("frozen.json"), read("development/summary.json"),
                                   read("holdout/summary.json"))
    engine = create_default_engine()
    market = load_market(engine, WARMUP, END).between(START, END)
    decisions = to_decisions(pd.read_csv(folder / "holdout" / "pod_decisions.csv"), market)
    run = run_fund(market, decisions, chosen_rules(), CostModel(), record_trades=True)
    active = load_active(folder)
    names = {spec.id: spec.name for spec in FOUNDING_PODS}
    keep = _weekly(market.sessions)
    fund = {name: book.equity.to_numpy()[keep] for name, book in run.books.items()}
    paths = (1 + active).cumprod().to_numpy()[keep]
    money = run.books["desk"].pod_equity / run.books["desk"].fund[:, None]
    seen = run.alone.loc[:SPLIT]
    periods = {}
    for label, item in (("seen", development), ("unseen", unseen)):
        periods[label] = {key: item[key] for key in (
            "start", "end", "funds", "market", "versus_equal", "crossing", "separate_bets",
            "sensitivity")}
    return {
        "warning": WARNING, "frozen_at": frozen["frozen_at"], "rules": frozen["rules"],
        "costs": frozen["costs"], "split": SPLIT, "predictions": unseen["predictions"],
        "decisions_unchanged": {"same": unseen["earlier_decisions_unchanged"],
                                "compared": unseen["decisions_compared"]},
        "pods": [{"id": spec.id, "name": spec.name, "idea": spec.idea,
                  "seen": development["pods"][spec.id], "unseen": unseen["pods"][spec.id]}
                 for spec in FOUNDING_PODS],
        "periods": periods,
        "fund": {
            "dates": [f"{d:%Y-%m-%d}" for d in market.sessions[keep]],
            "equity": {name: _rounded(values) for name, values in fund.items()},
            "market": _rounded((1 + run.market).cumprod().to_numpy()[keep]),
            "pod_paths": {name: _rounded(paths[:, p]) for p, name in enumerate(active)},
            "desk_money": {name: _rounded(money[keep, p], 3) for p, name in enumerate(run.alone)},
            "meetings": _meetings(run, active),
        },
        "crossing_example": _crossing_example(run, market, names),
        "simulated": read("simulated/chosen_rules.json"), "lab": read("lab/summary.json"),
        "explore": read("explore/summary.json"),
        "game": _game(market.between(START, SPLIT)),
        "colleagues": {"dates": [f"{d:%Y-%m-%d}" for d in seen.index],
                       "returns": {name: _rounded(seen[name], 6) for name in seen}},
    }


def ready_made(folder: Path) -> bytes:
    """The founding pods' decisions, so a custom fund can use them without running them again."""

    table = pd.read_csv(folder / "holdout" / "pod_decisions.csv").fillna("")
    rows = {name: [[item.date, item.weight, item.stocks] for item in group.itertuples()]
            for name, group in table.groupby("pod", sort=True)}
    return gzip.compress(json.dumps(rows, separators=(",", ":")).encode(), mtime=0)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--folder", type=Path, default=EVIDENCE)
    parser.add_argument("--out", type=Path, default=TARGET)
    args = parser.parse_args()
    args.out.write_text(json.dumps(build(args.folder), ensure_ascii=False, separators=(",", ":"))
                        + "\n", encoding="utf-8")
    READY_DECISIONS.write_bytes(ready_made(args.folder))
    print(f"Wrote {args.out} ({args.out.stat().st_size / 1e6:.2f} MB)")


if __name__ == "__main__":
    main()

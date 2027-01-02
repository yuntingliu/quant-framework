"""Why did the desk fail on unseen data? Everything here was done AFTER the holdout was opened.

These results explain; they do not test. No rule was changed because of them.

    python -m alphalab.pods.explore
"""

from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .contracts import TRADING_DAYS, DeskRules
from .planted import World, run_policy, score, simulate
from .study import EVIDENCE, SPLIT, _write, chosen_rules

MONTH = 21
MEMORIES = {"1 month": 21, "3 months": 63, "6 months": 126, "1 year": 252, "2 years": 504}


def load_active(out: Path) -> pd.DataFrame:
    folder = out / "holdout"
    pods = pd.read_csv(folder / "pod_returns.csv", index_col="date", parse_dates=True)
    fund = pd.read_csv(folder / "fund_equity.csv", index_col="date", parse_dates=True)
    market = fund["market"] / fund["market"].shift(fill_value=1.0) - 1.0
    return pods.sub(market, axis=0)


def _after_split() -> str:
    return f"{np.datetime64(SPLIT) + np.timedelta64(1, 'D')}"


def swap(active: pd.DataFrame) -> dict[str, Any]:
    """Pod skill before and after the split, and whether the order survived."""

    def skill(frame: pd.DataFrame) -> pd.Series:
        return frame.mean() / frame.std(ddof=1) * np.sqrt(TRADING_DAYS)

    before = skill(active.loc[:SPLIT])
    after = skill(active.loc[_after_split():])
    return {"order_kept": float(before.corr(after, method="spearman")),
            "pods": {name: {"before": float(before[name]), "after": float(after[name])}
                     for name in active}}


def memory_test(active: pd.DataFrame) -> list[dict[str, Any]]:
    """Do pods that led over a past window lead again next month?"""

    values = np.log1p(active)
    rows = []
    for label, length in MEMORIES.items():
        scores = []
        for day in range(length, len(values) - MONTH + 1, MONTH):
            past = values.iloc[day - length:day].sum()
            following = values.iloc[day:day + MONTH].sum()
            scores.append(past.corr(following, method="spearman"))
        scores = np.array(scores)
        rows.append({"memory": label, "months": len(scores), "link": float(scores.mean()),
                     "error": float(scores.std(ddof=1) / np.sqrt(len(scores)))})
    return rows


def rotating_worlds(rules: DeskRules, funds: int = 800) -> list[dict[str, Any]]:
    """Simulated funds in which skill comes and goes instead of lasting."""

    rows = []
    short = replace(rules, lookback=TRADING_DAYS)
    for years in (0.5, 1.0, 2.0, 4.0, None):
        world = World(skilled=(0, 0), unskilled=0.0, breaks_per_year=(0.0, 0.0), copycats=False)
        drawn = simulate(world, funds, 77)
        rng = np.random.default_rng(78)
        shape = (funds, world.pods)
        state = np.where(rng.random(shape) < 0.5, 1.0, -1.0)
        path = np.empty(drawn.active.shape)
        flip = 0.0 if years is None else 1.0 / (years * TRADING_DAYS)
        for day in range(world.sessions):
            state = np.where(rng.random(shape) < flip, -state, state)
            path[:, day] = state
        swing = drawn.active.std(axis=1, keepdims=True)
        active = drawn.active + swing * path / np.sqrt(TRADING_DAYS)
        equal = score(run_policy(active, "equal", rules))["annual"]
        row: dict[str, Any] = {"skill_lasts_years": years}
        for name, policy, used in (("desk", "desk", rules), ("short_memory_desk", "desk", short),
                                   ("chase", "chase", rules)):
            row[name] = float((score(run_policy(active, policy, used))["annual"] - equal).mean())
        rows.append(row)
    return rows


def hidden_bet(active: pd.DataFrame, out: Path) -> dict[str, Any]:
    """Were the desk's favourites really several bets, or one bet with several names?"""

    log = json.loads((out / "holdout" / "desk_log.json").read_text(encoding="utf-8"))
    later = active.loc[_after_split():]
    last = [item for item in log if item["date"] <= SPLIT][-1]
    shares = pd.Series({row["pod"]: row["share"] for row in last["pods"]})[list(active)]
    favourites = list(shares.nlargest(3).index)
    others = [name for name in active if name not in favourites]

    def bets(weights: pd.Series, frame: pd.DataFrame) -> float:
        # Diversification ratio squared: how many equal, unrelated bets carry this risk.
        cov = frame.cov().to_numpy()
        w = weights.to_numpy()
        alone = float((w * np.sqrt(np.diag(cov))).sum())
        return alone**2 / float(w @ cov @ w)

    def linked(names: list[str], frame: pd.DataFrame) -> float:
        corr = frame[names].corr().to_numpy()
        return float(corr[np.triu_indices(len(names), 1)].mean())

    equal = pd.Series(1 / len(shares), index=shares.index)
    before = active.loc[:SPLIT]
    group = later[favourites].mean(axis=1).mean() * TRADING_DAYS
    rest = later[others].mean(axis=1).mean() * TRADING_DAYS
    return {
        "meeting": last["date"], "favourites": favourites,
        "favourites_share": float(shares[favourites].sum()),
        "link_between_favourites": {"before": linked(favourites, before),
                                    "after": linked(favourites, later)},
        "real_bets_desk": {"before": bets(shares, before), "after": bets(shares, later)},
        "real_bets_equal": {"before": bets(equal, before), "after": bets(equal, later)},
        "favourites_active_return_after": float(group), "others_active_return_after": float(rest),
    }


def proof_time(out: Path) -> dict[str, float]:
    """Years of data needed to confirm the gain the lab promised, at the gap's real swing."""

    fund = pd.read_csv(out / "holdout" / "fund_equity.csv", index_col="date", parse_dates=True)
    returns = fund / fund.shift(fill_value=1.0) - 1.0
    swing = float((returns["desk"] - returns["equal"]).std(ddof=1) * np.sqrt(TRADING_DAYS))
    lab = json.loads((out / "lab" / "summary.json").read_text(encoding="utf-8"))
    gain = lab["levels"]["clear skill"]["desk_gain"]
    return {"gap_swing": swing, "promised_gain": gain,
            "years_for_95_percent": float((1.96 * swing / gain) ** 2)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=EVIDENCE)
    args = parser.parse_args()
    active = load_active(args.out)
    result = {"note": "Exploratory. Done after the holdout was opened.", "swap": swap(active),
              "memory": memory_test(active), "hidden_bet": hidden_bet(active, args.out),
              "rotation": rotating_worlds(chosen_rules()),
              "proof": proof_time(args.out)}
    _write(args.out / "explore" / "summary.json", result)
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()

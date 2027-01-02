"""Choose the desk's rules on simulated funds, and nowhere else.

    python -m alphalab.pods.tune --out examples/pod_shop/evidence

Stage 1 tries every combination on one set of funds. Stage 2 re-marks the best twenty on fresh
funds and keeps the winner. Stage 3 marks the winner on a third set nobody has touched.
"""

from __future__ import annotations

import argparse
import itertools
import json
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path

import numpy as np
import pandas as pd

from .contracts import DeskRules
from .planted import World, run_policy, score, simulate

NEVER = 99.0
RULES = Path(__file__).with_name("rules.json")
GRID = {
    "conviction": (0.0, 2.0, 4.0, 8.0, 12.0),
    "loss_limits": ((NEVER, NEVER), (1.0, 1.5), (1.5, 2.0)),
    "lookback": (252, 504, 1008),
    "max_share": (0.20, 0.30, 0.40),
    "copycat_correlation": (0.70, 1.0),
}
SEEDS = {"search": 101, "select": 202, "confirm": 303}


def candidates() -> list[DeskRules]:
    rules = []
    for conviction, limits, lookback, cap, copy in itertools.product(*GRID.values()):
        rules.append(DeskRules(conviction=conviction, warn_drawdown=limits[0],
                               cut_drawdown=limits[1], lookback=lookback, max_share=cap,
                               copycat_correlation=copy))
    return rules


def mark(rules: DeskRules, funds: int, seed: int) -> dict:
    """Yearly gain over an equal split of the same funds, after charging for extra swings."""

    drawn = simulate(World(), funds, seed)
    desk = score(run_policy(drawn.active, "desk", rules))
    equal = score(run_policy(drawn.active, "equal", rules))
    gain = desk["worth"] - equal["worth"]
    hopeless = ~drawn.skilled.any(axis=1)
    return {
        "gain": float(gain.mean()), "error": float(gain.std(ddof=1) / np.sqrt(funds)),
        "wins": float((gain > 0).mean()),
        "return_gain": float((desk["annual"] - equal["annual"]).mean()),
        "gain_when_nobody_has_skill": float(gain[hopeless].mean()) if hopeless.any() else None,
        "fall": float(desk["fall"].mean()), "fall_equal": float(equal["fall"].mean()),
    }


def _job(args: tuple[DeskRules, int, int]) -> dict:
    return asdict(args[0]) | mark(*args)


def tune(funds: int = 400, workers: int = 2) -> tuple[DeskRules, pd.DataFrame, dict]:
    options = candidates()
    with ProcessPoolExecutor(workers) as pool:
        first = pd.DataFrame(pool.map(_job, [(r, funds, SEEDS["search"]) for r in options],
                                      chunksize=8))
        best = first["gain"].nlargest(20).index
        second = pd.DataFrame(
            pool.map(_job, [(options[i], funds * 5, SEEDS["select"]) for i in best]), index=best)
    first["gain_fresh"] = second["gain"]
    winner = options[int(second["gain"].idxmax())]
    confirmed = mark(winner, 5000, SEEDS["confirm"])
    variants = {
        "chosen": winner,
        "never judge skill": replace(winner, conviction=0.0),
        "allow copycats": replace(winner, copycat_correlation=1.0),
        "split copycat seats": replace(winner, copycat_correlation=0.70),
        "never cut losers": replace(winner, warn_drawdown=NEVER, cut_drawdown=NEVER),
        "cut losers": replace(winner, warn_drawdown=1.0, cut_drawdown=1.5),
    }
    with ProcessPoolExecutor(workers) as pool:
        marks = pool.map(_job, [(rules, 3000, SEEDS["confirm"]) for rules in variants.values()])
        ablation = dict(zip(variants, marks))
    return winner, first, {"confirmed": confirmed, "variants": ablation}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=Path("examples/pod_shop/evidence"))
    parser.add_argument("--funds", type=int, default=400)
    args = parser.parse_args()
    winner, table, extra = tune(args.funds)
    folder = args.out / "simulated"
    folder.mkdir(parents=True, exist_ok=True)
    table.round(6).to_csv(folder / "rule_search.csv", index=False)
    payload = {"rules": asdict(winner), "seeds": SEEDS, "candidates": len(table), **extra}
    (folder / "chosen_rules.json").write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
    RULES.write_text(json.dumps(asdict(winner), indent=1) + "\n", encoding="utf-8")
    print(json.dumps(payload, indent=1))


if __name__ == "__main__":
    main()

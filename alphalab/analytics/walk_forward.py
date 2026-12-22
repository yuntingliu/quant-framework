"""Paired diagnostics using only matched, held-out daily returns."""

import math

import numpy as np
import pandas as pd

from alphalab.analytics.inference import moving_block_mean_interval
from alphalab.dataio import DataLoadError
from alphalab.risk import DrawdownCalculator


def _path(returns: pd.Series) -> tuple[pd.Series, pd.Series]:
    if (returns < -1).any():
        raise DataLoadError("A daily return implies negative portfolio equity")
    # Include initial capital so a loss on the very first day counts as a drawdown.
    wealth = pd.concat([pd.Series([1.0]), 1 + returns], ignore_index=True).cumprod()
    if not np.isfinite(wealth).all():
        raise DataLoadError("Non-finite held-out equity")
    drawdown = DrawdownCalculator().drawdown(wealth)
    return wealth.iloc[1:].reset_index(drop=True), drawdown.iloc[1:].reset_index(drop=True)


def paired_diagnostics(rolling: list[dict], fixed: list[dict], folds: list[dict]) -> dict:
    """The caller verifies identical dates, complete folds and comparable inputs."""
    daily = pd.DataFrame(rolling)[["date", "fold_index"]].copy()
    risk = {}
    for name, observations in (("rolling", rolling), ("fixed", fixed)):
        returns = pd.Series([row["strategy"] for row in observations], dtype=float)
        wealth, drawdown = _path(returns)
        daily[name + "_return"] = returns
        daily[name + "_nav"] = wealth
        daily[name + "_drawdown"] = drawdown
        risk[name] = {
            "max_drawdown": float(drawdown.min()),
            "trough_date": daily.loc[drawdown.idxmin(), "date"] if drawdown.min() < 0 else None,
            "daily_volatility": float(returns.std(ddof=1)),
        }

    best = max(folds, key=lambda fold: fold["difference"])
    omissions = []
    for omitted in folds:
        others = [fold for fold in folds if fold["fold_index"] != omitted["fold_index"]]
        a = math.prod(1 + f["rolling_return"] for f in others) - 1
        b = math.prod(1 + f["fixed_return"] for f in others) - 1
        if not math.isfinite(a - b):
            raise DataLoadError("Non-finite return difference after omitting a fold")
        omissions.append({"fold_index": omitted["fold_index"], "rolling_return": a,
                          "fixed_return": b, "difference": a - b})
    gaps = daily["rolling_return"] - daily["fixed_return"]
    return {
        "daily": daily.to_dict("records"),
        "risk": risk,
        "mean_daily_gap": float(gaps.mean()),
        "mean_daily_gap_interval_95": moving_block_mean_interval(
            gaps, draws=2000, minimum_observations=30
        ),
        "best_relative_fold": best["fold_index"],
        "leave_one_out": omissions,
        "difference_without_best": next(
            row["difference"] for row in omissions if row["fold_index"] == best["fold_index"]
        ),
        "switches": sum(a["candidate_id"] != b["candidate_id"] for a, b in zip(folds, folds[1:])),
        "ties": sum(f["difference"] == 0 for f in folds),
    }

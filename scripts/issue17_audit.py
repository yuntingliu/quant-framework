"""Reconstruct monthly signal targets from the QMT price matrix, without SDK signals."""

import argparse
import json
import os
from pathlib import Path

import numpy as np
import pandas as pd


def audit(folder):
    replay = folder / "replay"
    os.environ["ALPHALAB_RUNTIME_DIR"] = str(replay / "runtime")
    os.environ["ALPHALAB_APP_DATA_DIR"] = str(replay / "seed")
    from apps.api.services.result_service import get_backtest

    bars = pd.read_parquet(Path(__file__).resolve().parents[1] / "data/market/bars.parquet")
    close = bars.pivot(index="date", columns="symbol", values="close").sort_index()
    proof = json.loads((replay / "verified.json").read_text(encoding="utf8"))
    rows = []
    for run, window in zip(proof["ids"], [20, 60, 20], strict=True):
        r = get_backtest(run)
        signals = close.pct_change(periods=window, fill_method=None)
        dates = close.loc[r["start_date"] : r["end_date"]].index
        schedule = [
            (d, n) for d, n in zip(dates[:-1], dates[1:], strict=True) if d.month != n.month
        ]
        assert len(schedule) == len(r["executions"])
        for (d, n), actual in zip(schedule, r["executions"], strict=True):
            score = signals.loc[d].where(close.loc[:d].tail(window + 1).notna().all())
            top = score.dropna().nlargest(20)
            targets = {k: v for k, v in actual["target_weights"].items() if v > 0}
            match = set(top.index) == set(targets)
            weights = all(np.isclose(x, 0.05) for x in targets.values())
            times = (
                str(d.date()) == actual["decision_date"]
                and str(n.date()) == actual["entry_date"]
                and actual["activation"] == "next_session_open"
            )
            cost = np.isclose(
                actual["fixed_cost"], actual["traded_weight"] * 0.00045, rtol=0, atol=1e-12
            )
            rows.append(
                dict(
                    run=run,
                    window=window,
                    decision=d.date(),
                    entry=n.date(),
                    eligible=score.count(),
                    overlap=len(set(top.index) & set(targets)),
                    target_match=match,
                    weights_match=weights,
                    next_open=times,
                    cost_match=cost,
                    traded=actual["traded_weight"],
                    fixed_cost=actual["fixed_cost"],
                    target_deviation=actual["target_weight_deviation"],
                )
            )
    result = pd.DataFrame(rows)
    result.to_csv(folder / "signal_audit.csv", index=False, encoding="utf-8-sig")
    columns = ["target_match", "weights_match", "next_open", "cost_match"]
    print(result[columns].sum())
    assert result[columns].all().all()
    print(result.groupby("run")[["traded", "target_deviation"]].mean())


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("output", type=Path)
    audit(cli.parse_args().output.resolve())

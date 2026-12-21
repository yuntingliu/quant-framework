"""Attach an independent, continuous four-year study to a saved rolling report."""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

TRAIN = (1, 2, 3)
LONG = (15, 20, 25, 30)
WINDOWS = (5, 10, *LONG)


def simulate(opens, closes, weights):
    """Gross growth and gross traded weight. Mark the last position at close."""
    if len(opens) == 0:
        raise ValueError("Empty trading period")
    end = np.vstack((opens[1:], closes[-1]))
    relative = end / opens
    gross = 1 + (weights * (relative - 1)).sum(axis=1)
    drifted = weights * relative / gross[:, None]
    traded = np.abs(weights - np.vstack((np.zeros(weights.shape[1]), drifted[:-1]))).sum(axis=1)
    return np.column_stack((gross, traded))


def growth(path, bp):
    return path[:, 0] * (1 - bp * path[:, 1] / 10000)


def select(training, validation, long):
    finalists = sorted((5, 10, long), key=training.get, reverse=True)[:2]
    return max(finalists, key=validation.get)


def study(bars, symbols):
    prices = [bars.pivot(index="date", columns="symbol", values=k).reindex(columns=symbols)
              for k in ("open", "close")]
    if not all(np.isfinite(p.values).all() and (p.values > 0).all() for p in prices):
        raise ValueError("Missing or invalid price in research panel")
    o, c = (p.astype(float) for p in prices)
    month = o.index.to_period("M")
    months = pd.period_range("2022-01", "2025-12", freq="M")
    if (month < months[0] - 4).sum() < max(WINDOWS) or not set(
        pd.period_range(months[0] - 4, months[-1], freq="M")
    ).issubset(month):
        raise ValueError("Incomplete study or warm-up")
    weights = {}
    for n in WINDOWS:
        signal = (c > c.rolling(n).mean()).shift(1, fill_value=False).values
        weights[n] = np.minimum(signal / signal.sum(axis=1, keepdims=True).clip(1), .95)

    def scores(lo, hi):
        ix = (month >= lo) & (month <= hi)
        return {n: growth(simulate(o.values[ix], c.values[ix], w[ix]), 4.5).prod()
                for n, w in weights.items()}

    test = np.flatnonzero(month.isin(months))
    x, y = o.values[test], c.values[test]
    capital = np.vstack((x, y[-1])) / x[0]
    wealth = capital.mean(axis=1)
    paths = {
        "Hold": np.column_stack((wealth[1:] / wealth[:-1], np.r_[1., np.zeros(len(x)-1)])),
        "Equal daily": simulate(x, y, np.full_like(x, 1. / len(symbols), dtype=float)),
        "Fixed 20": simulate(x, y, weights[20][test]),
    }
    choices = {}
    for m in months:
        valid = scores(m-1, m-1)
        for t in TRAIN:
            training = scores(m-t-1, m-2)
            for n in LONG:
                choices.setdefault(f"{t}/{n}", []).append(select(training, valid, n))
    index = months.get_indexer(month[test])
    for key, choices_by_month in choices.items():
        w = np.stack([weights[choices_by_month[j]][i] for i, j in zip(test, index)])
        paths[key] = simulate(x, y, w)
    return dict(dates=o.index[test].strftime("%Y-%m-%d").tolist(), symbols=symbols,
                choices=choices, train=TRAIN, long=LONG,
                paths={k: v.tolist() for k, v in paths.items()})


def build(source, target, data):
    report = json.loads(source.read_text(encoding="utf8"))
    symbols = json.loads((data / "manifest.json").read_text(encoding="utf8"))["symbols"][:30]
    if len(set(symbols)) != 30:
        raise ValueError("Expected 30 distinct stocks")
    bars = pd.read_parquet(data / "market/bars.parquet", columns=["date", "symbol", "open", "close"])
    panel = bars[bars.symbol.isin(symbols) & bars.date.between("2021-07-01", "2025-12-31")]
    result = report["research"] = study(panel, symbols)
    rows = []
    for key, path in result["paths"].items():
        for bp in (0, 4.5, 9, 20):
            g = growth(np.asarray(path), bp)
            nav = np.r_[1, g.cumprod()]
            rows.append(dict(strategy=key, bp=bp, total=g.prod()-1,
                             drawdown=(nav/np.maximum.accumulate(nav)-1).min(),
                             turnover=np.mean(np.asarray(path)[:, 1])))
    text = json.dumps(report, allow_nan=False).replace("<", "\\u003c")
    template = Path(__file__).with_name("rolling_report.html").read_text(encoding="utf8")
    target.mkdir(exist_ok=True, parents=True)
    (target / "Research.html").write_text(template.replace("__REPORT_JSON__", text), encoding="utf8")
    pd.DataFrame(rows).to_csv(target / "Scenarios.csv", index=False)
    pd.DataFrame(result["choices"], index=pd.period_range("2022-01", "2025-12", freq="M")).to_csv(
        target / "Selections.csv", index_label="month")
    print(len(result["dates"]), "sessions,", len(rows), "scenarios")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="comparison.json from rolling_comparison.py")
    parser.add_argument("target", type=Path)
    parser.add_argument("--data", type=Path, default=Path(__file__).resolve().parents[1] / "data")
    args = parser.parse_args()
    build(args.source, args.target, args.data)

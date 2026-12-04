"""Chronological strategy comparison on the AlphaLab bundled A-share bars."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

import numpy as np
import pandas as pd

# Fixed before selection. Only these diversified portfolios compete for selection.
CANDIDATES = ("momentum", "reversal", "lowvol", "strength")
PERIODS = {"training": ("2022-02-07", "2023-12-29"), "holdout": ("2024-01-02", "2026-07-10")}
# score (largest wins), price observations, holdings cap
RULES = {
    "momentum": ("close.iloc[-1] / close.iloc[0] - 1", 21, 20),
    "reversal": ("1 - close.iloc[-1] / close.iloc[0]", 21, 20),
    "lowvol": ("-close.pct_change(fill_method=None).iloc[1:].std()", 61, 20),
    "strength": ("close.iloc[-22] / close.iloc[0] - 1", 127, 20),
    "old20": ("close.iloc[-1] / close.iloc[0] - 1", 21, 1),
    "old60": ("close.iloc[-1] / close.iloc[0] - 1", 61, 1),
    "equal": ("close.iloc[-1] * 0", 1, 300),
}


def source_for(rule):
    from alphalab.strategy.builtins import DEFAULT_STRATEGY_SOURCE

    expression, length, count = RULES[rule]
    source = DEFAULT_STRATEGY_SOURCE
    start = source.index("@factor(")
    end = source.index("@signal(", start)
    factor = f'''@factor(id="comparison_score", label="{rule}")
def comparison_score(context):
    close = context.history("close", window={length})
    if len(close.index) < {length}:
        return close.iloc[-1] * float("nan")
    return ({expression}).where(close.notna().all(axis=0))


'''
    source = source[:start] + factor + source[end:]
    source = source.replace('weights={"momentum_20d": 1.0}', 'weights={"comparison_score": 1.0}')
    source = source.replace('parameters={"momentum_20d": {"window": 20}}', "parameters={}")
    return source.replace("top_n: int = 10", f"top_n: int = {count}")


def evaluate(stage, rule, output):
    from apps.api.services.strategy_service import run_project_backtest

    r = run_project_backtest(f"course-{rule}", *PERIODS[stage], "demo")
    returns = pd.Series({row["date"]: row["value"] for row in r["returns"]}).sort_index()
    assert returns.index.is_unique and returns.notna().all() and r["counts"]["executions"] > 0
    nav = (returns + 1).cumprod()
    total = nav.iloc[-1] - 1
    assert np.isclose(total, r["metrics"]["total_return"])
    result = {
        "stage": stage,
        "rule": rule,
        "id": r["id"],
        "revision": r["revision"],
        "validation_revision": r["validation_revision"],
        "source_sha256": r["source_sha256"],
        "total": r["metrics"]["total_return"],
        "annual": nav.iloc[-1] ** (252 / len(returns)) - 1,
        "drawdown": (nav / nav.cummax().clip(lower=1) - 1).min(),
        "sharpe_rf0": returns.mean() / returns.std() * np.sqrt(252),
        "sessions": len(returns),
        "execution_records": r["counts"]["executions"],
        "execution_reliable": r["execution_reliable"],
        "warnings": r["warnings"],
    }
    returns.rename("net_return").rename_axis("date").to_csv(output / f"{stage}-{rule}.csv")
    (output / f"{stage}-{rule}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(stage, rule, r["id"], f"{total:.2%}", flush=True)
    return result


def report_cases(results, winner, digest, output):
    names = {
        "momentum": "20 日动量",
        "reversal": "20 日反转",
        "lowvol": "60 日低波动",
        "strength": "中期动量（跳过最近一月）",
        "old20": "旧 20 日单股",
        "old60": "旧 60 日单股",
        "equal": "同池月度等权",
    }
    holdout = {r["rule"]: r for r in results if r["stage"] == "holdout"}
    best = max(CANDIDATES, key=lambda rule: holdout[rule]["total"])
    second = best if best != winner else "equal"
    bench = holdout["equal"]
    reports = []
    for rule, label in ((winner, "训练期选定"), (second, "留出期事后对照")):
        r = holdout[rule]
        title = f"{names[rule]} · {label}"
        note = "股票池经过筛选，历史涨跌停和停牌状态不完整，佣金和滑点之外未另计印花税。"
        lines = [
            f"# {title}",
            "2024-01-02 至 2026-07-10。篮子按月末收盘信号调仓，下一交易日开盘执行。",
            f"累计收益 **{r['total']:+.2%}**，年化 {r['annual']:+.2%}，最大回撤 {r['drawdown']:.2%}。",
            f"同样成交规则的同池等权收益 {bench['total']:+.2%}，该策略与基准相差 {(r['total'] - bench['total']) * 100:+.2f} 个百分点。",
            "训练期用于在四项规则中按夏普排序。留出期事后观察到的最高收益仅用于对照。",
            note,
        ]
        reports.append(
            {
                "project": f"course-{rule}",
                "revision": r["revision"],
                "id": r["id"],
                "total_return": r["total"],
                "references": [
                    {"kind": "strategy_package", "revision": r["revision"]},
                    {"kind": "validation_package", "revision": r["validation_revision"]},
                    {"kind": "backtest", "id": r["id"]},
                ],
                "publication": {
                    "title": title,
                    "markdown": "\n\n".join(lines),
                    "sources": [f"AlphaLab QMT sample, data/market/bars.parquet, SHA-256 {digest}"],
                    "limitation": note,
                },
            }
        )
    (output / "case.json").write_text(json.dumps({"runs": reports}, indent=2, ensure_ascii=False))


def main(output):
    from alphalab import StrategyRepository

    root = Path(__file__).resolve().parents[1]
    bars = root / "data/market/bars.parquet"
    manifest = json.loads((root / "data/manifest.json").read_text())
    digest = hashlib.sha256(bars.read_bytes()).hexdigest()
    assert digest == manifest["files"]["data/market/bars.parquet"]["sha256"]
    repo = StrategyRepository()
    try:
        for rule in RULES:
            repo.create_project(
                f"course-{rule}", name=f"Course comparison / {rule}", source=source_for(rule)
            )
    finally:
        repo.close()
    results = [evaluate("training", rule, output) for rule in CANDIDATES]
    winner = max(results, key=lambda row: row["sharpe_rf0"])["rule"]
    lock = dict(
        winner=winner,
        selection="highest training net daily Sharpe, zero cash rate",
        periods=PERIODS,
        bars_sha256=digest,
        rules=RULES,
    )
    (output / "selection.json").write_text(json.dumps(lock, indent=2))
    for rule in RULES:
        results.append(evaluate("holdout", rule, output))
    pd.DataFrame(results).to_csv(output / "summary.csv", index=False)
    report_cases(results, winner, digest, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    output = parser.parse_args().output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        parser.error("provide an empty output directory")
    os.environ["ALPHALAB_RUNTIME_DIR"] = str(output / "runtime")
    os.environ["ALPHALAB_APP_DATA_DIR"] = str(output / "seed")
    main(output)

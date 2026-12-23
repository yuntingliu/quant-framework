"""Run the 20/60/restored momentum case on an isolated, frozen synthetic market."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT = "momentum-case"
START = "2024-01-02"
END = "2024-06-28"


def market(runtime):
    dates = pd.bdate_range("2023-08-01", END)
    frames = []
    instruments = []
    for i, symbol in enumerate(("000001.SZ", "000002.SZ", "000003.SZ")):
        day = np.arange(len(dates))
        close = 20 * np.exp(0.0004 * day + 0.13 * np.sin(day / 13 + 2 * i))
        frame = pd.DataFrame({"date": dates, "symbol": symbol, "close": close})
        frame["open"] = close * (1 + 0.001 * np.cos(day / 5 + i))
        frame["high"] = frame[["open", "close"]].max(axis=1) * 1.005
        frame["low"] = frame[["open", "close"]].min(axis=1) * 0.995
        for field in ("open", "high", "low", "close"):
            frame["raw_" + field] = frame[field]
        frame["volume"] = 100_000_000.0
        frame["amount"] = frame.close * frame.volume
        frame["limit_up"] = frame.close.shift(1).fillna(close[0]) * 1.1
        frame["limit_down"] = frame.close.shift(1).fillna(close[0]) * 0.9
        frames.append(frame)
        instruments.append(
            dict(
                symbol=symbol,
                asset_type="CS",
                listed_date="2000-01-01",
                de_listed_date="2999-12-31",
                exchange="XSHE",
                board_type="MainBoard",
                round_lot=100,
                snapshot_date=str(dates[0].date()),
            )
        )
    bars = pd.concat(frames, ignore_index=True)
    runtime.write("rq.bars", bars)
    runtime.write("rq.instruments", pd.DataFrame(instruments))
    flags = bars[["date", "symbol"]]
    runtime.write("rq.paused", flags.assign(paused=False))
    runtime.write("rq.is_st", flags.assign(is_st=False))
    return bars


def query_benchmark(store, refs):
    elapsed = []
    for _ in range(31):
        start = time.perf_counter_ns()
        result = store.validate(PROJECT, refs)
        elapsed.append((time.perf_counter_ns() - start) / 1e6)
    return {
        "status": result["status"],
        "backtest_status": next(
            ref["status"] for ref in result["references"] if ref["kind"] == "backtest"
        ),
        "median_ms": round(statistics.median(elapsed[1:]), 3),
    }


def case(root):
    from alphalab import SnapshotStore, StrategyRepository
    from alphalab.dataio.runtime import RuntimeStore
    from alphalab.strategy.history import SourceHistory
    from apps.api.services.report_reference_service import ReportReferenceStore
    from apps.api.services.strategy_service import run_project_backtest

    runtime = RuntimeStore()
    bars = market(runtime)
    manifest = SnapshotStore().capture(
        ["rq.bars", "rq.instruments", "rq.paused", "rq.is_st", "runtime.factor_returns"]
    )
    repo = StrategyRepository()
    repo.clone_project("sdk-v1-default", PROJECT, name="Momentum comparison")
    strategy = next(u["source"] for u in repo.list_source_units(PROJECT) if u["kind"] == "strategy")
    # The stock template passes window=20 explicitly. Let the versioned factor own its parameter.
    strategy = strategy.replace('parameters={"momentum_20d": {"window": 20}},', "parameters={},")
    strategy = strategy.replace("top_n: int = 10", "top_n: int = 1")
    repo.update_strategy_source(PROJECT, strategy)
    history = SourceHistory(repo.path)
    target = history.factor_revisions(PROJECT, "main", "momentum_20d")[0]["id"]
    factor = repo.get_factor_source(PROJECT, "momentum_20d")["source"]
    results = []

    def backtest(window):
        result = run_project_backtest(
            PROJECT, START, END, "runtime", data_manifest_id=manifest["id"]
        )
        assert result["counts"]["executions"] > 0 and result["counts"]["return_rows"] > 0
        assert np.isclose(
            np.prod([1 + r["value"] for r in result["returns"]]) - 1,
            result["metrics"]["total_return"],
        )
        refs = [
            {"kind": "strategy_package", "revision": result["revision"]},
            {"kind": "validation_package", "revision": result["validation_revision"]},
            {"kind": "backtest", "id": result["id"]},
            {"kind": "data_manifest", "id": manifest["id"]},
        ]
        factor_revision = history.factor_revisions(PROJECT, "main", "momentum_20d")[0]["id"]
        results.append(
            {
                "window": window,
                "factor_revision": factor_revision,
                "id": result["id"],
                "revision": result["revision"],
                "total_return": result["metrics"]["total_return"],
                "counts": result["counts"],
                "references": refs,
                "returns": result["returns"],
            }
        )

    backtest(20)
    repo.replace_factor_source(PROJECT, "momentum_20d", factor.replace("] = 20,", "] = 60,"))
    backtest(60)
    preview = history.factor_restore_preview(PROJECT, "main", "momentum_20d", target)
    repo.restore_factor(PROJECT, "momentum_20d", target, preview["token"], "restore-in-demo")
    # Alter every live price family before replay; the stored partitions must still drive execution.
    scale = np.exp(0.002 * bars.groupby("symbol").cumcount())
    for field in (
        "open",
        "high",
        "low",
        "close",
        "raw_open",
        "raw_high",
        "raw_low",
        "raw_close",
        "limit_up",
        "limit_down",
    ):
        bars[field] *= scale
    bars["amount"] = bars.close * bars.volume
    runtime.write("rq.bars", bars)
    backtest(20)
    assert results[0]["returns"] == results[2]["returns"] != results[1]["returns"]
    assert (
        results[0]["factor_revision"]
        < results[1]["factor_revision"]
        < results[2]["factor_revision"]
    )
    assert results[0]["revision"] == results[2]["revision"] != results[1]["revision"]
    live = run_project_backtest(PROJECT, START, END, "runtime")
    assert live["returns"] != results[2]["returns"]
    assert not np.isclose(live["metrics"]["total_return"], results[2]["total_return"])
    repo.close()
    current = ReportReferenceStore()
    original = results[0]["references"]
    wrong = [results[1]["references"][0], *original[1:]]
    assert current.validate(PROJECT, original)["status"] == "verified"
    root_path = Path(__file__).resolve().parents[1]
    baseline = subprocess.check_output(
        ["git", "show", "332d61f:apps/api/services/report_reference_service.py"], cwd=root_path
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "baseline.py"
        path.write_bytes(baseline)
        spec = importlib.util.spec_from_file_location("baseline", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        old = module.ReportReferenceStore()
        # Both revisions inspect the same run and DB. Exclude the optional recipe DB initialization cost.
        from alphalab.dataio.runtime import OperationsStore

        OperationsStore().save_recipe_draft(PROJECT, "# momentum fixture")
        benchmark = {
            version: {
                name: query_benchmark(store, refs)
                for name, refs in (("correct", original), ("mismatched", wrong))
            }
            for version, store in (("332d61f", old), ("current", current))
        }
    assert benchmark["current"]["mismatched"]["backtest_status"] == "mismatch"
    output = {
        "project": PROJECT,
        "sample": [START, END],
        "manifest": manifest["id"],
        "runs": results,
        "benchmark": benchmark,
        "changed_live_control": {
            "id": live["id"],
            "total_return": live["metrics"]["total_return"],
            "window": 20,
        },
    }
    (root / "case.json").write_text(json.dumps(output, indent=2))
    print(
        json.dumps(
            {
                **output,
                "runs": [
                    {k: v for k, v in r.items() if k not in ("references", "returns")}
                    for r in results
                ],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New or empty isolated output directory")
    directory = parser.parse_args().directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        parser.error("the output directory must be empty")
    os.environ["ALPHALAB_RUNTIME_DIR"] = str(directory / "runtime")
    os.environ["ALPHALAB_APP_DATA_DIR"] = str(directory / "seed")
    case(directory)

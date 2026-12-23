"""Real-price cost, rebalance and lookback grid. Each worker owns its database."""

import argparse
import hashlib
import json
import os
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from scripts.compare_course_strategies import PERIODS, source_for
from scripts.issue17_real_replay import verify_bars


def designs():
    for freq in ("monthly", "weekly"):
        for rule in ("momentum", "reversal", "lowvol", "equal"):
            for fee in (2.5, 0, 5, 10):
                for slip in (2, 0, 5, 10):
                    yield freq, rule, 20, fee, slip, "holdout"
            yield freq, rule, 20, 2.5, 2, "training"
        for window in (10, 40, 60, 120):
            for period in ("training", "holdout"):
                yield freq, "momentum", window, 2.5, 2, period
    yield "monthly", "strength", 20, 2.5, 2, "training"
    yield "monthly", "strength", 20, 2.5, 2, "holdout"


def render(freq, rule, window, fee, slip):
    def change(text, before, after):
        if text.count(before) != 1:
            raise ValueError(before)
        return text.replace(before, after)

    src = source_for(rule)
    if freq == "weekly":
        src = change(src, "    Monthly,", "    Weekly,")
        src = change(src, "Monthly.last_trading_day", "Weekly.last_trading_day")
    if rule == "momentum":
        src = change(src, "window=21)", f"window={window + 1})")
        src = change(src, "< 21:", f"< {window + 1}:")
    src = change(
        src, "commission_rate: float = 0.00025,", f"commission_rate: float = {fee / 10000},"
    )
    return change(src, "slippage_rate: float = 0.00020,", f"slippage_rate: float = {slip / 10000},")


def job(args):
    folder, design, digest = args
    freq, rule, window, fee, slip, stage = design
    name = "-".join(map(str, design))
    file = folder / (name + ".json")
    src = render(*design[:-1])
    sha = hashlib.sha256(src.encode()).hexdigest()
    if file.exists():
        old = json.loads(file.read_text(encoding="utf8"))
        if old["bars"] == digest and old["source"] == sha and old["period"] == list(PERIODS[stage]):
            return "cached " + name
        raise ValueError("Use an empty results directory")
    from alphalab import StrategyRepository
    from apps.api.services.strategy_service import run_project_backtest

    project = "test-" + hashlib.sha256(name.encode()).hexdigest()[:12]
    repo = StrategyRepository()
    try:
        repo.create_project(project, name=name, source=src)
    finally:
        repo.close()
    r = run_project_backtest(project, *PERIODS[stage], "demo")
    assert r["counts"]["executions"] > 0 and r["returns"]
    output = dict(design=design, period=PERIODS[stage], bars=digest, source=sha)
    for k in (
        "id",
        "source_sha256",
        "metrics",
        "returns",
        "counts",
        "execution_reliable",
        "research_valid",
        "warnings",
        "execution_invalid_reasons",
    ):
        output[k] = r[k]
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(output, ensure_ascii=False, allow_nan=False), encoding="utf8")
    tmp.replace(file)
    return name + " " + str(round(r["metrics"]["total_return"], 6))


def init_worker(root):
    path = root / str(os.getpid())
    os.environ["ALPHALAB_RUNTIME_DIR"] = str(path / "runtime")
    os.environ["ALPHALAB_APP_DATA_DIR"] = str(path / "seed")


def main(folder, workers):
    from concurrent.futures import as_completed

    for key in (
        "OPENBLAS_NUM_THREADS",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
    ):
        os.environ[key] = "1"
    folder.mkdir(parents=True, exist_ok=True)
    digest = verify_bars()
    errors = []
    with tempfile.TemporaryDirectory(prefix="issue17-", dir=folder.parent) as temp:
        with ProcessPoolExecutor(workers, initializer=init_worker, initargs=(Path(temp),)) as pool:
            futures = {pool.submit(job, (folder, d, digest)): d for d in designs()}
            for i, f in enumerate(as_completed(futures), 1):
                try:
                    print(i, f.result(), flush=True)
                except Exception as e:
                    errors.append((futures[f], str(e)))
                    print("ERROR", errors[-1], flush=True)
    if errors or verify_bars() != digest:
        raise RuntimeError(errors[:3])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("output", type=Path)
    cli.add_argument("--workers", type=int, default=4)
    args = cli.parse_args()
    main(args.output.resolve(), args.workers)

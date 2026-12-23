"""Replay factor revisions on the pinned QMT course sample, in an isolated store."""

import argparse
import hashlib
import json
import os
from pathlib import Path

from scripts.compare_course_strategies import PERIODS, source_for


def verify_bars():
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "data/manifest.json").read_text(encoding="utf8"))
    name = "data/market/bars.parquet"
    digest = hashlib.sha256((root / name).read_bytes()).hexdigest()
    if digest != manifest["files"][name]["sha256"]:
        raise ValueError("The course bars changed")
    return digest


def main(out):
    out.mkdir(parents=True, exist_ok=False)
    os.environ["ALPHALAB_RUNTIME_DIR"] = str(out / "runtime")
    os.environ["ALPHALAB_APP_DATA_DIR"] = str(out / "seed")
    digest = verify_bars()
    from alphalab import StrategyRepository
    from alphalab.strategy.history import SourceHistory
    from apps.api.services.backtest_analytics_service import compare_backtests
    from apps.api.services.strategy_service import run_project_backtest

    project, key = "real-momentum", "comparison_score"
    repo = StrategyRepository()
    repo.create_project(project, name="A-share momentum 20 vs 60", source=source_for("momentum"))
    history = SourceHistory(repo.path)

    def current():
        return history.factor_revisions(project, "main", key)[0]["id"]

    target = current()
    original = repo.get_factor_source(project, key)["source"]
    records = []

    def evaluate(label):
        if verify_bars() != digest:
            raise ValueError("Input changed")
        r = run_project_backtest(project, *PERIODS["holdout"], "demo")
        saved = {
            k: r[k]
            for k in (
                "id",
                "revision",
                "source_sha256",
                "validation_revision",
                "returns",
                "metrics",
                "counts",
                "execution_reliable",
                "research_valid",
                "warnings",
            )
        }
        saved.update(factor_revision=current(), label=label)
        records.append(saved)
        (out / (label + ".json")).write_text(json.dumps(saved, indent=2), encoding="utf8")
        print(label, r["id"], r["metrics"], flush=True)

    evaluate("original20")
    changed = original.replace("window=21", "window=61").replace("< 21:", "< 61:")
    assert changed != original
    repo.replace_factor_source(project, key, changed)
    evaluate("changed60")
    preview = history.factor_restore_preview(project, "main", key, target)
    repo.restore_factor(project, key, target, preview["token"], "course-restore-20")
    assert repo.get_factor_source(project, key)["source"] == original
    evaluate("restored20")
    repo.close()
    a, b, c = records
    assert a["returns"] == c["returns"] != b["returns"]
    assert a["source_sha256"] == c["source_sha256"] != b["source_sha256"]
    assert a["counts"]["executions"] > 0
    for tag, run in [("changed", b), ("restored", c)]:
        comparison = compare_backtests([a["id"], run["id"]])
        (out / (tag + "-pair.json")).write_text(json.dumps(comparison, indent=2), encoding="utf8")
    (out / "verified.json").write_text(
        json.dumps(
            dict(
                bars_sha256=digest,
                ids=[x["id"] for x in records],
                identical_sessions=len(a["returns"]),
                max_abs_difference=0,
            ),
            indent=2,
        ),
        encoding="utf8",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    main(parser.parse_args().output.resolve())

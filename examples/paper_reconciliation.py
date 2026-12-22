"""Offline issue 21 walkthrough. Run from the repository root: python -m examples.paper_reconciliation."""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


def demo(root):
    # Set runtime roots before importing AlphaLab. Everything in this example is disposable.
    os.environ["ALPHALAB_RUNTIME_DIR"] = str(root / "runtime")
    os.environ["ALPHALAB_APP_DATA_DIR"] = str(root / "app")
    os.environ["ALPHALAB_CACHE_DIR"] = str(root / "cache")
    import pandas as pd

    from alphalab import ResultStore
    from alphalab.dataio.catalog import DataCatalog
    from alphalab.execution.ledger import configure_account, sleeve_id
    from apps.api.services.paper_service import run_paper

    catalog = DataCatalog(root / "runtime")
    symbol = "600000.SH"
    row = {"date": pd.Timestamp("2025-01-03"), "symbol": symbol}
    for dataset, fields in [
        (
            "rq.bars",
            dict(
                close=10.0,
                raw_close=10.0,
                volume=10000.0,
                amount=100000.0,
                limit_up=11.0,
                limit_down=9.0,
            ),
        ),
        ("rq.paused", {"paused": False}),
    ]:
        directory = catalog.path(dataset)
        directory.mkdir(parents=True, exist_ok=True)
        pd.DataFrame([{**row, **fields}]).to_parquet(directory / "session.parquet", index=False)
    project = "classroom"
    strategy_specs = (("value", 80000, 0.10), ("trend", 120000, 0.05))
    signals = []
    with closing(ResultStore()) as store:
        configure_account(
            store,
            "class",
            200000,
            {sleeve_id(project, key): budget for key, budget, _ in strategy_specs},
        )
        store.ensure_backtest_subject(project, project)
        for key, _, target in strategy_specs:
            # Two explicit teaching fixtures. Production signals pin the SDK package via POST /api/paper/signals.
            source = json.dumps({"strategy": key, "target_weights": {symbol: target}}, sort_keys=True)
            signals.append(
                store.save_signal(
                    project,
                    "2025-01-02",
                    {symbol: target},
                    profile="runtime",
                    strategy_key=key,
                    revision=1,
                    source_sha256=hashlib.sha256(source.encode()).hexdigest(),
                )
            )
    args = dict(
        account_id="class",
        profile="runtime",
        capital_levels=[900, 10000, 1000000],
    )
    preview = run_paper(**args, signal_ids=signals)
    receipt = run_paper(
        **args,
        signal_ids=signals,
        execute=True,
        confirm=True,
        preview_id=preview["preview_id"],
    )
    assert receipt == run_paper(
        **args,
        signal_ids=list(reversed(signals)),
        execute=True,
        confirm=True,
        preview_id=preview["preview_id"],
    )
    assert receipt["reconciliation"]["balanced"]
    fills_by_sleeve = {o["sleeve"]: o["fill_quantity"] for o in receipt["orders"]}
    assert fills_by_sleeve[sleeve_id(project, "value")] == 600
    assert fills_by_sleeve[sleeve_id(project, "trend")] == 400
    print(json.dumps(receipt, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    with TemporaryDirectory(prefix="alphalab-issue21-") as temporary:
        demo(Path(temporary))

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
    strategy_ids = ("value", "trend")
    signals = []
    with closing(ResultStore()) as store:
        configure_account(
            store,
            "class",
            200000,
            {sleeve_id(project, key): budget for key, budget in zip(strategy_ids, (80000, 120000))},
        )
        store.ensure_backtest_subject(project, project)
        for key in strategy_ids:
            # Two explicit teaching fixtures. Production signals pin the SDK package via POST /api/paper/signals.
            source = json.dumps({"strategy": key, "target_weights": {symbol: 0.1}}, sort_keys=True)
            signals.append(
                store.save_signal(
                    project,
                    "2025-01-02",
                    {symbol: 0.1},
                    profile="runtime",
                    strategy_key=key,
                    revision=1,
                    source_sha256=hashlib.sha256(source.encode()).hexdigest(),
                )
            )
    reports = []
    for signal in signals:
        args = dict(
            account_id="class",
            profile="runtime",
            signal_id=signal,
            capital_levels=[900, 10000, 1000000],
        )
        preview = run_paper(**args)
        receipt = run_paper(**args, execute=True, confirm=True, preview_id=preview["preview_id"])
        assert receipt == run_paper(
            **args, execute=True, confirm=True, preview_id=preview["preview_id"]
        )
        reports.append(receipt)
    assert reports[-1]["reconciliation"]["balanced"]
    print(json.dumps(reports, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    with TemporaryDirectory(prefix="alphalab-issue21-") as temporary:
        demo(Path(temporary))

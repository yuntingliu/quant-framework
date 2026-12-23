"""Partition and date evidence collected by a snapshot data engine."""

import pandas as pd

from alphalab import SnapshotStore, create_runtime_engine


def write_partition(root, path, **columns):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(columns).to_parquet(target, index=False)


def test_snapshot_separates_scanned_partitions_from_coverage_and_requested_from_returned_dates(tmp_path):
    current = ["2024-02-02"]
    stale = ["2022-05-03"]
    bars = "rq/bars/current.parquet"
    old_bars = "rq/bars/old.parquet"
    state = "rq/market_state/paused/current.parquet"
    factors = "canonical/factor_returns/unused.parquet"
    for name, dates in ((bars, current), (old_bars, stale)):
        write_partition(tmp_path, name, date=pd.to_datetime(dates), symbol=["AAA"], close=[11.0])
    write_partition(tmp_path, state, date=pd.to_datetime(current), symbol=["AAA"], paused=[False])
    write_partition(tmp_path, factors, date=pd.to_datetime(current), rf=[0.01])
    snapshots = SnapshotStore(tmp_path)
    manifest = snapshots.capture()
    entries = {entry["path"]: {key: entry[key] for key in ("dataset", "path", "sha256", "bytes")}
               for entry in manifest["files"]}

    with snapshots.open(manifest["id"]) as engine:
        assert engine.read_trace.to_dict()["partitions"] == []
        for _ in range(2):
            frame = engine.get_bars(["AAA"], "2024-02-01", "2024-02-05")
            assert frame.date.dt.date.astype(str).tolist() == current
        trace = engine.read_trace.to_dict()
        assert trace["version"] == 1 and trace["data_manifest_id"] == manifest["id"]
        assert trace["partitions"] == [entries[path] for path in sorted([bars, state])]
        assert trace["coverage_partitions"] == [entries[path] for path in sorted([old_bars, bars, state])]
        assert trace["queries"] == [{
            "operation": "get_bars", "start": "2024-02-01", "end": "2024-02-05",
            "returned_range": {"column": "date", "start": current[0], "end": current[0]},
        }]
    with snapshots.open(manifest["id"]) as second:
        assert second.read_trace.to_dict()["queries"] == []
    assert create_runtime_engine(tmp_path).read_trace is None


def test_snapshot_records_full_provider_scans_and_pit_query_bounds(tmp_path):
    dates = pd.to_datetime(["2024-02-02"])
    write_partition(tmp_path, "rq/instruments/master.parquet", snapshot_date=dates, symbol=["AAA"])
    write_partition(tmp_path, "canonical/fundamentals/old.parquet", available_date=dates,
                    symbol=["AAA"], quarter=["2023q4"], eps=[1.0])
    write_partition(tmp_path, "canonical/fundamentals/later.parquet", available_date=pd.to_datetime(["2024-05-01"]),
                    symbol=["AAA"], quarter=["2024q1"], eps=[2.0])
    write_partition(tmp_path, "canonical/factor_returns/returns.parquet", date=dates, rf=[0.01])
    write_partition(tmp_path, "rq/market_state/daily_factors/factors.parquet",
                    date=dates, symbol=["AAA"], field=["size"], value=[0.2])
    write_partition(tmp_path, "rq/market_state/index_components/index.parquet",
                    date=dates, index_symbol=["IDX"], symbol=["AAA"])
    write_partition(tmp_path, "rq/market_state/is_st/state.parquet", date=dates, symbol=["AAA"], is_st=[False])
    snapshots = SnapshotStore(tmp_path)
    manifest = snapshots.capture()
    with snapshots.open(manifest["id"]) as engine:
        engine.get_instrument_master()
        assert engine.get_instruments("2024-01-01").empty
        values = engine.get_fundamentals(["AAA"], ["eps"], "2023q4", "2024q1", asof_date="2024-02-05")
        assert values.eps.tolist() == [1.0]
        engine.get_market_state(["AAA"], "2024-02-01", "2024-02-29", fields=["is_st"])
        engine.get_daily_factors(["AAA"], ["size"], "2024-02-01", "2024-02-29")
        engine.get_index_components(["IDX"], "2024-02-01", "2024-02-29")
        engine.get_factors(["rf"], "2024-02-01", "2024-02-29")
        engine.get_risk_free_rate("2024-02-01", "2024-02-05")
        trace = engine.read_trace.to_dict()
    assert {entry["path"] for entry in trace["partitions"]} == {entry["path"] for entry in manifest["files"]}
    queries = {q["operation"]: q for q in trace["queries"]}
    assert queries["get_fundamentals"] == {
        "operation": "get_fundamentals", "start_quarter": "2023q4", "end_quarter": "2024q1",
        "asof_date": "2024-02-05", "returned_range": {"column": "available_date", "start": "2024-02-02", "end": "2024-02-02"},
    }
    assert queries["get_instruments"]["returned_range"] is None
    assert queries["get_instrument_master"]["returned_range"]["column"] == "snapshot_date"
    for method in ("get_market_state", "get_daily_factors", "get_index_components", "get_factors", "get_risk_free_rate"):
        assert queries[method]["returned_range"]["start"] == "2024-02-02"

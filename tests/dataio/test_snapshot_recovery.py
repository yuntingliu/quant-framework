import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from alphalab import ResultStore, SnapshotStore
from alphalab.cli import main
from alphalab.dataio import DataLoadError
from alphalab.dataio.snapshot_recovery import verify_snapshot_recovery


def test_recovery_audit_never_migrates_historical_results(tmp_path):
    db = tmp_path / "app" / "alphalab.db"
    db.parent.mkdir()
    shutil.copyfile(Path(__file__).resolve().parents[1] / "fixtures/legacy_app.db", db)
    before = db.read_bytes()
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        count, = conn.execute("SELECT count(*) FROM backtests").fetchone()
    check = verify_snapshot_recovery(tmp_path)
    assert check["unpinned_backtests"] == count > 0
    assert check["manifests"] == 0
    assert not (tmp_path / "snapshots").exists()
    assert db.read_bytes() == before

    with closing(ResultStore(db)) as store:
        assert store.stats()["backtests"] == count
    assert verify_snapshot_recovery(tmp_path)["unpinned_backtests"] == count


def test_restore_detects_lost_manifest_even_when_unreferenced(tmp_path):
    store = SnapshotStore(tmp_path)
    first = store.capture(["rq.bars"])["id"]
    second = store.capture(["rq.paused"])["id"]
    before = verify_snapshot_recovery(tmp_path)
    (store.manifests / f"{second}.json").unlink()
    with pytest.raises(DataLoadError, match="inventory differs"):
        verify_snapshot_recovery(tmp_path, expected=before["inventory_sha256"])
    store.register_report(first, report_id="research/r1", title="Risk")
    (store.manifests / f"{first}.json").unlink()
    with pytest.raises(DataLoadError, match="registered reports"):
        verify_snapshot_recovery(tmp_path)


@pytest.mark.parametrize(("source", "table", "column"), [
    ("backtests", "backtests", "provenance_json"),
    ("jobs", "backtest_jobs", "request_json"),
    ("experiments", "research_experiments", "protocol_json"),
    ("reports", "report_reference_reservations", "reference_json"),
])
def test_recovery_reports_missing_references(tmp_path, source, table, column):
    missing = "0" * 64
    db = tmp_path / "app" / "alphalab.db"
    db.parent.mkdir()
    doc = {
        "backtests": {"data": {"kind": "data_snapshot"}},
        "reports": {"kind": "backtest", "details": {"data_manifest": {"id": missing}}},
    }.get(source, {"data_manifest_id": missing})
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(f"CREATE TABLE {table} ({column} TEXT)")
        conn.execute(f"INSERT INTO {table} VALUES (?)", (json.dumps(doc),))
    with pytest.raises(DataLoadError, match=f"referenced by {source} is missing"):
        verify_snapshot_recovery(tmp_path)


def test_cli_refuses_missing_data_corrupt_object_and_uncheckpointed_db(tmp_path, capsys):
    root = tmp_path / "absent"
    assert main(["data", "verify-snapshots", str(root)]) == 1
    assert not root.exists()
    store = SnapshotStore(root)
    partition = root / "rq" / "bars" / "sample.parquet"
    partition.parent.mkdir(parents=True)
    partition.write_bytes(b"fixture")
    manifest = store.capture(["rq.bars"])
    assert main(["data", "verify-snapshots", str(root)]) == 0
    assert json.loads(capsys.readouterr().out)["verified_objects"] == 1
    obj = store.objects / manifest["files"][0]["sha256"]
    obj.write_bytes(b"damaged")
    assert main(["data", "verify-snapshots", str(root)]) == 1
    assert "corrupt snapshot object" in capsys.readouterr().err
    obj.write_bytes(partition.read_bytes())
    store.register_report(manifest["id"], report_id="r", title="t")
    (store.root / "references.sqlite3-wal").write_bytes(b"pending changes")
    assert main(["data", "verify-snapshots", str(root)]) == 1
    assert "checkpointed" in capsys.readouterr().err


@pytest.mark.parametrize("damage", ["missing database", "missing recipe", "corrupt recipe"])
def test_recover_all_recipes_in_merged_partition(tmp_path, damage):
    import hashlib

    import pandas as pd

    from alphalab.dataio.runtime import RuntimeStore

    rows = pd.DataFrame([{"date": "2024-01-04", "symbol": "000001.SZ", "paused": False}])
    for day, source in (("2024-01-04", "# earlier"), ("2024-01-08", "# later")):
        RuntimeStore(tmp_path, recipe_source=source).write("rq.paused", rows.assign(date=day))
    SnapshotStore(tmp_path).capture(["rq.paused"])
    assert verify_snapshot_recovery(tmp_path)["verified_recipes"] == 2

    path = tmp_path / "app" / "dataio.db"
    earlier = hashlib.sha256(b"# earlier").hexdigest()
    if damage == "missing database":
        path.unlink()
        message = "Missing acquisition recipe database"
    else:
        with closing(sqlite3.connect(path)) as db, db:
            if damage == "missing recipe":
                db.execute("DELETE FROM acquisition_recipes WHERE sha256=?", (earlier,))
                message = "Missing retained acquisition recipe"
            else:
                db.execute("UPDATE acquisition_recipes SET source='changed' WHERE sha256=?", (earlier,))
                message = "recipe checksum mismatch"
    with pytest.raises(DataLoadError, match=message):
        verify_snapshot_recovery(tmp_path)

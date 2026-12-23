import hashlib
import json
from datetime import datetime

import pandas as pd

from alphalab import SnapshotStore
from alphalab.dataio.runtime import OperationsStore, RuntimeStore
from alphalab.dataio.sync import RQAcquirer, SyncJobManager

PUBLISH = '''import pandas as pd
from alphalab.data_sdk.v1 import data_recipe

@data_recipe(id="history", label="History")
def recipe(context):
    context.publish("rq.paused", pd.DataFrame([{"date": "2024-01-05", "symbol": "000001.SZ", "paused": False}]))
'''


def test_recipe_publications_follow_partition_content_and_shared_history(tmp_path):
    snapshots = SnapshotStore(tmp_path)
    operations = OperationsStore(tmp_path)
    manager = SyncJobManager(tmp_path)
    try:
        first = manager.run_recipe_now(PUBLISH, project_id="one")
        assert first["status"] == "succeeded", first
        old = snapshots.capture(["rq.paused"])
        second_source = PUBLISH.replace("2024-01-05", "2024-01-08")
        second = manager.run_recipe_now(second_source, project_id="two")
        assert second["status"] == "succeeded", second
    finally:
        manager.shutdown()

    new = snapshots.capture(["rq.paused"])
    first_hash, second_hash = [hashlib.sha256(s.encode()).hexdigest() for s in (PUBLISH, second_source)]
    assert operations.acquisition_recipe(first_hash) == PUBLISH
    assert operations.acquisition_recipe(second_hash) == second_source
    operations.save_recipe_draft("two", "# later draft")
    receipt = snapshots.manifest(new["id"])["files"][0]["acquisition"]
    assert receipt == {
        "status": "recorded", "written_at": receipt["written_at"],
        "job_id": second["id"], "recipe_sha256": second_hash, "merged": True,
        "recipe_versions": sorted([first_hash, second_hash]), "includes_unattributed_writes": False,
    }
    assert datetime.fromisoformat(receipt["written_at"]).tzinfo is not None
    assert old["files"][0]["acquisition"]["recipe_versions"] == [first_hash]
    assert old["files"][0]["acquisition"]["merged"] is False
    assert snapshots.manifest(old["id"]) == old
    assert snapshots.capture(["rq.paused"])["files"] == new["files"]


def test_changed_and_legacy_files_never_inherit_an_unverified_recipe(tmp_path):
    runtime = RuntimeStore(tmp_path, recipe_source=PUBLISH)
    snapshots = SnapshotStore(tmp_path)
    rows = pd.DataFrame([{"date": "2024-01-04", "symbol": "000001.SZ", "paused": False}])
    runtime.write("rq.paused", rows)
    partition = runtime.catalog.files("rq.paused")[0]
    pd.read_parquet(partition).assign(paused=True).to_parquet(partition, index=False)
    changed = snapshots.capture(["rq.paused"])
    assert changed["files"][0]["acquisition"] == {"status": "unrecorded"}
    RuntimeStore(tmp_path).write("rq.paused", rows.assign(date="2024-01-09"))
    later = snapshots.capture(["rq.paused"])["files"][0]["acquisition"]
    assert later["includes_unattributed_writes"] and later["merged"]
    assert later["recipe_versions"] == [] and later["recipe_sha256"] is None
    runtime.write("rq.paused", rows.assign(date="2024-01-10"))
    mixed = snapshots.capture(["rq.paused"])["files"][0]["acquisition"]
    assert mixed["includes_unattributed_writes"] and mixed["merged"]
    assert mixed["recipe_versions"] == [hashlib.sha256(PUBLISH.encode()).hexdigest()]

    del changed["id"], changed["files"][0]["acquisition"]
    changed["version"] = 1
    payload = json.dumps(changed, sort_keys=True, separators=(",", ":")).encode()
    identity = hashlib.sha256(payload).hexdigest()
    (snapshots.manifests / f"{identity}.json").write_bytes(payload)
    assert snapshots.manifest(identity) == {"id": identity, **changed}
    with snapshots.open(identity) as engine:
        assert engine is not None


def test_request_recipe_records_the_executed_source_at_the_rq_writer(tmp_path, monkeypatch):
    class Acquirer:
        def instruments(self, snapshot_date, **kwargs):
            return pd.DataFrame([{
                "snapshot_date": snapshot_date, "symbol": "000001.SZ", "asset_type": "CS",
                "listed_date": "2000-01-01", "de_listed_date": "2999-12-31",
                "exchange": "XSHE", "board_type": "MainBoard", "round_lot": 100,
            }])

    monkeypatch.setattr(RQAcquirer, "from_env", lambda: Acquirer())
    source = '''from alphalab.data_sdk.v1 import data_recipe, RQSyncRequest

@data_recipe(id="delegated", label="Delegated")
def recipe(context):
    return RQSyncRequest(template_id="rq.a_share_research", datasets=["instruments"],
                         symbols=["000001.SZ"], start="2024-01-01", end="2024-01-05")
'''
    manager = SyncJobManager(tmp_path)
    try:
        job = manager.run_recipe_now(source, project_id="request-project")
        assert job["status"] == "succeeded", job
    finally:
        manager.shutdown()
    entry = SnapshotStore(tmp_path).capture(["rq.instruments"])["files"][0]["acquisition"]
    assert entry["job_id"] == job["id"]
    assert entry["recipe_versions"] == [hashlib.sha256(source.encode()).hexdigest()]


def test_recipe_failure_and_retry_record_only_published_partitions(tmp_path, monkeypatch):
    source = PUBLISH + '''
    import os
    if os.environ.get("ALPHALAB_TEST_PAUSE_RECIPE"):
        raise ValueError("stopped after first partition")
    context.publish("rq.paused", pd.DataFrame([{"date": "2024-02-01", "symbol": "000001.SZ", "paused": True}]))
'''
    manager = SyncJobManager(tmp_path)
    snapshots = SnapshotStore(tmp_path)
    try:
        monkeypatch.setenv("ALPHALAB_TEST_PAUSE_RECIPE", "1")
        failed = manager.run_recipe_now(source, project_id="example")
        assert failed["status"] == "failed"
        partial = snapshots.capture(["rq.paused"])
        assert len(partial["files"]) == 1
        assert partial["files"][0]["acquisition"]["job_id"] == failed["id"]
        monkeypatch.delenv("ALPHALAB_TEST_PAUSE_RECIPE")
        retried = manager.run_recipe_now(source, project_id="example")
        assert retried["status"] == "succeeded", retried
    finally:
        manager.shutdown()

    complete = snapshots.capture(["rq.paused"])
    digest = hashlib.sha256(source.encode()).hexdigest()
    assert len(complete["files"]) == 2
    for entry in complete["files"]:
        assert entry["acquisition"]["job_id"] == retried["id"]
        assert entry["acquisition"]["recipe_versions"] == [digest]
    assert RuntimeStore(tmp_path).read("rq.paused").shape[0] == 2
    assert snapshots.manifest(partial["id"]) == partial

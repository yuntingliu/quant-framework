import json
import sqlite3
from contextlib import closing

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from alphalab import ResultStore, SnapshotStore
from apps.api.routers import data


@pytest.mark.parametrize("has_experiment_table", [False, True], ids=["pre_experiments", "current_schema"])
def test_retention_api_lists_frozen_runs_and_all_job_states(tmp_path, monkeypatch, has_experiment_table):
    snapshots = SnapshotStore(tmp_path)
    manifest = snapshots.capture(["rq.bars"])
    identity = manifest["id"]
    other = snapshots.capture(["rq.paused"])
    database = tmp_path / "app" / "alphalab.db"
    returns = pd.Series([0.01], index=pd.to_datetime(["2024-01-02"]))
    jobs = []
    with closing(ResultStore(database)) as store:
        for run_id, selected in (("run-z", manifest), ("other", other), ("run-a", manifest)):
            store.save_backtest(returns, {}, backtest_id=run_id, provenance={
                "data_manifest_id": selected["id"], "data": {"kind": "data_snapshot", "manifest": selected},
            })
        store.save_backtest(returns, {}, backtest_id="historical-unpinned")
        for status in ("queued", "running", "succeeded", "failed", "interrupted"):
            job_id = store.create_backtest_job({"data_manifest_id": identity})
            store.update_backtest_job(job_id, status=status)
            jobs.append({"id": job_id, "status": status})
        store.create_backtest_job({"data_manifest_id": other["id"]})

    if not has_experiment_table:
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("DROP TABLE research_experiments")
    before = database.read_bytes()
    monkeypatch.setattr(data, "SnapshotStore", lambda: snapshots)
    app = FastAPI()
    app.include_router(data.router)
    with TestClient(app) as client:
        path = f"/api/data/snapshots/{identity}"
        preview = client.get(path + "/deletion-check")
        assert preview.status_code == 200
        check = preview.json()
        assert check["backtests"] == ["run-a", "run-z"]
        assert sorted(check["jobs"], key=lambda job: job["id"]) == sorted(jobs, key=lambda job: job["id"])
        assert check["experiments"] == []
        assert check["research_indexes"] == {
            "backtests": "available", "jobs": "available",
            "experiments": "available" if has_experiment_table else "not_initialized",
        }
        assert {"BACKTEST_REFERENCES_EXIST", "JOB_REFERENCES_EXIST", "REFERENCE_COVERAGE_UNVERIFIED"} <= set(check["reasons"])
        rejected = client.delete(path)
        assert rejected.status_code == 409
        assert rejected.json()["detail"] == check
    assert database.read_bytes() == before
    assert snapshots.manifest(identity) == manifest


def test_retention_keeps_known_experiments_when_one_protocol_is_corrupt(tmp_path):
    snapshots = SnapshotStore(tmp_path)
    identity = snapshots.capture(["rq.bars"])["id"]
    database = tmp_path / "app" / "alphalab.db"
    database.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE research_experiments(id TEXT PRIMARY KEY, protocol_json TEXT NOT NULL)")
        for label in ("unverified", "pinned"):
            connection.execute("INSERT INTO research_experiments VALUES (?, ?)", (label, json.dumps({
                "data_manifest_id": identity, "data_snapshot_status": label,
            })))
        connection.execute("INSERT INTO research_experiments VALUES ('other', ?)", (json.dumps({
            "data_manifest_id": "0" * 64, "data_snapshot_status": "pinned",
        }),))
        connection.execute("INSERT INTO research_experiments VALUES ('damaged', 'not JSON')")

    before = database.read_bytes()
    check = snapshots.deletion_check(identity)
    assert check["research_indexes"] == {
        "backtests": "not_initialized", "jobs": "not_initialized", "experiments": "unreadable",
    }
    assert sorted(check["experiments"], key=lambda item: item["id"]) == [
        {"id": state, "data_snapshot_status": state} for state in ("pinned", "unverified")
    ]
    assert "EXPERIMENT_REFERENCES_EXIST" in check["reasons"]
    assert not check["can_delete"]
    assert database.read_bytes() == before


def test_retention_does_not_create_missing_research_db(tmp_path):
    snapshots = SnapshotStore(tmp_path)
    identity = snapshots.capture(["rq.bars"])["id"]
    check = snapshots.deletion_check(identity)
    assert check["research_indexes"] == dict.fromkeys(("backtests", "jobs", "experiments"), "not_initialized")
    assert not check["can_delete"]
    assert not (tmp_path / "app" / "alphalab.db").exists()

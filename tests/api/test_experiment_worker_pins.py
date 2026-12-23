import sqlite3
from contextlib import closing

import pytest

from alphalab import ResultStore, StrategyRepository
from alphalab.validation.repository import ValidationRepository
from apps.api.services import strategy_service
from apps.api.services.backtest_job_service import BacktestJobManager


@pytest.mark.parametrize("damaged", ["strategy", "validation"])
def test_queued_experiment_checks_frozen_source_before_execution(tmp_path, monkeypatch, damaged):
    path = tmp_path / "app" / "alphalab.db"
    project = "frozen-project"
    with closing(StrategyRepository(path)) as repository, closing(ValidationRepository(path)) as validation:
        repository.clone_project("sdk-v1-default", project)
        pins = {
            "strategy": repository.get_package(project, 1)["source_sha256"],
            "validation": validation.get_or_create(project)["source_sha256"],
        }
    with closing(ResultStore(path)) as store:
        job_id = store.create_backtest_job({
            "project_id": project, "profile": "runtime", "revision": 1, "validation_revision": 1,
            "data_manifest_id": "0" * 64, "experiment_source_pins": pins,
            "start_date": "2024-01-01", "end_date": "2024-12-31",
        })
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE validation_sources SET source='broken draft!' WHERE project_id=?", (project,))
        if damaged == "strategy":
            db.execute("UPDATE strategy_source_packages SET source_sha256=? WHERE project_id=? AND revision=1",
                       ("1" * 64, project))
        else:
            db.execute("UPDATE validation_source_packages SET source=source || ? WHERE project_id=? AND revision=1",
                       ("\n# damaged", project))

    monkeypatch.setattr(strategy_service, "repository", lambda: StrategyRepository(path))
    monkeypatch.setattr(strategy_service, "SnapshotStore", lambda: pytest.fail("unverified source reached the snapshot"))
    jobs = BacktestJobManager(path)
    try:
        jobs.get(job_id)
    finally:
        jobs.shutdown()
    with closing(ResultStore(path)) as store:
        job = store.get_backtest_job(job_id)
        assert job["status"] == "failed" and job["error_code"] == "DATA_LOAD_FAILED", job
        assert damaged in job["error_summary"]
        assert store.get_backtest_record(job_id) is None

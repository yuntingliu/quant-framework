import json
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from threading import Barrier, Event

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from alphalab import SnapshotStore, StrategyRepository, create_runtime_engine
from alphalab.dataio.runtime import OperationsStore, RuntimeStore
from alphalab.store import ResultStore
from alphalab.strategy.source import update_parameter_default
from alphalab.validation.repository import ValidationRepository
from apps.api.routers import experiments
from apps.api.services import strategy_service
from apps.api.services.backtest_job_service import BacktestJobManager
from apps.api.services.experiment_service import ExperimentManager, walk_forward_results


@pytest.mark.parametrize("value", [0, -1, 1.5, True, "10"])
def test_runtime_budget_rejects_invalid_values(setup_experiment, value):
    repository, spec = setup_experiment
    with pytest.raises(ValueError):
        repository.create_experiment({**spec, "max_runtime_seconds": value})
    assert repository.list_experiments(spec["project_id"]) == []


@pytest.mark.parametrize("stage", ["planned", "queued", "running", "completed"])
def test_runtime_budget_survives_restart_and_preserves_results(setup_experiment, stage):
    repository, spec = setup_experiment
    identity = repository.create_experiment({**spec, "max_runtime_seconds": 60})["id"]
    assert repository.get_experiment(identity)["execution"] is None
    repository.start_experiment(identity)
    job = repository.advance_experiment(identity) if stage != "planned" else None
    store = ResultStore(repository.path)
    try:
        if stage in {"running", "completed"}:
            assert store.claim_backtest_job(job)
        if stage == "completed":
            complete_trial(repository, job, 1.0)
        with repository._conn:
            repository._conn.execute(
                "UPDATE experiment_execution SET started_at = datetime('now', '-61 seconds') WHERE experiment_id = ?", (identity,),
            )
        started_at = repository.get_experiment(identity)["execution"]["started_at"]
        reopened = StrategyRepository(repository.path)
        try:
            assert reopened.start_experiment(identity)["execution"]["started_at"] == started_at
            if stage == "queued":
                assert not store.claim_backtest_job(job)
            next_job = reopened.advance_experiment(identity)
            state = reopened.get_experiment(identity)
            assert state["execution"]["error"] == "Runtime budget exhausted"
            if stage == "running":
                assert next_job == job
                assert state["execution"]["status"] == "cancelling"
                with pytest.raises(PermissionError, match="cancelling"):
                    reopened.delete_project(spec["project_id"])
                complete_trial(repository, job, 1.0)
                reopened.advance_experiment(identity)
            state = reopened.get_experiment(identity)
            assert state["execution"]["status"] == "cancelled"
            assert reopened.cancel_experiment(identity) == state
            assert reopened.start_experiment(identity) == state
            if stage in {"running", "completed"}:
                assert state["trials"][0]["result_id"] == job
                assert state["trials"][0]["status"] == "succeeded"
            if stage == "queued":
                assert store.get_backtest_job(job)["error_code"] == "EXPERIMENT_TIME_BUDGET_EXHAUSTED"
            assert repository._conn.execute("SELECT COUNT(*) FROM backtest_jobs").fetchone()[0] == (0 if job is None else 1)
        finally:
            reopened.close()
    finally:
        store.close()


def test_runtime_budget_does_not_rewrite_completed_experiment(setup_experiment):
    repository, spec = setup_experiment
    identity = repository.create_experiment({**spec, "max_runtime_seconds": 60})["id"]
    repository.start_experiment(identity)
    job = repository.advance_experiment(identity)
    while job:
        complete_trial(repository, job, 1.0)
        job = repository.advance_experiment(identity)
    with repository._conn:
        repository._conn.execute("UPDATE experiment_execution SET started_at = datetime('now', '-61 seconds') WHERE experiment_id = ?", (identity,))
    before = repository.get_experiment(identity)
    assert before["execution"]["status"] == "succeeded"
    assert repository.advance_experiment(identity) is None
    assert repository.get_experiment(identity) == before


@pytest.mark.parametrize("stop", ["cancel", "budget", "budget_restart"])
@pytest.mark.parametrize("fails", [False, True])
def test_running_stop_drains_worker_and_retains_result(setup_experiment, stop, fails):
    repository, spec = setup_experiment
    identity = repository.create_experiment({**spec, "max_runtime_seconds": 60})["id"]
    started, release = Event(), Event()
    calls = []

    def runner(*args, backtest_id=None):
        calls.append(backtest_id)
        started.set()
        assert release.wait(10)
        if fails:
            raise ValueError("retained trial failure")
        with sqlite3.connect(repository.path) as connection:
            connection.execute("INSERT INTO backtests(id, config_yaml) VALUES (?, '')", (backtest_id,))
        return {"id": backtest_id, "metrics": {"sharpe": 1.0}}

    jobs = BacktestJobManager(repository.path, runner=runner)
    manager = ExperimentManager(repository.path, jobs)
    try:
        manager.start(identity)
        assert started.wait(10)
        if stop == "cancel":
            assert manager.cancel(identity)["execution"]["status"] == "cancelling"
        else:
            with repository._conn:
                repository._conn.execute("UPDATE experiment_execution SET started_at = datetime('now', '-61 seconds') WHERE experiment_id = ?", (identity,))
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if repository.get_experiment(identity)["execution"]["status"] == "cancelling":
                    break
                time.sleep(0.02)
            assert repository.get_experiment(identity)["execution"]["status"] == "cancelling"
        before = repository.get_experiment(identity)["execution"]
        with pytest.raises(PermissionError, match="cancelling"):
            repository.delete_project(spec["project_id"])
        if stop == "cancel" and not fails:
            contender = BacktestJobManager(repository.path, runner=runner)
            contender.shutdown()
            assert repository.get_experiment(identity)["execution"]["status"] == "cancelling"
        if stop == "budget_restart":
            manager.shutdown()
        release.set()
        if stop == "budget_restart":
            jobs.shutdown()
            jobs = BacktestJobManager(repository.path, runner=runner)
            manager = ExperimentManager(repository.path, jobs)
            assert manager.start(identity)["execution"]["started_at"] == before["started_at"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = repository.get_experiment(identity)
            if state["execution"]["status"] == "cancelled":
                break
            time.sleep(0.02)
        assert state["execution"]["status"] == "cancelled"
        assert state["execution"]["error"] == ("Cancellation requested" if stop == "cancel" else "Runtime budget exhausted")
        assert state["trials"][0]["status"] == ("failed" if fails else "succeeded")
        if fails:
            assert state["trials"][0]["error"] == "retained trial failure"
        else:
            assert state["trials"][0]["result_id"] == calls[0]
        assert state["trials"][1]["status"] == "cancelled"
        assert repository._conn.execute("SELECT COUNT(*) FROM backtest_jobs").fetchone()[0] == 1
        assert len(calls) == 1
    finally:
        release.set()
        manager.shutdown()
        jobs.shutdown()


@pytest.mark.parametrize("order", ["cancel_first", "budget_first", "concurrent"])
def test_cancel_and_budget_keep_first_stop_reason(setup_experiment, order):
    repository, spec = setup_experiment
    identity = repository.create_experiment({**spec, "max_runtime_seconds": 60})["id"]
    repository.start_experiment(identity)
    job = repository.advance_experiment(identity)
    with repository._conn:
        repository._conn.execute("UPDATE experiment_execution SET started_at = datetime('now', '-61 seconds') WHERE experiment_id = ?", (identity,))
    barrier = Barrier(2)

    def stop(cancel):
        local = StrategyRepository(repository.path)
        try:
            if order == "concurrent":
                barrier.wait(timeout=5)
            if cancel:
                local.cancel_experiment(identity)
            else:
                local.advance_experiment(identity)
        finally:
            local.close()

    if order == "concurrent":
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(stop, value) for value in (True, False)]
            for future in futures:
                future.result(timeout=10)
    else:
        stop(order == "cancel_first")
        stop(order != "cancel_first")
    state = repository.get_experiment(identity)
    assert state["execution"]["status"] == "cancelled"
    reason = state["execution"]["error"]
    expected = "Cancellation requested" if order == "cancel_first" else "Runtime budget exhausted"
    assert reason in {"Cancellation requested", "Runtime budget exhausted"}
    if order != "concurrent":
        assert reason == expected
    store = ResultStore(repository.path)
    try:
        saved = store.get_backtest_job(job)
        assert saved["error_summary"] == reason
        assert saved["error_code"] == ("EXPERIMENT_CANCELLED" if reason == "Cancellation requested" else "EXPERIMENT_TIME_BUDGET_EXHAUSTED")
        assert not store.claim_backtest_job(job)
    finally:
        store.close()
    assert all(trial["status"] == "cancelled" and trial["error"] == reason for trial in state["trials"])
    assert repository.cancel_experiment(identity) == state
    assert repository._conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_walk_forward_migration_preserves_existing_trial_jobs(setup_experiment):
    repo, spec = setup_experiment
    identity = repo.create_experiment(spec)["id"]
    repo.start_experiment(identity)
    first_job = repo.advance_experiment(identity)
    complete_trial(repo, first_job, 1.0)
    queued_job = repo.advance_experiment(identity)
    before = repo.get_experiment(identity)
    columns = "id, experiment_id, candidate_id, stage, start_date, end_date, status, job_id, result_id, error"
    with repo._conn:
        repo._conn.execute("ALTER TABLE experiment_trials RENAME TO saved_trials")
        repo._conn.execute("""CREATE TABLE experiment_trials (
            id TEXT PRIMARY KEY, experiment_id TEXT NOT NULL, candidate_id TEXT NOT NULL,
            stage TEXT NOT NULL CHECK(stage IN ('validation','test')), start_date TEXT NOT NULL, end_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'planned', job_id TEXT REFERENCES backtest_jobs(id),
            result_id TEXT REFERENCES backtests(id), error TEXT,
            FOREIGN KEY(experiment_id, candidate_id) REFERENCES experiment_candidates(experiment_id, candidate_id))""")
        repo._conn.execute(f"INSERT INTO experiment_trials ({columns}) SELECT {columns} FROM saved_trials ORDER BY rowid")
        repo._conn.execute("DROP TABLE saved_trials")

    with closing(StrategyRepository(repo.path)) as migrated:
        assert migrated.get_experiment(identity) == before
        assert migrated.advance_experiment(identity) == queued_job
        assert migrated._conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_cancellation_migrates_existing_execution_table(setup_experiment):
    repository, spec = setup_experiment
    identity = repository.create_experiment(spec)["id"]
    repository.start_experiment(identity)
    schema = repository._conn.execute("SELECT sql FROM sqlite_master WHERE name = 'experiment_execution'").fetchone()[0]
    with repository._conn:
        repository._conn.execute("CREATE TEMP TABLE saved_execution AS SELECT * FROM experiment_execution")
        repository._conn.execute("DROP TABLE experiment_execution")
        repository._conn.execute(schema.replace("'cancelling', 'cancelled', ", ""))
        repository._conn.execute("INSERT INTO experiment_execution SELECT * FROM saved_execution")
    reopened = StrategyRepository(repository.path)
    try:
        assert reopened.get_experiment(identity)["execution"]["status"] == "running"
        assert reopened.cancel_experiment(identity)["execution"]["status"] == "cancelled"
        assert reopened._conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        reopened.close()


@pytest.mark.parametrize("status", ["succeeded", "failed"])
def test_cancel_preserves_terminal_experiment(setup_experiment, status):
    repository, spec = setup_experiment
    identity = repository.create_experiment(spec)["id"]
    repository.start_experiment(identity)
    with repository._conn:
        repository._conn.execute("UPDATE experiment_execution SET status = ? WHERE experiment_id = ?", (status, identity))
    before = repository.get_experiment(identity)
    assert repository.cancel_experiment(identity) == before


@pytest.mark.parametrize("stage", ["recorded", "queued", "running", "completed"])
def test_safe_cancellation_preserves_completed_results(setup_experiment, stage):
    repository, spec = setup_experiment
    identity = repository.create_experiment(spec)["id"]
    job = None
    if stage != "recorded":
        repository.start_experiment(identity)
        job = repository.advance_experiment(identity)
    if stage in {"running", "completed"}:
        store = ResultStore(repository.path)
        assert store.claim_backtest_job(job)
        store.close()
    if stage == "completed":
        complete_trial(repository, job, 1.0)
    state = repository.cancel_experiment(identity)
    if stage == "running":
        assert state["execution"]["status"] == "cancelling"
        with pytest.raises(PermissionError, match="active work"):
            repository.delete_project(spec["project_id"])
        complete_trial(repository, job, 1.0)
        reopened = StrategyRepository(repository.path)
        try:
            assert reopened.advance_experiment(identity) is None
            state = reopened.get_experiment(identity)
        finally:
            reopened.close()
    assert state["execution"]["status"] == "cancelled"
    if stage in {"running", "completed"}:
        assert state["trials"][0]["status"] == "succeeded"
        assert state["trials"][0]["result_id"] == job
    else:
        assert all(trial["status"] == "cancelled" for trial in state["trials"])
    assert repository.cancel_experiment(identity) == state
    assert repository.start_experiment(identity) == state
    assert repository.advance_experiment(identity) is None
    if job:
        store = ResultStore(repository.path)
        try:
            assert not store.claim_backtest_job(job)
        finally:
            store.close()
    assert repository._conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_cancel_races_with_job_claim(setup_experiment):
    repository, spec = setup_experiment
    identity = repository.create_experiment(spec)["id"]
    repository.start_experiment(identity)
    job = repository.advance_experiment(identity)

    def claim():
        store = ResultStore(repository.path)
        try:
            return store.claim_backtest_job(job)
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = pool.submit(claim)
        cancelled = pool.submit(repository.cancel_experiment, identity)
        state = cancelled.result()
        if claimed.result():
            assert state["execution"]["status"] == "cancelling"
            complete_trial(repository, job, 1.0)
            repository.advance_experiment(identity)
        else:
            assert state["execution"]["status"] == "cancelled"
    assert repository.get_experiment(identity)["execution"]["status"] == "cancelled"


def test_cancellation_api_and_queued_recovery(setup_experiment, monkeypatch):
    repository, spec = setup_experiment
    identity = repository.create_experiment(spec)["id"]
    repository.start_experiment(identity)
    repository.advance_experiment(identity)
    repository.cancel_experiment(identity)
    calls = []
    jobs = BacktestJobManager(repository.path, runner=lambda *args: calls.append(args))
    manager = ExperimentManager(repository.path, jobs)
    monkeypatch.setattr(experiments.experiment_service, "manager", lambda: manager)
    app = FastAPI()
    app.include_router(experiments.router)
    try:
        with TestClient(app) as client:
            assert client.post("/api/experiments/missing/cancel").status_code == 404
            response = client.post(f"/api/experiments/{identity}/cancel")
            assert response.status_code == 202
            assert response.json()["execution"]["status"] == "cancelled"
            assert manager.start(identity)["execution"]["status"] == "cancelled"
    finally:
        manager.shutdown()
        jobs.shutdown()
    assert calls == []


def _run_to_completion(repository, manager, experiment_id):
    manager.start(experiment_id)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        state = repository.get_experiment(experiment_id)
        if state["execution"]["status"] != "running":
            break
        time.sleep(0.05)
    assert state["execution"]["status"] == "succeeded", state
    return state


def _verify_whole_experiment_replay(repository, manager, original, runtime, bars):
    project_id = original["protocol"]["project_id"]
    project = repository.get_project(project_id)
    changed, _ = update_parameter_default(
        project["draft_source"], entrypoint_id="monthly_momentum", parameter="top_n", value=2,
    )
    repository.update_draft(project_id, changed)
    repository.update_metadata(project_id, name=project["name"], description="", profile="runtime",
                               settings={**project["settings"], "portfolio_value": 1000})
    with closing(ValidationRepository(repository.path)) as validations:
        source = validations.get_or_create(project_id)["source"]
        edited = validations.update_source(project_id, source.replace(
            "periods_per_year: int = 252", "periods_per_year: int = 52",
        ))
        assert edited["current_revision"] > original["protocol"]["validation_revision"]
    runtime.write("rq.bars", bars.assign(close=bars.close * 3, raw_close=bars.raw_close * 3))
    OperationsStore(runtime.root).save_recipe_draft(project_id, "# changed before replay")

    with closing(ResultStore(repository.path)) as results:
        originals = []
        for trial in original["trials"]:
            result_id = trial["result_id"]
            originals.append((results.get_backtest_record(result_id), results.load_returns(result_id),
                              results.load_weights(result_id)))
        replay = repository.replay_experiment(original["id"])
        assert replay["id"] != original["id"]
        assert replay["replay_of"] == original["id"]
        assert replay["protocol"] == original["protocol"]
        assert replay["execution"] is None
        repeated = _run_to_completion(repository, manager, replay["id"])
        assert repeated["execution"]["selection"] == original["execution"]["selection"]
        assert repeated["execution"]["out_of_sample_verified"] is False
        for old, new, (record, returns, weights) in zip(original["trials"], repeated["trials"], originals, strict=True):
            assert old["id"] != new["id"] and old["job_id"] != new["job_id"]
            assert new["status"] == "succeeded"
            assert (old["stage"], old["candidate_id"]) == (new["stage"], new["candidate_id"])
            old_id, new_id = old["result_id"], new["result_id"]
            assert old_id != new_id
            replay_record = results.get_backtest_record(new_id)
            assert (record["batch_id"], replay_record["batch_id"]) == (original["id"], replay["id"])
            for key in ("strategy_source_sha256", "validation_source_sha256", "settings_json",
                        "execution_json", "validation_output_json", "total_return", "sharpe"):
                assert replay_record[key] == record[key], key
            evidence = json.loads(record["provenance_json"])
            repeated_evidence = json.loads(replay_record["provenance_json"])
            for key in ("data_manifest_id", "data_read_trace", "recipe_version"):
                assert repeated_evidence[key] == evidence[key], key
            assert json.loads(record["execution_json"])
            for load, original_frame in ((results.load_returns, returns), (results.load_weights, weights)):
                assert not original_frame.empty
                pd.testing.assert_frame_equal(original_frame, load(new_id), check_exact=True)
                pd.testing.assert_frame_equal(original_frame, load(old_id), check_exact=True)
            assert results.get_backtest_record(old_id) == record
    assert repository.get_experiment(original["id"]) == original


def _experiment_market(root, db_path, monkeypatch, *, end="2024-06-28"):

    monkeypatch.setenv("ALPHALAB_RUNTIME_DIR", str(root))
    store = RuntimeStore(root)
    dates = pd.bdate_range("2023-11-01", end)
    prices = pd.Series([10 + i * 0.02 + (i % 7) * 0.01 for i in range(len(dates))])
    bars = pd.DataFrame({"date": dates, "symbol": "000001.SZ"})
    for field in ("open", "high", "low", "close", "raw_open", "raw_high", "raw_low", "raw_close"):
        bars[field] = prices.to_numpy()
    bars["volume"] = 100_000_000.0
    bars["amount"] = bars["close"] * bars["volume"]
    bars["limit_up"] = bars["close"] * 1.1
    bars["limit_down"] = bars["close"] * 0.9
    store.write("rq.bars", bars)
    store.write("rq.paused", bars[["date", "symbol"]].assign(paused=False))
    store.write("rq.is_st", bars[["date", "symbol"]].assign(is_st=False))
    store.write("rq.instruments", pd.DataFrame([{
        "symbol": "000001.SZ", "asset_type": "CS", "listed_date": "2000-01-01",
        "de_listed_date": "2999-12-31", "exchange": "XSHE", "board_type": "MainBoard",
        "round_lot": 100, "snapshot_date": "2023-11-01",
    }]))
    monkeypatch.setattr(strategy_service, "repository", lambda: StrategyRepository(db_path))
    monkeypatch.setattr(strategy_service, "ResultStore", lambda: ResultStore(db_path))
    monkeypatch.setattr(strategy_service, "_engine", lambda profile: create_runtime_engine(root))
    monkeypatch.setattr(strategy_service, "RuntimeStore", lambda: RuntimeStore(root))
    return store, bars


@pytest.mark.parametrize("pinned", [False, True], ids=["live_tie_break", "whole_snapshot_replay"])
def test_experiment_with_real_runtime_engine(setup_experiment, tmp_path, monkeypatch, pinned):
    repository, spec = setup_experiment
    root = tmp_path / "runtime"
    store, bars = _experiment_market(root, repository.path, monkeypatch)
    spec["validation"] = {"start": "2024-01-01", "end": "2024-03-29"}
    spec["test"] = {"start": "2024-04-01", "end": "2024-06-28"}
    if pinned:
        snapshots = SnapshotStore(root)
        spec["data_manifest_id"] = snapshots.capture()["id"]
        spec["candidates"] = [{"equal_weight": {"max_weight": weight}} for weight in (0.10, 0.50)]
        spec["selection_metric"] = "total_return"
        monkeypatch.setattr("alphalab.dataio.snapshots.RUNTIME_DIR", root)
        monkeypatch.setattr(strategy_service, "_engine", lambda _: pytest.fail("opened live engine"))
        operations = OperationsStore(root)
        recipe = operations.save_recipe_draft(spec["project_id"], "# at experiment creation")
    experiment = repository.create_experiment(spec)
    if pinned:
        operations.save_recipe_draft(spec["project_id"], "# edited after creation")
        store.write("rq.bars", bars.assign(close=bars.close * 2, raw_close=bars.raw_close * 2))
    jobs = BacktestJobManager(repository.path)
    manager = ExperimentManager(repository.path, jobs)
    try:
        state = _run_to_completion(repository, manager, experiment["id"])
        assert [trial["stage"] for trial in state["trials"]] == ["validation", "validation", "test"]
        assert all(trial["status"] == "succeeded" for trial in state["trials"])
        assert state["trials"][-1]["candidate_id"] == state["execution"]["selection"]["candidate_id"]
        selection = state["execution"]["selection"]
        if pinned:
            assert selection["scores"]["2"] > selection["scores"]["1"]
            assert selection["candidate_id"] == "2"
        else:
            assert selection["candidate_id"] == "1"
        results = ResultStore(repository.path)
        try:
            for trial in state["trials"]:
                record = results.get_backtest_record(trial["result_id"])
                assert record is not None
                if pinned:
                    request = results.get_backtest_job(trial["job_id"])["request"]
                    provenance = json.loads(record["provenance_json"])
                    assert request["data_manifest_id"] == provenance["data_manifest_id"] == spec["data_manifest_id"]
                    assert provenance["recipe_version"] == recipe
                    assert state["execution"]["data_mode"] == "snapshot"
                else:
                    assert state["execution"]["data_mode"] == "current_runtime"
                assert record["strategy_project_id"] == spec["project_id"]
                candidate = next(item for item in experiment["candidates"] if item["candidate_id"] == trial["candidate_id"])
                package = repository.get_package(spec["project_id"], candidate["revision"])
                assert record["strategy_revision"] == candidate["revision"]
                assert record["strategy_source_sha256"] == package["source_sha256"]
                assert record["validation_revision"] == spec["validation_revision"]
                returns = results.load_returns(trial["result_id"])
                assert not returns.empty
                assert returns.index.min() >= pd.Timestamp(trial["start_date"])
                assert returns.index.max() <= pd.Timestamp(trial["end_date"])
        finally:
            results.close()
        assert manager.start(experiment["id"])["trials"] == state["trials"]
        assert repository._conn.execute("SELECT COUNT(*) FROM backtest_jobs").fetchone()[0] == 3
        assert state["execution"]["out_of_sample_verified"] is False
        if pinned:
            _verify_whole_experiment_replay(repository, manager, state, store, bars)
    finally:
        manager.shutdown()
        jobs.shutdown()


def test_walk_forward_future_prices_cannot_change_earlier_trials(setup_experiment, tmp_path, monkeypatch):
    repository, spec = setup_experiment
    runtime = tmp_path / "runtime"
    store, bars = _experiment_market(runtime, repository.path, monkeypatch, end="2024-12-31")
    monkeypatch.setattr("alphalab.dataio.snapshots.RUNTIME_DIR", runtime)
    monkeypatch.setattr(strategy_service, "_engine", lambda _: pytest.fail("opened live engine"))
    snapshots = SnapshotStore(runtime)
    first = snapshots.capture()["id"]
    quarters = [
        {"start": "2024-01-01", "end": "2024-03-29"},
        {"start": "2024-04-01", "end": "2024-06-28"},
        {"start": "2024-07-01", "end": "2024-09-30"},
        {"start": "2024-10-01", "end": "2024-12-31"},
    ]
    # Change only the last held-out quarter, including its daily returns.
    future = bars.loc[bars["date"].ge(quarters[-1]["start"])].copy()
    growth = 1 + 0.003 * pd.Series(range(len(future)), index=future.index)
    for field in ("open", "high", "low", "close", "raw_open", "raw_high", "raw_low", "raw_close",
                  "amount", "limit_up", "limit_down"):
        future[field] *= growth
    store.write("rq.bars", future)
    second = snapshots.capture()["id"]
    assert first != second

    del spec["validation"], spec["test"]
    spec.update(
        candidates=[{"equal_weight": {"max_weight": weight}} for weight in (0.10, 0.50)],
        selection_metric="total_return", max_trials=8,
        walk_forward={"train_top_k": 1, "folds": [
            {"training": quarters[i], "validation": quarters[i + 1], "test": quarters[i + 2]}
            for i in range(2)
        ]},
    )
    jobs = BacktestJobManager(repository.path)
    manager = ExperimentManager(repository.path, jobs)
    try:
        states = []
        for identity in (first, second):
            experiment = repository.create_experiment({**spec, "data_manifest_id": identity})
            states.append(_run_to_completion(repository, manager, experiment["id"]))
    finally:
        manager.shutdown()
        jobs.shutdown()

    original, changed = states
    for state in states:
        assert state["execution"]["out_of_sample_verified"] is False
        assert len(state["trials"]) == 8
        assert all(t["status"] == "succeeded" for t in state["trials"])
    assert changed["execution"]["selection"] == original["execution"]["selection"]
    reports = [walk_forward_results(state, repository.path) for state in states]
    for report in reports:
        assert report["complete"] and report["compounded_return"] is not None
        assert all(fold["return_count"] > 1 for fold in report["folds"])
        assert [r["date"] for r in report["returns"]] == sorted({r["date"] for r in report["returns"]})
    assert reports[0]["compounded_return"] != reports[1]["compounded_return"]
    with closing(ResultStore(repository.path)) as results:
        for old, new in zip(original["trials"], changed["trials"], strict=True):
            assert (old["fold_index"], old["stage"], old["candidate_id"]) == (
                new["fold_index"], new["stage"], new["candidate_id"],
            )
            left = results.load_returns(old["result_id"])
            right = results.load_returns(new["result_id"])
            assert old["start_date"] <= str(left.index.min().date()) <= str(left.index.max().date()) <= old["end_date"]
            records = [results.get_backtest_record(t["result_id"]) for t in (old, new)]
            for identity, record in zip((first, second), records, strict=True):
                trace = json.loads(record["provenance_json"])["data_read_trace"]
                assert trace["data_manifest_id"] == identity
                bar_queries = [q for q in trace["queries"] if q["operation"] == "get_bars"]
                assert bar_queries and all(q["end"] <= old["end_date"] for q in bar_queries)
            if old["fold_index"] == 2 and old["stage"] == "test":
                assert not left.equals(right)
            else:
                pd.testing.assert_frame_equal(left, right, check_exact=True)
                pd.testing.assert_frame_equal(results.load_weights(old["result_id"]),
                                              results.load_weights(new["result_id"]), check_exact=True)
                for field in ("total_return", "execution_json", "validation_output_json"):
                    assert records[0][field] == records[1][field]


@pytest.mark.parametrize("state", ["none", "recorded", "active", "terminal", "failed"])
def test_project_deletion_lifecycle(setup_experiment, monkeypatch, state):
    from apps.api.routers import strategy
    from apps.api.services import strategy_service

    repository, spec = setup_experiment
    if state != "none":
        identity = repository.create_experiment(spec)["id"]
        if state == "failed":
            repository.start_experiment(identity)
            repository.fail_experiment(identity, "stopped before any result")
        if state in {"active", "terminal"}:
            repository.start_experiment(identity)
            job = repository.advance_experiment(identity)
            if state == "terminal":
                while job:
                    complete_trial(repository, job, 1.0)
                    job = repository.advance_experiment(identity)
    before = list(repository._conn.iterdump())
    monkeypatch.setattr(strategy_service, "repository", lambda: StrategyRepository(repository.path))
    app = FastAPI()
    app.include_router(strategy.router)
    with TestClient(app) as client:
        assert client.delete(f"/api/strategy/projects/{spec['project_id']}").status_code == 409
        assert list(repository._conn.iterdump()) == before
        response = client.delete(f"/api/strategy/projects/{spec['project_id']}?confirm_delete=true")
    if state in {"none", "recorded", "failed"}:
        assert response.status_code == 204, response.text
        assert repository.get_project(spec["project_id"]) is None
        for table in ("research_experiments", "experiment_candidates", "experiment_trials", "experiment_execution"):
            assert repository._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert repository._conn.execute("PRAGMA foreign_key_check").fetchall() == []
    else:
        assert response.status_code == 409, response.text
        assert ("active work" if state == "active" else "Report references cannot be verified") in response.json()["detail"]
        assert list(repository._conn.iterdump()) == before
        with pytest.raises(PermissionError):
            repository.delete_project(spec["project_id"])
        assert not repository._conn.in_transaction
        assert repository._conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("status", ["queued", "running", "failed", "interrupted"])
def test_project_deletion_checks_standalone_jobs(setup_experiment, status):
    repository, spec = setup_experiment
    repository._conn.execute(
        "INSERT INTO backtest_jobs(id, status, request_json) VALUES ('standalone', ?, ?)",
        (status, json.dumps({"project_id": spec["project_id"]})),
    )
    repository._conn.commit()
    if status in {"queued", "running"}:
        with pytest.raises(PermissionError, match=f"job standalone \\({status}\\)"):
            repository.delete_project(spec["project_id"])
    else:
        assert repository.delete_project(spec["project_id"])
    assert repository._conn.execute("SELECT status FROM backtest_jobs").fetchone()[0] == status


def test_project_deletion_rolls_back_cleanup(setup_experiment):
    repository, spec = setup_experiment
    repository.create_experiment(spec)
    repository._conn.execute(
        """CREATE TRIGGER fail_delete BEFORE DELETE ON strategy_projects
           BEGIN SELECT RAISE(ABORT, 'injected deletion failure'); END"""
    )
    before = list(repository._conn.iterdump())
    with pytest.raises(sqlite3.IntegrityError, match="injected deletion failure"):
        repository.delete_project(spec["project_id"])
    assert list(repository._conn.iterdump()) == before
    assert not repository._conn.in_transaction


def test_project_deletion_blocks_shared_source(setup_experiment):
    repository, spec = setup_experiment
    experiment = repository.create_experiment(spec)
    repository.clone_project("sdk-v1-default", "other-project")
    repository._conn.execute(
        "UPDATE research_experiments SET project_id = 'other-project' WHERE id = ?", (experiment["id"],)
    )
    repository._conn.commit()
    before = list(repository._conn.iterdump())
    with pytest.raises(PermissionError, match=experiment["id"]):
        repository.delete_project(spec["project_id"])
    assert list(repository._conn.iterdump()) == before


def test_project_deletion_checks_unreconciled_result(setup_experiment):
    repository, spec = setup_experiment
    identity = repository.create_experiment(spec)["id"]
    repository.start_experiment(identity)
    job = repository.advance_experiment(identity)
    complete_trial(repository, job, 1.0)
    repository.fail_experiment(identity, "stopped before reconciliation")
    with pytest.raises(PermissionError, match="Report references cannot be verified"):
        repository.delete_project(spec["project_id"])


@pytest.fixture
def setup_experiment(tmp_path):
    path = tmp_path / "experiments.db"
    repository = StrategyRepository(path)
    repository.clone_project("sdk-v1-default", "experiment-project")
    validation = ValidationRepository(path)
    validation.get_or_create("experiment-project")
    validation.close()
    spec = {
        "project_id": "experiment-project", "base_revision": 1, "validation_revision": 1,
        "candidates": [{"momentum_20d": {"window": 10}}, {"momentum_20d": {"window": 30}}],
        "validation": {"start": "2024-01-01", "end": "2024-12-31"},
        "test": {"start": "2025-01-01", "end": "2025-12-31"}, "max_trials": 3,
    }
    yield repository, spec
    repository.close()


def test_experiment_freezes_settings_sources_and_survives_reopen(setup_experiment):
    repository, spec = setup_experiment
    before = repository.get_project(spec["project_id"])
    result = repository.create_experiment(spec)
    assert repository.get_project(spec["project_id"]) == before
    assert len(result["candidates"]) == len(result["trials"]) == 2
    assert {trial["stage"] for trial in result["trials"]} == {"validation"}
    assert {trial["status"] for trial in result["trials"]} == {"planned"}
    assert result["protocol"]["data_snapshot_status"] == "missing"
    assert result["protocol"]["execution_status"] == "not_scheduled"
    assert repository._conn.execute("SELECT COUNT(*) FROM backtest_jobs").fetchone()[0] == 0
    changed, _ = update_parameter_default(
        before["draft_source"], entrypoint_id="momentum_20d", parameter="window", value=50
    )
    repository.update_draft(spec["project_id"], changed)
    repository._conn.execute(
        "UPDATE strategy_projects SET settings_json = '{}' WHERE id = ?", (spec["project_id"],)
    )
    repository._conn.commit()
    reopened = StrategyRepository(repository.path)
    try:
        assert reopened.get_experiment(result["id"]) == result
        assert reopened.list_experiments(spec["project_id"]) == [result]
        for candidate in result["candidates"]:
            package = reopened.get_package(spec["project_id"], candidate["revision"])
            assert package["parameters"]["momentum_20d"] == candidate["parameters"]["momentum_20d"]
            assert package["parent_revision"] == 1
    finally:
        reopened.close()


@pytest.mark.parametrize("failure", ["invalid_second_candidate", "trial_insert"])
def test_experiment_creation_rolls_back_all_records(setup_experiment, failure):
    repository, spec = setup_experiment
    before = repository.list_packages(spec["project_id"])
    if failure == "invalid_second_candidate":
        spec["candidates"][1]["momentum_20d"]["window"] = 1
    else:
        repository._conn.execute(
            """CREATE TRIGGER fail_trial BEFORE INSERT ON experiment_trials
               WHEN NEW.candidate_id = '2' BEGIN SELECT RAISE(ABORT, 'injected failure'); END"""
        )
    with pytest.raises(Exception, match="below its minimum|injected failure"):
        repository.create_experiment(spec)
    assert repository.list_packages(spec["project_id"]) == before
    for table in ("research_experiments", "experiment_candidates", "experiment_trials"):
        assert repository._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize("change", [
    {"test": {"start": "2024-12-31", "end": "2025-12-31"}},
    {"training": {"start": "2023-01-01", "end": "2024-01-01"}},
    {"validation": {"start": "2024-12-31", "end": "2024-01-01"}},
    {"max_trials": 2}, {"max_concurrency": 2}, {"selection_metric": "unknown"},
])
def test_experiment_rejects_invalid_protocol_before_writing(setup_experiment, change):
    repository, spec = setup_experiment
    with pytest.raises(ValueError):
        repository.create_experiment({**spec, **change})
    assert repository.list_experiments(spec["project_id"]) == []
    assert len(repository.list_packages(spec["project_id"])) == 1


def test_experiment_queries_preserve_failed_and_cancelled_trials(setup_experiment):
    repository, spec = setup_experiment
    result = repository.create_experiment(spec)
    for trial, status in zip(result["trials"], ("failed", "cancelled"), strict=True):
        repository._conn.execute(
            "UPDATE experiment_trials SET status = ?, error = ? WHERE id = ?",
            (status, "test fixture outcome", trial["id"]),
        )
    repository._conn.commit()
    recorded = repository.get_experiment(result["id"])
    assert [trial["status"] for trial in recorded["trials"]] == ["failed", "cancelled"]
    assert all(trial["error"] == "test fixture outcome" for trial in recorded["trials"])


def test_legacy_unverified_protocol_keeps_current_runtime_mode(setup_experiment):
    repository, spec = setup_experiment
    experiment = repository.create_experiment(spec)
    protocol = {**experiment["protocol"], "data_manifest_id": "future-snapshot", "data_snapshot_status": "unverified"}
    with repository._conn:
        repository._conn.execute("UPDATE research_experiments SET protocol_json=? WHERE id=?",
                                 (json.dumps(protocol), experiment["id"]))
    state = repository.start_experiment(experiment["id"])
    assert state["execution"]["data_mode"] == "current_runtime"
    assert state["protocol"] == protocol
    job_id = repository.advance_experiment(experiment["id"])
    with sqlite3.connect(repository.path) as database:
        request = database.execute("SELECT request_json FROM backtest_jobs WHERE id=?", (job_id,)).fetchone()[0]
    assert "data_manifest_id" not in json.loads(request)


def test_pinned_experiment_fails_trial_if_manifest_is_damaged(setup_experiment, tmp_path, monkeypatch):
    repository, spec = setup_experiment
    snapshots = SnapshotStore(tmp_path / "runtime")
    manifest = snapshots.capture()
    monkeypatch.setattr("alphalab.strategy.repository.SnapshotStore", lambda: snapshots)
    monkeypatch.setattr(strategy_service, "SnapshotStore", lambda: snapshots)
    monkeypatch.setattr(strategy_service, "repository", lambda: StrategyRepository(repository.path))
    monkeypatch.setattr(strategy_service, "_engine", lambda _: pytest.fail("opened live engine"))
    experiment = repository.create_experiment({**spec, "data_manifest_id": manifest["id"]})
    (snapshots.manifests / f"{manifest['id']}.json").write_bytes(b"{}")
    repository.start_experiment(experiment["id"])
    job_id = repository.advance_experiment(experiment["id"])
    jobs = BacktestJobManager(repository.path)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            job = jobs.wait(job_id, 1)
            if job["status"] == "failed":
                break
        assert job["error_code"] == "DATA_LOAD_FAILED", job
        assert "Corrupt snapshot manifest" in job["error_summary"]
        repository.advance_experiment(experiment["id"])
        trial = repository.get_experiment(experiment["id"])["trials"][0]
        assert trial["status"] == "failed" and trial["result_id"] is None
    finally:
        jobs.shutdown()


def test_experiments_reuse_identical_packages_without_sharing_trial_records(setup_experiment):
    repository, spec = setup_experiment
    first = repository.create_experiment(spec)
    second = repository.create_experiment(spec)
    assert first["id"] != second["id"]
    assert [item["revision"] for item in first["candidates"]] == [item["revision"] for item in second["candidates"]]
    assert {item["id"] for item in first["trials"]}.isdisjoint(item["id"] for item in second["trials"])
    assert len(repository.list_packages(spec["project_id"])) == 3


def test_experiment_api_requires_confirmation_and_exposes_records(setup_experiment, monkeypatch):
    repository, spec = setup_experiment
    monkeypatch.setattr(experiments, "StrategyRepository", lambda: StrategyRepository(repository.path))
    app = FastAPI()
    app.include_router(experiments.router)
    with TestClient(app) as client:
        assert client.post("/api/experiments", json=spec).status_code == 409
        assert repository.list_experiments(spec["project_id"]) == []
        payload = {**spec, "confirm_python_execution": True}
        assert client.post("/api/experiments", json={**payload, "data_manifest_id": "future-snapshot"}).status_code == 422
        assert client.post("/api/experiments", json={**payload, "data_manifest_id": "0" * 64}).status_code == 409
        assert repository.list_experiments(spec["project_id"]) == []
        payload["data_manifest_id"] = SnapshotStore().capture(["rq.bars"])["id"]
        response = client.post("/api/experiments", json=payload)
        assert response.status_code == 201, response.text
        result = response.json()
        assert result["protocol"]["data_snapshot_status"] == "pinned"
        assert client.get(f"/api/experiments/{result['id']}").json() == result
        assert client.get("/api/experiments", params={"project_id": spec["project_id"]}).json() == [result]
        assert client.get("/api/experiments/missing").status_code == 404
        assert client.post("/api/experiments", json={**payload, "validation_revision": 999}).status_code == 404
        invalid = deepcopy(payload)
        invalid["candidates"][1]["momentum_20d"]["window"] = 1
        assert client.post("/api/experiments", json=invalid).status_code == 422
        duplicate = {**payload, "candidates": [spec["candidates"][0]] * 2}
        assert client.post("/api/experiments", json=duplicate).status_code == 422


def complete_trial(repository, job_id, score, *, reliable=True):
    result = {
        "metrics": {"sharpe": score}, "execution_reliable": reliable,
        "research_invalid_reasons": [],
    }
    with repository._conn:
        repository._conn.execute("INSERT INTO backtests(id, config_yaml) VALUES (?, '')", (job_id,))
        repository._conn.execute(
            "UPDATE backtest_jobs SET status = 'succeeded', result_id = ?, result_json = ? WHERE id = ?",
            (job_id, json.dumps(result), job_id),
        )


def test_serial_progression_pins_selection_and_never_repeats_test(setup_experiment):
    repository, spec = setup_experiment
    experiment = repository.create_experiment(spec)
    identity = experiment["id"]
    repository.start_experiment(identity)
    first = repository.advance_experiment(identity)
    assert repository.advance_experiment(identity) == first
    assert len(repository.get_experiment(identity)["trials"]) == 2
    complete_trial(repository, first, 2.0)
    second = repository.advance_experiment(identity)
    complete_trial(repository, second, 1.0)
    test = repository.advance_experiment(identity)
    state = repository.get_experiment(identity)
    assert state["execution"]["selection"]["candidate_id"] == "1"
    assert len(state["trials"]) == 3
    request = json.loads(repository._conn.execute("SELECT request_json FROM backtest_jobs WHERE id = ?", (test,)).fetchone()[0])
    assert request["start_date"] == spec["test"]["start"]
    assert request["revision"] == experiment["candidates"][0]["revision"]
    assert request["settings"] == experiment["protocol"]["settings"]
    complete_trial(repository, test, -100.0)
    assert repository.advance_experiment(identity) is None
    assert repository.start_experiment(identity)["execution"]["status"] == "succeeded"
    repository.fail_experiment(identity, "late worker error")
    assert repository.get_experiment(identity)["execution"]["status"] == "succeeded"
    assert repository.advance_experiment(identity) is None
    assert repository._conn.execute("SELECT COUNT(*) FROM backtest_jobs").fetchone()[0] == 3
    assert repository.get_experiment(identity)["execution"]["selection"] == state["execution"]["selection"]
    assert repository.get_experiment(identity)["execution"]["out_of_sample_verified"] is False


@pytest.mark.parametrize("scores,reliable,direction,winner", [
    ([1.0, 1.0], True, "maximize", "1"),
    ([1.0, 2.0], True, "minimize", "1"),
    ([float("nan"), 2.0], True, "maximize", "2"),
    ([1.0, 2.0], False, "maximize", None),
])
def test_selection_handles_ties_nonfinite_and_invalid_evidence(setup_experiment, scores, reliable, direction, winner):
    repository, spec = setup_experiment
    spec["selection_direction"] = direction
    identity = repository.create_experiment(spec)["id"]
    repository.start_experiment(identity)
    for score in scores:
        complete_trial(repository, repository.advance_experiment(identity), score, reliable=reliable)
    job_id = repository.advance_experiment(identity)
    state = repository.get_experiment(identity)
    assert state["execution"]["selection"]["candidate_id"] == winner
    assert (job_id is None) == (winner is None)
    assert len(state["trials"]) == (2 if winner is None else 3)


def test_restart_and_concurrent_progression_reuse_durable_job(setup_experiment):
    repository, spec = setup_experiment
    identity = repository.create_experiment(spec)["id"]
    repository.start_experiment(identity)
    first = repository.advance_experiment(identity)

    def advance():
        other = StrategyRepository(repository.path)
        try:
            other.start_experiment(identity)
            return other.advance_experiment(identity)
        finally:
            other.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(lambda _: advance(), range(2))) == [first, first]
    assert repository._conn.execute("SELECT COUNT(*) FROM backtest_jobs").fetchone()[0] == 1
    complete_trial(repository, first, 1.0)
    assert advance() != first


def test_serial_manager_preserves_failed_trial_and_runs_only_winner_test(setup_experiment, monkeypatch):
    repository, spec = setup_experiment
    experiment = repository.create_experiment(spec)
    calls = []

    def runner(project_id, start_date, end_date, profile, revision, validation_revision=None,
               backtest_id=None, settings=None, strategy_id=None, strategy_name=None, batch_id=None):
        calls.append((start_date, revision, settings, validation_revision))
        if revision == experiment["candidates"][0]["revision"]:
            raise ValueError("candidate failed")
        with sqlite3.connect(repository.path) as connection:
            connection.execute("INSERT INTO backtests(id, config_yaml) VALUES (?, '')", (backtest_id,))
        return {
            "id": backtest_id, "metrics": {"sharpe": 1.0}, "execution_reliable": True,
            "research_assessment": {"passed": True, "reasons": []},
        }

    jobs = BacktestJobManager(repository.path, runner=runner)
    manager = ExperimentManager(repository.path, jobs)
    monkeypatch.setattr(experiments.experiment_service, "manager", lambda: manager)
    app = FastAPI()
    app.include_router(experiments.router)
    try:
        with TestClient(app) as client:
            assert client.post("/api/experiments/missing/run", json={"confirm_python_execution": True}).status_code == 404
            for _ in range(2):
                response = client.post(f"/api/experiments/{experiment['id']}/run", json={"confirm_python_execution": True})
                assert response.status_code == 202
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = repository.get_experiment(experiment["id"])
            if state["execution"]["status"] != "running":
                break
            time.sleep(0.02)
        assert state["execution"]["status"] == "succeeded", state
        assert [trial["status"] for trial in state["trials"]] == ["failed", "succeeded", "succeeded"]
        assert state["execution"]["selection"]["candidate_id"] == "2"
        assert [call[0] for call in calls] == [spec["validation"]["start"], spec["validation"]["start"], spec["test"]["start"]]
        assert all(call[2] == experiment["protocol"]["settings"] and call[3] == 1 for call in calls)
    finally:
        manager.shutdown()
        jobs.shutdown()


def test_budget_blocks_new_jobs_and_preserves_completed_trials(setup_experiment):
    repository, spec = setup_experiment
    identity = repository.create_experiment(spec)["id"]
    protocol = repository.get_experiment(identity)["protocol"]
    protocol["max_trials"] = 1
    with repository._conn:
        repository._conn.execute(
            "UPDATE research_experiments SET protocol_json = ? WHERE id = ?", (json.dumps(protocol), identity)
        )
    repository.start_experiment(identity)
    complete_trial(repository, repository.advance_experiment(identity), 1.0)
    assert repository.advance_experiment(identity) is None
    state = repository.get_experiment(identity)
    assert state["execution"]["error"] == "trial budget exhausted"
    assert [trial["status"] for trial in state["trials"]] == ["succeeded", "planned"]
    assert repository._conn.execute("SELECT COUNT(*) FROM backtest_jobs").fetchone()[0] == 1


def test_start_requires_confirmation_and_rejects_unimplemented_training(setup_experiment, monkeypatch):
    repository, spec = setup_experiment
    spec["training"] = {"start": "2023-01-01", "end": "2023-12-31"}
    identity = repository.create_experiment(spec)["id"]
    with pytest.raises(ValueError, match="training"):
        repository.start_experiment(identity)
    assert repository.get_experiment(identity)["execution"] is None
    app = FastAPI()
    app.include_router(experiments.router)
    with TestClient(app) as client:
        assert client.post(f"/api/experiments/{identity}/run", json={}).status_code == 409

@pytest.mark.parametrize("saved", [True, False])
def test_stopped_trial_crash_recovery_never_reexecutes(setup_experiment, saved):
    repository, spec = setup_experiment
    identity = repository.create_experiment(spec)["id"]
    repository.start_experiment(identity)
    job = repository.advance_experiment(identity)
    worker = """
import os, sys
from pathlib import Path
import pandas as pd
from alphalab import ResultStore, StrategyRepository
from alphalab.dataio.runtime import RuntimeStore
path, experiment, job, save = sys.argv[1:]
locks = RuntimeStore(Path(path).parent / ".backtest-job-runtime")
with locks.dataset_lock(f"backtest-job.{job}"):
    store = ResultStore(path)
    assert store.claim_backtest_job(job)
    assert StrategyRepository(path).cancel_experiment(experiment)["execution"]["status"] == "cancelling"
    if save == "True":
        store.save_backtest(pd.Series([0.1], index=pd.to_datetime(["2024-01-03"])), {"sharpe": 1.0}, backtest_id=job)
    os._exit(17)
"""
    crashed = subprocess.run([sys.executable, "-c", worker, str(repository.path), identity, job, str(saved)], timeout=30)
    assert crashed.returncode == 17
    calls = []
    manager = BacktestJobManager(repository.path, runner=lambda *args: calls.append(args))
    manager.shutdown()
    assert not calls
    state = repository.get_experiment(identity)
    assert state["execution"]["status"] == "cancelled"
    assert state["execution"]["error"] == "Cancellation requested"
    store = ResultStore(repository.path)
    try:
        job_row = store.get_backtest_job(job)
        if saved:
            assert state["trials"][0]["result_id"] == job
            assert job_row["result"]["metrics"]["sharpe"] == 1.0
            assert store.get_backtest_record(job)["sharpe"] == 1.0
        else:
            assert state["trials"][0]["status"] == "interrupted"
            assert job_row["error_code"] == "EXPERIMENT_WORKER_INTERRUPTED"
    finally:
        store.close()


def test_expired_queued_trial_recovers_without_experiment_driver(setup_experiment):
    repository, spec = setup_experiment
    identity = repository.create_experiment({**spec, "max_runtime_seconds": 60})["id"]
    repository.start_experiment(identity)
    job = repository.advance_experiment(identity)
    with repository._conn:
        repository._conn.execute("UPDATE experiment_execution SET started_at = datetime('now', '-61 seconds')")
    calls = []
    manager = BacktestJobManager(repository.path, runner=lambda *args: calls.append(args))
    manager.shutdown()
    assert not calls
    assert repository.get_experiment(identity)["execution"]["status"] == "cancelled"
    store = ResultStore(repository.path)
    try:
        assert store.get_backtest_job(job)["error_code"] == "EXPERIMENT_TIME_BUDGET_EXHAUSTED"
    finally:
        store.close()


@pytest.mark.parametrize("failure", ["job_read", "reconciliation_busy"])
def test_draining_driver_retries_transient_errors(setup_experiment, monkeypatch, failure):
    repository, spec = setup_experiment
    identity = repository.create_experiment(spec)["id"]
    repository.start_experiment(identity)
    job = repository.advance_experiment(identity)
    store = ResultStore(repository.path)
    try:
        assert store.claim_backtest_job(job)
    finally:
        store.close()
    repository.cancel_experiment(identity)
    if failure == "reconciliation_busy":
        advance = StrategyRepository.advance_experiment
        busy = [True]

        def advance_after_contention(self, experiment_id):
            if busy:
                busy.pop()
                raise sqlite3.OperationalError("database is locked")
            return advance(self, experiment_id)

        monkeypatch.setattr(StrategyRepository, "advance_experiment", advance_after_contention)

    class FlakyJobs:
        calls = 0

        def get(self, job_id):
            self.calls += 1
            if failure == "job_read" and self.calls == 1:
                raise RuntimeError("transient job read failure")
            worker_repo = StrategyRepository(repository.path)
            try:
                complete_trial(worker_repo, job_id, 1.0)
            finally:
                worker_repo.close()

    jobs = FlakyJobs()
    manager = ExperimentManager(repository.path, jobs)
    try:
        manager.start(identity)
        deadline = time.monotonic() + 3
        while repository.get_experiment(identity)["execution"]["status"] == "cancelling" and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        manager.shutdown()
    state = repository.get_experiment(identity)
    assert state["execution"]["status"] == "cancelled"
    assert state["execution"]["error"] == "Cancellation requested"
    assert state["trials"][0]["result_id"] == job

import hashlib
import json
import sqlite3

import pandas as pd
import pytest

from alphalab import SnapshotStore, StrategyRepository, create_runtime_engine, run_strategy_backtest
from alphalab.dataio import DataLoadError
from alphalab.dataio import snapshots as snapshot_module
from alphalab.dataio.runtime import RuntimeStore


def test_report_references_are_durable_and_never_imply_complete_coverage(tmp_path):
    snapshots = SnapshotStore(tmp_path)
    identity = snapshots.capture(["rq.bars"])["id"]
    snapshots.register_report(identity, report_id="report-a", title="First report")
    snapshots.register_report(identity, report_id="report-b", title="Second report")
    snapshots.register_report(identity, report_id="report-a", title="Revised title")
    check = SnapshotStore(tmp_path).deletion_check(identity)
    assert check["reports"] == [{"report_id": "report-a", "title": "Revised title"},
                                {"report_id": "report-b", "title": "Second report"}]
    assert check["can_delete"] is False
    assert check["reasons"] == ["REPORT_REFERENCES_EXIST", "REFERENCE_COVERAGE_UNVERIFIED"]


def test_report_index_includes_indirect_and_unconfirmed_evidence(tmp_path):
    store = SnapshotStore(tmp_path)
    identity = store.capture(["rq.bars"])["id"]
    store.register_report(identity, report_id="a", title="Momentum")
    database = tmp_path / "app" / "alphalab.db"
    database.parent.mkdir(exist_ok=True)
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE report_reference_reservations(report_id, status, reference_json)")
        rows = [
            ("a", "confirmed", {"kind": "data_manifest", "id": identity}),
            ("a", "confirmed", {"kind": "backtest", "details": {"data_manifest": {"id": identity}}}),
            ("b", "reserved", {"kind": "backtest", "details": {"data_manifest": {"id": identity}}}),
            ("other", "confirmed", {"kind": "data_manifest", "id": "0" * 64}),
        ]
        connection.executemany("INSERT INTO report_reference_reservations VALUES (?, ?, ?)",
                               [(rid, status, json.dumps(ref)) for rid, status, ref in rows])
    check = store.deletion_check(identity)
    assert check["publication_index"] == "available" and not check["can_delete"]
    assert check["reports"] == [
        {"report_id": "a", "title": "Momentum", "reservation_statuses": ["confirmed"]},
        {"report_id": "b", "title": None, "reservation_statuses": ["reserved"]},
    ]
    with sqlite3.connect(database) as connection:
        connection.execute("INSERT INTO report_reference_reservations VALUES ('bad', 'reserved', 'invalid')")
    check = store.deletion_check(identity)
    assert check["publication_index"] == "unreadable" and not check["can_delete"]
    assert {report["report_id"] for report in check["reports"]} == {"a", "b"}


def test_preview_before_report_index_exists_is_read_only(tmp_path):
    store = SnapshotStore(tmp_path)
    identity = store.capture(["rq.bars"])["id"]
    check = store.deletion_check(identity)
    assert check["publication_index"] == "not_initialized" and not check["can_delete"]
    assert not (tmp_path / "app" / "alphalab.db").exists()
    assert not (store.root / "references.sqlite3").exists()


def test_report_reference_api_blocks_deletion_and_returns_reports(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.api.routers import data

    snapshots = SnapshotStore(tmp_path)
    identity = snapshots.capture(["rq.bars"])["id"]
    monkeypatch.setattr(data, "SnapshotStore", lambda: snapshots)
    app = FastAPI()
    app.include_router(data.router)
    with TestClient(app) as client:
        path = f"/api/data/snapshots/{identity}"
        assert client.get(path + "/deletion-check").json()["reasons"] == ["REFERENCE_COVERAGE_UNVERIFIED"]
        response = client.post(path + "/report-references", json={"report_id": "r1", "title": "Research"})
        assert response.status_code == 200
        response = client.delete(path)
        assert response.status_code == 409
        assert response.json()["detail"]["reports"] == [{"report_id": "r1", "title": "Research"}]
        assert client.get("/api/data/snapshots/invalid/deletion-check").status_code == 422
        assert client.get(f"/api/data/snapshots/{'0' * 64}/deletion-check").status_code == 409
    assert snapshots.manifest(identity)["id"] == identity


@pytest.fixture
def snapshot_data(tmp_path):
    runtime = RuntimeStore(tmp_path)
    dates = pd.bdate_range("2023-11-01", "2024-03-29")
    bars = pd.DataFrame({"date": dates, "symbol": "000001.SZ"})
    for field in ("open", "high", "low", "close", "raw_open", "raw_high", "raw_low", "raw_close"):
        bars[field] = [10 + i * .02 + (i % 7) * .01 for i in range(len(dates))]
    bars["volume"] = 100_000_000.
    bars["amount"] = bars.close * bars.volume
    bars["limit_up"] = bars.close * 1.1
    bars["limit_down"] = bars.close * .9
    runtime.write("rq.bars", bars)
    runtime.write("rq.paused", bars[["date", "symbol"]].assign(paused=False))
    runtime.write("rq.is_st", bars[["date", "symbol"]].assign(is_st=False))
    runtime.write("rq.instruments", pd.DataFrame([{
        "symbol": "000001.SZ", "asset_type": "CS", "listed_date": "2000-01-01",
        "de_listed_date": "2999-12-31", "exchange": "XSHE", "board_type": "MainBoard",
        "round_lot": 100, "snapshot_date": "2023-11-01",
    }]))
    return runtime, SnapshotStore(tmp_path), bars


def test_snapshot_reuses_objects_and_replays_engine_after_update(snapshot_data, tmp_path):
    runtime, snapshots, bars = snapshot_data
    first = snapshots.capture()
    count = len(list(snapshots.objects.iterdir()))
    snapshots.capture()
    assert len(list(snapshots.objects.iterdir())) == count
    repository = StrategyRepository(tmp_path / "research.db")
    try:
        with snapshots.open(first["id"]) as engine:
            before = run_strategy_backtest(repository, "sdk-v1-default", "2024-01-01", "2024-03-29", engine, execution_data_policy="strict")
        runtime.write("rq.bars", bars.assign(close=bars.close * 2, raw_close=bars.raw_close * 2))
        with SnapshotStore(runtime.root).open(first["id"]) as engine:
            after = run_strategy_backtest(repository, "sdk-v1-default", "2024-01-01", "2024-03-29", engine, execution_data_policy="strict")
        pd.testing.assert_series_equal(before.returns, after.returns)
        pd.testing.assert_frame_equal(before.weights, after.weights)
        assert before.executions == after.executions
        assert not before.returns.empty
        assert snapshots.capture()["files"] != first["files"]
    finally:
        repository.close()


@pytest.mark.parametrize("damage", ["missing", "corrupt", "manifest"])
def test_snapshot_damage_never_falls_back(snapshot_data, damage):
    _, snapshots, _ = snapshot_data
    manifest = snapshots.capture()
    path = snapshots.objects / manifest["files"][0]["sha256"]
    if damage == "missing":
        path.unlink()
    elif damage == "corrupt":
        path.write_bytes(b"corrupt")
    else:
        (snapshots.manifests / f"{manifest['id']}.json").write_text("{}")
    with pytest.raises(DataLoadError):
        with snapshots.open(manifest["id"]):
            pytest.fail("damaged snapshot opened")
    assert not list(snapshots.root.glob("snapshot-*"))


def test_snapshot_rejects_manifest_path_escape(snapshot_data):
    _, snapshots, _ = snapshot_data
    manifest = snapshots.capture()
    del manifest["id"]
    manifest["files"][0]["path"] = "../../outside.parquet"
    payload = json.dumps(manifest).encode()
    identity = hashlib.sha256(payload).hexdigest()
    (snapshots.manifests / f"{identity}.json").write_bytes(payload)
    with pytest.raises(DataLoadError):
        with snapshots.open(identity):
            pytest.fail("unsafe path accepted")


def test_snapshot_instrument_asof_requires_an_eligible_observation(snapshot_data):
    runtime, snapshots, _ = snapshot_data
    first = runtime.read("rq.instruments")
    runtime.write("rq.instruments", first.assign(snapshot_date="2024-02-01", board_type="Changed"))
    manifest = snapshots.capture(["rq.instruments"])

    with snapshots.open(manifest["id"]) as engine:
        assert engine.get_instruments("2023-10-31").empty
        for date in ("2023-11-01", "2024-01-31"):
            assert engine.get_instruments(date)["board_type"].tolist() == ["MainBoard"]
        assert engine.get_instruments("2024-02-01")["board_type"].tolist() == ["Changed"]
        assert engine.get_instruments()["board_type"].tolist() == ["Changed"]
        assert len(engine.get_instrument_master()) == 2

    # Live data retains its historical listing-interval fallback.
    live = create_runtime_engine(runtime.root)
    assert live.get_instruments("2023-10-31")["board_type"].tolist() == ["MainBoard"]


@pytest.mark.parametrize("undated", [False, True])
def test_snapshot_instrument_asof_without_dated_rows(tmp_path, undated):
    if undated:
        store = RuntimeStore(tmp_path)
        path = store.catalog.path("rq.instruments") / "legacy.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"symbol": ["000001.SZ"], "listed_date": ["2000-01-01"]}).to_parquet(path)
    snapshots = SnapshotStore(tmp_path)
    manifest = snapshots.capture(["rq.instruments"])
    assert bool(manifest["files"]) is undated
    with snapshots.open(manifest["id"]) as engine:
        assert engine.get_instruments("2024-01-01").empty
        assert len(engine.get_instrument_master()) == int(undated)


def test_snapshot_strategy_observes_instrument_changes_only_on_the_observation_date(snapshot_data, tmp_path):
    from contextlib import closing

    from alphalab.strategy.builtins import DEFAULT_STRATEGY_SOURCE

    runtime, snapshots, _ = snapshot_data
    first = runtime.read("rq.instruments")
    runtime.write("rq.instruments", first.assign(snapshot_date="2024-02-01", board_type="Changed"))
    # Another asset class is acquired independently of the stock master.
    runtime.write("rq.instruments", first.assign(snapshot_date="2024-01-18", asset_type="ETF", symbol="510300.SH"))
    source = DEFAULT_STRATEGY_SOURCE.replace(
        'instruments["asset_type"].astype(str).str.upper().eq("CS")', 'instruments["board_type"].eq("MainBoard")'
    ).replace('"instruments": ["asset_type"]', '"instruments": ["asset_type", "board_type"]')
    with snapshots.open(snapshots.capture()["id"]) as engine, closing(StrategyRepository(tmp_path / "pit.db")) as repo:
        assert set(engine.get_instruments("2024-01-31").symbol) == {"510300.SH", "000001.SZ"}
        repo.create_project("pit", name="PIT", source=source)
        result = run_strategy_backtest(repo, "pit", "2024-01-01", "2024-03-29", engine)
    counts = {row["signal_date"]: row["universe_count"] for row in result.diagnostics["signal_evidence"]["rows"]}
    assert counts["2024-01-31"] == 1
    assert counts["2024-02-29"] == 0


def test_snapshot_benchmark_excludes_future_observations_and_settlement_uses_known_dates(snapshot_data):
    from alphalab.analytics.robustness import equal_weight_benchmark
    from alphalab.strategy.engine import _settle_delisted_positions

    runtime, snapshots, bars = snapshot_data
    first = runtime.read("rq.instruments")
    future = first.assign(symbol="000002.SZ", snapshot_date="2024-02-01")
    runtime.write("rq.instruments", pd.concat([first.assign(snapshot_date="2024-02-01"), future]))
    runtime.write("rq.bars", bars.assign(symbol="000002.SZ", open=100., close=100.))
    with snapshots.open(snapshots.capture()["id"]) as engine:
        def benchmark(symbols):
            return equal_weight_benchmark(engine, symbols, "2024-01-01", "2024-03-29", frequency="daily")
        original = benchmark(["000001.SZ"])
        combined = benchmark(["000001.SZ", "000002.SZ"])
        pd.testing.assert_series_equal(combined.loc[:"2024-02-01"], original.loc[:"2024-02-01"])
        assert combined.loc["2024-02-02"] == pytest.approx(original.loc["2024-02-02"] / 2)

    master = pd.DataFrame({
        "symbol": ["A", "A"], "snapshot_date": pd.to_datetime(["2023-12-01", "2024-02-01"]),
        "de_listed_date": pd.to_datetime([None, "2024-01-15"]),
    })
    book = {"A": 100.}
    assert _settle_delisted_positions(book, {}, {}, master, pd.Timestamp("2024-01-31")) == []
    assert _settle_delisted_positions(book, {}, {}, master, pd.Timestamp("2024-02-01"))[0]["symbol"] == "A"


def test_capture_command_returns_a_replayable_id(snapshot_data, monkeypatch, capsys):
    from alphalab import cli

    runtime, snapshots, _ = snapshot_data
    monkeypatch.setattr(snapshot_module, "RUNTIME_DIR", runtime.root)
    assert cli.main(["data", "capture-snapshot", "--datasets", "rq.bars,rq.instruments"]) == 0
    result = json.loads(capsys.readouterr().out)
    manifest = snapshots.manifest(result["data_manifest_id"])
    assert manifest["datasets"] == ["rq.bars", "rq.instruments"]
    assert result["partition_count"] == len(manifest["files"]) > 0
    assert cli.main(["data", "capture-snapshot", "--datasets", "unknown"]) == 1


def test_snapshot_read_view_is_isolated(snapshot_data):
    _, snapshots, bars = snapshot_data
    manifest = snapshots.capture(["rq.bars"])
    with snapshots.open(manifest["id"]) as engine:
        read = engine.get_bars(["000001.SZ"], "2024-01-01", "2024-01-02", use_cache=False)
        assert read.close.tolist() == bars.loc[bars.date.between("2024-01-01", "2024-01-02"), "close"].tolist()
    assert not list(snapshots.root.glob("snapshot-*"))


def test_capture_holds_writer_lock_and_publishes_no_partial_manifest(snapshot_data, monkeypatch):
    runtime, snapshots, bars = snapshot_data
    original = snapshot_module._digest
    checked = []

    def digest(path):
        if path in runtime.catalog.files("rq.bars"):
            with pytest.raises(DataLoadError):
                runtime.write("rq.bars", bars)
            checked.append(True)
            raise OSError("injected copy failure")
        return original(path)

    monkeypatch.setattr(snapshot_module, "_digest", digest)
    with pytest.raises(OSError, match="injected"):
        snapshots.capture(["rq.bars"])
    assert checked
    assert list(snapshots.manifests.iterdir()) == []
    runtime.write("rq.bars", bars)


def test_cleanup_preserves_all_manifests_and_shared_objects(snapshot_data):
    _, snapshots, _ = snapshot_data
    first = snapshots.capture()
    second = snapshots.capture()
    orphan = snapshots.objects / ("0" * 64)
    orphan.write_bytes(b"abandoned capture")
    assert snapshots.collect_orphans() == {"objects": [orphan.name], "deleted": False}
    assert orphan.exists()
    assert snapshots.collect_orphans(confirm=True)["deleted"]
    assert not orphan.exists()
    for identity in (first["id"], second["id"]):
        with snapshots.open(identity):
            pass


@pytest.mark.parametrize("reference", ["report", "job", "malformed job"])
def test_cleanup_preserves_objects_when_reference_index_is_incomplete(snapshot_data, reference):
    runtime, snapshots, _ = snapshot_data
    manifest = snapshots.capture(["rq.bars"])
    identity = manifest["id"]
    if reference == "report":
        snapshots.register_report(identity, report_id="report-a", title="Evidence")
    else:
        with sqlite3.connect(runtime.root / "app" / "alphalab.db") as db:
            db.execute("CREATE TABLE backtest_jobs(request_json)")
            payload = json.dumps({"data_manifest_id": identity}) if reference == "job" else "{"
            db.execute("INSERT INTO backtest_jobs VALUES (?)", (payload,))
    (snapshots.manifests / f"{identity}.json").unlink()
    for confirm in (False, True):
        with pytest.raises(DataLoadError, match="cleanup aborted"):
            snapshots.collect_orphans(confirm=confirm)
    assert all((snapshots.objects / entry["sha256"]).is_file() for entry in manifest["files"])


def test_cleanup_aborts_before_deletion_if_manifest_is_corrupt(snapshot_data):
    _, snapshots, _ = snapshot_data
    manifest = snapshots.capture()
    orphan = snapshots.objects / ("0" * 64)
    orphan.write_bytes(b"abandoned capture")
    (snapshots.manifests / f"{manifest['id']}.json").write_text("{}")
    with pytest.raises(DataLoadError):
        snapshots.collect_orphans(confirm=True)
    assert orphan.exists()


def test_backtest_service_persists_snapshot_and_replays_validation(snapshot_data, tmp_path, monkeypatch):
    from alphalab.store import ResultStore
    from apps.api.services import strategy_service

    runtime, snapshots, bars = snapshot_data
    manifest = snapshots.capture()
    database = tmp_path / "research.db"
    monkeypatch.setattr(strategy_service, "repository", lambda: StrategyRepository(database))
    monkeypatch.setattr(strategy_service, "ResultStore", lambda: ResultStore(database))
    monkeypatch.setattr(strategy_service, "SnapshotStore", lambda: snapshots)

    def forbid_live_engine(_profile):
        pytest.fail("snapshot execution opened live data")

    monkeypatch.setattr(strategy_service, "_engine", forbid_live_engine)
    recipe = {"source": "# frozen recipe", "source_sha256": "recipe-hash"}
    arguments = dict(project_id="sdk-v1-default", start_date="2024-01-01",
                     end_date="2024-03-29", profile="runtime", revision=1,
                     data_manifest_id=manifest["id"], recipe_version=recipe)
    before = strategy_service.run_project_backtest(**arguments)
    runtime.write("rq.bars", bars.assign(close=bars.close * 2, raw_close=bars.raw_close * 2))
    after = strategy_service.run_project_backtest(**arguments)
    assert before["returns"] == after["returns"]
    assert before["validation_output"] == after["validation_output"]
    store = ResultStore(database)
    try:
        provenance = json.loads(store.get_backtest_record(after["id"])["provenance_json"])
        assert provenance["data_manifest_id"] == manifest["id"]
        assert provenance["data"]["manifest"] == manifest
        assert provenance["recipe_version"] == recipe
        assert provenance["code"] and provenance["environment"]
    finally:
        store.close()


def test_backtest_rejects_incomplete_snapshot_without_opening_live_data(snapshot_data, tmp_path, monkeypatch):
    from apps.api.services import strategy_service

    _, snapshots, _ = snapshot_data
    manifest = snapshots.capture(["rq.bars"])
    monkeypatch.setattr(strategy_service, "repository", lambda: StrategyRepository(tmp_path / "research.db"))
    monkeypatch.setattr(strategy_service, "SnapshotStore", lambda: snapshots)
    with pytest.raises(ValueError, match="does not cover"):
        strategy_service.run_project_backtest(
            "sdk-v1-default", "2024-01-01", "2024-03-29", "runtime",
            data_manifest_id=manifest["id"],
        )


@pytest.fixture
def saved_snapshot_backtest(snapshot_data, monkeypatch, replay_client, request):
    from contextlib import closing

    from alphalab.dataio.runtime import OperationsStore
    from apps.api.services import backtest_job_service, strategy_service

    runtime, snapshots, _ = snapshot_data
    database = runtime.root / "app" / "alphalab.db"
    for module in ("alphalab.store", "alphalab.strategy.repository", "alphalab.validation.repository"):
        monkeypatch.setattr(module + "._DEFAULT_DB", database)
    monkeypatch.setattr(snapshot_module, "RUNTIME_DIR", runtime.root)
    monkeypatch.setattr(strategy_service, "_engine", lambda _: pytest.fail("replay opened live data"))
    project_id = "historical-replay"
    strategy_id = getattr(request, "param", "main")
    with closing(StrategyRepository(database)) as repository:
        project = repository.clone_project("sdk-v1-default", project_id)
        if strategy_id != "main":
            project = repository.create_strategy(project_id, strategy_id, name="Second strategy")
    operations = OperationsStore(runtime.root)
    recipe = operations.save_recipe_draft(project_id, "# original recipe")
    manifest_id = snapshots.capture()["id"]
    monkeypatch.setattr(strategy_service, "operations_store", lambda: operations)
    jobs = backtest_job_service.BacktestJobManager(database)
    with monkeypatch.context() as patch:
        patch.setattr(backtest_job_service, "manager", lambda: jobs)
        try:
            submitted = replay_client.post("/api/backtests/batches", json={
                "project_id": project_id, "strategy_ids": [strategy_id], "data_manifest_id": manifest_id,
                "start_date": "2024-01-01", "end_date": "2024-03-29", "confirm_python_execution": True,
            })
        finally:
            jobs.shutdown()
        assert submitted.status_code == 202, submitted.text
        job_id = submitted.json()["jobs"][0]["id"]
        job = replay_client.get(f"/api/backtests/jobs/{job_id}").json()
        assert job["status"] == "succeeded", job
        source_id = job["result_id"]
    return database, project, source_id, recipe


@pytest.fixture
def replay_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.api.routers import backtests

    app = FastAPI()
    app.include_router(backtests.router)
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("saved_snapshot_backtest", ["main", "alternate"], indirect=True)
def test_replay_api_uses_frozen_inputs_and_preserves_original(
    saved_snapshot_backtest, snapshot_data, replay_client, monkeypatch,
):
    from contextlib import closing

    from alphalab.dataio.runtime import OperationsStore
    from alphalab.store import ResultStore
    from alphalab.validation.repository import ValidationRepository
    from apps.api.services import backtest_job_service

    database, project, source_id, recipe = saved_snapshot_backtest
    project_id = project["id"]
    runtime, _, bars = snapshot_data
    with closing(ResultStore(database)) as store:
        original = store.get_backtest_record(source_id)
        returns, weights = store.load_returns(source_id), store.load_weights(source_id)
    assert not returns.empty and not weights.empty and json.loads(original["execution_json"])

    with closing(StrategyRepository(database)) as repository:
        repository.select_strategy(original["project_strategy_id"])
        edited = repository.update_draft(project_id, project["draft_source"] + "\n# Edited after original run\n")
        assert edited["current_revision"] > original["strategy_revision"]
        repository.update_metadata(project_id, name="Edited", description="", profile="runtime",
                                   settings={**project["settings"], "portfolio_value": 1000})
    with closing(ValidationRepository(database)) as validations:
        edited = validations.update_source(project_id, original["validation_source"].replace(
            "periods_per_year: int = 252", "periods_per_year: int = 52",
        ))
        assert edited["current_revision"] > original["validation_revision"]
    OperationsStore(runtime.root).save_recipe_draft(project_id, "# edited recipe")
    runtime.write("rq.bars", bars.assign(close=bars.close * 2, raw_close=bars.raw_close * 2))

    original_provenance = json.loads(original["provenance_json"])
    changed_environment = {**original_provenance["environment"], "platform": "other-test-platform"}
    monkeypatch.setattr("alphalab.provenance._environment_state", lambda: changed_environment)
    jobs = backtest_job_service.BacktestJobManager(database)
    monkeypatch.setattr(backtest_job_service, "manager", lambda: jobs)
    path = f"/api/backtests/{source_id}/replay"
    try:
        assert replay_client.post(path, json={"confirm_python_execution": False}).status_code == 409
        assert replay_client.post(path, json={"confirm_python_execution": True, "revision": 1}).status_code == 422
        response = replay_client.post(path, json={"confirm_python_execution": True})
        assert response.status_code == 202, response.text
        replay_id = response.json()["id"]
    finally:
        jobs.shutdown()

    with closing(ResultStore(database)) as store:
        job = store.get_backtest_job(replay_id)
        assert job["status"] == "succeeded", job
        assert replay_id == job["result_id"] != source_id
        replay = store.get_backtest_record(replay_id)
        assert original["batch_id"] and replay["batch_id"] is None
        for key in ("strategy_id", "project_strategy_id", "strategy_revision", "strategy_source_sha256",
                    "validation_revision", "validation_source_sha256",
                    "settings_json", "execution_json", "validation_output_json", "start_date", "end_date"):
            assert replay[key] == original[key], key
        provenance = json.loads(replay["provenance_json"])
        trace = provenance["data_read_trace"]
        assert trace == original_provenance["data_read_trace"]
        assert trace["data_manifest_id"] == provenance["data_manifest_id"]
        assert {"rq.bars", "rq.instruments"} <= {part["dataset"] for part in trace["partitions"]}
        assert any(query["operation"] == "get_bars" for query in trace["queries"])
        assert provenance["replay_of"] == source_id
        assert provenance["data_manifest_id"] == original_provenance["data_manifest_id"]
        assert provenance["replay_runtime"] == {"same_code": True, "same_environment": False}
        assert provenance["recipe_version"] == recipe
        pd.testing.assert_frame_equal(returns, store.load_returns(replay_id), check_exact=True)
        pd.testing.assert_frame_equal(weights, store.load_weights(replay_id), check_exact=True)
        assert store.get_backtest_record(source_id) == original
        pd.testing.assert_frame_equal(returns, store.load_returns(source_id), check_exact=True)
        pd.testing.assert_frame_equal(weights, store.load_weights(source_id), check_exact=True)


def test_replay_rejects_damaged_inputs_at_submission_and_execution(
    saved_snapshot_backtest, snapshot_data, replay_client, monkeypatch,
):
    from contextlib import closing
    from unittest.mock import Mock

    from alphalab.store import ResultStore
    from apps.api.services import backtest_job_service, strategy_service

    database, project, source_id, _ = saved_snapshot_backtest
    _, snapshots, _ = snapshot_data
    path = f"/api/backtests/{source_id}/replay"
    confirm = {"confirm_python_execution": True}
    jobs = backtest_job_service.BacktestJobManager(database)
    monkeypatch.setattr(backtest_job_service, "manager", lambda: jobs)
    with closing(ResultStore(database)) as store:
        original = store.get_backtest_record(source_id)
    try:
        with monkeypatch.context() as paused:
            paused.setattr(jobs, "_schedule", lambda *_: None)
            response = replay_client.post(path, json=confirm)
            assert response.status_code == 202, response.text
            job_id = response.json()["id"]
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE validation_source_packages SET source=source || ? WHERE project_id=? AND revision=?",
                       ("\n# damaged", project["id"], original["validation_revision"]))
        assert replay_client.post(path, json=confirm).status_code == 409
        engine_run = Mock(side_effect=AssertionError("damaged source reached the engine"))
        monkeypatch.setattr(strategy_service, "run_strategy_backtest", engine_run)
        jobs.get(job_id)
    finally:
        jobs.shutdown()

    with closing(ResultStore(database)) as store:
        failed = store.get_backtest_job(job_id)
        assert failed["status"] == "failed" and "validation" in failed["error_summary"].lower(), failed
        engine_run.assert_not_called()
        assert store.get_backtest_record(job_id) is None
        assert store.get_backtest_record(source_id) == original

        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE validation_source_packages SET source=? WHERE project_id=? AND revision=?",
                       (original["validation_source"], project["id"], original["validation_revision"]))
            db.execute("UPDATE backtests SET validation_source_sha256=? WHERE id=?", ("0" * 64, source_id))
        assert replay_client.post(path, json=confirm).status_code == 409
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE backtests SET validation_source_sha256=? WHERE id=?",
                       (original["validation_source_sha256"], source_id))
        manifest_id = json.loads(original["provenance_json"])["data_manifest_id"]
        manifest_path = snapshots.manifests / f"{manifest_id}.json"
        manifest_path.write_text("{}")
        assert replay_client.post(path, json=confirm).status_code == 409
        manifest_path.unlink()
        assert replay_client.post(path, json=confirm).status_code == 409
        assert {job["id"] for job in store.list_backtest_jobs()} == {source_id, job_id}


def test_replay_api_refuses_missing_and_legacy_backtests(tmp_path, monkeypatch, replay_client):
    from contextlib import closing

    from alphalab.store import ResultStore

    database = tmp_path / "research.db"
    monkeypatch.setattr("alphalab.store._DEFAULT_DB", database)
    with closing(ResultStore(database)) as store:
        identity = store.save_backtest(pd.Series(dtype=float), {})
        for source_id, status in (("absent", 404), (identity, 409)):
            response = replay_client.post(f"/api/backtests/{source_id}/replay", json={"confirm_python_execution": True})
            assert response.status_code == status, response.text
        assert store.list_backtest_jobs() == []


@pytest.mark.parametrize(
    ("column", "damaged"),
    [("manifest_json", "[]"), ("parameters_json", "{}"), ("data_requirements_json", "{}")],
)
def test_replay_rejects_changed_package_metadata(
    saved_snapshot_backtest, replay_client, monkeypatch, column, damaged,
):
    from contextlib import closing

    from alphalab.store import ResultStore
    from apps.api.services import backtest_job_service

    database, project, source_id, _ = saved_snapshot_backtest
    jobs = backtest_job_service.BacktestJobManager(database)
    monkeypatch.setattr(backtest_job_service, "manager", lambda: jobs)
    path = f"/api/backtests/{source_id}/replay"
    confirm = {"confirm_python_execution": True}
    try:
        with monkeypatch.context() as paused:
            paused.setattr(jobs, "_schedule", lambda *_: None)
            response = replay_client.post(path, json=confirm)
            assert response.status_code == 202, response.text
            job_id = response.json()["id"]
        with closing(sqlite3.connect(database)) as db, db:
            db.execute(f"UPDATE strategy_source_packages SET {column}=? WHERE project_id=? AND revision=?",
                       (damaged, project["id"], project["current_revision"]))
        rejected = replay_client.post(path, json=confirm)
        assert rejected.status_code == 409, rejected.text
        jobs.get(job_id)
    finally:
        jobs.shutdown()
    with closing(ResultStore(database)) as store:
        assert store.get_backtest_job(job_id)["status"] == "failed"
        assert store.get_backtest_record(job_id) is None
        assert store.get_backtest_record(source_id) is not None


def test_restored_snapshot_replays_without_live_partitions(saved_snapshot_backtest, replay_client, tmp_path, monkeypatch):
    import shutil
    from contextlib import closing

    from alphalab import ResultStore
    from alphalab.dataio.snapshot_recovery import verify_snapshot_recovery
    from apps.api.services import backtest_job_service

    database, _, source_id, _ = saved_snapshot_backtest
    runtime = database.parent.parent
    with closing(ResultStore(database)) as original:
        source = original.get_backtest_record(source_id)
        expected = original.load_returns(source_id)
        weights = original.load_weights(source_id)
    identity = json.loads(source["provenance_json"])["data_manifest_id"]
    snapshots = SnapshotStore(runtime)
    snapshots.register_report(identity, report_id="reports/recovery", title="Evidence")

    backup = tmp_path / "private-backup"
    (backup / "app").mkdir(parents=True)
    for name in ("manifests", "objects"):
        shutil.copytree(snapshots.root / name, backup / "snapshots" / name)
    for relative in ("app/alphalab.db", "app/dataio.db", "snapshots/references.sqlite3"):
        with closing(sqlite3.connect((runtime / relative).as_uri() + "?mode=ro", uri=True)) as db, \
             closing(sqlite3.connect(backup / relative)) as dest:
            db.backup(dest)
    inventory = verify_snapshot_recovery(backup)
    restored = tmp_path / "restored"
    shutil.copytree(backup, restored)
    assert verify_snapshot_recovery(restored, expected=inventory["inventory_sha256"]) == inventory
    retained = SnapshotStore(restored).deletion_check(identity)
    assert source_id in retained["backtests"] and retained["reports"][0]["report_id"] == "reports/recovery"

    restored_db = restored / "app" / "alphalab.db"
    for module in ("alphalab.store", "alphalab.strategy.repository", "alphalab.validation.repository"):
        monkeypatch.setattr(module + "._DEFAULT_DB", restored_db)
    monkeypatch.setattr(snapshot_module, "RUNTIME_DIR", restored)
    jobs = backtest_job_service.BacktestJobManager(restored_db)
    monkeypatch.setattr(backtest_job_service, "manager", lambda: jobs)
    try:
        response = replay_client.post(f"/api/backtests/{source_id}/replay", json={"confirm_python_execution": True})
        assert response.status_code == 202, response.text
    finally:
        jobs.shutdown()
    with closing(ResultStore(restored_db)) as db:
        job = db.get_backtest_job(response.json()["id"])
        assert job["status"] == "succeeded", job
        replay_id = job["result_id"]
        replay = db.get_backtest_record(replay_id)
        pd.testing.assert_frame_equal(db.load_returns(replay_id), expected, check_exact=True)
        pd.testing.assert_frame_equal(db.load_weights(replay_id), weights, check_exact=True)
        assert replay["execution_json"] == source["execution_json"]
        assert replay["validation_output_json"] == source["validation_output_json"]
        assert db.get_backtest_record(source_id) == source

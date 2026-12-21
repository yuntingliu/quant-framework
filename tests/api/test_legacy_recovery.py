"""Upgrade safety and passive workbench reads with an offline job runner."""

from __future__ import annotations

import pandas as pd
import pytest

from alphalab.dataio import sync
from alphalab.dataio.errors import DataLoadError
from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.runtime import RuntimeStore
from apps.api.services import data_sync_service as api


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    store = RuntimeStore(tmp_path)
    calls = []

    def offline(service, job_id):
        calls.append(job_id)
        service.operations.update_job(job_id, status="succeeded")
        return service.operations.get_job(job_id)

    api.get_job_manager.cache_clear()
    monkeypatch.setattr(sync, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(api, "RuntimeStore", lambda: store)
    monkeypatch.setattr(api, "load_env_files", lambda: None)
    monkeypatch.setattr(sync.RQSyncService, "run", offline)
    try:
        yield store, calls
    finally:
        if api.get_job_manager.cache_info().currsize:
            api.get_job_manager().shutdown()
        api.get_job_manager.cache_clear()


def _request(dataset="bars"):
    return sync.SyncRequest(
        datasets=[dataset], symbols=["600000.SH"], start="2024-01-03",
        end="2024-01-03", force=True,
    )


@pytest.mark.parametrize("dataset", ["bars", "daily-factors", "index-components"])
def test_pre_upgrade_forced_job_needs_fresh_confirmation(runtime, dataset):
    store, calls = runtime
    # Old coordinators serialized the regular SyncRequest without a repair marker.
    old = {k: v for k, v in _request(dataset).model_dump(mode="json").items()
           if not k.startswith("bar_repair_")}
    job = store.operations.create_job(old)
    store.operations.update_job(job, status="running")
    sync.SyncJobManager(store.root).shutdown()
    assert calls == []
    assert store.operations.get_job(job)["status"] == "interrupted"


@pytest.mark.parametrize("read", ["health", "history", "single"])
def test_workbench_reads_never_schedule_jobs(runtime, read):
    store, calls = runtime
    job = store.operations.create_job({"source": "rq"})
    store.operations.update_job(job, status="running")
    if read == "health":
        assert api.get_health(runtime_summary={})["status"] == "ok"
    elif read == "history":
        assert api.jobs()[0]["id"] == job
    else:
        assert api.job(job)["id"] == job
    if api.get_job_manager.cache_info().currsize:
        api.get_job_manager().shutdown()
    assert calls == []
    assert store.operations.get_job(job)["status"] == "running"


@pytest.mark.parametrize("background", [True, False])
def test_regular_sync_cannot_enter_between_repair_steps(runtime, monkeypatch, background):
    store, calls = runtime
    store.write("rq.paused", pd.DataFrame([{
        "symbol": "600000.SH", "date": pd.Timestamp("2024-01-03"), "paused": False,
    }]))
    scope = ResearchScope("offline", ("600000.SH",), "2024-01-03", "2024-01-03")
    rid = store.operations.record_readiness(evaluate(scope, store=store).to_dict())
    pending = []
    monkeypatch.setattr(api._REPAIR_EXECUTOR, "submit", lambda *args: pending.append(args))
    assert api.start_repair(rid)["status"] == "running"
    manager = sync.SyncJobManager(store.root)
    try:
        with pytest.raises(DataLoadError, match="repair"):
            (manager.submit if background else manager.run_now)(_request())
        assert not calls and not store.operations.list_jobs()
    finally:
        manager.shutdown()
        pending.clear()

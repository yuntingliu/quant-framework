"""Offline API, CLI and manager ownership tests using one temporary runtime per case."""

from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from alphalab import cli
from alphalab.dataio import repair, sync
from alphalab.dataio.errors import DataLoadError
from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.runtime import RuntimeStore
from apps.api import main
from apps.api.services import data_sync_service as api


@pytest.fixture
def gap(tmp_path, monkeypatch):
    store = RuntimeStore(tmp_path)
    state = pd.DataFrame(
        {"date": pd.date_range("2024-01-02", periods=3), "symbol": "600000.SH", "paused": False}
    )
    bars = state.drop(columns="paused").iloc[::2].copy()
    for name in ("open", "high", "low", "close", "raw_close", "volume", "amount"):
        bars[name] = 1.0
    store.write("rq.bars", bars)
    store.write("rq.paused", state)
    scope = ResearchScope("offline", ("600000.SH",), "2024-01-02", "2024-01-04")
    rid = store.operations.record_readiness(evaluate(scope, store=store).to_dict())
    for module in (cli, api, main):
        monkeypatch.setattr(module, "RuntimeStore", lambda: RuntimeStore(tmp_path))
    monkeypatch.setattr(sync, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(sync.RQAcquirer, "from_env", lambda: pytest.fail("No live acquisition"))
    return store.operations, rid


def _cli(rid):
    return cli.main(["data", "repair", rid, "--confirm"])


def _hold_worker(monkeypatch):
    entered, release = Event(), Event()
    starts = []

    def offline(service, job_id):
        starts.append(job_id)
        service.operations.update_job(job_id, status="running")
        entered.set()
        assert release.wait(15)
        service.operations.update_job(job_id, status="failed")
        return service.operations.get_job(job_id)

    monkeypatch.setattr(sync.RQSyncService, "run", offline)
    return entered, release, starts


def test_api_startup_keeps_live_cli_and_rejects_a_second_run(gap, monkeypatch):
    ops, rid = gap
    entered, release, starts = _hold_worker(monkeypatch)
    submissions = []
    monkeypatch.setattr(api._REPAIR_EXECUTOR, "submit", lambda *args: submissions.append(args))
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(_cli, rid)
        try:
            assert entered.wait(10)
            active = ops.list_repairs()[0]["id"]
            with TestClient(main.app) as client:
                assert ops.get_repair(active)["status"] == "running"
                response = client.post(f"/api/data-sync/readiness/{rid}/repair?confirm_repair=true")
                assert response.status_code == 409
                assert not submissions
                sync.SyncJobManager(ops.root).shutdown()
                assert len(starts) == 1
        finally:
            release.set()
        assert first.result(timeout=10) == 1
    assert ops.get_repair(active)["status"] == "failed"


def test_two_api_instances_and_cli_cannot_repeat_a_pending_batch(gap, monkeypatch):
    ops, rid = gap
    pending = []
    monkeypatch.setattr(api._REPAIR_EXECUTOR, "submit", lambda *args: pending.append(args))
    barrier = Barrier(2, timeout=10)

    def submit(_):
        with TestClient(main.app) as client:
            barrier.wait()
            return client.post(f"/api/data-sync/readiness/{rid}/repair?confirm_repair=true")

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(r.status_code for r in pool.map(submit, range(2))) == [202, 409]
    assert len(pending) == 1
    with pytest.raises(SystemExit, match="already running"):
        _cli(rid)
    assert ops.mark_interrupted_repairs() == 0
    with pytest.raises(DataLoadError):
        api.start_repair(rid)
    assert len(ops.list_repairs()) == 1


def test_keyboard_interrupt_releases_repair_and_allows_retry(gap, monkeypatch):
    ops, rid = gap

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(repair, "_default_submit", lambda store: interrupt)
    for _ in range(2):
        with pytest.raises(KeyboardInterrupt):
            _cli(rid)
    runs = ops.list_repairs()
    assert len(runs) == 2
    assert all(run["status"] == "interrupted" and run["finished_at"] for run in runs)


def test_timeout_keeps_live_sync_exclusive(gap, monkeypatch):
    ops, rid = gap
    entered, release, starts = _hold_worker(monkeypatch)

    def timeout(job_id):
        assert entered.wait(10)
        return {"status": "timeout", "id": job_id}

    monkeypatch.setattr(repair, "_default_wait", lambda *args: timeout)
    try:
        status = _cli(rid)
        assert ops.list_repairs()[0]["status"] == "timeout"
        assert status != 0
        with pytest.raises(SystemExit, match="already active"):
            _cli(rid)
        with pytest.raises(DataLoadError, match="already active"):
            api.start_repair(rid)
        assert len(starts) == len(ops.list_jobs()) == 1
        assert ops.get_job(starts[0])["status"] == "running"
    finally:
        release.set()


@pytest.mark.parametrize("status", ["failed", "invalid", "interrupted", "cancelled", "timeout"])
def test_unsuccessful_repair_is_a_cli_error(gap, monkeypatch, status):
    ops, rid = gap
    outcome = repair.RepairOutcome(
        status=status,
        stopped=True,
        steps=(),
        status_before="blocked",
        status_after=None,
        message="offline",
    )
    monkeypatch.setattr(cli, "execute_repair", lambda *args, **kw: outcome)
    assert _cli(rid) != 0
    assert ops.list_repairs()[0]["status"] == status


def test_restart_does_not_requeue_an_owned_job_or_apply_cancellation_early(gap, monkeypatch):
    ops, _ = gap
    entered, release, starts = _hold_worker(monkeypatch)
    first = sync.SyncJobManager(ops.root)
    try:
        job_id = first.submit(sync.SyncRequest(symbols=["600000.SH"]))["id"]
        assert entered.wait(10)
        assert ops.recover_jobs() == []
        assert ops.request_cancel(job_id)
        assert ops.recover_jobs() == []
        assert ops.mark_interrupted() == 0
        assert ops.get_job(job_id)["status"] == "running"
        assert starts == [job_id]
    finally:
        release.set()
        first.shutdown()


def test_same_job_is_claimed_once_even_when_two_managers_schedule_it(gap, monkeypatch):
    ops, _ = gap
    entered, release, starts = _hold_worker(monkeypatch)
    first, second = sync.SyncJobManager(ops.root), sync.SyncJobManager(ops.root)
    try:
        job_id = first.submit(sync.SyncRequest(symbols=["600000.SH"]))["id"]
        assert entered.wait(10)
        second._schedule(job_id, ops.get_job(job_id)["request"])
    finally:
        release.set()
        first.shutdown()
        second.shutdown()
    assert starts == [job_id]
    assert ops.get_job(job_id)["status"] == "failed"


def test_abandoned_repair_jobs_are_never_automatically_reissued(gap, monkeypatch):
    ops, rid = gap
    stale = ops.create_repair(rid, {"steps": []})
    job_id = ops.create_job({"kind": "readiness_repair"})
    ops.update_job(job_id, status="running")
    _, release, starts = _hold_worker(monkeypatch)
    release.set()
    sync.SyncJobManager(ops.root).shutdown()
    assert starts == []
    assert ops.get_job(job_id)["status"] == "interrupted"
    assert ops.mark_interrupted_repairs() == 1
    # A delayed terminal update from an old invocation cannot resurrect either record.
    ops.update_job(job_id, status="succeeded")
    ops.update_repair(stale, status="succeeded", finished=True)
    assert ops.get_job(job_id)["status"] == "interrupted"
    assert ops.get_repair(stale)["status"] == "interrupted"


def test_cli_recovers_ownerless_record_and_does_not_resubmit_success(gap, monkeypatch):
    ops, rid = gap
    stale = ops.create_repair(rid, {"steps": []})
    outcome = repair.RepairOutcome(
        status="succeeded",
        stopped=False,
        steps=(),
        status_before="blocked",
        status_after="ready",
        message="offline",
    )
    monkeypatch.setattr(cli, "execute_repair", lambda *args, **kw: outcome)
    assert _cli(rid) == 0
    assert ops.get_repair(stale)["status"] == "interrupted"
    with pytest.raises(SystemExit, match="already completed"):
        _cli(rid)
    assert len(ops.list_repairs()) == 2


_CHILD = """
import os, sys
from alphalab import cli
from alphalab.dataio import sync

def worker(self, key):
    self.operations.update_job(key, status='running')
    print("claimed", flush=True)
    sys.stdin.readline()
    os._exit(23)

sync.RQSyncService.run = worker
print("ready", flush=True)
input()
try:
    cli.main(["data", "repair", sys.argv[1], "--confirm"])
except SystemExit:
    print("busy", flush=True)
"""


def test_two_real_processes_and_abrupt_worker_death(gap, monkeypatch):
    ops, rid = gap
    env = {**os.environ, "ALPHALAB_RUNTIME_DIR": str(ops.root)}
    children = [
        subprocess.Popen(
            [sys.executable, "-c", _CHILD, rid],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    try:
        assert [child.stdout.readline().strip() for child in children] == ["ready", "ready"]
        for child in children:
            child.stdin.write("\n")
            child.stdin.flush()
        assert sorted(child.stdout.readline().strip() for child in children) == ["busy", "claimed"]
        assert ops.mark_interrupted_repairs() == 0
        assert len(ops.list_jobs()) == 1
    finally:
        for child in children:
            child.stdin.close()
            child.wait(timeout=20)
            child.stdout.close()
    assert sorted(child.returncode for child in children) == [0, 23]
    assert ops.mark_interrupted_repairs() == 1
    _, release, starts = _hold_worker(monkeypatch)
    release.set()
    assert _cli(rid) == 1
    assert len(starts) == 1
    assert sorted(item["status"] for item in ops.list_jobs()) == ["failed", "interrupted"]

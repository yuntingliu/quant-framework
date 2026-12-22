"""Offline acceptance tests for scheduled workstation data updates."""

import multiprocessing
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from alphalab.data_sdk.v1 import DataRecipeContext
from alphalab.dataio.errors import DataLoadError
from alphalab.dataio.provider_retry import provider_call
from alphalab.dataio.recipes import inspect_data_recipe_source
from alphalab.dataio.runtime import OperationsStore, RuntimeStore
from alphalab.dataio.sync import SyncJobManager
from alphalab.dataio.sync_plans import PlanStore, TradingSchedule
from apps.api.routers import data_sync
from apps.api.services import data_sync_service

SOURCE = """from alphalab.data_sdk.v1 import data_recipe

@data_recipe(id="offline.fixture")
def fixture(ctx, *, start="2025-01-01", end="2025-12-31", symbols=("000001.SZ",)):
    ctx.output("day", start)
"""
REVISION = inspect_data_recipe_source(SOURCE).source_sha256
NOW = datetime(2025, 1, 2, 8, tzinfo=timezone.utc)
SCHEDULE = TradingSchedule(sessions=["2025-01-02", "2025-01-06"])
IDLE = SimpleNamespace(_schedule=lambda *args: None)


def _save(operations):
    return PlanStore(operations).save("research", SOURCE, REVISION, SCHEDULE)


def _tick_in_process(root, barrier):
    store = PlanStore(OperationsStore(root))
    barrier.wait(timeout=30)
    store.tick(IDLE, NOW)


def test_two_processes_one_job_and_restart(tmp_path):
    ops = OperationsStore(tmp_path)
    plan = _save(ops)
    PlanStore(ops).enable(plan, True)
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    workers = [ctx.Process(target=_tick_in_process, args=(tmp_path, barrier)) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(45)
        assert worker.exitcode == 0
    assert len(ops.list_jobs()) == 1
    job = ops.list_jobs()[0]
    assert job["request"]["recipe_source_sha256"] != REVISION
    assert "000001.SZ" in job["request"]["recipe_source"]
    manager = SyncJobManager(tmp_path)
    manager.shutdown()
    result = PlanStore(ops).list("research", NOW)[0]
    assert result["last_success"]
    assert result["source_revision"] == REVISION
    assert [r["status"] for r in result["history"]] == ["succeeded"]
    later = _save(ops)
    PlanStore(ops).enable(later, True)
    PlanStore(ops).tick(IDLE, NOW)
    assert len(ops.list_jobs()) == 1


@pytest.mark.parametrize(
    ("instant", "catch_up", "session", "next_utc"),
    [
        ("2025-01-02T07:59", False, "2025-01-02", "2025-01-02T08:00"),
        ("2025-01-02T08:00", False, "2025-01-02", "2025-01-02T08:00"),
        ("2025-01-02T15:59", False, "2025-01-06", "2025-01-06T08:00"),
        ("2025-01-03T09:00", True, "2025-01-02", "2025-01-06T08:00"),
        ("2025-01-06T09:00", True, "2025-01-02", "2025-01-06T09:00"),
        ("2025-01-06T09:00", False, "2025-01-06", "2025-01-06T09:00"),
    ],
)
def test_calendar_boundaries(instant, catch_up, session, next_utc):
    def utc(value):
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)

    spec = SCHEDULE.model_copy(update={"catch_up": catch_up})
    assert spec.next_session(set(), utc(instant)) == (date.fromisoformat(session), utc(next_utc))


def test_dst_and_invalid_schedule():
    schedule = TradingSchedule(sessions=["2025-03-07", "2025-03-10"], timezone="America/New_York")
    before = datetime(2025, 3, 7, 19, tzinfo=timezone.utc)
    assert schedule.next_session(set(), before)[1].astimezone(timezone.utc).hour == 21
    assert schedule.next_session({date(2025, 3, 7)}, before)[1].astimezone(timezone.utc).hour == 20
    for options in ({"timezone": "invalid/market"}, {"opens": "18:00", "closes": "10:00"}):
        with pytest.raises(ValueError):
            TradingSchedule(sessions=["2025-01-02"], **options)


def test_api_consent_pause_frozen_revision_and_resume(tmp_path, monkeypatch):
    ops = OperationsStore(tmp_path)
    store = PlanStore(ops)
    manager = SimpleNamespace(plans=store, operations=ops, _schedule=IDLE._schedule)
    monkeypatch.setattr(data_sync_service, "get_job_manager", lambda: manager)
    ops.save_recipe_draft("research", SOURCE)
    form = data_sync.PlanCreate(project_id="research", source_revision=REVISION, schedule=SCHEDULE)
    with pytest.raises(HTTPException) as error:
        data_sync.save_plan(form)
    assert error.value.status_code == 409
    form.confirm_write = True
    with pytest.raises(HTTPException):
        data_sync.save_plan(form.model_copy(update={"source_revision": "other"}))
    plan = data_sync.save_plan(form)["id"]
    ops.save_recipe_draft("research", SOURCE.replace("000001.SZ", "600000.SH"))
    store.tick(IDLE, NOW)
    assert not ops.list_jobs()
    with pytest.raises(HTTPException):
        data_sync.enable_plan(plan, data_sync.PlanSwitch(enabled=True))
    data_sync.enable_plan(plan, data_sync.PlanSwitch(enabled=True, confirm_python_execution=True))
    store.tick(IDLE, NOW)
    data_sync.enable_plan(plan, data_sync.PlanSwitch(enabled=False))
    job = ops.list_jobs()[0]
    ops.update_job(job["id"], status="failed", error="credentials token=private-test-value")
    assert store.list(now=NOW)[0]["next_execution"] is None
    assert "private-test-value" not in str(store.list(now=NOW))
    with pytest.raises(HTTPException):
        data_sync.resume_plan_job(plan, job["id"], data_sync.RecipeExecutionRequest())
    ops.record_batch(job["id"], "completed-test-batch", True)
    attempt = data_sync.resume_plan_job(
        plan, job["id"], data_sync.RecipeExecutionRequest(confirm_python_execution=True)
    )["id"]
    assert ops.journal_entry(attempt, "completed-test-batch")
    assert ops.get_job(attempt)["request"] == job["request"]
    assert [r["status"] for r in store.list(now=NOW)[0]["history"]] == ["queued", "failed"]
    assert "000001.SZ" in job["request"]["recipe_source"]
    assert (
        data_sync_service._safe_error_summary("exception: token=test-value")
        == "exception: <redacted>"
    )


def test_fixed_scope_custom_recipe_and_cancel_before_restart(tmp_path):
    source = SOURCE.replace(
        '*, start="2025-01-01", end="2025-12-31", symbols=("000001.SZ",)', '* , label="fixed"'
    ).replace('"day", start', '"value", label')
    ops = OperationsStore(tmp_path)
    store = PlanStore(ops)
    plan = store.save("p", source, inspect_data_recipe_source(source).source_sha256, SCHEDULE)
    store.enable(plan, True)
    store.tick(IDLE, NOW)
    job = ops.list_jobs()[0]
    assert job["request"]["recipe_source"] == source
    ops.request_cancel(job["id"])
    manager = SyncJobManager(tmp_path)
    manager.shutdown()
    assert ops.get_job(job["id"])["status"] == "cancelled"


@pytest.mark.parametrize(
    ("error", "count", "reason"),
    [
        (ConnectionError(), 3, "network"),
        (TimeoutError(), 3, "network"),
        (PermissionError("secret"), 1, "credentials"),
        (ValueError("secret"), 1, "parameters"),
    ],
)
def test_retry_policy(error, count, reason):
    calls = []

    def fail():
        calls.append(1)
        raise error

    with pytest.raises(DataLoadError, match=reason) as result:
        provider_call(fail, delay=0)
    assert len(calls) == count and "secret" not in str(result.value)


def test_rate_limit_then_success(monkeypatch):
    class TooMany(Exception):
        response = SimpleNamespace(status_code=429, headers={"Retry-After": "2"})

    calls = []
    sleeps = []
    monkeypatch.setattr("alphalab.dataio.provider_retry.time.sleep", sleeps.append)

    def request():
        calls.append(1)
        if len(calls) < 3:
            raise TooMany()
        return 42

    assert provider_call(request) == 42
    assert sleeps.count(2) == 2


def test_published_batch_survives_recipe_restart(tmp_path):
    store = RuntimeStore(tmp_path)
    job = store.operations.create_job({})

    def batches(ctx):
        return ctx.sync_batches(
            "rq.paused", ["000001.SZ"], start="2025-01-02", end="2025-01-03", chunk_days=1
        )

    ctx = DataRecipeContext(mode="run", root=tmp_path, job_id=job)
    iterator = iter(batches(ctx))
    first = next(iterator)
    ctx.publish(
        "rq.paused",
        pd.DataFrame(
            {"date": [pd.Timestamp(first.start)], "symbol": ["000001.SZ"], "paused": [False]}
        ),
    )
    second = next(iterator)
    resumed = DataRecipeContext(mode="run", root=tmp_path, job_id=job)
    assert list(batches(resumed)) == [second]
    assert list(store.read("rq.paused")["date"]) == [pd.Timestamp(first.start)]


def test_http_plan_lifecycle_and_history(tmp_path, monkeypatch):
    ops = OperationsStore(tmp_path)
    manager = SimpleNamespace(operations=ops, plans=PlanStore(ops), _schedule=IDLE._schedule)
    monkeypatch.setattr(data_sync_service, "get_job_manager", lambda: manager)
    ops.save_recipe_draft("research", SOURCE)
    app = FastAPI()
    app.include_router(data_sync.router)
    with TestClient(app) as client:
        base = "/api/data-sync/plans"
        response = client.post(
            base,
            json={
                "project_id": "research",
                "provider": "local.csv",
                "source_revision": REVISION,
                "schedule": SCHEDULE.model_dump(mode="json"),
                "confirm_write": True,
            },
        )
        assert response.status_code == 201
        plan = response.json()["id"]
        switch = f"{base}/{plan}/enabled"
        assert client.post(switch, json={"enabled": True}).status_code == 409
        assert client.post(
            switch, json={"enabled": True, "confirm_python_execution": True}
        ).is_success
        manager.plans.tick(manager, NOW)
        snapshot = client.get(base, params={"project_id": "research"}).json()[0]
        job = ops.get_job(snapshot["history"][0]["job_id"])
        assert snapshot["provider"] == job["source"] == "local.csv"
        assert snapshot["recipe_id"] == "offline.fixture"
        assert client.post(switch, json={"enabled": False}).is_success
        assert client.get(base, params={"project_id": "unrelated"}).json() == []


def test_native_date_chunks_resume_without_requesting_completed_ranges(tmp_path):
    from alphalab.dataio.sync import RQSyncService

    ops = OperationsStore(tmp_path)
    service = RQSyncService(tmp_path)
    job = ops.create_job({})
    groups = {"2025-01-02": ["000001.SZ"]}
    chunks = service._date_batches(job, "bars", groups, "2025-01-03", 1)
    first = next(chunks)
    store = RuntimeStore(tmp_path)
    store.write(
        "rq.paused",
        pd.DataFrame(
            {"date": [pd.Timestamp(first.start)], "symbol": first.symbols, "paused": [False]}
        ),
    )
    first.published = True
    second = next(chunks)
    assert second.start == "2025-01-03"
    resumed = list(service._date_batches(job, "bars", {}, "2025-01-03", 1))
    assert [item.start for item in resumed if item.published is None] == ["2025-01-03"]
    assert len(store.read("rq.paused")) == 1


def test_worker_result_survives_loss_of_parent_acknowledgement(tmp_path):
    from alphalab.dataio.recipes import execute_data_recipe

    # A second delivery with the same ID must reuse the completed recipe result.
    source = SOURCE.replace(
        'ctx.output("day", start)', 'import uuid\n    ctx.output("ticket", str(uuid.uuid4()))'
    )
    ops = OperationsStore(tmp_path)
    job_id = ops.create_job({})
    first = execute_data_recipe(source, mode="run", root=tmp_path, job_id=job_id)
    second = execute_data_recipe(source, mode="run", root=tmp_path, job_id=job_id)
    assert first["outputs"] == second["outputs"]

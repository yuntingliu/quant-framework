"""Persistent background jobs for long-running complete backtests."""

from __future__ import annotations

import inspect
import logging
import re
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from typing import Callable, Iterator

import pandas as pd

from alphalab.dataio import DataLoadError, MissingDataError
from alphalab.dataio.runtime import RuntimeStore
from alphalab.store import ResultStore
from alphalab.strategy.repository import StrategyRepository
from alphalab.strategy.sdk_runtime import SdkRuntimeError
from apps.api.services import strategy_service, validation_service
from apps.api.services.backtest_replay import frozen_request
from apps.api.services.result_service import (
    build_backtest_summary,
    get_backtest_summary,
    read_backtest,
)

BacktestRunner = Callable[..., dict]
logger = logging.getLogger(__name__)


def _safe_error_summary(error: Exception) -> str:
    if isinstance(error, DataLoadError) and _is_dataset_busy(error):
        return "Runtime data is being updated; retry the backtest shortly."
    summary = (str(error) or type(error).__name__).splitlines()[0].strip()
    summary = re.sub(r"[A-Za-z]:\\[^\s\"']+", "<internal-path>", summary)
    summary = re.sub(
        r"(?<![:/\w])/(?!/)(?:[^/\s]+/)+[^\s\"']+",
        "<internal-path>",
        summary,
    )
    summary = re.sub(r"\b[a-fA-F0-9]{40,64}\b", "<internal-id>", summary)
    return summary[:500] or "Backtest failed"


def _is_dataset_busy(error: Exception) -> bool:
    summary = str(error).lower()
    return "dataset is locked" in summary or "dataset is already being written" in summary


def _error_code(error: Exception) -> str:
    if isinstance(error, MissingDataError):
        return "INSUFFICIENT_MARKET_STATE"
    if isinstance(error, DataLoadError):
        return "DATASET_BUSY" if _is_dataset_busy(error) else "DATA_LOAD_FAILED"
    if isinstance(error, SdkRuntimeError):
        return "STRATEGY_EXECUTION_FAILED"
    if isinstance(error, ValueError):
        return "INVALID_BACKTEST_REQUEST"
    return "BACKTEST_FAILED"


def _compact_result(result: dict) -> dict:
    return build_backtest_summary(result)


def _public_job(job: dict) -> dict:
    status = job.get("status")
    failed = status in {"failed", "interrupted"}
    request = job.get("request") if isinstance(job.get("request"), dict) else {}
    raw_result = (
        job.get("result") if status == "succeeded" and isinstance(job.get("result"), dict) else None
    )
    result = _compact_result(raw_result) if raw_result is not None else {}
    error_summary = (
        _safe_error_summary(ValueError(str(job["error_summary"])))
        if failed and job.get("error_summary")
        else None
    )
    if not error_summary and failed and job.get("error"):
        error_summary = _safe_error_summary(ValueError(str(job["error"])))
    error_code = (job.get("error_code") or "BACKTEST_FAILED") if failed else None
    period = dict(result.get("period") or {})
    if not period and (request.get("start_date") or request.get("end_date")):
        period = {
            "start_date": request.get("start_date"),
            "end_date": request.get("end_date"),
        }
    return {
        "status": status,
        "backtest_id": result.get("backtest_id")
        or (job.get("result_id") if status == "succeeded" else None),
        "error_code": error_code,
        "error_summary": error_summary,
        "project_id": result.get("project_id") or request.get("project_id"),
        "metrics": dict(result.get("metrics") or {}),
        "period": period,
        "counts": dict(result.get("counts") or {}),
        "samples": dict(result.get("samples") or {}),
        "warnings": list(result.get("warnings") or ()),
        "warnings_truncated": bool(result.get("warnings_truncated", False)),
        "research_valid": result.get("research_valid") if status == "succeeded" else None,
        "research_assessment": result.get("research_assessment") if status == "succeeded" else None,
        "execution_reliable": result.get("execution_reliable") if status == "succeeded" else None,
        "execution_invalid_reasons": (
            list(result.get("execution_invalid_reasons") or ()) if status == "succeeded" else []
        ),
        "research_invalid_reasons": (
            list(result.get("research_invalid_reasons") or ()) if status == "succeeded" else []
        ),
        "execution_fidelity": (
            dict(result.get("execution_fidelity") or {}) if status == "succeeded" else {}
        ),
        "attempted_trade_count": int(result.get("attempted_trade_count") or 0),
        "successful_trade_count": int(result.get("successful_trade_count") or 0),
        "execution_data_fill_count": int(result.get("execution_data_fill_count") or 0),
        "synthetic_state_count": int(result.get("synthetic_state_count") or 0),
        "market_state_rejection_count": int(result.get("market_state_rejection_count") or 0),
        "suspension_rejection_count": int(result.get("suspension_rejection_count") or 0),
        "limit_up_rejection_count": int(result.get("limit_up_rejection_count") or 0),
        "limit_down_rejection_count": int(result.get("limit_down_rejection_count") or 0),
        "capacity_rejection_count": int(result.get("capacity_rejection_count") or 0),
        "cash_rejection_count": int(result.get("cash_rejection_count") or 0),
        "job_id": job.get("id"),
        "id": job.get("id"),
        "result_id": job.get("result_id") if status == "succeeded" else None,
        "error_details": dict(job.get("error_details") or {}) if failed else {},
        "log_reference": job.get("log_reference") if failed else None,
        "message": job.get("message"),
        "request": request,
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
    }


class BacktestJobManager:
    """Run one backtest at a time and persist status across HTTP requests."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        runner: BacktestRunner | None = None,
    ) -> None:
        self._db_path = db_path
        self._runner = runner or strategy_service.run_project_backtest
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="alphalab-backtest",
        )
        self._futures: dict[str, Future[None]] = {}
        self._lock = Lock()
        self._job_locks = (
            RuntimeStore(Path(db_path).parent / ".backtest-job-runtime")
            if db_path is not None
            else RuntimeStore()
        )
        with self._store() as store:
            recovered = store.list_pending_backtest_jobs()
        for job in recovered:
            self._schedule(job["id"], job["request"])

    @contextmanager
    def _store(self) -> Iterator[ResultStore]:
        store = ResultStore(self._db_path)
        try:
            yield store
        finally:
            store.close()

    def submit(self, request: dict) -> dict:
        existing_job: dict | None = None
        with self._store() as store:
            for existing in store.list_backtest_jobs(limit=100):
                if existing["status"] in {"queued", "running"} and existing["request"] == request:
                    existing_job = existing
                    break
            if existing_job is None:
                job_id = store.create_backtest_job(request)
                job = store.get_backtest_job(job_id)
            else:
                job_id = existing_job["id"]
                job = existing_job
        assert job is not None
        self._schedule(job_id, request)
        return _public_job(job)

    def _schedule(self, job_id: str, request: dict) -> None:
        with self._lock:
            if job_id in self._futures:
                return
            future = self._executor.submit(self._run, job_id, request)
            self._futures[job_id] = future
        future.add_done_callback(lambda _: self._forget(job_id))

    def get(self, job_id: str) -> dict | None:
        with self._store() as store:
            job = store.get_backtest_job(job_id)
        if job is not None and job["status"] in {"queued", "running"}:
            self._schedule(job["id"], job["request"])
        return _public_job(job) if job is not None else None

    def wait(self, job_id: str, timeout_seconds: float = 25.0) -> dict | None:
        """Wait for one persisted status transition without tying up an Agent turn loop."""

        timeout = max(0.0, min(float(timeout_seconds), 30.0))
        first = self.get(job_id)
        if first is None or first["status"] in {"succeeded", "failed", "interrupted"}:
            return first
        initial_status = first["status"]
        deadline = monotonic() + timeout
        latest = first
        while monotonic() < deadline:
            Event().wait(min(0.25, max(0.0, deadline - monotonic())))
            current = self.get(job_id)
            if current is None:
                return None
            latest = current
            if current["status"] != initial_status or current["status"] in {
                "succeeded",
                "failed",
                "interrupted",
            }:
                return current
        return latest

    def list(self, limit: int = 50) -> list[dict]:
        with self._store() as store:
            jobs = store.list_backtest_jobs(limit=limit)
        for job in jobs:
            if job["status"] in {"queued", "running"}:
                self._schedule(job["id"], job["request"])
        return [_public_job(job) for job in jobs]

    def shutdown(self, *, wait: bool = True) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=False)

    def _forget(self, job_id: str) -> None:
        with self._lock:
            self._futures.pop(job_id, None)

    def _run(self, job_id: str, request: dict) -> None:
        lock_context = self._job_locks.dataset_lock(f"backtest-job.{job_id}")
        try:
            lock_context.__enter__()
        except DataLoadError:
            return
        try:
            self._run_owned(job_id, request)
        finally:
            lock_context.__exit__(None, None, None)

    def _reconcile_rejected_trial(self, store: ResultStore, job_id: str, request: dict) -> None:
        job = store.get_backtest_job(job_id)
        if job is None or job["status"] not in {"queued", "running"}:
            return
        # The exclusive job lock is held. A running row here has no live worker.
        record = read_backtest(store, job_id) if job["status"] == "running" else None
        summary = build_backtest_summary(record) if record is not None else None
        with closing(StrategyRepository(store.path)) as repository:
            repository.advance_experiment(request["batch_id"], orphaned_job_id=job_id, recovered_result=summary)

    def _run_owned(self, job_id: str, request: dict) -> None:
        with self._store() as store:
            if not store.claim_backtest_job(job_id):
                self._reconcile_rejected_trial(store, job_id, request)
                return
        try:
            arguments = (
                request["project_id"],
                request["start_date"],
                request["end_date"],
                request["profile"],
                request.get("revision"),
            )
            parameters = inspect.signature(self._runner).parameters
            keyword_arguments = {}
            if "validation_revision" in parameters:
                keyword_arguments["validation_revision"] = request.get("validation_revision")
            if "backtest_id" in parameters:
                keyword_arguments["backtest_id"] = job_id
            for key in ("strategy_id", "strategy_name", "settings", "batch_id", "data_manifest_id", "recipe_version",
                        "replay_of", "replay_pins", "experiment_source_pins"):
                if key in parameters and key in request:
                    keyword_arguments[key] = request[key]
            if keyword_arguments:
                result = self._runner(
                    *arguments,
                    **keyword_arguments,
                )
            else:
                result = self._runner(*arguments)
        except Exception as exc:
            code = _error_code(exc)
            summary = _safe_error_summary(exc)
            log_reference = f"backtest:{job_id}"
            logger.exception("Backtest job %s failed with %s", job_id, code)
            with self._store() as store:
                store.update_backtest_job(
                    job_id,
                    status="failed",
                    message="Backtest failed",
                    error=summary,
                    error_code=code,
                    error_summary=summary,
                    error_details={},
                    log_reference=log_reference,
                )
            return
        with self._store() as store:
            summary = get_backtest_summary(str(result["id"])) or _compact_result(result)
            store.update_backtest_job(
                job_id,
                status="succeeded",
                message="Backtest completed",
                result=summary,
                result_id=str(result["id"]),
            )


@lru_cache(maxsize=1)
def manager() -> BacktestJobManager:
    return BacktestJobManager()


def _prepare_backtest_request(request: dict, project: dict | None = None, validation: dict | None = None) -> dict:
    profile = str(request.get("profile") or "")
    if profile != "runtime":
        raise ValueError("new backtests use the runtime data profile")
    try:
        start = pd.Timestamp(str(request.get("start_date") or ""))
        end = pd.Timestamp(str(request.get("end_date") or ""))
    except ValueError as exc:
        raise ValueError("start_date and end_date must be valid dates") from exc
    if pd.isna(start) or pd.isna(end) or start >= end:
        raise ValueError("start_date must be before end_date")
    project_id = str(request.get("project_id") or "").strip()
    selected = str(request.get("strategy_id") or "main")
    if project is None and project_id:
        project = strategy_service.get_project(project_id, strategy_id=selected)
    if project is None:
        raise KeyError(project_id)
    raw_revision = request.get("revision")
    revision = int(raw_revision) if raw_revision is not None else int(project["current_revision"])
    if strategy_service.get_revision(project_id, revision, strategy_id=selected) is None:
        raise KeyError(f"{project_id}@{revision}")
    validation = validation or validation_service.get_workspace(project_id)
    normalized = {
        "project_id": project_id,
        "start_date": start.strftime("%Y-%m-%d"),
        "end_date": end.strftime("%Y-%m-%d"),
        "profile": profile,
        "revision": revision,
        "validation_revision": int(validation["current_revision"]),
        "strategy_id": selected,
        "strategy_name": next((row["name"] for row in project.get("strategies", []) if row["id"] == selected), selected),
        "settings": dict(project.get("settings") or {}),
    }
    if request.get("data_manifest_id"):
        from alphalab import SnapshotStore

        identity = request["data_manifest_id"]
        SnapshotStore().manifest(identity)
        normalized["data_manifest_id"] = identity
        normalized["recipe_version"] = strategy_service.operations_store().get_recipe_draft(project_id)
    return normalized


def submit_backtest_job(request: dict) -> dict:
    return manager().submit(_prepare_backtest_request(request))


def submit_backtest_replay(backtest_id: str) -> dict:
    with closing(ResultStore()) as store:
        record = store.get_backtest_record(backtest_id)
    if record is None:
        raise KeyError(backtest_id)
    request = frozen_request(record, strategy_service.SnapshotStore())
    try:
        with closing(strategy_service._strategy_repository(request["strategy_id"])) as repo:
            strategy_service.load_run_packages(
                repo, request["project_id"], request["revision"], request["validation_revision"], request["replay_pins"],
            )
    except (KeyError, ValueError) as exc:
        raise DataLoadError("A source revision required by this backtest is unavailable") from exc
    return manager().submit(request)


def submit_backtest_batch(request: dict) -> dict:
    from uuid import uuid4

    ids = request["strategy_ids"]
    if not 1 <= len(ids) <= 6 or len(set(ids)) != len(ids):
        raise ValueError("select one to six distinct strategies")
    snapshots = strategy_service.snapshot_project_strategies(request["project_id"], ids)
    validation = validation_service.get_workspace(request["project_id"])
    # Validate the whole selection before queueing any job. Source and validation
    # packages and common project settings stay pinned while jobs wait in the queue.
    prepared = [_prepare_backtest_request({**request, "strategy_id": value}, project, validation)
                for value, project in zip(ids, snapshots, strict=True)]
    batch_id = uuid4().hex
    jobs = [manager().submit({**item, "batch_id": batch_id}) for item in prepared]
    return {"batch_id": batch_id, "jobs": jobs}


def get_backtest_job(job_id: str) -> dict | None:
    return manager().get(job_id)


def wait_backtest_job(job_id: str, timeout_seconds: float = 25.0) -> dict | None:
    return manager().wait(job_id, timeout_seconds=timeout_seconds)


def list_backtest_jobs(limit: int = 50) -> list[dict]:
    return manager().list(limit=max(1, min(limit, 100)))


__all__ = [
    "BacktestJobManager",
    "get_backtest_job",
    "list_backtest_jobs",
    "manager",
    "submit_backtest_job",
    "wait_backtest_job",
]

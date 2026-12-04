"""Serial experiment orchestration using durable canonical backtest jobs."""

import logging
import math
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import lru_cache
from threading import Event, Lock

from alphalab.dataio import DataLoadError
from alphalab.store import ResultStore
from alphalab.strategy.repository import StrategyRepository
from apps.api.services import backtest_job_service

logger = logging.getLogger(__name__)


def _sqlite_busy(error: sqlite3.DatabaseError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xff in {5, 6}  # SQLite BUSY and LOCKED, including extended codes.
    return str(error).lower().startswith(("database is locked", "database table is locked", "database is busy"))


def walk_forward_results(experiment, database):
    walk = experiment["protocol"].get("walk_forward")
    if walk is None:
        raise DataLoadError("This experiment has no walk-forward folds")
    execution = experiment["execution"] or {}
    status = execution.get("status", "recorded")
    tests = {trial["fold_index"]: trial for trial in experiment["trials"] if trial["stage"] == "test"}
    folds, returns = [], []
    with closing(ResultStore(database)) as store:
        for index, windows in enumerate(walk["folds"], 1):
            window = windows["test"]
            trial = tests.get(index, {})
            fold = {
                "fold_index": index, "test": window, "candidate_id": trial.get("candidate_id"),
                "trial_id": trial.get("id"), "result_id": trial.get("result_id"),
                "status": trial.get("status", "not_scheduled"), "error": trial.get("error"),
                "return_count": 0, "execution_reliable": None, "research_valid": None,
                "research_invalid_reasons": None,
            }
            folds.append(fold)
            if fold["status"] != "succeeded":
                continue
            job = store.get_backtest_job(trial["job_id"])
            if job is None or not fold["result_id"] or job["result_id"] != fold["result_id"]:
                raise DataLoadError(f"Missing held-out result for fold {index}")
            evidence = job["result"] or {}
            for key in ("execution_reliable", "research_valid", "research_invalid_reasons"):
                fold[key] = evidence.get(key)
            try:
                frame = store.load_returns(fold["result_id"])
                expected = (evidence.get("counts") or {}).get("return_rows")
                if expected is not None and len(frame) != expected:
                    raise DataLoadError(f"Held-out return count mismatch for fold {index}: expected {expected}, found {len(frame)}")
                for row in frame.itertuples():
                    date = row.Index.date().isoformat()
                    if not window["start"] <= date <= window["end"] or not math.isfinite(row.strategy):
                        raise DataLoadError(f"Invalid held-out return for fold {index} on {date}")
                    benchmark = row.benchmark if row.benchmark is not None and math.isfinite(row.benchmark) else None
                    returns.append({"fold_index": index, "date": date, "strategy": row.strategy, "benchmark": benchmark})
            except (TypeError, ValueError) as exc:
                raise DataLoadError(f"Invalid held-out return data for fold {index}") from exc
            fold["return_count"] = len(frame)
    complete = status == "succeeded" and all(f["return_count"] for f in folds)
    compounded = None
    if complete and all(f["execution_reliable"] is True and f["research_valid"] is True
                        and f["research_invalid_reasons"] == [] for f in folds):
        compounded = math.prod(1 + row["strategy"] for row in returns) - 1
        if not math.isfinite(compounded):
            raise DataLoadError("Compounded held-out return is not finite")
    return {"experiment_id": experiment["id"], "status": status, "folds": folds, "returns": returns,
            "complete": complete, "compounded_return": compounded, "out_of_sample_verified": False}


class ExperimentManager:
    def __init__(self, db_path=None, jobs=None):
        self._db_path = db_path
        self._jobs = jobs if jobs is not None else backtest_job_service.manager()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="alphalab-experiment")
        self._lock = Lock()
        self._futures = {}
        self._stopping = Event()

    def start(self, experiment_id: str) -> dict:
        repository = StrategyRepository(self._db_path)
        try:
            experiment = repository.start_experiment(experiment_id)
        finally:
            repository.close()
        return self._schedule(experiment_id, experiment)

    def cancel(self, experiment_id: str) -> dict:
        repository = StrategyRepository(self._db_path)
        try:
            experiment = repository.cancel_experiment(experiment_id)
        finally:
            repository.close()
        return self._schedule(experiment_id, experiment)

    def _schedule(self, experiment_id: str, experiment: dict) -> dict:
        if experiment["execution"]["status"] not in {"running", "cancelling"}:
            return experiment
        with self._lock:
            if experiment_id in self._futures:
                return experiment
            future = self._executor.submit(self._drive, experiment_id)
            self._futures[experiment_id] = future
        future.add_done_callback(lambda _: self._forget(experiment_id))
        return experiment

    def _forget(self, experiment_id):
        with self._lock:
            self._futures.pop(experiment_id, None)

    def _drive(self, experiment_id):
        repository = StrategyRepository(self._db_path)
        try:
            retry_delay = 0.1
            while not self._stopping.is_set():
                job_id = None
                try:
                    job_id = repository.advance_experiment(experiment_id)
                    if job_id is None:
                        return
                    self._jobs.get(job_id)
                except Exception as exc:
                    if isinstance(exc, sqlite3.DatabaseError):
                        if not _sqlite_busy(exc):
                            raise
                    elif job_id is None:
                        raise
                    logger.warning("Retrying experiment reconciliation %s", experiment_id, exc_info=True)
                    self._stopping.wait(retry_delay)
                    retry_delay = min(5.0, retry_delay * 2)
                    continue
                retry_delay = 0.1
                self._stopping.wait(0.1)
        except Exception as exc:
            logger.exception("Experiment %s stopped", experiment_id)
            repository.fail_experiment(experiment_id, backtest_job_service._safe_error_summary(exc))
        finally:
            repository.close()

    def shutdown(self):
        self._stopping.set()
        self._executor.shutdown(wait=True)


@lru_cache(maxsize=1)
def manager() -> ExperimentManager:
    return ExperimentManager()

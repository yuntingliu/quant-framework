"""Serial experiment orchestration using durable canonical backtest jobs."""

import json
import logging
import math
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import lru_cache
from threading import Event, Lock

from alphalab.analytics.walk_forward import paired_diagnostics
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


def _execution_defaults(record, candidate, repository):
    protocol = record["protocol"]
    package = repository.get_package(protocol["project_id"], candidate["revision"], include_source=False)
    pinned = protocol["candidate_source_sha256"][candidate["candidate_id"]]
    if not package or package["source_sha256"] != pinned:
        raise DataLoadError("Missing or mismatched candidate package")
    return {
        entry["id"]: package["parameters"][entry["id"]]
        for entry in package["manifest"] if entry["kind"] in {"execution", "execution_data_fill"}
    }


def _trading_activity(store, result_id):
    """Preserve missing ledgers as unknown rather than zero turnover."""
    record = store.get_backtest_record(result_id)
    if not record or not record.get("execution_json"):
        return None
    try:
        ledger = json.loads(record["execution_json"])
        if not ledger:
            return None
        if any("traded_weight" not in event for event in ledger):
            return None
        weights = [float(event["traded_weight"]) for event in ledger]
        if not all(math.isfinite(weight) and weight >= 0 for weight in weights):
            raise ValueError("invalid traded weight")
        return {"traded_weight": math.fsum(weights), "active_days": len({
            event["entry_date"] for event, weight in zip(ledger, weights) if weight > 1e-12
        })}
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise DataLoadError(f"Invalid execution ledger for {result_id}") from exc


def compare_walk_forward(rolling: dict, fixed: dict, repository: StrategyRepository) -> dict:
    """Pair held-out results without using either experiment to select the other."""
    left, right = rolling["protocol"], fixed["protocol"]
    if not left.get("walk_forward") or not right.get("walk_forward"):
        raise DataLoadError("Both experiments must be walk-forward runs")
    if len(rolling["candidates"]) < 2 or len(fixed["candidates"]) != 1:
        raise DataLoadError("Compare multiple rolling candidates with one fixed candidate")
    for key in (
        "project_id", "strategy_id", "base_source_sha256", "settings", "validation_source_sha256",
        "data_manifest_id", "recipe_version", "environment",
    ):
        if left[key] != right[key]:
            raise DataLoadError(f"Cannot compare experiments with different {key}")
    windows = left["walk_forward"]["folds"]
    if windows != right["walk_forward"]["folds"]:
        raise DataLoadError("Cannot compare experiments with different fold windows")
    baseline = fixed["candidates"][0]
    fixed_hash = right["candidate_source_sha256"][baseline["candidate_id"]]
    if fixed_hash not in left["candidate_source_sha256"].values():
        raise DataLoadError("The fixed strategy must match a frozen rolling candidate")

    execution = _execution_defaults(fixed, baseline, repository)
    for candidate in rolling["candidates"]:
        if _execution_defaults(rolling, candidate, repository) != execution:
            raise DataLoadError("Cannot compare candidates with different execution settings")

    reports = [walk_forward_results(record, repository.path) for record in (rolling, fixed)]
    for report in reports:
        if report["compounded_return"] is None:
            raise DataLoadError(f"Missing, incomplete or unreliable results for {report['experiment_id']}")
    adaptive, control = reports
    dates = [(row["fold_index"], row["date"]) for row in adaptive["returns"]]
    if dates != [(row["fold_index"], row["date"]) for row in control["returns"]]:
        raise DataLoadError("Held-out observation dates differ between experiments")
    if len(set(dates)) != len(dates):
        raise DataLoadError("Duplicate held-out observation dates")

    candidates = {item["candidate_id"]: item["parameters"] for item in rolling["candidates"]}
    folds = []
    selections = rolling["execution"]["selection"]["folds"]
    for selection, reference, scores in zip(adaptive["folds"], control["folds"], selections, strict=True):
        index = selection["fold_index"]
        folds.append({
            "fold_index": index, **windows[index - 1],
            "training_scores": scores["training"]["scores"],
            "shortlist": scores["training"]["shortlist"],
            "training_exclusions": scores["training"]["excluded"],
            "validation_exclusions": scores["validation"]["excluded"],
            "validation_scores": scores["validation"]["scores"],
            "candidate_id": selection["candidate_id"], "parameters": candidates[selection["candidate_id"]],
            "rolling_result_id": selection["result_id"], "fixed_result_id": reference["result_id"],
            "observations": selection["return_count"], "rolling_return": 1.0, "fixed_return": 1.0,
        })
    for a, b in zip(adaptive["returns"], control["returns"], strict=True):
        fold = folds[a["fold_index"] - 1]
        fold["rolling_return"] *= 1 + a["strategy"]
        fold["fixed_return"] *= 1 + b["strategy"]
    for fold in folds:
        fold["rolling_return"] -= 1
        fold["fixed_return"] -= 1
        fold["difference"] = fold["rolling_return"] - fold["fixed_return"]
        if not math.isfinite(fold["difference"]):
            raise DataLoadError(f"Non-finite return difference for fold {fold['fold_index']}")
    difference = adaptive["compounded_return"] - control["compounded_return"]
    if not math.isfinite(difference):
        raise DataLoadError("Non-finite compounded return difference")
    with closing(ResultStore(repository.path)) as store:
        for fold in folds:
            for side in ("rolling", "fixed"):
                fold[side + "_activity"] = _trading_activity(store, fold[side + "_result_id"])
    return {
        "rolling_id": rolling["id"], "fixed_id": fixed["id"],
        "candidates": candidates, "execution_defaults": execution,
        "selection_metric": left["selection_metric"], "selection_direction": left["selection_direction"],
        "data_manifest_id": left["data_manifest_id"], "fixed_parameters": baseline["parameters"],
        "rolling_return": adaptive["compounded_return"], "fixed_return": control["compounded_return"],
        "difference": difference,
        "wins": sum(f["difference"] > 0 for f in folds), "folds": folds,
        **paired_diagnostics(adaptive["returns"], control["returns"], folds),
        "out_of_sample_verified": False,
    }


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

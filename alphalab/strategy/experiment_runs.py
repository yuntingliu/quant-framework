"""Transactional experiment progression over the existing backtest job table."""

import json
import math
from uuid import uuid4


class ExperimentRuns:
    def cancel_experiment(self, experiment_id: str) -> dict:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            experiment = self.get_experiment(experiment_id)
            if experiment is None:
                raise KeyError(experiment_id)
            execution = experiment["execution"]
            if execution and execution["status"] not in {"running", "cancelling"}:
                return experiment
            self._conn.execute(
                "INSERT OR IGNORE INTO experiment_execution(experiment_id, status) VALUES (?, 'running')",
                (experiment_id,),
            )
            self._request_experiment_stop(experiment_id, "EXPERIMENT_CANCELLED", "Cancellation requested")
        self.advance_experiment(experiment_id)
        return self.get_experiment(experiment_id)

    def _request_experiment_stop(self, experiment_id: str, code: str, reason: str) -> None:
        self._conn.execute(
            "UPDATE experiment_execution SET status = 'cancelling', error = ? WHERE experiment_id = ? AND status = 'running'",
            (reason, experiment_id),
        )
        self._conn.execute(
            """UPDATE backtest_jobs SET status = 'interrupted', error_code = ?,
               error_summary = ?, finished_at = datetime('now') WHERE status = 'queued' AND id IN
               (SELECT job_id FROM experiment_trials WHERE experiment_id = ?)""", (code, reason, experiment_id),
        )
        self._conn.execute(
            """UPDATE experiment_trials SET status = 'cancelled', error = ?
               WHERE experiment_id = ? AND (status = 'planned' OR job_id IN
               (SELECT id FROM backtest_jobs WHERE error_code = ?))""", (reason, experiment_id, code),
        )

    def start_experiment(self, experiment_id: str) -> dict:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            experiment = self.get_experiment(experiment_id)
            if experiment is None:
                raise KeyError(experiment_id)
            if experiment["execution"] is not None:
                return experiment
            if experiment["protocol"].get("training") is not None:
                raise ValueError("training/fitting is not implemented; use fixed parameter candidates")
            self._conn.execute(
                "INSERT OR IGNORE INTO experiment_execution(experiment_id, status) VALUES (?, 'running')",
                (experiment_id,),
            )
        return self.get_experiment(experiment_id)

    def advance_experiment(
        self, experiment_id: str, *, orphaned_job_id: str | None = None, recovered_result: dict | None = None,
    ) -> str | None:
        """Reconcile completed jobs and return the sole job to execute or wait for."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            experiment = self.get_experiment(experiment_id)
            if experiment is None:
                raise KeyError(experiment_id)
            execution = experiment["execution"]
            if execution is None or execution["status"] not in {"running", "cancelling"}:
                return None
            protocol = experiment["protocol"]
            budget = protocol.get("max_runtime_seconds")
            if execution["status"] == "running" and budget is not None:
                elapsed = self._conn.execute(
                    "SELECT CAST(strftime('%s', 'now') AS INTEGER) - CAST(strftime('%s', ?) AS INTEGER)",
                    (execution["started_at"],),
                ).fetchone()[0]
                if elapsed >= budget:
                    self._request_experiment_stop(experiment_id, "EXPERIMENT_TIME_BUDGET_EXHAUSTED", "Runtime budget exhausted")
                    experiment = self.get_experiment(experiment_id)
                    execution = experiment["execution"]
            if orphaned_job_id is not None:
                if execution["status"] != "cancelling":
                    return None
                self._recover_orphaned_trial(experiment_id, orphaned_job_id, recovered_result)
            for trial in experiment["trials"]:
                if trial["status"] not in {"queued", "running"}:
                    continue
                job = self._conn.execute("SELECT * FROM backtest_jobs WHERE id = ?", (trial["job_id"],)).fetchone()
                if job is None:
                    self._finish_experiment(experiment_id, "failed", "linked backtest job is missing")
                    return None
                self._conn.execute(
                    "UPDATE experiment_trials SET status = ?, result_id = ?, error = ? WHERE id = ?",
                    (job["status"], job["result_id"], job["error_summary"] or job["error"], trial["id"]),
                )
                if job["status"] in {"queued", "running"}:
                    return job["id"]
            experiment = self.get_experiment(experiment_id)
            if execution["status"] == "cancelling":
                self._conn.execute(
                    "UPDATE experiment_execution SET status = 'cancelled', finished_at = datetime('now') WHERE experiment_id = ? AND status = 'cancelling'",
                    (experiment_id,),
                )
                return None
            if protocol.get("walk_forward"):
                pending = self._next_walk_forward_trial(experiment)
            else:
                pending = self._next_single_window_trial(experiment)
            if pending is None:
                return None
            attempted = sum(trial["job_id"] is not None for trial in experiment["trials"])
            if attempted >= protocol["max_trials"]:
                self._finish_experiment(experiment_id, "failed", "trial budget exhausted")
                return None
            candidate = next(item for item in experiment["candidates"] if item["candidate_id"] == pending["candidate_id"])
            request = {
                "project_id": protocol["project_id"], "strategy_id": protocol["strategy_id"],
                "strategy_name": protocol["strategy_id"], "revision": candidate["revision"],
                "validation_revision": protocol["validation_revision"], "settings": protocol["settings"],
                "profile": "runtime", "start_date": pending["start_date"], "end_date": pending["end_date"],
                "batch_id": experiment_id,
            }
            if protocol["data_snapshot_status"] == "pinned":
                request["data_manifest_id"] = protocol["data_manifest_id"]
                request["recipe_version"] = protocol["recipe_version"]
                if "candidate_source_sha256" in protocol:
                    request["experiment_source_pins"] = {
                        "strategy": protocol["candidate_source_sha256"][candidate["candidate_id"]],
                        "validation": protocol["validation_source_sha256"],
                    }
            job_id = pending["id"]
            self._conn.execute(
                "INSERT INTO backtest_jobs(id, status, request_json, message) VALUES (?, 'queued', ?, 'Experiment trial')",
                (job_id, json.dumps(request, allow_nan=False)),
            )
            self._conn.execute(
                "UPDATE experiment_trials SET job_id = ?, status = 'queued' WHERE id = ?",
                (job_id, pending["id"]),
            )
            return job_id

    def _recover_orphaned_trial(self, experiment_id: str, job_id: str, result: dict | None) -> None:
        if result is None:
            status, code, message = "interrupted", "EXPERIMENT_WORKER_INTERRUPTED", "Worker exited before saving a result"
        else:
            status, code, message = "succeeded", None, "Recovered committed backtest"
        self._conn.execute(
            """UPDATE backtest_jobs SET status=?, error_code=?, error_summary=?, message=?,
               result_id=?, result_json=?, finished_at=datetime('now')
               WHERE id=? AND status='running' AND id IN
               (SELECT job_id FROM experiment_trials WHERE experiment_id=?)""",
            (status, code, message if code else None, message, job_id if result is not None else None,
             json.dumps(result) if result is not None else None, job_id, experiment_id),
        )

    def _plan_trial(self, experiment_id, candidate_id, stage, window, fold_index=None):
        trial = {
            "id": uuid4().hex, "candidate_id": candidate_id, "stage": stage,
            "start_date": window["start"], "end_date": window["end"], "fold_index": fold_index,
        }
        self._conn.execute(
            """INSERT INTO experiment_trials
               (experiment_id, id, candidate_id, stage, start_date, end_date, fold_index)
               VALUES (:experiment_id, :id, :candidate_id, :stage, :start_date, :end_date, :fold_index)""",
            {"experiment_id": experiment_id, **trial},
        )
        return trial

    def _save_selection(self, experiment_id, selection):
        self._conn.execute(
            "UPDATE experiment_execution SET selection_json = ? WHERE experiment_id = ?",
            (json.dumps(selection, allow_nan=False), experiment_id),
        )

    def _next_single_window_trial(self, experiment):
        experiment_id = experiment["id"]
        trials = experiment["trials"]
        for trial in trials:
            if trial["status"] == "planned":
                return trial
            if trial["stage"] == "test":
                status = "succeeded" if trial["status"] == "succeeded" else "failed"
                self._finish_experiment(experiment_id, status, trial["error"])
                return None
        protocol = experiment["protocol"]
        selection = self._validation_winner(experiment, trials)
        self._save_selection(experiment_id, selection)
        if selection["candidate_id"] is None:
            self._finish_experiment(experiment_id, "failed", "no eligible validation candidate")
            return None
        return self._plan_trial(experiment_id, selection["candidate_id"], "test", protocol["test"])

    def _next_walk_forward_trial(self, experiment):
        experiment_id = experiment["id"]
        protocol = experiment["protocol"]
        walk = protocol["walk_forward"]
        selection = experiment["execution"]["selection"] or {"folds": []}
        records = selection["folds"]
        by_fold = {}
        for trial in experiment["trials"]:
            by_fold.setdefault(trial["fold_index"], []).append(trial)

        failures = []
        for index, window in enumerate(walk["folds"], 1):
            trials = by_fold[index]
            pending = next((trial for trial in trials if trial["status"] == "planned"), None)
            if pending is not None:
                return pending
            if len(records) < index:
                training, ranked = self._rank_candidates(experiment, trials, "training")
                training["shortlist"] = ranked[:walk["train_top_k"]]
                records.append({"fold_index": index, "training": training, "validation": None})
                self._save_selection(experiment_id, selection)
                validation_trials = [
                    self._plan_trial(experiment_id, key, "validation", window["validation"], index)
                    for key in training["shortlist"]
                ]
                if validation_trials:
                    return validation_trials[0]
            record = records[index - 1]
            if not record["training"]["shortlist"]:
                failures.append(f"fold {index}: no eligible training candidate")
                continue
            if record["validation"] is None:
                validation = self._validation_winner(experiment, trials)
                record["validation"] = validation
                self._save_selection(experiment_id, selection)
                if validation["candidate_id"] is not None:
                    return self._plan_trial(experiment_id, validation["candidate_id"], "test", window["test"], index)
            if record["validation"]["candidate_id"] is None:
                failures.append(f"fold {index}: no eligible validation candidate")
                continue
            held_out = next(trial for trial in trials if trial["stage"] == "test")
            if held_out["status"] != "succeeded":
                failures.append(f"fold {index}: test {held_out['status']}")
        self._finish_experiment(experiment_id, "failed" if failures else "succeeded", "; ".join(failures) or None)
        return None

    def _validation_winner(self, experiment, trials):
        selection, ranked = self._rank_candidates(experiment, trials, "validation")
        return {**selection, "candidate_id": ranked[0] if ranked else None}

    def _rank_candidates(self, experiment, trials, stage):
        protocol = experiment["protocol"]
        scores, excluded = {}, {}
        for trial in trials:
            if trial["stage"] != stage:
                continue
            candidate_id = trial["candidate_id"]
            if trial["status"] != "succeeded":
                excluded[candidate_id] = trial["error"] or trial["status"]
                continue
            job = self._conn.execute("SELECT result_json FROM backtest_jobs WHERE id = ?", (trial["job_id"],)).fetchone()
            result = json.loads(job["result_json"] or "{}")
            score = result.get("metrics", {}).get(protocol["selection_metric"])
            reasons = result.get("research_invalid_reasons")
            research_ok = not reasons
            if protocol.get("walk_forward"):
                research_ok = reasons == [] and result.get("research_valid") is True
            if result.get("execution_reliable") is not True or not research_ok:
                excluded[candidate_id] = "execution or research evidence is invalid or unassessed"
            elif isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
                excluded[candidate_id] = "selection metric is missing or non-finite"
            else:
                scores[candidate_id] = score
        # Validation trials can be inserted in training-rank order. Ties always use the frozen candidate order.
        ranked = [c["candidate_id"] for c in experiment["candidates"] if c["candidate_id"] in scores]
        ranked.sort(key=scores.__getitem__, reverse=protocol["selection_direction"] == "maximize")
        return {"metric": protocol["selection_metric"], "scores": scores, "excluded": excluded}, ranked

    def fail_experiment(self, experiment_id: str, error: str) -> None:
        with self._lock, self._conn:
            self._finish_experiment(experiment_id, "failed", error)

    def _finish_experiment(self, experiment_id: str, status: str, error: str | None) -> None:
        self._conn.execute(
            "UPDATE experiment_execution SET status = ?, error = ?, finished_at = datetime('now') WHERE experiment_id = ? AND status = 'running'",
            (status, error, experiment_id),
        )

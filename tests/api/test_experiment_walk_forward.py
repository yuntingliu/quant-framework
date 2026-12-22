from contextlib import closing
from copy import deepcopy

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from alphalab import ResultStore, SnapshotStore, StrategyRepository
from alphalab.validation.repository import ValidationRepository
from apps.api.routers import experiments


@pytest.fixture
def workbench(tmp_path, monkeypatch):
    path = tmp_path / "experiments.db"
    snapshots = SnapshotStore(tmp_path / "runtime")
    monkeypatch.setattr("alphalab.strategy.repository.SnapshotStore", lambda: snapshots)
    monkeypatch.setattr(experiments, "StrategyRepository", lambda: StrategyRepository(path))
    app = FastAPI()
    app.include_router(experiments.router)
    with closing(StrategyRepository(path)) as repo, closing(ResultStore(path)) as jobs, TestClient(app) as client:
        project_id = "walk-forward"
        repo.clone_project("sdk-v1-default", project_id)
        with closing(ValidationRepository(path)) as validation:
            validation.get_or_create(project_id)
        spec = {
            "project_id": project_id, "base_revision": 1, "validation_revision": 1,
            "candidates": [{"momentum_20d": {"window": n}} for n in [10, 20, 30]],
            "data_manifest_id": snapshots.capture()["id"], "max_trials": 12,
            "walk_forward": {"train_top_k": 2, "folds": [
                {"training": {"start": "2023-01-01", "end": "2023-12-31"},
                 "validation": {"start": "2024-01-01", "end": "2024-03-31"},
                 "test": {"start": "2024-04-01", "end": "2024-06-30"}},
                {"training": {"start": "2023-07-01", "end": "2024-06-30"},
                 "validation": {"start": "2024-07-01", "end": "2024-09-30"},
                 "test": {"start": "2024-10-01", "end": "2024-12-31"}},
            ]},
        }
        yield repo, jobs, client, spec


def test_calendar_preview_is_reusable_and_never_starts_trials(workbench):
    repo, _, client, spec = workbench
    path = "/api/experiments/walk-forward-plan"
    calendar = {
        "start": "2023-12-01", "end": "2024-05-30", "training_months": 2,
        "validation_months": 1, "test_months": 1, "step_months": 1,
        "candidate_count": 3, "train_top_k": 2,
    }
    response = client.post(path, json=calendar)
    assert response.status_code == 200, response.text
    plan = response.json()
    first, second = plan["walk_forward"]["folds"]
    assert first["training"] == {"start": "2023-12-01", "end": "2024-01-31"}
    assert first["validation"] == {"start": "2024-02-01", "end": "2024-02-29"}
    assert first["test"] == second["validation"]
    assert second["test"] == {"start": "2024-04-01", "end": "2024-04-30"}
    assert plan["max_trials"] == 12
    for change in [
        {"start": "2023-12-02"}, {"training_months": True}, {"step_months": 0},
        {"end": "2024-04-29"}, {"test_months": 2}, {"train_top_k": 4}, {"end": "2100-01-01"},
    ]:
        assert client.post(path, json={**calendar, **change}).status_code == 422
    assert repo.list_experiments(spec["project_id"]) == []
    recorded = repo.create_experiment({**spec, **plan})
    assert recorded["protocol"]["walk_forward"] == plan["walk_forward"]
    assert recorded["execution"] is None


def test_api_rejects_invalid_walk_forward_before_recording(workbench):
    repo, _, client, spec = workbench
    folds = spec["walk_forward"]["folds"]
    held_out_overlap = {**folds[1], "training": {"start": "2023-02-01", "end": "2024-02-29"},
                        "validation": {"start": "2024-03-01", "end": "2024-04-30"},
                        "test": {"start": "2024-05-01", "end": "2024-07-31"}}
    changes = [
        {"data_manifest_id": None}, {"test": folds[0]["test"]}, {"max_trials": 11},
        {"walk_forward": {"train_top_k": 4, "folds": folds}},
        {"walk_forward": {"train_top_k": 0, "folds": folds}},
        {"walk_forward": {"train_top_k": 2, "folds": [folds[0]]}},
        {"walk_forward": {"train_top_k": 2, "folds": list(reversed(folds))}},
        {"walk_forward": {"train_top_k": 2, "folds": [folds[0], held_out_overlap]}},
    ]
    for earlier, later in [("training", "validation"), ("validation", "test")]:
        touching = deepcopy(spec["walk_forward"])
        touching["folds"][0][earlier]["end"] = folds[0][later]["start"]
        changes.append({"walk_forward": touching})
    for change in changes:
        response = client.post("/api/experiments", json={**spec, **change, "confirm_python_execution": True})
        assert response.status_code == 422, (change, response.text)
    assert repo.list_experiments(spec["project_id"]) == []
    assert client.get("/api/experiments/unknown/walk-forward-results").status_code == 404
    single_window = dict(spec)
    single_window.pop("walk_forward")
    legacy = repo.create_experiment({**single_window, "validation": folds[0]["validation"], "test": folds[0]["test"]})
    assert client.get(f"/api/experiments/{legacy['id']}/walk-forward-results").status_code == 409


# Different optima and ties exercise the fold-local shortlist and candidate-order tie break.
SCORES = {
    (1, "training"): {"1": 3, "2": 2, "3": 1},
    (1, "validation"): {"1": 0, "2": 30},
    (1, "test"): {"2": -10000},
    (2, "training"): {"1": 11, "2": 11, "3": 20},
    (2, "validation"): {"3": 10, "1": 10},
    (2, "test"): {"1": 10000},
}


def finish_next(repo, jobs, experiment_id, spec, *, fail_stage=None, unreliable_fold=None):
    job_id = repo.advance_experiment(experiment_id)
    if job_id is None:
        return None
    record = repo.get_experiment(experiment_id)
    trial, = [t for t in record["trials"] if t["status"] in {"queued", "running"}]
    fold, stage, candidate = trial["fold_index"], trial["stage"], trial["candidate_id"]
    assert trial["job_id"] == job_id
    request = jobs.get_backtest_job(job_id)["request"]
    window = spec["walk_forward"]["folds"][fold - 1][stage]
    assert (request["start_date"], request["end_date"]) == (window["start"], window["end"])
    assert request["data_manifest_id"] == spec["data_manifest_id"]
    assert jobs.claim_backtest_job(job_id)
    if fold == 1 and stage == fail_stage:
        jobs.update_backtest_job(job_id, status="failed", error_summary="fixture failure")
    else:
        score = SCORES[fold, stage][candidate]
        metrics = {"sharpe": score}
        returns = pd.Series([0.01], index=pd.to_datetime([window["end"]]))
        benchmark = pd.Series([0.002], index=returns.index)
        jobs.save_backtest(returns, metrics, benchmark=benchmark, backtest_id=job_id)
        jobs.update_backtest_job(job_id, status="succeeded", result_id=job_id, result={
            "metrics": metrics, "execution_reliable": not (fold == unreliable_fold and stage == "test"),
            "research_valid": True, "research_invalid_reasons": [], "counts": {"return_rows": len(returns)},
        })
    return fold, stage


def test_walk_forward_is_chronological_and_replays_with_fresh_jobs(workbench):
    repo, jobs, client, spec = workbench
    response = client.post("/api/experiments", json={**spec, "confirm_python_execution": True})
    assert response.status_code == 201, response.text
    original = response.json()
    identity = original["id"]
    report_path = f"/api/experiments/{identity}/walk-forward-results"
    pending = client.get(report_path).json()
    assert pending["status"] == "recorded" and pending["returns"] == []
    assert not pending["complete"] and pending["compounded_return"] is None
    assert original["protocol"]["walk_forward"] == spec["walk_forward"]
    assert len(original["trials"]) == 6
    assert all(t["stage"] == "training" and t["job_id"] is None for t in original["trials"])
    repo.start_experiment(identity)
    assert finish_next(repo, jobs, identity, spec) == (1, "training")
    queued = repo.advance_experiment(identity)
    with closing(StrategyRepository(repo.path)) as reopened:
        reopened.start_experiment(identity)
        assert reopened.advance_experiment(identity) == queued
        stages = [(1, "training")]
        while (stage := finish_next(reopened, jobs, identity, spec)) is not None:
            stages.append(stage)
    assert stages == [(fold, stage) for fold in (1, 2) for stage in
                      ("training", "training", "training", "validation", "validation", "test")]
    done = repo.get_experiment(identity)
    assert done["execution"]["status"] == "succeeded"
    folds = done["execution"]["selection"]["folds"]
    assert [fold["fold_index"] for fold in folds] == [1, 2]
    assert [fold["training"]["shortlist"] for fold in folds] == [["1", "2"], ["3", "1"]]
    assert [fold["validation"]["candidate_id"] for fold in folds] == ["2", "1"]
    for fold in folds:
        for stage in ("training", "validation"):
            assert fold[stage]["scores"] == SCORES[fold["fold_index"], stage]
    assert done["execution"]["out_of_sample_verified"] is False
    report = client.get(report_path).json()
    assert report["experiment_id"] == identity and report["status"] == "succeeded"
    assert report["complete"] and report["compounded_return"] == pytest.approx(0.0201)
    assert report["out_of_sample_verified"] is False
    tests = [t for t in done["trials"] if t["stage"] == "test"]
    assert [(f["fold_index"], f["candidate_id"], f["trial_id"], f["result_id"]) for f in report["folds"]] == [
        (t["fold_index"], t["candidate_id"], t["id"], t["result_id"]) for t in tests
    ]
    assert report["returns"] == [
        {"fold_index": t["fold_index"], "date": t["end_date"], "strategy": 0.01, "benchmark": 0.002} for t in tests
    ]
    replay = repo.replay_experiment(identity)
    assert replay["protocol"] == done["protocol"] and replay["replay_of"] == identity
    repo.start_experiment(replay["id"])
    for stage in stages:
        assert finish_next(repo, jobs, replay["id"], spec) == stage
    assert repo.advance_experiment(replay["id"]) is None
    repeated = repo.get_experiment(replay["id"])
    assert repeated["execution"]["selection"] == done["execution"]["selection"]
    assert {t["job_id"] for t in repeated["trials"]}.isdisjoint(t["job_id"] for t in done["trials"])
    assert repo.get_experiment(identity) == done


def test_damaged_held_out_returns_identify_the_fold(workbench):
    repo, jobs, client, spec = workbench
    identity = repo.create_experiment(spec)["id"]
    repo.start_experiment(identity)
    while finish_next(repo, jobs, identity, spec) is not None:
        pass
    first_test = next(t for t in repo.get_experiment(identity)["trials"] if t["stage"] == "test")
    path = f"/api/experiments/{identity}/walk-forward-results"
    with repo._conn:
        repo._conn.execute("UPDATE backtest_returns SET date='invalid' WHERE backtest_id=?", (first_test["result_id"],))
    invalid = client.get(path)
    assert invalid.status_code == 409 and "fold 1" in invalid.json()["detail"]
    with repo._conn:
        repo._conn.execute("DELETE FROM backtest_returns WHERE backtest_id=?", (first_test["result_id"],))
    truncated = client.get(path)
    assert truncated.status_code == 409 and "fold 1: expected 1, found 0" in truncated.json()["detail"]


def test_paired_comparison_matches_dates_and_compounds_only_test_returns(workbench, monkeypatch):
    repo, jobs, client, spec = workbench
    rolling = repo.create_experiment(spec)
    fixed_spec = {
        **spec, "candidates": [spec["candidates"][0]],
        "walk_forward": {**spec["walk_forward"], "train_top_k": 1},
    }
    fixed = repo.create_experiment(fixed_spec)
    path = f"/api/experiments/{rolling['id']}/walk-forward-comparison"
    query = {"fixed_id": fixed["id"]}
    assert client.get(path, params={"fixed_id": "absent"}).status_code == 404
    assert client.get(path, params=query).status_code == 409
    monkeypatch.setitem(SCORES[1, "test"], "1", -10)
    for record in (rolling, fixed):
        repo.start_experiment(record["id"])
        while finish_next(repo, jobs, record["id"], spec):
            pass
    first_test = next(t for t in repo.get_experiment(fixed["id"])["trials"] if t["stage"] == "test")
    with repo._conn:
        repo._conn.execute("UPDATE backtest_returns SET strategy=-0.02 WHERE backtest_id=?",
                           (first_test["result_id"],))
    response = client.get(path, params=query)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["rolling_return"] == pytest.approx(1.01**2 - 1)
    assert report["fixed_return"] == pytest.approx(0.98 * 1.01 - 1)
    assert report["difference"] == pytest.approx(0.03 * 1.01)
    assert report["wins"] == 1
    assert report["ties"] == 1 and report["switches"] == 1
    assert report["best_relative_fold"] == 1
    assert report["difference_without_best"] == pytest.approx(0)
    assert report["risk"]["fixed"]["max_drawdown"] == pytest.approx(-0.02)
    assert report["risk"]["fixed"]["trough_date"] == "2024-06-30"
    assert report["risk"]["rolling"]["max_drawdown"] == 0
    assert report["mean_daily_gap_interval_95"] == {"lower": None, "upper": None}
    assert report["daily"][-1]["fixed_nav"] == pytest.approx(0.98 * 1.01)
    assert report["folds"][0]["shortlist"] == ["1", "2"]
    assert report["folds"][0]["training_scores"] == SCORES[1, "training"]
    assert report["folds"][0]["fixed_activity"] is None
    assert report["out_of_sample_verified"] is False
    assert [fold["parameters"] for fold in report["folds"]] == spec["candidates"][1::-1]
    assert report["folds"][0]["fixed_result_id"] == first_test["result_id"]
    with repo._conn:
        repo._conn.execute("UPDATE backtest_returns SET date='2024-06-28' WHERE backtest_id=?",
                           (first_test["result_id"],))
    mismatch = client.get(path, params=query)
    assert mismatch.status_code == 409 and "dates differ" in mismatch.json()["detail"]


def test_comparison_rejects_different_costs_and_snapshots(workbench):
    repo, _, client, spec = workbench
    rolling = repo.create_experiment({
        **spec, "candidates": [{}, {"next_open": {"commission_rate": 0.005}}],
    })
    fixed = repo.create_experiment({
        **spec, "candidates": [{}], "walk_forward": {**spec["walk_forward"], "train_top_k": 1},
    })
    path = f"/api/experiments/{rolling['id']}/walk-forward-comparison"
    response = client.get(path, params={"fixed_id": fixed["id"]})
    assert response.status_code == 409 and "execution settings" in response.json()["detail"]
    fixed["protocol"]["data_manifest_id"] = "f" * 64
    with pytest.raises(experiments.DataLoadError, match="data_manifest_id"):
        experiments.experiment_service.compare_walk_forward(rolling, fixed, repo)


@pytest.mark.parametrize("assessment", [
    {"research_invalid_reasons": []},
    {"research_valid": False, "research_invalid_reasons": []},
    {"research_valid": None, "research_invalid_reasons": []},
    {"research_valid": True},
    {"research_valid": True, "research_invalid_reasons": {}},
])
def test_unassessed_training_result_cannot_enter_shortlist(workbench, assessment):
    repo, jobs, _, spec = workbench
    identity = repo.create_experiment(spec)["id"]
    repo.start_experiment(identity)
    assert finish_next(repo, jobs, identity, spec) == (1, "training")
    first_job = repo.get_experiment(identity)["trials"][0]["job_id"]
    jobs.update_backtest_job(first_job, result={
        "metrics": {"sharpe": 10000}, "execution_reliable": True, **assessment,
    })
    for _ in range(2):
        assert finish_next(repo, jobs, identity, spec) == (1, "training")
    assert repo.advance_experiment(identity)
    training = repo.get_experiment(identity)["execution"]["selection"]["folds"][0]["training"]
    assert training["shortlist"] == ["2", "3"]
    assert "1" in training["excluded"] and "1" not in training["scores"]


@pytest.mark.parametrize("fail_stage", ["training", "validation", "test"])
def test_failed_fold_preserves_attempts_and_later_fold_runs(workbench, fail_stage):
    repo, jobs, client, spec = workbench
    experiment_id = repo.create_experiment(spec)["id"]
    repo.start_experiment(experiment_id)
    while finish_next(repo, jobs, experiment_id, spec, fail_stage=fail_stage):
        pass
    record = repo.get_experiment(experiment_id)
    assert record["execution"]["status"] == "failed"
    first = [t for t in record["trials"] if t["fold_index"] == 1]
    failures = [t for t in first if t["stage"] == fail_stage]
    assert failures and all(t["status"] == "failed" and t["error"] == "fixture failure" for t in failures)
    if fail_stage != "test":
        assert all(t["stage"] != "test" for t in first)
    later = [t for t in record["trials"] if t["fold_index"] == 2]
    assert len(later) == 6 and all(t["status"] == "succeeded" for t in later)
    assert [t["candidate_id"] for t in later if t["stage"] == "test"] == ["1"]
    report = client.get(f"/api/experiments/{experiment_id}/walk-forward-results").json()
    assert [f["fold_index"] for f in report["folds"]] == [1, 2]
    assert not report["complete"] and report["compounded_return"] is None
    assert [r["fold_index"] for r in report["returns"]] == [2]


def test_unreliable_held_out_job_with_observations_suppresses_aggregate(workbench):
    repo, jobs, client, spec = workbench
    identity = repo.create_experiment(spec)["id"]
    repo.start_experiment(identity)
    for _ in range(spec["max_trials"]):
        assert finish_next(repo, jobs, identity, spec, unreliable_fold=1)
    assert repo.advance_experiment(identity) is None
    report = client.get(f"/api/experiments/{identity}/walk-forward-results").json()
    assert report["complete"] and report["compounded_return"] is None
    assert [r["fold_index"] for r in report["returns"]] == [1, 2]


@pytest.mark.parametrize("stop", ["cancel", "budget"])
def test_stopping_between_folds_keeps_completed_fold(workbench, stop):
    repo, jobs, _, spec = workbench
    identity = repo.create_experiment({**spec, "max_runtime_seconds": 60})["id"]
    repo.start_experiment(identity)
    for _ in range(6):
        assert finish_next(repo, jobs, identity, spec)[0] == 1
    job = repo.advance_experiment(identity)
    if stop == "cancel":
        repo.cancel_experiment(identity)
    else:
        with repo._conn:
            repo._conn.execute("UPDATE experiment_execution SET started_at=datetime('now', '-61 seconds') "
                               "WHERE experiment_id=?", (identity,))
        assert not jobs.claim_backtest_job(job)
    with closing(StrategyRepository(repo.path)) as reopened:
        assert reopened.advance_experiment(identity) is None
        record = reopened.get_experiment(identity)
    assert record["execution"]["status"] == "cancelled"
    assert not jobs.claim_backtest_job(job)
    assert all(t["status"] == "succeeded" for t in record["trials"] if t["fold_index"] == 1)
    remaining = [t for t in record["trials"] if t["fold_index"] == 2]
    assert [t["job_id"] for t in remaining if t["job_id"]] == [job]
    assert all(t["status"] == "cancelled" for t in remaining)

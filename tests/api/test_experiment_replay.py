import json
from contextlib import closing

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from alphalab import SnapshotStore, StrategyRepository
from alphalab.validation.repository import ValidationRepository
from apps.api.routers import experiments


@pytest.fixture
def replay_api(tmp_path, monkeypatch):
    path = tmp_path / "experiments.db"
    snapshots = SnapshotStore(tmp_path / "runtime")
    manifest_id = snapshots.capture()["id"]
    monkeypatch.setattr("alphalab.strategy.repository.SnapshotStore", lambda: snapshots)
    monkeypatch.setattr(experiments, "StrategyRepository", lambda: StrategyRepository(path))
    app = FastAPI()
    app.include_router(experiments.router)
    with closing(StrategyRepository(path)) as repository, TestClient(app) as client:
        project = "replay-project"
        repository.clone_project("sdk-v1-default", project)
        with closing(ValidationRepository(path)) as validation:
            validation.get_or_create(project)
        spec = {
            "project_id": project, "base_revision": 1, "validation_revision": 1,
            "candidates": [{}], "max_trials": 2, "data_manifest_id": manifest_id,
            "validation": {"start": "2024-01-01", "end": "2024-12-31"},
            "test": {"start": "2025-01-01", "end": "2025-12-31"},
        }
        yield client, repository, spec


def test_api_replay_creates_independent_record_and_requires_explicit_run(replay_api):
    client, repository, spec = replay_api
    repository.create_strategy(spec["project_id"], "alternate", name="Alternate")
    spec = {**spec, "strategy_id": "alternate", "candidates": [{"momentum_20d": {"window": 12}}]}
    source_id = repository.create_experiment(spec)["id"]
    route = f"/api/experiments/{source_id}/replay"
    assert client.post("/api/experiments/unknown/replay").status_code == 404
    assert client.post(route).status_code == 409
    repository.start_experiment(source_id)
    assert client.post(route).status_code == 409
    original = repository.cancel_experiment(source_id)
    assert original["execution"]["status"] == "cancelled"
    assert client.post(route, json={"max_trials": 9}).status_code == 422
    assert len(repository.list_experiments(spec["project_id"])) == 1

    response = client.post(route)
    assert response.status_code == 201, response.text
    replay = response.json()
    assert replay["id"] != source_id and replay["replay_of"] == source_id
    assert replay["protocol"] == original["protocol"]
    assert replay["execution"] is None
    assert [row["status"] for row in replay["trials"]] == ["planned"]
    assert replay["trials"][0]["id"] != original["trials"][0]["id"]
    assert client.post(f"/api/experiments/{replay['id']}/run", json={}).status_code == 409
    assert client.get(f"/api/experiments/{replay['id']}").json() == replay
    assert repository.get_experiment(source_id) == original

    repository.cancel_experiment(replay["id"])
    again = client.post(f"/api/experiments/{replay['id']}/replay", json={})
    assert again.status_code == 201, again.text
    assert again.json()["replay_of"] == replay["id"]
    assert again.json()["protocol"] == original["protocol"]
    assert repository.delete_project(spec["project_id"])
    assert repository.get_experiment(source_id) is None
    assert repository.get_experiment(again.json()["id"]) is None


@pytest.mark.parametrize("legacy", [False, True])
def test_api_replay_rejects_unpinned_history(replay_api, legacy):
    client, repository, spec = replay_api
    source = repository.create_experiment({**spec, "data_manifest_id": None})
    if legacy:
        protocol = {**source["protocol"], "data_manifest_id": spec["data_manifest_id"],
                    "data_snapshot_status": "unverified"}
        with repository._conn:
            repository._conn.execute(
                "UPDATE research_experiments SET protocol_json=? WHERE id=?",
                (json.dumps(protocol), source["id"]),
            )
    original = repository.cancel_experiment(source["id"])
    response = client.post(f"/api/experiments/{source['id']}/replay")
    assert response.status_code == 409
    assert repository.list_experiments(spec["project_id"]) == [original]


@pytest.mark.parametrize("damage", ["candidate source", "missing manifest"])
def test_api_replay_conflicts_when_frozen_evidence_is_unavailable(replay_api, tmp_path, damage):
    client, repository, spec = replay_api
    source = repository.create_experiment({**spec, "candidates": [{"momentum_20d": {"window": 11}}]})
    original = repository.cancel_experiment(source["id"])
    if damage == "candidate source":
        revision = source["candidates"][0]["revision"]
        assert revision != spec["base_revision"]
        with repository._conn:
            repository._conn.execute(
                "UPDATE strategy_source_packages SET source='corrupt' WHERE project_id=? AND revision=?",
                (spec["project_id"], revision),
            )
    else:
        manifest = SnapshotStore(tmp_path / "runtime").manifests / f"{spec['data_manifest_id']}.json"
        manifest.unlink()
    response = client.post(f"/api/experiments/{source['id']}/replay")
    assert response.status_code == 409, response.text
    assert repository.list_experiments(spec["project_id"]) == [original]


def test_api_replay_restores_legacy_protocol_with_frozen_candidate_revisions(replay_api):
    client, repository, spec = replay_api
    original = repository.create_experiment({**spec, "candidates": [{"momentum_20d": {"window": 11}}]})
    source_id = original["id"]
    repository.cancel_experiment(source_id)
    protocol = original["protocol"]
    hashes = protocol.pop("candidate_source_sha256")
    with repository._conn:
        repository._conn.execute(
            "UPDATE research_experiments SET protocol_json=? WHERE id=?", (json.dumps(protocol), source_id),
        )
        repository._conn.execute("ALTER TABLE research_experiments DROP COLUMN replay_of")

    response = client.post(f"/api/experiments/{source_id}/replay")
    assert response.status_code == 201, response.text
    assert response.json()["replay_of"] == source_id
    assert response.json()["protocol"] == {**protocol, "candidate_source_sha256": hashes}
    source = client.get(f"/api/experiments/{source_id}").json()
    assert source["replay_of"] is None and source["protocol"] == protocol

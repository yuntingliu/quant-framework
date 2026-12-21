"""Readiness and repair endpoints: scoped reports, storage, and confirmation."""

from __future__ import annotations

import time

import pandas as pd
from fastapi.testclient import TestClient

from alphalab.dataio.repair import RepairOutcome, RepairStepOutcome
from alphalab.dataio.runtime import RuntimeStore
from apps.api.main import app
from apps.api.services import data_sync_service

SYMBOLS = ("000001.SZ", "600000.SH")


def _store(tmp_path) -> RuntimeStore:
    store = RuntimeStore(tmp_path)
    dates = pd.bdate_range("2024-01-02", "2024-01-31")
    bars = pd.DataFrame(
        [(date, symbol) for date in dates for symbol in SYMBOLS], columns=["date", "symbol"]
    )
    for column in ("open", "high", "low", "close", "raw_open", "raw_high", "raw_low", "raw_close"):
        bars[column] = 10.0
    bars["volume"] = 1000.0
    bars["amount"] = 10000.0
    store.write("rq.bars", bars)
    store.write("rq.paused", bars[["date", "symbol"]].assign(paused=False))
    return store


def _body(**overrides) -> dict:
    values = {
        "project_id": "readiness-api",
        "symbols": list(SYMBOLS),
        "start": "2024-01-02",
        "end": "2024-01-31",
        "as_of": "2024-01-31",
        "fields": {"rq.daily_factors": ["market_cap"]},
    }
    values.update(overrides)
    return values


def test_report_is_stored_with_scope_and_evidence(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(data_sync_service, "RuntimeStore", lambda: store)
    client = TestClient(app)

    response = client.post("/api/data-sync/readiness", json=_body())
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "blocked"
    assert payload["scope"]["symbols"] == list(SYMBOLS)
    assert payload["rule_version"].startswith("readiness-v1:")
    assert payload["data_version"]["aggregate"]
    assert payload["findings"][0]["evidence"]
    report_id = payload["report_id"]

    stored = client.get(f"/api/data-sync/readiness/{report_id}")
    assert stored.status_code == 200
    assert stored.json()["report_id"] == report_id
    assert stored.json()["counts"] == payload["counts"]

    history = client.get("/api/data-sync/readiness", params={"project_id": "readiness-api"})
    assert history.status_code == 200
    assert history.json()["reports"][0]["report_id"] == report_id


def test_unknown_report_and_invalid_scope_are_explicit(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(data_sync_service, "RuntimeStore", lambda: store)
    client = TestClient(app)

    assert client.get("/api/data-sync/readiness/missing").status_code == 404
    invalid = client.post("/api/data-sync/readiness", json=_body(start="2024-02-01", end="2024-01-01"))
    assert invalid.status_code == 422


def test_repair_requires_confirmation_and_runs_in_the_background(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(data_sync_service, "RuntimeStore", lambda: store)
    client = TestClient(app)
    report = client.post("/api/data-sync/readiness", json=_body()).json()
    report_id = report["report_id"]

    unconfirmed = client.post(f"/api/data-sync/readiness/{report_id}/repair")
    assert unconfirmed.status_code == 409

    def fake_execute(plan, **kwargs):
        return RepairOutcome(
            status="succeeded",
            stopped=False,
            steps=tuple(
                RepairStepOutcome(
                    step_id=step.id,
                    status="succeeded",
                    job_id="fake-job",
                    message="verified",
                    resolved=True,
                )
                for step in plan.steps
            ),
            status_before=plan.status_before,
            status_after="ready",
            message="verified",
            plan=plan.to_dict(),
        )

    monkeypatch.setattr(data_sync_service, "execute_repair", fake_execute)
    accepted = client.post(
        f"/api/data-sync/readiness/{report_id}/repair", params={"confirm_repair": True}
    )
    assert accepted.status_code == 202, accepted.text
    repair_id = accepted.json()["id"]

    record = {}
    for _ in range(100):
        record = client.get(f"/api/data-sync/repairs/{repair_id}").json()
        if record["status"] != "running":
            break
        time.sleep(0.02)

    assert record["status"] == "succeeded"
    assert record["report_id"] == report_id
    assert record["plan"]["steps"]
    assert record["result"]["steps"][0]["resolved"] is True
    assert client.get("/api/data-sync/repairs/missing").status_code == 404


def test_health_never_starts_a_readiness_scan(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(data_sync_service, "RuntimeStore", lambda: store)
    client = TestClient(app)

    response = client.get("/api/data-sync/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert store.operations.list_readiness() == []


def test_repair_requires_a_known_report(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(data_sync_service, "RuntimeStore", lambda: store)
    client = TestClient(app)

    response = client.post(
        "/api/data-sync/readiness/missing/repair", params={"confirm_repair": True}
    )
    assert response.status_code == 404

def test_repair_api_requires_an_explicit_batch_for_large_plans(tmp_path, monkeypatch):
    from alphalab.dataio.session_coverage import market_sessions

    store = RuntimeStore(tmp_path)
    monkeypatch.setattr(data_sync_service, "RuntimeStore", lambda: store)
    dates, _ = market_sessions(pd.Timestamp("2024-01-01"), pd.Timestamp("2024-12-31"))
    flags = pd.DataFrame({"date": dates, "symbol": SYMBOLS[0], "paused": False})
    bars = flags.drop(columns="paused").drop(flags.index[1:202:2])
    for name in ("open", "high", "low", "close", "raw_close", "volume", "amount"):
        bars[name] = 1.0
    store.write("rq.bars", bars)
    store.write("rq.paused", flags)
    client = TestClient(app)
    response = client.post(
        "/api/data-sync/readiness",
        json=_body(symbols=[SYMBOLS[0]], end="2024-12-31", as_of="2024-12-31", fields={}),
    )
    assert response.status_code == 200
    report = response.json()
    assert report["data_version"]["session_coverage"]["missing_keys"] == 101
    url = f"/api/data-sync/readiness/{report['report_id']}/repair"
    confirmed = {"confirm_repair": True}
    assert client.post(url, params=confirmed).status_code == 422
    assert client.post(url, params={**confirmed, "batch_index": 2}).status_code == 422
    assert not store.operations.list_repairs()
    submitted = []
    monkeypatch.setattr(data_sync_service._REPAIR_EXECUTOR, "submit", lambda *args: submitted.append(args))
    result = client.post(url, params={**confirmed, "batch_index": 1})
    assert result.status_code == 202
    [step] = result.json()["plan"]["steps"]
    assert step["start"] == step["end"] == str(dates[201].date())
    assert len(submitted) == 1
    second = client.post(url, params={**confirmed, "batch_index": 0})
    assert second.status_code == 409
    assert len(submitted) == 1
    assert store.operations.get_repair(result.json()["id"])["status"] == "running"

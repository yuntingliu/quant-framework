from __future__ import annotations

import copy

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.routers import model_providers, settings_transfer
from apps.api.services import model_provider_service as models
from apps.api.services import search_provider_service as search

KEY = "private-test-key"


def install(monkeypatch, folder, mode="local"):
    """Act as one installation: its own runtime folder, no environment fallbacks."""
    monkeypatch.setenv("ALPHALAB_RUNTIME_DIR", str(folder))
    monkeypatch.setenv("ALPHALAB_AGENT_MODE", mode)
    for name in (
        "CONEXUS_MODEL_BASE_URL",
        "CONEXUS_MODEL_ID",
        "CONEXUS_MODEL_API_KEY",
        "BRAVE_SEARCH_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    app = FastAPI()
    app.include_router(model_providers.router)
    app.include_router(settings_transfer.router)
    return TestClient(app)


def save_profile(api):
    response = api.put(
        "/api/model-providers",
        json={
            "id": "gateway",
            "name": "Gateway",
            "base_url": "https://provider.example/v1",
            "model": "tool-model",
            "api_key": KEY,
        },
    )
    assert response.status_code == 200


def test_export_endpoint_never_returns_a_key(monkeypatch, tmp_path):
    api = install(monkeypatch, tmp_path)
    save_profile(api)

    response = api.get("/api/settings/export")

    assert response.status_code == 200
    assert KEY not in response.text
    assert response.json()["models"]["profiles"][0]["has_api_key"] is True


def test_preview_then_import_on_another_installation(monkeypatch, tmp_path):
    exporter = install(monkeypatch, tmp_path / "a")
    save_profile(exporter)
    bundle = exporter.get("/api/settings/export").json()

    importer = install(monkeypatch, tmp_path / "b")
    preview = importer.post("/api/settings/import/preview", json=bundle)
    assert preview.status_code == 200
    assert preview.json()["added"] == ["gateway"]
    assert not models.settings_path().exists()  # preview wrote nothing

    applied = importer.post("/api/settings/import", json=bundle)
    assert applied.status_code == 200
    assert applied.json()["needs_key"] == ["gateway"]
    assert KEY not in applied.text
    assert models.read_settings()["profiles"][0]["api_key"] == ""


def test_invalid_import_is_rejected_without_leaking_or_changing_anything(monkeypatch, tmp_path):
    api = install(monkeypatch, tmp_path)
    save_profile(api)
    before = models.settings_path().read_bytes()
    bundle = copy.deepcopy(api.get("/api/settings/export").json())
    bundle["models"]["profiles"][0]["api_key"] = "sk-leak"

    response = api.post("/api/settings/import", json=bundle)

    assert response.status_code == 422
    assert "sk-leak" not in response.text
    assert models.settings_path().read_bytes() == before


def test_malformed_bodies_get_a_generic_error(monkeypatch, tmp_path):
    api = install(monkeypatch, tmp_path)

    for body in (
        [],
        {"version": 1},
        {"version": 1, "models": {}, "search": {}, "extra": "sk-leak"},
    ):
        response = api.post("/api/settings/import", json=body)
        assert response.status_code == 422
        assert "sk-leak" not in response.text


def test_import_and_preview_need_the_local_agent_but_export_does_not(monkeypatch, tmp_path):
    api = install(monkeypatch, tmp_path, mode="local")
    save_profile(api)
    bundle = api.get("/api/settings/export").json()

    remote = install(monkeypatch, tmp_path, mode="remote")

    assert remote.get("/api/settings/export").status_code == 200
    assert remote.post("/api/settings/import/preview", json=bundle).status_code == 409
    assert remote.post("/api/settings/import", json=bundle).status_code == 409
    assert search.settings_path().exists() is False

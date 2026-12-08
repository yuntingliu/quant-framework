
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.routers import configuration
from apps.api.services import (
    data_sync_service,
    model_provider_service,
    search_provider_service,
)


def make_client():
    app = FastAPI()
    app.include_router(configuration.router)
    return TestClient(app)


def test_configuration_status_returns_sanitized_service_summary(monkeypatch):
    monkeypatch.setattr(
        model_provider_service,
        "public_settings",
        lambda: {
            "mode": "local",
            "active_id": "gateway",
            "active_has_api_key": True,
            "profiles": [
                {
                    "id": "gateway",
                    "name": "Gateway",
                    "has_api_key": True,
                }
            ],
            "environment_configured": False,
        },
    )

    monkeypatch.setattr(
        search_provider_service,
        "public_settings",
        lambda: {
            "mode": "local",
            "provider": "openrouter",
            "configured": True,
            "model_profile_id": "gateway",
            "has_brave_api_key": False,
        },
    )

    monkeypatch.setattr(
        data_sync_service,
        "get_health",
        lambda **kwargs: {
            "rq": {
                "status": "configured",
                "installed": True,
                "configured": True,
                "ready": True,
                "missing": [],
                "connected": False,
                "connection_test_required": True,
            }
        },
    )

    response = make_client().get("/api/configuration/status")

    assert response.status_code == 200

    body = response.json()

    assert body["status"] == "ok"

    assert body["model"] == {
        "configured": True,
        "active_profile_id": "gateway",
        "profile_count": 1,
        "has_api_key": True,
        "environment_configured": False,
    }

    assert body["search"]["provider"] == "openrouter"
    assert body["search"]["configured"] is True

    assert body["data_source"]["provider"] == "rqdatac"
    assert body["data_source"]["status"] == "configured"
    assert body["data_source"]["connection_test_required"] is True

    assert "private-test-key" not in response.text
    assert '"api_key":' not in response.text
    assert "password" not in response.text


def test_configuration_status_handles_missing_configuration(monkeypatch):
    monkeypatch.setattr(
        model_provider_service,
        "public_settings",
        lambda: {
            "mode": "local",
            "active_id": None,
            "active_has_api_key": False,
            "profiles": [],
            "environment_configured": False,
        },
    )

    monkeypatch.setattr(
        search_provider_service,
        "public_settings",
        lambda: {
            "mode": "local",
            "provider": "off",
            "configured": True,
            "model_profile_id": None,
            "has_brave_api_key": False,
        },
    )

    monkeypatch.setattr(
        data_sync_service,
        "get_health",
        lambda **kwargs: {
            "rq": {
                "status": "not_configured",
                "installed": True,
                "configured": False,
                "ready": False,
                "missing": ["RQ_USER", "RQ_PASSWORD"],
                "connected": False,
                "connection_test_required": False,
            }
        },
    )

    response = make_client().get("/api/configuration/status")

    assert response.status_code == 200

    body = response.json()

    assert body["model"]["configured"] is False
    assert body["model"]["profile_count"] == 0
    assert body["model"]["has_api_key"] is False

    assert body["data_source"]["configured"] is False
    assert body["data_source"]["missing"] == [
        "RQ_USER",
        "RQ_PASSWORD",
    ]

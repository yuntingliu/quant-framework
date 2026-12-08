
"""Consolidated, credential-safe installation configuration status."""

from fastapi import APIRouter

from apps.api.services import (
    data_sync_service,
    model_provider_service,
    search_provider_service,
)

router = APIRouter(prefix="/api/configuration", tags=["configuration"])


@router.get("/status")
def configuration_status() -> dict:
    """Return a sanitized overview of configured installation services."""

    model = model_provider_service.public_settings()
    search = search_provider_service.public_settings()
    rq = data_sync_service.get_health(runtime_summary={})["rq"]

    return {
        "status": "ok",
        "model": {
            "configured": bool(
            model["active_id"] or model["environment_configured"]
            ),
            "active_profile_id": model["active_id"],
            "profile_count": len(model["profiles"]),
            "has_api_key": model["active_has_api_key"],
            "environment_configured": model["environment_configured"],
        },  
        "search": {
            "provider": search["provider"],
            "configured": search["configured"],
            "model_profile_id": search["model_profile_id"],
            "has_brave_api_key": search["has_brave_api_key"],
        },
        "data_source": {
            "provider": "rqdatac",
            "status": rq["status"],
            "installed": rq["installed"],
            "configured": rq["configured"],
            "missing": rq["missing"],
            "connection_test_required": rq["connection_test_required"],
        },
    }

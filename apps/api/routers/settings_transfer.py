from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict

from apps.api.routers.model_providers import require_local
from apps.api.services import settings_export_service as service


class BundleValidationRoute(APIRoute):

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private_handler(request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, "The file is not a valid settings export.") from None

        return private_handler


router = APIRouter(
    prefix="/api/settings",
    tags=["settings-transfer"],
    route_class=BundleValidationRoute,
)


class SettingsBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int
    models: dict
    search: dict


@router.get("/export")
def export_settings() -> dict:
    try:
        return service.export_settings()
    except (ValueError, OSError):
        raise HTTPException(503, "Settings could not be read.") from None


@router.post("/import/preview")
def preview_settings_import(bundle: SettingsBundle) -> dict:
    require_local()
    try:
        return service.preview_import(bundle.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except OSError:
        raise HTTPException(503, "Settings could not be read.") from None


@router.post("/import")
def apply_settings_import(bundle: SettingsBundle) -> dict:
    require_local()
    try:
        return service.apply_import(bundle.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except OSError:
        raise HTTPException(503, "Settings could not be saved.") from None

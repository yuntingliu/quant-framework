"""Runtime data synchronization endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from alphalab.dataio.errors import DataLoadError, MissingDataError
from alphalab.dataio.recipes import DataRecipeError
from alphalab.dataio.rq_templates import DEFAULT_RQ_SYNC_TEMPLATE_ID
from alphalab.dataio.sync import SyncRequest
from alphalab.dataio.sync_plans import TradingSchedule
from apps.api.services import data_sync_service

router = APIRouter(prefix="/api/data-sync", tags=["data-sync"])


class ValidateRequest(BaseModel):
    dataset: str | None = None
    datasets: list[str] | None = None
    start: str | None = None
    as_of: str | None = None
    fail_on_gap: bool = False


class ConnectionTestRequest(BaseModel):
    template_id: str = DEFAULT_RQ_SYNC_TEMPLATE_ID


class RecipeSourceRequest(BaseModel):
    source: str = Field(min_length=1, max_length=300_000)
    expected_source_sha256: str | None = None
    confirm_write: bool = False


class RecipeTemplateRequest(BaseModel):
    expected_source_sha256: str | None = None
    confirm_write: bool = False


class RecipeParametersRequest(BaseModel):
    start: str
    end: str
    symbols: list[str] | None = None
    expected_source_sha256: str | None = None
    confirm_write: bool = False


class CustomRecipeTemplateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=300)
    expected_source_sha256: str | None = None
    confirm_save: bool = False


class RecipeExecutionRequest(BaseModel):
    confirm_python_execution: bool = False


@router.get("/health")
def health() -> dict:
    return data_sync_service.get_health()


@router.get("/catalog")
def catalog() -> dict:
    return data_sync_service.catalog()


@router.get("/templates")
def templates() -> dict:
    return data_sync_service.templates()


@router.post("/connection-test")
def connection_test(request: ConnectionTestRequest) -> dict:
    try:
        return data_sync_service.test_connection(request.template_id)
    except (ValueError, DataLoadError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.delete("/recipe-templates/{template_id}")
def delete_recipe_template(
    template_id: str,
    confirm_delete: bool = Query(default=False),
) -> dict:
    _confirmed(confirm_delete, "Deleting a custom data recipe template requires confirmation")
    try:
        deleted = data_sync_service.delete_custom_recipe_template(template_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="data recipe template not found")
    return {"deleted": True, "id": template_id}


@router.get("/recipes/{project_id}")
def recipe_workspace(project_id: str) -> dict:
    try:
        return data_sync_service.recipe_workspace(project_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="strategy project not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put("/recipes/{project_id}")
def save_recipe(project_id: str, request: RecipeSourceRequest) -> dict:
    _confirmed(request.confirm_write, "Saving Python data recipe source requires confirmation")
    try:
        return data_sync_service.save_recipe_source(
            project_id,
            request.source,
            expected_source_sha256=request.expected_source_sha256,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, DataRecipeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/recipes/{project_id}/templates/{template_id}")
def apply_recipe_template(
    project_id: str,
    template_id: str,
    request: RecipeTemplateRequest,
) -> dict:
    _confirmed(request.confirm_write, "Replacing Python data recipe source requires confirmation")
    try:
        return data_sync_service.apply_recipe_template(
            project_id,
            template_id,
            expected_source_sha256=request.expected_source_sha256,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="data recipe template not found") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, DataRecipeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/recipes/{project_id}/parameters")
def update_recipe_parameters(
    project_id: str,
    request: RecipeParametersRequest,
) -> dict:
    _confirmed(request.confirm_write, "Writing parameters into Python source requires confirmation")
    try:
        return data_sync_service.update_recipe_parameters(
            project_id,
            start=request.start,
            end=request.end,
            symbols=request.symbols,
            expected_source_sha256=request.expected_source_sha256,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="data recipe draft not found") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, DataRecipeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/recipes/{project_id}/templates")
def save_custom_recipe_template(
    project_id: str,
    request: CustomRecipeTemplateRequest,
) -> dict:
    _confirmed(request.confirm_save, "Saving a custom data recipe template requires confirmation")
    try:
        return data_sync_service.save_custom_recipe_template(
            project_id,
            name=request.name,
            description=request.description,
            expected_source_sha256=request.expected_source_sha256,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="data recipe draft not found") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, DataRecipeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/recipes/{project_id}/plan")
def plan_recipe(project_id: str, request: RecipeExecutionRequest) -> dict:
    _confirmed(
        request.confirm_python_execution, "Executing Python data recipe requires confirmation"
    )
    try:
        return data_sync_service.plan_recipe(project_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="data recipe draft not found") from exc
    except (ValueError, DataRecipeError, MissingDataError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/recipes/{project_id}/jobs", status_code=status.HTTP_202_ACCEPTED)
def submit_recipe(project_id: str, request: RecipeExecutionRequest) -> dict:
    _confirmed(
        request.confirm_python_execution, "Executing Python data recipe requires confirmation"
    )
    try:
        return data_sync_service.submit_recipe(project_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="data recipe draft not found") from exc
    except DataLoadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, DataRecipeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/plan")
def plan(request: SyncRequest) -> dict:
    try:
        return data_sync_service.plan(request)
    except (ValueError, MissingDataError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/jobs")
def jobs(limit: int = Query(default=50, ge=1, le=200)) -> list[dict]:
    return data_sync_service.jobs(limit)


@router.post("/jobs", status_code=status.HTTP_202_ACCEPTED)
def submit(request: SyncRequest) -> dict:
    try:
        return data_sync_service.submit(request)
    except DataLoadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/jobs/{job_id}")
def job(job_id: str) -> dict:
    item = data_sync_service.job(job_id)
    if item is None:
        raise HTTPException(status_code=404, detail="sync job not found")
    return item


@router.post("/jobs/{job_id}/cancel")
def cancel(job_id: str) -> dict:
    item = data_sync_service.cancel(job_id)
    if item is None:
        raise HTTPException(status_code=404, detail="sync job not found")
    return item


@router.post("/validate")
def validate(request: ValidateRequest) -> dict | list[dict]:
    try:
        return data_sync_service.validate(
            request.dataset,
            datasets=request.datasets,
            start=request.start,
            as_of=request.as_of,
            fail_on_gap=request.fail_on_gap,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _confirmed(value: bool, message: str) -> None:
    if not value:
        raise HTTPException(status_code=409, detail=message)


class PlanCreate(BaseModel):
    provider: str = Field(default="rq", pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")
    project_id: str
    source_revision: str
    schedule: TradingSchedule
    confirm_write: bool = False


class PlanSwitch(BaseModel):
    enabled: bool
    confirm_python_execution: bool = False


@router.post("/plans", status_code=201)
def save_plan(request: PlanCreate):
    _confirmed(request.confirm_write, "Saving an update plan requires confirmation")
    manager = data_sync_service.get_job_manager()
    draft = manager.operations.get_recipe_draft(request.project_id)
    if not draft:
        raise HTTPException(404, "Save the project recipe first")
    try:
        plan_id = manager.plans.save(request.project_id, draft["source"], request.source_revision, request.schedule, request.provider)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"id": plan_id, "enabled": False}


@router.get("/plans")
def list_plans(project_id: str | None = None):
    return data_sync_service.get_job_manager().plans.list(project_id)


@router.post("/plans/{plan_id}/enabled")
def enable_plan(plan_id: str, request: PlanSwitch):
    if request.enabled:
        _confirmed(request.confirm_python_execution, "Enabling scheduled Python execution requires confirmation")
    try:
        data_sync_service.get_job_manager().plans.enable(plan_id, request.enabled)
    except KeyError as exc:
        raise HTTPException(404, "Unknown update plan") from exc
    return {"id": plan_id, "enabled": request.enabled}


@router.post("/plans/{plan_id}/jobs/{job_id}/resume")
def resume_plan_job(plan_id: str, job_id: str, request: RecipeExecutionRequest):
    _confirmed(request.confirm_python_execution, "Resuming the saved Python execution requires confirmation")
    manager = data_sync_service.get_job_manager()
    try:
        return {"id": manager.plans.resume(manager, plan_id, job_id)}
    except KeyError as exc:
        raise HTTPException(404, "Unknown current plan attempt") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc

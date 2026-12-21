"""Runtime data synchronization endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from alphalab.dataio.errors import DataLoadError, MissingDataError
from alphalab.dataio.recipes import DataRecipeError
from alphalab.dataio.rq_templates import DEFAULT_RQ_SYNC_TEMPLATE_ID
from alphalab.dataio.sync import SyncRequest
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


class ReadinessRequest(BaseModel):
    project_id: str = Field(min_length=1, max_length=64)
    symbols: list[str] = Field(min_length=1, max_length=5000)
    start: str
    end: str
    as_of: str | None = None
    fields: dict[str, list[str]] = Field(default_factory=dict)
    indexes: list[str] = Field(default_factory=list, max_length=20)
    max_rows: int = Field(default=2_000_000, ge=1)
    require_trading: bool = False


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


@router.post("/readiness")
def readiness(request: ReadinessRequest) -> dict:
    try:
        return data_sync_service.evaluate_readiness(request.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/readiness")
def readiness_history(
    project_id: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> dict:
    return {"reports": data_sync_service.readiness_reports(project_id, limit)}


@router.get("/readiness/{report_id}")
def readiness_report(report_id: str) -> dict:
    payload = data_sync_service.readiness_report(report_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="readiness report not found")
    return payload


@router.post("/readiness/{report_id}/repair", status_code=status.HTTP_202_ACCEPTED)
def repair_readiness(
    report_id: str,
    confirm_repair: bool = Query(default=False),
    include_warnings: bool = Query(default=False),
    batch_index: int | None = Query(default=None, ge=0),
    plan_digest: str | None = None,
) -> dict:
    _confirmed(confirm_repair, "Running a data repair requires confirmation")
    try:
        return data_sync_service.start_repair(
            report_id, include_warnings=include_warnings, batch_index=batch_index,
            plan_digest=plan_digest,
        )
    except DataLoadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="readiness report not found") from exc


@router.get("/repairs/{repair_id}")
def repair(repair_id: str) -> dict:
    payload = data_sync_service.repair_run(repair_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="repair run not found")
    return payload


@router.get("/repairs")
def repair_history(
    report_id: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> dict:
    return {"repairs": data_sync_service.repair_runs(report_id, limit)}


def _confirmed(value: bool, message: str) -> None:
    if not value:
        raise HTTPException(status_code=409, detail=message)

"""Thin dashboard service over the runtime data control plane."""

from __future__ import annotations

import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import date
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec

from alphalab.dataio.catalog import DataCatalog
from alphalab.dataio.errors import DataLoadError
from alphalab.dataio.providers.rq import RQDataClient
from alphalab.dataio.quality import validate_all, validate_dataset
from alphalab.dataio.readiness import ResearchScope
from alphalab.dataio.readiness import evaluate as evaluate_scope
from alphalab.dataio.recipes import (
    RQDATA_PYTHON_DOCS_URL,
    builtin_recipe_catalog,
    execute_data_recipe,
    inspect_data_recipe_source,
    migrate_legacy_builtin_recipe,
    render_builtin_recipe,
)
from alphalab.dataio.recipes import (
    update_recipe_parameters as project_recipe_parameters,
)
from alphalab.dataio.repair import execute_repair, plan_repair
from alphalab.dataio.rq_templates import (
    DEFAULT_RQ_SYNC_TEMPLATE_ID,
    get_rq_sync_template,
    list_rq_sync_templates,
)
from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.sync import SyncJobManager, SyncRequest, build_sync_plan
from alphalab.strategy.repository import normalize_project_id
from alphalab.tools import create_data_tool_registry
from alphalab.utils.env import load_env_files
from apps.api.services import strategy_service

_RQ_KEYS = ("RQ_USER", "RQ_PASSWORD", "RQ_HOST")
_DEFAULT_RECIPE_PROJECT_ID = "sdk-v1-default"
_REPAIR_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="data-repair")
_PREVIOUS_DEFAULT_RECIPE_ID = "rq.a_share_daily"


def _safe_error_summary(value: object) -> str | None:
    if value in (None, ""):
        return None
    lines = [line.strip() for line in str(value).splitlines() if line.strip()]
    if not lines:
        return None
    # Recipe subprocess failures retain an internal traceback for operators.
    # The useful public cause is its final exception line, not the generic
    # ``Traceback (most recent call last)`` header.
    summary = (
        lines[-1]
        if any(line.startswith("Traceback (most recent call last)") for line in lines)
        else lines[0]
    )
    summary = re.sub(r"[A-Za-z]:\\[^\s\"']+", "<internal-path>", summary)
    summary = re.sub(
        r"(?<![:/\w])/(?!/)(?:[^/\s]+/)+[^\s\"']+",
        "<internal-path>",
        summary,
    )
    summary = re.sub(r"\b[a-fA-F0-9]{40,64}\b", "<internal-id>", summary)
    return summary[:500]


def _public_job(value: dict) -> dict:
    request = value.get("request") if isinstance(value.get("request"), dict) else {}
    symbols = request.get("symbols") if isinstance(request.get("symbols"), list) else []
    request_summary = {
        key: request.get(key)
        for key in (
            "source",
            "kind",
            "project_id",
            "template_id",
            "datasets",
            "start",
            "end",
            "force",
        )
        if key in request
    }
    if symbols:
        request_summary["symbol_count"] = len(symbols)
        request_summary["symbols_sample"] = symbols[:5]
    error_summary = _safe_error_summary(value.get("error_summary") or value.get("error"))
    return {
        "status": value.get("status"),
        "id": value.get("id"),
        "error_code": value.get("error_code")
        or ("DATA_SYNC_FAILED" if value.get("status") == "failed" else None),
        "error_summary": error_summary,
        "log_reference": value.get("log_reference")
        or (f"data-sync:{value.get('id')}" if value.get("status") == "failed" else None),
        "message": value.get("message"),
        "progress": value.get("progress"),
        "total": value.get("total"),
        "cancel_requested": bool(value.get("cancel_requested")),
        "request": request_summary,
        "created_at": value.get("created_at"),
        "started_at": value.get("started_at"),
        "finished_at": value.get("finished_at"),
    }


@lru_cache(maxsize=1)
def get_job_manager() -> SyncJobManager:
    # The desktop opens a recipe, health and history together. None of these
    # reads should resume old downloads or execute a persisted Python recipe.
    return SyncJobManager(recover=False)


def get_health(*, runtime_summary: dict | None = None) -> dict:
    load_env_files()
    missing = [key for key in _RQ_KEYS if not os.environ.get(key, "").strip()]
    installed = find_spec("rqdatac") is not None
    credentials_configured = not missing
    ready = installed and credentials_configured
    jobs = get_job_manager().operations.list_jobs(limit=1)
    latest = jobs[0] if jobs else None
    rq_status = (
        "not_installed"
        if not installed
        else "not_configured"
        if not credentials_configured
        else "configured"
    )
    if ready and latest and latest["status"] == "failed":
        rq_status = "unavailable"
    return {
        "status": "ok",
        "runtime": runtime_summary if runtime_summary is not None else DataCatalog().summary(),
        "rq": {
            "status": rq_status,
            "installed": installed,
            "configured": credentials_configured,
            "ready": ready,
            "missing": missing,
            "connected": False,
            "connection_test_required": ready,
            "last_error": (
                _safe_error_summary(latest.get("error"))
                if latest and latest["status"] == "failed"
                else None
            ),
        },
        "realtime": {"status": "not_configured"},
        "tools": {
            "status": "ready",
            "count": len(create_data_tool_registry().describe()),
        },
        "planner": {"status": "not_configured"},
    }


def templates() -> dict:
    return {
        "templates": [item.to_dict() for item in list_rq_sync_templates()],
        "python_sdk": {
            "version": 1,
            "import": "alphalab.data_sdk.v1",
            "execution": "trusted_local_python",
            "uses_data_engine_contracts": True,
        },
    }


def recipe_workspace(project_id: str) -> dict:
    project = _project_id(project_id)
    manager = get_job_manager()
    bounds = _recipe_bounds()
    built_in_templates = _built_in_recipe_templates(bounds)
    custom_templates = [
        {
            "id": item["id"],
            "label": item["name"],
            "description": item["description"],
            "kind": "custom",
            "source_sha256": item["source_sha256"],
            "updated_at": item["updated_at"],
        }
        for item in manager.operations.list_recipe_templates()
    ]
    migration_applied = False
    draft = manager.operations.get_recipe_draft(project)
    if draft is None:
        source = render_builtin_recipe(
            DEFAULT_RQ_SYNC_TEMPLATE_ID,
            start=bounds["start"],
            end=bounds["end"],
        )
        draft = manager.operations.save_recipe_draft(
            project,
            source,
            selected_template_id=DEFAULT_RQ_SYNC_TEMPLATE_ID,
        )
    else:
        migrated = migrate_legacy_builtin_recipe(draft["source"])
        migrated_inspection = inspect_data_recipe_source(migrated)
        upgrade_default = (
            project == _DEFAULT_RECIPE_PROJECT_ID
            and draft.get("selected_template_id") == _PREVIOUS_DEFAULT_RECIPE_ID
            and migrated_inspection.matched_template_id == _PREVIOUS_DEFAULT_RECIPE_ID
        )
        if upgrade_default:
            parameters = _editable_recipe_parameters(migrated)
            migrated = render_builtin_recipe(
                DEFAULT_RQ_SYNC_TEMPLATE_ID,
                start=str(parameters.get("start") or bounds["start"]),
                end=str(parameters.get("end") or bounds["end"]),
                symbols=_symbol_list(parameters.get("symbols")),
            )
            draft = manager.operations.save_recipe_draft(
                project,
                migrated,
                expected_source_sha256=draft["source_sha256"],
                selected_template_id=DEFAULT_RQ_SYNC_TEMPLATE_ID,
            )
            migration_applied = True
        elif migrated != draft["source"]:
            draft = manager.operations.save_recipe_draft(
                project,
                migrated,
                expected_source_sha256=draft["source_sha256"],
            )
            migration_applied = True
    selected_template_id = _selected_recipe_template_id(
        draft,
        built_in_templates=built_in_templates,
        custom_templates=custom_templates,
    )
    if selected_template_id != draft.get("selected_template_id"):
        draft = manager.operations.save_recipe_draft(
            project,
            draft["source"],
            expected_source_sha256=draft["source_sha256"],
            selected_template_id=selected_template_id,
        )
    return {
        "draft": _recipe_draft(draft),
        "templates": [*built_in_templates, *custom_templates],
        "bounds": bounds,
        "migration": {
            "applied": migration_applied,
            "kind": "built_in_recipe" if migration_applied else None,
        },
        "docs_url": RQDATA_PYTHON_DOCS_URL,
        "execution": "trusted_local_python",
    }


def save_recipe_source(
    project_id: str,
    source: str,
    *,
    expected_source_sha256: str | None,
) -> dict:
    project = _project_id(project_id)
    inspect_data_recipe_source(source)
    draft = get_job_manager().operations.save_recipe_draft(
        project,
        source,
        expected_source_sha256=expected_source_sha256,
    )
    return _recipe_draft(draft)


def apply_recipe_template(
    project_id: str,
    template_id: str,
    *,
    expected_source_sha256: str | None,
) -> dict:
    project = _project_id(project_id)
    operations = get_job_manager().operations
    current = operations.get_recipe_draft(project)
    if current is None:
        recipe_workspace(project)
        current = operations.get_recipe_draft(project)
    assert current is not None
    built_in = {item["id"] for item in _built_in_recipe_templates(_recipe_bounds())}
    if template_id in built_in:
        parameters = _editable_recipe_parameters(current["source"])
        bounds = _recipe_bounds()
        source = render_builtin_recipe(
            template_id,
            start=str(parameters.get("start") or bounds["start"]),
            end=str(parameters.get("end") or bounds["end"]),
            symbols=_symbol_list(parameters.get("symbols")),
        )
    else:
        template = operations.get_recipe_template(template_id)
        if template is None:
            raise KeyError(template_id)
        source = template["source"]
    inspect_data_recipe_source(source)
    return _recipe_draft(
        operations.save_recipe_draft(
            project,
            source,
            expected_source_sha256=expected_source_sha256,
            selected_template_id=template_id,
        )
    )


def update_recipe_parameters(
    project_id: str,
    *,
    start: str,
    end: str,
    symbols: list[str] | None,
    expected_source_sha256: str | None,
) -> dict:
    project = _project_id(project_id)
    bounds = _recipe_bounds()
    normalized_start = date.fromisoformat(start)
    normalized_end = date.fromisoformat(end)
    if normalized_start > normalized_end:
        raise ValueError("start must be on or before end")
    if normalized_start < date.fromisoformat(
        bounds["start"]
    ) or normalized_end > date.fromisoformat(bounds["end"]):
        raise ValueError(f"recipe dates must stay within {bounds['start']} to {bounds['end']}")
    operations = get_job_manager().operations
    current = operations.get_recipe_draft(project)
    if current is None:
        raise KeyError(project)
    editable = {
        item.name
        for item in inspect_data_recipe_source(current["source"]).parameters
        if item.editable
    }
    values = {
        name: value
        for name, value in {
            "start": start,
            "end": end,
            "symbols": tuple(symbols) if symbols else None,
        }.items()
        if name in editable
    }
    if not values:
        raise ValueError("this recipe does not expose form-editable start, end, or symbols")
    source, _ = project_recipe_parameters(
        current["source"],
        values,
    )
    return _recipe_draft(
        operations.save_recipe_draft(
            project,
            source,
            expected_source_sha256=expected_source_sha256,
        )
    )


def save_custom_recipe_template(
    project_id: str,
    *,
    name: str,
    description: str,
    expected_source_sha256: str | None = None,
) -> dict:
    project = _project_id(project_id)
    normalized_name = name.strip()
    if not normalized_name:
        raise ValueError("custom recipe template name must not be blank")
    operations = get_job_manager().operations
    draft = operations.get_recipe_draft(project)
    if draft is None:
        raise KeyError(project)
    if expected_source_sha256 and draft["source_sha256"] != expected_source_sha256:
        raise RuntimeError("data recipe draft changed since it was loaded")
    inspect_data_recipe_source(draft["source"])
    template_id = f"custom.{uuid.uuid4().hex[:12]}"
    item = operations.save_recipe_template(
        template_id,
        name=normalized_name,
        description=description.strip(),
        source=draft["source"],
    )
    selected_draft = operations.save_recipe_draft(
        project,
        draft["source"],
        expected_source_sha256=draft["source_sha256"],
        selected_template_id=template_id,
    )
    return {
        "id": item["id"],
        "label": item["name"],
        "description": item["description"],
        "kind": "custom",
        "source_sha256": item["source_sha256"],
        "updated_at": item["updated_at"],
        "draft": _recipe_draft(selected_draft),
    }


def delete_custom_recipe_template(template_id: str) -> bool:
    if not str(template_id).startswith("custom."):
        raise ValueError("built-in recipe templates cannot be deleted")
    return get_job_manager().operations.delete_recipe_template(template_id)


def plan_recipe(project_id: str) -> dict:
    project = _project_id(project_id)
    draft = get_job_manager().operations.get_recipe_draft(project)
    if draft is None:
        raise KeyError(project)
    inspection = inspect_data_recipe_source(draft["source"])
    parameters = {item.name: item.default for item in inspection.parameters if item.editable}
    execution = execute_data_recipe(draft["source"], mode="plan")
    sync_request = execution.get("sync_request")
    base = {
        "kind": "python_recipe",
        "project_id": project,
        "template_id": inspection.template_id,
        "requested_start": parameters.get("start"),
        "requested_end": parameters.get("end"),
        "symbol_count": (
            len(parameters["symbols"])
            if isinstance(parameters.get("symbols"), (list, tuple))
            else None
        ),
        "source_sha256": execution["source_sha256"],
        "stdout": execution["stdout"],
        "stderr": execution["stderr"],
        "planned": execution["planned"],
        "published": execution["published"],
        "outputs": execution["outputs"],
    }
    if sync_request is None:
        return {
            **base,
            "steps": execution["planned"] or execution["published"],
            "estimated_batches": None,
        }
    request = SyncRequest.model_validate(sync_request)
    return {**build_sync_plan(request), **base}


def submit_recipe(project_id: str) -> dict:
    project = _project_id(project_id)
    # Apply narrow, known built-in migrations at the submission boundary too.
    # API clients that submit directly should not execute a stale provider call.
    recipe_workspace(project)
    draft = get_job_manager().operations.get_recipe_draft(project)
    if draft is None:
        raise KeyError(project)
    return _public_job(get_job_manager().submit_recipe(draft["source"], project_id=project))


def test_connection(template_id: str) -> dict:
    template = get_rq_sync_template(template_id)
    client = RQDataClient.from_env()
    rq = client.connect()
    try:
        latest = rq.get_latest_trading_date(market=template.market)
    except Exception as exc:
        raise DataLoadError(
            f"RQData connection succeeded but calendar probe failed for {template.market}"
        ) from exc
    try:
        sdk_version = version("rqdatac")
    except PackageNotFoundError:
        sdk_version = "unknown"
    return {
        "status": "connected",
        "connected": True,
        "template_id": template.id,
        "market": template.market,
        "instrument_types": list(template.instrument_types),
        "latest_trading_date": str(latest),
        "rqdatac_version": sdk_version,
    }


def catalog() -> dict:
    return DataCatalog().summary()


def plan(request: SyncRequest) -> dict:
    return build_sync_plan(request)


def submit(request: SyncRequest) -> dict:
    return _public_job(get_job_manager().submit(request))


def jobs(limit: int = 50) -> list[dict]:
    return [_public_job(item) for item in get_job_manager().operations.list_jobs(limit=limit)]


def job(job_id: str) -> dict | None:
    item = get_job_manager().operations.get_job(job_id)
    return _public_job(item) if item is not None else None


def cancel(job_id: str) -> dict | None:
    item = get_job_manager().cancel(job_id)
    return _public_job(item) if item is not None else None


def validate(
    dataset: str | None = None,
    *,
    datasets: list[str] | None = None,
    start: str | None = None,
    as_of: str | None = None,
    fail_on_gap: bool = False,
) -> dict | list[dict]:
    if dataset and datasets:
        raise ValueError("dataset and datasets cannot be used together")
    if dataset:
        return validate_dataset(
            dataset,
            start_date=start,
            as_of_date=as_of,
            fail_on_gap=fail_on_gap,
        )
    return validate_all(
        datasets=datasets,
        start_date=start,
        as_of_date=as_of,
        fail_on_gap=fail_on_gap,
    )


def evaluate_readiness(scope: dict) -> dict:
    """Run one scoped readiness evaluation and persist its report."""

    store = RuntimeStore()
    contract = ResearchScope.from_dict(scope)
    payload = evaluate_scope(contract, store=store).to_dict()
    payload["report_id"] = store.operations.record_readiness(payload)
    payload["repair_preview"] = plan_repair(payload).preview()
    return payload


def readiness_report(report_id: str) -> dict | None:
    return RuntimeStore().operations.get_readiness(report_id)


def readiness_reports(project_id: str | None = None, limit: int = 20) -> list[dict]:
    return RuntimeStore().operations.list_readiness(project_id, limit)


def start_repair(
    report_id: str, *, include_warnings: bool = False, batch_index: int | None = None,
    plan_digest: str | None = None,
) -> dict:
    """Plan the smallest repair for a stored report and run it in the background."""

    store = RuntimeStore()
    payload = store.operations.get_readiness(report_id)
    if payload is None:
        raise KeyError(report_id)
    plan = plan_repair(payload, include_warnings=include_warnings)
    if plan_digest is not None:
        if plan.digest != plan_digest:
            raise DataLoadError("The selected plan has changed. Run readiness again")
        current = evaluate_scope(ResearchScope.from_dict(payload["scope"]), store=store)
        if current.digest != payload["digest"] or current.data_version != payload["data_version"]:
            raise DataLoadError("The readiness report is stale. Run readiness again")
    if plan.batches or batch_index is not None:
        plan = plan.for_batch(batch_index)
    owner = ExitStack()
    repair_id = owner.enter_context(store.operations.repair_owner(report_id, plan.to_dict()))
    try:
        _REPAIR_EXECUTOR.submit(_run_repair, store, repair_id, plan, owner)
    except Exception:
        with owner:
            store.operations.update_repair(repair_id, status="failed", finished=True)
        raise
    return store.operations.get_repair(repair_id) or {}


def repair_run(repair_id: str) -> dict | None:
    return RuntimeStore().operations.get_repair(repair_id)


def repair_runs(report_id: str | None = None, limit: int = 20) -> list[dict]:
    return RuntimeStore().operations.list_repairs(report_id, limit)


def _run_repair(store: RuntimeStore, repair_id: str, plan, owner: ExitStack) -> None:
    with owner:
        _execute_owned_repair(store, repair_id, plan)


def _execute_owned_repair(store: RuntimeStore, repair_id: str, plan) -> None:
    try:
        manager = get_job_manager()
        outcome = execute_repair(
            plan,
            store=store,
            submit=lambda request: manager.submit(SyncRequest(**dict(request)), repair=True),
        )
        store.operations.update_repair(
            repair_id,
            status=outcome.status,
            result=outcome.to_dict(),
            finished=True,
        )
    except Exception as exc:  # noqa: BLE001 - recorded on the repair record
        store.operations.update_repair(
            repair_id,
            status="failed",
            result={"status": "failed", "message": _safe_error_summary(str(exc))},
            finished=True,
        )


def _recipe_bounds() -> dict[str, str]:
    today = date.today()
    bars = DataCatalog().status("rq.bars")
    if bars["status"] == "ready" and bars["date_start"] and bars["date_end"]:
        # Acquisition must be able to extend beyond the locally stored coverage.
        return {"start": bars["date_start"], "end": today.isoformat()}
    try:
        fallback_start = today.replace(year=today.year - 5)
    except ValueError:
        fallback_start = today.replace(year=today.year - 5, day=28)
    return {"start": fallback_start.isoformat(), "end": today.isoformat()}


def _project_id(project_id: str) -> str:
    project = normalize_project_id(project_id)
    if strategy_service.get_project(project) is None:
        raise KeyError(project)
    return project


def _built_in_recipe_templates(bounds: dict[str, str]) -> list[dict]:
    return [
        {
            "id": item["id"],
            "label": item["label"],
            "description": item["description"],
            "kind": "built_in",
            "market": item["market"],
            "instrument_types": list(item["instrument_types"]),
            "datasets": list(item["datasets"]),
            "scope": item["scope"],
        }
        for item in builtin_recipe_catalog(start=bounds["start"], end=bounds["end"])
    ]


def _recipe_draft(draft: dict) -> dict:
    inspection = inspect_data_recipe_source(draft["source"])
    return {
        "project_id": draft["project_id"],
        "source": draft["source"],
        "source_sha256": draft["source_sha256"],
        "selected_template_id": draft.get("selected_template_id"),
        "updated_at": draft["updated_at"],
        "inspection": inspection.to_dict(),
    }


def _selected_recipe_template_id(
    draft: dict,
    *,
    built_in_templates: list[dict],
    custom_templates: list[dict],
) -> str | None:
    built_in_ids = {item["id"] for item in built_in_templates}
    custom_ids = {item["id"] for item in custom_templates}
    valid_ids = built_in_ids | custom_ids
    selected = draft.get("selected_template_id")
    if selected in valid_ids:
        return str(selected)
    inspection = inspect_data_recipe_source(draft["source"])
    if inspection.matched_template_id in built_in_ids:
        return inspection.matched_template_id
    matching_custom = next(
        (
            item["id"]
            for item in custom_templates
            if item.get("source_sha256") == draft["source_sha256"]
        ),
        None,
    )
    if matching_custom:
        return str(matching_custom)
    if inspection.template_id in built_in_ids:
        return inspection.template_id
    return None


def _editable_recipe_parameters(source: str) -> dict[str, object]:
    inspection = inspect_data_recipe_source(source)
    return {item.name: item.default for item in inspection.parameters if item.editable}


def _symbol_list(value: object) -> list[str] | None:
    if not isinstance(value, (list, tuple)):
        return None
    return [str(item) for item in value]

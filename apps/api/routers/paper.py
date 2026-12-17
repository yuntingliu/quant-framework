"""Paper-only order endpoints."""

from __future__ import annotations

from contextlib import closing, contextmanager
from typing import Literal

from fastapi import APIRouter, HTTPException

from alphalab import ResultStore
from alphalab.dataio import MissingDataError
from alphalab.execution.ledger import allocation_state, configure_account, sleeve_id
from apps.api.models import PaperOrderRequest, PaperRebalanceRequest
from apps.api.models.api import PaperAccountRequest, PaperSignalRequest
from apps.api.services.paper_service import load_receipt
from apps.api.services.result_service import (
    create_paper_order,
    execute_paper_rebalance,
    list_paper_fills,
    list_paper_orders,
    paper_account_summary,
    preview_paper_rebalance,
)
from apps.api.services.strategy_service import preview_project

router = APIRouter(prefix="/api/paper", tags=["paper"])


@contextmanager
def _paper_http_errors(*, not_found: str | None = None):
    try:
        yield
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=not_found or str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except MissingDataError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _normalize_account_id(account_id: str) -> str:
    normalized = account_id.strip().lower()
    if not normalized:
        raise HTTPException(status_code=422, detail="account_id is required")
    return normalized


@router.get("/orders")
def orders(limit: int = 100, account_id: str | None = None) -> list[dict]:
    normalized = _normalize_account_id(account_id) if account_id is not None else None
    return list_paper_orders(limit=limit, account_id=normalized)


@router.post("/accounts")
def open_account(request: PaperAccountRequest) -> dict:
    allocations = {sleeve_id(a.project_id, a.strategy_key): a.capital for a in request.allocations}
    if len(allocations) != len(request.allocations):
        raise HTTPException(status_code=422, detail="duplicate strategy allocation")
    account_id = _normalize_account_id(request.account_id)
    with _paper_http_errors(), closing(ResultStore()) as store:
        return configure_account(store, account_id, request.initial_cash, allocations)


@router.get("/reports/{request_key}")
def execution_report(request_key: str, account_id: str = "paper") -> dict:
    normalized = _normalize_account_id(account_id)
    with closing(ResultStore()) as store, store.paper_transaction(read_only=True) as conn:
        receipt = load_receipt(conn, normalized, request_key)
    if receipt is None:
        raise HTTPException(status_code=404, detail="execution report not found")
    return receipt


@router.get("/reconciliation")
def reconcile(account_id: str = "paper") -> dict:
    normalized = _normalize_account_id(account_id)
    with closing(ResultStore()) as store:
        store.ensure_paper_account(normalized)
        with store.paper_transaction(read_only=True) as conn:
            return allocation_state(conn, normalized)


@router.post("/signals")
def freeze_signal(request: PaperSignalRequest) -> dict:
    if not request.confirm_python_execution:
        raise HTTPException(status_code=409, detail="strategy execution requires confirmation")
    with _paper_http_errors():
        preview = preview_project(
            request.project_id,
            strategy_id=request.strategy_key,
            as_of_date=request.as_of_date.isoformat(),
            profile="runtime",
            operation="portfolio",
            revision=request.revision,
        )
        result = preview["result"]
        if not result.get("decision"):
            raise ValueError("strategy did not return a portfolio decision")
        with closing(ResultStore()) as store, store.paper_transaction():
            store.ensure_backtest_subject(request.project_id, request.project_id)
            signal_id = store.save_signal(
                request.project_id,
                str(result["as_of"])[:10],
                result["decision"]["target_weights"],
                profile="runtime",
                strategy_key=request.strategy_key,
                source_sha256=preview["source_sha256"],
                revision=preview["revision"],
            )
        return {
            "signal_id": signal_id,
            "project_id": request.project_id,
            "strategy_key": request.strategy_key,
            "source_sha256": preview["source_sha256"],
            "revision": preview["revision"],
        }


@router.get("/account")
def account(account_id: str = "paper", profile: Literal["runtime"] = "runtime") -> dict:
    normalized = _normalize_account_id(account_id)
    with _paper_http_errors():
        return paper_account_summary(normalized, profile)


@router.get("/fills")
def fills(account_id: str = "paper", limit: int = 100) -> list[dict]:
    return list_paper_fills(_normalize_account_id(account_id), limit)


@router.post("/rebalance/preview")
def preview(request: PaperRebalanceRequest) -> dict:
    with _paper_http_errors(not_found="signal not found"):
        return preview_paper_rebalance(**request.model_dump(exclude={"confirm"}))


@router.post("/rebalance/execute")
def execute(request: PaperRebalanceRequest) -> dict:
    with _paper_http_errors(not_found="signal not found"):
        return execute_paper_rebalance(**request.model_dump())


@router.post("/orders")
def submit_order(request: PaperOrderRequest) -> dict:
    with _paper_http_errors(not_found="signal not found"):
        return create_paper_order(
            request.symbol,
            request.action,
            request.quantity,
            request.price,
            request.signal_id,
            request.profile,
            request.account_id,
            request.idempotency_key,
        )

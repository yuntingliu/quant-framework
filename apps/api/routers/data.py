"""Data provider endpoints."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from alphalab.dataio import DataLoadError, MissingDataError
from alphalab.dataio.snapshots import SnapshotStore
from apps.api.services.data_service import (
    factor_returns,
    fundamentals,
    list_provider_status,
    market_bars,
    market_symbol_options,
    normalize_market_symbol,
)

router = APIRouter(prefix="/api/data", tags=["data"])


class SnapshotReportReference(BaseModel):
    report_id: str = Field(min_length=1, max_length=512)
    title: str = Field(min_length=1, max_length=500)


@router.post("/snapshots/{identity}/report-references")
def register_snapshot_report(identity: str, request: SnapshotReportReference) -> dict:
    store = SnapshotStore()
    try:
        store.register_report(identity, report_id=request.report_id, title=request.title)
        return store.deletion_check(identity)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DataLoadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/snapshots/{identity}/deletion-check")
def snapshot_deletion_check(identity: str) -> dict:
    try:
        return SnapshotStore().deletion_check(identity)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DataLoadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.delete("/snapshots/{identity}")
def delete_snapshot(identity: str) -> dict:
    check = snapshot_deletion_check(identity)
    raise HTTPException(status_code=409, detail=check)


@router.get("/providers")
def providers() -> dict:
    try:
        return list_provider_status()
    except MissingDataError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/market/symbols")
def symbols(profile: Literal["runtime"] = "runtime") -> dict:
    try:
        instruments = market_symbol_options(profile)
        return {
            "profile": profile,
            "symbols": [item["symbol"] for item in instruments],
            "instruments": instruments,
        }
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except MissingDataError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/market/bars")
def bars(
    symbol: str,
    start: str | None = None,
    end: str | None = None,
    profile: Literal["runtime"] = "runtime",
) -> dict:
    try:
        symbol = normalize_market_symbol(symbol, profile)
        return {
            "symbol": symbol,
            "profile": profile,
            "rows": market_bars(symbol, start, end, profile),
        }
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="未找到该证券的本地行情，请检查代码或先同步数据。") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except MissingDataError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/fundamentals")
def fundamental_rows(
    symbols: list[str] = Query(min_length=1, max_length=100),
    fields: list[str] | None = Query(default=None, max_length=20),
    start_quarter: str | None = None,
    end_quarter: str | None = None,
    asof_date: str | None = None,
    profile: Literal["runtime"] = "runtime",
    limit: int = Query(default=100, ge=1, le=1000),
) -> dict:
    try:
        return fundamentals(
            symbols,
            fields,
            start_quarter,
            end_quarter,
            asof_date,
            profile,
            limit,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except MissingDataError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/factors/returns")
def factors(
    names: list[str] | None = Query(default=None),
    start: str | None = None,
    end: str | None = None,
    profile: Literal["runtime"] = "runtime",
) -> dict:
    try:
        return factor_returns(names, start, end, profile)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"factor not found: {exc}") from exc
    except MissingDataError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

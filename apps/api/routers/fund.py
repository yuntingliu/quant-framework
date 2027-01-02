"""Build a research fund from saved strategies. Nothing here places an order."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from alphalab.pods import runs
from alphalab.pods.custom import MAXIMUM, MINIMUM, FundError, available
from alphalab.pods.study import END, START
from alphalab.strategy.repository import StrategyRepository

router = APIRouter(prefix="/api/fund", tags=["fund"])


class FundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy_ids: list[str] = Field(min_length=MINIMUM, max_length=MAXIMUM)
    start: date = date.fromisoformat(START)
    end: date = date.fromisoformat(END)
    confirm_python_execution: Literal[True] = Field(
        description="Must be true: building the fund runs each strategy's own Python")


@router.get("/strategies")
def strategies() -> dict[str, Any]:
    repository = StrategyRepository()
    try:
        return {"strategies": available(repository), "start": START, "end": END}
    finally:
        repository.close()


@router.post("/runs", status_code=202)
def build(request: FundRequest) -> dict[str, Any]:
    try:
        return runs.submit(request.strategy_ids, request.start.isoformat(),
                           request.end.isoformat())
    except FundError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/runs/{run_id}")
def run(run_id: str, wait: float = Query(default=0.0, ge=0, le=25)) -> dict[str, Any]:
    found = runs.RUNS.get(run_id, wait)
    if found is None:
        raise HTTPException(status_code=404, detail="This fund run is no longer available")
    return found

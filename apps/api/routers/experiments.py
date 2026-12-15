"""Record, replay and run serial strategy experiments."""

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict

from alphalab.dataio import DataLoadError
from alphalab.strategy.experiments import ExperimentSpec, RollingCalendar
from alphalab.strategy.repository import StrategyRepository
from alphalab.strategy.sdk_runtime import SdkRuntimeError
from alphalab.strategy.source import StrategySourceError
from apps.api.services import experiment_service

router = APIRouter(prefix="/api/experiments", tags=["experiments"])


@router.post("/walk-forward-plan")
def plan_walk_forward(calendar: RollingCalendar) -> dict:
    """Preview explicit windows and the trial budget before freezing the protocol."""
    try:
        return calendar.plan()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/{experiment_id}/cancel", status_code=202)
def cancel_experiment(experiment_id: str) -> dict:
    try:
        return experiment_service.manager().cancel(experiment_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="experiment not found") from None


class ExperimentRequest(ExperimentSpec):
    confirm_python_execution: bool = False


class ExperimentStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm_python_execution: bool = False


@router.post("/{experiment_id}/run", status_code=202)
def start_experiment(experiment_id: str, request: ExperimentStartRequest) -> dict:
    if not request.confirm_python_execution:
        raise HTTPException(status_code=409, detail="experiment backtests execute trusted local Python and require confirmation")
    try:
        return experiment_service.manager().start(experiment_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="experiment not found") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class ExperimentReplayRequest(BaseModel, extra="forbid"):
    """Replay uses the inputs stored on the source experiment."""


@router.post("/{experiment_id}/replay", status_code=201)
def replay_experiment(experiment_id: str, request: ExperimentReplayRequest | None = None) -> dict:
    repository = StrategyRepository()
    try:
        return repository.replay_experiment(experiment_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="experiment not found") from None
    except DataLoadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        repository.close()


@router.post("", status_code=201)
def create_experiment(request: ExperimentRequest) -> dict:
    if not request.confirm_python_execution:
        raise HTTPException(status_code=409, detail="candidate probes execute trusted local Python and require confirmation")
    repository = StrategyRepository().select_strategy(request.strategy_id)
    try:
        return repository.create_experiment(request.model_dump(exclude={"confirm_python_execution"}))
    except KeyError:
        raise HTTPException(status_code=404, detail="strategy or validation package not found") from None
    except DataLoadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, StrategySourceError, SdkRuntimeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        repository.close()


@router.get("")
def list_experiments(project_id: str, limit: int = Query(default=50, ge=1, le=100)) -> list[dict]:
    repository = StrategyRepository()
    try:
        return repository.list_experiments(project_id, limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        repository.close()


@router.get("/{experiment_id}")
def get_experiment(experiment_id: str) -> dict:
    repository = StrategyRepository()
    try:
        result = repository.get_experiment(experiment_id)
        if result is None:
            raise HTTPException(status_code=404, detail="experiment not found")
        return result
    finally:
        repository.close()


@router.get("/{experiment_id}/walk-forward-results")
def walk_forward_results(experiment_id: str) -> dict:
    repository = StrategyRepository()
    try:
        record = repository.get_experiment(experiment_id)
        if record is None:
            raise HTTPException(status_code=404, detail="experiment not found")
        return experiment_service.walk_forward_results(record, repository.path)
    except DataLoadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        repository.close()


@router.get("/{experiment_id}/walk-forward-comparison")
def compare_walk_forward(experiment_id: str, fixed_id: str) -> dict:
    repository = StrategyRepository()
    try:
        rolling = repository.get_experiment(experiment_id)
        fixed = repository.get_experiment(fixed_id)
        if rolling is None or fixed is None:
            raise HTTPException(status_code=404, detail="experiment not found")
        return experiment_service.compare_walk_forward(rolling, fixed, repository)
    except DataLoadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        repository.close()

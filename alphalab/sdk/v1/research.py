"""Stable research helpers available to Strategy SDK v1 projects."""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd
from scipy.cluster.hierarchy import leaves_list, linkage
from scipy.optimize import linprog, minimize
from scipy.spatial.distance import squareform

from alphalab.sdk.v1.constraint_math import (
    evaluate_constraints,
    group_lower_bound,
    group_subjects,
)
from alphalab.sdk.v1.constraint_math import (
    risk_contributions as calculate_risk_contributions,
)
from alphalab.sdk.v1.constraints import (
    BenchmarkDeviationConstraint,
    ConstraintCheck,
    GroupWeightConstraint,
    PortfolioConstraintData,
    PortfolioConstraintError,
    PortfolioConstraintSet,
    RiskBudgetConstraint,
    RiskModelSpec,
    binding_checks,
    constraint_check_record,
    estimate_risk_model,
    estimate_risk_models,
    unclassified_symbols,
    validate_constraint_data,
)

OPTIMIZATION_ERROR_CODES = frozenset(
    {
        "INVALID_INPUT",
        "INSUFFICIENT_HISTORY",
        "COVARIANCE_INVALID",
        "CONSTRAINTS_INFEASIBLE",
        "SOLVER_FAILED",
        "SOLUTION_VIOLATES",
    }
)
# Share of the 64 KB decision-diagnostics bound given to constraint checks.
OPTIMIZER_CHECK_RECORD_BYTES = 32_000


class PortfolioOptimizationError(ValueError):
    """Raised when a requested portfolio cannot be estimated or constrained.

    ``code`` separates input errors, insufficient history, covariance problems,
    infeasible constraints, solver failure, and a solution that fails its own
    checks.  For infeasible constraints, ``conflicting_constraints`` and
    ``suggestions`` explain which limits conflict and how far each would have to
    move; the optimizer never applies a suggestion itself.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "INVALID_INPUT",
        conflicting_constraints: Sequence[str] = (),
        checks: Sequence[ConstraintCheck] = (),
        solver: Mapping[str, Any] | None = None,
        suggestions: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        if code not in OPTIMIZATION_ERROR_CODES:
            raise ValueError(f"unknown portfolio optimization error code: {code}")
        super().__init__(message)
        self.code = code
        self.conflicting_constraints = tuple(conflicting_constraints)
        self.checks = tuple(checks)
        self.solver = dict(solver) if solver is not None else None
        self.suggestions = tuple(dict(item) for item in suggestions)

    def to_dict(self) -> dict[str, Any]:
        """Structured, JSON-ready form for run records, the API, and the workbench."""

        return {
            "code": self.code,
            "message": str(self),
            "conflicting_constraints": list(self.conflicting_constraints),
            "checks": (
                constraint_check_record(self.checks, max_bytes=OPTIMIZER_CHECK_RECORD_BYTES)
                if self.checks
                else None
            ),
            "solver": self.solver,
            "suggestions": list(self.suggestions),
        }


@dataclass(frozen=True)
class PortfolioOptimizationResult:
    """Long-only target weights plus auditable numerical diagnostics."""

    weights: Mapping[str, float]
    diagnostics: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(self, "weights", MappingProxyType(dict(self.weights)))
        object.__setattr__(self, "diagnostics", MappingProxyType(dict(self.diagnostics)))


@dataclass(frozen=True)
class FactorNeutralizationResult:
    """Cross-sectional residual scores and the fitted exposure diagnostics."""

    values: pd.Series
    diagnostics: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", pd.Series(self.values).copy())
        object.__setattr__(self, "diagnostics", MappingProxyType(dict(self.diagnostics)))


def neutralize_factor_scores(
    values: pd.Series,
    exposures: pd.DataFrame,
    *,
    weights: pd.Series | Mapping[str, float] | None = None,
    add_intercept: bool = True,
    minimum_observations: int | None = None,
) -> FactorNeutralizationResult:
    """Residualize one factor cross-section against contemporaneous exposures.

    Rows with missing scores or exposures are excluded rather than imputed.  The
    returned series retains the original score index and uses ``NaN`` for rows
    that could not enter the point-in-time regression.
    """

    score = pd.to_numeric(pd.Series(values), errors="coerce").rename("score")
    frame = pd.DataFrame(exposures).apply(pd.to_numeric, errors="coerce")
    if frame.empty or not len(frame.columns):
        raise ValueError("neutralization requires at least one exposure column")
    if frame.columns.duplicated().any():
        raise ValueError("neutralization exposure names must be unique")
    aligned = pd.concat([score, frame], axis=1, join="inner")
    weight_name = None
    if weights is not None:
        weight_name = "__weight__"
        aligned[weight_name] = pd.to_numeric(pd.Series(weights), errors="coerce")
    clean = aligned.replace([np.inf, -np.inf], np.nan).dropna()
    if weight_name is not None:
        clean = clean.loc[clean[weight_name].gt(0)]
    parameter_count = len(frame.columns) + int(add_intercept)
    required = max(parameter_count + 2, int(minimum_observations or 0))
    if len(clean) < required:
        raise ValueError(
            f"neutralization requires at least {required} complete observations; got {len(clean)}"
        )

    x = clean[list(frame.columns)].to_numpy(dtype=float)
    names = [str(name) for name in frame.columns]
    if add_intercept:
        x = np.column_stack([np.ones(len(clean)), x])
        names = ["intercept", *names]
    y = clean["score"].to_numpy(dtype=float)
    if weight_name is not None:
        root_weight = np.sqrt(clean[weight_name].to_numpy(dtype=float))
        fit_x = x * root_weight[:, None]
        fit_y = y * root_weight
    else:
        fit_x, fit_y = x, y
    coefficients, _, rank, _ = np.linalg.lstsq(fit_x, fit_y, rcond=None)
    if rank < x.shape[1]:
        raise ValueError("neutralization exposure matrix is rank deficient")
    residuals = y - x @ coefficients
    output = pd.Series(np.nan, index=score.index, dtype=float, name=score.name)
    output.loc[clean.index] = residuals
    total = float(np.sum((y - y.mean()) ** 2))
    residual_sum = float(np.sum(residuals**2))
    return FactorNeutralizationResult(
        values=output,
        diagnostics={
            "observations": int(len(clean)),
            "excluded_observations": int(len(score) - len(clean)),
            "exposures": [str(name) for name in frame.columns],
            "coefficients": {
                name: float(coefficients[index]) for index, name in enumerate(names)
            },
            "r_squared": float(1.0 - residual_sum / total) if total > 0 else 0.0,
            "weighted": weight_name is not None,
        },
    )


def optimize_portfolio(
    returns: pd.DataFrame | None = None,
    *,
    method: str = "equal_weight",
    symbols: Sequence[str] | None = None,
    expected_returns: pd.Series | Mapping[str, float] | None = None,
    current_weights: pd.Series | Mapping[str, float] | None = None,
    target_gross: float = 1.0,
    max_weight: float = 1.0,
    max_turnover: float | None = None,
    risk_free_rate: float = 0.0,
    periods_per_year: int = 252,
    minimum_observations: int = 60,
    constraints: PortfolioConstraintSet | None = None,
    constraint_data: PortfolioConstraintData | None = None,
) -> PortfolioOptimizationResult:
    """Construct a deterministic long-only portfolio under core-compatible limits.

    Supported methods are ``equal_weight``, ``minimum_variance``,
    ``risk_parity``, ``hrp``, and ``max_sharpe``.  ``max_sharpe`` deliberately
    requires explicit expected returns; the helper never invents an alpha
    forecast from an in-sample mean or silently falls back to another method.
    ``constraints`` and ``constraint_data`` are optional as a pair; when
    supplied, every returned target is rechecked before it is returned.
    """

    method = str(method).strip().lower()
    allowed = {"equal_weight", "minimum_variance", "risk_parity", "hrp", "max_sharpe"}
    if method not in allowed:
        raise PortfolioOptimizationError(f"unsupported portfolio method: {method}")
    target_gross = _finite_scalar(target_gross, "target_gross")
    max_weight = _finite_scalar(max_weight, "max_weight")
    if target_gross <= 0 or target_gross > 1:
        raise PortfolioOptimizationError("target_gross must be in (0, 1]")
    if max_weight <= 0 or max_weight > 1:
        raise PortfolioOptimizationError("max_weight must be in (0, 1]")
    if max_turnover is not None:
        max_turnover = _finite_scalar(max_turnover, "max_turnover")
        if max_turnover < 0 or max_turnover > 1:
            raise PortfolioOptimizationError("max_turnover must be in [0, 1]")
    if int(periods_per_year) < 1:
        raise PortfolioOptimizationError("periods_per_year must be positive")
    if int(minimum_observations) < 2:
        raise PortfolioOptimizationError("minimum_observations must be at least 2")

    constraint_set, data = _constraint_inputs(constraints, constraint_data)
    requires_constraint_covariance = bool(
        constraint_set
        and any(isinstance(item, RiskBudgetConstraint) for item in constraint_set.constraints)
    )
    required_history = int(minimum_observations)
    if method == "equal_weight" and constraint_set is not None:
        risk_minimums = [
            item.risk_model.minimum_observations
            for item in constraint_set.constraints
            if isinstance(item, RiskBudgetConstraint)
        ]
        if risk_minimums:
            required_history = min(risk_minimums)
    if constraint_set is not None and (
        method != "equal_weight" or requires_constraint_covariance
    ):
        assert data is not None
        returns = _returns_available_as_of(returns, data.returns_through)
    # Risk models need the dated returns before any row is dropped, so their
    # windows match the core's (constraints.estimate_risk_model).
    constraint_returns = _constraint_returns(returns) if requires_constraint_covariance else None
    frame, asset_names, dropped = _prepare_returns(
        returns,
        symbols=symbols,
        require_history=method != "equal_weight" or requires_constraint_covariance,
        minimum_observations=required_history,
    )
    asset_count = len(asset_names)
    if not asset_count:
        raise PortfolioOptimizationError("portfolio requires at least one symbol")
    if asset_count * max_weight + 1e-12 < target_gross:
        current = _aligned_current_weights(current_weights, asset_names)
        suggestions = (
            _suggestion(
                "max_weight", "max_weight", max_weight, target_gross / asset_count, +1,
                sufficient=False,
            ),
            _suggestion(
                "target_gross", "target_gross", target_gross, asset_count * max_weight, -1,
                sufficient=False,
            ),
        )
        for option, suggestion in enumerate(suggestions, start=1):
            suggestion["option"] = option
            suggested_gross = (
                suggestion["suggested"] if option == 2 else target_gross
            )
            suggested_cap = (
                suggestion["suggested"] if option == 1 else max_weight
            )
            suggestion["sufficient"] = (
                not requires_constraint_covariance
                and _gross_capacity_witness(
                    asset_names, current, constraint_set, data,
                    target_gross=suggested_gross, max_weight=suggested_cap,
                    max_turnover=max_turnover,
                )
            )
        note = (
            "each option is sufficient on its own"
            if all(item["sufficient"] for item in suggestions)
            else "an option without a verified feasible portfolio is not shown to be sufficient"
        )
        raise PortfolioOptimizationError(
            f"target_gross is infeasible for the number of symbols and max_weight; {note}",
            code="CONSTRAINTS_INFEASIBLE",
            conflicting_constraints=("max_weight", "target_gross"),
            suggestions=suggestions,
        )
    capacity_error = _risk_budget_capacity_error(constraint_set, data, asset_names)
    if capacity_error is not None:
        raise capacity_error
    current = _aligned_current_weights(current_weights, asset_names)
    bounds = [(0.0, max_weight) for _ in asset_names]
    initial = np.full(asset_count, target_gross / asset_count, dtype=float)
    constraint_problem = _build_constraint_problem(
        constraint_set,
        data,
        asset_names,
        constraint_returns,
        periods_per_year=int(periods_per_year),
    )
    covariance = None
    covariance_diagnostics: dict[str, Any] = {
        "covariance_adjusted": False,
        "covariance_min_eigenvalue_before": None,
    }

    try:
        if method == "equal_weight":
            candidate = initial
            solver = "closed_form"
            if max_turnover is not None or constraint_problem.solver_constraints:
                candidate = _project_weights(
                    candidate,
                    asset_names,
                    current,
                    target_gross,
                    bounds,
                    max_turnover,
                    portfolio_constraints=constraint_problem.solver_constraints,
                )
                solver = "SLSQP"
        else:
            covariance, covariance_diagnostics = _regularized_covariance(
                frame, int(periods_per_year)
            )
            if method == "hrp":
                candidate = _hrp_weights(covariance, asset_names) * target_gross
                candidate = _project_weights(
                    candidate,
                    asset_names,
                    current,
                    target_gross,
                    bounds,
                    max_turnover,
                    portfolio_constraints=constraint_problem.solver_constraints,
                )
                solver = "hierarchical_clustering+SLSQP_projection"
            else:
                if method == "minimum_variance":
                    def objective(weight: np.ndarray) -> float:
                        return float(weight @ covariance @ weight)
                elif method == "risk_parity":
                    def objective(weight: np.ndarray) -> float:
                        return _risk_parity_objective(weight, covariance)

                    volatility = np.sqrt(np.maximum(np.diag(covariance), 1e-16))
                    initial = target_gross * (1.0 / volatility) / np.sum(1.0 / volatility)
                else:
                    if expected_returns is None:
                        raise PortfolioOptimizationError(
                            "max_sharpe requires explicit expected_returns"
                        )
                    forecasts = _aligned_expected_returns(expected_returns, asset_names)
                    annual_rf = _finite_scalar(risk_free_rate, "risk_free_rate")

                    def objective(weight: np.ndarray) -> float:
                        volatility = math.sqrt(max(0.0, float(weight @ covariance @ weight)))
                        if volatility <= 1e-12:
                            return 1e12
                        return -float(
                            (weight @ forecasts - target_gross * annual_rf) / volatility
                        )

                candidate = _solve_weights(
                    objective,
                    initial,
                    asset_names,
                    current,
                    target_gross,
                    bounds,
                    max_turnover,
                    portfolio_constraints=constraint_problem.solver_constraints,
                )
                solver = "SLSQP"
    except _SolveFailure as failure:
        raise _solver_failure_error(
            failure,
            constraint_problem,
            asset_names,
            current,
            target_gross=target_gross,
            max_weight=max_weight,
            max_turnover=max_turnover,
        ) from None

    candidate = np.asarray(candidate, dtype=float)
    _validate_solution(candidate, target_gross, max_weight)
    turnover = _turnover(candidate, asset_names, current)
    if max_turnover is not None and turnover > max_turnover + 1e-7:
        raise PortfolioOptimizationError(
            "portfolio solution violates the requested turnover limit",
            code="SOLUTION_VIOLATES",
            conflicting_constraints=("max_turnover",),
        )
    weights = {
        symbol: float(weight)
        for symbol, weight in zip(asset_names, candidate)
        if weight > 1e-12
    }
    # Recheck the returned weights exactly as the core will: same weights, same
    # data, and risk models estimated over the securities they hold.
    checks, risk_models = _evaluate_optimizer_constraints(
        constraint_problem, weights, constraint_returns, periods_per_year=int(periods_per_year)
    )
    failures = [check for check in checks if check.status != "pass"]
    if failures:
        raise _failed_check_error(
            failures,
            constraint_problem,
            asset_names,
            current,
            target_gross=target_gross,
            max_weight=max_weight,
            max_turnover=max_turnover,
        )
    risk_contributions = _risk_contributions(candidate, covariance, asset_names)
    constraint_diagnostics: dict[str, Any] = {
        "constraint_checks": constraint_check_record(
            checks, max_bytes=OPTIMIZER_CHECK_RECORD_BYTES
        ),
        "binding_constraints": binding_checks(checks),
        "risk_models": risk_models,
        "unclassified_symbols": (
            unclassified_symbols([constraint_problem.constraint_set], constraint_problem.data, weights)
            if constraint_problem.constraint_set is not None and constraint_problem.data is not None
            else {}
        ),
    }
    return PortfolioOptimizationResult(
        weights=weights,
        diagnostics={
            "method": method,
            "solver": solver,
            "converged": True,
            "observations": int(len(frame)) if frame is not None else 0,
            "symbols": list(asset_names),
            "dropped_symbols": dropped,
            "target_gross": target_gross,
            "max_weight": max_weight,
            "max_turnover": max_turnover,
            "expected_turnover": turnover,
            "risk_contributions": risk_contributions,
            **constraint_diagnostics,
            **covariance_diagnostics,
        },
    )


@dataclass(frozen=True)
class _ConstraintProblem:
    constraint_set: PortfolioConstraintSet | None
    data: PortfolioConstraintData | None
    covariance_by_model: Mapping[RiskModelSpec, pd.DataFrame]
    solver_constraints: tuple[dict[str, Any], ...]


def _constraint_inputs(
    constraints: PortfolioConstraintSet | None,
    constraint_data: PortfolioConstraintData | None,
) -> tuple[PortfolioConstraintSet | None, PortfolioConstraintData | None]:
    if constraints is None and constraint_data is None:
        return None, None
    if not isinstance(constraints, PortfolioConstraintSet) or not isinstance(
        constraint_data, PortfolioConstraintData
    ):
        raise TypeError(
            "constraints and constraint_data must be supplied together as "
            "PortfolioConstraintSet and PortfolioConstraintData"
        )
    return constraints, constraint_data


def _build_constraint_problem(
    constraint_set: PortfolioConstraintSet | None,
    data: PortfolioConstraintData | None,
    asset_names: Sequence[str],
    returns: pd.DataFrame | None,
    *,
    periods_per_year: int,
) -> _ConstraintProblem:
    if constraint_set is None:
        return _ConstraintProblem(None, None, {}, ())
    assert data is not None
    validate_constraint_data(constraint_set, data, asset_names)
    covariances: dict[RiskModelSpec, pd.DataFrame] = {}
    for constraint in constraint_set.constraints:
        if not isinstance(constraint, RiskBudgetConstraint):
            continue
        if constraint.risk_model not in covariances:
            if returns is None:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_MISSING",
                    "risk-budget constraints require a returns matrix",
                    constraint_id=constraint.id,
                )
            covariances[constraint.risk_model] = estimate_risk_model(
                returns,
                asset_names,
                constraint.risk_model,
                as_of=data.returns_through,
                periods_per_year=periods_per_year,
            ).covariance
    return _ConstraintProblem(
        constraint_set,
        data,
        covariances,
        tuple(_solver_constraint_functions(constraint_set, data, asset_names, covariances)),
    )


def _constraint_returns(returns: pd.DataFrame | None) -> pd.DataFrame | None:
    """Dated returns with normalized symbol columns and no rows dropped."""

    if returns is None:
        return None
    frame = pd.DataFrame(returns).copy()
    frame.columns = [str(value).strip().upper() for value in frame.columns]
    return frame.apply(pd.to_numeric, errors="coerce").replace([np.inf, -np.inf], np.nan)


def _solver_constraint_functions(
    constraint_set: PortfolioConstraintSet,
    data: PortfolioConstraintData,
    asset_names: Sequence[str],
    covariances: Mapping[RiskModelSpec, pd.DataFrame],
) -> list[dict[str, Any]]:
    """Translate the public constraint objects into SLSQP inequalities.

    Each function returns a non-negative value when satisfied.  The same dated
    classification, benchmark, and covariance inputs are passed to the final
    shared evaluator, so enforcement and reported checks use one definition.
    """

    index = {symbol: position for position, symbol in enumerate(asset_names)}
    functions: list[dict[str, Any]] = []
    for constraint in constraint_set.constraints:
        if isinstance(constraint, GroupWeightConstraint):
            group_map = data.group_map(
                constraint.classification,
                asset_names,
                missing_policy=constraint.missing_policy,
                constraint_id=constraint.id,
            )
            for subject in group_subjects(constraint, data, group_map):
                positions = np.array(
                    [index[symbol] for symbol, group in group_map.items() if group == subject],
                    dtype=int,
                )
                functions.extend(
                    _bounded_weight_functions(
                        positions,
                        0.0,
                        group_lower_bound(constraint, subject),
                        constraint.upper,
                    )
                )
            continue

        if isinstance(constraint, BenchmarkDeviationConstraint):
            benchmark = data.benchmarks[constraint.benchmark]
            if constraint.classification is None:
                subjects = constraint.groups or tuple(sorted(set(asset_names) | set(benchmark.weights)))
                for subject in subjects:
                    position = index.get(subject)
                    benchmark_weight = benchmark.weights.get(subject, 0.0)
                    functions.extend(
                        _bounded_weight_functions(
                            # A benchmark member outside the universe holds
                            # zero weight; an empty index must still be integer.
                            np.array([] if position is None else [position], dtype=int),
                            -benchmark_weight,
                            -constraint.max_abs_deviation,
                            constraint.max_abs_deviation,
                        )
                    )
            else:
                relevant = list(asset_names) + [
                    symbol for symbol, weight in benchmark.weights.items() if weight > 0
                ]
                group_map = data.group_map(
                    constraint.classification,
                    relevant,
                    missing_policy=constraint.missing_policy,
                    constraint_id=constraint.id,
                )
                subjects = constraint.groups or tuple(sorted(set(group_map.values())))
                for subject in subjects:
                    positions = np.array(
                        [index[symbol] for symbol in asset_names if group_map[symbol] == subject],
                        dtype=int,
                    )
                    benchmark_weight = sum(
                        weight
                        for symbol, weight in benchmark.weights.items()
                        if group_map.get(symbol) == subject
                    )
                    functions.extend(
                        _bounded_weight_functions(
                            positions,
                            -benchmark_weight,
                            -constraint.max_abs_deviation,
                            constraint.max_abs_deviation,
                        )
                    )
            continue

        if isinstance(constraint, RiskBudgetConstraint):
            covariance = covariances[constraint.risk_model].to_numpy(dtype=float)
            for positions in _risk_budget_positions(constraint, data, asset_names).values():
                functions.append(_risk_budget_function(positions, covariance, constraint.upper))
    return functions


def _risk_budget_positions(
    constraint: RiskBudgetConstraint,
    data: PortfolioConstraintData,
    asset_names: Sequence[str],
) -> dict[str, np.ndarray]:
    """Candidate positions in each subject of a risk budget."""

    index = {symbol: position for position, symbol in enumerate(asset_names)}
    if constraint.classification is None:
        subjects = constraint.groups or tuple(asset_names)
        return {
            subject: np.array([] if subject not in index else [index[subject]], dtype=int)
            for subject in subjects
        }
    group_map = data.group_map(
        constraint.classification,
        asset_names,
        missing_policy=constraint.missing_policy,
        constraint_id=constraint.id,
    )
    return {
        subject: np.array(
            [index[symbol] for symbol, group in group_map.items() if group == subject],
            dtype=int,
        )
        for subject in group_subjects(constraint, data, group_map)
    }


def _risk_budget_capacity_error(
    constraint_set: PortfolioConstraintSet | None,
    data: PortfolioConstraintData | None,
    asset_names: Sequence[str],
) -> PortfolioOptimizationError | None:
    """Report a risk budget that cannot hold whatever the weights are.

    Risk contributions sum to 1.  When a budget's subjects cover every
    candidate, at most ``n`` of them (those with a candidate) share that total,
    so an upper limit below ``1 / n`` cannot hold.  Raising it to ``1 / n`` is
    necessary, not sufficient: the other rules may still conflict.
    """

    if constraint_set is None or data is None:
        return None
    conflicting: list[str] = []
    suggestions: list[dict[str, Any]] = []
    details: list[str] = []
    for constraint in constraint_set.constraints:
        if not isinstance(constraint, RiskBudgetConstraint):
            continue
        position_sets = [
            positions
            for positions in _risk_budget_positions(constraint, data, asset_names).values()
            if positions.size
        ]
        covered = set().union(*(positions.tolist() for positions in position_sets))
        count = len(position_sets)
        if len(covered) < len(asset_names) or count * constraint.upper >= 1.0 - 1e-12:
            continue
        conflicting.append(constraint.id)
        details.append(
            f"{constraint.id}: {count} subjects x upper {constraint.upper:g} < 1"
        )
        suggestions.append(
            {
                "option": len(suggestions) + 1,
                **_suggestion(
                    constraint.id, "upper", constraint.upper, 1.0 / count, +1, sufficient=False
                ),
            }
        )
    if not conflicting:
        return None
    return PortfolioOptimizationError(
        "risk budgets cannot hold for any weights, because risk contributions sum to 1 ("
        + "; ".join(details)
        + "); raising each upper to at least 1/n is necessary (not applied)",
        code="CONSTRAINTS_INFEASIBLE",
        conflicting_constraints=conflicting,
        suggestions=suggestions,
    )


def _bounded_weight_functions(
    positions: np.ndarray,
    offset: float,
    lower: float | None,
    upper: float | None,
) -> list[dict[str, Any]]:
    def actual(weights: np.ndarray) -> float:
        return float(weights[positions].sum() + offset)

    functions: list[dict[str, Any]] = []
    if lower is not None:
        functions.append({"type": "ineq", "fun": lambda weights, bound=lower: actual(weights) - bound})
    if upper is not None:
        functions.append({"type": "ineq", "fun": lambda weights, bound=upper: bound - actual(weights)})
    return functions


def _risk_budget_function(
    positions: np.ndarray, covariance: np.ndarray, upper: float
) -> dict[str, Any]:
    def remaining(weights: np.ndarray) -> float:
        variance = float(weights @ covariance @ weights)
        if variance <= 1e-20:
            return -1.0
        contribution = float(weights[positions] @ (covariance @ weights)[positions] / variance)
        return upper - contribution

    return {"type": "ineq", "fun": remaining}


def _evaluate_optimizer_constraints(
    problem: _ConstraintProblem,
    weights: Mapping[str, float],
    returns: pd.DataFrame | None,
    *,
    periods_per_year: int,
) -> tuple[tuple[ConstraintCheck, ...], list[dict[str, Any]]]:
    """Check returned weights; risk models cover the held securities, as in the core."""

    if problem.constraint_set is None:
        return (), []
    assert problem.data is not None
    held = sorted(symbol for symbol, weight in weights.items() if weight != 0.0)
    estimates = (
        estimate_risk_models(
            [problem.constraint_set],
            returns,
            held,
            as_of=problem.data.returns_through,
            periods_per_year=periods_per_year,
        )
        if returns is not None and held
        else {}
    )
    checks = evaluate_constraints(
        problem.constraint_set,
        problem.data,
        weights,
        layer="strategy",
        stage="optimizer",
        covariance_by_model={spec: estimate.covariance for spec, estimate in estimates.items()},
    )
    return checks, [dict(estimate.diagnostics) for estimate in estimates.values()]


class _SolveFailure(Exception):
    """Internal: the solver could not produce weights; carries its status."""

    def __init__(self, message: str, solver: Mapping[str, Any]) -> None:
        super().__init__(message)
        self.solver = dict(solver)


def _suggestion(
    constraint_id: str,
    bound: str,
    current: float,
    required: float,
    direction: int,
    *,
    subject: str | None = None,
    sufficient: bool = True,
) -> dict[str, Any]:
    """One adjustment that the user may choose to make; never applied automatically.

    ``sufficient`` says whether the adjustment, with the other limits of its
    option, makes every rule feasible.  It is False when risk budgets were not
    part of the check or feasibility has not been established.
    """

    # Round outward to 0.01 percentage point so the suggested limit is sufficient.
    scaled = required * 10_000.0
    rounded = (math.ceil(scaled - 1e-6) if direction > 0 else math.floor(scaled + 1e-6)) / 10_000.0
    suggested = min(1.0, max(0.0, rounded))
    return {
        "constraint_id": constraint_id,
        "subject": subject,
        "bound": bound,
        "current": current,
        "suggested": suggested,
        "change": round(suggested - current, 10),
        "sufficient": sufficient,
    }


def _describe_suggestions(suggestions: Sequence[Mapping[str, Any]]) -> str:
    """Render suggestions as "option 1: ... | option 2: ..."."""

    options: dict[int, list[str]] = {}
    for item in suggestions:
        name = item["constraint_id"] + (f"/{item['subject']}" if item.get("subject") else "")
        options.setdefault(int(item.get("option", 1)), []).append(
            f"{name} {item['bound']} {item['current']:g} -> {item['suggested']:g}"
        )
    return " | ".join(f"option {key}: " + "; ".join(parts) for key, parts in sorted(options.items()))


def _gross_capacity_witness(
    asset_names: Sequence[str],
    current: pd.Series,
    constraint_set: PortfolioConstraintSet | None,
    data: PortfolioConstraintData | None,
    *,
    target_gross: float,
    max_weight: float,
    max_turnover: float | None,
) -> bool:
    """Certify a capacity adjustment only with an explicitly feasible target.

    At the exact capacity boundary all candidate weights must be equal.
    Rounding an adjustment outward may create slack; if this witness fails,
    feasibility remains unverified rather than falsely being guaranteed.
    Risk budgets are excluded by the caller.
    """

    if target_gross <= 0:
        return False
    weights = np.full(len(asset_names), target_gross / len(asset_names), dtype=float)
    if weights[0] > max_weight + 1e-12:
        return False
    if max_turnover is not None and _turnover(weights, asset_names, current) > max_turnover + 1e-7:
        return False
    if constraint_set is None:
        return True
    assert data is not None
    try:
        checks = evaluate_constraints(
            constraint_set, data, dict(zip(asset_names, weights)),
            layer="strategy", stage="optimizer",
        )
    except PortfolioConstraintError:
        # Missing or stale inputs cannot establish sufficiency.
        return False
    return all(check.status == "pass" for check in checks)


def _options_note(problem: _ConstraintProblem) -> str:
    """How far the linear adjustment options go, for the error message."""

    risk_budgets = _risk_budget_ids(problem)
    if not risk_budgets:
        return "not applied, each sufficient on its own"
    return (
        "not applied; each resolves the conflict among the linear limits only, "
        f"risk budgets {', '.join(risk_budgets)} were not checked and may still conflict"
    )


def _solver_failure_error(
    failure: _SolveFailure,
    problem: _ConstraintProblem,
    asset_names: Sequence[str],
    current: pd.Series,
    *,
    target_gross: float,
    max_weight: float,
    max_turnover: float | None,
) -> PortfolioOptimizationError:
    diagnosis = _diagnose_linear_infeasibility(
        problem,
        asset_names,
        current,
        target_gross=target_gross,
        max_weight=max_weight,
        max_turnover=max_turnover,
    )
    if diagnosis is not None:
        conflicting, suggestions = diagnosis
        return PortfolioOptimizationError(
            "portfolio constraints are infeasible together; adjustment options "
            f"({_options_note(problem)}): {_describe_suggestions(suggestions)}",
            code="CONSTRAINTS_INFEASIBLE",
            conflicting_constraints=conflicting,
            solver=failure.solver,
            suggestions=suggestions,
        )
    risk_budgets = _risk_budget_ids(problem)
    note = (
        "; the linear limits are jointly feasible, so the nonlinear risk budgets "
        f"{', '.join(risk_budgets)} may conflict with them"
        if risk_budgets
        else ""
    )
    return PortfolioOptimizationError(
        f"{failure}{note}",
        code="SOLVER_FAILED",
        conflicting_constraints=risk_budgets,
        solver=failure.solver,
    )


def _failed_check_error(
    failures: Sequence[ConstraintCheck],
    problem: _ConstraintProblem,
    asset_names: Sequence[str],
    current: pd.Series,
    *,
    target_gross: float,
    max_weight: float,
    max_turnover: float | None,
) -> PortfolioOptimizationError:
    subjects = ", ".join(f"{check.constraint_id}:{check.subject}" for check in failures)
    diagnosis = _diagnose_linear_infeasibility(
        problem,
        asset_names,
        current,
        target_gross=target_gross,
        max_weight=max_weight,
        max_turnover=max_turnover,
    )
    if diagnosis is not None:
        conflicting, suggestions = diagnosis
        return PortfolioOptimizationError(
            f"portfolio constraints are infeasible together ({subjects}); adjustment options "
            f"({_options_note(problem)}): {_describe_suggestions(suggestions)}",
            code="CONSTRAINTS_INFEASIBLE",
            conflicting_constraints=conflicting,
            checks=failures,
            suggestions=suggestions,
        )
    return PortfolioOptimizationError(
        f"optimizer solution fails its own constraint checks: {subjects}",
        code="SOLUTION_VIOLATES",
        conflicting_constraints=sorted({check.constraint_id for check in failures}),
        checks=failures,
    )


def _risk_budget_ids(problem: _ConstraintProblem) -> list[str]:
    if problem.constraint_set is None:
        return []
    return [
        constraint.id
        for constraint in problem.constraint_set.constraints
        if isinstance(constraint, RiskBudgetConstraint)
    ]


def _diagnose_linear_infeasibility(
    problem: _ConstraintProblem,
    asset_names: Sequence[str],
    current: pd.Series,
    *,
    target_gross: float,
    max_weight: float,
    max_turnover: float | None,
) -> tuple[list[str], list[dict[str, Any]]] | None:
    """Find the smallest relaxation that makes the linear limits jointly feasible.

    Each linear limit (single-name cap, group weights, benchmark deviations, and
    turnover) gets an elastic variable that lets it be exceeded; a linear program
    minimizes their total.  A zero optimum means the linear limits can all hold.
    Otherwise the non-zero elastics name the conflicting limits and how far each
    would have to move.  Risk budgets are nonlinear and are not part of this test.
    """

    count = len(asset_names)
    index = {symbol: position for position, symbol in enumerate(asset_names)}
    # Each elastic group: (description, rows) with rows as (coefficients over w, rhs);
    # a row reads  coefficients . w - elastic <= rhs.
    groups: list[tuple[dict[str, Any], list[tuple[np.ndarray, float]]]] = []

    def unit(positions: Sequence[int], sign: float = 1.0) -> np.ndarray:
        row = np.zeros(count)
        row[list(positions)] = sign
        return row

    groups.append(
        (
            {"constraint_id": "max_weight", "bound": "max_weight", "current": max_weight, "direction": 1, "scale": 1.0},
            [(unit([position]), max_weight) for position in range(count)],
        )
    )
    constraint_set, data = problem.constraint_set, problem.data
    if constraint_set is not None and data is not None:
        for constraint in constraint_set.constraints:
            if isinstance(constraint, GroupWeightConstraint):
                group_map = data.group_map(
                    constraint.classification,
                    asset_names,
                    missing_policy=constraint.missing_policy,
                    constraint_id=constraint.id,
                )
                for subject in group_subjects(constraint, data, group_map):
                    members = [index[symbol] for symbol, group in group_map.items() if group == subject]
                    lower = group_lower_bound(constraint, subject)
                    if constraint.upper is not None:
                        groups.append(
                            (
                                {"constraint_id": constraint.id, "subject": subject, "bound": "upper", "current": constraint.upper, "direction": 1, "scale": 1.0},
                                [(unit(members), constraint.upper)],
                            )
                        )
                    if lower is not None:
                        groups.append(
                            (
                                {"constraint_id": constraint.id, "subject": subject, "bound": "lower", "current": lower, "direction": -1, "scale": 1.0},
                                [(unit(members, -1.0), -lower)],
                            )
                        )
            elif isinstance(constraint, BenchmarkDeviationConstraint):
                benchmark = data.benchmarks[constraint.benchmark]
                limit = constraint.max_abs_deviation
                if constraint.classification is None:
                    subjects = constraint.groups or tuple(sorted(set(asset_names) | set(benchmark.weights)))
                    pairs = [
                        (subject, [index[subject]] if subject in index else [], benchmark.weights.get(subject, 0.0))
                        for subject in subjects
                    ]
                else:
                    relevant = list(asset_names) + [
                        symbol for symbol, weight in benchmark.weights.items() if weight > 0
                    ]
                    group_map = data.group_map(
                        constraint.classification,
                        relevant,
                        missing_policy=constraint.missing_policy,
                        constraint_id=constraint.id,
                    )
                    subjects = constraint.groups or tuple(sorted(set(group_map.values())))
                    pairs = [
                        (
                            subject,
                            [index[symbol] for symbol in asset_names if group_map[symbol] == subject],
                            sum(
                                weight
                                for symbol, weight in benchmark.weights.items()
                                if group_map.get(symbol) == subject
                            ),
                        )
                        for subject in subjects
                    ]
                for subject, members, benchmark_weight in pairs:
                    groups.append(
                        (
                            {"constraint_id": constraint.id, "subject": subject, "bound": "max_abs_deviation", "current": limit, "direction": 1, "scale": 1.0},
                            [
                                (unit(members), limit + benchmark_weight),
                                (unit(members, -1.0), limit - benchmark_weight),
                            ],
                        )
                    )

    turnover_rows = 0
    turnover_budget = 0.0
    if max_turnover is not None:
        held = current.reindex(asset_names, fill_value=0.0).to_numpy(dtype=float)
        outside = float(current.loc[~current.index.isin(asset_names)].sum())
        cash_change = abs(target_gross - float(current.sum()))
        turnover_budget = 2.0 * max_turnover - outside - cash_change
        turnover_rows = count

    elastic_count = len(groups) + (1 if max_turnover is not None else 0)
    width = count + turnover_rows + elastic_count
    a_ub: list[np.ndarray] = []
    b_ub: list[float] = []
    for elastic, (_meta, rows) in enumerate(groups):
        for coefficients, rhs in rows:
            row = np.zeros(width)
            row[:count] = coefficients
            row[count + turnover_rows + elastic] = -1.0
            a_ub.append(row)
            b_ub.append(rhs)
    if max_turnover is not None:
        for position in range(count):
            # |w_i - held_i| <= t_i, as two hard rows.
            row = np.zeros(width)
            row[position], row[count + position] = 1.0, -1.0
            a_ub.append(row)
            b_ub.append(float(held[position]))
            row = np.zeros(width)
            row[position], row[count + position] = -1.0, -1.0
            a_ub.append(row)
            b_ub.append(-float(held[position]))
        row = np.zeros(width)
        row[count : count + turnover_rows] = 1.0
        row[-1] = -1.0
        a_ub.append(row)
        b_ub.append(turnover_budget)
    metas = [meta for meta, _rows in groups]
    if max_turnover is not None:
        # The turnover elastic is in one-way trade units, twice the turnover limit.
        metas.append(
            {"constraint_id": "max_turnover", "bound": "max_turnover", "current": max_turnover, "direction": 1, "scale": 0.5}
        )
    a_eq = np.zeros((1, width))
    a_eq[0, :count] = 1.0
    # Relaxations are compared in the units of each limit, so every limit is
    # treated alike: hard constraints carry no priority order (contract 14.6).
    cost = np.zeros(width)
    cost[count + turnover_rows :] = [meta["scale"] for meta in metas]
    elastic_offset = count + turnover_rows

    def smallest_relaxation(frozen: frozenset[int]) -> list[tuple[float, dict[str, Any]]] | None:
        bounds = [(0.0, None)] * width
        for elastic in frozen:
            bounds[elastic_offset + elastic] = (0.0, 0.0)
        result = linprog(
            cost,
            A_ub=np.vstack(a_ub),
            b_ub=np.asarray(b_ub),
            A_eq=a_eq,
            b_eq=np.asarray([target_gross]),
            bounds=bounds,
            method="highs",
        )
        if result.status != 0:
            return None
        relaxed = [
            (float(value) * meta["scale"], position)
            for position, (value, meta) in enumerate(zip(result.x[elastic_offset:], metas))
            if float(value) > 1e-9
        ]
        return [(amount, {**metas[position], "_position": position}) for amount, position in relaxed]

    primary = smallest_relaxation(frozenset())
    if not primary:
        return None
    # Alternatives: the smallest relaxation that leaves one limit of the primary
    # option untouched, so the user can choose which limit to move.
    options = [primary]
    seen = {frozenset(meta["_position"] for _amount, meta in primary)}
    for _amount, meta in primary:
        alternative = smallest_relaxation(frozenset({meta["_position"]}))
        if alternative:
            key = frozenset(item["_position"] for _value, item in alternative)
            if key not in seen:
                seen.add(key)
                options.append(alternative)
        if len(options) >= 4:
            break

    suggestions: list[dict[str, Any]] = []
    conflicting: list[str] = []
    # Risk budgets are nonlinear and outside this program: with any active,
    # an option only resolves the conflict among the linear limits.
    risk_budgets = _risk_budget_ids(problem)
    for option, relaxed in enumerate(options, start=1):
        relaxed.sort(
            key=lambda item: (item[0], item[1]["constraint_id"], str(item[1].get("subject")))
        )
        for amount, meta in relaxed:
            suggestions.append(
                {
                    "option": option,
                    **_suggestion(
                        meta["constraint_id"],
                        meta["bound"],
                        meta["current"],
                        meta["current"] + meta["direction"] * amount,
                        meta["direction"],
                        subject=meta.get("subject"),
                        sufficient=not risk_budgets,
                    ),
                }
            )
            conflicting.append(meta["constraint_id"])
    return list(dict.fromkeys(conflicting)), suggestions


def _prepare_returns(
    returns: pd.DataFrame | None,
    *,
    symbols: Sequence[str] | None,
    require_history: bool,
    minimum_observations: int,
) -> tuple[pd.DataFrame | None, list[str], list[str]]:
    requested = _normalized_symbols(symbols or ())
    if returns is None:
        if require_history:
            raise PortfolioOptimizationError(
                "the selected method requires a returns matrix", code="INSUFFICIENT_HISTORY"
            )
        return None, requested, []
    frame = pd.DataFrame(returns).copy()
    normalized_columns = [str(value).strip().upper() for value in frame.columns]
    if not all(normalized_columns) or len(set(normalized_columns)) != len(normalized_columns):
        raise PortfolioOptimizationError("returns columns must normalize to unique symbols")
    frame.columns = normalized_columns
    if requested:
        missing = sorted(set(requested) - set(frame.columns))
        if missing:
            raise PortfolioOptimizationError(f"returns are missing requested symbols: {missing}")
        frame = frame[requested]
    numeric = frame.apply(pd.to_numeric, errors="coerce").replace([np.inf, -np.inf], np.nan)
    if not require_history:
        return numeric, list(numeric.columns), []
    adequate = [
        symbol for symbol in numeric.columns if int(numeric[symbol].notna().sum()) >= minimum_observations
    ]
    dropped = [symbol for symbol in numeric.columns if symbol not in adequate]
    numeric = numeric[adequate].dropna(how="any")
    if require_history and len(numeric) < minimum_observations:
        raise PortfolioOptimizationError(
            f"portfolio requires at least {minimum_observations} complete return observations; got {len(numeric)}",
            code="INSUFFICIENT_HISTORY",
        )
    return numeric, list(numeric.columns), dropped


def _returns_available_as_of(
    returns: pd.DataFrame | None, as_of: dt.date
) -> pd.DataFrame | None:
    """Keep only returns known when the decision is made.

    ``as_of`` is the constraint data's ``returns_through``: the decision date
    at the close, the previous session at the open.  Constraint-aware
    covariance estimates must be reproducible from that cutoff, so an undated
    return matrix is not sufficient.  Rows after it are excluded rather than
    treated as usable history.
    """

    if returns is None:
        return None
    frame = pd.DataFrame(returns)
    index = frame.index
    if isinstance(index, pd.DatetimeIndex):
        dates = index
    elif all(isinstance(value, (dt.date, dt.datetime, pd.Timestamp)) for value in index):
        dates = pd.DatetimeIndex(index)
    else:
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID",
            "constraint-aware optimization requires returns with a date index",
        )
    if dates.isna().any():
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID",
            "constraint-aware optimization returns index contains missing dates",
        )
    if dates.tz is not None:
        dates = dates.tz_localize(None)
    return frame.loc[dates.normalize() <= pd.Timestamp(as_of)].copy()


def _normalized_symbols(values: Sequence[str]) -> list[str]:
    symbols = [str(value).strip().upper() for value in values]
    if not all(symbols) or len(set(symbols)) != len(symbols):
        raise PortfolioOptimizationError("symbols must be non-empty and unique")
    return symbols


def _regularized_covariance(
    returns: pd.DataFrame, periods_per_year: int
) -> tuple[np.ndarray, dict[str, Any]]:
    covariance = returns.cov().to_numpy(dtype=float) * float(periods_per_year)
    covariance = (covariance + covariance.T) / 2.0
    if not np.isfinite(covariance).all():
        raise PortfolioOptimizationError(
            "covariance matrix contains non-finite values", code="COVARIANCE_INVALID"
        )
    eigenvalues, eigenvectors = np.linalg.eigh(covariance)
    minimum_before = float(eigenvalues.min())
    floor = max(float(eigenvalues.max()) * 1e-10, 1e-12)
    adjusted = bool(minimum_before < floor)
    if adjusted:
        covariance = eigenvectors @ np.diag(np.maximum(eigenvalues, floor)) @ eigenvectors.T
        covariance = (covariance + covariance.T) / 2.0
    return covariance, {
        "covariance_adjusted": adjusted,
        "covariance_min_eigenvalue_before": minimum_before,
    }


def _aligned_current_weights(
    values: pd.Series | Mapping[str, float] | None, asset_names: Sequence[str]
) -> pd.Series:
    if values is None:
        return pd.Series(dtype=float)
    series = pd.to_numeric(pd.Series(values), errors="coerce")
    series.index = [str(value).strip().upper() for value in series.index]
    if series.index.duplicated().any() or series.isna().any() or (series < 0).any():
        raise PortfolioOptimizationError("current_weights must be finite, non-negative, and unique")
    if float(series.sum()) > 1.0 + 1e-9:
        raise PortfolioOptimizationError("current_weights gross exposure cannot exceed 1")
    return series.astype(float)


def _aligned_expected_returns(
    values: pd.Series | Mapping[str, float], asset_names: Sequence[str]
) -> np.ndarray:
    series = pd.to_numeric(pd.Series(values), errors="coerce")
    series.index = [str(value).strip().upper() for value in series.index]
    if series.index.duplicated().any():
        raise PortfolioOptimizationError("expected_returns symbols must be unique")
    aligned = series.reindex(asset_names)
    if aligned.isna().any() or not np.isfinite(aligned.to_numpy(dtype=float)).all():
        missing = aligned.index[aligned.isna()].tolist()
        raise PortfolioOptimizationError(f"expected_returns are incomplete: {missing}")
    return aligned.to_numpy(dtype=float)


def _solve_weights(
    objective: Any,
    initial: np.ndarray,
    asset_names: Sequence[str],
    current: pd.Series,
    target_gross: float,
    bounds: list[tuple[float, float]],
    max_turnover: float | None,
    *,
    portfolio_constraints: Sequence[dict[str, Any]] = (),
) -> np.ndarray:
    count = len(asset_names)
    start = np.asarray(initial, dtype=float)
    solver_bounds = list(bounds)
    equality_gradient = np.ones(count)
    constraints: list[dict[str, Any]] = [
        {
            "type": constraint["type"],
            "fun": lambda value, function=constraint["fun"]: function(value[:count]),
        }
        for constraint in portfolio_constraints
    ]
    if max_turnover is not None:
        held = current.reindex(asset_names, fill_value=0.0).to_numpy(dtype=float)
        outside = float(current.loc[~current.index.isin(asset_names)].sum())
        cash_change = abs(target_gross - float(current.sum()))
        budget = 2.0 * max_turnover - outside - cash_change
        if budget < -1e-12:
            raise _SolveFailure(
                "requested turnover limit is infeasible",
                {"status": "not_started", "message": "turnover budget is negative", "iterations": 0},
            )
        budget = max(0.0, budget)
        # Auxiliary trades bound |weight - held| with linear inequalities.
        # This is the exact L1 limit, including exited positions and cash,
        # without an absolute-value kink at unchanged portfolio weights.
        start = np.concatenate([start, np.abs(start - held)])
        solver_bounds.extend([(0.0, None)] * count)
        equality_gradient = np.concatenate([np.ones(count), np.zeros(count)])
        trade_jacobian = np.vstack([
            np.hstack([-np.eye(count), np.eye(count)]),
            np.hstack([np.eye(count), np.eye(count)]),
            np.concatenate([np.zeros(count), -np.ones(count)])[None, :],
        ])

        def trade_limits(value: np.ndarray) -> np.ndarray:
            change = value[:count] - held
            trades = value[count:]
            return np.concatenate([trades - change, trades + change,
                                   [budget - float(trades.sum())]])

        constraints.append({"type": "ineq", "fun": trade_limits,
                            "jac": lambda _value: trade_jacobian})
    constraints.append({
        "type": "eq",
        "fun": lambda value: float(np.sum(value[:count]) - target_gross),
        "jac": lambda _value: equality_gradient,
    })
    result = minimize(
        lambda value: objective(value[:count]),
        start,
        method="SLSQP",
        bounds=solver_bounds,
        constraints=constraints,
        options={"maxiter": 2_000, "ftol": 1e-12},
    )
    if not result.success:
        raise _SolveFailure(
            f"portfolio optimization did not converge: {result.message}",
            {
                "status": getattr(result, "status", None),
                "message": str(result.message),
                "iterations": int(getattr(result, "nit", 0) or 0),
            },
        )
    return np.asarray(result.x[:count], dtype=float)


def _project_weights(
    candidate: np.ndarray,
    asset_names: Sequence[str],
    current: pd.Series,
    target_gross: float,
    bounds: list[tuple[float, float]],
    max_turnover: float | None,
    *,
    portfolio_constraints: Sequence[dict[str, Any]] = (),
) -> np.ndarray:
    target = np.asarray(candidate, dtype=float)
    return _solve_weights(
        lambda weight: float(np.sum((weight - target) ** 2)),
        np.full(len(asset_names), target_gross / len(asset_names), dtype=float),
        asset_names,
        current,
        target_gross,
        bounds,
        max_turnover,
        portfolio_constraints=portfolio_constraints,
    )


def _turnover(
    weights: np.ndarray, asset_names: Sequence[str], current: pd.Series
) -> float:
    target = pd.Series(np.asarray(weights, dtype=float), index=asset_names)
    all_symbols = target.index.union(current.index)
    target_aligned = target.reindex(all_symbols, fill_value=0.0)
    current_aligned = current.reindex(all_symbols, fill_value=0.0)
    target_cash = 1.0 - float(target.sum())
    current_cash = 1.0 - float(current.sum())
    return float(
        ((target_aligned - current_aligned).abs().sum() + abs(target_cash - current_cash))
        / 2.0
    )


def _risk_parity_objective(weights: np.ndarray, covariance: np.ndarray) -> float:
    variance = float(weights @ covariance @ weights)
    if variance <= 1e-20:
        return 1e12
    contributions = weights * (covariance @ weights) / variance
    target = np.full(len(weights), 1.0 / len(weights))
    return float(np.sum((contributions - target) ** 2))


def _hrp_weights(covariance: np.ndarray, asset_names: Sequence[str]) -> np.ndarray:
    if len(asset_names) == 1:
        return np.ones(1, dtype=float)
    volatility = np.sqrt(np.maximum(np.diag(covariance), 1e-16))
    correlation = covariance / np.outer(volatility, volatility)
    correlation = np.clip((correlation + correlation.T) / 2.0, -1.0, 1.0)
    np.fill_diagonal(correlation, 1.0)
    distance = np.sqrt(np.maximum(0.0, (1.0 - correlation) / 2.0))
    hierarchy = linkage(squareform(distance, checks=False), method="single")
    order = [int(index) for index in leaves_list(hierarchy)]
    allocations = pd.Series(1.0, index=order, dtype=float)
    clusters: list[list[int]] = [order]
    while clusters:
        next_clusters: list[list[int]] = []
        for cluster in clusters:
            if len(cluster) <= 1:
                continue
            split = len(cluster) // 2
            left, right = cluster[:split], cluster[split:]
            left_variance = _cluster_variance(covariance, left)
            right_variance = _cluster_variance(covariance, right)
            total = left_variance + right_variance
            if total <= 1e-20:
                alpha = 0.5
            else:
                alpha = 1.0 - left_variance / total
            allocations.loc[left] *= alpha
            allocations.loc[right] *= 1.0 - alpha
            next_clusters.extend([left, right])
        clusters = next_clusters
    return allocations.reindex(range(len(asset_names))).to_numpy(dtype=float)


def _cluster_variance(covariance: np.ndarray, indices: Sequence[int]) -> float:
    matrix = covariance[np.ix_(indices, indices)]
    inverse_variance = 1.0 / np.maximum(np.diag(matrix), 1e-16)
    weights = inverse_variance / inverse_variance.sum()
    return float(weights @ matrix @ weights)


def _risk_contributions(
    weights: np.ndarray,
    covariance: np.ndarray | None,
    asset_names: Sequence[str],
) -> dict[str, float | None]:
    if covariance is None:
        return {symbol: None for symbol in asset_names}
    labelled_covariance = pd.DataFrame(covariance, index=asset_names, columns=asset_names)
    contributions = calculate_risk_contributions(
        {symbol: float(weight) for symbol, weight in zip(asset_names, weights)},
        labelled_covariance,
    )
    if contributions is None:
        return {symbol: None for symbol in asset_names}
    return contributions


def _validate_solution(weights: np.ndarray, target_gross: float, max_weight: float) -> None:
    if not np.isfinite(weights).all() or (weights < -1e-9).any():
        raise PortfolioOptimizationError("optimizer returned invalid weights", code="SOLVER_FAILED")
    if abs(float(weights.sum()) - target_gross) > 1e-7:
        raise PortfolioOptimizationError(
            "optimizer did not satisfy target_gross", code="SOLUTION_VIOLATES"
        )
    if float(weights.max()) > max_weight + 1e-7:
        raise PortfolioOptimizationError(
            "optimizer did not satisfy max_weight", code="SOLUTION_VIOLATES"
        )


def _finite_scalar(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise PortfolioOptimizationError(f"{name} must be numeric")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise PortfolioOptimizationError(f"{name} must be numeric") from exc
    if not math.isfinite(numeric):
        raise PortfolioOptimizationError(f"{name} must be finite")
    return numeric


__all__ = [
    "FactorNeutralizationResult",
    "PortfolioOptimizationError",
    "PortfolioOptimizationResult",
    "neutralize_factor_scores",
    "optimize_portfolio",
]

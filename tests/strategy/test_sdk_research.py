from __future__ import annotations

import datetime as dt
import json

import numpy as np
import pandas as pd
import pytest

import alphalab.sdk.v1.research as research_module
from alphalab.portfolio import EqualWeightOptimizer
from alphalab.sdk.v1 import (
    BenchmarkDeviationConstraint,
    GroupWeightConstraint,
    PortfolioConstraintData,
    PortfolioConstraintError,
    PortfolioConstraintSet,
    PortfolioOptimizationError,
    RiskBudgetConstraint,
    RiskModelSpec,
    neutralize_factor_scores,
    optimize_portfolio,
)
from alphalab.sdk.v1.constraints import BenchmarkSnapshot, ClassificationSnapshot


def _returns() -> pd.DataFrame:
    rng = np.random.default_rng(42)
    common = rng.normal(0.0002, 0.006, 180)
    return pd.DataFrame(
        {
            "A": common + rng.normal(0, 0.004, len(common)),
            "B": common + rng.normal(0, 0.008, len(common)),
            "C": common + rng.normal(0, 0.012, len(common)),
            "D": common + rng.normal(0, 0.016, len(common)),
        },
        index=pd.bdate_range(end="2026-06-30", periods=len(common)),
    )


def _constraint_inputs(
    *,
    tech_cap: float = 0.55,
    tech_risk_cap: float = 0.95,
    active_limit: float = 0.50,
    benchmark_weights: dict[str, float] | None = None,
) -> tuple[PortfolioConstraintSet, PortfolioConstraintData]:
    as_of = dt.date(2026, 6, 30)
    risk_model = RiskModelSpec(lookback=90, minimum_observations=60)
    constraint_set = PortfolioConstraintSet(
        constraints=(
            GroupWeightConstraint(
                id="tech_cap", classification="test_scheme:1", groups=("TECH",), upper=tech_cap
            ),
            BenchmarkDeviationConstraint(
                id="active_weight",
                benchmark="IDX",
                classification=None,
                max_abs_deviation=active_limit,
                max_staleness_days=0,
            ),
            RiskBudgetConstraint(
                id="tech_risk",
                classification="test_scheme:1",
                groups=("TECH",),
                upper=tech_risk_cap,
                risk_model=risk_model,
            ),
        )
    )
    data = PortfolioConstraintData(
        as_of=as_of,
        classifications={
            "test_scheme:1": ClassificationSnapshot(
                classification="test_scheme:1",
                effective_date=as_of,
                groups={"A": "TECH", "B": "TECH", "C": "FIN", "D": "FIN"},
                source_version="test-v1",
            )
        },
        benchmarks={
            "IDX": BenchmarkSnapshot(
                benchmark="IDX",
                effective_date=as_of,
                weights=benchmark_weights or {"A": 0.25, "B": 0.25, "C": 0.25, "D": 0.25},
                source_version="test-v1",
            )
        },
    )
    return constraint_set, data


def test_neutralize_factor_scores_removes_contemporaneous_exposure() -> None:
    symbols = [f"S{index:03d}" for index in range(40)]
    exposure = pd.Series(np.linspace(-2, 2, len(symbols)), index=symbols)
    noise = pd.Series(np.sin(np.arange(len(symbols))) * 0.05, index=symbols)
    result = neutralize_factor_scores(
        3.0 * exposure + noise,
        pd.DataFrame({"size": exposure}),
    )

    assert abs(result.values.corr(exposure)) < 1e-10
    assert result.diagnostics["observations"] == 40
    assert result.diagnostics["r_squared"] > 0.99


def test_optimizer_methods_are_deterministic_and_core_compatible() -> None:
    returns = _returns()
    for method in ("minimum_variance", "risk_parity", "hrp"):
        first = optimize_portfolio(
            returns,
            method=method,
            max_weight=0.45,
            minimum_observations=60,
        )
        second = optimize_portfolio(
            returns,
            method=method,
            max_weight=0.45,
            minimum_observations=60,
        )
        assert dict(first.weights) == pytest.approx(dict(second.weights), abs=1e-10)
        assert sum(first.weights.values()) == pytest.approx(1.0)
        assert min(first.weights.values()) >= 0
        assert max(first.weights.values()) <= 0.45 + 1e-8
        assert first.diagnostics["converged"] is True


def test_risk_parity_equalizes_risk_contributions() -> None:
    result = optimize_portfolio(
        _returns(), method="risk_parity", max_weight=0.60, minimum_observations=60
    )
    contributions = np.array(
        [value for value in result.diagnostics["risk_contributions"].values()]
    )

    assert contributions.std() < 0.01


def test_optimizer_enforces_turnover_and_rejects_infeasible_requests() -> None:
    returns = _returns()
    current = {"A": 0.25, "B": 0.25, "C": 0.25, "D": 0.25}
    constrained = optimize_portfolio(
        returns,
        method="minimum_variance",
        current_weights=current,
        max_weight=0.40,
        max_turnover=0.05,
        minimum_observations=60,
    )
    assert constrained.diagnostics["expected_turnover"] <= 0.05 + 1e-8
    covariance = returns.cov().to_numpy()
    before = np.array([current[symbol] for symbol in returns.columns])
    after = np.array([constrained.weights.get(symbol, 0.0) for symbol in returns.columns])
    assert after @ covariance @ after < before @ covariance @ before

    with pytest.raises(PortfolioOptimizationError, match="infeasible"):
        optimize_portfolio(method="equal_weight", symbols=["A", "B"], max_weight=0.40)
    with pytest.raises(PortfolioOptimizationError, match="explicit expected_returns"):
        optimize_portfolio(
            returns, method="max_sharpe", max_weight=0.60, minimum_observations=60
        )
    with pytest.raises(PortfolioOptimizationError, match="infeasible"):
        optimize_portfolio(
            returns,
            method="minimum_variance",
            current_weights={"OUTSIDE": 1.0},
            max_turnover=0.20,
            minimum_observations=60,
        )


@pytest.mark.parametrize(
    ("max_turnover", "expected"),
    [(0.0, (False, False)), (0.8, (False, True)), (None, (True, True))],
)
def test_gross_capacity_suggestions_respect_turnover(max_turnover, expected) -> None:
    arguments = dict(
        method="equal_weight", symbols=["A", "B"], current_weights={},
        target_gross=1.0, max_weight=0.4, max_turnover=max_turnover,
    )
    with pytest.raises(PortfolioOptimizationError) as excinfo:
        optimize_portfolio(**arguments)

    error = excinfo.value
    assert error.code == "CONSTRAINTS_INFEASIBLE"
    assert tuple(item["sufficient"] for item in error.suggestions) == expected
    assert [item["option"] for item in error.suggestions] == [1, 2]
    for item in error.suggestions:
        adjusted = {**arguments, item["constraint_id"]: item["suggested"]}
        if item["sufficient"]:
            result = optimize_portfolio(**adjusted)
            assert sum(result.weights.values()) == pytest.approx(adjusted["target_gross"])
        else:
            with pytest.raises(PortfolioOptimizationError):
                optimize_portfolio(**adjusted)


def test_gross_capacity_suggestions_respect_group_cap() -> None:
    _, data = _constraint_inputs()
    rules = PortfolioConstraintSet(constraints=(
        GroupWeightConstraint(
            id="tech_cap", classification="test_scheme:1", groups=("TECH",), upper=0.8,
        ),
    ))
    arguments = dict(
        method="equal_weight", symbols=["A", "B"], target_gross=1.0, max_weight=0.4,
        constraints=rules, constraint_data=data,
    )
    with pytest.raises(PortfolioOptimizationError) as excinfo:
        optimize_portfolio(**arguments)
    cap, gross = excinfo.value.suggestions
    assert cap["sufficient"] is False
    assert gross["sufficient"] is True
    result = optimize_portfolio(**{**arguments, "target_gross": gross["suggested"]})
    assert sum(result.weights.values()) == pytest.approx(0.8)


def test_zero_turnover_preserves_existing_unequal_weights() -> None:
    result = optimize_portfolio(
        method="equal_weight", symbols=["A", "B"],
        current_weights={"A": 0.7, "B": 0.3}, max_weight=0.8, max_turnover=0.0,
    )
    assert result.weights == pytest.approx({"A": 0.7, "B": 0.3}, abs=1e-8)
    assert result.diagnostics["expected_turnover"] <= 1e-8


def test_turnover_budget_counts_cash_and_exited_holdings() -> None:
    arguments = dict(
        method="equal_weight", symbols=["A", "B"], target_gross=0.8,
        current_weights={"A": 0.3, "B": 0.3, "OUTSIDE": 0.1}, max_weight=0.5,
    )
    result = optimize_portfolio(**arguments, max_turnover=0.2)
    assert result.weights == pytest.approx({"A": 0.4, "B": 0.4}, abs=1e-8)
    assert result.diagnostics["expected_turnover"] == pytest.approx(0.2)
    with pytest.raises(PortfolioOptimizationError):
        optimize_portfolio(**arguments, max_turnover=0.15)


def test_max_sharpe_requires_and_uses_explicit_forecasts() -> None:
    result = optimize_portfolio(
        _returns(),
        method="max_sharpe",
        expected_returns={"A": 0.15, "B": 0.10, "C": 0.07, "D": 0.04},
        max_weight=0.60,
        minimum_observations=60,
    )

    assert sum(result.weights.values()) == pytest.approx(1.0)
    assert result.weights.get("A", 0.0) > result.weights.get("D", 0.0)


def test_legacy_equal_weight_helper_does_not_break_its_own_cap() -> None:
    with pytest.raises(ValueError, match="infeasible"):
        EqualWeightOptimizer(max_weight=0.10).optimize(["A", "B", "C", "D", "E"])


def test_equal_weight_keeps_cash_and_does_not_require_return_history() -> None:
    result = optimize_portfolio(
        pd.DataFrame({"A": [0.01], "B": [0.02], "C": [np.nan]}),
        method="equal_weight",
        target_gross=0.75,
        max_weight=0.30,
    )

    assert set(result.weights) == {"A", "B", "C"}
    assert sum(result.weights.values()) == pytest.approx(0.75)
    assert max(result.weights.values()) <= 0.30
    assert result.diagnostics["observations"] == 1


def test_singular_covariance_is_repaired_and_short_history_is_rejected() -> None:
    base = np.linspace(-0.01, 0.01, 80)
    singular = pd.DataFrame({"A": base, "B": base, "C": base * 2})

    result = optimize_portfolio(
        singular,
        method="minimum_variance",
        max_weight=0.60,
        minimum_observations=60,
    )

    assert result.diagnostics["covariance_adjusted"] is True
    with pytest.raises(PortfolioOptimizationError, match="at least 60 complete"):
        optimize_portfolio(
            singular.iloc[:20], method="risk_parity", minimum_observations=60
        )


def test_solver_failure_is_explicit_and_never_falls_back(monkeypatch) -> None:
    class FailedResult:
        success = False
        message = "synthetic solver failure"
        x = np.array([])

    monkeypatch.setattr(research_module, "minimize", lambda *_args, **_kwargs: FailedResult())

    with pytest.raises(PortfolioOptimizationError, match="synthetic solver failure"):
        optimize_portfolio(
            _returns(), method="minimum_variance", minimum_observations=60
        )


def test_optimizer_accepts_constraints_only_as_a_validated_pair() -> None:
    constraint_set, data = _constraint_inputs()
    with pytest.raises(TypeError, match="supplied together"):
        optimize_portfolio(method="equal_weight", symbols=["A", "B"], constraints=constraint_set)
    with pytest.raises(TypeError, match="supplied together"):
        optimize_portfolio(method="equal_weight", symbols=["A", "B"], constraint_data=data)


@pytest.mark.parametrize(
    "method", ["equal_weight", "minimum_variance", "risk_parity", "hrp", "max_sharpe"]
)
def test_all_optimizer_methods_return_constraint_compliant_weights(method: str) -> None:
    # All three families at once; the single-family binding cases are below.
    constraint_set, data = _constraint_inputs()
    arguments = {
        "method": method,
        "max_weight": 0.60,
        "minimum_observations": 60,
        "constraints": constraint_set,
        "constraint_data": data,
    }
    if method == "max_sharpe":
        arguments["expected_returns"] = {"A": 0.15, "B": 0.12, "C": 0.09, "D": 0.07}
    result = optimize_portfolio(_returns(), **arguments)
    weights = result.weights
    checks = result.diagnostics["constraint_checks"]["checks"]

    # Every declared rule and subject was checked, against these exact inputs.
    assert {(check["constraint_id"], check["subject"]) for check in checks} == {
        ("tech_cap", "TECH"),
        ("tech_risk", "TECH"),
        *(("active_weight", symbol) for symbol in "ABCD"),
    }
    assert all(check["status"] == "pass" for check in checks)
    assert {check["data_version"] for check in checks} == {data.data_version}
    assert {check["constraint_set_sha256"] for check in checks} == {
        constraint_set.constraint_set_sha256
    }
    # Recompute the linear limits independently of the reported checks.
    assert sum(weights.values()) == pytest.approx(1.0)
    assert weights.get("A", 0.0) + weights.get("B", 0.0) <= 0.55 + 1e-6
    assert all(abs(weights.get(symbol, 0.0) - 0.25) <= 0.50 + 1e-6 for symbol in "ABCD")
    assert result.diagnostics["risk_models"][0]["window_end"] == "2026-06-30"


def _binding_ids(result) -> set[str]:
    return {item["constraint_id"] for item in result.diagnostics["binding_constraints"]}


def test_equal_weight_projects_to_a_binding_group_constraint() -> None:
    constraint_set, data = _constraint_inputs(tech_cap=0.25)
    result = optimize_portfolio(
        _returns(),
        method="equal_weight",
        max_weight=0.60,
        constraints=constraint_set,
        constraint_data=data,
    )
    # Equal weight would put 50% in TECH; the projection stops exactly at the cap.
    assert result.weights.get("A", 0.0) + result.weights.get("B", 0.0) == pytest.approx(0.25, abs=1e-7)
    assert all(check["status"] == "pass" for check in result.diagnostics["constraint_checks"]["checks"])
    assert _binding_ids(result) == {"tech_cap"}


def test_equal_weight_projects_to_a_binding_risk_budget() -> None:
    constraint_set, data = _constraint_inputs(tech_risk_cap=0.30)
    result = optimize_portfolio(
        _returns(),
        method="equal_weight",
        max_weight=0.60,
        constraints=constraint_set,
        constraint_data=data,
    )
    risk_check = next(
        check for check in result.diagnostics["constraint_checks"]["checks"] if check["constraint_id"] == "tech_risk"
    )
    assert risk_check["actual"] == pytest.approx(0.30, abs=1e-7)
    assert risk_check["status"] == "pass"
    assert _binding_ids(result) == {"tech_risk"}


def test_equal_weight_projects_to_a_binding_benchmark_deviation() -> None:
    constraint_set, data = _constraint_inputs(
        active_limit=0.10,
        benchmark_weights={"A": 0.10, "B": 0.10, "C": 0.40, "D": 0.40},
    )
    result = optimize_portfolio(
        _returns(),
        method="equal_weight",
        max_weight=0.60,
        constraints=constraint_set,
        constraint_data=data,
    )
    checks = [
        check for check in result.diagnostics["constraint_checks"]["checks"] if check["constraint_id"] == "active_weight"
    ]
    assert all(abs(check["actual"]) <= 0.10 + 1e-8 for check in checks)
    assert any(abs(check["actual"]) == pytest.approx(0.10, abs=1e-7) for check in checks)
    assert _binding_ids(result) == {"active_weight"}


def test_constraint_enforcement_respects_turnover_and_reports_infeasibility() -> None:
    # TECH (A+B) holds 80% against a 55% cap, but turnover 0.01 lets the book
    # move only one point: TECH can reach 79% at best, and selling down to 55%
    # needs turnover 0.25. Either relaxation alone is enough.
    constraint_set, data = _constraint_inputs()
    current = {"A": 0.4, "B": 0.4, "C": 0.1, "D": 0.1}
    with pytest.raises(PortfolioOptimizationError) as excinfo:
        optimize_portfolio(
            _returns(),
            method="minimum_variance",
            current_weights=current,
            max_weight=0.60,
            max_turnover=0.01,
            minimum_observations=60,
            constraints=constraint_set,
            constraint_data=data,
        )

    error = excinfo.value
    assert error.code == "CONSTRAINTS_INFEASIBLE"
    assert set(error.conflicting_constraints) == {"tech_cap", "max_turnover"}
    suggested = {item["constraint_id"]: item["suggested"] for item in error.suggestions}
    assert suggested == pytest.approx({"tech_cap": 0.79, "max_turnover": 0.25})
    # The limits themselves are untouched: suggestions are advice only.
    assert constraint_set.constraints[0].upper == 0.55


def test_constraint_covariance_uses_only_returns_available_on_decision_date() -> None:
    constraint_set, data = _constraint_inputs()
    historical = _returns()
    future = pd.DataFrame(
        {symbol: [0.20, -0.20] for symbol in historical.columns},
        index=pd.bdate_range("2026-07-01", periods=2),
    )
    arguments = {
        "method": "equal_weight",
        "max_weight": 0.60,
        "constraints": constraint_set,
        "constraint_data": data,
    }
    baseline = optimize_portfolio(historical, **arguments)
    with_future_rows = optimize_portfolio(pd.concat([historical, future]), **arguments)
    assert with_future_rows.weights == pytest.approx(baseline.weights)
    assert with_future_rows.diagnostics["constraint_checks"] == baseline.diagnostics["constraint_checks"]
    # The risk window ends on the decision date, not on the last row supplied.
    window = with_future_rows.diagnostics["risk_models"][0]
    assert window["window_end"] == "2026-06-30"
    assert window["window_sessions"] == 90


def test_constraint_aware_covariance_requires_dated_returns() -> None:
    constraint_set, data = _constraint_inputs()
    with pytest.raises(PortfolioConstraintError, match="requires returns with a date index") as excinfo:
        optimize_portfolio(
            _returns().reset_index(drop=True),
            method="minimum_variance",
            max_weight=0.60,
            constraints=constraint_set,
            constraint_data=data,
        )
    assert excinfo.value.code == "CONSTRAINT_DATA_INVALID"


# --- Issue #19 B4/B5: constraint enforcement and structured optimizer diagnostics ---

_EXPECTED = {"A": 0.15, "B": 0.12, "C": 0.09, "D": 0.07}


def _method_arguments(method: str) -> dict:
    arguments = {"method": method, "max_weight": 0.60, "minimum_observations": 60}
    if method == "max_sharpe":
        arguments["expected_returns"] = _EXPECTED
    return arguments


@pytest.mark.parametrize(
    "method", ["equal_weight", "minimum_variance", "risk_parity", "hrp", "max_sharpe"]
)
@pytest.mark.parametrize("kind", ["group_weight", "benchmark_deviation", "risk_budget"])
def test_every_method_enforces_each_binding_constraint_kind(method: str, kind: str) -> None:
    limits = {
        "group_weight": {"tech_cap": 0.25},
        "benchmark_deviation": {"active_limit": 0.04},
        # 35% binds for every method; at 30% max_sharpe is solver-sensitive
        # (SLSQP in scipy 1.15 stops early and reports SOLVER_FAILED).
        "risk_budget": {"tech_risk_cap": 0.35},
    }[kind]
    constraint_set, data = _constraint_inputs(**limits)

    result = optimize_portfolio(
        _returns(), constraints=constraint_set, constraint_data=data, **_method_arguments(method)
    )

    checks = result.diagnostics["constraint_checks"]["checks"]
    assert checks and all(check["status"] == "pass" for check in checks)
    weights = result.weights
    if kind == "group_weight":
        assert weights.get("A", 0.0) + weights.get("B", 0.0) <= 0.25 + 1e-6
    elif kind == "benchmark_deviation":
        assert all(abs(weights.get(symbol, 0.0) - 0.25) <= 0.04 + 1e-6 for symbol in "ABCD")
    else:
        tech_risk = next(
            check for check in checks if check["constraint_id"] == "tech_risk"
        )
        assert tech_risk["actual"] <= 0.35 + 1e-6


def _infeasible_tech_case() -> tuple[PortfolioConstraintSet, PortfolioConstraintData]:
    # Contract 14.6: technology at 40%, a 30% cap, and max_turnover 5%.
    return _constraint_inputs(tech_cap=0.30)


def test_infeasible_constraints_report_conflicts_and_alternative_adjustments() -> None:
    constraint_set, data = _infeasible_tech_case()
    with pytest.raises(PortfolioOptimizationError) as excinfo:
        optimize_portfolio(
            _returns(),
            method="minimum_variance",
            minimum_observations=60,
            current_weights={"A": 0.20, "B": 0.20, "C": 0.30, "D": 0.30},
            max_turnover=0.05,
            constraints=constraint_set,
            constraint_data=data,
        )

    error = excinfo.value
    assert error.code == "CONSTRAINTS_INFEASIBLE"
    assert set(error.conflicting_constraints) == {"tech_cap", "max_turnover"}
    options = {
        (item["option"], item["constraint_id"], item["suggested"]) for item in error.suggestions
    }
    assert options == {(1, "tech_cap", 0.35), (2, "max_turnover", 0.10)} or options == {
        (1, "max_turnover", 0.10),
        (2, "tech_cap", 0.35),
    }
    # Suggestions are advice only: the error carries no weights and is JSON-ready.
    payload = error.to_dict()
    assert payload["code"] == "CONSTRAINTS_INFEASIBLE"
    assert json.loads(json.dumps(payload)) == payload


def test_error_codes_separate_input_history_and_data_failures() -> None:
    with pytest.raises(PortfolioOptimizationError) as excinfo:
        optimize_portfolio(_returns(), method="momentum")
    assert excinfo.value.code == "INVALID_INPUT"

    with pytest.raises(PortfolioOptimizationError) as excinfo:
        optimize_portfolio(_returns().tail(20), method="minimum_variance", minimum_observations=60)
    assert excinfo.value.code == "INSUFFICIENT_HISTORY"

    # Missing constraint data is a data error, not an optimization error.
    constraint_set, data = _constraint_inputs()
    empty = PortfolioConstraintData(as_of=data.as_of, classifications={}, benchmarks=data.benchmarks)
    with pytest.raises(PortfolioConstraintError) as data_error:
        optimize_portfolio(
            _returns(),
            method="minimum_variance",
            minimum_observations=60,
            constraints=constraint_set,
            constraint_data=empty,
        )
    assert data_error.value.code == "CONSTRAINT_DATA_MISSING"
    assert not isinstance(data_error.value, PortfolioOptimizationError)


def test_solver_failure_on_feasible_limits_reports_solver_status(monkeypatch) -> None:
    class FailedResult:
        success = False
        status = 8
        nit = 12
        message = "Positive directional derivative for linesearch"
        x = np.array([])

    monkeypatch.setattr(research_module, "minimize", lambda *_args, **_kwargs: FailedResult())
    constraint_set, data = _constraint_inputs()

    with pytest.raises(PortfolioOptimizationError) as excinfo:
        optimize_portfolio(
            _returns(),
            method="minimum_variance",
            minimum_observations=60,
            constraints=constraint_set,
            constraint_data=data,
        )

    error = excinfo.value
    assert error.code == "SOLVER_FAILED"
    assert error.solver == {
        "status": 8,
        "message": "Positive directional derivative for linesearch",
        "iterations": 12,
    }
    # The linear limits can hold, so the nonlinear risk budget is the suspect.
    assert error.conflicting_constraints == ("tech_risk",)
    assert error.suggestions == ()


def test_a_solution_that_fails_its_own_checks_is_not_returned(monkeypatch) -> None:
    class BadResult:
        success = True
        status = 0
        nit = 3
        message = "Optimization terminated successfully"
        # Feasible limits, but the reported point puts 60% in TECH.
        x = np.array([0.30, 0.30, 0.20, 0.20])

    monkeypatch.setattr(research_module, "minimize", lambda *_args, **_kwargs: BadResult())
    constraint_set, data = _constraint_inputs(tech_cap=0.40)

    with pytest.raises(PortfolioOptimizationError) as excinfo:
        optimize_portfolio(
            _returns(),
            method="minimum_variance",
            minimum_observations=60,
            constraints=constraint_set,
            constraint_data=data,
        )

    error = excinfo.value
    assert error.code == "SOLUTION_VIOLATES"
    assert "tech_cap" in error.conflicting_constraints
    assert any(check.constraint_id == "tech_cap" and check.status == "fail" for check in error.checks)


def test_zero_turnover_keeps_a_compliant_book_and_explains_a_violating_one() -> None:
    constraint_set, data = _constraint_inputs(tech_cap=0.50)
    compliant = {"A": 0.20, "B": 0.20, "C": 0.30, "D": 0.30}
    result = optimize_portfolio(
        _returns(),
        method="minimum_variance",
        minimum_observations=60,
        current_weights=compliant,
        max_turnover=0.0,
        constraints=constraint_set,
        constraint_data=data,
    )
    for symbol, weight in compliant.items():
        assert result.weights[symbol] == pytest.approx(weight, abs=1e-6)

    constraint_set, data = _constraint_inputs(tech_cap=0.30)
    with pytest.raises(PortfolioOptimizationError) as excinfo:
        optimize_portfolio(
            _returns(),
            method="minimum_variance",
            minimum_observations=60,
            current_weights=compliant,
            max_turnover=0.0,
            constraints=constraint_set,
            constraint_data=data,
        )
    suggested = {item["constraint_id"]: item["suggested"] for item in excinfo.value.suggestions}
    assert suggested == {"tech_cap": 0.40, "max_turnover": 0.10}


def test_turnover_diagnosis_counts_cash_and_exiting_positions() -> None:
    # Selling OUTSIDE (50%), moving 20% to cash, and buying 30% more of A..D is a
    # one-way trade of 1.0, i.e. turnover 0.5 against a 0.3 limit.
    with pytest.raises(PortfolioOptimizationError) as excinfo:
        optimize_portfolio(
            _returns(),
            method="minimum_variance",
            minimum_observations=60,
            current_weights={"OUTSIDE": 0.5, "A": 0.5},
            target_gross=0.8,
            max_weight=0.6,
            max_turnover=0.3,
        )

    error = excinfo.value
    assert error.code == "CONSTRAINTS_INFEASIBLE"
    assert [(item["constraint_id"], item["suggested"]) for item in error.suggestions] == [
        ("max_turnover", 0.5)
    ]


def test_large_universe_diagnostics_fit_inside_a_portfolio_decision() -> None:
    from alphalab.sdk.v1 import PortfolioDecision

    # A per-security benchmark-deviation rule checks every one of 300 names, so
    # the raw check list (about 150 KB) must be bounded before it reaches the
    # 64 KB decision diagnostics.
    rng = np.random.default_rng(7)
    symbols = [f"S{index:03d}" for index in range(300)]
    as_of = dt.date(2026, 6, 30)
    returns = pd.DataFrame(
        rng.normal(0, 0.01, (120, 300)) + rng.normal(0, 0.01, (120, 1)),
        index=pd.bdate_range(end=as_of, periods=120),
        columns=symbols,
    )
    data = PortfolioConstraintData(
        as_of=as_of,
        classifications={},
        benchmarks={
            "IDX": BenchmarkSnapshot(
                benchmark="IDX",
                effective_date=as_of,
                weights={symbol: 1.0 / 300 for symbol in symbols},
                source_version="test",
            )
        },
    )
    constraint_set = PortfolioConstraintSet(
        constraints=(
            BenchmarkDeviationConstraint(
                id="name_active",
                benchmark="IDX",
                classification=None,
                max_abs_deviation=0.01,
                max_staleness_days=35,
            ),
        )
    )

    result = optimize_portfolio(
        returns,
        method="equal_weight",
        max_weight=0.05,
        minimum_observations=40,
        constraints=constraint_set,
        constraint_data=data,
    )

    encoded = json.dumps(dict(result.diagnostics), sort_keys=True, ensure_ascii=False, default=dict)
    assert len(encoded.encode("utf-8")) <= 64_000
    record = result.diagnostics["constraint_checks"]
    assert record["truncated"] is True
    assert len(record["checks"]) + record["omitted_passing_checks"] == 300
    # The decision accepts the optimizer diagnostics as they are.
    decision = PortfolioDecision(
        target_weights=result.weights, constraints=constraint_set, diagnostics=dict(result.diagnostics)
    )
    assert decision.diagnostics["constraint_checks"] == record


def test_optimizer_risk_checks_match_the_core_on_unordered_incomplete_returns() -> None:
    from alphalab.sdk.v1.constraint_math import evaluate_constraints
    from alphalab.sdk.v1.constraints import estimate_risk_models

    constraint_set, data = _constraint_inputs(tech_risk_cap=0.60)
    returns = _returns()
    returns.iloc[-3, 1] = np.nan  # one missing B return inside the window
    shuffled = returns.iloc[::-1]

    result = optimize_portfolio(
        shuffled,
        method="minimum_variance",
        minimum_observations=60,
        constraints=constraint_set,
        constraint_data=data,
    )

    held = sorted(result.weights)
    core = estimate_risk_models([constraint_set], returns, held, as_of=data.as_of)
    core_checks = evaluate_constraints(
        constraint_set,
        data,
        dict(result.weights),
        layer="strategy",
        stage="optimizer",
        covariance_by_model={spec: estimate.covariance for spec, estimate in core.items()},
    )
    optimizer = {
        (check["constraint_id"], check["subject"]): check["actual"]
        for check in result.diagnostics["constraint_checks"]["checks"]
    }
    for check in core_checks:
        assert optimizer[(check.constraint_id, check.subject)] == pytest.approx(check.actual, abs=1e-12)
    model = result.diagnostics["risk_models"][0]
    assert model["dropped_incomplete_session_count"] == 1
    assert model["complete_sessions"] == 89


def _two_asset_risk_case() -> tuple[pd.DataFrame, PortfolioConstraintSet, PortfolioConstraintData]:
    # The #51 review setup: two assets, a six-session window that needs all six
    # sessions, and A capped at half of portfolio variance.
    as_of = dt.date(2026, 6, 30)
    t = np.arange(12)
    returns = pd.DataFrame(
        {"A": 0.02 * np.sin(1.3 * t) + 0.001 * t, "B": 0.005 * np.cos(0.9 * t)},
        index=pd.bdate_range(end=as_of, periods=12),
    )
    spec = RiskModelSpec(lookback=6, minimum_observations=6)
    constraint_set = PortfolioConstraintSet(
        constraints=(
            RiskBudgetConstraint(
                id="a_risk", classification=None, groups=("A",), upper=0.5, risk_model=spec
            ),
        )
    )
    data = PortfolioConstraintData(as_of=as_of, classifications={}, benchmarks={})
    return returns, constraint_set, data


def _two_asset_arguments(constraint_set, data) -> dict:
    return {
        "method": "max_sharpe",
        "expected_returns": {"A": 0.20, "B": 0.05},
        "minimum_observations": 6,
        "constraints": constraint_set,
        "constraint_data": data,
    }


def test_risk_window_is_selected_by_date_not_by_row_order() -> None:
    returns, constraint_set, data = _two_asset_risk_case()
    arguments = _two_asset_arguments(constraint_set, data)

    ascending = optimize_portfolio(returns, **arguments)
    descending = optimize_portfolio(returns.iloc[::-1], **arguments)

    assert dict(descending.weights) == pytest.approx(dict(ascending.weights), abs=1e-12)
    # Recompute A's variance share from the latest six sessions by date.
    weights = np.array([descending.weights.get("A", 0.0), descending.weights.get("B", 0.0)])
    covariance = returns.tail(6).cov().to_numpy()
    share = weights[0] * (covariance @ weights)[0] / (weights @ covariance @ weights)
    reported = descending.diagnostics["constraint_checks"]["checks"][0]["actual"]
    assert reported == pytest.approx(share, abs=1e-9)
    assert share <= 0.5 + 1e-6
    window = descending.diagnostics["risk_models"][0]
    assert (window["window_start"], window["window_end"]) == ("2026-06-23", "2026-06-30")


def test_incomplete_session_inside_the_window_is_not_replaced_by_an_older_one() -> None:
    returns, constraint_set, data = _two_asset_risk_case()
    returns.iloc[-2, 0] = np.nan  # A's second-to-last return

    with pytest.raises(PortfolioConstraintError) as excinfo:
        optimize_portfolio(returns, **_two_asset_arguments(constraint_set, data))

    assert excinfo.value.code == "CONSTRAINT_DATA_MISSING"
    assert "6 complete sessions within the last 6 sessions; got 5" in str(excinfo.value)

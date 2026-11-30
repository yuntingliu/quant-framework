"""Dated portfolio-constraint inputs built from loaded runtime frames (contract 14.4)."""

from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest

from alphalab.dataio.quality import CLASSIFICATION_FIELD_PATTERN
from alphalab.sdk.v1 import (
    BenchmarkDeviationConstraint,
    GroupWeightConstraint,
    PortfolioConstraintSet,
    RiskBudgetConstraint,
    RiskModelSpec,
)
from alphalab.sdk.v1.constraints import (
    _CLASSIFICATION_PATTERN,
    PortfolioConstraintError,
    constraint_data_from_frames,
    risk_model_covariance,
    risk_model_covariances,
    validate_constraint_data,
)
from alphalab.sdk.v1.model import PortfolioContext

CLASSIFICATION = "citics_2019:1"


def _code(excinfo: pytest.ExceptionInfo[PortfolioConstraintError]) -> str:
    return excinfo.value.code


def _daily_factors() -> pd.DataFrame:
    rows = [
        # Month-end classification snapshots; BBB moves from 62 to 60 at June end.
        ("2026-05-31", "AAA", CLASSIFICATION, 62.0),
        ("2026-05-31", "BBB", CLASSIFICATION, 62.0),
        ("2026-05-31", "CCC", CLASSIFICATION, 40.0),
        ("2026-05-31", "DDD", CLASSIFICATION, 41.0),  # absent from later snapshots
        ("2026-06-30", "AAA", CLASSIFICATION, 62.0),
        ("2026-06-30", "BBB", CLASSIFICATION, 60.0),
        ("2026-06-30", "CCC", CLASSIFICATION, 40.0),
        ("2026-07-31", "AAA", CLASSIFICATION, 41.0),  # future relative to the tests
        # An ordinary daily factor is not a classification.
        ("2026-06-29", "AAA", "market_cap", 1.0e9),
        ("2026-06-30", "AAA", "market_cap", 1.1e9),
    ]
    return pd.DataFrame(rows, columns=["date", "symbol", "field", "value"])


def _index_components() -> pd.DataFrame:
    rows = [
        ("2026-05-31", "IDX", "AAA", 0.20),
        ("2026-05-31", "IDX", "BBB", 0.30),
        ("2026-05-31", "IDX", "CCC", 0.50),
        # Mid-month membership snapshot without weights.
        ("2026-06-14", "IDX", "AAA", np.nan),
        ("2026-06-14", "IDX", "BBB", np.nan),
        ("2026-06-14", "IDX", "CCC", np.nan),
        ("2026-06-30", "IDX", "AAA", 0.25),
        ("2026-06-30", "IDX", "BBB", 0.25),
        ("2026-06-30", "IDX", "CCC", 0.50),
        ("2026-07-31", "IDX", "AAA", 1.00),
        # Membership-only index: no weights were synced.
        ("2026-06-30", "OTHER", "AAA", np.nan),
    ]
    return pd.DataFrame(rows, columns=["date", "index_symbol", "symbol", "weight"])


def _build(as_of: str, **overrides):
    frames = {"daily_factors": _daily_factors(), "index_components": _index_components()}
    frames.update(overrides)
    return constraint_data_from_frames(as_of, **frames)


def test_builds_the_latest_snapshots_on_or_before_the_decision_date() -> None:
    data = _build("2026-06-30")

    assert data.as_of == dt.date(2026, 6, 30)
    assert set(data.classifications) == {CLASSIFICATION}
    industry = data.classifications[CLASSIFICATION]
    assert industry.effective_date == dt.date(2026, 6, 30)
    assert dict(industry.groups) == {"AAA": "62", "BBB": "60", "CCC": "40", "DDD": "41"}
    assert set(data.benchmarks) == {"IDX"}
    benchmark = data.benchmarks["IDX"]
    assert benchmark.effective_date == dt.date(2026, 6, 30)
    assert dict(benchmark.weights) == {"AAA": 0.25, "BBB": 0.25, "CCC": 0.50}


def test_earlier_dates_ignore_later_rows_and_unweighted_snapshots() -> None:
    data = _build("2026-06-29")

    industry = data.classifications[CLASSIFICATION]
    assert industry.effective_date == dt.date(2026, 5, 31)
    assert industry.groups["BBB"] == "62"
    # The mid-month membership row has no weights, so the May snapshot remains current.
    assert data.benchmarks["IDX"].effective_date == dt.date(2026, 5, 31)
    assert dict(data.benchmarks["IDX"].weights) == {"AAA": 0.20, "BBB": 0.30, "CCC": 0.50}


def test_same_frames_and_date_give_one_data_version_in_any_row_order() -> None:
    first = _build("2026-06-30")
    shuffled = _build(
        "2026-06-30",
        daily_factors=_daily_factors().sample(frac=1.0, random_state=7),
        index_components=_index_components().sample(frac=1.0, random_state=7),
    )

    assert first.data_version == shuffled.data_version
    assert first.data_version != _build("2026-06-29").data_version


def test_missing_frames_build_empty_data() -> None:
    data = constraint_data_from_frames("2026-06-30")

    assert data.classifications == {}
    assert data.benchmarks == {}


def test_non_integral_group_codes_are_rejected() -> None:
    factors = _daily_factors()
    factors.loc[factors["symbol"].eq("CCC"), "value"] = 40.5

    with pytest.raises(PortfolioConstraintError) as excinfo:
        _build("2026-06-30", daily_factors=factors)
    assert _code(excinfo) == "CONSTRAINT_DATA_INVALID"


def test_a_partially_weighted_snapshot_fails_instead_of_renormalizing() -> None:
    components = _index_components()
    late = components["date"].eq("2026-06-30") & components["symbol"].eq("CCC")
    components.loc[late & components["index_symbol"].eq("IDX"), "weight"] = np.nan

    with pytest.raises(PortfolioConstraintError) as excinfo:
        _build("2026-06-30", index_components=components)
    assert _code(excinfo) == "CONSTRAINT_DATA_INVALID"


def test_unsynced_index_weights_surface_as_missing_benchmark_data() -> None:
    components = _index_components().drop(columns=["weight"])
    data = _build("2026-06-30", index_components=components)
    constraints = PortfolioConstraintSet(
        constraints=(
            BenchmarkDeviationConstraint(
                id="active",
                benchmark="IDX",
                classification=None,
                groups=None,
                max_abs_deviation=0.05,
                max_staleness_days=35,
            ),
        )
    )

    with pytest.raises(PortfolioConstraintError) as excinfo:
        validate_constraint_data(constraints, data, ["AAA"])
    assert _code(excinfo) == "CONSTRAINT_DATA_MISSING"
    assert "DATA_REQUIREMENTS['index_components']" in str(excinfo.value)


def test_undeclared_classification_message_names_the_data_requirement() -> None:
    data = _build("2026-06-30", daily_factors=None)
    constraints = PortfolioConstraintSet(
        constraints=(
            GroupWeightConstraint(id="cap", classification=CLASSIFICATION, groups=("62",), upper=0.3),
        )
    )

    with pytest.raises(PortfolioConstraintError) as excinfo:
        validate_constraint_data(constraints, data, ["AAA"])
    assert _code(excinfo) == "CONSTRAINT_DATA_MISSING"
    assert "DATA_REQUIREMENTS['daily_factors']" in str(excinfo.value)


def test_month_end_weights_satisfy_a_35_day_staleness_limit_mid_month() -> None:
    data = _build("2026-06-29")  # weights are from 2026-05-31: 29 days old
    constraints = PortfolioConstraintSet(
        constraints=(
            BenchmarkDeviationConstraint(
                id="active",
                benchmark="IDX",
                classification=CLASSIFICATION,
                groups=None,
                max_abs_deviation=0.05,
                max_staleness_days=35,
            ),
        )
    )

    validate_constraint_data(constraints, data, ["AAA", "BBB"])


def test_portfolio_context_returns_the_core_built_data() -> None:
    context = PortfolioContext(
        event="session_close",
        as_of="2026-06-30",
        sessions=["2026-06-29", "2026-06-30"],
        symbols=["AAA", "BBB", "CCC"],
        bars=pd.DataFrame({"date": ["2026-06-30"], "symbol": ["AAA"], "close": [10.0]}),
        daily_factors=_daily_factors(),
        index_components=_index_components(),
    )

    from_context = context.constraint_data()

    assert from_context == _build("2026-06-30")
    assert from_context.data_version == _build("2026-06-30").data_version


def test_shared_fixture_frames_reproduce_the_worked_example(three_asset_constraint_case) -> None:
    case = three_asset_constraint_case
    symbols = list(case["symbols"])
    codes = case["group_codes"]
    expected = case["expected"]

    data = constraint_data_from_frames(case["as_of"], **case["frames"])

    # Same snapshots as the ready-made fixture data, with groups as provider codes.
    ready = case["data"]
    assert dict(data.classifications[CLASSIFICATION].groups) == {
        symbol: codes[group] for symbol, group in ready.classifications["test_scheme:1"].groups.items()
    }
    assert dict(data.benchmarks["IDX"].weights) == dict(ready.benchmarks["IDX"].weights)
    validate_constraint_data(case["coded_constraint_set"], data, symbols)

    risk_model = case["coded_constraint_set"].constraints[2].risk_model
    covariance = risk_model_covariance(case["returns"], symbols, risk_model, as_of=case["as_of"])
    np.testing.assert_allclose(covariance.to_numpy(), case["annual_covariance"], atol=1e-12)

    weights = np.array([case["weights"][symbol] for symbol in symbols])
    sigma = covariance.to_numpy()
    variance = float(weights @ sigma @ weights)
    contributions = dict(zip(symbols, weights * (sigma @ weights) / variance))
    assert np.sqrt(variance) == pytest.approx(expected["portfolio_volatility"], abs=5e-5)
    for symbol, value in expected["risk_contribution"].items():
        assert contributions[symbol] == pytest.approx(value, abs=5e-5)
    groups = data.classifications[CLASSIFICATION].groups
    tech = sum(value for symbol, value in contributions.items() if groups[symbol] == codes["TECH"])
    assert tech == pytest.approx(expected["tech_risk_contribution"], abs=5e-5)


def test_quality_and_sdk_agree_on_classification_field_names() -> None:
    assert CLASSIFICATION_FIELD_PATTERN.pattern == _CLASSIFICATION_PATTERN.pattern


def _returns(sessions: int = 80, seed: int = 3) -> pd.DataFrame:
    generator = np.random.default_rng(seed)
    dates = pd.bdate_range("2026-01-01", periods=sessions)
    values = generator.normal(0.0, 0.01, size=(sessions, 3))
    values[:, 1] += 0.5 * values[:, 0]
    return pd.DataFrame(values, index=dates, columns=["AAA", "BBB", "CCC"])


SPEC = RiskModelSpec(lookback=60, minimum_observations=40)


def test_covariance_uses_the_last_lookback_sessions_on_or_before_as_of() -> None:
    returns = _returns()
    as_of = returns.index[69]

    covariance = risk_model_covariance(returns, ["AAA", "BBB", "CCC"], SPEC, as_of=as_of)

    expected = returns.iloc[10:70].cov().to_numpy() * 252
    assert list(covariance.index) == ["AAA", "BBB", "CCC"]
    assert list(covariance.columns) == ["AAA", "BBB", "CCC"]
    np.testing.assert_allclose(covariance.to_numpy(), expected, rtol=1e-12)


def test_covariance_window_is_chosen_by_date_not_row_order() -> None:
    returns = _returns()
    as_of = returns.index[69]

    ascending = risk_model_covariance(returns, ["AAA", "BBB"], SPEC, as_of=as_of)
    descending = risk_model_covariance(returns.iloc[::-1], ["AAA", "BBB"], SPEC, as_of=as_of)

    pd.testing.assert_frame_equal(ascending, descending)


def test_incomplete_sessions_are_not_replaced_by_older_history() -> None:
    returns = _returns()
    as_of = returns.index[69]
    returns.iloc[68, 0] = np.nan  # one missing AAA return inside the window
    strict = RiskModelSpec(lookback=60, minimum_observations=60)

    with pytest.raises(PortfolioConstraintError) as excinfo:
        risk_model_covariance(returns, ["AAA", "BBB"], strict, as_of=as_of)
    assert _code(excinfo) == "CONSTRAINT_DATA_MISSING"

    relaxed = RiskModelSpec(lookback=60, minimum_observations=59)
    covariance = risk_model_covariance(returns, ["AAA", "BBB"], relaxed, as_of=as_of)
    expected = returns.iloc[10:70, :2].dropna().cov().to_numpy() * 252
    np.testing.assert_allclose(covariance.to_numpy(), expected, rtol=1e-12)


def test_missing_symbols_are_reported() -> None:
    with pytest.raises(PortfolioConstraintError) as excinfo:
        risk_model_covariance(_returns(), ["AAA", "ZZZ"], SPEC, as_of=_returns().index[-1])
    assert _code(excinfo) == "CONSTRAINT_DATA_MISSING"


def test_singular_covariance_is_repaired_to_positive_definite() -> None:
    returns = _returns()
    returns["BBB"] = returns["AAA"] * 2.0

    covariance = risk_model_covariance(returns, ["AAA", "BBB"], SPEC, as_of=returns.index[-1])

    assert np.linalg.eigvalsh(covariance.to_numpy()).min() > 0


def test_one_covariance_per_distinct_risk_model() -> None:
    other = RiskModelSpec(lookback=40, minimum_observations=30)

    def budget(identifier: str, spec: RiskModelSpec) -> RiskBudgetConstraint:
        return RiskBudgetConstraint(
            id=identifier, classification=None, groups=None, upper=0.5, risk_model=spec
        )

    project = PortfolioConstraintSet(constraints=(budget("a", SPEC), budget("b", other)))
    strategy = PortfolioConstraintSet(constraints=(budget("c", SPEC),))
    returns = _returns()

    covariances = risk_model_covariances(
        [project, strategy, None], returns, ["AAA", "BBB"], as_of=returns.index[-1]
    )

    assert set(covariances) == {SPEC, other}

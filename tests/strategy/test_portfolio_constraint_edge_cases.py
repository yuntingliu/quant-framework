"""Portfolio-constraint edge cases reported in the review of PR #61.

Each test reproduces one reported case with the reviewer's numbers.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pandas as pd
import pytest

from alphalab.strategy.engine import run_strategy_backtest
from alphalab.strategy.repository import StrategyRepository

# ---------------------------------------------------------------------------
# Decisions at the open use only returns known before the open.
# ---------------------------------------------------------------------------

_OPEN_RISK_RULES = '''RULES = PortfolioConstraintSet(
    constraints=(
        GroupWeightConstraint(
            id="tech_cap", classification="citics_2019:1", groups=(COMPUTERS,), upper=0.30
        ),
        RiskBudgetConstraint(
            id="tech_risk",
            classification="citics_2019:1",
            groups=(COMPUTERS,),
            upper=0.95,
            risk_model=RiskModelSpec(lookback=60, minimum_observations=40),
        ),
    )
)'''


def _open_risk_strategy(kit) -> str:
    source = kit.strategy("minimum_variance")
    rules_start = source.index("RULES = PortfolioConstraintSet(")
    rules_end = source.index("\n\n\n@universe")
    source = source[:rules_start] + _OPEN_RISK_RULES + source[rules_end:]
    source = source.replace(
        "    PortfolioDecision,\n",
        "    PortfolioDecision,\n    RiskBudgetConstraint,\n    RiskModelSpec,\n",
    ).replace('at="close"', 'at="open"')
    assert 'at="open"' in source and "RiskBudgetConstraint(" in source
    return source


def _run_open(tmp_path: Path, engine, source: str):
    repository = StrategyRepository(tmp_path / "open.db")
    try:
        repository.create_project("open_risk", name="Open risk", source=source)
        return run_strategy_backtest(
            repository,
            "open_risk",
            "2024-04-01",
            "2024-08-30",
            engine,
            execution_data_policy="illustrative",
        )
    finally:
        repository.close()


def _target_evidence(result) -> list[dict]:
    return [
        event["portfolio_constraints"]
        for event in result.diagnostics["events"]
        if event.get("portfolio_constraints")
    ]


def test_open_decision_ignores_the_same_day_close(tmp_path, constraint_backtest_kit) -> None:
    kit = constraint_backtest_kit
    source = _open_risk_strategy(kit)
    baseline = _run_open(tmp_path / "a", kit.engine(), source)
    evidence = _target_evidence(baseline)
    assert evidence
    first = evidence[0]
    decision_day = dt.date.fromisoformat(first["as_of"])

    # Only that day's close moves, by 20% for one technology stock.
    shocked_engine = kit.engine()
    bars = shocked_engine.bars
    mask = bars["date"].eq(pd.Timestamp(decision_day)) & bars["symbol"].eq("AAA")
    bars.loc[mask, ["close", "raw_close"]] *= 1.2
    shocked = _run_open(tmp_path / "b", shocked_engine, source)
    shocked_first = _target_evidence(shocked)[0]

    assert shocked_first["as_of"] == first["as_of"]
    assert shocked_first["checks"] == first["checks"]
    assert shocked_first["risk_models"] == first["risk_models"]
    for record in evidence:
        assert record["returns_through"] < record["as_of"]
        for window in record["risk_models"]:
            assert window["window_end"] < record["as_of"]


def test_open_optimizer_and_core_use_the_same_risk_window(constraint_backtest_kit) -> None:
    from alphalab.sdk.v1 import (
        GroupWeightConstraint,
        PortfolioConstraintSet,
        PortfolioDecision,
        RiskBudgetConstraint,
        RiskModelSpec,
        optimize_portfolio,
    )
    from alphalab.sdk.v1.model import PortfolioContext
    from alphalab.strategy.portfolio_constraints import (
        ConstraintInputs,
        returns_known_through,
        target_constraint_evidence,
    )

    kit = constraint_backtest_kit
    engine = kit.engine()
    factors = engine.get_daily_factors(kit.symbols, ["citics_2019:1"], None, None)
    day = pd.Timestamp("2024-06-28")
    through = returns_known_through(day, at_open=True)
    context = PortfolioContext(
        event="session_open",
        as_of=day,
        sessions=engine.dates,
        symbols=kit.symbols,
        bars=engine.bars,
        daily_factors=factors,
        returns_through=through,
    )
    data = context.constraint_data()
    assert data.returns_through == dt.date(2024, 6, 27)
    rules = PortfolioConstraintSet(
        constraints=(
            GroupWeightConstraint(
                id="tech_cap", classification="citics_2019:1", groups=("62",), upper=0.30
            ),
            RiskBudgetConstraint(
                id="tech_risk",
                classification="citics_2019:1",
                groups=("62",),
                upper=0.95,
                risk_model=RiskModelSpec(lookback=60, minimum_observations=40),
            ),
        )
    )
    # context.history still includes today's close at the open (an upstream
    # context issue); the optimizer drops that row because of returns_through.
    # One extra session, so 60 returns remain after today's is dropped.
    returns = context.history("close", window=62).pct_change(fill_method=None).iloc[1:]
    assert returns.index.max() == day
    result = optimize_portfolio(
        returns,
        method="minimum_variance",
        max_weight=0.60,
        minimum_observations=40,
        constraints=rules,
        constraint_data=data,
    )
    core = target_constraint_evidence(
        PortfolioDecision(
            target_weights=result.weights,
            constraints=rules,
            constraint_data_version=data.data_version,
        ),
        project_constraints=None,
        inputs=ConstraintInputs(daily_factors=factors, bars=engine.bars),
        as_of=day,
        returns_through=through,
    )

    assert core is not None and core["returns_through"] == "2024-06-27"
    optimizer_windows = [
        (window["window_start"], window["window_end"], window["window_sessions"])
        for window in result.diagnostics["risk_models"]
    ]
    core_windows = [
        (window["window_start"], window["window_end"], window["window_sessions"])
        for window in core["risk_models"]
    ]
    assert optimizer_windows == core_windows
    assert core_windows[0][1] == "2024-06-27"


def test_open_events_and_handlers_after_open_executions_carry_the_previous_day() -> None:
    from alphalab.strategy.engine import _event_request

    day = pd.Timestamp("2024-06-28")
    request = {"project": {"settings": {}}, "as_of": day, "available": ["AAA"]}
    common = {"portfolio": {}, "state": {}, "last_decision": None}
    # session_open, and fill/rejection after an open execution, use at_open=True.
    for event in ("session_open", "fill", "rejection"):
        opened = _event_request(**request, event=event, **common, at_open=True)
        assert opened["returns_through"] == dt.date(2024, 6, 27)
    closed = _event_request(**request, event="session_close", **common)
    assert closed["returns_through"] == dt.date(2024, 6, 28)


def test_returns_through_round_trips_without_changing_the_data_version(
    three_asset_constraint_case,
) -> None:
    from dataclasses import replace

    from alphalab.sdk.v1 import PortfolioConstraintData, PortfolioConstraintError

    data = three_asset_constraint_case["data"]
    opened = replace(data, returns_through=dt.date(2026, 6, 29))
    assert opened.data_version == data.data_version
    restored = PortfolioConstraintData.from_dict(opened.to_dict())
    assert restored.returns_through == dt.date(2026, 6, 29)
    assert restored.data_version == data.data_version
    with pytest.raises(PortfolioConstraintError, match="after as_of"):
        replace(data, returns_through=dt.date(2026, 7, 1))


# ---------------------------------------------------------------------------
# Benchmark constituents outside the investment universe.
# ---------------------------------------------------------------------------


def _two_asset_returns(seed: int = 7) -> pd.DataFrame:
    import numpy as np

    generator = np.random.default_rng(seed)
    dates = pd.bdate_range(end="2026-06-30", periods=80)
    return pd.DataFrame(
        generator.normal(0.0, 0.01, (len(dates), 2)), index=dates, columns=["AAA", "BBB"]
    )


@pytest.mark.parametrize("method", ["minimum_variance", "risk_parity", "equal_weight"])
def test_benchmark_member_outside_the_universe_keeps_its_weight(method: str) -> None:
    from alphalab.sdk.v1 import (
        BenchmarkDeviationConstraint,
        PortfolioConstraintData,
        PortfolioConstraintSet,
        optimize_portfolio,
    )
    from alphalab.sdk.v1.constraints import BenchmarkSnapshot

    as_of = dt.date(2026, 6, 30)
    data = PortfolioConstraintData(
        as_of=as_of,
        classifications={},
        benchmarks={
            "IDX": BenchmarkSnapshot(
                benchmark="IDX",
                effective_date=as_of,
                weights={"AAA": 0.45, "BBB": 0.45, "CCC": 0.10},
                source_version="test",
            )
        },
    )
    rules = PortfolioConstraintSet(
        constraints=(
            BenchmarkDeviationConstraint(
                id="active_weight",
                benchmark="IDX",
                classification=None,
                max_abs_deviation=0.15,
                max_staleness_days=31,
            ),
        )
    )

    result = optimize_portfolio(
        _two_asset_returns(),
        method=method,
        minimum_observations=40,
        constraints=rules,
        constraint_data=data,
    )

    assert result.weights["AAA"] == pytest.approx(0.5, abs=0.05 + 1e-6)
    assert result.weights["BBB"] == pytest.approx(0.5, abs=0.05 + 1e-6)
    checks = {check["subject"]: check for check in result.diagnostics["constraint_checks"]["checks"]}
    assert checks["CCC"]["actual"] == pytest.approx(-0.10)
    assert all(check["status"] == "pass" for check in checks.values())


# ---------------------------------------------------------------------------
# A cap on every group also caps the unclassified group (upper bound only).
# ---------------------------------------------------------------------------


def _classified_data(groups: dict[str, str]):
    from alphalab.sdk.v1 import PortfolioConstraintData
    from alphalab.sdk.v1.constraints import ClassificationSnapshot

    as_of = dt.date(2026, 6, 30)
    return PortfolioConstraintData(
        as_of=as_of,
        classifications={
            "test_scheme:1": ClassificationSnapshot(
                classification="test_scheme:1",
                effective_date=as_of,
                groups=groups,
                source_version="test",
            )
        },
        benchmarks={},
    )


def _every_group(*, upper: float, lower: float | None = None):
    from alphalab.sdk.v1 import GroupWeightConstraint, PortfolioConstraintSet

    return PortfolioConstraintSet(
        constraints=(
            GroupWeightConstraint(
                id="sector_cap",
                classification="test_scheme:1",
                groups=None,
                lower=lower,
                upper=upper,
                missing_policy="unclassified_group",
            ),
        )
    )


def test_every_group_cap_rejects_an_all_unclassified_portfolio() -> None:
    from alphalab.sdk.v1 import PortfolioDecision
    from alphalab.strategy.portfolio_constraints import (
        PortfolioConstraintViolation,
        verify_portfolio_constraints,
    )

    data = _classified_data({"AAA": "TECH"})
    with pytest.raises(PortfolioConstraintViolation) as excinfo:
        verify_portfolio_constraints(
            PortfolioDecision(target_weights={"BBB": 1.0}),
            project_constraints=_every_group(upper=0.30),
            constraint_data=data,
            as_of=data.as_of,
        )
    checks = {check.subject: check for check in excinfo.value.checks}
    assert set(checks) == {"TECH", "__unclassified__"}
    assert checks["TECH"].status == "pass"
    assert checks["__unclassified__"].status == "fail"
    assert checks["__unclassified__"].actual == pytest.approx(1.0)


def test_every_group_lower_bound_does_not_apply_to_the_unclassified_group() -> None:
    from alphalab.sdk.v1 import GroupWeightConstraint, PortfolioConstraintSet, evaluate_constraints

    data = _classified_data({"AAA": "TECH", "CCC": "FIN"})
    weights = {"AAA": 0.45, "CCC": 0.45, "BBB": 0.10}
    checks = {
        check.subject: check
        for check in evaluate_constraints(_every_group(lower=0.20, upper=0.50), data, weights)
    }
    assert checks["__unclassified__"].lower is None
    assert checks["__unclassified__"].upper == pytest.approx(0.50)
    assert checks["__unclassified__"].status == "pass"
    assert checks["TECH"].lower == pytest.approx(0.20)

    # Naming the reserved group keeps both bounds.
    named = PortfolioConstraintSet(
        constraints=(
            GroupWeightConstraint(
                id="unclassified_band",
                classification="test_scheme:1",
                groups=("__unclassified__",),
                lower=0.20,
                upper=0.50,
                missing_policy="unclassified_group",
            ),
        )
    )
    (check,) = evaluate_constraints(named, data, weights)
    assert check.lower == pytest.approx(0.20) and check.status == "fail"


@pytest.mark.parametrize("method", ["minimum_variance", "equal_weight"])
def test_optimizer_caps_the_unclassified_group(method: str) -> None:
    import numpy as np

    from alphalab.sdk.v1 import optimize_portfolio

    generator = np.random.default_rng(3)
    dates = pd.bdate_range(end="2026-06-30", periods=80)
    # CCC is unclassified and has the lowest volatility, so minimum variance
    # would put most of the portfolio in it without the cap.
    returns = pd.DataFrame(
        generator.normal(0.0, 1.0, (len(dates), 3)) * [0.03, 0.03, 0.005],
        index=dates,
        columns=["AAA", "BBB", "CCC"],
    )
    data = _classified_data({"AAA": "TECH", "BBB": "FIN"})

    result = optimize_portfolio(
        returns,
        method=method,
        minimum_observations=40,
        constraints=_every_group(lower=0.10, upper=0.40),
        constraint_data=data,
    )

    assert result.weights["CCC"] <= 0.40 + 1e-6
    checks = {check["subject"]: check for check in result.diagnostics["constraint_checks"]["checks"]}
    assert set(checks) == {"FIN", "TECH", "__unclassified__"}
    assert checks["__unclassified__"]["lower"] is None
    assert all(check["status"] == "pass" for check in checks.values())


def test_every_group_risk_budget_includes_the_unclassified_group() -> None:
    from alphalab.sdk.v1 import (
        PortfolioConstraintSet,
        RiskBudgetConstraint,
        RiskModelSpec,
        evaluate_constraints,
    )

    spec = RiskModelSpec(lookback=60, minimum_observations=40)
    rules = PortfolioConstraintSet(
        constraints=(
            RiskBudgetConstraint(
                id="sector_risk",
                classification="test_scheme:1",
                groups=None,
                upper=0.60,
                risk_model=spec,
                missing_policy="unclassified_group",
            ),
        )
    )
    covariance = pd.DataFrame(
        [[0.01, 0.0], [0.0, 0.09]], index=["AAA", "BBB"], columns=["AAA", "BBB"]
    )
    checks = {
        check.subject: check
        for check in evaluate_constraints(
            rules,
            _classified_data({"AAA": "TECH"}),
            {"AAA": 0.5, "BBB": 0.5},
            covariance_by_model={spec: covariance},
        )
    }
    # BBB carries 90% of the variance and has no classification.
    assert checks["__unclassified__"].actual == pytest.approx(0.9)
    assert checks["__unclassified__"].status == "fail"


# ---------------------------------------------------------------------------
# Planned checks compare the same subjects before and after the trades.
# ---------------------------------------------------------------------------


def _sector_benchmark_data(groups: dict[str, str], weights: dict[str, float]):
    from alphalab.sdk.v1 import PortfolioConstraintData
    from alphalab.sdk.v1.constraints import BenchmarkSnapshot, ClassificationSnapshot

    as_of = dt.date(2026, 6, 30)
    return PortfolioConstraintData(
        as_of=as_of,
        classifications={
            "test_scheme:1": ClassificationSnapshot(
                classification="test_scheme:1",
                effective_date=as_of,
                groups=groups,
                source_version="test",
            )
        },
        benchmarks={
            "IDX": BenchmarkSnapshot(
                benchmark="IDX", effective_date=as_of, weights=weights, source_version="test"
            )
        },
    )


def test_planned_check_covers_a_sector_absent_before_the_trade() -> None:
    from alphalab.sdk.v1 import (
        BenchmarkDeviationConstraint,
        PortfolioConstraintSet,
        PortfolioDecision,
    )
    from alphalab.strategy.portfolio_constraints import (
        verify_planned_portfolio_constraints,
        verify_portfolio_constraints,
    )

    rules = PortfolioConstraintSet(
        constraints=(
            BenchmarkDeviationConstraint(
                id="sector_active",
                benchmark="IDX",
                classification="test_scheme:1",
                max_abs_deviation=0.20,
                max_staleness_days=31,
            ),
        )
    )
    data = _sector_benchmark_data({"AAA": "TECH", "BBB": "FIN"}, {"AAA": 1.0})
    target = {"AAA": 0.9, "BBB": 0.1}
    decision = PortfolioDecision(target_weights=target, constraints=rules)

    verify_portfolio_constraints(decision, project_constraints=None, constraint_data=data)
    checks = verify_planned_portfolio_constraints(
        decision,
        target,
        {"AAA": 1.0},
        project_constraints=None,
        constraint_data=data,
        as_of=data.as_of,
    )

    by_subject = {check.subject: check for check in checks}
    assert set(by_subject) == {"FIN", "TECH"}
    assert by_subject["FIN"].actual == pytest.approx(0.10)
    assert by_subject["TECH"].actual == pytest.approx(-0.10)
    assert all(check.status == "pass" for check in checks)


def test_planned_check_covers_the_unclassified_group_when_bought() -> None:
    from alphalab.sdk.v1 import PortfolioDecision
    from alphalab.strategy.portfolio_constraints import verify_planned_portfolio_constraints

    data = _classified_data({"AAA": "TECH"})
    rules = _every_group(upper=0.30)
    target = {"AAA": 0.25, "BBB": 0.25}
    checks = verify_planned_portfolio_constraints(
        PortfolioDecision(target_weights=target, constraints=rules),
        target,
        {"AAA": 0.25},
        project_constraints=None,
        constraint_data=data,
        as_of=data.as_of,
    )

    by_subject = {check.subject: check for check in checks}
    assert by_subject["__unclassified__"].actual == pytest.approx(0.25)
    assert all(check.status == "pass" for check in checks)


# --- P2 review items ---------------------------------------------------------


def test_returns_within_one_session_date_count_once() -> None:
    from alphalab.sdk.v1 import RiskModelSpec
    from alphalab.sdk.v1.constraints import PortfolioConstraintError, estimate_risk_model

    returns = pd.DataFrame(
        {"AAA": [0.01, -0.02], "BBB": [0.0, 0.01]},
        index=pd.to_datetime(["2024-01-02 09:30", "2024-01-02 15:00"]),
    )
    with pytest.raises(PortfolioConstraintError) as excinfo:
        estimate_risk_model(
            returns,
            ["AAA", "BBB"],
            RiskModelSpec(lookback=5, minimum_observations=2),
            as_of="2024-01-02",
        )
    assert excinfo.value.code == "CONSTRAINT_DATA_INVALID"
    assert "2024-01-02" in str(excinfo.value)


def test_weighted_snapshot_fails_when_any_member_lacks_a_weight() -> None:
    from alphalab.sdk.v1.constraints import PortfolioConstraintError, constraint_data_from_frames

    components = pd.DataFrame(
        {
            "date": ["2024-01-31"] * 3,
            "index_symbol": "IDX",
            "symbol": ["AAA", "BBB", "CCC"],
            "weight": [0.7, 0.3, None],
        }
    )
    with pytest.raises(PortfolioConstraintError) as excinfo:
        constraint_data_from_frames("2024-02-05", index_components=components)
    assert excinfo.value.code == "CONSTRAINT_DATA_INVALID"
    assert excinfo.value.subject == "CCC"


def test_membership_only_dates_are_skipped_for_the_weighted_snapshot() -> None:
    from alphalab.sdk.v1.constraints import constraint_data_from_frames

    components = pd.DataFrame(
        {
            "date": ["2024-01-31"] * 3 + ["2024-02-05"] * 3,
            "index_symbol": "IDX",
            "symbol": ["AAA", "BBB", "CCC"] * 2,
            "weight": [0.5, 0.3, 0.2, None, None, None],
        }
    )
    data = constraint_data_from_frames("2024-02-05", index_components=components)
    snapshot = data.benchmarks["IDX"]
    assert snapshot.effective_date == dt.date(2024, 1, 31)
    assert dict(snapshot.weights) == pytest.approx({"AAA": 0.5, "BBB": 0.3, "CCC": 0.2})


def test_unfilled_first_plan_with_a_risk_budget_takes_the_no_fill_path(
    tmp_path, constraint_backtest_kit
) -> None:
    kit = constraint_backtest_kit
    source = _open_risk_strategy(kit)
    baseline = _run_open(tmp_path / "a", kit.engine(), source)
    first_entry = baseline.executions[0]["entry_date"]

    # The account starts in cash and nothing trades on the first execution day.
    engine = kit.engine()
    bars = engine.bars
    halted = bars["date"].eq(pd.Timestamp(first_entry))
    bars.loc[halted, ["volume", "amount"]] = 0.0
    result = _run_open(tmp_path / "b", engine, source)

    first = result.executions[0]
    assert first["entry_date"] == first_entry
    assert first["traded_weight"] == 0.0
    assert not first.get("plan_blocked")
    evidence = first["portfolio_constraints"]
    risk = [check for check in evidence["checks"]["checks"] if check["kind"] == "risk_budget"]
    assert risk and {check["reason_code"] for check in risk} == {"NO_RISKY_HOLDINGS"}
    assert evidence["risk_models"] == []
    # The run continues and trades on a later day.
    assert any(row["traded_weight"] > 0 for row in result.executions[1:])


def test_cash_only_targets_and_full_exits_pass_risk_budgets() -> None:
    from alphalab.sdk.v1 import (
        PortfolioConstraintSet,
        PortfolioDecision,
        RiskBudgetConstraint,
        RiskModelSpec,
    )
    from alphalab.strategy.portfolio_constraints import (
        verify_planned_portfolio_constraints,
        verify_portfolio_constraints,
    )

    data = _classified_data({"AAA": "TECH", "BBB": "FIN"})
    model = RiskModelSpec(lookback=60, minimum_observations=40)
    for constraint in (
        RiskBudgetConstraint(id="risk", classification=None, upper=0.6, risk_model=model),
        RiskBudgetConstraint(id="risk", classification="test_scheme:1", upper=0.6, risk_model=model),
    ):
        rules = PortfolioConstraintSet(constraints=(constraint,))
        cash = PortfolioDecision(target_weights={}, constraints=rules)
        checks = verify_portfolio_constraints(
            cash, project_constraints=None, constraint_data=data, covariance_by_model={}
        )
        assert all(check.reason_code == "NO_RISKY_HOLDINGS" for check in checks)

        # Selling everything: the pre-trade book is evaluated with its
        # covariance, the cash-only planned book needs none.
        covariance = pd.DataFrame(
            [[0.04, 0.0], [0.0, 0.04]], index=["AAA", "BBB"], columns=["AAA", "BBB"]
        )
        checks = verify_planned_portfolio_constraints(
            cash,
            {},
            {"AAA": 0.5, "BBB": 0.5},
            project_constraints=None,
            constraint_data=data,
            covariance_by_model={model: covariance},
            as_of=data.as_of,
        )
        assert checks and all(check.reason_code == "NO_RISKY_HOLDINGS" for check in checks)


def test_a_book_with_risky_holdings_and_no_variance_still_fails() -> None:
    from alphalab.sdk.v1 import (
        PortfolioConstraintSet,
        PortfolioDecision,
        RiskBudgetConstraint,
        RiskModelSpec,
    )
    from alphalab.strategy.portfolio_constraints import (
        PortfolioConstraintViolation,
        verify_portfolio_constraints,
    )

    model = RiskModelSpec(lookback=60, minimum_observations=40)
    rules = PortfolioConstraintSet(
        constraints=(RiskBudgetConstraint(id="risk", classification=None, upper=0.6, risk_model=model),)
    )
    zero = pd.DataFrame([[0.0, 0.0], [0.0, 0.0]], index=["AAA", "BBB"], columns=["AAA", "BBB"])
    with pytest.raises(PortfolioConstraintViolation) as excinfo:
        verify_portfolio_constraints(
            PortfolioDecision(target_weights={"AAA": 0.5, "BBB": 0.5}, constraints=rules),
            project_constraints=None,
            constraint_data=_classified_data({}),
            covariance_by_model={model: zero},
        )
    assert {check.reason_code for check in excinfo.value.checks} == {"RISK_UNDEFINED"}


def test_blocked_plan_keeps_its_execution_date_evidence(three_asset_constraint_case) -> None:
    from alphalab.sdk.v1 import GroupWeightConstraint, PortfolioConstraintSet
    from alphalab.strategy.engine import _execute_target, _portfolio_constraint_record
    from alphalab.strategy.portfolio_constraints import ConstraintInputs

    case = three_asset_constraint_case
    date = pd.Timestamp(case["as_of"])
    rows = pd.DataFrame(
        [
            {"date": date, "symbol": "AAA", "open": 10.0, "close": 10.0, "volume": 0.0, "amount": 0.0},
            {
                "date": date,
                "symbol": "CCC",
                "open": 10.0,
                "close": 10.0,
                "volume": 1_000_000.0,
                "amount": 10_000_000.0,
            },
        ]
    )
    cap = PortfolioConstraintSet(
        constraints=(
            GroupWeightConstraint(
                id="technology_cap", classification="test_scheme:1", groups=("TECH",), upper=0.6
            ),
        )
    )
    project = {"settings": {"portfolio_constraints": cap.to_dict()}}
    # AAA cannot be sold while CCC can be bought: TECH would move further
    # above its cap, so the opening plan is blocked.
    *_, audit = _execute_target(
        {
            "decision": {"target_weights": {"AAA": 0.6, "CCC": 0.4}},
            "policy": {"max_participation_rate": 1.0},
        },
        {"AAA": 700_000.0, "CCC": 300_000.0},
        0.0,
        {"AAA": 9.0, "CCC": 11.0},
        rows,
        1_000_000.0,
        field="open",
        project=project,
        strict_execution_data=False,
        session=None,
        as_of=date,
        event="session_open",
        execution_data_fill=False,
        constraint_data=case["data"].to_dict(),
    )

    record = audit["portfolio_constraints"]
    assert audit["plan_blocked"] is True and record["plan_blocked"] is True
    assert record["code"] == "PORTFOLIO_CONSTRAINT_VIOLATION"
    assert record["data_version"] == case["data"].data_version
    assert record["returns_through"] == (case["as_of"] - dt.timedelta(days=1)).isoformat()
    assert record["risk_models"] == []
    assert record["constraint_set_sha256"]["project"] == cap.constraint_set_sha256

    # The run summary rebuilds and verifies the blocked day's data version.
    summary, _warnings = _portfolio_constraint_record(
        [],
        [{"entry_date": str(date.date()), "plan_blocked": True, "portfolio_constraints": record}],
        ConstraintInputs.supplied(case["data"]),
        project,
    )
    assert summary["planned"]["blocked"] == 1
    assert summary["data_versions"] == 1
    assert summary["data_version_mismatches"] == []


_FILL_HANDLER = '''

@on_event(Event.FILL, id="rebalance_after_fill")
def rebalance_after_fill(context, state):
    # The save-time probe runs with synthetic symbols; act only in the backtest.
    if state.get("rebalanced_after_fill") or "AAA" not in context.universe:
        return None
    return PortfolioDecision(
        target_weights={"AAA": 0.25, "CCC": 0.375, "DDD": 0.375},
        state={**state, "rebalanced_after_fill": True},
        reason="after_fill",
        constraints=RULES,
    )
'''


def test_targets_returned_by_fill_handlers_keep_their_target_checks(
    tmp_path, constraint_backtest_kit
) -> None:
    from alphalab.strategy.engine import run_strategy_backtest
    from alphalab.strategy.repository import StrategyRepository

    kit = constraint_backtest_kit
    source = kit.strategy("minimum_variance").replace(
        "    execution,\n", "    Event,\n    execution,\n    on_event,\n"
    ) + _FILL_HANDLER
    repository = StrategyRepository(tmp_path / "fill.db")
    try:
        repository.create_project("fill_handler", name="Fill handler", source=source)
        result = run_strategy_backtest(
            repository,
            "fill_handler",
            "2024-04-01",
            "2024-08-30",
            kit.engine(),
            execution_data_policy="illustrative",
        )
    finally:
        repository.close()

    events = result.diagnostics["events"]
    handled = [event for event in events if event["event"] == "fill"]
    assert handled, "the fill handler ran"
    # Later fill events report the same last decision but return no new one.
    returned = [event for event in handled if event.get("portfolio_constraints")]
    assert len(returned) == 1
    assert returned[0]["decision_reason"] == "after_fill"
    evidence = returned[0]["portfolio_constraints"]
    assert evidence["stage"] == "target"
    assert evidence["as_of"] == returned[0]["date"]
    # The handler's target was executed and is counted with the run's decisions.
    executed = [row for row in result.executions if row["decision_date"] == returned[0]["date"]]
    assert executed
    summary = result.diagnostics["portfolio_constraints"]
    session_decisions = [
        event for event in events if event["event"] != "fill" and event.get("portfolio_constraints")
    ]
    assert summary["target"]["decisions"] == len(session_decisions) + 1


def _linear_conflict_rules(*risk_budgets):
    from alphalab.sdk.v1 import GroupWeightConstraint, PortfolioConstraintSet

    # TECH (AAA) and FIN (BBB) each capped at 40%: a fully invested book
    # needs 100%, so the linear limits conflict by 20 percentage points.
    return PortfolioConstraintSet(
        constraints=(
            GroupWeightConstraint(
                id="sector_cap", classification="test_scheme:1", groups=None, upper=0.40
            ),
            *risk_budgets,
        )
    )


def _optimizer_error(rules):
    from alphalab.sdk.v1 import optimize_portfolio
    from alphalab.sdk.v1.research import PortfolioOptimizationError

    with pytest.raises(PortfolioOptimizationError) as excinfo:
        optimize_portfolio(
            _two_asset_returns(),
            method="minimum_variance",
            minimum_observations=40,
            constraints=rules,
            constraint_data=_classified_data({"AAA": "TECH", "BBB": "FIN"}),
        )
    return excinfo.value


def test_a_risk_budget_below_one_over_n_is_reported_before_linear_options() -> None:
    from alphalab.sdk.v1 import RiskBudgetConstraint, RiskModelSpec

    error = _optimizer_error(
        _linear_conflict_rules(
            RiskBudgetConstraint(
                id="risk_cap",
                classification=None,
                upper=0.45,
                risk_model=RiskModelSpec(lookback=60, minimum_observations=40),
            )
        )
    )

    assert error.code == "CONSTRAINTS_INFEASIBLE"
    assert list(error.conflicting_constraints) == ["risk_cap"]
    [suggestion] = error.suggestions
    assert suggestion["constraint_id"] == "risk_cap" and suggestion["bound"] == "upper"
    assert suggestion["suggested"] == pytest.approx(0.5)
    assert suggestion["sufficient"] is False
    assert "2 subjects x upper 0.45 < 1" in str(error)


def test_linear_options_are_qualified_when_risk_budgets_are_active() -> None:
    from alphalab.sdk.v1 import RiskBudgetConstraint, RiskModelSpec

    error = _optimizer_error(
        _linear_conflict_rules(
            RiskBudgetConstraint(
                id="risk_cap",
                classification=None,
                upper=0.80,
                risk_model=RiskModelSpec(lookback=60, minimum_observations=40),
            )
        )
    )

    assert error.code == "CONSTRAINTS_INFEASIBLE"
    assert error.suggestions
    assert all(item["sufficient"] is False for item in error.suggestions)
    assert "linear limits only" in str(error) and "risk_cap" in str(error)
    assert "each sufficient on its own" not in str(error)


def test_linear_options_are_sufficient_without_risk_budgets() -> None:
    error = _optimizer_error(_linear_conflict_rules())

    assert error.code == "CONSTRAINTS_INFEASIBLE"
    assert error.suggestions
    assert all(item["sufficient"] is True for item in error.suggestions)
    assert "each sufficient on its own" in str(error)


def test_frames_date_each_classification_code_by_symbol() -> None:
    # A partial sync: AAA was classified in January only, BBB in February too.
    from alphalab.sdk.v1.constraints import constraint_data_from_frames

    factors = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-31", "2024-01-31", "2024-02-29"]),
            "symbol": ["AAA.SZ", "BBB.SZ", "BBB.SZ"],
            "field": ["citics_2019:1"] * 3,
            "value": [40.0, 36.0, 36.0],
        }
    )
    snapshot = constraint_data_from_frames("2024-03-05", daily_factors=factors).classifications[
        "citics_2019:1"
    ]
    assert snapshot.effective_date == dt.date(2024, 2, 29)
    assert snapshot.date_of("AAA.SZ") == dt.date(2024, 1, 31)
    assert snapshot.date_of("BBB.SZ") == dt.date(2024, 2, 29)


@pytest.mark.parametrize("codes", [[1.0, 2.0], [2.0, 1.0]])
def test_frames_reject_two_codes_for_one_symbol_on_its_latest_date(codes) -> None:
    # Review case: with AAA and BBB at 40% each and group 1 capped at 60%,
    # the last of AAA's two codes decided whether group 1 held 40% or 80%.
    from alphalab.sdk.v1.constraints import PortfolioConstraintError, constraint_data_from_frames

    factors = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-01-07"] * 3),
            "symbol": ["BBB.SZ", "AAA.SZ", "AAA.SZ"],
            "field": ["citics_2019:1"] * 3,
            "value": [1.0, *codes],
        }
    )
    with pytest.raises(PortfolioConstraintError) as excinfo:
        constraint_data_from_frames("2025-01-07", daily_factors=factors)
    assert excinfo.value.code == "CONSTRAINT_DATA_DUPLICATE"
    assert excinfo.value.subject == "AAA.SZ"


def test_frames_let_a_newer_code_supersede_older_duplicates() -> None:
    # Duplicates on an earlier date do not matter once a newer code exists.
    from alphalab.sdk.v1.constraints import constraint_data_from_frames

    factors = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-01-06", "2025-01-06", "2025-01-07", "2025-01-07"]),
            "symbol": ["AAA.SZ", "AAA.SZ", "AAA.SZ", "BBB.SZ"],
            "field": ["citics_2019:1"] * 4,
            "value": [1.0, 2.0, 2.0, 1.0],
        }
    )
    snapshot = constraint_data_from_frames("2025-01-07", daily_factors=factors).classifications[
        "citics_2019:1"
    ]
    assert snapshot.groups == {"AAA.SZ": "2", "BBB.SZ": "1"}

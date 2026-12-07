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

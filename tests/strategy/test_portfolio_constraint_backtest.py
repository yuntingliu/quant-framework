"""End-to-end portfolio constraints through the event backtest (issue #19, C5).

A fake data engine serves bars, dated industry codes, and month-end index
weights.  The strategy optimizes under its own rules with
``context.constraint_data()``; the core re-checks targets and planned weights
with data it builds from the same frames, and records the evidence.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from alphalab.sdk.v1.constraint_math import evaluate_constraints
from alphalab.sdk.v1.constraints import PortfolioConstraintSet
from alphalab.strategy.engine import run_strategy_backtest
from alphalab.strategy.repository import StrategyRepository
from alphalab.strategy.sdk_runtime import SdkRuntimeError


def _run(tmp_path: Path, kit, source: str, settings: dict | None = None):
    repository = StrategyRepository(tmp_path / "constraints.db")
    try:
        repository.create_project("constrained", name="Constrained", source=source, settings=settings)
        return run_strategy_backtest(
            repository,
            "constrained",
            "2024-04-01",
            "2024-08-30",
            kit.engine(),
            execution_data_policy="illustrative",
        )
    finally:
        repository.close()


@pytest.mark.parametrize("method", ["minimum_variance", "equal_weight", "risk_parity"])
def test_constrained_strategy_is_optimized_rechecked_and_recorded(tmp_path, method, constraint_backtest_kit) -> None:
    kit = constraint_backtest_kit
    result = _run(tmp_path, kit, kit.strategy(method))

    summary = result.diagnostics["portfolio_constraints"]
    assert summary["target"]["decisions"] >= 4
    assert summary["target"]["checks"]["fail"] == 0
    assert summary["planned"]["blocked"] == 0
    strategy_hash = PortfolioConstraintSet.from_dict(
        {"constraints": [{"kind": "group_weight", "id": "tech_cap", "classification": "citics_2019:1", "groups": ["62"], "upper": 0.30}]}
    ).constraint_set_sha256
    assert summary["strategy_constraint_set_sha256"] == [strategy_hash]

    # Every check names its data version; rebuilding the data from the same
    # tables reproduces that version, so the checks can be re-run independently.
    decisions = [event for event in result.diagnostics["events"] if event.get("portfolio_constraints")]
    assert not any(event.get("kind") == "constraint_data_snapshot" for event in result.diagnostics["events"])
    versions = {event["portfolio_constraints"]["data_version"] for event in decisions}
    planned = [row for row in result.executions if row.get("portfolio_constraints")]
    versions |= {row["portfolio_constraints"]["data_version"] for row in planned}
    assert decisions and planned and summary["data_versions"] == len(versions)
    assert summary["data_version_mismatches"] == []
    for event in decisions:
        evidence = event["portfolio_constraints"]
        assert evidence["stage"] == "target"
        rebuilt = kit.rebuilt_constraint_data(evidence["as_of"])
        assert rebuilt.data_version == evidence["data_version"]
        assert dict(rebuilt.classifications["citics_2019:1"].groups)["AAA"] == "62"
    strategy_set = PortfolioConstraintSet.from_dict(
        {"constraints": [{"kind": "group_weight", "id": "tech_cap", "classification": "citics_2019:1", "groups": ["62"], "upper": 0.30}]}
    )
    for row in planned:
        evidence = row["portfolio_constraints"]
        rebuilt = kit.rebuilt_constraint_data(evidence["as_of"])
        assert rebuilt.data_version == evidence["data_version"]
        recomputed = evaluate_constraints(
            strategy_set, rebuilt, row["executed_weights"], layer="strategy", stage="planned"
        )
        recorded = {
            (check["constraint_id"], check["subject"]): check["actual"]
            for check in evidence["checks"]["checks"]
            if check["layer"] == "strategy"
        }
        assert recomputed and set(recorded) == {(check.constraint_id, check.subject) for check in recomputed}
        for check in recomputed:
            assert recorded[(check.constraint_id, check.subject)] == pytest.approx(check.actual, abs=1e-12)

    # Booked weights respect the cap at every rebalance.
    for row in result.executions:
        tech = sum(row["executed_weights"].get(symbol, 0.0) for symbol in ("AAA", "BBB"))
        assert tech <= 0.30 + 1e-4


def test_project_rule_violation_fails_the_run_with_structured_details(tmp_path, constraint_backtest_kit) -> None:
    kit = constraint_backtest_kit
    with pytest.raises(SdkRuntimeError) as excinfo:
        _run(
            tmp_path,
            kit,
            kit.equal_weight_strategy(),
            settings={"portfolio_constraints": kit.project_rule(0.30)},
        )

    details = excinfo.value.details
    assert details["code"] == "PORTFOLIO_CONSTRAINT_VIOLATION"
    assert details["stage"] == "target"
    failing = [check for check in details["checks"]["checks"] if check["status"] == "fail"]
    assert [(check["layer"], check["constraint_id"], check["subject"]) for check in failing] == [
        ("project", "house_tech_cap", "62")
    ]
    assert failing[0]["actual"] == pytest.approx(0.50)
    assert failing[0]["upper"] == pytest.approx(0.30)


def test_project_rules_load_their_data_without_strategy_declarations(tmp_path, constraint_backtest_kit) -> None:
    kit = constraint_backtest_kit
    source = kit.equal_weight_strategy().replace('    "daily_factors": ["citics_2019:1"],\n', "")
    result = _run(
        tmp_path, kit, source, settings={"portfolio_constraints": kit.project_rule(0.60)}
    )

    summary = result.diagnostics["portfolio_constraints"]
    assert summary["project_constraint_set_sha256"]
    assert summary["target"]["checks"]["fail"] == 0
    assert summary["target"]["decisions"] >= 4


def test_infeasible_strategy_rules_fail_with_optimizer_suggestions(tmp_path, constraint_backtest_kit) -> None:
    kit = constraint_backtest_kit
    # Each cap is valid alone, but TECH <= 30% and FIN <= 30% cannot hold in a
    # fully invested portfolio of these four stocks.
    fin_cap = (
        "        GroupWeightConstraint(\n"
        '            id="fin_cap", classification="citics_2019:1", groups=("40",), upper=0.30\n'
        "        ),\n"
    )
    rules_end = "        ),\n    )\n)\n"
    assert kit.strategy().count(rules_end) == 1
    source = kit.strategy().replace(rules_end, "        ),\n" + fin_cap + "    )\n)\n")
    with pytest.raises(SdkRuntimeError) as excinfo:
        _run(tmp_path, kit, source)

    details = excinfo.value.details
    assert details["code"] == "CONSTRAINTS_INFEASIBLE"
    assert details["stage"] == "optimizer"
    assert set(details["conflicting_constraints"]) <= {"tech_cap", "fin_cap"}
    # Every option raises the caps by 40 percentage points in total; none is applied.
    by_option: dict[int, float] = {}
    for item in details["suggestions"]:
        assert item["bound"] == "upper" and item["suggested"] > item["current"]
        by_option[item["option"]] = by_option.get(item["option"], 0.0) + item["change"]
    assert by_option and all(total == pytest.approx(0.40, abs=2e-4) for total in by_option.values())


def test_benchmark_members_outside_the_universe_keep_their_classification(constraint_backtest_kit) -> None:
    import pandas as pd

    from alphalab.sdk.v1.constraints import constraint_data_from_frames
    from alphalab.strategy.engine import _prepare_data

    class MemberEngine(constraint_backtest_kit.engine):
        """The benchmark also holds EEE, a bank that is not in the run's universe."""

        def get_daily_factors(self, symbols, fields, start_date, end_date, **kwargs):
            frame = super().get_daily_factors(symbols, fields, start_date, end_date, **kwargs)
            extra = pd.DataFrame(
                [
                    {"date": date, "symbol": "EEE", "field": "citics_2019:1", "value": 40.0}
                    for date in self.snapshot_dates
                ]
            )
            # Like the runtime store: only the requested symbols come back.
            frame = pd.concat([frame, extra], ignore_index=True)
            return frame.loc[frame["symbol"].isin(symbols)].reset_index(drop=True)

        def get_index_components(self, index_symbols, start_date, end_date, **kwargs):
            frame = super().get_index_components(index_symbols, start_date, end_date, **kwargs)
            frame = frame.assign(weight=frame["weight"] * 0.9)
            extra = frame.drop_duplicates("date").assign(symbol="EEE", weight=0.1)
            return pd.concat([frame, extra], ignore_index=True)

    package = {
        "data_requirements": {
            "bars": ["open", "high", "low", "close", "volume", "amount"],
            "daily_factors": ["citics_2019:1"],
            "index_components": ["IDX"],
        }
    }
    prepared = _prepare_data(
        MemberEngine(), package, pd.Timestamp("2024-01-01"), pd.Timestamp("2024-08-30")
    )

    assert "EEE" not in prepared.all_symbols
    data = constraint_data_from_frames(
        "2024-06-28",
        daily_factors=prepared.daily_factors,
        index_components=prepared.index_components,
    )
    # Industry-level benchmark weights can count EEE as a bank.
    assert dict(data.classifications["citics_2019:1"].groups)["EEE"] == "40"
    assert data.benchmarks["IDX"].weights["EEE"] == pytest.approx(0.1)

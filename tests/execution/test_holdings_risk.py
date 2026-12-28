"""Holdings risk: contributions, scenarios, shocks, and honest gaps."""

from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from alphalab.analytics.holdings_risk import (
    DISCLAIMER,
    HoldingsRiskParameters,
    analyse,
    frozen_inputs,
    input_hash,
)

SYMBOLS = ("AAA", "BBB", "CCC", "DDD")


def make_series(days: int = 400, seed: int = 11) -> dict[str, list[list]]:
    rng = np.random.default_rng(seed)
    factors = rng.normal(0.0, 0.01, size=days)
    calendar = pd.date_range("2024-01-01", periods=days, freq="D")
    series: dict[str, list[list]] = {}
    for index, symbol in enumerate(SYMBOLS):
        idiosyncratic = rng.normal(0.0, 0.008 + index * 0.002, size=days)
        returns = factors + idiosyncratic
        prices = 100.0 * np.cumprod(1.0 + returns)
        series[symbol] = [
            [str(calendar[day].date()), round(float(value), 6)]
            for day, value in enumerate(prices)
        ]
    return series


def make_inputs(
    days: int = 400,
    parameters: HoldingsRiskParameters | None = None,
    volumes: dict[str, float] | None = None,
    benchmark: dict | None = None,
) -> dict:
    series = make_series(days)
    holdings = []
    for index, symbol in enumerate(SYMBOLS):
        price = float(series[symbol][-1][1])
        quantity = 1000.0 * (index + 1)
        holdings.append(
            {
                "symbol": symbol,
                "quantity": quantity,
                "price": price,
                "market_value": quantity * price,
            }
        )
    return frozen_inputs(
        holdings=holdings,
        series=series,
        volumes=volumes,
        benchmark=benchmark,
        price_date="2026-07-10",
        parameters=parameters or HoldingsRiskParameters(),
        source="demo",
    )


def make_benchmark(days: int = 400, seed: int = 11) -> dict:
    """The common factor the synthetic prices share, as a labelled proxy."""
    rng = np.random.default_rng(seed)
    factors = rng.normal(0.0, 0.01, size=days)
    calendar = pd.date_range("2024-01-01", periods=days, freq="D")
    prices = 100.0 * np.cumprod(1.0 + factors)
    return {
        "symbol": "PROXY",
        "kind": "test",
        "series": [
            [str(calendar[day].date()), round(float(value), 6)]
            for day, value in enumerate(prices)
        ],
    }


def test_the_result_is_reproducible_and_carries_its_hash():
    inputs = make_inputs()
    first = analyse(inputs)
    second = analyse(inputs)
    assert first == second
    assert first["input_hash"] == input_hash(inputs)
    assert first["method"] == "holdings_risk_v5"
    assert first["disclaimer"] == DISCLAIMER
    assert "frequency" in first["assumptions"]


def test_changing_a_parameter_changes_the_hash_but_not_an_old_result():
    baseline = analyse(make_inputs())
    stricter = analyse(make_inputs(parameters=HoldingsRiskParameters(minimum_observations=120)))
    assert baseline["input_hash"] != stricter["input_hash"]
    # The first analysis is untouched by running the second.
    assert analyse(make_inputs()) == baseline


def test_contributions_sum_to_the_portfolio_volatility():
    result = analyse(make_inputs())
    volatility = result["portfolio"]["annualized_volatility"]
    assert volatility and volatility > 0
    contributions = result["contributions"]
    assert all(item["evaluated"] for item in contributions)
    total = sum(item["contribution_to_volatility"] for item in contributions)
    assert total == pytest.approx(volatility, rel=1e-9)
    shares = sum(item["share_of_risk"] for item in contributions)
    assert shares == pytest.approx(1.0, rel=1e-9)
    assert all(item["annualized_volatility"] > 0 for item in contributions)


def test_concentration_describes_the_portfolio_that_is_actually_held():
    result = analyse(make_inputs())
    concentration = result["concentration"]
    weights = sorted((item["weight"] for item in result["holdings"]), reverse=True)
    assert concentration["positions"] == len(SYMBOLS)
    largest = max(result["holdings"], key=lambda item: item["weight"])["symbol"]
    assert concentration["largest"] == largest
    assert concentration["top1_weight"] == pytest.approx(weights[0])
    assert concentration["top3_weight"] == pytest.approx(sum(weights[:3]))
    assert concentration["hhi"] == pytest.approx(sum(weight * weight for weight in weights))
    assert concentration["effective_positions"] == pytest.approx(1.0 / concentration["hhi"])
    assert concentration["evaluated"] is True


def test_historical_scenarios_are_worst_ordered_windows_without_overlap():
    parameters = HoldingsRiskParameters(scenario_window=20, scenario_count=3)
    result = analyse(make_inputs(parameters=parameters))
    items = result["scenarios"]["items"]
    assert len(items) == 3
    assert result["scenarios"]["complete"] is True
    returns = [item["portfolio_return"] for item in items]
    assert returns == sorted(returns), "the reported windows are the worst first"
    assert all(item["evaluated"] for item in items)
    spans = [(item["start"], item["end"]) for item in items]
    assert len(set(spans)) == 3
    assert all(start < end for start, end in spans)


def test_price_volatility_and_correlation_shocks_are_mechanical_what_ifs():
    result = analyse(make_inputs())
    shocks = result["shocks"]
    holdings_value = sum(item["market_value"] for item in result["holdings"])
    assert shocks["price_shock"]["loss_value"] == pytest.approx(-0.10 * holdings_value)
    assert shocks["price_shock"]["evaluated"] is True

    baseline = result["portfolio"]["annualized_volatility"]
    assert shocks["volatility"]["shocked_annualized_volatility"] == pytest.approx(baseline * 1.5)
    assert shocks["correlation"]["evaluated"] is True
    assert shocks["correlation"]["shocked_annualized_volatility"] > baseline
    assert "not forecasts" in shocks["note"]


def test_a_position_without_enough_history_is_marked_unevaluated_not_zero():
    inputs = make_inputs()
    short_symbol = "DDD"
    inputs["series"][short_symbol] = inputs["series"][short_symbol][-5:]
    result = analyse(inputs)
    assert short_symbol in result["unevaluated"]["symbols"]
    assert "usable observations" in result["unevaluated"]["reasons"][short_symbol]
    assert result["unevaluated"]["weight_share"] == pytest.approx(
        next(item["weight"] for item in result["holdings"] if item["symbol"] == short_symbol)
    )
    assert all(item["symbol"] != short_symbol for item in result["contributions"])
    assert result["scenarios"]["complete"] is False
    assert "excluded" in result["scenarios"]["partial"]
    assert any("could not be evaluated" in warning for warning in result["warnings"])


def test_a_position_with_no_history_at_all_is_reported_with_a_reason():
    inputs = make_inputs()
    inputs["series"].pop("CCC")
    result = analyse(inputs)
    assert result["unevaluated"]["reasons"]["CCC"] == "no price history was supplied for this symbol"
    assert all(item["symbol"] != "CCC" for item in result["contributions"])


def test_duplicate_holdings_and_unsorted_inputs_hash_the_same():
    inputs = make_inputs()
    series = make_series()
    holdings = inputs["holdings"]
    parameters = HoldingsRiskParameters()
    forwards = frozen_inputs(
        holdings=holdings, series=series, price_date="2026-07-10", parameters=parameters
    )
    backwards = frozen_inputs(
        holdings=list(reversed(holdings)),
        series=dict(reversed(list(series.items()))),
        price_date="2026-07-10",
        parameters=parameters,
    )
    assert input_hash(forwards) == input_hash(backwards)
    assert analyse(forwards)["portfolio"] == analyse(backwards)["portfolio"]


def test_an_empty_account_returns_a_complete_unevaluated_shape():
    """Every early return must keep the same keys so a consumer never sees {}."""
    inputs = frozen_inputs(
        holdings=[],
        series={},
        price_date="2026-07-10",
        parameters=HoldingsRiskParameters(),
        source="demo",
    )
    result = analyse(inputs)
    assert result["unevaluated"]["reason"] == "no valued holdings"
    assert result["warnings"]
    assert result["disclaimer"] == DISCLAIMER

    portfolio = result["portfolio"]
    assert portfolio["evaluated"] is False
    assert portfolio["annualized_volatility"] is None
    assert portfolio["observations"] == 0
    assert portfolio["symbols"] == []
    assert isinstance(portfolio["note"], str) and portfolio["note"]

    concentration = result["concentration"]
    assert concentration["evaluated"] is False
    assert concentration["effective_positions"] is None
    assert concentration["top1_weight"] is None
    assert concentration["hhi"] is None
    assert concentration["positions"] == 0

    assert set(result["shocks"]) >= {"price_shock", "volatility", "correlation", "note"}
    for name in ("price_shock", "volatility", "correlation"):
        assert result["shocks"][name]["evaluated"] is False
        assert result["shocks"][name]["unevaluated_reason"]

    assert result["scenarios"]["items"] == []
    assert result["scenarios"]["unevaluated_reason"] == "no valued holdings"


def test_a_portfolio_without_history_keeps_the_same_unevaluated_shape():
    inputs = make_inputs()
    for symbol in SYMBOLS:
        inputs["series"][symbol] = inputs["series"][symbol][-3:]
    result = analyse(inputs)
    assert result["portfolio"]["evaluated"] is False
    assert result["portfolio"]["annualized_volatility"] is None
    assert result["concentration"]["evaluated"] is False
    assert result["shocks"]["volatility"]["evaluated"] is False
    assert result["scenarios"]["items"] == []
    assert result["scenarios"]["unevaluated_reason"]
    assert result["unevaluated"]["symbols"]


def test_parameters_reject_unusable_values():
    with pytest.raises(ValueError, match="minimum_observations"):
        HoldingsRiskParameters(minimum_observations=1)
    with pytest.raises(ValueError, match="price_shock"):
        HoldingsRiskParameters(price_shock=0.5)
    with pytest.raises(ValueError, match="confidence"):
        HoldingsRiskParameters(confidence=1.0)
    with pytest.raises(ValueError, match="volatility_multiplier"):
        HoldingsRiskParameters(volatility_multiplier=float("nan"))


def test_volatility_is_annualized_from_daily_returns():
    inputs = make_inputs()
    result = analyse(inputs)
    volatility = result["portfolio"]["annualized_volatility"]
    assert volatility is not None and math.isfinite(volatility)
    assert 0.0 < volatility < 2.0, "daily equity series should annualize into a plausible band"
    assert result["portfolio"]["observations"] > 100


def test_tail_risk_is_evaluated_with_a_positive_loss():
    result = analyse(make_inputs())
    tail = result["tail"]
    assert tail["evaluated"] is True
    assert tail["method"] == "historical simulation"
    assert tail["observations"] >= 60
    assert 0.0 <= tail["value_at_risk"] < 0.25
    assert tail["expected_shortfall"] >= tail["value_at_risk"] - 1e-12


def test_a_stricter_confidence_cannot_lower_the_loss():
    loose = analyse(make_inputs(parameters=HoldingsRiskParameters(confidence=0.95)))["tail"]
    strict = analyse(make_inputs(parameters=HoldingsRiskParameters(confidence=0.99)))["tail"]
    assert strict["value_at_risk"] >= loose["value_at_risk"] - 1e-12
    assert strict["expected_shortfall"] >= loose["expected_shortfall"] - 1e-12


def test_diversification_ratio_and_correlation_are_reported():
    result = analyse(make_inputs())
    portfolio = result["portfolio"]
    ratio = portfolio["diversification_ratio"]
    assert ratio is not None and ratio >= 1.0 - 1e-9, "spreading cannot increase volatility"
    assert portfolio["weighted_average_volatility"] >= portfolio["annualized_volatility"]
    correlation = portfolio["average_pairwise_correlation"]
    assert correlation is not None and -1.0 <= correlation <= 1.0


def test_tail_risk_reports_gaps_instead_of_zeros():
    inputs = make_inputs(
        days=90, parameters=HoldingsRiskParameters(minimum_observations=120)
    )
    tail = analyse(inputs)["tail"]
    assert tail["evaluated"] is False
    assert tail["value_at_risk"] is None
    assert tail["expected_shortfall"] is None
    assert tail["observations"] == 0
    assert "minimum" in tail["note"] or "enough price history" in tail["note"]


def test_liquidity_days_are_exact_and_the_slowest_is_named():
    volumes = {"AAA": 4_000.0, "BBB": 10_000.0, "CCC": 20_000.0, "DDD": 40_000.0}
    result = analyse(make_inputs(volumes=volumes))
    liquidity = result["liquidity"]

    assert liquidity["evaluated"] is True
    assert liquidity["participation"] == pytest.approx(0.10)
    days = {item["symbol"]: item["days_to_liquidate"] for item in liquidity["positions"]}
    assert days == pytest.approx({"AAA": 2.5, "BBB": 2.0, "CCC": 1.5, "DDD": 1.0})
    assert liquidity["max_days_to_liquidate"] == pytest.approx(2.5)
    assert liquidity["slowest_symbol"] == "AAA"
    assert liquidity["unevaluated_symbols"] == []


def test_liquidity_is_unevaluated_per_symbol_without_volume_history():
    result = analyse(make_inputs(volumes={"AAA": 4_000.0}))
    liquidity = result["liquidity"]

    assert liquidity["evaluated"] is True
    assert liquidity["unevaluated_symbols"] == ["BBB", "CCC", "DDD"]
    missing = next(item for item in liquidity["positions"] if item["symbol"] == "BBB")
    assert missing["days_to_liquidate"] is None
    assert missing["reason"]
    assert liquidity["max_days_to_liquidate"] == pytest.approx(2.5)


def test_without_any_volume_history_liquidity_is_not_guessed():
    liquidity = analyse(make_inputs())["liquidity"]

    assert liquidity["evaluated"] is False
    assert liquidity["max_days_to_liquidate"] is None
    assert liquidity["slowest_symbol"] is None
    assert len(liquidity["unevaluated_symbols"]) == len(SYMBOLS)
    assert "average daily volume" in liquidity["note"]


def test_slow_positions_are_flagged_against_the_configured_limit():
    parameters = HoldingsRiskParameters(slow_liquidation_days=2.0)
    volumes = {"AAA": 4_000.0, "BBB": 10_000.0, "CCC": 20_000.0, "DDD": 40_000.0}
    positions = {
        item["symbol"]: item
        for item in analyse(make_inputs(parameters=parameters, volumes=volumes))["liquidity"]["positions"]
    }
    assert positions["AAA"]["slow"] is True
    assert positions["BBB"]["slow"] is False


def test_volumes_change_the_input_hash():
    without = make_inputs()
    with_volumes = make_inputs(volumes={"AAA": 4_000.0})
    assert input_hash(without) != input_hash(with_volumes)


def test_liquidity_parameters_reject_unusable_values():
    with pytest.raises(ValueError, match="liquidation_participation"):
        HoldingsRiskParameters(liquidation_participation=0.0)
    with pytest.raises(ValueError, match="liquidation_participation"):
        HoldingsRiskParameters(liquidation_participation=1.5)
    with pytest.raises(ValueError, match="slow_liquidation_days"):
        HoldingsRiskParameters(slow_liquidation_days=0.0)
    with pytest.raises(ValueError, match="volume_lookback_days"):
        HoldingsRiskParameters(volume_lookback_days=1)


def test_an_empty_account_has_the_same_liquidity_shape():
    inputs = frozen_inputs(
        holdings=[],
        series={},
        price_date=None,
        parameters=HoldingsRiskParameters(),
    )
    liquidity = analyse(inputs)["liquidity"]
    assert liquidity["evaluated"] is False
    assert liquidity["positions"] == []
    assert liquidity["max_days_to_liquidate"] is None


def test_exposure_advice_scales_to_the_volatility_target():
    parameters = HoldingsRiskParameters(target_annualized_volatility=0.10)
    result = analyse(make_inputs(parameters=parameters))
    exposure = result["hedge"]["exposure"]
    volatility = result["portfolio"]["annualized_volatility"]

    assert exposure["evaluated"] is True
    assert exposure["exposure_needed"] == pytest.approx(min(1.0, 0.10 / volatility))
    assert exposure["cash_weight_needed"] == pytest.approx(1.0 - exposure["exposure_needed"])
    assert exposure["projected_annualized_volatility"] == pytest.approx(
        volatility * exposure["exposure_needed"]
    )
    assert exposure["projected_expected_shortfall"] == pytest.approx(
        result["tail"]["expected_shortfall"] * exposure["exposure_needed"]
    )


def test_a_target_above_the_current_volatility_needs_no_derisking():
    parameters = HoldingsRiskParameters(target_annualized_volatility=0.90)
    exposure = analyse(make_inputs(parameters=parameters))["hedge"]["exposure"]

    assert exposure["evaluated"] is True
    assert exposure["exposure_needed"] == pytest.approx(1.0)
    assert exposure["cash_weight_needed"] == pytest.approx(0.0)
    assert "already meets" in exposure["note"]


def test_beta_hedge_uses_the_supplied_benchmark():
    result = analyse(make_inputs(benchmark=make_benchmark()))
    hedge = result["hedge"]["benchmark"]
    total_value = sum(item["market_value"] for item in result["holdings"])

    assert hedge["evaluated"] is True
    assert hedge["symbol"] == "PROXY"
    assert hedge["kind"] == "test"
    assert hedge["observations"] >= 60
    assert hedge["beta"] == pytest.approx(1.0, rel=0.05)
    assert 0.0 < hedge["r_squared"] <= 1.0
    assert hedge["hedge_effectiveness"] == pytest.approx(hedge["r_squared"])
    assert hedge["short_notional"] == pytest.approx(hedge["beta"] * total_value)
    assert 0.0 <= hedge["residual_annualized_volatility"] <= (
        result["portfolio"]["annualized_volatility"] + 1e-9
    )


def test_without_a_benchmark_the_beta_hedge_is_unevaluated():
    hedge = analyse(make_inputs())["hedge"]["benchmark"]

    assert hedge["evaluated"] is False
    assert hedge["beta"] is None
    assert hedge["short_notional"] is None
    assert "no benchmark" in hedge["note"].lower()


def test_a_benchmark_with_too_little_overlap_is_unevaluated():
    benchmark = make_benchmark()
    benchmark["series"] = benchmark["series"][-10:]
    hedge = analyse(make_inputs(benchmark=benchmark))["hedge"]["benchmark"]

    assert hedge["evaluated"] is False
    assert hedge["observations"] < 60
    assert "overlapping" in hedge["note"]


def test_the_benchmark_changes_the_input_hash():
    assert input_hash(make_inputs()) != input_hash(make_inputs(benchmark=make_benchmark()))


def test_hedge_parameters_reject_unusable_values():
    with pytest.raises(ValueError, match="target_annualized_volatility"):
        HoldingsRiskParameters(target_annualized_volatility=0.0)
    with pytest.raises(ValueError, match="target_annualized_volatility"):
        HoldingsRiskParameters(target_annualized_volatility=float("nan"))


def test_an_empty_account_has_the_same_hedge_shape():
    inputs = frozen_inputs(
        holdings=[],
        series={},
        price_date=None,
        parameters=HoldingsRiskParameters(),
    )
    hedge = analyse(inputs)["hedge"]
    assert hedge["evaluated"] is False
    assert hedge["exposure"]["evaluated"] is False
    assert hedge["benchmark"]["evaluated"] is False
    assert hedge["exposure"]["exposure_needed"] is None


def _index(days: int) -> list[str]:
    return [
        str(timestamp.date())
        for timestamp in pd.date_range("2025-01-01", periods=days, freq="D")
    ]


def test_a_missing_session_breaks_a_scenario_window():
    """A gap must not be removed so that two non-adjacent losses look consecutive."""
    dates = ["2025-01-06", "2025-01-07", "2025-01-08", "2025-01-09", "2025-01-10", "2025-01-13"]
    a = [
        [day, close]
        for day, close in zip(dates, [100.0, 90.0, None, 90.0, 81.0, 81.0])
        if close is not None
    ]
    b = [[day, 100.0] for day in dates]
    holdings = [
        {"symbol": "A", "quantity": 1000.0, "price": 100.0, "market_value": 100_000.0},
        {"symbol": "B", "quantity": 1000.0, "price": 100.0, "market_value": 100_000.0},
    ]
    parameters = HoldingsRiskParameters(
        minimum_observations=2, scenario_window=2, scenario_count=2
    )
    inputs = frozen_inputs(
        holdings=holdings,
        series={"A": a, "B": b},
        price_date=dates[-1],
        parameters=parameters,
    )
    items = analyse(inputs)["scenarios"]["items"]

    assert items
    assert items[0]["portfolio_return"] == pytest.approx(-0.05)
    assert items[0]["start"] == "2025-01-10"
    assert items[0]["end"] == "2025-01-13"


def test_adjacent_complete_sessions_across_a_weekend_stay_one_window():
    dates = ["2025-01-09", "2025-01-10", "2025-01-13"]
    series = {
        "A": [[dates[0], 100.0], [dates[1], 95.0], [dates[2], 90.25]],
    }
    holdings = [
        {"symbol": "A", "quantity": 1000.0, "price": 100.0, "market_value": 100_000.0}
    ]
    parameters = HoldingsRiskParameters(
        minimum_observations=2, scenario_window=2, scenario_count=2
    )
    inputs = frozen_inputs(
        holdings=holdings,
        series=series,
        price_date=dates[-1],
        parameters=parameters,
    )
    items = analyse(inputs)["scenarios"]["items"]

    assert items
    assert items[0]["portfolio_return"] == pytest.approx(0.95 * 0.95 - 1.0)
    assert items[0]["start"] == "2025-01-10"
    assert items[0]["end"] == "2025-01-13"


def test_the_hedge_notional_covers_only_the_evaluated_holdings():
    closes = [100.0, 110.0, 99.0, 100.0] * 16
    dates = _index(len(closes))
    benchmark = {
        "symbol": "BENCH",
        "kind": "test",
        "series": [[day, close] for day, close in zip(dates, closes)],
    }
    a = [[day, close] for day, close in zip(dates, closes)]
    b = [[dates[0], 100.0], [dates[1], 100.0], [dates[2], 100.0]]
    holdings = [
        {"symbol": "A", "quantity": 10.0, "price": 100.0, "market_value": 1_000.0},
        {"symbol": "B", "quantity": 90.0, "price": 100.0, "market_value": 9_000.0},
    ]
    parameters = HoldingsRiskParameters(minimum_observations=60)
    inputs = frozen_inputs(
        holdings=holdings,
        series={"A": a, "B": b},
        benchmark=benchmark,
        price_date=dates[-1],
        parameters=parameters,
    )
    hedge = analyse(inputs)["hedge"]["benchmark"]

    assert hedge["evaluated"] is True
    assert hedge["beta"] == pytest.approx(1.0)
    assert hedge["coverage"] == pytest.approx(0.1)
    assert hedge["covered_value"] == pytest.approx(1_000.0)
    assert hedge["partial"] is True
    assert hedge["short_notional"] == pytest.approx(1_000.0)
    assert hedge["short_notional_share"] == pytest.approx(0.1)
    assert "covers" in hedge["note"]


def test_a_flat_portfolio_leaves_the_hedge_metrics_null_and_json_safe():
    closes = [100.0, 110.0, 99.0, 100.0] * 16
    dates = _index(len(closes))
    benchmark = {
        "symbol": "BENCH",
        "kind": "test",
        "series": [[day, close] for day, close in zip(dates, closes)],
    }
    flat = [[day, 100.0] for day in dates]
    holdings = [
        {"symbol": "A", "quantity": 10.0, "price": 100.0, "market_value": 1_000.0}
    ]
    parameters = HoldingsRiskParameters(minimum_observations=60)
    inputs = frozen_inputs(
        holdings=holdings,
        series={"A": flat},
        benchmark=benchmark,
        price_date=dates[-1],
        parameters=parameters,
    )
    result = analyse(inputs)
    hedge = result["hedge"]["benchmark"]

    assert hedge["evaluated"] is False
    assert hedge["beta"] is None
    assert hedge["correlation"] is None
    assert hedge["r_squared"] is None
    assert hedge["hedge_effectiveness"] is None
    assert hedge["short_notional"] is None
    assert "variance" in hedge["note"]
    json.dumps(result, allow_nan=False)

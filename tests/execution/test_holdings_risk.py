"""Holdings risk: contributions, scenarios, shocks, and honest gaps."""

from __future__ import annotations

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
        price_date="2026-07-10",
        parameters=parameters or HoldingsRiskParameters(),
        source="demo",
    )


def test_the_result_is_reproducible_and_carries_its_hash():
    inputs = make_inputs()
    first = analyse(inputs)
    second = analyse(inputs)
    assert first == second
    assert first["input_hash"] == input_hash(inputs)
    assert first["method"] == "holdings_risk_v3"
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

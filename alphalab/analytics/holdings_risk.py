"""Holdings-based risk for a paper account.

Everything here is computed from a frozen snapshot: the positions, their prices,
the daily close series used, and the parameters. The caller stores those inputs
next to the result, keyed by their hash, so the same analysis can be replayed
later and produce the same numbers.

Two rules shape the output:

* **Missing information is never guessed.** A position without enough price
  history is reported as ``evaluated: false`` with a reason, and the analysis
  states which share of the portfolio that leaves uncovered.
* **Risk numbers are not a promise.** Every result repeats the assumptions and a
  disclaimer; nothing here is a forecast of returns.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

TRADING_DAYS = 252
METHOD = "holdings_risk_v5"
DISCLAIMER = (
    "Risk metrics describe past co-movement of these holdings; they are not a "
    "forecast and not a guarantee of future returns."
)


@dataclass(frozen=True)
class HoldingsRiskParameters:
    """Analysis parameters; changing one changes the input hash, never an old result."""

    lookback_days: int = 750
    minimum_observations: int = 60
    scenario_window: int = 20
    scenario_count: int = 3
    price_shock: float = -0.10
    volatility_multiplier: float = 1.5
    correlation_shift: float = 0.20
    confidence: float = 0.95
    #: Share of average daily volume assumed per liquidation day.
    liquidation_participation: float = 0.10
    #: Positions needing more days than this are the slow ones to exit.
    slow_liquidation_days: float = 3.0
    #: Trading days behind the volume average used for the liquidation estimate.
    volume_lookback_days: int = 20
    #: Annualized volatility the exposure advice aims for (0.15 = 15%).
    target_annualized_volatility: float = 0.15

    def __post_init__(self) -> None:
        for name in (
            "lookback_days",
            "minimum_observations",
            "scenario_window",
            "scenario_count",
            "volume_lookback_days",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 2:
                raise ValueError(f"{name} must be a whole number of at least 2, got {value!r}")
        if self.scenario_count < 1:
            raise ValueError("scenario_count must be at least 1")
        for name in ("price_shock", "volatility_multiplier", "correlation_shift", "confidence"):
            value = float(getattr(self, name))
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite, got {value!r}")
        if not -1.0 <= self.price_shock <= 0.0:
            raise ValueError("price_shock must be between -1 and 0 (a loss)")
        if self.volatility_multiplier <= 0:
            raise ValueError("volatility_multiplier must be positive")
        if not -1.0 <= self.correlation_shift <= 1.0:
            raise ValueError("correlation_shift must be between -1 and 1")
        if not 0.0 < self.confidence < 1.0:
            raise ValueError("confidence must be between 0 and 1")
        if not 0.0 < float(self.liquidation_participation) <= 1.0:
            raise ValueError("liquidation_participation must be between 0 (exclusive) and 1")
        if not math.isfinite(float(self.slow_liquidation_days)) or self.slow_liquidation_days <= 0:
            raise ValueError("slow_liquidation_days must be a positive number")
        if (
            not math.isfinite(float(self.target_annualized_volatility))
            or self.target_annualized_volatility <= 0
        ):
            raise ValueError("target_annualized_volatility must be a positive number")

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def frozen_inputs(
    *,
    holdings: Iterable[Mapping[str, Any]],
    series: Mapping[str, Sequence[Sequence[Any]]],
    price_date: str | None,
    parameters: HoldingsRiskParameters,
    source: str = "demo",
    volumes: Mapping[str, Any] | None = None,
    benchmark: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The exact inputs of one analysis, in a JSON-safe canonical shape."""
    frozen_holdings = sorted(
        (
            {
                "symbol": str(item["symbol"]).upper(),
                "quantity": float(item["quantity"]),
                "price": float(item["price"]),
                "market_value": float(
                    item.get("market_value")
                    if item.get("market_value") is not None
                    else float(item["quantity"]) * float(item["price"])
                ),
            }
            for item in holdings
        ),
        key=lambda item: item["symbol"],
    )
    frozen_series = {
        str(symbol).upper(): [[str(date), float(close)] for date, close in values]
        for symbol, values in sorted(series.items())
    }
    frozen_volumes: dict[str, float] = {}
    for symbol, value in sorted((volumes or {}).items()):
        number = _finite(value)
        if number is not None and number > 0:
            frozen_volumes[str(symbol).upper()] = number
    frozen_benchmark = None
    if benchmark:
        benchmark_series = []
        for point in benchmark.get("series") or []:
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                continue
            close = _finite(point[1])
            if close is None or close <= 0:
                continue
            benchmark_series.append([str(point[0]), close])
        if benchmark_series:
            frozen_benchmark = {
                "symbol": str(benchmark.get("symbol") or "benchmark"),
                "kind": str(benchmark.get("kind") or "series"),
                "series": benchmark_series,
            }
    return {
        "method": METHOD,
        "holdings": frozen_holdings,
        "series": frozen_series,
        "volumes": frozen_volumes,
        "benchmark": frozen_benchmark,
        "price_date": price_date,
        "parameters": parameters.as_dict(),
        "source": source,
    }


def input_hash(inputs: Mapping[str, Any]) -> str:
    body = json.dumps(inputs, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _empty_concentration() -> dict[str, Any]:
    """The stable shape of an unevaluated concentration block."""
    return {
        "positions": 0,
        "evaluated_positions": 0,
        "top1_weight": None,
        "top3_weight": None,
        "hhi": None,
        "effective_positions": None,
        "largest": None,
        "evaluated": False,
    }


def _empty_portfolio() -> dict[str, Any]:
    return {
        "annualized_volatility": None,
        "weighted_average_volatility": None,
        "diversification_ratio": None,
        "average_pairwise_correlation": None,
        "observations": 0,
        "symbols": [],
        "evaluated": False,
        "note": (
            "Not evaluated: the analysis needs valued positions and enough price history "
            "before it can estimate a portfolio volatility."
        ),
    }


def _empty_tail(confidence: float, reason: str) -> dict[str, Any]:
    """The stable shape of an unevaluated tail block: nulls, never zeros."""
    return {
        "method": "historical simulation",
        "confidence": confidence,
        "value_at_risk": None,
        "expected_shortfall": None,
        "observations": 0,
        "evaluated": False,
        "note": reason,
    }


def _empty_liquidity(
    participation: float, slow_days: float, reason: str
) -> dict[str, Any]:
    return {
        "method": "days to liquidate at a share of average daily volume",
        "participation": participation,
        "slow_liquidation_days": slow_days,
        "positions": [],
        "unevaluated_symbols": [],
        "max_days_to_liquidate": None,
        "slowest_symbol": None,
        "evaluated": False,
        "note": reason,
    }


def _liquidity_block(
    holdings: Sequence[Mapping[str, Any]],
    volumes: Mapping[str, Any],
    participation: float,
    slow_days: float,
) -> dict[str, Any]:
    """How many trading days each position needs to exit at a share of its ADV.

    A symbol without volume history is reported as unevaluated with a reason; it is
    never treated as infinitely liquid (or as zero days).
    """
    positions: list[dict[str, Any]] = []
    for item in holdings:
        symbol = str(item["symbol"]).upper()
        quantity = float(item["quantity"])
        volume = _finite(volumes.get(symbol))
        entry: dict[str, Any] = {
            "symbol": symbol,
            "quantity": quantity,
            "average_daily_volume": volume,
            "participation": participation,
            "days_to_liquidate": None,
            "slow": False,
            "evaluated": False,
            "reason": None,
        }
        if volume is None or volume <= 0:
            entry["reason"] = "no average daily volume was supplied for this symbol"
        elif quantity <= 0:
            entry["reason"] = "the position has no quantity to liquidate"
        else:
            days = quantity / (volume * participation)
            entry["days_to_liquidate"] = days
            entry["slow"] = days > slow_days
            entry["evaluated"] = True
        positions.append(entry)

    evaluated = [item for item in positions if item["evaluated"]]
    slowest = max(evaluated, key=lambda item: item["days_to_liquidate"]) if evaluated else None
    return {
        "method": "days to liquidate at a share of average daily volume",
        "participation": participation,
        "slow_liquidation_days": slow_days,
        "positions": positions,
        "unevaluated_symbols": sorted(
            item["symbol"] for item in positions if not item["evaluated"]
        ),
        "max_days_to_liquidate": slowest["days_to_liquidate"] if slowest else None,
        "slowest_symbol": slowest["symbol"] if slowest else None,
        "evaluated": bool(evaluated),
        "note": (
            "Estimated trading days to exit each position at the configured share of its "
            "average daily volume; a planning estimate, not an execution schedule."
        ),
    }


def _empty_hedge(target: float, reason: str) -> dict[str, Any]:
    """Stable shape when no hedge advice can be computed."""
    return {
        "method": "exposure scaling and minimum-variance hedge",
        "target_annualized_volatility": float(target),
        "exposure": {
            "current_annualized_volatility": None,
            "exposure_needed": None,
            "cash_weight_needed": None,
            "projected_annualized_volatility": None,
            "projected_expected_shortfall": None,
            "evaluated": False,
            "note": reason,
        },
        "benchmark": {
            "symbol": None,
            "kind": None,
            "observations": 0,
            "beta": None,
            "correlation": None,
            "r_squared": None,
            "hedge_ratio": None,
            "short_notional": None,
            "short_notional_share": None,
            "covered_value": None,
            "coverage": None,
            "partial": False,
            "residual_annualized_volatility": None,
            "hedge_effectiveness": None,
            "evaluated": False,
            "note": reason,
        },
        "evaluated": False,
        "note": reason,
    }


def _hedge_block(
    *,
    volatility: float | None,
    target: float,
    returns: pd.DataFrame,
    weights: Mapping[str, float],
    total_value: float,
    tail: Mapping[str, Any],
    benchmark: Mapping[str, Any] | None,
    minimum_observations: int,
    covered_value: float,
    coverage: float,
) -> dict[str, Any]:
    """Advice, not orders: how much exposure to cut, and what an index hedge leaves.

    Tier 1 scales the exposure so the annualized volatility falls to the target;
    Tier 2 runs a minimum-variance regression against the supplied benchmark and
    reports the beta, the notional to short and the risk that remains. A proxy is
    labelled as a proxy, and a missing benchmark is unevaluated, never zero.
    """
    target = float(target)
    exposure: dict[str, Any] = {
        "current_annualized_volatility": volatility,
        "exposure_needed": None,
        "cash_weight_needed": None,
        "projected_annualized_volatility": None,
        "projected_expected_shortfall": None,
        "evaluated": False,
        "note": "Not evaluated: the portfolio volatility is not available.",
    }
    if volatility is not None and volatility > 0:
        needed = min(1.0, target / volatility)
        shortfall = tail.get("expected_shortfall")
        exposure.update(
            {
                "exposure_needed": needed,
                "cash_weight_needed": 1.0 - needed,
                "projected_annualized_volatility": volatility * needed,
                "projected_expected_shortfall": (
                    float(shortfall) * needed if shortfall is not None else None
                ),
                "evaluated": True,
                "note": (
                    "Exposure is capped at 100%: the advice never levers a paper account."
                    if needed < 1.0
                    else "The portfolio already meets the target; no de-risking is required."
                ),
            }
        )

    benchmark_block: dict[str, Any] = {
        "symbol": None,
        "kind": None,
        "observations": 0,
        "beta": None,
        "correlation": None,
        "r_squared": None,
        "hedge_ratio": None,
        "short_notional": None,
        "short_notional_share": None,
        "residual_annualized_volatility": None,
        "hedge_effectiveness": None,
        "evaluated": False,
        "note": "Not evaluated: no benchmark series was supplied.",
    }
    if benchmark and benchmark.get("series"):
        benchmark_block["symbol"] = str(benchmark.get("symbol") or "benchmark")
        benchmark_block["kind"] = str(benchmark.get("kind") or "series")
        benchmark_returns = _returns_frame(
            {benchmark_block["symbol"]: benchmark["series"]}
        )
        usable = returns.dropna(how="any")
        if not usable.empty and not benchmark_returns.empty:
            portfolio = usable.mul(pd.Series(weights), axis=1).sum(axis=1)
            aligned = pd.concat(
                [portfolio.rename("portfolio"), benchmark_returns.iloc[:, 0].rename("benchmark")],
                axis=1,
                join="inner",
            ).dropna()
            observations = int(len(aligned))
            benchmark_block["observations"] = observations
            if observations < minimum_observations:
                benchmark_block["note"] = (
                    f"Not evaluated: only {observations} overlapping observations, "
                    f"{minimum_observations} required."
                )
            else:
                portfolio_series = aligned["portfolio"]
                benchmark_series = aligned["benchmark"]
                variance = float(benchmark_series.var(ddof=1))
                portfolio_variance = float(portfolio_series.var(ddof=1))
                if not math.isfinite(variance) or variance <= 0:
                    benchmark_block["note"] = (
                        "Not evaluated: the benchmark has no variance in the overlapping window."
                    )
                elif not math.isfinite(portfolio_variance) or portfolio_variance <= 0:
                    benchmark_block["note"] = (
                        "Not evaluated: the portfolio has no variance in the overlapping "
                        "window, so beta and correlation are undefined."
                    )
                else:
                    beta = float(portfolio_series.cov(benchmark_series) / variance)
                    correlation = float(portfolio_series.corr(benchmark_series))
                    if not math.isfinite(beta) or not math.isfinite(correlation):
                        benchmark_block["note"] = (
                            "Not evaluated: beta or correlation is not finite in the "
                            "overlapping window."
                        )
                    else:
                        r_squared = min(1.0, max(0.0, correlation * correlation))
                        residual = portfolio_series - beta * benchmark_series
                        residual_volatility = float(
                            residual.std(ddof=1) * math.sqrt(TRADING_DAYS)
                        )
                        if not math.isfinite(residual_volatility):
                            benchmark_block["note"] = (
                                "Not evaluated: the residual volatility is not finite."
                            )
                        else:
                            partial = coverage < 1.0 - 1e-9
                            note = (
                                "Minimum-variance hedge against the supplied benchmark. A proxy "
                                "is not an investable index; the notional is advisory and no "
                                "futures order exists."
                            )
                            if partial:
                                note += (
                                    f" The notional covers the {coverage:.2%} of holdings with "
                                    "evaluable history; the rest has no beta estimate."
                                )
                            benchmark_block.update(
                                {
                                    "beta": beta,
                                    "correlation": correlation,
                                    "r_squared": r_squared,
                                    "hedge_ratio": beta,
                                    "short_notional": beta * float(covered_value),
                                    "short_notional_share": beta * float(coverage),
                                    "covered_value": float(covered_value),
                                    "coverage": float(coverage),
                                    "partial": partial,
                                    "residual_annualized_volatility": residual_volatility,
                                    "hedge_effectiveness": r_squared,
                                    "evaluated": True,
                                    "note": note,
                                }
                            )
    return {
        "method": "exposure scaling and minimum-variance hedge",
        "target_annualized_volatility": target,
        "exposure": exposure,
        "benchmark": benchmark_block,
        "evaluated": exposure["evaluated"],
        "note": (
            "Advice only: no derivative, future or option order is created. A hedge reduces "
            "expected return and leaves basis and specific risk behind."
        ),
    }


def _empty_shocks(reason: str) -> dict[str, Any]:
    """Every shock reports itself as unevaluated rather than as a zero loss."""
    return {
        "price_shock": {
            "assumption": "every held price moves at once",
            "loss_value": None,
            "loss_share_of_holdings": None,
            "evaluated": False,
            "unevaluated_reason": reason,
        },
        "volatility": {
            "assumption": "portfolio volatility scaled by a factor",
            "baseline_annualized_volatility": None,
            "shocked_annualized_volatility": None,
            "evaluated": False,
            "unevaluated_reason": reason,
        },
        "correlation": {
            "assumption": "every pairwise correlation rises by a fixed amount",
            "baseline_annualized_volatility": None,
            "shocked_annualized_volatility": None,
            "evaluated": False,
            "unevaluated_reason": reason,
        },
        "note": "Shocks are mechanical what-ifs on the current holdings, not forecasts.",
    }


def analyse(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Run the holdings analysis from frozen inputs only.

    ``inputs`` is the output of :func:`frozen_inputs`; the function never reads the
    database or the clock, so the same inputs always produce the same result.
    """
    parameters = HoldingsRiskParameters(**dict(inputs.get("parameters") or {}))
    holdings = list(inputs.get("holdings") or [])
    series = dict(inputs.get("series") or {})
    volumes = dict(inputs.get("volumes") or {})
    benchmark = inputs.get("benchmark")
    price_date = inputs.get("price_date")
    source = str(inputs.get("source") or "unknown")
    digest = input_hash(inputs)

    warnings: list[str] = []
    total_value = float(sum(_finite(item.get("market_value")) or 0.0 for item in holdings))
    result: dict[str, Any] = {
        "method": METHOD,
        "input_hash": digest,
        "price_date": price_date,
        "source": source,
        "as_of": None,
        "assumptions": {
            "library": "daily closes, simple returns",
            "trading_days_per_year": TRADING_DAYS,
            "lookback_days": parameters.lookback_days,
            "minimum_observations": parameters.minimum_observations,
            "scenario_window_days": parameters.scenario_window,
            "scenario_count": parameters.scenario_count,
            "confidence": parameters.confidence,
            "target_annualized_volatility": parameters.target_annualized_volatility,
            "shocks": {
                "price_shock": parameters.price_shock,
                "volatility_multiplier": parameters.volatility_multiplier,
                "correlation_shift": parameters.correlation_shift,
            },
            "data_source": source,
            "frequency": "daily",
            "note": (
                "Missing price history is reported as unevaluated instead of being "
                "filled, interpolated or treated as zero."
            ),
        },
        "holdings": [],
        "concentration": _empty_concentration(),
        "contributions": [],
        "portfolio": _empty_portfolio(),
        "tail": _empty_tail(parameters.confidence, "no valued holdings"),
        "liquidity": _empty_liquidity(
            parameters.liquidation_participation,
            parameters.slow_liquidation_days,
            "no valued holdings",
        ),
        "hedge": _empty_hedge(
            parameters.target_annualized_volatility, "no valued holdings"
        ),
        "scenarios": {
            "method": "worst historical windows for these weights",
            "window_days": parameters.scenario_window,
            "requested": parameters.scenario_count,
            "items": [],
            "complete": False,
            "unevaluated_reason": "no valued holdings",
        },
        "shocks": _empty_shocks("no valued holdings"),
        "unevaluated": {"symbols": [], "reasons": {}, "weight_share": 0.0},
        "warnings": warnings,
        "disclaimer": DISCLAIMER,
    }

    if not holdings or total_value <= 0:
        warnings.append(
            "The account has no valued holdings, so no risk analysis could be evaluated."
        )
        result["unevaluated"]["reason"] = "no valued holdings"
        return result

    frame = _returns_frame(series)
    weights: dict[str, float] = {}
    reasons: dict[str, str] = {}
    for item in holdings:
        symbol = str(item["symbol"]).upper()
        value = _finite(item.get("market_value")) or 0.0
        weight = value / total_value if total_value > 0 else 0.0
        weights[symbol] = weight
        result["holdings"].append(
            {
                "symbol": symbol,
                "quantity": float(item["quantity"]),
                "price": float(item["price"]),
                "market_value": value,
                "weight": weight,
            }
        )
        if symbol not in frame.columns:
            reasons[symbol] = "no price history was supplied for this symbol"
            continue
        count = int(frame[symbol].notna().sum())
        if count < parameters.minimum_observations:
            reasons[symbol] = (
                f"only {count} usable observations, {parameters.minimum_observations} required"
            )

    evaluated = [item["symbol"] for item in result["holdings"] if item["symbol"] not in reasons]
    unevaluated_weight = float(sum(weights.get(symbol, 0.0) for symbol in reasons))
    result["unevaluated"] = {
        "symbols": sorted(reasons),
        "reasons": reasons,
        "weight_share": unevaluated_weight,
    }
    if reasons:
        warnings.append(
            f"{len(reasons)} position(s) covering {unevaluated_weight:.2%} of the account could "
            "not be evaluated and are excluded from the covariance inputs."
        )
    # Liquidity needs volume history, not price history, so it is reported even when
    # the covariance inputs are too short.
    result["liquidity"] = _liquidity_block(
        result["holdings"],
        volumes,
        parameters.liquidation_participation,
        parameters.slow_liquidation_days,
    )
    if not evaluated:
        warnings.append("No position had enough price history for a risk evaluation.")
        result["concentration"] = _concentration(result["holdings"], weights, evaluated)
        result["portfolio"] = _empty_portfolio()
        result["tail"] = _empty_tail(
            parameters.confidence,
            "Not evaluated: no position had enough price history for a tail estimate.",
        )
        result["hedge"] = _empty_hedge(
            parameters.target_annualized_volatility,
            "Not evaluated: no position had enough price history for a hedge estimate.",
        )
        result["shocks"] = _empty_shocks(
            "no position had enough price history to estimate volatility"
        )
        result["scenarios"]["unevaluated_reason"] = (
            "no position had enough price history to replay a scenario"
        )
        return result

    usable_weights = {symbol: weights[symbol] for symbol in evaluated}
    weight_sum = float(sum(usable_weights.values()))
    if weight_sum <= 0:
        warnings.append("Evaluated positions carry no value, so weights cannot be formed.")
        result["tail"] = _empty_tail(
            parameters.confidence,
            "Not evaluated: the evaluated positions carry no weight in the account.",
        )
        result["hedge"] = _empty_hedge(
            parameters.target_annualized_volatility,
            "Not evaluated: the evaluated positions carry no weight in the account.",
        )
        return result
    normalized = {symbol: weight / weight_sum for symbol, weight in usable_weights.items()}

    returns = frame[list(normalized)].dropna(how="all")
    covariance = returns.cov(min_periods=parameters.minimum_observations)
    covariance = covariance.reindex(index=list(normalized), columns=list(normalized))
    vector = np.array([normalized[symbol] for symbol in covariance.columns], dtype=float)
    matrix = covariance.to_numpy(dtype=float)
    annualized = matrix * TRADING_DAYS
    variance = float(vector @ annualized @ vector) if np.isfinite(annualized).all() else float("nan")
    volatility = math.sqrt(variance) if math.isfinite(variance) and variance > 0 else None

    contributions = []
    if volatility is not None:
        marginal = annualized @ vector
        for index, symbol in enumerate(covariance.columns):
            # Euler decomposition: contributions sum to the portfolio volatility.
            contribution = float(vector[index] * marginal[index] / volatility)
            contributions.append(
                {
                    "symbol": symbol,
                    "weight": normalized[symbol],
                    "weight_in_evaluated": normalized[symbol],
                    "annualized_volatility": _safe_sqrt(annualized[index, index]),
                    "contribution_to_volatility": contribution,
                    "share_of_risk": contribution / volatility,
                    "evaluated": True,
                }
            )
    else:
        warnings.append(
            "Portfolio volatility could not be estimated from the supplied history; "
            "position contributions are unevaluated."
        )
        for index, symbol in enumerate(covariance.columns):
            contributions.append(
                {
                    "symbol": symbol,
                    "weight": normalized[symbol],
                    "annualized_volatility": (
                        _safe_sqrt(annualized[index, index])
                        if np.isfinite(annualized).all()
                        else None
                    ),
                    "contribution_to_volatility": None,
                    "share_of_risk": None,
                    "evaluated": False,
                }
            )
    result["contributions"] = contributions
    result["concentration"] = _concentration(result["holdings"], weights, evaluated)
    result["portfolio"] = _portfolio_block(
        volatility=volatility,
        observations=int(returns.dropna(how="any").shape[0]),
        symbols=list(covariance.columns),
        annualized=annualized,
        weights=vector,
    )

    result["scenarios"] = _scenarios(
        returns[list(normalized)], normalized, parameters, warnings, evaluated, reasons
    )
    result["shocks"] = _shocks(
        volatility=volatility,
        annualized=annualized,
        weights=vector,
        symbols=list(covariance.columns),
        total_value=total_value,
        parameters=parameters,
    )
    result["tail"] = _tail_block(
        returns[list(normalized)],
        normalized,
        parameters.confidence,
        parameters.minimum_observations,
    )
    result["hedge"] = _hedge_block(
        volatility=volatility,
        target=parameters.target_annualized_volatility,
        returns=returns[list(normalized)],
        weights=normalized,
        total_value=total_value,
        tail=result["tail"],
        benchmark=benchmark,
        minimum_observations=parameters.minimum_observations,
        covered_value=total_value * weight_sum,
        coverage=weight_sum,
    )
    result["as_of"] = str(returns.index.max().date()) if len(returns.index) else None
    return result


def _safe_sqrt(value: float | None) -> float | None:
    if value is None or not math.isfinite(value) or value < 0:
        return None
    return math.sqrt(float(value))


def _returns_frame(series: Mapping[str, Sequence[Sequence[Any]]]) -> pd.DataFrame:
    columns: dict[str, pd.Series] = {}
    for symbol, values in series.items():
        rows = [(str(date), _finite(close)) for date, close in values]
        rows = [(date, close) for date, close in rows if close is not None and close > 0]
        if not rows:
            continue
        index = pd.to_datetime([date for date, _ in rows], errors="coerce")
        series_values = pd.Series([close for _, close in rows], index=index, dtype=float)
        series_values = series_values[~series_values.index.isna()]
        if series_values.empty:
            continue
        columns[str(symbol).upper()] = series_values[~series_values.index.duplicated(keep="last")]
    if not columns:
        return pd.DataFrame()
    frame = pd.DataFrame(columns).sort_index()
    return frame.pct_change(fill_method=None)


def _concentration(
    holdings: Sequence[Mapping[str, Any]], weights: Mapping[str, float], evaluated: Sequence[str]
) -> dict[str, Any]:
    ranked = sorted(
        (
            {"symbol": item["symbol"], "weight": weights.get(item["symbol"], 0.0)}
            for item in holdings
        ),
        key=lambda item: item["weight"],
        reverse=True,
    )
    positive = [item["weight"] for item in ranked if item["weight"] > 0]
    hhi = float(sum(weight * weight for weight in positive)) if positive else None
    return {
        "positions": len(ranked),
        "evaluated_positions": len(evaluated),
        "top1_weight": positive[0] if positive else None,
        "top3_weight": float(sum(positive[:3])) if positive else None,
        "hhi": hhi,
        "effective_positions": (1.0 / hhi) if hhi else None,
        "largest": ranked[0]["symbol"] if ranked else None,
        "evaluated": bool(evaluated),
    }


def _portfolio_block(
    *,
    volatility: float | None,
    observations: int,
    symbols: Sequence[str],
    annualized: Any | None = None,
    weights: Any | None = None,
) -> dict[str, Any]:
    weighted_volatility = None
    diversification = None
    average_correlation = None
    if annualized is not None and weights is not None and np.isfinite(annualized).all():
        deviations = np.sqrt(np.diag(annualized))
        weighted_volatility = float(np.dot(weights, deviations))
        if volatility is not None and volatility > 0:
            diversification = weighted_volatility / volatility
        if len(deviations) >= 2 and np.all(deviations > 0):
            correlation = annualized / np.outer(deviations, deviations)
            off_diagonal = ~np.eye(len(deviations), dtype=bool)
            average_correlation = float(np.clip(correlation[off_diagonal].mean(), -1.0, 1.0))
    return {
        "annualized_volatility": volatility,
        "weighted_average_volatility": weighted_volatility,
        "diversification_ratio": diversification,
        "average_pairwise_correlation": average_correlation,
        "observations": observations,
        "symbols": list(symbols),
        "evaluated": volatility is not None,
        "note": (
            "Annualized with 252 trading days from daily simple returns of the evaluated "
            "positions only. The diversification ratio is the weighted average of the "
            "positions' volatilities divided by the portfolio volatility; 1.0 means no "
            "diversification benefit."
        ),
    }


def _tail_block(
    returns: pd.DataFrame,
    weights: Mapping[str, float],
    confidence: float,
    minimum_observations: int,
) -> dict[str, Any]:
    """Historical Value-at-Risk and expected shortfall of these exact weights.

    A loss is reported as a positive share of the portfolio. The numbers are a
    description of the supplied history, never a forecast.
    """
    empty = _empty_tail(
        confidence,
        f"Not evaluated: historical tail risk needs at least {minimum_observations} "
        "complete observations for every evaluated position.",
    )
    if returns.empty:
        return empty
    aligned = returns.dropna(how="any")
    if len(aligned) < minimum_observations:
        return empty
    vector = np.array([weights[symbol] for symbol in aligned.columns], dtype=float)
    daily = pd.Series(aligned.to_numpy(dtype=float) @ vector)
    quantile = float(daily.quantile(1.0 - confidence))
    tail = daily[daily <= quantile]
    if tail.empty:
        return empty
    value_at_risk = max(0.0, -quantile)
    expected_shortfall = max(0.0, -float(tail.mean()))
    return {
        "method": "historical simulation",
        "confidence": confidence,
        "value_at_risk": value_at_risk,
        "expected_shortfall": expected_shortfall,
        "observations": int(len(daily)),
        "evaluated": True,
        "note": (
            "Losses are positive shares of the evaluated portfolio. Historical simulation "
            "replays the supplied daily returns; it is not a forecast."
        ),
    }


def _scenarios(
    returns: pd.DataFrame,
    weights: Mapping[str, float],
    parameters: HoldingsRiskParameters,
    warnings: list[str],
    evaluated: Sequence[str],
    reasons: Mapping[str, str],
) -> dict[str, Any]:
    window = parameters.scenario_window
    block: dict[str, Any] = {
        "method": "worst historical windows for these weights",
        "window_days": window,
        "requested": parameters.scenario_count,
        "items": [],
        "complete": not reasons,
    }
    if returns.empty:
        warnings.append("No return history is available for a historical scenario.")
        block["unevaluated_reason"] = "no return history"
        return block

    # A window is a run of consecutive *trading sessions*, not of whatever rows
    # survive a dropna. Dropping a missing row would silently make two
    # non-adjacent sessions neighbours and inflate the reported loss.
    sessions = returns.index[returns.notna().any(axis=1)]
    frame = returns.loc[sessions]
    if len(frame) < window:
        warnings.append(
            f"Historical scenarios need {window} consecutive trading sessions; "
            f"only {len(frame)} are available."
        )
        block["unevaluated_reason"] = f"fewer than {window} trading sessions"
        return block

    complete = frame.notna().all(axis=1).to_numpy(dtype=bool)
    weight_vector = np.array([weights[symbol] for symbol in frame.columns], dtype=float)
    daily = pd.Series(
        frame.fillna(0.0).to_numpy(dtype=float) @ weight_vector,
        index=frame.index,
        dtype=float,
    )
    candidates: list[tuple[float, int]] = []
    for start in range(0, len(frame) - window + 1):
        if not bool(complete[start : start + window].all()):
            continue
        values = 1.0 + daily.iloc[start : start + window].to_numpy(dtype=float)
        growth = float(np.prod(values) - 1.0)
        if not math.isfinite(growth):
            continue
        candidates.append((growth, start))
    candidates.sort()
    used: list[tuple[int, int]] = []
    for value, start in candidates:
        end = start + window - 1
        if any(not (end < used_start or start > used_end) for used_start, used_end in used):
            continue
        used.append((start, end))
        block["items"].append(
            {
                "label": f"worst window {len(block['items']) + 1}",
                "start": str(frame.index[start].date()),
                "end": str(frame.index[end].date()),
                "portfolio_return": value,
                "evaluated": True,
                "symbols": list(frame.columns),
            }
        )
        if len(block["items"]) >= parameters.scenario_count:
            break
    if not block["items"]:
        warnings.append("No historical scenario window could be evaluated.")
        block["unevaluated_reason"] = (
            f"no complete window of {window} consecutive trading sessions"
        )
    if reasons:
        block["partial"] = (
            "Computed from "
            + ", ".join(sorted(evaluated))
            + " only; positions without history are excluded: "
            + ", ".join(sorted(reasons))
            + "."
        )
    return block


def _shocks(
    *,
    volatility: float | None,
    annualized: np.ndarray,
    weights: np.ndarray,
    symbols: Sequence[str],
    total_value: float,
    parameters: HoldingsRiskParameters,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "price_shock": {
            "assumption": f"every held price moves {parameters.price_shock:.0%} at once",
            "loss_value": total_value * parameters.price_shock,
            "loss_share_of_holdings": parameters.price_shock,
            "evaluated": True,
        },
        "volatility": {
            "assumption": (
                f"portfolio volatility is {parameters.volatility_multiplier:g}x the observed level"
            ),
            "baseline_annualized_volatility": volatility,
            "shocked_annualized_volatility": (
                volatility * parameters.volatility_multiplier if volatility else None
            ),
            "evaluated": volatility is not None,
        },
        "correlation": {
            "assumption": (
                f"every pairwise correlation rises by {parameters.correlation_shift:g}, "
                "clipped to [-1, 1]; individual volatilities unchanged"
            ),
            "baseline_annualized_volatility": volatility,
            "shocked_annualized_volatility": None,
            "evaluated": False,
        },
        "note": (
            "Shocks are mechanical what-ifs on the current holdings, not forecasts and "
            "not a guarantee of any outcome."
        ),
    }
    if volatility is None or not np.isfinite(annualized).all() or len(symbols) < 2:
        result["correlation"]["unevaluated_reason"] = (
            "correlations need at least two evaluated positions with usable covariance"
        )
        return result
    std = np.sqrt(np.diag(annualized))
    if np.any(std <= 0):
        result["correlation"]["unevaluated_reason"] = "a position has zero estimated volatility"
        return result
    correlation = annualized / np.outer(std, std)
    np.fill_diagonal(correlation, 1.0)
    shocked = np.clip(correlation + parameters.correlation_shift, -1.0, 1.0)
    np.fill_diagonal(shocked, 1.0)
    shocked_annualized = shocked * np.outer(std, std)
    variance = float(weights @ shocked_annualized @ weights)
    if variance <= 0 or not math.isfinite(variance):
        result["correlation"]["unevaluated_reason"] = "the shocked covariance is not positive"
        return result
    result["correlation"]["shocked_annualized_volatility"] = math.sqrt(variance)
    result["correlation"]["evaluated"] = True
    return result


__all__ = [
    "DISCLAIMER",
    "HoldingsRiskParameters",
    "METHOD",
    "analyse",
    "frozen_inputs",
    "input_hash",
]

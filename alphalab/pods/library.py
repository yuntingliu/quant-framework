"""The ten founding pods, each an ordinary AlphaLab Strategy SDK v1 project.

Every pod picks its 30 best stocks once a week and holds them in equal amounts. Only the
idea behind the ranking differs, so results compare ideas and not portfolio construction.
"""

from __future__ import annotations

from dataclasses import dataclass

HOLDINGS = 30
INVESTED = 0.98


@dataclass(frozen=True)
class PodSpec:
    id: str
    name: str
    idea: str
    body: str
    bars: tuple[str, ...] = ("open", "close", "volume", "amount")
    fundamentals: tuple[str, ...] = ()

    @property
    def source(self) -> str:
        return pod_source(self)


_TEMPLATE = '''"""Pod: {name}. {idea}"""

from alphalab.sdk.v1 import (
    ExecutionPolicy,
    PortfolioDecision,
    SignalResult,
    UniverseResult,
    Weekly,
    execution,
    factor,
    portfolio,
    signal,
    universe,
)

SDK_VERSION = 1
DATA_REQUIREMENTS = {requirements}


@universe(id="pod_universe")
def pod_universe(context):
    return UniverseResult(symbols=context.universe)


@factor(id="pod_score")
def pod_score(context):
{body}


@signal(id="pod_signal", schedule=Weekly.last_trading_day(at="close"))
def pod_signal(context, state, *, holdings: int = {holdings}):
    scores = context.combine_factors(weights={{"pod_score": 1.0}}, normalization="raw").dropna()
    scores = scores.sort_index()
    selected = list(scores.nlargest(holdings).index)
    return SignalResult(selected=selected, scores=scores, state=state)


@portfolio(id="pod_portfolio")
def pod_portfolio(context, signal, state, *, max_weight: float = {weight!r}):
    return PortfolioDecision(
        target_weights={{symbol: max_weight for symbol in signal.selected}}, state=state
    )


@execution(id="pod_execution")
def pod_execution(context, decision, *, commission_rate: float = {rate!r}):
    return ExecutionPolicy(
        activation="next_session_open", commission_rate=commission_rate, slippage_rate=0.0
    )
'''


def pod_source(spec: PodSpec, *, rate: float = 0.00125) -> str:
    requirements: dict[str, list[str]] = {"bars": list(spec.bars)}
    if spec.fundamentals:
        requirements["fundamentals"] = list(spec.fundamentals)
    body = "\n".join(f"    {line}" if line else "" for line in spec.body.strip("\n").splitlines())
    return _TEMPLATE.format(
        name=spec.name, idea=spec.idea, requirements=requirements, body=body,
        holdings=HOLDINGS, weight=INVESTED / HOLDINGS, rate=rate,
    )


def _reported(field: str) -> dict:
    return {"body": f'return context.fundamental("{field}")', "fundamentals": (field,)}


FOUNDING_PODS: tuple[PodSpec, ...] = (
    PodSpec("momentum", "Momentum", "Winners of the past six months keep winning.", """
close = context.history("close", window=121)
if len(close) < 121:
    return close.mean() * float("nan")
return close.iloc[-21] / close.iloc[0] - 1.0
"""),
    PodSpec("reversal", "Reversal", "Last week's losers bounce back.", """
close = context.history("close", window=6)
return -(close.iloc[-1] / close.iloc[0] - 1.0)
"""),
    PodSpec("low_vol", "Low volatility", "Calm stocks beat exciting ones.", """
close = context.history("close", window=61)
return -close.pct_change(fill_method=None).std()
"""),
    PodSpec("quiet", "Quiet stocks", "Little-traded stocks pay for the trouble.", """
return -context.history("amount", window=20).mean()
"""),
    PodSpec("trend", "Trend", "Prices above their 60-day average keep rising.", """
close = context.history("close", window=60)
return close.iloc[-1] / close.mean() - 1.0
"""),
    PodSpec("value", "Value", "Cheap relative to what the company owns.", **_reported("bp")),
    PodSpec("earnings_yield", "Earnings yield", "Cheap relative to what the company earns.",
            **_reported("ep")),
    PodSpec("quality", "Quality", "High profit on shareholders' money.", **_reported("roe")),
    PodSpec("growth", "Growth", "Profits growing fastest.", **_reported("profit_growth")),
    PodSpec("margin", "Fat margins", "Keeps the most from each sale.", **_reported("gross_margin")),
)


def pod(pod_id: str) -> PodSpec:
    for spec in FOUNDING_PODS:
        if spec.id == pod_id:
            return spec
    raise KeyError(f"Unknown pod: {pod_id}")


__all__ = ["FOUNDING_PODS", "HOLDINGS", "INVESTED", "PodSpec", "pod", "pod_source"]

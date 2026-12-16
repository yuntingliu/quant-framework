"""Isolate default stores before test collection imports application modules."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

# An autouse fixture would run too late: repository defaults are bound at import.
# Spawned strategy workers inherit these paths, as do unpatched API services.
_state = tempfile.TemporaryDirectory(prefix="alphalab-tests-", ignore_cleanup_errors=True)
_previous = {}
for _variable, _directory in (
    ("ALPHALAB_APP_DATA_DIR", "app"),
    ("ALPHALAB_CACHE_DIR", "cache"),
    ("ALPHALAB_RUNTIME_DIR", "runtime"),
):
    _previous[_variable] = os.environ.get(_variable)
    os.environ[_variable] = str(Path(_state.name) / _directory)


def pytest_unconfigure(config):
    for variable, value in _previous.items():
        if value is None:
            os.environ.pop(variable, None)
        else:
            os.environ[variable] = value
    _state.cleanup()


@pytest.fixture
def three_asset_constraint_case():
    """Shared portfolio-constraint fixture; numbers match contract section 14.5."""

    # Import inside the fixture: alphalab binds default store paths at import time.
    import datetime as dt

    import numpy as np

    from alphalab.sdk.v1 import (
        BenchmarkDeviationConstraint,
        GroupWeightConstraint,
        PortfolioConstraintData,
        PortfolioConstraintSet,
        RiskBudgetConstraint,
        RiskModelSpec,
    )
    from alphalab.sdk.v1.constraints import BenchmarkSnapshot, ClassificationSnapshot

    as_of = dt.date(2026, 6, 30)
    symbols = ("AAA", "BBB", "CCC")
    volatility = np.array([0.30, 0.25, 0.15])
    correlation = np.array([[1.0, 0.6, 0.2], [0.6, 1.0, 0.3], [0.2, 0.3, 1.0]])
    constraint_set = PortfolioConstraintSet(
        constraints=(
            GroupWeightConstraint(
                id="tech_cap", classification="test_scheme:1", groups=("TECH",), upper=0.60
            ),
            BenchmarkDeviationConstraint(
                id="industry_active",
                benchmark="IDX",
                classification="test_scheme:1",
                max_abs_deviation=0.05,
                max_staleness_days=31,
            ),
            RiskBudgetConstraint(
                id="tech_risk",
                classification="test_scheme:1",
                groups=("TECH",),
                upper=0.40,
                risk_model=RiskModelSpec(lookback=60, minimum_observations=40),
            ),
        )
    )
    data = PortfolioConstraintData(
        as_of=as_of,
        classifications={
            "test_scheme:1": ClassificationSnapshot(
                classification="test_scheme:1",
                effective_date=as_of,
                groups={"AAA": "TECH", "BBB": "TECH", "CCC": "FIN"},
                source_version="fixture-1",
            )
        },
        benchmarks={
            "IDX": BenchmarkSnapshot(
                benchmark="IDX",
                effective_date=as_of,
                weights={"AAA": 0.20, "BBB": 0.30, "CCC": 0.50},
                source_version="fixture-1",
            )
        },
    )
    annual_covariance = np.outer(volatility, volatility) * correlation

    # The same example as raw runtime frames, for tests of the full data path:
    # frames -> constraint_data_from_frames / risk_model_covariance -> checks.
    # Industry groups are numeric codes as stored in rq.daily_factors.
    import pandas as pd

    group_codes = {"TECH": "62", "FIN": "40"}
    classification = "citics_2019:1"
    coded_constraint_set = PortfolioConstraintSet(
        constraints=(
            GroupWeightConstraint(
                id="tech_cap",
                classification=classification,
                groups=(group_codes["TECH"],),
                upper=0.60,
            ),
            BenchmarkDeviationConstraint(
                id="industry_active",
                benchmark="IDX",
                classification=classification,
                max_abs_deviation=0.05,
                max_staleness_days=31,
            ),
            RiskBudgetConstraint(
                id="tech_risk",
                classification=classification,
                groups=(group_codes["TECH"],),
                upper=0.40,
                risk_model=RiskModelSpec(lookback=60, minimum_observations=40),
            ),
        )
    )
    frames = {
        "daily_factors": pd.DataFrame(
            {
                "date": pd.Timestamp(as_of),
                "symbol": list(symbols),
                "field": classification,
                "value": [62.0, 62.0, 40.0],
            }
        ),
        "index_components": pd.DataFrame(
            {
                "date": pd.Timestamp(as_of),
                "index_symbol": "IDX",
                "symbol": list(symbols),
                "weight": [0.20, 0.30, 0.50],
            }
        ),
    }
    # 60 daily returns whose sample covariance, annualized by 252, equals
    # annual_covariance exactly: whiten random draws to identity sample
    # covariance, then colour them with the Cholesky factor of the target.
    draws = np.random.default_rng(19).standard_normal((60, 3))
    draws -= draws.mean(axis=0)
    white = draws @ np.linalg.inv(np.linalg.cholesky(np.cov(draws, rowvar=False))).T
    daily = white @ np.linalg.cholesky(annual_covariance / 252.0).T
    returns = pd.DataFrame(
        daily,
        index=pd.bdate_range(end=pd.Timestamp(as_of), periods=60),
        columns=list(symbols),
    )
    return {
        "as_of": as_of,
        "symbols": symbols,
        "constraint_set": constraint_set,
        "data": data,
        "group_codes": group_codes,
        "coded_constraint_set": coded_constraint_set,
        "frames": frames,
        "returns": returns,
        # Target weights leave 5% cash; current holdings are the pre-trade book.
        "weights": {"AAA": 0.40, "BBB": 0.30, "CCC": 0.25},
        "current_weights": {"AAA": 0.25, "BBB": 0.25, "CCC": 0.45},
        "annual_covariance": annual_covariance,
        "expected": {
            "group_weight": {"TECH": 0.70, "FIN": 0.25},
            "benchmark_deviation": {"TECH": 0.20, "FIN": -0.25},
            "risk_contribution": {"AAA": 0.5795, "BBB": 0.3323, "CCC": 0.0882},
            "tech_risk_contribution": 0.9118,
            "portfolio_volatility": 0.1890,
        },
    }


# ---------------------------------------------------------------------------
# Portfolio-constraint backtest kit (issue #19): a fake data engine with dated
# industry codes and month-end index weights, plus a constrained strategy.
# Only numpy/pandas at module level: alphalab binds store paths at import time.
# ---------------------------------------------------------------------------
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

SYMBOLS = ("AAA", "BBB", "CCC", "DDD")
CODES = {"AAA": 62.0, "BBB": 62.0, "CCC": 40.0, "DDD": 40.0}
INDEX_WEIGHTS = {"AAA": 0.20, "BBB": 0.30, "CCC": 0.25, "DDD": 0.25}


class ConstraintDataEngine:
    """Bars plus dated classification codes and month-end index weights."""

    def __init__(self) -> None:
        self.dates = pd.bdate_range("2024-01-01", "2024-08-30")
        generator = np.random.default_rng(19)
        market = generator.normal(0.0, 0.01, len(self.dates))
        rows = []
        for position, symbol in enumerate(SYMBOLS):
            moves = market * (1.0 + 0.3 * position) + generator.normal(0.0, 0.01, len(self.dates))
            prices = 20.0 * np.cumprod(1.0 + moves)
            rows.extend(
                {
                    "date": date,
                    "symbol": symbol,
                    **{field: float(price) for field in ("open", "high", "low", "close")},
                    **{
                        f"raw_{field}": float(price)
                        for field in ("open", "high", "low", "close")
                    },
                    "volume": 10_000_000.0,
                    "amount": 1e9,
                    "is_suspended": False,
                    "is_st": False,
                }
                for date, price in zip(self.dates, prices)
            )
        self.bars = pd.DataFrame(rows)
        month_ends = sorted(pd.Series(self.dates).groupby(self.dates.to_period("M")).max())
        self.snapshot_dates = [self.dates[0], *month_ends]

    def get_instruments(self, as_of_date):
        return pd.DataFrame(
            {
                "snapshot_date": [self.dates[0]] * len(SYMBOLS),
                "symbol": list(SYMBOLS),
                "asset_type": ["CS"] * len(SYMBOLS),
            }
        )

    def get_bars(self, symbols, start_date, end_date, **kwargs):
        return self.bars.copy()

    def get_daily_factors(self, symbols, fields, start_date, end_date, **kwargs):
        rows = [
            {"date": date, "symbol": symbol, "field": field, "value": CODES[symbol]}
            for date in self.snapshot_dates
            for symbol in SYMBOLS
            for field in fields
            if field == "citics_2019:1"
        ]
        return pd.DataFrame(rows, columns=["date", "symbol", "field", "value"])

    def get_factors(self, *args, **kwargs):
        from alphalab.dataio import MissingDataError

        raise MissingDataError("no factor returns in the constraint test engine")

    def get_index_components(self, index_symbols, start_date, end_date, **kwargs):
        rows = [
            {"date": date, "index_symbol": "IDX", "symbol": symbol, "weight": weight}
            for date in self.snapshot_dates[1:]
            for symbol, weight in INDEX_WEIGHTS.items()
            if "IDX" in index_symbols
        ]
        return pd.DataFrame(rows, columns=["date", "index_symbol", "symbol", "weight"])


_STRATEGY = '''"""Minimum variance under a technology cap, optimized and re-checked by the core."""

import pandas as pd

from alphalab.sdk.v1 import (
    ExecutionPolicy,
    GroupWeightConstraint,
    Monthly,
    PortfolioConstraintSet,
    PortfolioDecision,
    SignalResult,
    UniverseResult,
    execution,
    optimize_portfolio,
    portfolio,
    signal,
    universe,
)

SDK_VERSION = 1

DATA_REQUIREMENTS = {
    "bars": ["open", "high", "low", "close", "volume", "amount"],
    "daily_factors": ["citics_2019:1"],
    "index_components": ["IDX"],
}

COMPUTERS = "62"  # citics_2019 level-1 code

RULES = PortfolioConstraintSet(
    constraints=(
        GroupWeightConstraint(
            id="tech_cap", classification="citics_2019:1", groups=(COMPUTERS,), upper=0.30
        ),
    )
)


@universe(id="all_stocks")
def all_stocks(context):
    return UniverseResult(symbols=list(context.universe))


@signal(id="everything", schedule=Monthly.last_trading_day(at="close"))
def everything(context, state):
    scores = pd.Series(
        {symbol: float(rank) for rank, symbol in enumerate(context.universe)}, dtype=float
    )
    return SignalResult(selected=list(scores.index), scores=scores, state=state)


@portfolio(id="capped_min_variance")
def capped_min_variance(context, signal, state):
    data = context.constraint_data()
    history = context.history("close", window=61, symbols=signal.selected)
    returns = history.pct_change(fill_method=None).iloc[1:]
    result = optimize_portfolio(
        returns,
        method=METHOD,
        max_weight=0.60,
        minimum_observations=40,
        constraints=RULES,
        constraint_data=data,
    )
    return PortfolioDecision(
        target_weights=result.weights,
        state=state,
        constraints=RULES,
        constraint_data_version=data.data_version,
        diagnostics=dict(result.diagnostics),
    )


@execution(id="next_open")
def next_open(context, decision):
    return ExecutionPolicy(activation="next_session_open", max_participation_rate=1.0)
'''


def _strategy(method: str = "minimum_variance") -> str:
    return _STRATEGY.replace("method=METHOD", f'method="{method}"')


def _equal_weight_strategy() -> str:
    """No strategy-layer rules: four equal weights, TECH at 50%."""

    return (
        _STRATEGY.replace(
            "    data = context.constraint_data()\n",
            "",
        )
        .replace(
            '''    history = context.history("close", window=61, symbols=signal.selected)
    returns = history.pct_change(fill_method=None).iloc[1:]
    result = optimize_portfolio(
        returns,
        method=METHOD,
        max_weight=0.60,
        minimum_observations=40,
        constraints=RULES,
        constraint_data=data,
    )
    return PortfolioDecision(
        target_weights=result.weights,
        state=state,
        constraints=RULES,
        constraint_data_version=data.data_version,
        diagnostics=dict(result.diagnostics),
    )''',
            '''    weight = 1.0 / len(signal.selected)
    return PortfolioDecision(
        target_weights={symbol: weight for symbol in signal.selected}, state=state
    )''',
        )
    )


def _project_rule(upper: float) -> dict:
    return {
        "schema_version": 1,
        "tolerance": 1e-6,
        "constraints": [
            {
                "kind": "group_weight",
                "id": "house_tech_cap",
                "classification": "citics_2019:1",
                "groups": ["62"],
                "upper": upper,
            }
        ],
    }


def _rebuilt_constraint_data(as_of):
    """Rebuild a run's constraint data from a fresh copy of the engine's tables."""

    from alphalab.sdk.v1.constraints import constraint_data_from_frames

    engine = ConstraintDataEngine()
    return constraint_data_from_frames(
        as_of,
        daily_factors=engine.get_daily_factors(SYMBOLS, ["citics_2019:1"], None, None),
        index_components=engine.get_index_components(["IDX"], None, None),
    )


@pytest.fixture
def constraint_backtest_kit():
    """Engine class, strategy sources, and project-rule builder for constraint runs."""

    from types import SimpleNamespace

    return SimpleNamespace(
        engine=ConstraintDataEngine,
        strategy=_strategy,
        equal_weight_strategy=_equal_weight_strategy,
        project_rule=_project_rule,
        rebuilt_constraint_data=_rebuilt_constraint_data,
        symbols=SYMBOLS,
    )

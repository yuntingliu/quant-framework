"""Unconstrained optimizer calls must reproduce the pre-#19 upstream results.

``tests/fixtures/optimizer_upstream_baseline.json`` was produced by running
``optimize_portfolio`` from upstream ``main`` on the cases built by
``parity_cases()`` below (see ``tests/fixtures/README.md``). Constraint
support may add diagnostics keys, but every weight and every diagnostic the
upstream version reported must stay the same.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

BASELINE = Path(__file__).resolve().parents[1] / "fixtures" / "optimizer_upstream_baseline.json"
SYMBOLS = ("S0", "S1", "S2", "S3", "S4", "S5")
METHODS = ("equal_weight", "minimum_variance", "risk_parity", "hrp", "max_sharpe")
# Upstream itself moves SLSQP weights by up to ~4e-8 between scipy 1.15 and
# 1.18; within one environment the current code matches upstream to 1e-12.
# Any logic change shifts weights by far more than this tolerance.
TOLERANCE = 1e-6


def parity_returns(*, missing: bool = False) -> pd.DataFrame:
    """Deterministic, well-conditioned daily returns without a random generator."""

    t = np.arange(120, dtype=float)[:, None] + 1.0
    i = np.arange(len(SYMBOLS), dtype=float)[None, :]
    values = (
        0.006 * np.sin(0.155 * t)
        + 0.004 * np.sin(0.37 * t * (i + 1.0) + i)
        + 0.003 * np.cos(0.11 * t + 0.5 * i)
        + 0.0004 * (i - 2.5)
    )
    frame = pd.DataFrame(
        values,
        index=pd.bdate_range(end="2024-06-28", periods=len(t)),
        columns=list(SYMBOLS),
    )
    if missing:
        frame.iloc[[5, 40, 77], 2] = np.nan
        frame.iloc[[12, 90], 4] = np.nan
    return frame


def parity_cases() -> list[tuple[str, dict]]:
    """Return ``(case_id, optimize_portfolio kwargs without returns)`` pairs."""

    expected = dict(zip(SYMBOLS, (0.08, 0.05, 0.11, 0.02, 0.07, 0.04), strict=True))
    variants = {
        "default": {},
        "capped": {"max_weight": 0.2},
        "turnover": {
            "max_weight": 0.4,
            "max_turnover": 0.2,
            "current_weights": {"S0": 0.4, "S1": 0.3, "S5": 0.2},
        },
        "partial_gross": {"target_gross": 0.8, "max_weight": 0.25},
        "missing_rows": {"max_weight": 0.35},
    }
    cases = []
    for variant, kwargs in variants.items():
        for method in METHODS:
            call = {"method": method, **kwargs}
            if method == "max_sharpe":
                call["expected_returns"] = expected
            cases.append((f"{method}/{variant}", call))
    return cases


def _returns_for(case_id: str) -> pd.DataFrame:
    return parity_returns(missing=case_id.endswith("/missing_rows"))


def _jsonable(value):
    if isinstance(value, dict) or hasattr(value, "items"):
        return {str(key): _jsonable(item) for key, item in dict(value).items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (np.floating, float)):
        return float(value)
    if isinstance(value, (np.integer, int)) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, np.bool_):
        return bool(value)
    return value


def run_case(case_id: str, kwargs: dict) -> dict:
    """Run one case with whichever ``optimize_portfolio`` is importable."""

    from alphalab.sdk.v1.research import PortfolioOptimizationError, optimize_portfolio

    try:
        result = optimize_portfolio(_returns_for(case_id), **kwargs)
    except PortfolioOptimizationError as exc:
        return {"error": str(exc)}
    return {
        "weights": _jsonable(result.weights),
        "diagnostics": _jsonable(result.diagnostics),
    }


def _assert_same(expected, actual, path: str) -> None:
    if isinstance(expected, dict):
        assert isinstance(actual, dict), path
        for key, item in expected.items():
            assert key in actual, f"{path}.{key} is missing"
            _assert_same(item, actual[key], f"{path}.{key}")
    elif isinstance(expected, list):
        assert isinstance(actual, list) and len(actual) == len(expected), path
        for index, (left, right) in enumerate(zip(expected, actual, strict=True)):
            _assert_same(left, right, f"{path}[{index}]")
    elif isinstance(expected, float) and not isinstance(expected, bool):
        if math.isnan(expected):
            assert isinstance(actual, float) and math.isnan(actual), path
        else:
            assert actual == pytest.approx(expected, abs=TOLERANCE, rel=TOLERANCE), path
    else:
        assert actual == expected, path


def _baseline() -> dict:
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def test_baseline_covers_every_case() -> None:
    baseline = _baseline()
    assert sorted(baseline["cases"]) == sorted(case_id for case_id, _ in parity_cases())
    assert not any("error" in case for case in baseline["cases"].values())


@pytest.mark.parametrize(("case_id", "kwargs"), parity_cases(), ids=[c for c, _ in parity_cases()])
def test_unconstrained_optimizer_matches_upstream(case_id: str, kwargs: dict) -> None:
    expected = _baseline()["cases"][case_id]
    actual = run_case(case_id, kwargs)

    assert set(actual["weights"]) == set(expected["weights"])
    _assert_same(expected["weights"], actual["weights"], "weights")
    _assert_same(expected["diagnostics"], actual["diagnostics"], "diagnostics")


if __name__ == "__main__":
    # Regenerate with the *upstream* package first on sys.path, e.g.
    #   git worktree add --detach /tmp/upstream upstream/main
    #   python -c "import sys, runpy; sys.path.insert(0, '/tmp/upstream'); \
    #     sys.argv = ['x', 'tests/fixtures/optimizer_upstream_baseline.json', 'upstream/main <sha>']; \
    #     runpy.run_path('tests/strategy/test_optimizer_upstream_parity.py', run_name='__main__')"
    import sys

    import alphalab

    out_path, label = sys.argv[1:3]
    print("alphalab from", alphalab.__file__, file=sys.stderr)
    cases = {case_id: run_case(case_id, kwargs) for case_id, kwargs in parity_cases()}
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump({"source": label, "cases": cases}, handle, indent=1, sort_keys=True)
        handle.write("\n")

from copy import deepcopy

import pytest

from apps.api.services.version_comparison import compare_versions


@pytest.fixture
def runs():
    first = {
        "id": "A", "strategy_revision": 1, "valid_returns": True,
        "project_id": "p", "project_strategy_id": "main", "profile": "runtime",
        "dates": ["2025-01-02", "2025-01-03"], "start_date": "2025-01-02", "end_date": "2025-01-03",
        "equity_curve": [0.9, 1.1],
        "metrics": {"annual_return": 0.2, "annual_vol": 0.1, "sharpe": 2},
        "comparison_conditions": {
            "settings": {"capital": 100}, "execution": [{"fee": 0.001}],
            "validation_source_sha256": "val", "data_snapshot": "sample",
        },
    }
    second = deepcopy(first)
    second.update(id="B", strategy_revision=2, equity_curve=[1.2, 1.14])
    return first, second


def test_version_delta_and_initial_loss(runs):
    pair = compare_versions(*runs)
    assert pair["issues"] == []
    assert pair["runs"][0]["drawdown"] == pytest.approx([-0.1, 0])
    assert pair["delta"]["max_drawdown"] == pytest.approx(0.05)
    assert pair["delta"]["total_return"] == pytest.approx(0.04)
    assert pair["delta"]["calmar"] == pytest.approx(2)
    assert compare_versions(*reversed(runs))["delta"]["total_return"] == pytest.approx(-0.04)


@pytest.mark.parametrize("key", ["execution", "data_snapshot", "validation_source_sha256", "settings"])
def test_no_delta_for_unverified_controls(runs, key):
    runs[1]["comparison_conditions"][key] = None
    result = compare_versions(*runs)
    assert result["issues"] == [key]
    assert not result["delta"] and len(result["runs"]) == 2


def test_flat_run(runs):
    runs[0]["equity_curve"] = [1, 1]
    runs[0]["metrics"] = {"annual_return": 0, "annual_vol": 0, "sharpe": 0}
    result = compare_versions(*runs)
    assert result["delta"]["sharpe"] is None
    assert result["delta"]["calmar"] is None


def test_misaligned_calendar(runs):
    runs[1]["dates"][1] = "2025-01-04"
    assert compare_versions(*runs)["issues"] == ["dates"]


@pytest.mark.parametrize("curve", [[], [None, 1], [1, float("nan")], [-1, 2]])
def test_invalid_path(runs, curve):
    runs[1]["equity_curve"] = curve
    assert compare_versions(*runs)["issues"] == ["returns"]

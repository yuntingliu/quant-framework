"""Offline checks for the course experiment. No new backtests or data downloads."""

import numpy as np
import pytest

from scripts.issue17_grid import designs, render, verify_bars
from scripts.issue17_results import interval, performance


def test_design_is_complete():
    specs = list(designs())
    assert len(set(specs)) == len(specs) == 154
    for freq in ("monthly", "weekly"):
        for rule in ("momentum", "reversal", "lowvol", "equal"):
            cells = {
                (fee, slip)
                for f, r, w, fee, slip, s in specs
                if (f, r, w, s) == (freq, rule, 20, "holdout")
            }
            assert cells == {(a, b) for a in (0, 2.5, 5, 10) for b in (0, 2, 5, 10)}
        for stage in ("training", "holdout"):
            assert {
                w
                for f, r, w, c, slip, s in specs
                if (f, r, c, slip, s) == (freq, "momentum", 2.5, 2, stage)
            } == {10, 20, 40, 60, 120}


def test_rendered_execution():
    src = render("weekly", "momentum", 120, 10, 5)
    assert 'Weekly.last_trading_day(at="close")' in src
    assert "window=121)" in src and "< 121:" in src
    assert "commission_rate: float = 0.001," in src
    assert "slippage_rate: float = 0.0005," in src
    assert 'activation="next_session_open"' in src
    for spec in designs():
        compile(render(*spec[:-1]), "<strategy>", "exec")


def test_first_day_loss_and_compounding():
    m = performance([-0.10, 0.20, -0.05])
    assert m["total"] == pytest.approx(0.9 * 1.2 * 0.95 - 1)
    assert m["drawdown"] == pytest.approx(-0.1)
    assert performance([0.0, 0.0])["sharpe"] is None


@pytest.mark.parametrize("values", [[], [0, np.nan], [0, np.inf], [-1.0]])
def test_invalid_samples(values):
    with pytest.raises(ValueError):
        performance(values)


def test_paired_blocks_are_reproducible():
    x = np.linspace(-0.01, 0.013, 127)
    assert interval(x, 10, 200) == interval(x, 10, 200)
    assert interval(x - x, 20, 200) == {"mean": 0, "lo": 0, "hi": 0}
    assert interval(np.ones(100) * 0.001, 40, 200)["lo"] == pytest.approx(0.252)
    with pytest.raises(ValueError):
        interval(x, 128)


def test_pinned_course_bars():
    assert verify_bars() == "601a0a090c43666d80b309bb5d88757dc3eee87c05be6ef68ded217c8ee469f4"

from datetime import date, timedelta

import pytest

from alphalab.analytics.walk_forward import paired_diagnostics
from alphalab.dataio import DataLoadError
from apps.api.services.experiment_service import _trading_activity


def test_gap_interval_and_drawdown_include_first_loss_and_reset_at_new_peak():
    daily = [
        {"date": (date(2024, 1, 1) + timedelta(days=i)).isoformat(),
         "fold_index": 1 + i // 20, "strategy": 0.0}
        for i in range(40)
    ]
    rolling = [row.copy() for row in daily]
    rolling[0]["strategy"] = -0.1
    rolling[20]["strategy"] = 0.2
    rolling[21]["strategy"] = -0.3
    folds = [
        {"fold_index": 1, "candidate_id": "1", "rolling_return": -0.1, "fixed_return": 0, "difference": -0.1},
        {"fold_index": 2, "candidate_id": "1", "rolling_return": -0.16, "fixed_return": 0, "difference": -0.16},
    ]
    result = paired_diagnostics(rolling, daily, folds)
    assert result["risk"]["rolling"]["max_drawdown"] == pytest.approx(-0.3)
    assert result["daily"][20]["rolling_drawdown"] == 0
    assert result["risk"]["fixed"]["trough_date"] is None
    assert result["difference_without_best"] == pytest.approx(-0.16)
    assert result["leave_one_out"][1]["difference"] == pytest.approx(-0.1)
    assert result["leave_one_out"][1]["fixed_return"] == 0
    assert result["mean_daily_gap_interval_95"]["upper"] is not None
    assert paired_diagnostics(rolling, daily, folds) == result
    rolling[0]["strategy"] = -1.1
    with pytest.raises(DataLoadError, match="negative"):
        paired_diagnostics(rolling, daily, folds)


def test_trade_days_count_multiple_fills_once_and_preserve_missing_evidence():
    class Store:
        def get_backtest_record(self, identity):
            return {"execution_json": identity}

    ledger = """[{"entry_date":"2024-01-02","traded_weight":0.4},
                 {"entry_date":"2024-01-02","traded_weight":0.5},
                 {"entry_date":"2024-01-03","traded_weight":0}]"""
    assert _trading_activity(Store(), ledger) == {"traded_weight": 0.9, "active_days": 1}
    assert _trading_activity(Store(), "[]") is None
    with pytest.raises(DataLoadError, match="ledger"):
        _trading_activity(Store(), '[{"traded_weight":-1}]')

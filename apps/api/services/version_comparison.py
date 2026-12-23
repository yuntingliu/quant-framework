"""Compare two saved return paths without executing either strategy."""
from __future__ import annotations

import math


def _path(row):
    values = row["equity_curve"]
    if (not values or not row.get("valid_returns") or len(values) != len(row["dates"])
            or len(set(row["dates"])) != len(values)
            or any(v is None or not math.isfinite(v) or v < 0 for v in values)):
        return None
    peak = 1.0
    drawdowns = []
    for value in values:
        peak = max(peak, value)
        drawdowns.append(value / peak - 1)
    metrics = row["metrics"]
    annual = metrics.get("annual_return")
    worst = min(drawdowns)
    return {
        "id": row["id"], "revision": row.get("strategy_revision"),
        "drawdown": drawdowns,
        "values": {
            "total_return": values[-1] - 1,
            "annual_return": annual,
            "annual_vol": metrics.get("annual_vol") if len(values) > 1 else None,
            "sharpe": metrics.get("sharpe") if metrics.get("annual_vol") else None,
            "max_drawdown": worst,
            "calmar": annual / abs(worst) if annual is not None and worst < 0 else None,
        },
    }


def compare_versions(left, right):
    """Preserve selection order. Suppress deltas when controls cannot be matched."""
    paths = [_path(row) for row in (left, right)]
    if None in paths:
        return {"issues": ["returns"], "runs": [], "delta": {}}
    issues = []
    for key in ("project_id", "project_strategy_id", "profile", "start_date", "end_date", "dates"):
        if not left.get(key) or left[key] != right.get(key):
            issues.append(key)
    for key in ("data_snapshot", "settings", "execution", "validation_source_sha256"):
        a, b = (row["comparison_conditions"].get(key) for row in (left, right))
        if not a or a != b:
            issues.append(key)
    a, b = (run["values"] for run in paths)
    delta = {} if issues else {
        key: b[key] - val if val is not None and b[key] is not None else None
        for key, val in a.items()
    }
    return {"runs": paths, "issues": issues, "delta": delta}

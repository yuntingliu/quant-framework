"""Independent regression checks at the comparison and editor boundaries."""

import asyncio
import copy
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient

from apps.api.routers import backtests, python_editor
from apps.api.services import backtest_analytics_service as analytics


def test_editor_disconnect_during_cleanup(monkeypatch):
    """Closing the editor mid-navigation must still release the language server."""
    socket = AsyncMock()
    socket.close.side_effect = WebSocketDisconnect(1006)
    process = AsyncMock()
    process.read_message.side_effect = EOFError()
    monkeypatch.setattr(
        python_editor.python_editor_service,
        "start_language_server",
        AsyncMock(return_value=process),
    )
    asyncio.run(python_editor.language_server_socket(socket, "pyrefly"))
    process.close.assert_awaited_once()
    socket.close.assert_awaited_once()


@pytest.fixture
def saved_pair(monkeypatch):
    app = FastAPI()
    app.include_router(backtests.router)
    base = {
        "project_id": "course",
        "project_strategy_id": "main",
        "strategy_id": "course",
        "strategy_revision": 7,
        "profile": "runtime",
        "id": "original",
        "dates": ["2024-01-02", "2024-01-03"],
        "start_date": "2024-01-02",
        "end_date": "2024-01-03",
        "equity_curve": [1.125, 0.875],
        "valid_returns": True,
        "metrics": {"annual_return": -0.1, "annual_vol": 0.2, "sharpe": -0.3},
        "comparison_conditions": {
            "settings": {"capital": 1_000_000},
            "data_snapshot": "pinned",
            "validation_source_sha256": "fixed",
            "execution": [{"commission_rate": 0.00025}],
        },
    }
    new = copy.deepcopy(base)
    new.update(id="change", strategy_revision=8, equity_curve=[1.25, 1.0])
    records = {"original": base, "change": new}
    monkeypatch.setattr(analytics, "analyze_backtest", records.__getitem__)
    return TestClient(app), records


def compare(client, *ids):
    return client.post("/api/backtests/compare", json={"ids": list(ids)})


def test_comparison_is_read_only_and_ordered(saved_pair):
    client, records = saved_pair
    before = copy.deepcopy(records)
    result = compare(client, "original", "change").json()["version_pair"]
    reverse = compare(client, "change", "original").json()["version_pair"]
    assert [r["revision"] for r in result["runs"]] == [7, 8]
    assert result["delta"]["total_return"] == pytest.approx(0.125)
    for key, value in result["delta"].items():
        assert reverse["delta"][key] == pytest.approx(-value)
    assert records == before


@pytest.mark.parametrize(
    "field", ["data_snapshot", "settings", "validation_source_sha256", "execution"]
)
def test_unequal_controls_preserve_levels_but_hide_differences(saved_pair, field):
    client, records = saved_pair
    controls = records["change"]["comparison_conditions"]
    controls[field] = {
        "data_snapshot": "other",
        "settings": {"capital": 5000},
        "validation_source_sha256": "new",
        "execution": [{"commission_rate": 0.01}],
    }[field]
    result = compare(client, "original", "change").json()["version_pair"]
    assert result["issues"] == [field] and not result["delta"]
    assert [r["values"]["total_return"] for r in result["runs"]] == [-0.125, 0]


def test_invalid_or_missing_references_never_start_jobs(saved_pair, monkeypatch):
    client, _ = saved_pair
    monkeypatch.setattr(
        backtests, "submit_backtest_job", lambda *a, **kw: pytest.fail("unexpected execution")
    )
    assert compare(client, "original", "missing").status_code == 404
    assert compare(client, "original", "original").status_code == 422
    assert compare(client, "original", " ").status_code == 422
    assert compare(client, "original").status_code == 422


def test_more_than_two_runs_retain_multiseries_view(saved_pair):
    client, records = saved_pair
    records["third"] = dict(records["original"], id="third")
    result = compare(client, "original", "change", "third").json()
    assert result["version_pair"] is None
    assert set(result["series"]) == set(records)

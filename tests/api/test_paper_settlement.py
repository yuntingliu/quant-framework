"""Acceptance cases for issue 21 using one account DB and deterministic session bars."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from alphalab import ResultStore
from alphalab.execution.ledger import allocation_state, sleeve_id
from alphalab.execution.settlement import RULES, market_quotes, quote_order
from alphalab.strategy.engine import _execute_target
from apps.api.routers import paper
from apps.api.services import paper_service, result_service

SYMBOL = "600000.SH"
SESSION = "2025-01-03"


class Market:
    def __init__(self):
        self.row = dict(
            symbol=SYMBOL,
            date=SESSION,
            raw_close=10.0,
            close=10.0,
            volume=10000.0,
            amount=100000.0,
            limit_up=11.0,
            limit_down=9.0,
        )
        self.suspended = False

    def get_latest_date(self):
        return SESSION

    def get_bars(self, *args, **kwargs):
        return pd.DataFrame([self.row])

    def get_market_state(self, *args, **kwargs):
        return pd.DataFrame([dict(symbol=SYMBOL, date=SESSION, is_suspended=self.suspended)])


@pytest.fixture
def desk(tmp_path, monkeypatch):
    db = tmp_path / "paper.db"

    def connect():
        return ResultStore(db)

    market = Market()
    monkeypatch.setattr(paper_service, "_engine", lambda profile: market)
    monkeypatch.setattr(paper_service, "max_weight", lambda conn, project: 1.0)
    for module in (paper, paper_service, result_service):
        monkeypatch.setattr(module, "ResultStore", connect)
    app = FastAPI()
    app.include_router(paper.router)
    with closing(connect()) as store:
        store.ensure_backtest_subject("example", "example")
        signals = {
            key: store.save_signal(
                "example",
                "2025-01-02",
                {SYMBOL: 1.0},
                profile="runtime",
                strategy_key=key,
                source_sha256=key * 64,
                revision=1,
            )
            for key in ("a", "b")
        }
    return TestClient(app), connect, market, signals


def post(client, endpoint, **body):
    response = client.post("/api/paper/" + endpoint, json=body)
    assert response.is_success, response.text
    return response.json()


def test_strategy_ledgers_retry_and_capital_comparison(desk):
    client, connect, market, signals = desk
    post(
        client,
        "accounts",
        account_id="paper",
        initial_cash=20000,
        allocations=[
            dict(project_id="example", strategy_key="a", capital=8000),
            dict(project_id="example", strategy_key="b", capital=12000),
        ],
    )
    payload = dict(signal_id=signals["a"], capital_levels=[900, 10000, 100000])
    preview = post(client, "rebalance/preview", **payload)
    assert [x["orders"][0]["fill_quantity"] for x in preview["capital_comparison"]] == [
        0,
        900,
        1000,
    ]
    order = preview["orders"][0]
    assert (order["fill_quantity"], order["reason"], order["commission"]) == (
        700,
        "insufficient_cash",
        5,
    )

    def submit():
        return post(
            client, "rebalance/execute", **payload, confirm=True, preview_id=preview["preview_id"]
        )

    with ThreadPoolExecutor(2) as pool:
        first, retry = list(pool.map(lambda _: submit(), range(2)))
    assert first == retry
    recovered = post(
        client, "rebalance/execute", **payload, confirm=True, idempotency_key="reconnected-client"
    )
    assert recovered == first
    assert first["status"] == "partial"
    assert first["executed_weights"][SYMBOL] == pytest.approx(7000 / (8000 - order["total_cost"]))
    assert first["executed_weights"][SYMBOL] < first["target_weights"][SYMBOL]
    assert first["account"]["cash"] == pytest.approx(20000 - 7000 - order["total_cost"])
    second = post(client, "rebalance/execute", signal_id=signals["b"], confirm=True)
    assert second["orders"][0]["fill_quantity"] == 300
    assert second["orders"][0]["reason"] == "capacity"
    assert second["source_sha256"] == "b" * 64
    rec = client.get("/api/paper/reconciliation").json()
    assert rec["balanced"]
    assert rec["sleeves"][sleeve_id("example", "a")]["holdings"][SYMBOL] == 700
    assert rec["sleeves"][sleeve_id("example", "b")]["holdings"][SYMBOL] == 300
    assert sum(book["cash"] for book in rec["sleeves"].values()) == pytest.approx(
        second["account"]["cash"]
    )
    market.row["raw_close"] = 20
    assert submit() == first
    with closing(connect()) as store, store.paper_transaction() as conn:
        assert conn.execute("SELECT count(*) FROM paper_fills").fetchone()[0] == 2
        conn.execute("UPDATE paper_accounts SET cash=cash+1")
        assert not allocation_state(conn, "paper")["balanced"]


@pytest.mark.parametrize("change", ["market", "rules", "account", "risk"])
def test_stale_confirmation(desk, monkeypatch, change):
    client, _, market, signals = desk
    request = dict(signal_id=signals["a"])
    preview = post(client, "rebalance/preview", **request)
    if change == "market":
        market.suspended = True
    elif change == "rules":
        monkeypatch.setitem(RULES, "minimum_commission", 7.0)
    elif change == "risk":
        monkeypatch.setattr(paper_service, "max_weight", lambda conn, project: 0.5)
    else:
        post(client, "orders", symbol=SYMBOL, action="buy", quantity=100, idempotency_key="first")
    result = client.post(
        "/api/paper/rebalance/execute",
        json={**request, "confirm": True, "preview_id": preview["preview_id"]},
    )
    assert result.status_code == 409
    assert client.get("/api/paper/reconciliation").json()["balanced"]


def test_rejected_partial_and_legacy_orders(desk):
    client, connect, market, _ = desk
    with closing(connect()) as store:
        store.save_paper_order(SYMBOL, "buy", 100, 10)
    market.row["raw_close"] = 9
    request = dict(symbol=SYMBOL, action="sell", quantity=200, idempotency_key="sell")
    denied = post(client, "orders", **request)
    assert denied["reason"] == "limit_down" and denied["fill_quantity"] == 0
    persisted = next(o for o in client.get("/api/paper/orders").json() if o["id"] == denied["id"])
    assert persisted["status"] == "rejected" and persisted["fill_quantity"] == 0
    market.row["raw_close"] = 10
    assert post(client, "orders", **request) == denied
    changed = client.post("/api/paper/orders", json={**request, "quantity": 300})
    assert changed.status_code == 409
    sale = post(client, "orders", **{**request, "idempotency_key": "second"})
    assert sale["status"] == "partial" and sale["fill_quantity"] == 100
    assert sale["commission"] == 5 and sale["tax"] == 0.5
    assert client.get("/api/paper/reconciliation").json()["balanced"]
    assert len(client.get("/api/paper/fills").json()) == 2


@pytest.mark.parametrize(
    "capital,price,reason",
    [
        (950, 10, "whole_lot"),
        (10000, 10, "insufficient_cash"),
        (100000, 10, "capacity"),
        (10000, 11, "limit_up"),
    ],
)
def test_event_backtest_matches_paper_fill(desk, capital, price, reason):
    client, _, market, signals = desk
    market.row.update(raw_close=price, close=price)
    post(client, "accounts", account_id="sized", initial_cash=capital)
    report = post(
        client, "rebalance/execute", account_id="sized", signal_id=signals["a"], confirm=True
    )
    rows = market.get_bars().assign(is_suspended=False)
    _, cash, _, audit = _execute_target(
        {
            "decision": {"target_weights": {SYMBOL: 1.0}},
            "policy": {"rules_version": RULES["version"]},
        },
        {},
        1.0,
        {},
        rows,
        1.0,
        field="close",
        project={"settings": {"portfolio_value": capital}},
        strict_execution_data=True,
        session=None,
        as_of=pd.Timestamp(SESSION),
        event="session_close",
        execution_data_fill=False,
    )
    assert audit["orders"][0]["reason"] == report["orders"][0]["reason"] == reason
    assert audit["orders"][0]["fill_quantity"] == report["orders"][0]["fill_quantity"]
    assert cash * capital == pytest.approx(report["account"]["cash"])


def test_suspension_missing_data_and_invalid_market(desk):
    _, _, market, _ = desk
    frame = market.get_bars().assign(is_suspended=True).set_index("symbol")
    for symbol, quote, reason in [
        (SYMBOL, market_quotes(frame)[SYMBOL], "suspension"),
        (SYMBOL, {}, "missing_price"),
        ("510300.SH", {}, "unsupported_asset"),
    ]:
        order = quote_order(symbol, "buy", 100, quote, 10000, 0)
        assert order["reason"] == reason and order["total_cost"] == 0


def test_atomic_rollback_and_immutable_report(desk):
    client, connect, _, signals = desk
    request = dict(signal_id=signals["a"], confirm=True)
    with closing(connect()) as store, store.paper_transaction() as conn:
        store.ensure_paper_account()
        conn.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON paper_receipts
                        BEGIN SELECT RAISE(ABORT, 'lost write'); END""")
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError, match="lost write"):
        post(client, "rebalance/execute", **request)
    with closing(connect()) as store, store.paper_transaction() as conn:
        assert conn.execute("SELECT cash FROM paper_accounts").fetchone()[0] == 1_000_000
        for table in ("orders", "paper_fills", "paper_positions", "paper_allocations", "paper_nav"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        conn.execute("DROP TRIGGER fail_receipt")
    receipt = post(client, "rebalance/execute", **request)
    assert client.get("/api/paper/reports/" + receipt["request_key"]).json() == receipt


def test_same_session_sell_and_signal_lineage(desk):
    client, connect, _, signals = desk
    opening = post(client, "orders", symbol=SYMBOL, action="buy", quantity=100)
    assert opening["fill_quantity"] == 100
    sale = post(client, "orders", symbol=SYMBOL, action="sell", quantity=100)
    assert sale["reason"] == "insufficient_position" and sale["fill_quantity"] == 0
    with closing(connect()) as store:
        store.ensure_paper_account("old")
        previous = store.save_signal("example", "2025-01-02", {SYMBOL: 0.05}, profile="runtime")
    old = post(client, "rebalance/preview", signal_id=previous, account_id="old")
    assert old["source_sha256"] is None and old["strategy_key"] == "main"
    wrong = client.post(
        "/api/paper/rebalance/preview",
        json={"signal_id": signals["a"], "project_id": "example", "strategy_id": "b"},
    )
    assert wrong.status_code == 422
    missing = client.post(
        "/api/paper/rebalance/preview", json={"signal_id": "missing", "strategy_id": "example"}
    )
    assert missing.status_code == 404


def test_capture_real_sdk_portfolio_and_pin_source(desk, monkeypatch):
    from alphalab import StrategyRepository, create_default_engine
    from apps.api.services import strategy_service

    client, connect, _, _ = desk
    with closing(connect()) as store:
        database = store.path
    engine = create_default_engine()
    latest = engine.get_latest_date()
    monkeypatch.setattr(strategy_service, "repository", lambda: StrategyRepository(database))
    monkeypatch.setattr(strategy_service, "_engine", lambda _: engine)
    monkeypatch.setattr(strategy_service, "_profile_range", lambda _: (latest, latest))
    request = dict(project_id="sdk-v1-default", strategy_key="main", as_of_date=latest)
    assert client.post("/api/paper/signals", json=request).status_code == 409
    result = post(client, "signals", **request, confirm_python_execution=True)
    with closing(StrategyRepository(database)) as repo:
        package = repo.get_package("sdk-v1-default", result["revision"])
    assert result["source_sha256"] == package["source_sha256"]
    with closing(connect()) as store:
        frozen = store.get_signal(result["signal_id"])
        assert frozen["signal_date"] == latest

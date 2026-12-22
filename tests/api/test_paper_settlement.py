"""Acceptance cases for issue 21 using one account DB and deterministic session bars."""

import os
import sqlite3
import subprocess
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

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
        return self.row["date"]

    def get_bars(self, *args, **kwargs):
        return pd.DataFrame([self.row])

    def get_market_state(self, *args, **kwargs):
        return pd.DataFrame(
            [dict(symbol=SYMBOL, date=self.row["date"], is_suspended=self.suspended)]
        )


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


_LEDGER_TABLES = (
    "orders",
    "paper_fills",
    "paper_positions",
    "paper_allocations",
    "paper_receipts",
    "paper_nav",
)


def assert_account_clean(conn, account_id: str, expected_cash: float) -> None:
    cash = conn.execute("SELECT cash FROM paper_accounts WHERE id=?", (account_id,)).fetchone()[0]
    assert cash == expected_cash
    for table in _LEDGER_TABLES:
        count = conn.execute(f"SELECT count(*) FROM {table} WHERE account_id=?", (account_id,))
        assert count.fetchone()[0] == 0


def check_by_name(report: dict, name: str) -> dict:
    return next(check for check in report["checks"] if check["name"] == name)


def settle(client, **body):
    preview = post(client, "rebalance/preview", **body)
    return post(client, "rebalance/execute", **body, confirm=True, preview_id=preview["preview_id"])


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
    second = settle(client, signal_id=signals["b"])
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


def test_retry_alias_stays_with_original_signal(desk):
    client, connect, _, signals = desk
    latest = dict(project_id="example", strategy_key="a")
    first = settle(client, **latest, idempotency_key="original")
    retry = {**latest, "confirm": True, "idempotency_key": "reconnected"}
    assert post(client, "rebalance/execute", **retry) == first
    with closing(connect()) as store:
        new_id = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 0.5},
            profile="runtime",
            strategy_key="a",
            source_sha256="a" * 64,
            revision=1,
        )
    assert new_id != signals["a"]
    assert post(client, "rebalance/preview", **latest)["signal_id"] == new_id
    assert post(client, "rebalance/execute", **retry) == first
    assert client.get("/api/paper/reports/rebalance:reconnected").json() == first
    changed = client.post("/api/paper/rebalance/execute", json={**retry, "signal_id": new_id})
    assert changed.status_code == 409
    assert len(client.get("/api/paper/orders").json()) == 1
    assert len(client.get("/api/paper/fills").json()) == 1


def test_new_rebalance_requires_current_preview(desk):
    client, _, market, signals = desk
    payload = dict(signal_id=signals["a"], idempotency_key="pending")
    old = post(client, "rebalance/preview", **payload)
    market.row.update(raw_close=10.5, close=10.5)
    for token in ({}, {"preview_id": old["preview_id"]}):
        refused = client.post(
            "/api/paper/rebalance/execute", json={**payload, **token, "confirm": True}
        )
        assert refused.status_code == 409
    assert client.get("/api/paper/orders").json() == []
    assert settle(client, **payload)["orders"][0]["price"] == 10.5


@pytest.mark.parametrize("block", ["risk", "suspension"])
def test_first_unfilled_strategy_leaves_reserve_available(desk, monkeypatch, block):
    client, _, market, signals = desk
    post(client, "accounts", account_id="sized", initial_cash=10000)
    if block == "risk":
        monkeypatch.setattr(paper_service, "max_weight", lambda conn, project: 0.5)
    else:
        market.suspended = True
    first = settle(client, account_id="sized", signal_id=signals["a"])
    assert first["orders"][0]["fill_quantity"] == 0
    assert first["orders"][0]["reason"] == ("max_weight" if block == "risk" else "suspension")
    books = first["reconciliation"]["sleeves"]
    assert set(books) == {"reserve"} and books["reserve"]["cash"] == 10000
    monkeypatch.setattr(paper_service, "max_weight", lambda conn, project: 1.0)
    market.suspended = False
    second = settle(client, account_id="sized", signal_id=signals["b"])
    assert second["orders"][0]["fill_quantity"] == 900
    assert second["reconciliation"]["balanced"]
    assert second["reconciliation"]["sleeves"][sleeve_id("example", "b")]["capital"] == 10000


@pytest.mark.parametrize(
    "column,value", [("symbol", "600001.SH"), ("action", "sell"), ("account_id", "other")]
)
def test_reconciliation_detects_order_identity_mismatches(desk, column, value):
    client, connect, _, signals = desk
    receipt = settle(client, signal_id=signals["a"])
    order_id = receipt["order_ids"][0]
    with closing(connect()) as store, store.paper_transaction() as conn:
        store.ensure_paper_account("other")
        conn.execute(f"UPDATE orders SET {column}=? WHERE id=?", (value, order_id))
        for account in ("paper", "other") if column == "account_id" else ("paper",):
            state = allocation_state(conn, account)
            assert not state["balanced"] and state["order_mismatches"] == [order_id]


def test_reconciliation_reports_fill_in_wrong_account(desk):
    client, connect, _, signals = desk
    receipt = settle(client, signal_id=signals["a"])
    with closing(connect()) as store, store.paper_transaction() as conn:
        store.ensure_paper_account("other")
        conn.execute(
            "UPDATE paper_fills SET account_id='other' WHERE id=?", (receipt["fill_ids"][0],)
        )
        for account in ("paper", "other"):
            state = allocation_state(conn, account)
            assert not state["balanced"] and state["order_mismatches"] == receipt["order_ids"]


@pytest.mark.parametrize(
    "weight,side,gap",
    [(0, "sell", 5000), (0.25, "sell", 2500), (0.75, "buy", 2500), (0.5, None, 0)],
)
def test_unpriced_holding_keeps_value_and_order_identity(desk, weight, side, gap):
    _, _, market, _ = desk
    rows = market.get_bars().assign(is_suspended=False, raw_close=None)
    values, cash, _, audit = _execute_target(
        {
            "decision": {"target_weights": {SYMBOL: weight} if weight else {}},
            "policy": {"rules_version": RULES["version"]},
        },
        {SYMBOL: 0.5},
        0.5,
        {SYMBOL: 10},
        rows,
        1.0,
        field="close",
        project={"settings": {"portfolio_value": 10000}},
        strict_execution_data=True,
        session=None,
        as_of=pd.Timestamp(SESSION),
        event="session_close",
        execution_data_fill=False,
    )
    assert values == {SYMBOL: 0.5} and cash == 0.5
    assert audit["successful_trade_count"] == 0 and audit["total_cost"] == 0
    assert audit["attempted_trade_count"] == len(audit["orders"]) == int(side is not None)
    if side:
        order = audit["orders"][0]
        assert (order["symbol"], order["action"], order["status"]) == (SYMBOL, side, "rejected")
        assert order["price"] is None and order["quantity"] is None and order["fill_quantity"] == 0
        assert order["reason"] in {"market_state", "missing_price"}
        assert audit["unfilled_notional_by_reason"] == {order["reason"]: gap}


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
    report = settle(client, account_id="sized", signal_id=signals["a"])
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
    preview = post(client, "rebalance/preview", signal_id=signals["a"])
    request = dict(signal_id=signals["a"], confirm=True, preview_id=preview["preview_id"])
    with closing(connect()) as store, store.paper_transaction() as conn:
        store.ensure_paper_account()
        conn.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON paper_receipts
                        BEGIN SELECT RAISE(ABORT, 'lost write'); END""")

    with pytest.raises(sqlite3.IntegrityError, match="lost write"):
        post(client, "rebalance/execute", **request)
    with closing(connect()) as store, store.paper_transaction() as conn:
        assert_account_clean(conn, "paper", 1_000_000)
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


def test_atomic_rollback_on_allocation_failure_and_partial_retry_boundary(desk):
    client, connect, market, signals = desk
    post(client, "accounts", account_id="atomic", initial_cash=20_000)
    payload = dict(account_id="atomic", signal_id=signals["a"], idempotency_key="partial-1")
    preview = post(client, "rebalance/preview", **payload)
    assert preview["orders"][0]["status"] == "partial"
    assert preview["orders"][0]["fill_quantity"] == 1000
    assert preview["orders"][0]["reason"] == "capacity"

    with closing(connect()) as store, store.paper_transaction() as conn:
        conn.execute("""CREATE TRIGGER fail_allocation BEFORE INSERT ON paper_allocations
                        BEGIN SELECT RAISE(ABORT, 'lost allocation'); END""")

    with pytest.raises(sqlite3.IntegrityError, match="lost allocation"):
        post(client, "rebalance/execute", **payload, confirm=True, preview_id=preview["preview_id"])

    with closing(connect()) as store, store.paper_transaction() as conn:
        assert_account_clean(conn, "atomic", 20_000)
        conn.execute("DROP TRIGGER fail_allocation")

    receipt = post(
        client, "rebalance/execute", **payload, confirm=True, preview_id=preview["preview_id"]
    )
    assert receipt["status"] == "partial"
    assert receipt["orders"][0]["fill_quantity"] == 1000
    assert receipt["orders"][0]["reason"] == "capacity"
    assert receipt["reconciliation"]["balanced"]
    assert receipt["reconciliation"]["sleeves"][sleeve_id("example", "a")]["capital"] == 20_000

    # Retrying a committed partial fill replays the original receipt even if capacity improves.
    market.row.update(volume=100_000.0, amount=1_000_000.0)
    replay = post(
        client, "rebalance/execute", **payload, confirm=True, preview_id=preview["preview_id"]
    )
    assert replay == receipt
    assert len(client.get("/api/paper/orders", params={"account_id": "atomic"}).json()) == 1
    assert len(client.get("/api/paper/fills", params={"account_id": "atomic"}).json()) == 1
    assert client.get("/api/paper/reconciliation", params={"account_id": "atomic"}).json()[
        "balanced"
    ]


def test_process_crash_between_fill_write_and_receipt_write_then_retry(tmp_path, monkeypatch):
    db = tmp_path / "crash.db"
    market = Market()
    monkeypatch.setattr(paper_service, "_engine", lambda profile: market)
    monkeypatch.setattr(paper_service, "max_weight", lambda conn, project: 1.0)
    monkeypatch.setattr(paper_service, "ResultStore", lambda: ResultStore(db))

    with closing(ResultStore(db)) as store:
        store.ensure_paper_account("crash", initial_cash=20_000)
        store.ensure_backtest_subject("example", "example")
        signal_id = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 1.0},
            profile="runtime",
            strategy_key="a",
            source_sha256="a" * 64,
            revision=1,
        )

    preview = paper_service.run_paper(
        account_id="crash",
        profile="runtime",
        signal_id=signal_id,
        idempotency_key="crash-retry",
    )
    assert preview["orders"][0]["status"] == "partial"
    assert preview["orders"][0]["fill_quantity"] == 1000

    worker = textwrap.dedent(
        f"""\
        import os
        import pandas as pd
        from alphalab import ResultStore
        from apps.api.services import paper_service

        class CrashMarket:
            def get_latest_date(self):
                return {SESSION!r}
            def get_bars(self, *a, **k):
                return pd.DataFrame([dict(
                    symbol={SYMBOL!r}, date={SESSION!r}, raw_close=10.0, close=10.0,
                    volume=10000.0, amount=100000.0, limit_up=11.0, limit_down=9.0,
                )])
            def get_market_state(self, *a, **k):
                return pd.DataFrame([dict(symbol={SYMBOL!r}, date={SESSION!r}, is_suspended=False)])

        orig = ResultStore.apply_paper_orders
        def crash_after_fill(self, *a, **k):
            orig(self, *a, **k)
            assert self._conn.in_transaction
            fills = self._conn.execute(
                "SELECT count(*) FROM paper_fills WHERE account_id='crash'"
            ).fetchone()[0]
            assert fills == 1
            os._exit(99)

        ResultStore.apply_paper_orders = crash_after_fill
        paper_service.ResultStore = lambda: ResultStore({str(db)!r})
        paper_service._engine = lambda profile: CrashMarket()
        paper_service.max_weight = lambda conn, project: 1.0
        paper_service.run_paper(
            account_id="crash",
            profile="runtime",
            signal_id={signal_id!r},
            preview_id={preview['preview_id']!r},
            idempotency_key="crash-retry",
            confirm=True,
            execute=True,
        )
        """
    )
    repo_root = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": repo_root}
    proc = subprocess.run(
        [sys.executable, "-c", worker],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 99, proc.stderr

    with closing(ResultStore(db)) as store, store.paper_transaction() as conn:
        assert_account_clean(conn, "crash", 20_000)
        assert allocation_state(conn, "crash")["balanced"]

    receipt = paper_service.run_paper(
        account_id="crash",
        profile="runtime",
        signal_id=signal_id,
        preview_id=preview["preview_id"],
        idempotency_key="crash-retry",
        confirm=True,
        execute=True,
    )
    assert receipt["status"] == "partial"
    assert receipt["orders"][0]["fill_quantity"] == 1000
    assert receipt["orders"][0]["reason"] == "capacity"
    assert receipt["reconciliation"]["balanced"]

    # After commit, retrying the same key replays the partial receipt instead of resuming.
    market.row.update(volume=100_000.0, amount=1_000_000.0)
    replay = paper_service.run_paper(
        account_id="crash",
        profile="runtime",
        signal_id=signal_id,
        preview_id=preview["preview_id"],
        idempotency_key="crash-retry",
        confirm=True,
        execute=True,
    )
    assert replay == receipt
    with closing(ResultStore(db)) as store, store.paper_transaction() as conn:
        assert conn.execute("SELECT count(*) FROM orders WHERE account_id='crash'").fetchone()[0] == 1
        assert (
            conn.execute("SELECT count(*) FROM paper_fills WHERE account_id='crash'").fetchone()[0]
            == 1
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM paper_allocations WHERE account_id='crash'"
            ).fetchone()[0]
            == 1
        )
        assert allocation_state(conn, "crash")["balanced"]


def test_manual_order_max_weight_scope_enforces_buys_and_allows_sells(desk, monkeypatch):
    client, connect, market, _ = desk
    monkeypatch.setattr(paper_service, "max_weight", lambda conn, project: 0.10)
    post(client, "accounts", account_id="capped", initial_cash=10_000)
    with closing(connect()) as store:
        signal_5pct = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 0.05},
            profile="runtime",
            strategy_key="c",
            source_sha256="c" * 64,
            revision=1,
        )

    # Automated rebalance validates the frozen 5% signal target against the 10% limit.
    preview = post(client, "rebalance/preview", account_id="capped", signal_id=signal_5pct)
    assert preview["allowed"] is True
    assert preview["maximum_weight_scope"] == "signal_targets"
    assert preview["maximum_weight_value"] == pytest.approx(0.05)
    assert preview["maximum_weight_limit"] == pytest.approx(0.10)
    rebalance_check = check_by_name(preview, "max_weight")
    assert rebalance_check["passed"] is True and rebalance_check["detail"] == "0.05 <= 0.1"

    # A manual buy linked to the 5% signal cannot exceed the 10% sleeve limit (20% > 10%).
    oversized = post(
        client,
        "orders",
        account_id="capped",
        signal_id=signal_5pct,
        symbol=SYMBOL,
        action="buy",
        quantity=200,
        idempotency_key="manual-buy-too-big",
    )
    assert oversized["status"] == "rejected"
    assert oversized["reason"] == "max_weight"
    assert oversized["fill_quantity"] == 0
    assert oversized["maximum_weight_scope"] == "post_manual_position"
    assert oversized["maximum_weight_value"] == pytest.approx(0.20)
    assert oversized["maximum_weight_limit"] == pytest.approx(0.10)
    oversized_report = client.get(
        "/api/paper/reports/" + oversized["request_key"], params={"account_id": "capped"}
    ).json()
    oversized_check = check_by_name(oversized_report, "max_weight")
    assert oversized_check["passed"] is False and oversized_check["detail"] == "0.2 > 0.1"
    assert set(
        client.get("/api/paper/reconciliation", params={"account_id": "capped"}).json()["sleeves"]
    ) == {"reserve"}

    # A 10% manual buy passes and claims the sleeve; adding another 10% is blocked.
    allowed_buy = post(
        client,
        "orders",
        account_id="capped",
        signal_id=signal_5pct,
        symbol=SYMBOL,
        action="buy",
        quantity=100,
        idempotency_key="manual-buy-ok",
    )
    assert allowed_buy["status"] == "filled"
    assert allowed_buy["fill_quantity"] == 100
    assert allowed_buy["maximum_weight_scope"] == "post_manual_position"
    assert allowed_buy["maximum_weight_value"] == pytest.approx(0.10)

    second_buy = post(
        client,
        "orders",
        account_id="capped",
        signal_id=signal_5pct,
        symbol=SYMBOL,
        action="buy",
        quantity=100,
        idempotency_key="manual-buy-second",
    )
    assert second_buy["status"] == "rejected"
    assert second_buy["reason"] == "max_weight"
    assert second_buy["fill_quantity"] == 0
    assert second_buy["maximum_weight_value"] > 0.10

    # On the next session, even if appreciation pushes the position above 10%, a manual sell
    # linked to the signal remains allowed to reduce exposure.
    market.row.update(
        date="2025-01-06", raw_close=15.0, close=15.0, limit_up=16.5, limit_down=13.5
    )
    sell = post(
        client,
        "orders",
        account_id="capped",
        signal_id=signal_5pct,
        symbol=SYMBOL,
        action="sell",
        quantity=100,
        idempotency_key="manual-sell-reduce",
    )
    assert sell["status"] == "filled"
    assert sell["fill_quantity"] == 100
    assert sell["maximum_weight_scope"] == "risk_reducing_sell"
    assert sell["maximum_weight_value"] == pytest.approx(0.0)
    sell_report = client.get(
        "/api/paper/reports/" + sell["request_key"], params={"account_id": "capped"}
    ).json()
    sell_check = check_by_name(sell_report, "max_weight")
    assert sell_check["passed"] is True and sell_check["detail"] == "risk_reducing_sell"
    assert client.get("/api/paper/reconciliation", params={"account_id": "capped"}).json()[
        "balanced"
    ]

    # Unlinked manual orders have no project signal limit and report unlinked_manual.
    post(client, "accounts", account_id="unlinked", initial_cash=10_000)
    unlinked = post(
        client,
        "orders",
        account_id="unlinked",
        symbol=SYMBOL,
        action="buy",
        quantity=200,
        idempotency_key="manual-unlinked",
    )
    assert unlinked["status"] == "filled"
    assert unlinked["maximum_weight_scope"] is None
    assert unlinked["maximum_weight_value"] is None
    unlinked_report = client.get(
        "/api/paper/reports/" + unlinked["request_key"], params={"account_id": "unlinked"}
    ).json()
    unlinked_check = check_by_name(unlinked_report, "max_weight")
    assert unlinked_check["passed"] is True and unlinked_check["detail"] == "unlinked_manual"


def test_account_id_normalization_and_lightweight_quote_consistency(desk, monkeypatch):
    client, _, market, signals = desk
    post(client, "accounts", account_id="  DeskA ", initial_cash=20_000)
    receipt = settle(client, account_id="DeskA", signal_id=signals["a"])
    assert receipt["account_id"] == "deska"

    # All GET endpoints normalize account_id the same way as POST endpoints.
    assert client.get(
        "/api/paper/reports/" + receipt["request_key"], params={"account_id": " DeskA "}
    ).json() == receipt
    assert len(client.get("/api/paper/orders", params={"account_id": "DeskA"}).json()) == 1
    assert len(client.get("/api/paper/fills", params={"account_id": "DeskA"}).json()) == 1
    summary = client.get("/api/paper/account", params={"account_id": "DeskA"}).json()
    assert summary["account"]["id"] == "deska"
    rec = client.get("/api/paper/reconciliation", params={"account_id": "DeskA"}).json()
    assert rec["balanced"] and sleeve_id("example", "a") in rec["sleeves"]
    assert client.get("/api/paper/reconciliation", params={"account_id": "   "}).status_code == 422

    # Missing signal_id on manual orders reports "signal not found", not "symbol not found".
    missing = client.post(
        "/api/paper/orders",
        json={"symbol": SYMBOL, "action": "buy", "quantity": 100, "signal_id": "missing"},
    )
    assert missing.status_code == 404 and missing.json()["detail"] == "signal not found"

    # include_state=False handles missing or invalid raw_close consistently with include_state=True.
    class MissingRawMarket(Market):
        def get_bars(self, *args, **kwargs):
            return pd.DataFrame([dict(symbol=SYMBOL, date=SESSION, close=10.0)])

    monkeypatch.setattr(paper_service, "_engine", lambda profile: MissingRawMarket())
    _, fast_quotes = paper_service.session_quotes("runtime", [SYMBOL], include_state=False)
    _, full_quotes = paper_service.session_quotes("runtime", [SYMBOL], include_state=True)
    assert fast_quotes[SYMBOL]["price"] is None and full_quotes[SYMBOL]["price"] is None


@pytest.mark.parametrize("all_cash_targets", [{}, {SYMBOL: 0.0}])
def test_all_cash_target_liquidates_holdings_matching_sdk(desk, all_cash_targets):
    client, connect, market, _ = desk
    post(
        client,
        "accounts",
        account_id="exit_case",
        initial_cash=200_000,
        allocations=[dict(project_id="example", strategy_key="a", capital=80_000)],
    )
    with closing(connect()) as store:
        buy_signal = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 0.1},
            profile="runtime",
            strategy_key="a",
            source_sha256="a" * 64,
            revision=1,
        )
    bought = settle(client, account_id="exit_case", signal_id=buy_signal)
    assert bought["orders"][0]["fill_quantity"] == 800

    # Advance to next session so T+1 permits selling the 800 shares.
    market.row["date"] = "2025-01-06"
    with closing(connect()) as store:
        exit_signal = store.save_signal(
            "example",
            "2025-01-03",
            all_cash_targets,
            profile="runtime",
            strategy_key="a",
            source_sha256="c" * 64,
            revision=2,
        )

    preview = post(client, "rebalance/preview", account_id="exit_case", signal_id=exit_signal)
    assert preview["allowed"] is True
    assert preview["risk_status"] == "ready"
    assert check_by_name(preview, "signal_targets") == {
        "name": "signal_targets",
        "passed": True,
        "detail": "all_cash",
    }
    assert preview["orders"][0]["action"] == "sell"
    assert preview["orders"][0]["fill_quantity"] == 800

    receipt = settle(client, account_id="exit_case", signal_id=exit_signal)
    assert receipt["status"] == "filled"
    assert receipt["orders"][0]["action"] == "sell"
    assert receipt["orders"][0]["fill_quantity"] == 800
    assert receipt["positions"] == []
    assert receipt["executed_weights"] == {}
    assert receipt["reconciliation"]["balanced"] is True
    assert receipt["reconciliation"]["sleeves"][sleeve_id("example", "a")]["holdings"] == {}

    starting_equity = receipt["starting_cash"] + 800 * 10.0
    values, _, _, audit = _execute_target(
        {
            "decision": {"target_weights": all_cash_targets},
            "policy": {"rules_version": RULES["version"]},
        },
        {SYMBOL: 800 * 10.0 / starting_equity},
        receipt["starting_cash"] / starting_equity,
        {SYMBOL: 10.0},
        market.get_bars().assign(is_suspended=False),
        1.0,
        field="close",
        project={"settings": {"portfolio_value": starting_equity}},
        strict_execution_data=True,
        session=None,
        as_of=pd.Timestamp("2025-01-06"),
        event="session_close",
        execution_data_fill=False,
    )
    assert values == {}
    assert len(audit["orders"]) == 1
    assert audit["orders"][0]["action"] == "sell"
    assert audit["orders"][0]["fill_quantity"] == 800
    assert audit["orders"][0]["status"] == "filled"
    assert audit["total_cost"] * starting_equity == pytest.approx(receipt["total_cost"])

    post(client, "accounts", account_id="cash_only", initial_cash=20_000)
    cash_receipt = settle(client, account_id="cash_only", signal_id=exit_signal)
    assert cash_receipt["allowed"] is True
    assert cash_receipt["orders"] == []
    assert cash_receipt["positions"] == []
    assert cash_receipt["reconciliation"]["balanced"] is True


def test_coordinated_rebalance_pro_rata_and_order_independence(desk):
    client, connect, _, _ = desk
    post(
        client,
        "accounts",
        account_id="merged",
        initial_cash=200_000,
        allocations=[
            dict(project_id="example", strategy_key="value", capital=80_000),
            dict(project_id="example", strategy_key="trend", capital=120_000),
        ],
    )
    with closing(connect()) as store:
        s_value = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 0.10},
            profile="runtime",
            strategy_key="value",
            source_sha256="1" * 64,
            revision=1,
        )
        s_trend = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 0.05},
            profile="runtime",
            strategy_key="trend",
            source_sha256="2" * 64,
            revision=1,
        )

    p1 = post(client, "rebalance/preview", account_id="merged", signal_ids=[s_value, s_trend])
    p2 = post(client, "rebalance/preview", account_id="merged", signal_ids=[s_trend, s_value])
    assert p1["preview_id"] == p2["preview_id"]
    assert p1["allocation_method"] == "netting_pro_rata"
    assert p1["total_cost"] == pytest.approx(8.26227766016838)

    receipt = post(
        client,
        "rebalance/execute",
        account_id="merged",
        signal_ids=[s_value, s_trend],
        confirm=True,
        preview_id=p1["preview_id"],
    )
    retry = post(
        client,
        "rebalance/execute",
        account_id="merged",
        signal_ids=[s_trend, s_value],
        confirm=True,
        idempotency_key="retry-reversed",
    )
    assert retry == receipt
    assert receipt["reconciliation"]["balanced"] is True
    assert receipt["account"]["cash"] == pytest.approx(189_991.7377223398)
    by_sleeve = {o["sleeve"]: o for o in receipt["orders"]}
    v_order = by_sleeve[sleeve_id("example", "value")]
    t_order = by_sleeve[sleeve_id("example", "trend")]
    assert (v_order["fill_quantity"], t_order["fill_quantity"]) == (600, 400)
    assert (v_order["internal_fill_quantity"], v_order["external_fill_quantity"]) == (0, 600)
    assert (t_order["internal_fill_quantity"], t_order["external_fill_quantity"]) == (0, 400)
    assert v_order["total_cost"] == pytest.approx(8.26227766016838 * 0.6)
    assert t_order["total_cost"] == pytest.approx(8.26227766016838 * 0.4)
    assert receipt["net_orders"][0]["internal_crossed_quantity"] == 0
    assert receipt["net_orders"][0]["external_fill_quantity"] == 1000

    # 3-way Largest Remainder Method tie-break: 400/400/400 under 1,000 cap -> 400/300/300.
    post(
        client,
        "accounts",
        account_id="threeway",
        initial_cash=120_000,
        allocations=[
            dict(project_id="example", strategy_key=k, capital=40_000) for k in ("s1", "s2", "s3")
        ],
    )
    with closing(connect()) as store:
        three_ids = [
            store.save_signal(
                "example",
                "2025-01-02",
                {SYMBOL: 0.10},
                profile="runtime",
                strategy_key=k,
                source_sha256="3" * 64,
                revision=1,
            )
            for k in ("s1", "s2", "s3")
        ]
    p3_fwd = post(client, "rebalance/preview", account_id="threeway", signal_ids=three_ids)
    p3_rev = post(
        client, "rebalance/preview", account_id="threeway", signal_ids=list(reversed(three_ids))
    )
    assert p3_fwd["preview_id"] == p3_rev["preview_id"]
    fills_3 = {o["sleeve"]: o["fill_quantity"] for o in p3_fwd["orders"]}
    assert fills_3 == {
        sleeve_id("example", "s1"): 400,
        sleeve_id("example", "s2"): 300,
        sleeve_id("example", "s3"): 300,
    }


def test_coordinated_rebalance_internal_netting_saves_cost_and_capacity(desk):
    client, connect, market, _ = desk
    post(
        client,
        "accounts",
        account_id="netting",
        initial_cash=210_000,
        allocations=[
            dict(project_id="example", strategy_key="value", capital=80_000),
            dict(project_id="example", strategy_key="trend", capital=120_000),
        ],
    )
    with closing(connect()) as store:
        v_buy = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 0.10},
            profile="runtime",
            strategy_key="value",
            source_sha256="1" * 64,
            revision=1,
        )
    bought = settle(client, account_id="netting", signal_id=v_buy)
    assert bought["orders"][0]["fill_quantity"] == 800

    # Day 2: value exits 800 shares while trend wants 1,200 shares -> 800 internal + 400 external.
    market.row["date"] = "2025-01-06"
    with closing(connect()) as store:
        v_exit = store.save_signal(
            "example",
            "2025-01-03",
            {SYMBOL: 0.0},
            profile="runtime",
            strategy_key="value",
            source_sha256="4" * 64,
            revision=2,
        )
        t_buy = store.save_signal(
            "example",
            "2025-01-03",
            {SYMBOL: 0.10},
            profile="runtime",
            strategy_key="trend",
            source_sha256="5" * 64,
            revision=1,
        )
    preview = post(client, "rebalance/preview", account_id="netting", signal_ids=[v_exit, t_buy])
    receipt = post(
        client,
        "rebalance/execute",
        account_id="netting",
        signal_ids=[v_exit, t_buy],
        confirm=True,
        preview_id=preview["preview_id"],
    )
    assert receipt["reconciliation"]["balanced"] is True
    assert receipt["internal_crossed_notional"] == pytest.approx(8000.0)
    by_sleeve = {o["sleeve"]: o for o in receipt["orders"]}
    v_order = by_sleeve[sleeve_id("example", "value")]
    t_order = by_sleeve[sleeve_id("example", "trend")]
    assert (v_order["action"], v_order["fill_quantity"], v_order["total_cost"]) == ("sell", 800, 0.0)
    assert (v_order["internal_fill_quantity"], v_order["external_fill_quantity"]) == (800, 0)
    assert (t_order["action"], t_order["fill_quantity"]) == ("buy", 1200)
    assert (t_order["internal_fill_quantity"], t_order["external_fill_quantity"]) == (800, 400)
    expected_ext_cost = 5.0 + 4000 * 0.00001 + 4000 * 0.001 * (400 / 10000) ** 0.5
    assert t_order["total_cost"] == pytest.approx(expected_ext_cost)
    assert receipt["net_orders"][0]["internal_crossed_quantity"] == 800
    assert receipt["net_orders"][0]["external_fill_quantity"] == 400

    # Verify only the 400 external shares consumed Day 2 capacity, leaving 600 shares available.
    extra = post(
        client,
        "orders",
        account_id="netting",
        symbol=SYMBOL,
        action="buy",
        quantity=600,
        idempotency_key="remaining-cap",
    )
    assert extra["status"] == "filled" and extra["fill_quantity"] == 600
    assert client.get("/api/paper/reconciliation", params={"account_id": "netting"}).json()[
        "balanced"
    ]


def test_coordinated_rebalance_cash_cap_and_blocked_sleeve_isolation(desk, monkeypatch):
    client, connect, _, _ = desk
    monkeypatch.setattr(paper_service, "max_weight", lambda conn, project: 0.20)
    post(
        client,
        "accounts",
        account_id="isolated",
        initial_cash=20_000,
        allocations=[
            dict(project_id="example", strategy_key="ok1", capital=8_000),
            dict(project_id="example", strategy_key="bad", capital=12_000),
        ],
    )
    with closing(connect()) as store:
        s_ok1 = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 0.20},
            profile="runtime",
            strategy_key="ok1",
            source_sha256="6" * 64,
            revision=1,
        )
        s_bad = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 0.50},
            profile="runtime",
            strategy_key="bad",
            source_sha256="8" * 64,
            revision=1,
        )
    post(
        client,
        "accounts",
        account_id="cashcap",
        initial_cash=11_500,
        allocations=[
            dict(project_id="example", strategy_key="rich", capital=10_000),
            dict(project_id="example", strategy_key="poor", capital=1_500),
        ],
    )
    with closing(connect()) as store:
        s_rich = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 0.90},
            profile="runtime",
            strategy_key="rich",
            source_sha256="a" * 64,
            revision=1,
        )
        s_poor = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 1.00},
            profile="runtime",
            strategy_key="poor",
            source_sha256="b" * 64,
            revision=1,
        )

    # Blocked sleeve is rejected and does not block ok1.
    preview_iso = post(client, "rebalance/preview", account_id="isolated", signal_ids=[s_ok1, s_bad])
    assert preview_iso["risk_status"] == "partial_block"
    assert preview_iso["allowed"] is False
    rec_iso = post(
        client,
        "rebalance/execute",
        account_id="isolated",
        signal_ids=[s_ok1, s_bad],
        confirm=True,
        preview_id=preview_iso["preview_id"],
    )
    iso_orders = {o["sleeve"]: o for o in rec_iso["orders"]}
    assert iso_orders[sleeve_id("example", "bad")]["status"] == "rejected"
    assert iso_orders[sleeve_id("example", "bad")]["reason"] == "max_weight"
    assert iso_orders[sleeve_id("example", "ok1")]["fill_quantity"] == 100
    assert rec_iso["reconciliation"]["balanced"] is True

    # Cash-constrained sleeve caps itself and preserves non-negative cash for every sleeve.
    monkeypatch.setattr(paper_service, "max_weight", lambda conn, project: 1.0)
    preview_cc = post(client, "rebalance/preview", account_id="cashcap", signal_ids=[s_rich, s_poor])
    rec_cc = post(
        client,
        "rebalance/execute",
        account_id="cashcap",
        signal_ids=[s_rich, s_poor],
        confirm=True,
        preview_id=preview_cc["preview_id"],
    )
    assert rec_cc["reconciliation"]["balanced"] is True
    for book in rec_cc["reconciliation"]["sleeves"].values():
        assert book["cash"] >= -1e-9
    cc_orders = {o["sleeve"]: o for o in rec_cc["orders"]}
    assert cc_orders[sleeve_id("example", "poor")]["fill_quantity"] == 100
    assert cc_orders[sleeve_id("example", "rich")]["fill_quantity"] == 900


def test_coordinated_rebalance_stale_preview_and_crash_rollback(desk, monkeypatch):
    client, connect, market, _ = desk
    post(
        client,
        "accounts",
        account_id="atomic",
        initial_cash=200_000,
        allocations=[
            dict(project_id="example", strategy_key="value", capital=80_000),
            dict(project_id="example", strategy_key="trend", capital=120_000),
        ],
    )
    with closing(connect()) as store:
        s_value = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 0.10},
            profile="runtime",
            strategy_key="value",
            source_sha256="1" * 64,
            revision=1,
        )
        s_trend = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 0.05},
            profile="runtime",
            strategy_key="trend",
            source_sha256="2" * 64,
            revision=1,
        )

    old_preview = post(
        client, "rebalance/preview", account_id="atomic", signal_ids=[s_value, s_trend]
    )
    market.row.update(raw_close=10.5, close=10.5)
    stale = client.post(
        "/api/paper/rebalance/execute",
        json={
            "account_id": "atomic",
            "signal_ids": [s_value, s_trend],
            "confirm": True,
            "preview_id": old_preview["preview_id"],
        },
    )
    assert stale.status_code == 409
    market.row.update(raw_close=10.0, close=10.0)

    # Simulate crash after fills write but before receipt commit.
    real_dumps = paper_service.json.dumps

    def crash_on_receipt(obj, *args, **kwargs):
        if isinstance(obj, dict) and "request_key" in obj:
            raise RuntimeError("simulated crash before receipt commit")
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(paper_service.json, "dumps", crash_on_receipt)
    with pytest.raises(RuntimeError, match="simulated crash before receipt commit"):
        paper_service.run_paper(
            account_id="atomic",
            signal_ids=[s_value, s_trend],
            confirm=True,
            execute=True,
            preview_id=old_preview["preview_id"],
        )
    monkeypatch.setattr(paper_service.json, "dumps", real_dumps)

    with closing(connect()) as store, store.paper_transaction(read_only=True) as conn:
        cash = conn.execute("SELECT cash FROM paper_accounts WHERE id='atomic'").fetchone()[0]
        assert cash == 200_000
        for table in ("orders", "paper_fills", "paper_positions", "paper_receipts", "paper_nav"):
            assert (
                conn.execute(f"SELECT count(*) FROM {table} WHERE account_id='atomic'").fetchone()[0]
                == 0
            )
        assert (
            conn.execute(
                "SELECT count(*) FROM paper_allocations WHERE account_id='atomic'"
            ).fetchone()[0]
            == 2
        )

    receipt = post(
        client,
        "rebalance/execute",
        account_id="atomic",
        signal_ids=[s_value, s_trend],
        confirm=True,
        preview_id=old_preview["preview_id"],
    )
    assert receipt["reconciliation"]["balanced"] is True
    assert len(receipt["fill_ids"]) == 2
    assert receipt["account"]["cash"] == pytest.approx(189_991.7377223398)


def test_cross_mode_rebalance_blocks_double_execution(desk):
    client, connect, _, _ = desk
    post(
        client,
        "accounts",
        account_id="acc_port",
        initial_cash=30_000,
        allocations=[
            dict(project_id="example", strategy_key=k, capital=10_000) for k in ("s1", "s2", "s3")
        ],
    )
    with closing(connect()) as store:
        sigs = {
            k: store.save_signal(
                "example",
                "2025-01-02",
                {SYMBOL: 0.10},
                profile="runtime",
                strategy_key=k,
                source_sha256="c" * 64,
                revision=1,
            )
            for k in ("s1", "s2", "s3")
        }

    p_pair = post(
        client, "rebalance/preview", account_id="acc_port", signal_ids=[sigs["s1"], sigs["s2"]]
    )
    first = post(
        client,
        "rebalance/execute",
        account_id="acc_port",
        signal_ids=[sigs["s1"], sigs["s2"]],
        confirm=True,
        preview_id=p_pair["preview_id"],
    )
    # Reversed-order retry replays the stored receipt cleanly.
    retry = post(
        client,
        "rebalance/execute",
        account_id="acc_port",
        signal_ids=[sigs["s2"], sigs["s1"]],
        confirm=True,
        idempotency_key="reversed-retry",
    )
    assert retry == first

    # Single rebalance on already-settled s1 is rejected with 409.
    p_single = post(client, "rebalance/preview", account_id="acc_port", signal_id=sigs["s1"])
    r_single = client.post(
        "/api/paper/rebalance/execute",
        json={
            "account_id": "acc_port",
            "signal_id": sigs["s1"],
            "confirm": True,
            "preview_id": p_single["preview_id"],
        },
    )
    assert r_single.status_code == 409

    # Overlapping portfolio batch [s1, s3] is also rejected with 409.
    p_overlap = post(
        client, "rebalance/preview", account_id="acc_port", signal_ids=[sigs["s1"], sigs["s3"]]
    )
    r_overlap = client.post(
        "/api/paper/rebalance/execute",
        json={
            "account_id": "acc_port",
            "signal_ids": [sigs["s1"], sigs["s3"]],
            "confirm": True,
            "preview_id": p_overlap["preview_id"],
        },
    )
    assert r_overlap.status_code == 409

    # Manual order linked to s1 remains allowed.
    manual = post(
        client,
        "orders",
        account_id="acc_port",
        signal_id=sigs["s1"],
        symbol=SYMBOL,
        action="buy",
        quantity=100,
        idempotency_key="manual-followup",
    )
    assert manual["status"] == "filled"
    assert client.get("/api/paper/reconciliation", params={"account_id": "acc_port"}).json()[
        "balanced"
    ]

    # Reverse direction: single s1 first, then coordinated [s1, s2] -> 409.
    post(
        client,
        "accounts",
        account_id="acc_single",
        initial_cash=20_000,
        allocations=[
            dict(project_id="example", strategy_key="s1", capital=10_000),
            dict(project_id="example", strategy_key="s2", capital=10_000),
        ],
    )
    settle(client, account_id="acc_single", signal_id=sigs["s1"])
    p_batch = post(
        client, "rebalance/preview", account_id="acc_single", signal_ids=[sigs["s1"], sigs["s2"]]
    )
    r_batch = client.post(
        "/api/paper/rebalance/execute",
        json={
            "account_id": "acc_single",
            "signal_ids": [sigs["s1"], sigs["s2"]],
            "confirm": True,
            "preview_id": p_batch["preview_id"],
        },
    )
    assert r_batch.status_code == 409


def test_coordinated_mixed_buy_sell_cash_shortfall_and_limit_up_attribution(desk, monkeypatch):
    sym2 = "600001.SH"

    class TwoSymbolMarket:
        def __init__(self):
            self.date = SESSION
            self.limit_up_sym1 = False
            self.suspend_sym2 = False

        def get_latest_date(self):
            return self.date

        def get_bars(self, *args, **kwargs):
            px1 = 11.0 if self.limit_up_sym1 else 10.0
            return pd.DataFrame(
                [
                    dict(
                        symbol=SYMBOL,
                        date=self.date,
                        raw_close=px1,
                        close=px1,
                        volume=10000.0,
                        amount=10000.0 * px1,
                        limit_up=11.0,
                        limit_down=9.0,
                    ),
                    dict(
                        symbol=sym2,
                        date=self.date,
                        raw_close=10.0,
                        close=10.0,
                        volume=10000.0,
                        amount=100000.0,
                        limit_up=11.0,
                        limit_down=9.0,
                    ),
                ]
            )

        def get_market_state(self, *args, **kwargs):
            return pd.DataFrame(
                [
                    dict(symbol=SYMBOL, date=self.date, is_suspended=False),
                    dict(symbol=sym2, date=self.date, is_suspended=self.suspend_sym2),
                ]
            )

    market = TwoSymbolMarket()
    monkeypatch.setattr(paper_service, "_engine", lambda profile: market)
    client, connect, _, _ = desk

    # Case A: cash-short buyer + seller on SYMBOL (buyer holds suspended sym2 worth 6,000 + ~4,000 cash).
    post(
        client,
        "accounts",
        account_id="mix_cash",
        initial_cash=20_020,
        allocations=[
            dict(project_id="example", strategy_key="seller", capital=10_010),
            dict(project_id="example", strategy_key="buyer", capital=10_010),
        ],
    )
    with closing(connect()) as store:
        s_init_sell = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 1.0},
            profile="runtime",
            strategy_key="seller",
            source_sha256="1" * 64,
            revision=1,
        )
        s_init_buy = store.save_signal(
            "example",
            "2025-01-02",
            {sym2: 0.60},
            profile="runtime",
            strategy_key="buyer",
            source_sha256="2" * 64,
            revision=1,
        )
    b1 = settle(client, account_id="mix_cash", signal_id=s_init_sell)
    b2 = settle(client, account_id="mix_cash", signal_id=s_init_buy)
    assert b1["orders"][0]["fill_quantity"] == 1000
    assert b2["orders"][0]["fill_quantity"] == 600

    market.date = "2025-01-06"
    market.suspend_sym2 = True
    with closing(connect()) as store:
        s_exit = store.save_signal(
            "example",
            "2025-01-03",
            {SYMBOL: 0.0},
            profile="runtime",
            strategy_key="seller",
            source_sha256="3" * 64,
            revision=2,
        )
        # Buyer still holds 600 sym2 (suspended -> unsold) and targets 100% in SYMBOL.
        s_want_all_sym1 = store.save_signal(
            "example",
            "2025-01-03",
            {SYMBOL: 1.0},
            profile="runtime",
            strategy_key="buyer",
            source_sha256="5" * 64,
            revision=3,
        )
    prev_a = post(
        client, "rebalance/preview", account_id="mix_cash", signal_ids=[s_exit, s_want_all_sym1]
    )
    rec_a = post(
        client,
        "rebalance/execute",
        account_id="mix_cash",
        signal_ids=[s_exit, s_want_all_sym1],
        confirm=True,
        preview_id=prev_a["preview_id"],
    )
    assert rec_a["reconciliation"]["balanced"] is True
    net_a = next(n for n in rec_a["net_orders"] if n["symbol"] == SYMBOL)
    assert net_a["internal_crossed_quantity"] == 400
    assert net_a["external_side"] == "sell"
    assert net_a["external_fill_quantity"] == 600
    orders_a = {o["sleeve"]: o for o in rec_a["orders"] if o["symbol"] == SYMBOL}
    seller_o = orders_a[sleeve_id("example", "seller")]
    buyer_o = orders_a[sleeve_id("example", "buyer")]
    assert (seller_o["fill_quantity"], seller_o["status"]) == (1000, "filled")
    assert buyer_o["fill_quantity"] == 400
    assert buyer_o["status"] == "partial"
    assert buyer_o["reason"] == "insufficient_cash"
    assert buyer_o["unfilled_quantity_by_reason"]["insufficient_cash"] == pytest.approx(600.0)

    # Case B: mixed sell & buy on a limit_up session (buy_block="limit_up", sell_block=None).
    market.date = SESSION
    market.suspend_sym2 = False
    market.limit_up_sym1 = False
    post(
        client,
        "accounts",
        account_id="mix_limit",
        initial_cash=15_000,
        allocations=[
            dict(project_id="example", strategy_key="seller", capital=6_000),
            dict(project_id="example", strategy_key="buyer", capital=9_000),
        ],
    )
    with closing(connect()) as store:
        s_seed = store.save_signal(
            "example",
            "2025-01-02",
            {SYMBOL: 0.90},
            profile="runtime",
            strategy_key="seller",
            source_sha256="6" * 64,
            revision=1,
        )
    seeded = settle(client, account_id="mix_limit", signal_id=s_seed)
    assert seeded["orders"][0]["fill_quantity"] == 500

    market.date = "2025-01-06"
    market.limit_up_sym1 = True
    with closing(connect()) as store:
        s_sell_up = store.save_signal(
            "example",
            "2025-01-03",
            {SYMBOL: 0.0},
            profile="runtime",
            strategy_key="seller",
            source_sha256="7" * 64,
            revision=2,
        )
        s_buy_up = store.save_signal(
            "example",
            "2025-01-03",
            {SYMBOL: 0.50},
            profile="runtime",
            strategy_key="buyer",
            source_sha256="8" * 64,
            revision=1,
        )
    prev_b = post(
        client, "rebalance/preview", account_id="mix_limit", signal_ids=[s_sell_up, s_buy_up]
    )
    rec_b = post(
        client,
        "rebalance/execute",
        account_id="mix_limit",
        signal_ids=[s_sell_up, s_buy_up],
        confirm=True,
        preview_id=prev_b["preview_id"],
    )
    assert rec_b["reconciliation"]["balanced"] is True
    net_b = rec_b["net_orders"][0]
    assert net_b["internal_crossed_quantity"] == 0
    assert net_b["external_side"] == "sell"
    assert net_b["external_fill_quantity"] == 500
    orders_b = {o["sleeve"]: o for o in rec_b["orders"]}
    assert orders_b[sleeve_id("example", "seller")]["status"] == "filled"
    assert orders_b[sleeve_id("example", "seller")]["fill_quantity"] == 500
    buy_up_o = orders_b[sleeve_id("example", "buyer")]
    assert buy_up_o["status"] == "rejected"
    assert buy_up_o["reason"] == "limit_up"
    assert buy_up_o["fill_quantity"] == 0
    assert buy_up_o["unfilled_quantity_by_reason"] == {"limit_up": pytest.approx(4500.0 / 11.0)}


class _MultiStockMarket:
    def __init__(self, sessions: dict[str, list[dict]], suspended: dict[str, set[str]]):
        self.sessions = sessions
        self.suspended = suspended
        self.date = sorted(sessions)[0]

    def get_latest_date(self):
        return self.date

    def get_bars(self, symbols, *args, **kwargs):
        wanted = set(symbols)
        rows = [
            {**row, "date": self.date}
            for row in self.sessions[self.date]
            if row["symbol"] in wanted
        ]
        return pd.DataFrame(rows)

    def get_market_state(self, symbols, *args, **kwargs):
        wanted = set(symbols)
        blocked = self.suspended.get(self.date, set())
        rows = [
            dict(symbol=sym, date=self.date, is_suspended=sym in blocked)
            for sym in sorted(wanted)
        ]
        return pd.DataFrame(rows)


def test_realistic_multiday_ashare_multi_strategy_lifecycle(desk, monkeypatch):
    client, connect, _, _ = desk
    day1, day2 = "2025-01-03", "2025-01-06"
    market = _MultiStockMarket(
        sessions={
            day1: [
                dict(
                    symbol="600519.SH", raw_close=1500.0, close=1500.0, volume=250_000.0,
                    amount=375_000_000.0, limit_up=1650.0, limit_down=1350.0,
                ),
                dict(
                    symbol="600036.SH", raw_close=35.0, close=35.0, volume=40_000_000.0,
                    amount=1_400_000_000.0, limit_up=38.5, limit_down=31.5,
                ),
                dict(
                    symbol="000001.SZ", raw_close=11.0, close=11.0, volume=50_000_000.0,
                    amount=550_000_000.0, limit_up=12.1, limit_down=9.9,
                ),
                dict(
                    symbol="601318.SH", raw_close=45.0, close=45.0, volume=30_000_000.0,
                    amount=1_350_000_000.0, limit_up=49.5, limit_down=40.5,
                ),
                dict(
                    symbol="600104.SH", raw_close=18.0, close=18.0, volume=400_000.0,
                    amount=7_200_000.0, limit_up=19.8, limit_down=16.2,
                ),
            ],
            day2: [
                dict(
                    symbol="600519.SH", raw_close=1530.0, close=1530.0, volume=260_000.0,
                    amount=397_800_000.0, limit_up=1650.0, limit_down=1350.0,
                ),
                dict(
                    symbol="600036.SH", raw_close=34.475, close=34.475, volume=40_000_000.0,
                    amount=1_379_000_000.0, limit_up=38.5, limit_down=31.5,
                ),
                dict(
                    symbol="000001.SZ", raw_close=11.33, close=11.33, volume=50_000_000.0,
                    amount=566_500_000.0, limit_up=12.1, limit_down=9.9,
                ),
                dict(
                    symbol="601318.SH", raw_close=45.0, close=45.0, volume=0.0,
                    amount=0.0, limit_up=49.5, limit_down=40.5,
                ),
                dict(
                    symbol="600104.SH", raw_close=16.2, close=16.2, volume=400_000.0,
                    amount=6_480_000.0, limit_up=19.8, limit_down=16.2,
                ),
            ],
        },
        suspended={day2: {"601318.SH"}},
    )
    monkeypatch.setattr(paper_service, "_engine", lambda profile: market)
    monkeypatch.setattr(paper_service, "max_weight", lambda conn, project: 0.25)

    post(
        client,
        "accounts",
        account_id="inst_lifecycle",
        initial_cash=10_000_000,
        allocations=[
            dict(project_id="example", strategy_key="value", capital=4_000_000),
            dict(project_id="example", strategy_key="momentum", capital=4_000_000),
            dict(project_id="example", strategy_key="mean_reversion", capital=2_000_000),
        ],
    )
    with closing(connect()) as store:
        d1_signals = [
            store.save_signal(
                "example", "2025-01-02",
                {"600519.SH": 0.25, "600036.SH": 0.25, "600104.SH": 0.20},
                profile="runtime", strategy_key="value", source_sha256="1" * 64, revision=1,
            ),
            store.save_signal(
                "example", "2025-01-02",
                {"601318.SH": 0.25, "000001.SZ": 0.25, "600104.SH": 0.15},
                profile="runtime", strategy_key="momentum", source_sha256="2" * 64, revision=1,
            ),
            store.save_signal(
                "example", "2025-01-02",
                {"600036.SH": 0.15, "000001.SZ": 0.15},
                profile="runtime", strategy_key="mean_reversion", source_sha256="3" * 64, revision=1,
            ),
        ]

    prev1 = post(client, "rebalance/preview", account_id="inst_lifecycle", signal_ids=d1_signals)
    rec1 = post(
        client,
        "rebalance/execute",
        account_id="inst_lifecycle",
        signal_ids=d1_signals,
        confirm=True,
        preview_id=prev1["preview_id"],
    )
    assert rec1["reconciliation"]["balanced"] is True
    assert rec1["turnover"] == pytest.approx(rec1["external_turnover"])
    assert rec1["external_turnover"] == pytest.approx(rec1["gross_turnover"])
    for book in rec1["reconciliation"]["sleeves"].values():
        assert book["cash"] >= -1e-9

    # High-ticket Moutai rounds down to 6 whole lots (600 shares = 900,000 CNY).
    val_moutai = next(
        o for o in rec1["orders"]
        if o["sleeve"] == sleeve_id("example", "value") and o["symbol"] == "600519.SH"
    )
    assert val_moutai["fill_quantity"] == 600
    assert val_moutai["status"] == "partial"
    assert val_moutai["reason"] == "whole_lot"

    # Crowded mid-cap 600104.SH hits 10% cap (40,000 shares) and splits via Largest Remainder.
    net_auto1 = next(n for n in rec1["net_orders"] if n["symbol"] == "600104.SH")
    assert net_auto1["external_fill_quantity"] == 40_000
    assert net_auto1["external_reason"] == "capacity"
    auto_orders = {o["sleeve"]: o for o in rec1["orders"] if o["symbol"] == "600104.SH"}
    assert auto_orders[sleeve_id("example", "value")]["fill_quantity"] == 22_900
    assert auto_orders[sleeve_id("example", "momentum")]["fill_quantity"] == 17_100
    assert (
        auto_orders[sleeve_id("example", "value")]["total_cost"]
        + auto_orders[sleeve_id("example", "momentum")]["total_cost"]
        == pytest.approx(net_auto1["external_total_cost"])
    )

    # Day 2: internal cross on 600036.SH, suspended exit on 601318.SH, limit-down on 600104.SH.
    market.date = day2
    with closing(connect()) as store:
        d2_signals = [
            store.save_signal(
                "example", day1,
                {"600519.SH": 0.25, "600036.SH": 0.10, "600104.SH": 0.20},
                profile="runtime", strategy_key="value", source_sha256="4" * 64, revision=2,
            ),
            store.save_signal(
                "example", day1,
                {"601318.SH": 0.0, "600104.SH": 0.0, "000001.SZ": 0.25},
                profile="runtime", strategy_key="momentum", source_sha256="5" * 64, revision=2,
            ),
            store.save_signal(
                "example", day1,
                {"600036.SH": 0.25, "000001.SZ": 0.15},
                profile="runtime", strategy_key="mean_reversion", source_sha256="6" * 64, revision=2,
            ),
        ]

    prev2 = post(client, "rebalance/preview", account_id="inst_lifecycle", signal_ids=d2_signals)
    rec2 = post(
        client,
        "rebalance/execute",
        account_id="inst_lifecycle",
        signal_ids=d2_signals,
        confirm=True,
        preview_id=prev2["preview_id"],
    )
    assert rec2["reconciliation"]["balanced"] is True
    for book in rec2["reconciliation"]["sleeves"].values():
        assert book["cash"] >= -1e-9

    net_cmb = next(n for n in rec2["net_orders"] if n["symbol"] == "600036.SH")
    assert net_cmb["internal_crossed_quantity"] > 0
    assert net_cmb["external_total_cost"] == pytest.approx(
        sum(o["total_cost"] for o in rec2["orders"] if o["symbol"] == "600036.SH")
    )
    assert rec2["external_turnover"] < rec2["gross_turnover"]
    assert rec2["turnover"] == pytest.approx(rec2["external_turnover"])

    mom_orders = {
        o["symbol"]: o for o in rec2["orders"] if o["sleeve"] == sleeve_id("example", "momentum")
    }
    assert mom_orders["601318.SH"]["status"] == "rejected"
    assert mom_orders["601318.SH"]["reason"] == "suspension"
    assert mom_orders["600104.SH"]["status"] == "rejected"
    assert mom_orders["600104.SH"]["reason"] == "limit_down"

    # Equity is strictly conserved net of transaction costs (report["account"] is post-settlement).
    reconciled_equity = sum(
        book["equity"] for book in rec2["reconciliation"]["sleeves"].values()
    )
    assert rec2["opening_equity"] - rec2["total_cost"] == pytest.approx(reconciled_equity)
    assert rec2["closing_equity"] == pytest.approx(reconciled_equity)
    assert rec2["account"]["equity"] == pytest.approx(reconciled_equity)


def test_realistic_same_day_t_plus_1_and_intraday_shared_cap_carryover(desk, monkeypatch):
    client, connect, _, _ = desk
    day1, day2 = "2025-01-03", "2025-01-06"
    bars = [
        dict(
            symbol="600104.SH", raw_close=20.0, close=20.0, volume=300_000.0,
            amount=6_000_000.0, limit_up=22.0, limit_down=18.0,
        ),
        dict(
            symbol="600036.SH", raw_close=35.0, close=35.0, volume=20_000_000.0,
            amount=700_000_000.0, limit_up=38.5, limit_down=31.5,
        ),
    ]
    market = _MultiStockMarket(sessions={day1: bars, day2: bars}, suspended={})
    monkeypatch.setattr(paper_service, "_engine", lambda profile: market)
    monkeypatch.setattr(paper_service, "max_weight", lambda conn, project: 0.25)

    post(
        client,
        "accounts",
        account_id="intraday_t1",
        initial_cash=5_000_000,
        allocations=[
            dict(project_id="example", strategy_key="value", capital=2_000_000),
            dict(project_id="example", strategy_key="trend", capital=2_000_000),
            dict(project_id="example", strategy_key="alpha", capital=1_000_000),
        ],
    )
    with closing(connect()) as store:
        s_d1_trend = store.save_signal(
            "example", "2025-01-02", {"600104.SH": 0.05},
            profile="runtime", strategy_key="trend", source_sha256="1" * 64, revision=1,
        )
        s_d1_value = store.save_signal(
            "example", "2025-01-02", {"600036.SH": 0.20},
            profile="runtime", strategy_key="value", source_sha256="2" * 64, revision=1,
        )
    rec_d1 = settle(client, account_id="intraday_t1", signal_ids=[s_d1_value, s_d1_trend])
    assert rec_d1["reconciliation"]["balanced"] is True
    d1_orders = {(o["sleeve"], o["symbol"]): o for o in rec_d1["orders"]}
    assert d1_orders[(sleeve_id("example", "trend"), "600104.SH")]["fill_quantity"] == 5_000
    assert d1_orders[(sleeve_id("example", "value"), "600036.SH")]["fill_quantity"] == 11_400

    # Day 2, Wave 1: value buys 15,000 + trend buys 5,000 on 600104.SH (20,000 of 30,000 cap).
    # Simultaneously, value sells ~5,700 600036.SH while trend buys ~5,700 600036.SH internally.
    market.date = day2
    with closing(connect()) as store:
        s_w1_val = store.save_signal(
            "example", day1, {"600104.SH": 0.15, "600036.SH": 0.10},
            profile="runtime", strategy_key="value", source_sha256="3" * 64, revision=2,
        )
        s_w1_trend = store.save_signal(
            "example", day1, {"600104.SH": 0.10, "600036.SH": 0.10},
            profile="runtime", strategy_key="trend", source_sha256="4" * 64, revision=2,
        )
    rec_w1 = settle(client, account_id="intraday_t1", signal_ids=[s_w1_val, s_w1_trend])
    assert rec_w1["reconciliation"]["balanced"] is True
    w1_net = {n["symbol"]: n for n in rec_w1["net_orders"]}
    assert w1_net["600104.SH"]["external_fill_quantity"] == 19_800
    assert w1_net["600036.SH"]["internal_crossed_quantity"] == 5_600
    cmb_ext_w1 = w1_net["600036.SH"]["external_fill_quantity"]
    w1_auto = {o["sleeve"]: o for o in rec_w1["orders"] if o["symbol"] == "600104.SH"}
    val_w1_qty = w1_auto[sleeve_id("example", "value")]["fill_quantity"]
    trend_w1_qty = w1_auto[sleeve_id("example", "trend")]["fill_quantity"]
    assert (val_w1_qty, trend_w1_qty) == (14_900, 4_900)

    # Day 2, Wave 2: value & trend try to exit 600104.SH on the same session.
    with closing(connect()) as store:
        s_w2_val = store.save_signal(
            "example", day1, {"600104.SH": 0.0, "600036.SH": 0.10},
            profile="runtime", strategy_key="value", source_sha256="5" * 64, revision=3,
        )
        s_w2_trend = store.save_signal(
            "example", day1, {"600104.SH": 0.0, "600036.SH": 0.10},
            profile="runtime", strategy_key="trend", source_sha256="6" * 64, revision=3,
        )
    rec_w2 = settle(client, account_id="intraday_t1", signal_ids=[s_w2_val, s_w2_trend])
    assert rec_w2["reconciliation"]["balanced"] is True
    # Internal cross from Wave 1 must NOT inflate session_volume_already_used.
    assert rec_w2["session_volume_already_used"].get("600036.SH", 0.0) == pytest.approx(cmb_ext_w1)
    assert rec_w2["session_volume_already_used"]["600104.SH"] == pytest.approx(19_800.0)
    w2_orders = {o["sleeve"]: o for o in rec_w2["orders"] if o["symbol"] == "600104.SH"}
    val_exit = w2_orders[sleeve_id("example", "value")]
    trend_exit = w2_orders[sleeve_id("example", "trend")]
    assert (val_exit["fill_quantity"], val_exit["reason"]) == (0, "insufficient_position")
    assert trend_exit["fill_quantity"] == 5_000
    assert trend_exit["status"] == "partial"
    assert trend_exit["unfilled_quantity_by_reason"]["insufficient_position"] == pytest.approx(
        4_900.0
    )

    # Day 2, Wave 3: alpha wants 12,500 shares of 600104.SH but only 5,200 of the 30,000 cap remain.
    with closing(connect()) as store:
        s_w3_alpha = store.save_signal(
            "example", day1, {"600104.SH": 0.25},
            profile="runtime", strategy_key="alpha", source_sha256="7" * 64, revision=1,
        )
    rec_w3 = settle(client, account_id="intraday_t1", signal_id=s_w3_alpha)
    assert rec_w3["reconciliation"]["balanced"] is True
    assert rec_w3["session_volume_already_used"]["600104.SH"] == pytest.approx(24_800.0)
    alpha_order = rec_w3["orders"][0]
    assert alpha_order["fill_quantity"] == 5_200
    assert alpha_order["status"] == "partial"
    assert alpha_order["reason"] == "capacity"
    assert alpha_order["unfilled_quantity_by_reason"]["capacity"] == pytest.approx(7_300.0)
    for book in rec_w3["reconciliation"]["sleeves"].values():
        assert book["cash"] >= -1e-9

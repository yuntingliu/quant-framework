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

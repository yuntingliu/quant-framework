"""Stress, concurrency, fuzzing, and boundary tests for paper trading settlement."""

from __future__ import annotations

import math
import random
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, timedelta

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from alphalab import ResultStore
from alphalab.execution.ledger import sleeve_id
from alphalab.execution.settlement import RULES, _order_costs, coordinated_plan
from apps.api.routers import paper
from apps.api.services import paper_service, result_service


class _StressMarket:
    def __init__(self, rows: list[dict], session_date: str, suspended: set[str] | None = None):
        self.rows = rows
        self.date = session_date
        self.suspended = suspended or set()

    def get_latest_date(self):
        return self.date

    def get_bars(self, symbols, *args, **kwargs):
        wanted = set(symbols)
        matched = [{**row, "date": self.date} for row in self.rows if row["symbol"] in wanted]
        return pd.DataFrame(matched)

    def get_market_state(self, symbols, *args, **kwargs):
        wanted = set(symbols)
        return pd.DataFrame(
            [
                {"symbol": sym, "date": self.date, "is_suspended": sym in self.suspended}
                for sym in sorted(wanted)
            ]
        )


def _make_symbols(count: int) -> list[str]:
    symbols: list[str] = []
    for idx in range(count):
        if idx % 2 == 0:
            symbols.append(f"600{idx + 100:03d}.SH")
        else:
            symbols.append(f"000{idx + 100:03d}.SZ")
    return symbols


def _make_desk(tmp_path, monkeypatch, market: _StressMarket, *, max_weight: float = 0.25):
    db = tmp_path / "stress.db"

    def connect():
        return ResultStore(db)

    monkeypatch.setattr(paper_service, "_engine", lambda profile: market)
    monkeypatch.setattr(paper_service, "max_weight", lambda conn, project: max_weight)
    for module in (paper, paper_service, result_service):
        monkeypatch.setattr(module, "ResultStore", connect)
    app = FastAPI()
    app.include_router(paper.router)
    with closing(connect()) as store:
        store.ensure_backtest_subject("stress", "stress")
    return TestClient(app), connect


def _post(client: TestClient, endpoint: str, **body) -> dict:
    response = client.post("/api/paper/" + endpoint, json=body)
    assert response.is_success, response.text
    return response.json()


def _assert_receipt_invariants(receipt: dict, rows_by_sym: dict[str, dict]) -> None:
    recon = receipt["reconciliation"]
    assert recon["balanced"] is True
    assert abs(recon["cash_difference"]) < 1e-6
    assert not recon["holding_differences"]
    assert not recon["order_mismatches"]

    reconciled_equity = 0.0
    for book in recon["sleeves"].values():
        assert book["cash"] >= -1e-7
        for qty in book["holdings"].values():
            assert qty >= -1e-9
        reconciled_equity += book["equity"]

    assert receipt["opening_equity"] - receipt["total_cost"] == pytest.approx(
        receipt["closing_equity"], abs=1e-4
    )
    assert receipt["closing_equity"] == pytest.approx(reconciled_equity, abs=1e-4)
    assert receipt["account"]["equity"] == pytest.approx(reconciled_equity, abs=1e-4)
    assert receipt["external_turnover"] <= receipt["gross_turnover"] + 1e-12

    for net in receipt["net_orders"]:
        row = rows_by_sym[net["symbol"]]
        cap = math.floor(min(row["volume"], row["amount"] / row["raw_close"]) * 0.10)
        assert net["external_fill_quantity"] <= cap

    for order in receipt["orders"]:
        fill = order["fill_quantity"]
        assert fill == order["internal_fill_quantity"] + order["external_fill_quantity"]
        assert fill % 100 == 0
        missed = sum(order["unfilled_quantity_by_reason"].values())
        assert fill + missed == pytest.approx(order["quantity"], abs=1e-6)


def test_stress_high_scale_multi_strategy_portfolio_latency_and_conservation(
    tmp_path, monkeypatch
):
    symbols = _make_symbols(50)
    rng = random.Random(42)

    def build_rows(prices: dict[str, float], *, day2: bool) -> list[dict]:
        rows: list[dict] = []
        for idx, sym in enumerate(symbols):
            px = prices[sym]
            lim_up = round(px * 1.10, 2)
            lim_down = round(px * 0.90, 2)
            vol = 400_000.0 if idx < 10 else 25_000_000.0
            if day2 and idx in (2, 3):
                rows.append(
                    dict(
                        symbol=sym, raw_close=px, close=px, volume=0.0,
                        amount=0.0, limit_up=lim_up, limit_down=lim_down,
                    )
                )
                continue
            if day2 and idx in (4, 5):
                lim_up = px
            if day2 and idx in (6, 7):
                lim_down = px
            rows.append(
                dict(
                    symbol=sym,
                    raw_close=px,
                    close=px,
                    volume=vol,
                    amount=vol * px,
                    limit_up=lim_up,
                    limit_down=lim_down,
                )
            )
        return rows

    base_prices = {sym: round(rng.uniform(5.0, 80.0), 2) for sym in symbols}
    base_prices[symbols[0]] = 1800.0
    base_prices[symbols[1]] = 2.50

    market = _StressMarket(build_rows(base_prices, day2=False), "2025-01-03")
    client, connect = _make_desk(tmp_path, monkeypatch, market, max_weight=0.25)

    n_strategies = 20
    per_sleeve_cash = 25_000_000
    _post(
        client,
        "accounts",
        account_id="scale20",
        initial_cash=n_strategies * per_sleeve_cash,
        allocations=[
            dict(project_id="stress", strategy_key=f"s{i:02d}", capital=per_sleeve_cash)
            for i in range(n_strategies)
        ],
    )

    with closing(connect()) as store:
        d1_signals = []
        for i in range(n_strategies):
            picked = rng.sample(symbols, 10)
            targets = {sym: 0.08 for sym in picked}
            d1_signals.append(
                store.save_signal(
                    "stress", "2025-01-02", targets,
                    profile="runtime", strategy_key=f"s{i:02d}",
                    source_sha256=f"{i:02x}" * 32, revision=1,
                )
            )

    prev1 = _post(client, "rebalance/preview", account_id="scale20", signal_ids=d1_signals)
    rec1 = _post(
        client, "rebalance/execute", account_id="scale20", signal_ids=d1_signals,
        confirm=True, preview_id=prev1["preview_id"],
    )
    _assert_receipt_invariants(rec1, {r["symbol"]: r for r in market.rows})

    # Day 2: 20 strategies x 50 symbols rebalance with suspensions, limit-up/down, thin caps.
    day2_prices = {sym: round(px * rng.uniform(0.95, 1.05), 2) for sym, px in base_prices.items()}
    market.date = "2025-01-06"
    market.rows = build_rows(day2_prices, day2=True)
    market.suspended = {symbols[2], symbols[3]}
    with closing(connect()) as store:
        d2_signals = []
        for i in range(n_strategies):
            weights = {sym: round(rng.uniform(0.0, 0.03), 4) for sym in symbols[:30]}
            total = sum(weights.values())
            if total > 0.95:
                weights = {s: round(w * 0.95 / total, 4) for s, w in weights.items()}
            d2_signals.append(
                store.save_signal(
                    "stress", "2025-01-03", weights,
                    profile="runtime", strategy_key=f"s{i:02d}",
                    source_sha256=f"{i + 100:02x}" * 32, revision=2,
                )
            )

    t0 = time.perf_counter()
    prev2 = _post(client, "rebalance/preview", account_id="scale20", signal_ids=d2_signals)
    rec2 = _post(
        client, "rebalance/execute", account_id="scale20", signal_ids=d2_signals,
        confirm=True, preview_id=prev2["preview_id"],
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 5.0, f"20x50 coordinated rebalance took {elapsed:.3f}s"
    _assert_receipt_invariants(rec2, {r["symbol"]: r for r in market.rows})

    # Permuted retry must return the exact cached receipt.
    retry = _post(
        client, "rebalance/execute", account_id="scale20",
        signal_ids=list(reversed(d2_signals)),
        confirm=True, preview_id=prev2["preview_id"],
    )
    assert retry == rec2


def test_stress_huge_capital_buy_cash_convergence_speed():
    symbol = "600000.SH"
    price = 5.0
    volume = 1e11
    sleeve_cash = 2_000_000_000.0
    quote = {
        "price": price,
        "volume": volume,
        "amount": volume * price,
        "buy_block": None,
        "sell_block": None,
        "limit_up": 5.5,
        "limit_down": 4.5,
    }
    plans = [
        {
            "sleeve": f"s{i}",
            "signal_id": f"sig{i}",
            "targets": {symbol: 1.0},
            "cash": sleeve_cash,
            "holdings": {},
            "blocked": None,
        }
        for i in range(5)
    ]

    t0 = time.perf_counter()
    plan = coordinated_plan(plans, {symbol: quote}, {symbol: price})
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5, f"10B CNY convergence took {elapsed:.4f}s"

    lot = RULES["lot_size"]
    orders_by_sleeve = {o["sleeve"]: o for o in plan["orders"]}
    total_lots = sum(o["fill_quantity"] // lot for o in plan["orders"])
    for sleeve, s_summary in plan["strategies"].items():
        assert s_summary["projected_cash"] >= 0.0
        extra_lots = (orders_by_sleeve[sleeve]["fill_quantity"] // lot) + 1
        share = extra_lots / (total_lots + 1)
        extra_cost = sum(_order_costs("buy", total_lots + 1, price, volume)) * share
        assert extra_lots * lot * price + extra_cost > sleeve_cash


def test_stress_randomized_multi_day_fuzz_invariants(tmp_path, monkeypatch):
    rng = random.Random(20250103)
    symbols = _make_symbols(12)
    prices = {sym: round(rng.uniform(4.0, 60.0), 2) for sym in symbols}
    start_date = date(2025, 1, 2)

    market = _StressMarket([], start_date.isoformat())
    client, connect = _make_desk(tmp_path, monkeypatch, market, max_weight=0.35)

    n_strategies = 5
    _post(
        client,
        "accounts",
        account_id="fuzz5",
        initial_cash=10_000_000,
        allocations=[
            dict(project_id="stress", strategy_key=f"f{i}", capital=2_000_000)
            for i in range(n_strategies)
        ],
    )

    prev_date = start_date
    for day_idx in range(1, 16):
        cur_date = start_date + timedelta(days=day_idx)
        suspended: set[str] = set()
        rows: list[dict] = []
        for sym in symbols:
            base = prices[sym]
            lim_up = round(base * 1.10, 2)
            lim_down = round(base * 0.90, 2)
            roll = rng.random()
            if roll < 0.08:
                suspended.add(sym)
                px = base
                vol = 0.0
            elif roll < 0.14:
                px = lim_up
                vol = rng.choice([50_000.0, 300_000.0, 5_000_000.0])
            elif roll < 0.20:
                px = lim_down
                vol = rng.choice([50_000.0, 300_000.0, 5_000_000.0])
            else:
                px = max(1.0, round(base * rng.uniform(0.91, 1.09), 2))
                px = min(max(px, lim_down), lim_up)
                vol = rng.choice([10_000.0, 50_000.0, 200_000.0, 2_000_000.0])
            prices[sym] = px
            rows.append(
                dict(
                    symbol=sym, raw_close=px, close=px, volume=vol,
                    amount=vol * px, limit_up=lim_up, limit_down=lim_down,
                )
            )
        market.date = cur_date.isoformat()
        market.rows = rows
        market.suspended = suspended

        with closing(connect()) as store:
            day_signals = []
            for i in range(n_strategies):
                mode = rng.random()
                if mode < 0.15:
                    targets: dict[str, float] = {}
                elif mode < 0.30:
                    targets = {rng.choice(symbols): 0.0005}  # sub-lot probe
                else:
                    picked = rng.sample(symbols, rng.randint(1, 5))
                    raw = {s: rng.uniform(0.0, 0.30) for s in picked}
                    total = sum(raw.values())
                    if total > 0.95:
                        raw = {s: w * 0.95 / total for s, w in raw.items()}
                    targets = {s: round(w, 4) for s, w in raw.items()}
                day_signals.append(
                    store.save_signal(
                        "stress", prev_date.isoformat(), targets,
                        profile="runtime", strategy_key=f"f{i}",
                        source_sha256=f"{day_idx:02x}{i:02x}" * 16, revision=day_idx,
                    )
                )

        prev = _post(client, "rebalance/preview", account_id="fuzz5", signal_ids=day_signals)
        rec = _post(
            client, "rebalance/execute", account_id="fuzz5", signal_ids=day_signals,
            confirm=True, preview_id=prev["preview_id"],
        )
        _assert_receipt_invariants(rec, {r["symbol"]: r for r in rows})
        prev_date = cur_date


def test_stress_high_concurrency_same_key_and_distinct_requests(tmp_path, monkeypatch):
    symbol = "600000.SH"
    market = _StressMarket(
        [
            dict(
                symbol=symbol, raw_close=10.0, close=10.0, volume=100_000.0,
                amount=1_000_000.0, limit_up=11.0, limit_down=9.0,
            )
        ],
        "2025-01-03",
    )
    client, connect = _make_desk(tmp_path, monkeypatch, market, max_weight=1.0)
    _post(
        client,
        "accounts",
        account_id="race",
        initial_cash=300_000,
        allocations=[
            dict(project_id="stress", strategy_key=k, capital=100_000)
            for k in ("s1", "s2", "s3")
        ],
    )
    with closing(connect()) as store:
        signals = [
            store.save_signal(
                "stress", "2025-01-02", {symbol: 0.20},
                profile="runtime", strategy_key=k, source_sha256=f"{idx + 1}" * 64, revision=1,
            )
            for idx, k in enumerate(("s1", "s2", "s3"))
        ]

    coord_preview = _post(client, "rebalance/preview", account_id="race", signal_ids=signals)
    single_preview = _post(client, "rebalance/preview", account_id="race", signal_id=signals[0])

    def run_coord(idx: int):
        ids = signals if idx % 2 == 0 else list(reversed(signals))
        return (
            "coord",
            client.post(
                "/api/paper/rebalance/execute",
                json={
                    "account_id": "race",
                    "signal_ids": ids,
                    "confirm": True,
                    "preview_id": coord_preview["preview_id"],
                },
            ),
        )

    def run_single(_: int):
        return (
            "single",
            client.post(
                "/api/paper/rebalance/execute",
                json={
                    "account_id": "race",
                    "signal_id": signals[0],
                    "confirm": True,
                    "preview_id": single_preview["preview_id"],
                },
            ),
        )

    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(run_coord, i) for i in range(8)] + [
            pool.submit(run_single, i) for i in range(4)
        ]
        results = [f.result() for f in futures]

    coord_res = [r for kind, r in results if kind == "coord"]
    single_res = [r for kind, r in results if kind == "single"]
    assert all(r.status_code in (200, 409) for r in coord_res + single_res)

    coord_ok = [r.json() for r in coord_res if r.status_code == 200]
    single_ok = [r.json() for r in single_res if r.status_code == 200]
    # Exact mutual exclusion: exactly one mode wins, all threads in that mode match identically.
    if coord_ok:
        assert len(coord_ok) == 8
        assert not single_ok
        assert all(body == coord_ok[0] for body in coord_ok)
        assert all(r.status_code == 409 for r in single_res)
    else:
        assert len(single_ok) == 4
        assert all(body == single_ok[0] for body in single_ok)
        assert all(r.status_code == 409 for r in coord_res)

    recon = client.get("/api/paper/reconciliation?account_id=race").json()
    assert recon["balanced"] is True


def test_stress_extreme_boundary_conditions(tmp_path, monkeypatch):
    # 1. Sub-lot buy on limit_up day -> limit_up (matches quote_order).
    limit_up_quote = {
        "price": 11.0, "volume": 100_000.0, "amount": 1_100_000.0,
        "buy_block": "limit_up", "sell_block": None, "limit_up": 11.0, "limit_down": 9.0,
    }
    p_up = coordinated_plan(
        [
            {
                "sleeve": "a", "signal_id": "s1", "targets": {"600000.SH": 0.50},
                "cash": 500.0, "holdings": {}, "blocked": None,
            }
        ],
        {"600000.SH": limit_up_quote},
        {"600000.SH": 11.0},
    )
    assert p_up["orders"][0]["status"] == "rejected"
    assert p_up["orders"][0]["reason"] == "limit_up"

    # 2. T+1-locked 0-sellable seller on limit_down day -> limit_down (matches quote_order).
    limit_down_quote = {
        "price": 9.0, "volume": 100_000.0, "amount": 900_000.0,
        "buy_block": None, "sell_block": "limit_down", "limit_up": 11.0, "limit_down": 9.0,
    }
    p_dn = coordinated_plan(
        [
            {
                "sleeve": "a", "signal_id": "s1", "targets": {"600000.SH": 0.0},
                "cash": 1000.0, "holdings": {"600000.SH": 500}, "blocked": None,
            }
        ],
        {"600000.SH": limit_down_quote},
        {"600000.SH": 9.0},
        bought_today_by_sleeve={"a": {"600000.SH": 500}},
    )
    assert p_dn["orders"][0]["status"] == "rejected"
    assert p_dn["orders"][0]["reason"] == "limit_down"

    # 3. Penny stock (0.02 CNY, 1 lot = 2.00 < 5.00 min commission) with cash-poor + cash-rich
    #    sellers under volume cap where remaining cash-rich seller fills 100%.
    penny_quote = {
        "price": 0.02, "volume": 1_000.0, "amount": 20.0,
        "buy_block": None, "sell_block": None, "limit_up": 0.03, "limit_down": 0.01,
    }
    p_penny = coordinated_plan(
        [
            {
                "sleeve": "poor", "signal_id": "s1", "targets": {"600000.SH": 0.0},
                "cash": 0.0, "holdings": {"600000.SH": 100}, "blocked": None,
            },
            {
                "sleeve": "rich", "signal_id": "s2", "targets": {"600000.SH": 0.0},
                "cash": 100.0, "holdings": {"600000.SH": 100}, "blocked": None,
            },
        ],
        {"600000.SH": penny_quote},
        {"600000.SH": 0.02},
    )
    assert p_penny["net_orders"][0]["external_fill_quantity"] == 100
    assert p_penny["net_orders"][0]["external_reason"] == "insufficient_cash"
    penny_orders = {o["sleeve"]: o for o in p_penny["orders"]}
    assert penny_orders["poor"]["reason"] == "insufficient_cash"
    assert penny_orders["rich"]["fill_quantity"] == 100
    assert p_penny["strategies"]["poor"]["projected_cash"] >= 0.0
    assert p_penny["strategies"]["rich"]["projected_cash"] >= 0.0

    # 4. Tiny sleeve (50 CNY) competing alongside a 10M CNY sleeve.
    market = _StressMarket(
        [
            dict(
                symbol="600000.SH", raw_close=10.0, close=10.0, volume=10_000_000.0,
                amount=100_000_000.0, limit_up=11.0, limit_down=9.0,
            )
        ],
        "2025-01-03",
    )
    client, connect = _make_desk(tmp_path, monkeypatch, market, max_weight=1.0)
    _post(
        client,
        "accounts",
        account_id="tiny_whale",
        initial_cash=10_000_050,
        allocations=[
            dict(project_id="stress", strategy_key="tiny", capital=50),
            dict(project_id="stress", strategy_key="whale", capital=10_000_000),
        ],
    )
    with closing(connect()) as store:
        s_tiny = store.save_signal(
            "stress", "2025-01-02", {"600000.SH": 1.0},
            profile="runtime", strategy_key="tiny", source_sha256="1" * 64, revision=1,
        )
        s_whale = store.save_signal(
            "stress", "2025-01-02", {"600000.SH": 0.50},
            profile="runtime", strategy_key="whale", source_sha256="2" * 64, revision=1,
        )
    prev = _post(client, "rebalance/preview", account_id="tiny_whale", signal_ids=[s_tiny, s_whale])
    rec = _post(
        client, "rebalance/execute", account_id="tiny_whale", signal_ids=[s_tiny, s_whale],
        confirm=True, preview_id=prev["preview_id"],
    )
    _assert_receipt_invariants(rec, {r["symbol"]: r for r in market.rows})
    tw_orders = {o["sleeve"]: o for o in rec["orders"]}
    assert tw_orders[sleeve_id("stress", "tiny")]["fill_quantity"] == 0
    assert tw_orders[sleeve_id("stress", "whale")]["fill_quantity"] == 500_000

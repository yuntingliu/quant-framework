"""Preview and settle paper trades against the current session and durable ledger."""

from __future__ import annotations

import json
import math
from contextlib import closing

import pandas as pd

from alphalab import ResultStore
from alphalab.dataio import MissingDataError
from alphalab.execution.ledger import RESERVE, allocation_state, sleeve_id
from alphalab.execution.settlement import (
    RULES,
    fingerprint,
    market_quotes,
    quote_order,
    target_plan,
)
from apps.api.services.data_service import _engine


def session_quotes(profile, symbols):
    engine = _engine(profile)
    date = engine.get_latest_date()
    if not date:
        raise MissingDataError("No market session is available")
    date = str(date)[:10]
    if not symbols:
        return date, {}
    fields = ["raw_close", "close", "amount", "volume", "limit_up", "limit_down"]
    bars = engine.get_bars(symbols, date, date, fields=fields, strict=False, use_cache=False)
    if bars.empty:
        return date, {}
    bars = bars.loc[pd.to_datetime(bars["date"]).dt.strftime("%Y-%m-%d").eq(date)].copy()
    state = engine.get_market_state(symbols, date, date, fields=["is_suspended"], use_cache=False)
    if not state.empty:
        state = state.loc[pd.to_datetime(state["date"]).dt.strftime("%Y-%m-%d").eq(date)]
        bars = bars.drop(columns=["is_suspended"], errors="ignore").merge(
            state[["symbol", "is_suspended"]], on="symbol", how="left", validate="one_to_one"
        )
    if bars["symbol"].duplicated().any():
        raise ValueError("duplicate execution quotes")
    for field in ("limit_up", "limit_down"):
        if field in bars:
            bars[field] = bars[field].where(bars[field].gt(0))
    return date, market_quotes(bars.set_index("symbol"))


def max_weight(conn, project_id):
    row = conn.execute(
        "SELECT settings_json FROM strategy_projects WHERE id=?", (project_id,)
    ).fetchone()
    return float(json.loads(row[0]).get("max_weight", 1.0)) if row else 0.10


def load_receipt(conn, account, key, intent=None):
    row = conn.execute(
        """SELECT intent_hash, report_json FROM paper_receipts
           WHERE account_id=:account AND request_key=:key
           UNION ALL
           SELECT a.intent_hash, r.report_json FROM paper_receipt_aliases a
           JOIN paper_receipts r ON r.account_id=a.account_id AND r.request_key=a.receipt_key
           WHERE a.account_id=:account AND a.request_key=:key""",
        {"account": account, "key": key},
    ).fetchone()
    if row:
        if intent is not None and row["intent_hash"] != intent:
            raise PermissionError("idempotency key already belongs to a different request")
        return json.loads(row["report_json"])


def _signal(store, conn, signal_id, project, strategy, profile):
    if signal_id:
        signal = store.get_signal(signal_id)
    else:
        row = conn.execute(
            """SELECT s.id FROM signals s LEFT JOIN paper_signal_sources p ON s.id=p.signal_id
               WHERE s.strategy_id=? AND s.profile=? AND coalesce(p.strategy_key,'main')=?
               ORDER BY s.signal_date DESC, s.generated_at DESC, s.rowid DESC LIMIT 1""",
            (project, profile, strategy or "main"),
        ).fetchone()
        signal = store.get_signal(row[0]) if row else None
    if not signal:
        raise KeyError("signal not found")
    source = conn.execute(
        "SELECT * FROM paper_signal_sources WHERE signal_id=?", (signal["id"],)
    ).fetchone()
    selected = source["strategy_key"] if source else "main"
    if (
        signal["profile"] != profile
        or (project and project != signal["strategy_id"])
        or (strategy and selected != strategy)
    ):
        raise ValueError("requested project, strategy or profile differs from the frozen signal")
    return signal, {
        "project_id": signal["strategy_id"],
        "strategy_key": selected,
        "revision": source["revision"] if source else None,
        "source_sha256": source["source_sha256"] if source else None,
    }


def _manual_plan(manual, book, quotes, used, bought_today, blocked):
    symbol, side = manual["symbol"], manual["action"]
    quote = quotes.get(symbol, {})
    limit, price = manual.get("price"), quote.get("price")
    if (
        limit
        and price
        and ((side == "buy" and price > limit) or (side == "sell" and price < limit))
    ):
        blocked = "limit_price"
    item = quote_order(
        symbol,
        side,
        manual["quantity"],
        quote,
        book["cash"],
        max(0, book["holdings"].get(symbol, 0) - bought_today.get(symbol, 0)),
        used=used.get(symbol, 0),
        blocked=blocked,
    )
    return {
        "orders": [item],
        "total_cost": item["total_cost"],
        "projected_cash": book["cash"]
        + (1 if side == "sell" else -1) * item["notional"]
        - item["total_cost"],
    }


def run_paper(
    *,
    strategy_id=None,
    project_id=None,
    strategy_key=None,
    signal_id=None,
    profile="demo",
    account_id="paper",
    preview_id=None,
    idempotency_key=None,
    confirm=False,
    execute=False,
    manual=None,
    capital_levels=(),
):
    if execute and not confirm:
        raise PermissionError("Paper execution requires confirmation")
    if execute and not (manual or signal_id or preview_id or idempotency_key):
        raise PermissionError("preview_id is required to confirm a new rebalance")
    project = project_id or strategy_id
    selected = strategy_key or (strategy_id if project_id else None)
    intent = fingerprint([project, selected, signal_id, profile, manual])
    namespace = "manual:" if manual else "rebalance:"
    key = (
        namespace
        + (
            idempotency_key
            or (fingerprint([signal_id, manual]) if manual else signal_id or preview_id)
        )
        if (idempotency_key or preview_id or signal_id or manual)
        else None
    )
    with closing(ResultStore()) as store:
        store.ensure_paper_account(account_id)
        with store.paper_transaction() as conn:
            if execute and key and (saved := load_receipt(conn, account_id, key, intent)):
                return saved
            if manual and not signal_id:
                signal, source = (
                    None,
                    {
                        "project_id": None,
                        "strategy_key": None,
                        "source_sha256": None,
                        "revision": None,
                    },
                )
            else:
                signal, source = _signal(store, conn, signal_id, project, selected, profile)
            if key is None:
                key = namespace + signal["id"]
            if execute and signal and not manual:
                # A signal is a single rebalance instruction even when a caller changes retry keys.
                prior = conn.execute(
                    """SELECT request_key, report_json FROM paper_receipts WHERE account_id=?
                       AND request_key LIKE 'rebalance:%'
                       AND json_extract(report_json, '$.signal_id')=? LIMIT 1""",
                    (account_id, signal["id"]),
                ).fetchone()
                if prior:
                    if key != prior["request_key"]:
                        conn.execute(
                            "INSERT INTO paper_receipt_aliases VALUES (?,?,?,?)",
                            (account_id, key, intent, prior["request_key"]),
                        )
                    return json.loads(prior["report_json"])
                if not preview_id:
                    raise PermissionError("preview_id is required to confirm a new rebalance")
            targets = signal["targets"] if signal else {}
            sleeve = sleeve_id(source["project_id"], source["strategy_key"]) if signal else RESERVE
            weight_limit = max_weight(conn, source["project_id"]) if signal else 1.0
            positions = store.list_paper_positions(account_id).to_dict("records")
            symbols = {p["symbol"] for p in positions} | set(targets)
            if manual:
                symbols.add(manual["symbol"])
            # Read current local market data while holding the same reservation as settlement.
            date, quotes = session_quotes(profile, sorted(symbols))
            marks = {p["symbol"]: p["market_price"] for p in positions}
            marks.update({s: q["price"] for s, q in quotes.items() if q["price"]})
            state = allocation_state(conn, account_id)
            if not state["balanced"]:
                raise ValueError("paper ledger does not reconcile")
            books = state["sleeves"]
            book = books.get(sleeve)
            if book is None:
                # The first strategy can use remaining cash. Historical holdings stay in reserve.
                budget = max(0, min(books[RESERVE]["capital"], books[RESERVE]["cash"]))
                book = {"capital": budget, "cash": budget, "holdings": {}}
            used = dict(
                conn.execute(
                    """SELECT f.symbol,sum(f.quantity) FROM paper_fills f JOIN paper_order_details d
                   ON f.order_id=d.order_id WHERE f.account_id=? AND d.session=? GROUP BY f.symbol""",
                    (account_id, date),
                )
            )
            bought_today = dict(
                conn.execute(
                    """SELECT f.symbol,sum(f.quantity) FROM paper_fills f JOIN paper_order_details d
                   ON f.order_id=d.order_id WHERE f.account_id=? AND d.session=? AND d.sleeve=?
                   AND f.action='buy' GROUP BY f.symbol""",
                    (account_id, date, sleeve),
                )
            )
            account = store.paper_account(account_id)
            account["market_value"] = sum(p["quantity"] * marks[p["symbol"]] for p in positions)
            account["equity"] = account["cash"] + account["market_value"]
            account["total_return"] = account["equity"] / account["initial_cash"] - 1
            gross, maximum = sum(targets.values()), max(targets.values(), default=0)
            max_weight_scope = "signal_targets" if signal else None
            max_weight_value = maximum if signal else None
            max_weight_passed = maximum <= weight_limit + 1e-9
            comparator = "<=" if max_weight_passed else ">"
            max_weight_detail = (
                "unlinked_manual"
                if manual and not signal
                else f"{maximum} {comparator} {weight_limit}"
            )
            if manual and signal:
                max_weight_scope = (
                    "risk_reducing_sell"
                    if manual["action"] == "sell"
                    else "post_manual_position"
                )
                price = quotes.get(manual["symbol"], {}).get("price") or marks.get(manual["symbol"])
                equity = book["cash"] + sum(
                    quantity * marks.get(symbol, 0)
                    for symbol, quantity in book["holdings"].items()
                )
                quantity = math.floor(manual["quantity"] / RULES["lot_size"] + 1e-10) * RULES[
                    "lot_size"
                ]
                if price and equity > 0:
                    held_value = book["holdings"].get(manual["symbol"], 0) * marks.get(
                        manual["symbol"], price
                    )
                    sign = 1 if manual["action"] == "buy" else -1
                    max_weight_value = max(0, held_value + sign * quantity * price) / equity
                    max_weight_passed = (
                        manual["action"] == "sell"
                        or max_weight_value <= weight_limit + 1e-9
                    )
                    comparator = "<=" if max_weight_passed else ">"
                    max_weight_detail = (
                        "risk_reducing_sell"
                        if manual["action"] == "sell"
                        else f"{max_weight_value} {comparator} {weight_limit}"
                    )
                elif manual["action"] == "buy" and price:
                    max_weight_value = None
                    max_weight_passed = False
                    max_weight_detail = "non_positive_sleeve_equity"
                else:
                    max_weight_value = None
                    max_weight_passed = True
                    max_weight_detail = (
                        "risk_reducing_sell"
                        if manual["action"] == "sell"
                        else "missing_price"
                    )
            checks = [
                {"name": name, "passed": passed, "detail": detail}
                for name, passed, detail in (
                    ("account_status", account["status"] == "active", account["status"]),
                    (
                        "signal_targets",
                        not signal or any(w > 0 for w in targets.values()),
                        str(len(targets)),
                    ),
                    ("gross_target", gross <= 1 + 1e-9, str(gross)),
                    ("max_weight", max_weight_passed, max_weight_detail),
                    ("signal_date", not signal or str(signal["signal_date"])[:10] < date, date),
                )
            ]
            blocked = next((c["name"] for c in checks if not c["passed"]), None)
            if manual:
                plan = _manual_plan(manual, book, quotes, used, bought_today, blocked)
            else:
                plan = target_plan(
                    targets,
                    quotes,
                    book["cash"],
                    book["holdings"],
                    marks,
                    used=used,
                    bought_today=bought_today,
                    blocked=blocked,
                )
            orders = plan["orders"]
            comparisons = []
            for capital in capital_levels:
                if not math.isfinite(capital) or capital <= 0:
                    raise ValueError("comparison capital must be positive and finite")
                comparisons.append(
                    target_plan(targets, quotes, capital, {}, marks, blocked=blocked)
                )
            count = conn.execute(
                "SELECT count(*) FROM orders WHERE account_id=?", (account_id,)
            ).fetchone()[0]
            market_hash = fingerprint([profile, date, quotes])
            token = fingerprint(
                [
                    account_id,
                    account["cash"],
                    positions
                    and sorted((p["symbol"], p["quantity"], marks[p["symbol"]]) for p in positions),
                    {k: [b["capital"], b["cash"], b["holdings"]] for k, b in books.items()},
                    count,
                    used,
                    source,
                    signal and signal["id"],
                    targets,
                    market_hash,
                    RULES,
                    weight_limit,
                    blocked,
                ]
            )
            if execute and preview_id and preview_id != token:
                raise PermissionError("account, data or rules changed; refresh preview")
            report = {
                **plan,
                **source,
                "signal_id": signal["id"] if signal else None,
                "strategy_id": source["strategy_key"]
                if source["source_sha256"]
                else source["project_id"],
                "account_id": account_id,
                "account": account,
                "profile": profile,
                "price_date": date,
                "data_sha256": market_hash,
                "rules": dict(RULES),
                "capital": book["capital"],
                "starting_cash": book["cash"],
                "starting_holdings": book["holdings"],
                "market_snapshot": quotes,
                "session_volume_already_used": used,
                "session_buys_before_execution": bought_today,
                "risk_policy": {
                    "version": "project-weight-v1",
                    "maximum_weight": weight_limit,
                    "gross_limit": 1.0,
                },
                "signal_date": signal["signal_date"] if signal else None,
                "checks": checks,
                "risk_status": "blocked" if blocked else "ready",
                "allowed": not blocked,
                "preview_id": token,
                "gross_target": gross,
                "maximum_target": maximum,
                "maximum_weight_scope": max_weight_scope,
                "maximum_weight_value": max_weight_value,
                "maximum_weight_limit": weight_limit,
                "capital_comparison": comparisons,
                "turnover": sum(o["notional"] for o in orders) / account["equity"]
                if account["equity"]
                else 0,
            }
            if not execute:
                return report
            store.mark_paper_positions(
                {s: q["price"] for s, q in quotes.items() if q["price"]},
                date,
                account_id=account_id,
            )
            booked = store.apply_paper_orders(
                orders,
                account_id=account_id,
                signal_id=report["signal_id"],
                nav_date=date,
                sleeve=sleeve,
            )
            if booked["fill_ids"] and sleeve not in books:
                conn.execute(
                    "INSERT INTO paper_allocations VALUES (?,?,?)",
                    (account_id, sleeve, book["capital"]),
                )
            fills = iter(booked["fill_ids"])
            for order, order_id in zip(orders, booked["order_ids"]):
                order["order_id"] = order_id
                order["fill_id"] = next(fills) if order["fill_quantity"] else None
                if manual:
                    times = conn.execute(
                        "SELECT submitted_at,filled_at FROM orders WHERE id=?", (order_id,)
                    ).fetchone()
                    order.update(dict(times))
            statuses = {o["status"] for o in orders}
            status = (
                next(iter(statuses))
                if len(statuses) == 1
                else "partial"
                if booked["fill_ids"]
                else "unfilled"
            )
            report.update(
                booked,
                status=status,
                orders_created=len(orders),
                request_key=key,
                positions=store.list_paper_positions(account_id).to_dict("records"),
                reconciliation=allocation_state(conn, account_id),
            )
            if not report["reconciliation"]["balanced"]:
                raise ValueError("settlement did not reconcile")
            if not manual:
                settled_book = report["reconciliation"]["sleeves"].get(sleeve)
                report["executed_weights"] = (
                    {
                        s: q * marks[s] / settled_book["equity"]
                        for s, q in settled_book["holdings"].items()
                    }
                    if settled_book and settled_book["equity"]
                    else {}
                )
            conn.execute(
                "INSERT INTO paper_receipts VALUES (?,?,?,?)",
                (account_id, key, intent, json.dumps(report, allow_nan=False)),
            )
            return report

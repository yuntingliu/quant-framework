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
    _finite_float,
    fingerprint,
    market_quotes,
    quote_order,
    target_plan,
    whole_lots,
)
from apps.api.services.data_service import _engine

_UNLINKED_SOURCE = {
    "project_id": None,
    "strategy_key": None,
    "source_sha256": None,
    "revision": None,
}


def session_quotes(profile, symbols, *, include_state: bool = True):
    """Fetch raw close quotes (and optional tradability state) for the latest local session."""
    engine = _engine(profile)
    date = engine.get_latest_date()
    if not date:
        raise MissingDataError("No market session is available")
    date = str(date)[:10]
    if not symbols:
        return date, {}
    fields = (
        ["raw_close", "close", "amount", "volume", "limit_up", "limit_down"]
        if include_state
        else ["raw_close"]
    )
    bars = engine.get_bars(symbols, date, date, fields=fields, strict=False, use_cache=False)
    if bars.empty:
        return date, {}
    bars = bars.loc[pd.to_datetime(bars["date"]).dt.strftime("%Y-%m-%d").eq(date)].copy()
    if bars["symbol"].duplicated().any():
        raise ValueError("duplicate execution quotes")
    if not include_state:
        raw_values = (
            bars["raw_close"].tolist() if "raw_close" in bars.columns else [None] * len(bars)
        )
        prices = {}
        for symbol, raw in zip(bars["symbol"].tolist(), raw_values):
            val = _finite_float(raw)
            prices[str(symbol)] = {"price": val if (val is not None and val > 0) else None}
        return date, prices
    state = engine.get_market_state(symbols, date, date, fields=["is_suspended"], use_cache=False)
    if not state.empty:
        state = state.loc[pd.to_datetime(state["date"]).dt.strftime("%Y-%m-%d").eq(date)]
        bars = bars.drop(columns=["is_suspended"], errors="ignore").merge(
            state[["symbol", "is_suspended"]], on="symbol", how="left", validate="one_to_one"
        )
    for field in ("limit_up", "limit_down"):
        if field in bars:
            bars[field] = bars[field].where(bars[field].gt(0))
    return date, market_quotes(bars.set_index("symbol"))


def max_weight(conn, project_id) -> float:
    row = conn.execute(
        "SELECT settings_json FROM strategy_projects WHERE id=?", (project_id,)
    ).fetchone()
    return float(json.loads(row[0]).get("max_weight", 1.0)) if row else 0.10


def load_receipt(conn, account, key, intent=None):
    """Return a stored execution receipt by primary key or alias, rejecting intent mismatches."""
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
    return None


def _request_identity(
    project_id, strategy_id, strategy_key, signal_id, profile, preview_id, idempotency_key, manual
):
    project = project_id or strategy_id
    selected = strategy_key or (strategy_id if project_id else None)
    intent = fingerprint([project, selected, signal_id, profile, manual])
    namespace = "manual:" if manual else "rebalance:"
    raw_key = idempotency_key or (
        fingerprint([signal_id, manual]) if manual else signal_id or preview_id
    )
    key = namespace + raw_key if raw_key else None
    return project, selected, intent, namespace, key


def _resolve_signal(store, conn, signal_id, project, selected, profile, manual):
    if manual and not signal_id:
        return None, dict(_UNLINKED_SOURCE)
    if signal_id:
        signal = store.get_signal(signal_id)
    else:
        row = conn.execute(
            """SELECT s.id FROM signals s LEFT JOIN paper_signal_sources p ON s.id=p.signal_id
               WHERE s.strategy_id=? AND s.profile=? AND coalesce(p.strategy_key,'main')=?
               ORDER BY s.signal_date DESC, s.generated_at DESC, s.rowid DESC LIMIT 1""",
            (project, profile, selected or "main"),
        ).fetchone()
        signal = store.get_signal(row[0]) if row else None
    if not signal:
        raise KeyError("signal not found")
    source = conn.execute(
        "SELECT * FROM paper_signal_sources WHERE signal_id=?", (signal["id"],)
    ).fetchone()
    strategy = source["strategy_key"] if source else "main"
    if (
        signal["profile"] != profile
        or (project and project != signal["strategy_id"])
        or (selected and strategy != selected)
    ):
        raise ValueError("requested project, strategy or profile differs from the frozen signal")
    return signal, {
        "project_id": signal["strategy_id"],
        "strategy_key": strategy,
        "revision": source["revision"] if source else None,
        "source_sha256": source["source_sha256"] if source else None,
    }


def _recover_rebalance_receipt(conn, account_id, signal_id, key, intent):
    """Return an existing rebalance receipt for this signal and bind any new retry alias to it."""
    prior = conn.execute(
        """SELECT request_key, report_json FROM paper_receipts
           WHERE account_id=? AND request_key >= 'rebalance:' AND request_key < 'rebalance;'
             AND json_extract(report_json, '$.signal_id')=? LIMIT 1""",
        (account_id, signal_id),
    ).fetchone()
    if not prior:
        return None
    if key != prior["request_key"]:
        conn.execute(
            "INSERT INTO paper_receipt_aliases VALUES (?,?,?,?)",
            (account_id, key, intent, prior["request_key"]),
        )
    return json.loads(prior["report_json"])


def _paper_positions(conn, account_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT * FROM paper_positions
           WHERE account_id = ?
           ORDER BY market_value DESC, symbol""",
        (account_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _load_session_context(conn, store, account_id, sleeve, profile, targets, manual):
    """Load marked account state, strategy sleeve book, session quotes, and intraday usage."""
    positions = _paper_positions(conn, account_id)
    symbols = {p["symbol"] for p in positions} | set(targets)
    if manual:
        symbols.add(manual["symbol"])

    # Read local market data inside the settlement transaction so quotes stay consistent.
    date, quotes = session_quotes(profile, sorted(symbols))
    marks = {p["symbol"]: p["market_price"] for p in positions}
    marks.update({s: q["price"] for s, q in quotes.items() if q["price"]})

    state = allocation_state(conn, account_id)
    if not state["balanced"]:
        raise ValueError("paper ledger does not reconcile")
    books = state["sleeves"]
    book = books.get(sleeve)
    if book is None:
        # The first unconfigured strategy can claim remaining reserve cash on its first fill.
        budget = max(0, min(books[RESERVE]["capital"], books[RESERVE]["cash"]))
        book = {"capital": budget, "cash": budget, "holdings": {}}

    used: dict[str, float] = {}
    bought_today: dict[str, float] = {}
    for symbol, total_qty, sleeve_buy_qty in conn.execute(
        """SELECT f.symbol,
                  sum(f.quantity),
                  sum(CASE WHEN d.sleeve=? AND f.action='buy' THEN f.quantity ELSE 0 END)
           FROM paper_fills f
           JOIN paper_order_details d ON f.order_id = d.order_id
           WHERE f.account_id=? AND d.session=?
           GROUP BY f.symbol""",
        (sleeve, account_id, date),
    ):
        used[symbol] = total_qty
        if sleeve_buy_qty:
            bought_today[symbol] = sleeve_buy_qty
    account = store.paper_account(account_id)
    account["market_value"] = sum(
        p["quantity"] * (marks.get(p["symbol"]) or 0) for p in positions
    )
    account["equity"] = account["cash"] + account["market_value"]
    account["total_return"] = account["equity"] / account["initial_cash"] - 1
    return date, quotes, marks, positions, books, book, used, bought_today, account


def _manual_max_weight(manual, book, quotes, marks, weight_limit):
    """Evaluate single-symbol post-order weight for a signal-linked manual order."""
    is_sell = manual["action"] == "sell"
    scope = "risk_reducing_sell" if is_sell else "post_manual_position"
    symbol = manual["symbol"]
    price = quotes.get(symbol, {}).get("price") or marks.get(symbol)
    equity = book["cash"] + sum(qty * marks.get(s, 0) for s, qty in book["holdings"].items())
    quantity = whole_lots(manual["quantity"]) * RULES["lot_size"]

    if price and equity > 0:
        held_value = book["holdings"].get(symbol, 0) * marks.get(symbol, price)
        sign = -1 if is_sell else 1
        value = max(0, held_value + sign * quantity * price) / equity
        passed = is_sell or value <= weight_limit + 1e-9
        detail = (
            "risk_reducing_sell"
            if is_sell
            else f"{value} {'<=' if passed else '>'} {weight_limit}"
        )
        return scope, value, passed, detail
    if not is_sell and price:
        return scope, None, False, "non_positive_sleeve_equity"
    return scope, None, True, ("risk_reducing_sell" if is_sell else "missing_price")


def _evaluate_checks(account, signal, targets, weight_limit, date, manual, book, quotes, marks):
    """Run pre-trade risk checks and return structured check rows plus any blocking check name."""
    gross, maximum = sum(targets.values()), max(targets.values(), default=0)
    if manual and signal:
        scope, value, weight_ok, weight_detail = _manual_max_weight(
            manual, book, quotes, marks, weight_limit
        )
    elif manual:
        scope, value, weight_ok, weight_detail = None, None, True, "unlinked_manual"
    else:
        scope, value = "signal_targets", maximum
        weight_ok = maximum <= weight_limit + 1e-9
        weight_detail = f"{maximum} {'<=' if weight_ok else '>'} {weight_limit}"

    checks = [
        {"name": name, "passed": passed, "detail": detail}
        for name, passed, detail in (
            ("account_status", account["status"] == "active", account["status"]),
            ("signal_targets", not signal or any(w > 0 for w in targets.values()), str(len(targets))),
            ("gross_target", gross <= 1 + 1e-9, str(gross)),
            ("max_weight", weight_ok, weight_detail),
            ("signal_date", not signal or str(signal["signal_date"])[:10] < date, date),
        )
    ]
    blocked = next((check["name"] for check in checks if not check["passed"]), None)
    return checks, blocked, gross, maximum, scope, value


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
    sellable = max(0, book["holdings"].get(symbol, 0) - bought_today.get(symbol, 0))
    item = quote_order(
        symbol,
        side,
        manual["quantity"],
        quote,
        book["cash"],
        sellable,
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


def _simulate_capital_levels(targets, quotes, marks, capital_levels, blocked):
    comparisons = []
    for capital in capital_levels:
        if not math.isfinite(capital) or capital <= 0:
            raise ValueError("comparison capital must be positive and finite")
        comparisons.append(target_plan(targets, quotes, capital, {}, marks, blocked=blocked))
    return comparisons


def _settle_and_record(
    store, conn, account_id, sleeve, books, book, date, quotes, marks, orders, report, key, intent,
    manual,
):
    """Persist marks, fills, reserve allocation, reconciliation, and receipt inside one transaction."""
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
                "SELECT submitted_at, filled_at FROM orders WHERE id=?", (order_id,)
            ).fetchone()
            order.update(dict(times))
    statuses = {order["status"] for order in orders}
    status = (
        next(iter(statuses))
        if len(statuses) == 1
        else ("partial" if booked["fill_ids"] else "unfilled")
    )
    report.update(
        booked,
        status=status,
        orders_created=len(orders),
        request_key=key,
        positions=_paper_positions(conn, account_id),
        reconciliation=allocation_state(conn, account_id),
    )
    if not report["reconciliation"]["balanced"]:
        raise ValueError("settlement did not reconcile")
    if not manual:
        settled = report["reconciliation"]["sleeves"].get(sleeve)
        report["executed_weights"] = (
            {s: q * marks[s] / settled["equity"] for s, q in settled["holdings"].items()}
            if settled and settled["equity"]
            else {}
        )
    conn.execute(
        "INSERT INTO paper_receipts VALUES (?,?,?,?)",
        (account_id, key, intent, json.dumps(report, allow_nan=False)),
    )
    return report


def run_paper(
    *,
    strategy_id=None,
    project_id=None,
    strategy_key=None,
    signal_id=None,
    profile="runtime",
    account_id="paper",
    preview_id=None,
    idempotency_key=None,
    confirm=False,
    execute=False,
    manual=None,
    capital_levels=(),
):
    """Preview or atomically execute a paper rebalance or manual order."""
    if execute and not confirm:
        raise PermissionError("Paper execution requires confirmation")
    if execute and not (manual or signal_id or preview_id or idempotency_key):
        raise PermissionError("preview_id is required to confirm a new rebalance")

    project, selected, intent, namespace, key = _request_identity(
        project_id, strategy_id, strategy_key, signal_id, profile, preview_id,
        idempotency_key, manual,
    )

    with closing(ResultStore()) as store:
        store.ensure_paper_account(account_id)
        with store.paper_transaction(read_only=not execute) as conn:
            if execute and key and (saved := load_receipt(conn, account_id, key, intent)):
                return saved

            signal, source = _resolve_signal(
                store, conn, signal_id, project, selected, profile, manual
            )
            if key is None:
                key = namespace + signal["id"]

            if execute and signal and not manual:
                if recovered := _recover_rebalance_receipt(conn, account_id, signal["id"], key, intent):
                    return recovered
                if not preview_id:
                    raise PermissionError("preview_id is required to confirm a new rebalance")

            targets = signal["targets"] if signal else {}
            sleeve = sleeve_id(source["project_id"], source["strategy_key"]) if signal else RESERVE
            weight_limit = max_weight(conn, source["project_id"]) if signal else 1.0

            date, quotes, marks, positions, books, book, used, bought_today, account = (
                _load_session_context(conn, store, account_id, sleeve, profile, targets, manual)
            )
            checks, blocked, gross, maximum, weight_scope, weight_value = _evaluate_checks(
                account, signal, targets, weight_limit, date, manual, book, quotes, marks
            )

            plan = (
                _manual_plan(manual, book, quotes, used, bought_today, blocked)
                if manual
                else target_plan(
                    targets,
                    quotes,
                    book["cash"],
                    book["holdings"],
                    marks,
                    used=used,
                    bought_today=bought_today,
                    blocked=blocked,
                )
            )
            orders = plan["orders"]
            comparisons = _simulate_capital_levels(targets, quotes, marks, capital_levels, blocked)

            order_count = conn.execute(
                "SELECT count(*) FROM orders WHERE account_id=?", (account_id,)
            ).fetchone()[0]
            market_hash = fingerprint([profile, date, quotes])
            token = fingerprint(
                [
                    account_id,
                    account["cash"],
                    positions
                    and sorted(
                        (p["symbol"], p["quantity"], marks.get(p["symbol"])) for p in positions
                    ),
                    {k: [b["capital"], b["cash"], b["holdings"]] for k, b in books.items()},
                    order_count,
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
                "strategy_id": (
                    source["strategy_key"] if source["source_sha256"] else source["project_id"]
                ),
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
                "maximum_weight_scope": weight_scope,
                "maximum_weight_value": weight_value,
                "maximum_weight_limit": weight_limit,
                "capital_comparison": comparisons,
                "turnover": (
                    sum(o["notional"] for o in orders) / account["equity"]
                    if account["equity"]
                    else 0
                ),
            }
            if not execute:
                return report
            return _settle_and_record(
                store, conn, account_id, sleeve, books, book, date, quotes, marks,
                orders, report, key, intent, manual,
            )

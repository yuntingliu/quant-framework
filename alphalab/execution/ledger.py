"""Replay the paper ledger, including unallocated cash and pre-versioned fills."""

from __future__ import annotations

import json
import math

RESERVE = "reserve"


def sleeve_id(project, strategy):
    return json.dumps([project, strategy], separators=(",", ":"))


def allocation_state(conn, account_id):
    account = conn.execute("SELECT * FROM paper_accounts WHERE id=?", (account_id,)).fetchone()
    allocations = dict(
        conn.execute(
            "SELECT sleeve, capital FROM paper_allocations WHERE account_id=?", (account_id,)
        )
    )
    allocations[RESERVE] = account["initial_cash"] - sum(allocations.values())
    sleeves = {
        k: {"capital": capital, "cash": capital, "costs": 0.0, "holdings": {}}
        for k, capital in allocations.items()
    }
    rows = conn.execute(
        """SELECT f.*, d.sleeve FROM paper_fills f
           LEFT JOIN paper_order_details d ON d.order_id=f.order_id WHERE f.account_id=?
           ORDER BY f.rowid""",
        (account_id,),
    )
    total_qty = {}
    mismatches = set()
    for fill in rows:
        book = sleeves.get(fill["sleeve"] or RESERVE)
        if book is None:
            mismatches.add(fill["order_id"])
            continue
        direction = 1 if fill["action"] == "buy" else -1
        delta = direction * fill["quantity"]
        book["cash"] -= delta * fill["price"] + fill["commission"]
        book["costs"] += fill["commission"]
        symbol = fill["symbol"]
        book["holdings"][symbol] = book["holdings"].get(symbol, 0) + delta
        total_qty[symbol] = total_qty.get(symbol, 0) + delta
    positions = dict(
        conn.execute(
            "SELECT symbol, quantity FROM paper_positions WHERE account_id=?", (account_id,)
        )
    )
    errors = {
        s: total_qty.get(s, 0) - positions.get(s, 0)
        for s in total_qty.keys() | positions.keys()
        if abs(total_qty.get(s, 0) - positions.get(s, 0)) > 1e-7
    }
    cash_error = sum(b["cash"] for b in sleeves.values()) - account["cash"]
    mismatches.update(
        r[0]
        for r in conn.execute(
            """SELECT o.id FROM orders o LEFT JOIN paper_fills f ON f.order_id=o.id
           WHERE o.account_id=? GROUP BY o.id HAVING
           abs(coalesce(sum(f.quantity),0)-coalesce(o.fill_quantity,0)) > 0.0000001
           OR abs(coalesce(sum(f.commission),0)-coalesce(o.commission,
                  o.fill_quantity*o.price*0.0003,0)) > 0.000001
           OR abs(coalesce(sum(f.quantity*f.price),0)-
                  coalesce(o.fill_quantity*coalesce(o.fill_price,o.price),0)) > 0.000001
           OR (o.status IN ('unfilled','rejected') AND count(f.id)>0)
           OR max(f.symbol IS NOT o.symbol OR f.action IS NOT o.action
                  OR f.account_id IS NOT o.account_id) FILTER (WHERE f.id IS NOT NULL)
           UNION
           SELECT f.order_id FROM paper_fills f LEFT JOIN orders o ON o.id=f.order_id
           WHERE f.account_id=? AND o.account_id IS NOT f.account_id""",
            (account_id, account_id),
        )
    )
    marks = dict(
        conn.execute(
            "SELECT symbol, market_price FROM paper_positions WHERE account_id=?", (account_id,)
        )
    )
    for book in sleeves.values():
        book["holdings"] = {s: q for s, q in book["holdings"].items() if abs(q) > 1e-8}
        book["market_value"] = sum(q * marks.get(s, 0) for s, q in book["holdings"].items())
        book["equity"] = book["cash"] + book["market_value"]
        book["net_pnl"] = book["equity"] - book["capital"]
    return {
        "balanced": abs(cash_error) < 1e-6 and not errors and not mismatches,
        "cash_difference": cash_error,
        "holding_differences": errors,
        "order_mismatches": sorted(mismatches),
        "sleeves": sleeves,
    }


def configure_account(store, account_id, capital, allocations):
    if not account_id.strip():
        raise ValueError("account ID is required")
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError("initial capital must be positive")
    if (
        any(not math.isfinite(v) or v <= 0 for v in allocations.values())
        or sum(allocations.values()) > capital
    ):
        raise ValueError("strategy allocations must be positive and fit within initial capital")
    with store.paper_transaction() as conn:
        account = store.ensure_paper_account(account_id, initial_cash=capital)
        if account["initial_cash"] != capital:
            raise ValueError("account already exists with different capital")
        existing = dict(
            conn.execute(
                "SELECT sleeve,capital FROM paper_allocations WHERE account_id=?", (account_id,)
            )
        )
        if existing != allocations:
            used = conn.execute(
                "SELECT 1 FROM orders WHERE account_id=? LIMIT 1", (account_id,)
            ).fetchone()
            if existing or used:
                raise ValueError("allocations are fixed once configured or used")
            conn.executemany(
                "INSERT INTO paper_allocations VALUES (?,?,?)",
                [(account_id, k, v) for k, v in allocations.items()],
            )
        return allocation_state(conn, account_id)

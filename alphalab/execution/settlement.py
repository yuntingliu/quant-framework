"""Deterministic single-session paper fills for mainland main-board ordinary shares."""

from __future__ import annotations

import hashlib
import json
import math
import re

import pandas as pd

RULES = {
    "version": "cn-mainboard-v1",
    "market": "SSE/SZSE main-board ordinary A shares",
    "currency": "CNY",
    "lot_size": 100,
    "commission_rate": 0.0003,
    "minimum_commission": 5.0,
    "sell_tax_rate": 0.0005,
    "transfer_rate": 0.00001,
    "max_participation": 0.1,
    "impact_rate": 0.001,
    "sellable": "opening holdings only (T+1)",
    "capacity_window": "close-session volume and amount",
}


def fingerprint(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _positive(value):
    return value is not None and math.isfinite(value) and value > 0


def quote_order(symbol, side, requested, quote, cash, held, *, used=0, blocked=None):
    """Quote a single order against the available cash, sellable shares and used capacity."""
    if side not in {"buy", "sell"} or not math.isfinite(requested) or requested < 0:
        raise ValueError("invalid paper order")
    price = quote.get("price")
    lot = RULES["lot_size"]
    reason = blocked or quote.get(side + "_block")
    if not re.fullmatch(r"(?:60[0135]\d{3}\.SH|00[0123]\d{3}\.SZ)", symbol):
        reason = "unsupported_asset"
    elif not _positive(price):
        reason = reason or "missing_price"
    volume, amount = quote.get("volume"), quote.get("amount")
    cap = 0
    if _positive(price) and _positive(volume) and _positive(amount):
        cap = max(0, math.floor(min(volume, amount / price) * RULES["max_participation"] - used))
    lots = math.floor(requested / lot + 1e-10)
    count = min(lots, cap // lot)
    capacity_lots = count
    constraint = "capacity" if count < lots else None
    if side == "sell" and count > math.floor(held / lot + 1e-10):
        count = math.floor(held / lot + 1e-10)
        constraint = "insufficient_position"

    def costs(n):
        qty = n * lot
        value = qty * price
        commission = max(RULES["minimum_commission"], value * RULES["commission_rate"])
        tax = value * RULES["sell_tax_rate"] if side == "sell" else 0.0
        impact = value * RULES["impact_rate"] * math.sqrt(qty / volume)
        return commission, tax, value * RULES["transfer_rate"], impact

    if reason:
        count = 0
    elif count and side == "buy" and count * lot * price + sum(costs(count)) > cash:
        low, high = 0, count
        while low < high:
            mid = (low + high + 1) // 2
            if mid * lot * price + sum(costs(mid)) <= cash:
                low = mid
            else:
                high = mid - 1
        count, constraint = low, "insufficient_cash"
    elif count and side == "sell" and cash + count * lot * price < sum(costs(count)):
        count, constraint = 0, "insufficient_cash"
    qty = count * lot
    commission, tax, transfer, impact = costs(count) if count else (0.0,) * 4
    fees = commission + tax + transfer + impact
    reason = reason or constraint or ("whole_lot" if requested - qty > 1e-7 else None)
    status = (
        "filled"
        if not reason
        else "partial"
        if qty
        else ("unfilled" if reason in {"capacity", "whole_lot"} else "rejected")
    )
    missed = {}
    if blocked or quote.get(side + "_block") or reason in {"missing_price", "unsupported_asset"}:
        missed[reason] = requested
    else:
        missed["whole_lot"] = max(0.0, requested - lots * lot)
        missed["capacity"] = (lots - capacity_lots) * lot
        if capacity_lots != count:
            missed[constraint] = (capacity_lots - count) * lot
    return {
        "unfilled_quantity_by_reason": {k: v for k, v in missed.items() if v > 1e-7},
        "symbol": symbol,
        "action": side,
        "quantity": requested,
        "price": price,
        "fill_quantity": qty,
        "notional": qty * (price or 0),
        "commission": commission,
        "tax": tax,
        "transfer_fee": transfer,
        "impact": impact,
        "total_cost": fees,
        "status": status,
        "reason": reason,
    }


def target_plan(
    targets,
    quotes,
    cash,
    holdings,
    marks,
    *,
    used=None,
    bought_today=None,
    blocked=None,
    unpriced_holdings=None,
):
    if any(not math.isfinite(w) or w < 0 for w in targets.values()):
        raise ValueError("target weights must be finite and non-negative")
    quantities = holdings.copy()
    # The SDK carries market value across a missing raw quote. Share quantity is unknown.
    carried = unpriced_holdings or {}
    opening_values = {**carried, **{s: q * marks[s] for s, q in holdings.items()}}
    equity = cash + sum(opening_values.values())
    orders = []
    for symbol in sorted(set(targets) | set(opening_values)):
        price = quotes.get(symbol, {}).get("price") or marks.get(symbol)
        target = targets.get(symbol, 0)
        if symbol in carried:
            gap = equity * target - carried[symbol]
            if abs(gap) > 1e-7:
                orders.append((symbol, "buy" if gap > 0 else "sell", None))
            continue
        held = quantities.get(symbol, 0)
        desired = equity * target / price if price else 0
        delta = desired - held
        if not price and target:
            orders.append((symbol, "buy", 0.0))
        elif abs(delta) > 1e-7:
            orders.append((symbol, "buy" if delta > 0 else "sell", abs(delta)))
    results = []
    for symbol, side, requested in sorted(orders, key=lambda order: order[1] != "sell"):
        item = quote_order(
            symbol,
            side,
            requested or 0.0,
            quotes.get(symbol, {}),
            cash,
            max(0, quantities.get(symbol, 0) - (bought_today or {}).get(symbol, 0)),
            used=(used or {}).get(symbol, 0),
            blocked=blocked,
        )
        sign = 1 if side == "buy" else -1
        cash -= sign * item["notional"] + item["total_cost"]
        quantities[symbol] = quantities.get(symbol, 0) + sign * item["fill_quantity"]
        results.append(
            {
                **item,
                "quantity": requested,
                "target_weight": targets.get(symbol, 0),
                "target_value": equity * targets.get(symbol, 0),
            }
        )
    values = {**carried, **{s: q * marks[s] for s, q in quantities.items() if q}}
    closing = cash + sum(values.values())
    weights = {s: value / closing for s, value in values.items()} if closing else {}
    shortfall = {}
    for order in results:
        if not order["price"]:
            held_value = opening_values.get(order["symbol"], 0)
            reason = order["reason"] or "missing_price"
            shortfall[reason] = shortfall.get(reason, 0) + abs(order["target_value"] - held_value)
        for reason, qty in order["unfilled_quantity_by_reason"].items():
            shortfall[reason] = shortfall.get(reason, 0.0) + qty * (order["price"] or 0)
    return {
        "unfilled_notional_by_reason": shortfall,
        "idle_cash_weight": cash / closing if closing else 0,
        "opening_equity": equity,
        "projected_cash": cash,
        "closing_equity": closing,
        "target_weights": targets,
        "projected_weights": weights,
        "weight_difference": {
            s: weights.get(s, 0) - targets.get(s, 0)
            for s in sorted(set(opening_values) | set(targets))
        },
        "orders": results,
        "total_cost": sum(o["total_cost"] for o in results),
    }


def trade_rejection_reason(
    rows: pd.DataFrame,
    symbol: str,
    field: str,
    *,
    side: str,
    strict_execution_data: bool = False,
) -> str | None:
    if symbol not in rows.index:
        return "market_state" if strict_execution_data else "capacity"
    row = rows.loc[symbol]
    if isinstance(row, pd.DataFrame):
        row = row.iloc[-1]
    suspended = row.get("is_suspended", pd.NA)
    if strict_execution_data and pd.isna(suspended):
        return "market_state"
    if pd.notna(suspended) and bool(suspended):
        return "suspension"
    limit_values = {
        name: pd.to_numeric(pd.Series([row.get(name)]), errors="coerce").iloc[0]
        for name in ("limit_up", "limit_down")
    }
    no_price_limit = all(
        pd.notna(value) and math.isfinite(float(value)) and float(value) == 0.0
        for value in limit_values.values()
    )
    single_zero = (
        any(
            pd.notna(value) and math.isfinite(float(value)) and float(value) == 0.0
            for value in limit_values.values()
        )
        and not no_price_limit
    )
    limit_field = "limit_up" if side == "buy" else "limit_down"
    limit_value = limit_values[limit_field]
    if strict_execution_data and not no_price_limit:
        if single_zero or (
            pd.isna(limit_value) or not math.isfinite(float(limit_value)) or float(limit_value) <= 0
        ):
            return "market_state"
    if not no_price_limit and pd.notna(limit_value) and float(limit_value) > 0:
        raw_price_field = f"raw_{field}"
        raw_price = pd.to_numeric(pd.Series([row.get(raw_price_field)]), errors="coerce").iloc[0]
        if pd.isna(raw_price) or not math.isfinite(float(raw_price)) or float(raw_price) <= 0:
            return "market_state" if strict_execution_data else None
        if side == "buy" and float(raw_price) >= float(limit_value) - 1e-12:
            return "limit_up"
        if side == "sell" and float(raw_price) <= float(limit_value) + 1e-12:
            return "limit_down"
    price = pd.to_numeric(pd.Series([row.get(field)]), errors="coerce").iloc[0]
    volume = pd.to_numeric(pd.Series([row.get("volume")]), errors="coerce").iloc[0]
    amount = pd.to_numeric(pd.Series([row.get("amount")]), errors="coerce").iloc[0]
    if any(
        pd.isna(value) or not math.isfinite(float(value)) or float(value) <= 0
        for value in (price, volume, amount)
    ):
        return "capacity"
    return None


def market_quotes(rows, field="close"):
    """Use the same strict state gate as the SDK, and raw prices for cash settlement."""
    quotes = {}
    for symbol, row in rows.iterrows():

        def number(name):
            value = row.get(name)
            return float(value) if pd.notna(value) and math.isfinite(float(value)) else None

        price = number("raw_" + field)
        quotes[str(symbol)] = {
            "price": price if _positive(price) else None,
            "volume": number("volume"),
            "amount": number("amount"),
            "buy_block": trade_rejection_reason(
                rows, symbol, field, side="buy", strict_execution_data=True
            ),
            "sell_block": trade_rejection_reason(
                rows, symbol, field, side="sell", strict_execution_data=True
            ),
            "limit_up": number("limit_up"),
            "limit_down": number("limit_down"),
        }
    return quotes

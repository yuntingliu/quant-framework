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

_MAINBOARD_SYMBOL = re.compile(r"(?:60[0135]\d{3}\.SH|00[0123]\d{3}\.SZ)")


def fingerprint(value) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _finite_float(value) -> float | None:
    if value is None or value is pd.NA:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive(value) -> bool:
    return value is not None and math.isfinite(value) and value > 0


def whole_lots(quantity: float) -> int:
    """Floor a share quantity to whole board lots with float rounding tolerance."""
    return math.floor(quantity / RULES["lot_size"] + 1e-10)


def _order_costs(side: str, lots: int, price: float, volume: float) -> tuple[float, float, float, float]:
    qty = lots * RULES["lot_size"]
    notional = qty * price
    commission = max(RULES["minimum_commission"], notional * RULES["commission_rate"])
    tax = notional * RULES["sell_tax_rate"] if side == "sell" else 0.0
    transfer = notional * RULES["transfer_rate"]
    impact = notional * RULES["impact_rate"] * math.sqrt(qty / volume)
    return commission, tax, transfer, impact


def _max_affordable_buy_lots(max_lots: int, price: float, volume: float, cash: float) -> int:
    lot = RULES["lot_size"]
    low, high = 0, max_lots
    while low < high:
        mid = (low + high + 1) // 2
        if mid * lot * price + sum(_order_costs("buy", mid, price, volume)) <= cash:
            low = mid
        else:
            high = mid - 1
    return low


def quote_order(symbol, side, requested, quote, cash, held, *, used=0, blocked=None):
    """Quote a single order against available cash, sellable shares, and session capacity."""
    if side not in {"buy", "sell"} or not math.isfinite(requested) or requested < 0:
        raise ValueError("invalid paper order")

    price = quote.get("price")
    volume, amount = quote.get("volume"), quote.get("amount")
    lot = RULES["lot_size"]

    # 1. Pre-trade tradability and market-scope gates.
    gate_reason = blocked or quote.get(f"{side}_block")
    if not _MAINBOARD_SYMBOL.fullmatch(symbol):
        gate_reason = "unsupported_asset"
    elif not _positive(price):
        gate_reason = gate_reason or "missing_price"

    # 2. Compute whole-lot fill capped by session participation, sellable shares, and cash.
    requested_lots = whole_lots(requested)
    session_cap = 0
    if _positive(price) and _positive(volume) and _positive(amount):
        session_cap = max(
            0, math.floor(min(volume, amount / price) * RULES["max_participation"] - used)
        )
    capacity_lots = min(requested_lots, session_cap // lot)
    filled_lots = capacity_lots
    constraint = "capacity" if capacity_lots < requested_lots else None

    if side == "sell" and filled_lots > whole_lots(held):
        filled_lots = whole_lots(held)
        constraint = "insufficient_position"

    if gate_reason:
        filled_lots = 0
    elif filled_lots and side == "buy":
        if filled_lots * lot * price + sum(_order_costs("buy", filled_lots, price, volume)) > cash:
            filled_lots = _max_affordable_buy_lots(filled_lots, price, volume, cash)
            constraint = "insufficient_cash"
    elif filled_lots and side == "sell":
        if cash + filled_lots * lot * price < sum(_order_costs("sell", filled_lots, price, volume)):
            filled_lots = 0
            constraint = "insufficient_cash"

    # 3. Compute exact fill costs, terminal status, and unfilled-quantity attribution.
    qty = filled_lots * lot
    commission, tax, transfer, impact = (
        _order_costs(side, filled_lots, price, volume) if filled_lots else (0.0, 0.0, 0.0, 0.0)
    )
    total_cost = commission + tax + transfer + impact
    reason = gate_reason or constraint or ("whole_lot" if requested - qty > 1e-7 else None)
    if not reason:
        status = "filled"
    elif qty:
        status = "partial"
    elif reason in {"capacity", "whole_lot"}:
        status = "unfilled"
    else:
        status = "rejected"

    missed: dict[str, float] = {}
    if gate_reason:
        missed[reason] = requested
    else:
        missed["whole_lot"] = max(0.0, requested - requested_lots * lot)
        missed["capacity"] = (requested_lots - capacity_lots) * lot
        if capacity_lots != filled_lots:
            missed[constraint] = (capacity_lots - filled_lots) * lot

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
        "total_cost": total_cost,
        "status": status,
        "reason": reason,
    }


def _desired_orders(targets, quotes, holdings, marks, carried, equity):
    """Build (symbol, side, requested_shares) instructions ordered sells-first, then alphabetically."""
    orders = []
    for symbol in sorted(set(targets) | set(holdings) | set(carried)):
        target = targets.get(symbol, 0)
        if symbol in carried:
            gap = equity * target - carried[symbol]
            if abs(gap) > 1e-7:
                orders.append((symbol, "buy" if gap > 0 else "sell", None))
            continue
        price = quotes.get(symbol, {}).get("price") or marks.get(symbol)
        held = holdings.get(symbol, 0)
        if not price:
            if target:
                orders.append((symbol, "buy", 0.0))
            continue
        delta = equity * target / price - held
        if abs(delta) > 1e-7:
            orders.append((symbol, "buy" if delta > 0 else "sell", abs(delta)))
    return sorted(orders, key=lambda order: order[1] != "sell")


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
    """Simulate a single-session rebalance from current cash/holdings toward target weights."""
    if any(not math.isfinite(w) or w < 0 for w in targets.values()):
        raise ValueError("target weights must be finite and non-negative")

    quantities = holdings.copy()
    # SDK backtests carry market value across a missing raw quote where share quantity is unknown.
    carried = unpriced_holdings or {}
    opening_values = {**carried, **{s: q * marks[s] for s, q in holdings.items()}}
    equity = cash + sum(opening_values.values())
    used = used or {}
    bought_today = bought_today or {}

    results = []
    for symbol, side, requested in _desired_orders(targets, quotes, quantities, marks, carried, equity):
        sellable = max(0, quantities.get(symbol, 0) - bought_today.get(symbol, 0))
        item = quote_order(
            symbol,
            side,
            requested or 0.0,
            quotes.get(symbol, {}),
            cash,
            sellable,
            used=used.get(symbol, 0),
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
    shortfall: dict[str, float] = {}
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
    """Return the pre-trade rejection reason for a symbol/side on the current bar, or None."""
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

    limit_up = _finite_float(row.get("limit_up"))
    limit_down = _finite_float(row.get("limit_down"))
    no_price_limit = limit_up == 0.0 and limit_down == 0.0
    single_zero = (limit_up == 0.0 or limit_down == 0.0) and not no_price_limit
    limit_value = limit_up if side == "buy" else limit_down

    if strict_execution_data and not no_price_limit:
        if single_zero or not _positive(limit_value):
            return "market_state"

    if not no_price_limit and _positive(limit_value):
        raw_price = _finite_float(row.get(f"raw_{field}"))
        if not _positive(raw_price):
            return "market_state" if strict_execution_data else None
        if side == "buy" and raw_price >= limit_value - 1e-12:
            return "limit_up"
        if side == "sell" and raw_price <= limit_value + 1e-12:
            return "limit_down"

    if not all(_positive(_finite_float(row.get(col))) for col in (field, "volume", "amount")):
        return "capacity"
    return None


def market_quotes(rows, field="close"):
    """Use the same strict state gate as the SDK, and raw prices for cash settlement."""
    quotes = {}
    for symbol, row in rows.iterrows():
        price = _finite_float(row.get(f"raw_{field}"))
        quotes[str(symbol)] = {
            "price": price if _positive(price) else None,
            "volume": _finite_float(row.get("volume")),
            "amount": _finite_float(row.get("amount")),
            "buy_block": trade_rejection_reason(
                rows, symbol, field, side="buy", strict_execution_data=True
            ),
            "sell_block": trade_rejection_reason(
                rows, symbol, field, side="sell", strict_execution_data=True
            ),
            "limit_up": _finite_float(row.get("limit_up")),
            "limit_down": _finite_float(row.get("limit_down")),
        }
    return quotes

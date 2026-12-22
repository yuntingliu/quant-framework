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
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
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


def _order_costs(
    side: str, lots: int, price: float, volume: float
) -> tuple[float, float, float, float]:
    qty = lots * RULES["lot_size"]
    notional = qty * price
    commission = max(RULES["minimum_commission"], notional * RULES["commission_rate"])
    tax = notional * RULES["sell_tax_rate"] if side == "sell" else 0.0
    transfer = notional * RULES["transfer_rate"]
    impact = notional * RULES["impact_rate"] * math.sqrt(qty / volume)
    return commission, tax, transfer, impact


def _max_affordable_buy_lots(max_lots: int, price: float, volume: float, cash: float) -> int:
    lot = RULES["lot_size"]
    min_comm = RULES["minimum_commission"]
    comm_rate = RULES["commission_rate"]
    transfer_rate = RULES["transfer_rate"]
    impact_rate = RULES["impact_rate"]
    low, high = 0, max_lots
    while low < high:
        mid = (low + high + 1) // 2
        qty = mid * lot
        notional = qty * price
        fees = (
            max(min_comm, notional * comm_rate)
            + notional * transfer_rate
            + notional * impact_rate * math.sqrt(qty / volume)
        )
        if notional + fees <= cash:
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
    """Build (symbol, side, requested_shares) instructions ordered sells-first, alphabetically."""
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
    for symbol, side, requested in _desired_orders(
        targets, quotes, quantities, marks, carried, equity
    ):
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


def _evaluate_rejection(
    suspended,
    limit_up: float | None,
    limit_down: float | None,
    raw_price: float | None,
    price: float | None,
    volume: float | None,
    amount: float | None,
    *,
    side: str,
    strict_execution_data: bool,
) -> str | None:
    """Evaluate tradability rejection from pre-extracted scalars with zero DataFrame overhead."""
    is_na_suspended = suspended is None or suspended is pd.NA or (
        isinstance(suspended, float) and math.isnan(suspended)
    )
    if strict_execution_data and is_na_suspended:
        return "market_state"
    if not is_na_suspended and bool(suspended):
        return "suspension"

    no_price_limit = limit_up == 0.0 and limit_down == 0.0
    single_zero = (limit_up == 0.0 or limit_down == 0.0) and not no_price_limit
    limit_value = limit_up if side == "buy" else limit_down

    if strict_execution_data and not no_price_limit:
        if single_zero or not (limit_value is not None and limit_value > 0):
            return "market_state"

    if not no_price_limit and limit_value is not None and limit_value > 0:
        if not (raw_price is not None and raw_price > 0):
            return "market_state" if strict_execution_data else None
        if side == "buy" and raw_price >= limit_value - 1e-12:
            return "limit_up"
        if side == "sell" and raw_price <= limit_value + 1e-12:
            return "limit_down"

    if not (
        price is not None
        and price > 0
        and volume is not None
        and volume > 0
        and amount is not None
        and amount > 0
    ):
        return "capacity"
    return None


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
    return _evaluate_rejection(
        row.get("is_suspended", pd.NA),
        _finite_float(row.get("limit_up")),
        _finite_float(row.get("limit_down")),
        _finite_float(row.get(f"raw_{field}")),
        _finite_float(row.get(field)),
        _finite_float(row.get("volume")),
        _finite_float(row.get("amount")),
        side=side,
        strict_execution_data=strict_execution_data,
    )


def _column_values(rows: pd.DataFrame, column: str, length: int, default=None) -> list:
    return rows[column].tolist() if column in rows.columns else [default] * length


def market_quotes(rows: pd.DataFrame, field: str = "close") -> dict[str, dict]:
    """Build per-symbol settlement quotes and strict tradability gates in a single columnar pass."""
    length = len(rows)
    if length == 0:
        return {}
    symbols = rows.index.tolist()
    raw_prices = _column_values(rows, f"raw_{field}", length)
    prices = _column_values(rows, field, length)
    volumes = _column_values(rows, "volume", length)
    amounts = _column_values(rows, "amount", length)
    limits_up = _column_values(rows, "limit_up", length)
    limits_down = _column_values(rows, "limit_down", length)
    suspended_vals = _column_values(rows, "is_suspended", length, pd.NA)

    quotes: dict[str, dict] = {}
    for sym, raw_v, px_v, vol_v, amt_v, up_v, dn_v, susp_v in zip(
        symbols, raw_prices, prices, volumes, amounts, limits_up, limits_down, suspended_vals
    ):
        raw_price = _finite_float(raw_v)
        price = _finite_float(px_v)
        volume = _finite_float(vol_v)
        amount = _finite_float(amt_v)
        limit_up = _finite_float(up_v)
        limit_down = _finite_float(dn_v)
        quotes[str(sym)] = {
            "price": raw_price if (raw_price is not None and raw_price > 0) else None,
            "volume": volume,
            "amount": amount,
            "buy_block": _evaluate_rejection(
                susp_v,
                limit_up,
                limit_down,
                raw_price,
                price,
                volume,
                amount,
                side="buy",
                strict_execution_data=True,
            ),
            "sell_block": _evaluate_rejection(
                susp_v,
                limit_up,
                limit_down,
                raw_price,
                price,
                volume,
                amount,
                side="sell",
                strict_execution_data=True,
            ),
            "limit_up": limit_up,
            "limit_down": limit_down,
        }
    return quotes


def _allocate_lots_pro_rata(total_lots: int, demands: list[tuple[str, int]]) -> dict[str, int]:
    """Allocate whole lots deterministically using the Largest Remainder Method."""
    if total_lots <= 0:
        return {sleeve: 0 for sleeve, _ in demands}
    total_demand = sum(demand for _, demand in demands)
    if total_demand <= total_lots:
        return {sleeve: demand for sleeve, demand in demands}
    quotas = {sleeve: (total_lots * demand) // total_demand for sleeve, demand in demands}
    remaining = total_lots - sum(quotas.values())
    ranked = sorted(
        demands,
        key=lambda item: (-((total_lots * item[1]) % total_demand), -item[1], item[0]),
    )
    for sleeve, _ in ranked[:remaining]:
        quotas[sleeve] += 1
    return quotas


def _split_costs_pro_rata(
    total_costs: tuple[float, float, float, float], lots_by_sleeve: dict[str, int]
) -> dict[str, tuple[float, float, float, float]]:
    """Split combined external costs by filled external lots with exact residual conservation."""
    active = sorted(sleeve for sleeve, lots in lots_by_sleeve.items() if lots > 0)
    if not active:
        return {}
    total_lots = sum(lots_by_sleeve[sleeve] for sleeve in active)
    split: dict[str, tuple[float, float, float, float]] = {}
    running = [0.0, 0.0, 0.0, 0.0]
    for idx, sleeve in enumerate(active):
        if idx == len(active) - 1:
            split[sleeve] = tuple(total_costs[i] - running[i] for i in range(4))  # type: ignore[assignment]
        else:
            share = lots_by_sleeve[sleeve] / total_lots
            part = tuple(total_costs[i] * share for i in range(4))
            for i in range(4):
                running[i] += part[i]
            split[sleeve] = part  # type: ignore[assignment]
    return split


def _build_coordinated_order(
    symbol: str,
    side: str,
    requested: float,
    price: float | None,
    int_lots: int,
    ext_lots: int,
    costs: tuple[float, float, float, float],
    *,
    sleeve: str,
    signal_id: str | None,
    target_weight: float,
    target_value: float,
    gate_reason: str | None,
    missed: dict[str, float],
    fallback_reason: str | None = None,
) -> dict:
    lot = RULES["lot_size"]
    int_qty = int_lots * lot
    ext_qty = ext_lots * lot
    qty = int_qty + ext_qty
    commission, tax, transfer, impact = costs
    total_cost = commission + tax + transfer + impact
    filtered_missed = {k: v for k, v in missed.items() if v > 1e-7}
    reason = gate_reason or fallback_reason or ("whole_lot" if requested - qty > 1e-7 else None)
    if not reason:
        status = "filled"
    elif qty:
        status = "partial"
    elif reason in {"capacity", "whole_lot"}:
        status = "unfilled"
    else:
        status = "rejected"
    return {
        "unfilled_quantity_by_reason": filtered_missed,
        "symbol": symbol,
        "action": side,
        "quantity": requested,
        "price": price,
        "fill_quantity": qty,
        "internal_fill_quantity": int_qty,
        "external_fill_quantity": ext_qty,
        "notional": qty * (price or 0),
        "commission": commission,
        "tax": tax,
        "transfer_fee": transfer,
        "impact": impact,
        "total_cost": total_cost,
        "status": status,
        "reason": reason,
        "target_weight": target_weight,
        "target_value": target_value,
        "sleeve": sleeve,
        "signal_id": signal_id,
        "allocation_method": "netting_pro_rata",
    }


def _symbol_sort_tier(entries: list[dict]) -> int:
    gross_buy = sum(e["requested"] for e in entries if e["side"] == "buy")
    gross_sell = sum(e["requested"] for e in entries if e["side"] == "sell")
    if gross_buy == 0:
        return 0  # pure sell
    if gross_sell >= gross_buy:
        return 1  # mixed net-sell
    if gross_sell > 0:
        return 2  # mixed net-buy
    return 3  # pure buy


def _settle_internal_cross(
    symbol: str,
    price: float,
    sellers: list[dict],
    buyers: list[dict],
    sell_feasible: dict[str, int],
    buy_int_max: dict[str, int],
    cash_by_sleeve: dict[str, float],
    holdings_by_sleeve: dict[str, dict[str, float]],
    internal_notional: dict[str, float],
    can_cross: bool,
) -> tuple[dict[str, int], dict[str, int], int]:
    """Cross opposing buy and sell whole lots internally at zero cost and zero volume cap."""
    lot = RULES["lot_size"]
    int_sell = {entry["sleeve"]: 0 for entry in sellers}
    int_buy = {entry["sleeve"]: 0 for entry in buyers}
    if not (can_cross and buyers and sellers):
        return int_sell, int_buy, 0
    cross_lots = min(sum(sell_feasible.values()), sum(buy_int_max.values()))
    if cross_lots <= 0:
        return int_sell, int_buy, 0
    int_sell = _allocate_lots_pro_rata(
        cross_lots, [(entry["sleeve"], sell_feasible[entry["sleeve"]]) for entry in sellers]
    )
    int_buy = _allocate_lots_pro_rata(
        cross_lots, [(entry["sleeve"], buy_int_max[entry["sleeve"]]) for entry in buyers]
    )
    for sign, allocations in ((1, int_sell), (-1, int_buy)):
        for sleeve, lots in allocations.items():
            if not lots:
                continue
            qty = lots * lot
            cash_by_sleeve[sleeve] += sign * qty * price
            holdings_by_sleeve[sleeve][symbol] = holdings_by_sleeve[sleeve].get(symbol, 0) - sign * qty
            internal_notional[sleeve] += qty * price
    return int_sell, int_buy, cross_lots


def _settle_external_side(
    symbol: str,
    side: str,
    rem_lots: dict[str, int],
    quote: dict,
    used_ext: dict[str, float],
    cash_by_sleeve: dict[str, float],
    holdings_by_sleeve: dict[str, dict[str, float]],
    external_notional: dict[str, float],
    cash_short: dict[str, int],
    cap_short: dict[str, int],
) -> tuple[dict[str, int], dict[str, tuple[float, float, float, float]], int, float, str | None]:
    """Execute net external lots for one side, splitting fills and costs pro-rata."""
    lot = RULES["lot_size"]
    price = quote["price"]
    volume = quote.get("volume")
    is_sell = side == "sell"
    total_rem = sum(rem_lots.values())
    external_req_qty = total_rem * lot

    cap_quote = quote_order(
        symbol,
        side,
        external_req_qty,
        quote,
        float("inf"),
        external_req_qty if is_sell else 0,
        used=used_ext.get(symbol, 0),
    )
    cap_lots = int(cap_quote["fill_quantity"]) // lot
    if is_sell:
        max_lots = dict(rem_lots)
    else:
        max_lots = {
            s: min(lots, max(0, int((cash_by_sleeve[s] + 1e-9) // (lot * price))))
            for s, lots in rem_lots.items()
        }
        for s in rem_lots:
            cash_short[s] += rem_lots[s] - max_lots[s]

    ext_lots: dict[str, int] = {s: 0 for s in rem_lots}
    ext_costs: dict[str, tuple[float, float, float, float]] = {}
    while True:
        target_lots = min(cap_lots, sum(max_lots.values()))
        if target_lots <= 0:
            ext_lots = {s: 0 for s in rem_lots}
            ext_costs = {}
            break
        ext_lots = _allocate_lots_pro_rata(
            target_lots, [(s, lots) for s, lots in max_lots.items() if lots > 0]
        )
        total_costs = _order_costs(side, sum(ext_lots.values()), price, volume)
        ext_costs = _split_costs_pro_rata(total_costs, ext_lots)
        if is_sell:
            violated = [
                s
                for s, lots in ext_lots.items()
                if lots > 0 and cash_by_sleeve[s] + lots * lot * price + 1e-9 < sum(ext_costs[s])
            ]
        else:
            violated = [
                s
                for s, lots in ext_lots.items()
                if lots > 0 and lots * lot * price + sum(ext_costs[s]) > cash_by_sleeve[s] + 1e-9
            ]
        if not violated:
            break
        for s in violated:
            if is_sell:
                cash_short[s] = max_lots[s]
                max_lots[s] = 0
            else:
                lots = ext_lots[s]
                cost_s = sum(ext_costs[s])
                deficit = lots * lot * price + cost_s - cash_by_sleeve[s]
                step = max(1, int(deficit // (lot * price + 2.0 * cost_s / lots)))
                next_cap = max(0, lots - step)
                cash_short[s] += max_lots[s] - next_cap
                max_lots[s] = next_cap

    fill_qty = sum(ext_lots.values()) * lot
    total_cost = 0.0
    if fill_qty > 0:
        total_cost = sum(sum(c) for c in ext_costs.values())
        used_ext[symbol] = used_ext.get(symbol, 0) + fill_qty
        sign = 1 if is_sell else -1
        for s, lots in ext_lots.items():
            if not lots:
                continue
            qty = lots * lot
            cash_by_sleeve[s] += sign * qty * price - sum(ext_costs[s])
            holdings_by_sleeve[s][symbol] = holdings_by_sleeve[s].get(symbol, 0) - sign * qty
            external_notional[s] += qty * price

    reason: str | None = None
    cap_binding = cap_lots < sum(max_lots.values())
    if cap_binding:
        reason = cap_quote["reason"] or "capacity"
        for s in rem_lots:
            if max_lots[s] > 0:
                cap_short[s] = max(0, max_lots[s] - ext_lots.get(s, 0))
    elif any(cash_short.get(s, 0) for s in rem_lots):
        reason = "insufficient_cash"
    return ext_lots, ext_costs, fill_qty, total_cost, reason


def _build_symbol_orders_and_net(
    symbol: str,
    entries: list[dict],
    price: float,
    req_lots_by_sleeve: dict[str, int],
    int_sell: dict[str, int],
    int_buy: dict[str, int],
    ext_sell: dict[str, int],
    ext_buy: dict[str, int],
    ext_costs: dict[str, tuple[float, float, float, float]],
    sell_short_pos: dict[str, int],
    cap_short: dict[str, int],
    cash_short: dict[str, int],
    gate_by_sleeve: dict[str, str | None],
    cross_lots: int,
    external_meta: tuple[str | None, int, int, float, str | None],
    orders_by_sleeve: dict[str, list[dict]],
    all_orders: list[dict],
) -> dict:
    """Create per-sleeve order dicts and the symbol-level net order summary."""
    lot = RULES["lot_size"]
    net_missed: dict[str, float] = {}
    for entry in entries:
        sleeve = entry["sleeve"]
        side = entry["side"]
        requested = entry["requested"]
        req_lots = req_lots_by_sleeve[sleeve]
        int_l = int_sell[sleeve] if side == "sell" else int_buy[sleeve]
        ext_l = ext_sell.get(sleeve, 0) if side == "sell" else ext_buy.get(sleeve, 0)
        costs = ext_costs.get(sleeve, (0.0, 0.0, 0.0, 0.0)) if ext_l else (0.0, 0.0, 0.0, 0.0)
        gate_r = gate_by_sleeve[sleeve]
        missed: dict[str, float] = {}
        fallback: str | None = None

        if gate_r:
            missed[gate_r] = requested
        else:
            whole_rem = max(0.0, requested - req_lots * lot)
            if whole_rem > 1e-7:
                missed["whole_lot"] = whole_rem
            if side == "sell" and sell_short_pos.get(sleeve, 0) > 0:
                missed["insufficient_position"] = sell_short_pos[sleeve] * lot
            if cap_short.get(sleeve, 0) > 0:
                missed["capacity"] = cap_short[sleeve] * lot
            if cash_short.get(sleeve, 0) > 0:
                missed["insufficient_cash"] = cash_short[sleeve] * lot
            for key in ("capacity", "insufficient_cash", "insufficient_position"):
                if missed.get(key):
                    fallback = key
                    break

        order = _build_coordinated_order(
            symbol,
            side,
            requested,
            price,
            int_l,
            ext_l,
            costs,
            sleeve=sleeve,
            signal_id=entry["signal_id"],
            target_weight=entry["target_weight"],
            target_value=entry["target_value"],
            gate_reason=gate_r,
            missed=missed,
            fallback_reason=fallback,
        )
        for reason_k, qty_v in order["unfilled_quantity_by_reason"].items():
            net_missed[reason_k] = net_missed.get(reason_k, 0.0) + qty_v
        orders_by_sleeve[sleeve].append(order)
        all_orders.append(order)

    external_side, external_req_qty, external_fill_qty, external_total_cost, external_reason = (
        external_meta
    )
    return {
        "symbol": symbol,
        "price": price,
        "gross_buy_requested": sum(e["requested"] for e in entries if e["side"] == "buy"),
        "gross_sell_requested": sum(e["requested"] for e in entries if e["side"] == "sell"),
        "internal_crossed_quantity": cross_lots * lot,
        "external_side": external_side,
        "external_requested_quantity": external_req_qty,
        "external_fill_quantity": external_fill_qty,
        "external_total_cost": external_total_cost,
        "external_reason": external_reason,
        "unfilled_quantity_by_reason": net_missed,
    }


def _summarize_coordinated_plan(
    ordered_plans: list[dict],
    marks: dict[str, float],
    opening_equity: dict[str, float],
    opening_values: dict[str, dict[str, float]],
    cash_by_sleeve: dict[str, float],
    holdings_by_sleeve: dict[str, dict[str, float]],
    targets_by_sleeve: dict[str, dict[str, float]],
    orders_by_sleeve: dict[str, list[dict]],
    internal_notional: dict[str, float],
    external_notional: dict[str, float],
    all_orders: list[dict],
    net_orders: list[dict],
) -> dict:
    """Assemble per-sleeve attribution summaries and aggregate portfolio totals."""
    strategies: dict[str, dict] = {}
    portfolio_shortfall: dict[str, float] = {}
    for plan in ordered_plans:
        sleeve = plan["sleeve"]
        closing_cash = cash_by_sleeve[sleeve]
        closing_holdings = holdings_by_sleeve[sleeve]
        opening_vals = opening_values[sleeve]
        targets = targets_by_sleeve[sleeve]
        s_orders = orders_by_sleeve[sleeve]
        values = {s: q * marks[s] for s, q in closing_holdings.items() if abs(q) > 1e-9}
        closing_equity = closing_cash + sum(values.values())
        weights = {s: v / closing_equity for s, v in values.items()} if closing_equity else {}
        shortfall: dict[str, float] = {}
        for order in s_orders:
            if not order["price"]:
                held_val = opening_vals.get(order["symbol"], 0)
                reason_k = order["reason"] or "missing_price"
                shortfall[reason_k] = shortfall.get(reason_k, 0.0) + abs(
                    order["target_value"] - held_val
                )
            for reason_k, qty_v in order["unfilled_quantity_by_reason"].items():
                shortfall[reason_k] = shortfall.get(reason_k, 0.0) + qty_v * (order["price"] or 0)
        for reason_k, amt_v in shortfall.items():
            portfolio_shortfall[reason_k] = portfolio_shortfall.get(reason_k, 0.0) + amt_v
        strategies[sleeve] = {
            "signal_id": plan["signal_id"],
            "opening_equity": opening_equity[sleeve],
            "projected_cash": closing_cash,
            "closing_equity": closing_equity,
            "idle_cash_weight": closing_cash / closing_equity if closing_equity else 0.0,
            "target_weights": targets,
            "projected_weights": weights,
            "weight_difference": {
                s: weights.get(s, 0.0) - targets.get(s, 0.0)
                for s in sorted(set(opening_vals) | set(targets))
            },
            "total_cost": sum(o["total_cost"] for o in s_orders),
            "internal_crossed_notional": internal_notional[sleeve],
            "external_notional": external_notional[sleeve],
            "unfilled_notional_by_reason": shortfall,
            "orders": s_orders,
        }

    total_closing_cash = sum(cash_by_sleeve.values())
    total_closing_equity = sum(s["closing_equity"] for s in strategies.values())
    return {
        "allocation_method": "netting_pro_rata",
        "orders": all_orders,
        "net_orders": net_orders,
        "strategies": strategies,
        "opening_equity": sum(opening_equity.values()),
        "projected_cash": total_closing_cash,
        "closing_equity": total_closing_equity,
        "idle_cash_weight": total_closing_cash / total_closing_equity if total_closing_equity else 0.0,
        "total_cost": sum(o["total_cost"] for o in all_orders),
        "internal_crossed_notional": sum(internal_notional.values()) / 2.0,
        "unfilled_notional_by_reason": portfolio_shortfall,
    }


def _wrap_coordinated_order(
    item: dict,
    *,
    quantity: float,
    target_weight: float,
    target_value: float,
    sleeve: str,
    signal_id: str,
) -> dict:
    """Attach coordinated allocation metadata to a quoted order entry."""
    return {
        **item,
        "quantity": quantity,
        "target_weight": target_weight,
        "target_value": target_value,
        "internal_fill_quantity": 0,
        "external_fill_quantity": 0,
        "sleeve": sleeve,
        "signal_id": signal_id,
        "allocation_method": "netting_pro_rata",
    }


def _quote_unsettled_symbol(
    symbol: str,
    entries: list[dict],
    quote: dict,
    used_ext: dict[str, float],
    cash_by_sleeve: dict[str, float],
    holdings_by_sleeve: dict[str, dict[str, float]],
    bought_map: dict[str, dict[str, float]],
    orders_by_sleeve: dict[str, list[dict]],
    all_orders: list[dict],
) -> dict:
    """Reject orders on unsupported or unpriced symbols and emit a net order summary."""
    gate = "unsupported_asset" if not _MAINBOARD_SYMBOL.fullmatch(symbol) else "missing_price"
    net_missed: dict[str, float] = {}
    for entry in entries:
        sleeve = entry["sleeve"]
        sellable = max(
            0,
            holdings_by_sleeve[sleeve].get(symbol, 0) - bought_map.get(sleeve, {}).get(symbol, 0),
        )
        item = quote_order(
            symbol,
            entry["side"],
            entry["requested"],
            quote,
            cash_by_sleeve[sleeve],
            sellable,
            used=used_ext.get(symbol, 0),
        )
        order = _wrap_coordinated_order(
            item,
            quantity=entry["requested"],
            target_weight=entry["target_weight"],
            target_value=entry["target_value"],
            sleeve=sleeve,
            signal_id=entry["signal_id"],
        )
        for reason_k, qty_v in order["unfilled_quantity_by_reason"].items():
            net_missed[reason_k] = net_missed.get(reason_k, 0.0) + qty_v
        orders_by_sleeve[sleeve].append(order)
        all_orders.append(order)
    return {
        "symbol": symbol,
        "price": quote.get("price"),
        "gross_buy_requested": sum(e["requested"] for e in entries if e["side"] == "buy"),
        "gross_sell_requested": sum(e["requested"] for e in entries if e["side"] == "sell"),
        "internal_crossed_quantity": 0,
        "external_side": None,
        "external_requested_quantity": 0,
        "external_fill_quantity": 0,
        "external_total_cost": 0.0,
        "external_reason": gate,
        "unfilled_quantity_by_reason": net_missed,
    }


def _prepare_coordinated_sleeves(
    ordered_plans: list[dict],
    quotes: dict[str, dict],
    marks: dict[str, float],
    used_ext: dict[str, float],
    bought_map: dict[str, dict[str, float]],
) -> dict:
    """Validate sleeve targets, initialize books, quote blocked sleeves, and group orders."""
    cash_by_sleeve: dict[str, float] = {}
    holdings_by_sleeve: dict[str, dict[str, float]] = {}
    opening_values: dict[str, dict[str, float]] = {}
    opening_equity: dict[str, float] = {}
    targets_by_sleeve: dict[str, dict[str, float]] = {}
    orders_by_sleeve: dict[str, list[dict]] = {}
    internal_notional: dict[str, float] = {}
    external_notional: dict[str, float] = {}
    grouped_orders: dict[str, list[dict]] = {}
    all_orders: list[dict] = []

    for plan in ordered_plans:
        sleeve = plan["sleeve"]
        targets = plan["targets"]
        if any(not math.isfinite(w) or w < 0 for w in targets.values()):
            raise ValueError("target weights must be finite and non-negative")
        holdings = plan["holdings"].copy()
        open_vals = {s: q * marks[s] for s, q in holdings.items()}
        equity = plan["cash"] + sum(open_vals.values())
        cash_by_sleeve[sleeve] = plan["cash"]
        holdings_by_sleeve[sleeve] = holdings
        opening_values[sleeve] = open_vals
        opening_equity[sleeve] = equity
        targets_by_sleeve[sleeve] = targets
        orders_by_sleeve[sleeve] = []
        internal_notional[sleeve] = 0.0
        external_notional[sleeve] = 0.0

        desired = _desired_orders(targets, quotes, holdings, marks, {}, equity)
        blocked = plan.get("blocked")
        if blocked is not None:
            bought_today = bought_map.get(sleeve, {})
            for symbol, side, requested in desired:
                sellable = max(0, holdings.get(symbol, 0) - bought_today.get(symbol, 0))
                item = quote_order(
                    symbol,
                    side,
                    requested or 0.0,
                    quotes.get(symbol, {}),
                    plan["cash"],
                    sellable,
                    used=used_ext.get(symbol, 0),
                    blocked=blocked,
                )
                order = _wrap_coordinated_order(
                    item,
                    quantity=requested,
                    target_weight=targets.get(symbol, 0),
                    target_value=equity * targets.get(symbol, 0),
                    sleeve=sleeve,
                    signal_id=plan["signal_id"],
                )
                orders_by_sleeve[sleeve].append(order)
                all_orders.append(order)
            continue

        for symbol, side, requested in desired:
            grouped_orders.setdefault(symbol, []).append(
                {
                    "sleeve": sleeve,
                    "signal_id": plan["signal_id"],
                    "side": side,
                    "requested": requested or 0.0,
                    "target_weight": targets.get(symbol, 0),
                    "target_value": equity * targets.get(symbol, 0),
                }
            )

    return {
        "cash_by_sleeve": cash_by_sleeve,
        "holdings_by_sleeve": holdings_by_sleeve,
        "opening_values": opening_values,
        "opening_equity": opening_equity,
        "targets_by_sleeve": targets_by_sleeve,
        "orders_by_sleeve": orders_by_sleeve,
        "internal_notional": internal_notional,
        "external_notional": external_notional,
        "grouped_orders": grouped_orders,
        "all_orders": all_orders,
    }


def _settle_coordinated_symbol(
    symbol: str,
    entries: list[dict],
    quote: dict,
    used_ext: dict[str, float],
    bought_map: dict[str, dict[str, float]],
    state: dict,
) -> dict:
    """Settle internal crosses and external residual flow for a single symbol."""
    lot = RULES["lot_size"]
    cash_by_sleeve = state["cash_by_sleeve"]
    holdings_by_sleeve = state["holdings_by_sleeve"]
    internal_notional = state["internal_notional"]
    external_notional = state["external_notional"]
    orders_by_sleeve = state["orders_by_sleeve"]
    all_orders = state["all_orders"]

    price = quote.get("price")
    if not _MAINBOARD_SYMBOL.fullmatch(symbol) or not _positive(price):
        return _quote_unsettled_symbol(
            symbol,
            entries,
            quote,
            used_ext,
            cash_by_sleeve,
            holdings_by_sleeve,
            bought_map,
            orders_by_sleeve,
            all_orders,
        )

    assert price is not None
    buyers = [e for e in entries if e["side"] == "buy"]
    sellers = [e for e in entries if e["side"] == "sell"]
    req_lots = {e["sleeve"]: whole_lots(e["requested"]) for e in entries}

    sell_feasible: dict[str, int] = {}
    sell_short_pos: dict[str, int] = {}
    for entry in sellers:
        sleeve = entry["sleeve"]
        sellable = max(
            0,
            holdings_by_sleeve[sleeve].get(symbol, 0) - bought_map.get(sleeve, {}).get(symbol, 0),
        )
        feasible = min(req_lots[sleeve], whole_lots(sellable))
        sell_feasible[sleeve] = feasible
        sell_short_pos[sleeve] = req_lots[sleeve] - feasible

    buy_int_max = {
        e["sleeve"]: min(
            req_lots[e["sleeve"]],
            max(0, int((cash_by_sleeve[e["sleeve"]] + 1e-9) // (lot * price))),
        )
        for e in buyers
    }
    can_cross = not quote.get("buy_block") and not quote.get("sell_block")
    int_sell, int_buy, cross_lots = _settle_internal_cross(
        symbol,
        price,
        sellers,
        buyers,
        sell_feasible,
        buy_int_max,
        cash_by_sleeve,
        holdings_by_sleeve,
        internal_notional,
        can_cross,
    )

    cash_short = {e["sleeve"]: 0 for e in entries}
    cap_short = {e["sleeve"]: 0 for e in entries}
    gate_by_sleeve: dict[str, str | None] = {
        e["sleeve"]: (quote.get("sell_block") if e["side"] == "sell" else quote.get("buy_block"))
        for e in entries
    }
    rem_sell = {e["sleeve"]: sell_feasible[e["sleeve"]] - int_sell[e["sleeve"]] for e in sellers}
    if quote.get("buy_block"):
        rem_buy = {e["sleeve"]: req_lots[e["sleeve"]] for e in buyers}
    else:
        rem_buy = {}
        for entry in buyers:
            sleeve = entry["sleeve"]
            cash_short[sleeve] = req_lots[sleeve] - buy_int_max[sleeve]
            rem_buy[sleeve] = buy_int_max[sleeve] - int_buy[sleeve]

    ext_sell = {e["sleeve"]: 0 for e in sellers}
    ext_buy = {e["sleeve"]: 0 for e in buyers}
    ext_costs: dict[str, tuple[float, float, float, float]] = {}
    ext_side: str | None = None
    ext_req = 0
    ext_fill = 0
    ext_cost = 0.0
    ext_reason: str | None = None

    if sum(rem_sell.values()) > 0:
        gate_reason = quote.get("sell_block")
        if gate_reason:
            if sum(rem_buy.values()) == 0 or quote.get("buy_block"):
                ext_side, ext_req, ext_reason = "sell", sum(rem_sell.values()) * lot, gate_reason
        else:
            ext_side, ext_req = "sell", sum(rem_sell.values()) * lot
            ext_sell, ext_costs, ext_fill, ext_cost, ext_reason = _settle_external_side(
                symbol,
                "sell",
                rem_sell,
                quote,
                used_ext,
                cash_by_sleeve,
                holdings_by_sleeve,
                external_notional,
                cash_short,
                cap_short,
            )

    if sum(rem_buy.values()) > 0:
        gate_reason = quote.get("buy_block")
        if gate_reason:
            if ext_side is None:
                ext_side, ext_req, ext_reason = "buy", sum(rem_buy.values()) * lot, gate_reason
        else:
            ext_side, ext_req = "buy", sum(rem_buy.values()) * lot
            ext_buy, ext_costs, ext_fill, ext_cost, ext_reason = _settle_external_side(
                symbol,
                "buy",
                rem_buy,
                quote,
                used_ext,
                cash_by_sleeve,
                holdings_by_sleeve,
                external_notional,
                cash_short,
                cap_short,
            )

    return _build_symbol_orders_and_net(
        symbol,
        entries,
        price,
        req_lots,
        int_sell,
        int_buy,
        ext_sell,
        ext_buy,
        ext_costs,
        sell_short_pos,
        cap_short,
        cash_short,
        gate_by_sleeve,
        cross_lots,
        (ext_side, ext_req, ext_fill, ext_cost, ext_reason),
        orders_by_sleeve,
        all_orders,
    )


def coordinated_plan(
    sleeve_plans: list[dict],
    quotes: dict[str, dict],
    marks: dict[str, float],
    *,
    used: dict[str, float] | None = None,
    bought_today_by_sleeve: dict[str, dict[str, float]] | None = None,
) -> dict:
    """Coordinate multi-strategy rebalances via internal netting and pro-rata whole-lot allocation."""
    ordered_plans = sorted(sleeve_plans, key=lambda p: p["sleeve"])
    used_ext = dict(used or {})
    bought_map = bought_today_by_sleeve or {}

    state = _prepare_coordinated_sleeves(ordered_plans, quotes, marks, used_ext, bought_map)
    grouped_orders = state["grouped_orders"]
    sorted_symbols = sorted(
        grouped_orders.keys(),
        key=lambda sym: (_symbol_sort_tier(grouped_orders[sym]), sym),
    )
    net_orders = [
        _settle_coordinated_symbol(
            symbol,
            grouped_orders[symbol],
            quotes.get(symbol, {}),
            used_ext,
            bought_map,
            state,
        )
        for symbol in sorted_symbols
    ]
    return _summarize_coordinated_plan(
        ordered_plans,
        marks,
        state["opening_equity"],
        state["opening_values"],
        state["cash_by_sleeve"],
        state["holdings_by_sleeve"],
        state["targets_by_sleeve"],
        state["orders_by_sleeve"],
        state["internal_notional"],
        state["external_notional"],
        state["all_orders"],
        net_orders,
    )

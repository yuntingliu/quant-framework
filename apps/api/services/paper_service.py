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
    coordinated_plan,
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


def _recover_prior_receipt(
    conn,
    account_id,
    *,
    prefix: str,
    json_path: str,
    match_value: str,
    key: str,
    intent: str,
):
    """Return an existing receipt matching a JSON field under a key prefix and bind any alias."""
    upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
    prior = conn.execute(
        """SELECT request_key, report_json FROM paper_receipts
           WHERE account_id=? AND request_key >= ? AND request_key < ?
             AND json_extract(report_json, ?)=? LIMIT 1""",
        (account_id, prefix, upper, json_path, match_value),
    ).fetchone()
    if not prior:
        return None
    if key != prior["request_key"]:
        conn.execute(
            "INSERT INTO paper_receipt_aliases VALUES (?,?,?,?)",
            (account_id, key, intent, prior["request_key"]),
        )
    return json.loads(prior["report_json"])


def _find_settled_rebalance_signals(conn, account_id: str, signal_ids: list[str]) -> list[str]:
    """Return any signal IDs already settled by a prior single or portfolio rebalance."""
    wanted = set(signal_ids)
    if not wanted:
        return []
    settled: set[str] = set()
    for single_id, group_json in conn.execute(
        """SELECT json_extract(report_json, '$.signal_id'),
                  json_extract(report_json, '$.signal_ids')
           FROM paper_receipts
           WHERE account_id=?
             AND ((request_key >= 'rebalance:' AND request_key < 'rebalance;')
                  OR (request_key >= 'portfolio:' AND request_key < 'portfolio;'))""",
        (account_id,),
    ):
        if single_id in wanted:
            settled.add(single_id)
        if group_json:
            for sid in json.loads(group_json):
                if sid in wanted:
                    settled.add(sid)
    return sorted(settled)


def _paper_positions(conn, account_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT * FROM paper_positions
           WHERE account_id = ?
           ORDER BY market_value DESC, symbol""",
        (account_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _load_account_session(conn, store, account_id, profile, extra_symbols):
    """Load marked account state, reconciled sleeve books, session quotes, and intraday usage."""
    positions = _paper_positions(conn, account_id)
    symbols = {p["symbol"] for p in positions} | set(extra_symbols)

    # Read local market data inside the settlement transaction so quotes stay consistent.
    date, quotes = session_quotes(profile, sorted(symbols))
    marks = {p["symbol"]: p["market_price"] for p in positions}
    marks.update({s: q["price"] for s, q in quotes.items() if q["price"]})

    state = allocation_state(conn, account_id)
    if not state["balanced"]:
        raise ValueError("paper ledger does not reconcile")
    books = state["sleeves"]

    used: dict[str, float] = {}
    bought_today_by_sleeve: dict[str, dict[str, float]] = {}
    for symbol, row_sleeve, ext_qty, buy_qty in conn.execute(
        """SELECT f.symbol,
                  d.sleeve,
                  sum(coalesce(json_extract(d.breakdown_json, '$.external_fill_quantity'), f.quantity)),
                  sum(CASE WHEN f.action='buy' THEN f.quantity ELSE 0 END)
           FROM paper_fills f
           JOIN paper_order_details d ON f.order_id = d.order_id
           WHERE f.account_id=? AND d.session=?
           GROUP BY f.symbol, d.sleeve""",
        (account_id, date),
    ):
        used[symbol] = used.get(symbol, 0.0) + (ext_qty or 0.0)
        if buy_qty:
            bought_today_by_sleeve.setdefault(row_sleeve, {})[symbol] = buy_qty

    account = store.paper_account(account_id)
    account["market_value"] = sum(
        p["quantity"] * (marks.get(p["symbol"]) or 0) for p in positions
    )
    account["equity"] = account["cash"] + account["market_value"]
    account["total_return"] = account["equity"] / account["initial_cash"] - 1
    return date, quotes, marks, positions, books, used, bought_today_by_sleeve, account


def _load_session_context(conn, store, account_id, sleeve, profile, targets, manual):
    """Load marked account state, strategy sleeve book, session quotes, and intraday usage."""
    extra_symbols = set(targets)
    if manual:
        extra_symbols.add(manual["symbol"])
    date, quotes, marks, positions, books, used, bought_by_sleeve, account = _load_account_session(
        conn, store, account_id, profile, extra_symbols
    )
    book = books.get(sleeve)
    if book is None:
        # The first unconfigured strategy can claim remaining reserve cash on its first fill.
        budget = max(0, min(books[RESERVE]["capital"], books[RESERVE]["cash"]))
        book = {"capital": budget, "cash": budget, "holdings": {}}
    return date, quotes, marks, positions, books, book, used, bought_by_sleeve.get(sleeve, {}), account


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

    valid_targets = all(math.isfinite(w) and w >= 0 for w in targets.values())
    targets_detail = (
        "all_cash"
        if signal and valid_targets and not any(w > 0 for w in targets.values())
        else str(len(targets))
    )
    checks = [
        {"name": name, "passed": passed, "detail": detail}
        for name, passed, detail in (
            ("account_status", account["status"] == "active", account["status"]),
            ("signal_targets", not signal or valid_targets, targets_detail),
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


def _commit_settlement(
    store,
    conn,
    *,
    account_id,
    date,
    quotes,
    marks,
    books,
    orders,
    report,
    key,
    intent,
    sleeve=None,
    signal_id=None,
    capital_by_sleeve=None,
    strategies_report=None,
    manual=False,
):
    """Persist marks, fills, reserve allocations, reconciliation, and receipt inside one transaction."""
    store.mark_paper_positions(
        {s: q["price"] for s, q in quotes.items() if q["price"]},
        date,
        account_id=account_id,
    )
    booked = store.apply_paper_orders(
        orders,
        account_id=account_id,
        signal_id=signal_id,
        nav_date=date,
        sleeve=sleeve,
    )
    if sleeve is not None:
        filled_sleeves = [sleeve] if booked["fill_ids"] else []
    else:
        filled_sleeves = sorted({o["sleeve"] for o in orders if o["fill_quantity"]})
    capitals = capital_by_sleeve or {}
    for target_sleeve in filled_sleeves:
        if target_sleeve not in books:
            conn.execute(
                "INSERT INTO paper_allocations VALUES (?,?,?)",
                (account_id, target_sleeve, capitals[target_sleeve]),
            )
    sorted_orders = sorted(orders, key=lambda value: 0 if value["action"] == "sell" else 1)
    fills = iter(booked["fill_ids"])
    for order, order_id in zip(sorted_orders, booked["order_ids"]):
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
    reconciliation = allocation_state(conn, account_id)
    if not reconciliation["balanced"]:
        raise ValueError("settlement did not reconcile")
    if strategies_report is not None:
        for target_sleeve, s_report in strategies_report.items():
            settled = reconciliation["sleeves"].get(target_sleeve)
            s_report["executed_weights"] = (
                {s: q * marks[s] / settled["equity"] for s, q in settled["holdings"].items()}
                if settled and settled["equity"]
                else {}
            )
    elif not manual and sleeve is not None:
        settled = reconciliation["sleeves"].get(sleeve)
        report["executed_weights"] = (
            {s: q * marks[s] / settled["equity"] for s, q in settled["holdings"].items()}
            if settled and settled["equity"]
            else {}
        )
    report.update(
        booked,
        status=status,
        orders_created=len(orders),
        request_key=key,
        positions=_paper_positions(conn, account_id),
        reconciliation=reconciliation,
    )
    conn.execute(
        "INSERT INTO paper_receipts VALUES (?,?,?,?)",
        (account_id, key, intent, json.dumps(report, allow_nan=False)),
    )
    return report


def _resolve_coordinated_signals(store, conn, signal_ids, profile, idempotency_key):
    """Validate, resolve, deduplicate, and canonically order coordinated rebalance signals."""
    cleaned = [str(sid).strip() for sid in signal_ids if str(sid).strip()]
    if not cleaned:
        raise ValueError("signal_ids must contain at least one signal")
    if len(set(cleaned)) != len(cleaned):
        raise ValueError("duplicate signal_id in multi-strategy rebalance")
    resolved = []
    seen_sleeves: set[str] = set()
    for sid in cleaned:
        signal, source = _resolve_signal(store, conn, sid, None, None, profile, None)
        sleeve = sleeve_id(source["project_id"], source["strategy_key"])
        if sleeve in seen_sleeves:
            raise ValueError("duplicate strategy sleeve in multi-strategy rebalance")
        seen_sleeves.add(sleeve)
        resolved.append(
            {
                "sleeve": sleeve,
                "signal": signal,
                "source": source,
                "targets": signal["targets"],
                "weight_limit": max_weight(conn, source["project_id"]),
            }
        )
    resolved.sort(key=lambda item: (item["sleeve"], item["signal"]["id"]))
    canonical_ids = [item["signal"]["id"] for item in resolved]
    intent = fingerprint(["portfolio", canonical_ids, profile])
    key = "portfolio:" + (idempotency_key or fingerprint(canonical_ids))
    return resolved, canonical_ids, intent, key


def _evaluate_coordinated_sleeves(resolved, account, books, date, quotes, marks):
    """Validate sleeve allocations and run pre-trade risk checks for each signal."""
    unconfigured = [item for item in resolved if item["sleeve"] not in books]
    if len(unconfigured) > 1:
        raise ValueError("multi-strategy rebalance requires configured strategy allocations")
    reserve_budget = max(0, min(books[RESERVE]["capital"], books[RESERVE]["cash"]))

    sleeve_plans = []
    sleeve_meta: dict[str, dict] = {}
    all_checks = []
    any_blocked = False
    for item in resolved:
        sleeve = item["sleeve"]
        book = books.get(sleeve) or {
            "capital": reserve_budget,
            "cash": reserve_budget,
            "holdings": {},
        }
        checks, blocked, gross, maximum, weight_scope, weight_value = _evaluate_checks(
            account,
            item["signal"],
            item["targets"],
            item["weight_limit"],
            date,
            None,
            book,
            quotes,
            marks,
        )
        any_blocked = any_blocked or bool(blocked)
        for chk in checks:
            all_checks.append({**chk, "sleeve": sleeve, "signal_id": item["signal"]["id"]})
        sleeve_plans.append(
            {
                "sleeve": sleeve,
                "signal_id": item["signal"]["id"],
                "targets": item["targets"],
                "cash": book["cash"],
                "holdings": book["holdings"],
                "blocked": blocked,
            }
        )
        sleeve_meta[sleeve] = {
            **item["source"],
            "book": book,
            "checks": checks,
            "blocked": blocked,
            "gross_target": gross,
            "maximum_target": maximum,
            "maximum_weight_scope": weight_scope,
            "maximum_weight_value": weight_value,
            "maximum_weight_limit": item["weight_limit"],
        }
    all_blocked = all(sleeve_meta[item["sleeve"]]["blocked"] for item in resolved)
    risk_status = "blocked" if all_blocked else ("partial_block" if any_blocked else "ready")
    return sleeve_plans, sleeve_meta, all_checks, risk_status, any_blocked


def _coordinated_preview_token(
    account_id, account, positions, books, order_count, used, resolved, sleeve_meta, market_hash
) -> str:
    """Compute the deterministic preview fingerprint for a coordinated rebalance."""
    return fingerprint(
        [
            "portfolio",
            account_id,
            account["cash"],
            positions
            and sorted((p["symbol"], p["quantity"], p["market_price"]) for p in positions),
            {k: [b["capital"], b["cash"], b["holdings"]] for k, b in books.items()},
            order_count,
            used,
            [
                [
                    item["sleeve"],
                    item["signal"]["id"],
                    item["source"],
                    item["targets"],
                    item["weight_limit"],
                    sleeve_meta[item["sleeve"]]["blocked"],
                ]
                for item in resolved
            ],
            market_hash,
            RULES,
        ]
    )


def _run_coordinated_paper(
    *,
    signal_ids,
    profile="runtime",
    account_id="paper",
    preview_id=None,
    idempotency_key=None,
    confirm=False,
    execute=False,
    capital_levels=(),
):
    """Preview or atomically execute a coordinated multi-strategy rebalance."""
    if execute and not confirm:
        raise PermissionError("Paper execution requires confirmation")

    with closing(ResultStore()) as store:
        store.ensure_paper_account(account_id)
        with store.paper_transaction(read_only=not execute) as conn:
            resolved, canonical_ids, intent, key = _resolve_coordinated_signals(
                store, conn, signal_ids, profile, idempotency_key
            )
            if execute:
                if saved := load_receipt(conn, account_id, key, intent):
                    return saved
                if recovered := _recover_prior_receipt(
                    conn,
                    account_id,
                    prefix="portfolio:",
                    json_path="$.signal_ids",
                    match_value=json.dumps(canonical_ids, separators=(",", ":")),
                    key=key,
                    intent=intent,
                ):
                    return recovered
                if conflict := _find_settled_rebalance_signals(conn, account_id, canonical_ids):
                    raise PermissionError(
                        f"signal already settled on this account: {', '.join(conflict)}"
                    )
                if not preview_id:
                    raise PermissionError("preview_id is required to confirm a new rebalance")

            extra_symbols = set().union(*(item["targets"] for item in resolved))
            date, quotes, marks, positions, books, used, bought_by_sleeve, account = (
                _load_account_session(conn, store, account_id, profile, extra_symbols)
            )
            sleeve_plans, sleeve_meta, all_checks, risk_status, any_blocked = (
                _evaluate_coordinated_sleeves(resolved, account, books, date, quotes, marks)
            )
            plan = coordinated_plan(
                sleeve_plans,
                quotes,
                marks,
                used=used,
                bought_today_by_sleeve=bought_by_sleeve,
            )
            orders = plan["orders"]
            eligible = [
                (item, sleeve_meta[item["sleeve"]]["book"]["capital"])
                for item in resolved
                if not sleeve_meta[item["sleeve"]]["blocked"]
            ]
            total_cap = sum(cap for _, cap in eligible)
            combined_targets: dict[str, float] = {}
            if total_cap > 0:
                for item, cap in eligible:
                    for sym, weight in item["targets"].items():
                        combined_targets[sym] = combined_targets.get(sym, 0.0) + cap * weight / total_cap
            comparisons = _simulate_capital_levels(
                combined_targets, quotes, marks, capital_levels, None
            )

            order_count = conn.execute(
                "SELECT count(*) FROM orders WHERE account_id=?", (account_id,)
            ).fetchone()[0]
            market_hash = fingerprint([profile, date, quotes])
            marked_positions = [
                {**p, "market_price": marks.get(p["symbol"])} for p in positions
            ]
            token = _coordinated_preview_token(
                account_id,
                account,
                marked_positions,
                books,
                order_count,
                used,
                resolved,
                sleeve_meta,
                market_hash,
            )
            if execute and preview_id and preview_id != token:
                raise PermissionError("account, data or rules changed; refresh preview")

            strategies_report = {
                sleeve: {
                    **s_summary,
                    "project_id": meta["project_id"],
                    "strategy_key": meta["strategy_key"],
                    "revision": meta["revision"],
                    "source_sha256": meta["source_sha256"],
                    "capital": meta["book"]["capital"],
                    "starting_cash": meta["book"]["cash"],
                    "starting_holdings": meta["book"]["holdings"],
                    "checks": meta["checks"],
                    "risk_status": "blocked" if meta["blocked"] else "ready",
                    "allowed": not meta["blocked"],
                    "gross_target": meta["gross_target"],
                    "maximum_target": meta["maximum_target"],
                    "maximum_weight_scope": meta["maximum_weight_scope"],
                    "maximum_weight_value": meta["maximum_weight_value"],
                    "maximum_weight_limit": meta["maximum_weight_limit"],
                }
                for sleeve, s_summary in plan["strategies"].items()
                for meta in (sleeve_meta[sleeve],)
            }
            external_turnover = (
                sum(o["external_fill_quantity"] * (o["price"] or 0) for o in orders)
                / account["equity"]
                if account["equity"]
                else 0.0
            )
            gross_turnover = (
                sum(o["notional"] for o in orders) / account["equity"]
                if account["equity"]
                else 0.0
            )
            report = {
                **plan,
                "strategies": strategies_report,
                "signal_ids": canonical_ids,
                "sources": {item["sleeve"]: item["source"] for item in resolved},
                "account_id": account_id,
                "account": account,
                "profile": profile,
                "price_date": date,
                "data_sha256": market_hash,
                "rules": dict(RULES),
                "market_snapshot": quotes,
                "session_volume_already_used": used,
                "session_buys_before_execution": bought_by_sleeve,
                "risk_policy": {"version": "project-weight-v1", "gross_limit": 1.0},
                "checks": all_checks,
                "risk_status": risk_status,
                "allowed": not any_blocked,
                "preview_id": token,
                "capital_comparison": comparisons,
                "turnover": external_turnover,
                "external_turnover": external_turnover,
                "gross_turnover": gross_turnover,
            }
            if not execute:
                return report
            return _commit_settlement(
                store,
                conn,
                account_id=account_id,
                date=date,
                quotes=quotes,
                marks=marks,
                books=books,
                orders=orders,
                report=report,
                key=key,
                intent=intent,
                capital_by_sleeve={s: meta["book"]["capital"] for s, meta in sleeve_meta.items()},
                strategies_report=strategies_report,
            )


def run_paper(
    *,
    strategy_id=None,
    project_id=None,
    strategy_key=None,
    signal_id=None,
    signal_ids=None,
    profile="runtime",
    account_id="paper",
    preview_id=None,
    idempotency_key=None,
    confirm=False,
    execute=False,
    manual=None,
    capital_levels=(),
):
    """Preview or atomically execute a paper rebalance, coordinated rebalance, or manual order."""
    if signal_ids:
        if manual or signal_id or project_id or strategy_id or strategy_key:
            raise ValueError(
                "signal_ids cannot be combined with signal_id, project_id, strategy_id, strategy_key, or manual"
            )
        return _run_coordinated_paper(
            signal_ids=signal_ids,
            profile=profile,
            account_id=account_id,
            preview_id=preview_id,
            idempotency_key=idempotency_key,
            confirm=confirm,
            execute=execute,
            capital_levels=capital_levels,
        )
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
                if recovered := _recover_prior_receipt(
                    conn,
                    account_id,
                    prefix="rebalance:",
                    json_path="$.signal_id",
                    match_value=signal["id"],
                    key=key,
                    intent=intent,
                ):
                    return recovered
                if conflict := _find_settled_rebalance_signals(conn, account_id, [signal["id"]]):
                    raise PermissionError(
                        f"signal already settled on this account: {', '.join(conflict)}"
                    )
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

            turnover = (
                sum(o["notional"] for o in orders) / account["equity"]
                if account["equity"]
                else 0.0
            )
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
                "turnover": turnover,
                "external_turnover": turnover,
                "gross_turnover": turnover,
            }
            if not execute:
                return report
            return _commit_settlement(
                store,
                conn,
                account_id=account_id,
                date=date,
                quotes=quotes,
                marks=marks,
                books=books,
                orders=orders,
                report=report,
                key=key,
                intent=intent,
                sleeve=sleeve,
                signal_id=report["signal_id"],
                capital_by_sleeve={sleeve: book["capital"]},
                manual=bool(manual),
            )

"""Audit retention: prune old rows, never the history an order points to."""

from __future__ import annotations

from datetime import datetime, timezone

from alphalab import ResultStore
from scripts.prune_paper_risk_audit import main

CUTOFF = "2025-01-01 00:00:00"
OLD = "2020-01-01 00:00:00"
NEW = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def snapshot(store: ResultStore, ident: str, taken_at: str) -> None:
    store.save_risk_snapshot(
        {
            "id": ident,
            "account_id": "paper",
            "taken_at": taken_at,
            "price_date": "2020-01-01",
            "cash": 1_000_000.0,
            "equity": 1_000_000.0,
            "gross_exposure": 0.0,
            "policy_id": "account:paper",
            "policy_version": 1,
            "positions": [],
            "prices": {},
            "sha256": "0" * 64,
        }
    )


def evaluation(store: ResultStore, ident: str, snapshot_id: str, created_at: str) -> None:
    store.save_risk_evaluation(
        {
            "id": ident,
            "account_id": "paper",
            "door": "test",
            "snapshot_id": snapshot_id,
            "policy_id": "account:paper",
            "policy_version": 1,
            "verdict": "ready",
            "findings": [],
            "orders": [],
            "created_at": created_at,
        }
    )


def build_store(tmp_path) -> ResultStore:
    store = ResultStore(tmp_path / "audit.db")
    # Old, but named by an order: this is the explanation of a fill.
    snapshot(store, "snap-keep", OLD)
    evaluation(store, "eval-keep", "snap-keep", OLD)
    store.save_paper_order(
        "AAA", "buy", 100.0, 10.0, account_id="paper", risk_evaluation_id="eval-keep"
    )
    # Old and unreferenced.
    snapshot(store, "snap-drop", OLD)
    evaluation(store, "eval-drop", "snap-drop", OLD)
    # Old orphan snapshot and an old analysis.
    snapshot(store, "snap-orphan", OLD)
    store.save_risk_analysis(
        {
            "input_hash": "old-hash",
            "account_id": "paper",
            "price_date": None,
            "method": "holdings_risk_v3",
            "inputs": {},
            "result": {},
            "created_at": OLD,
        }
    )
    # Current rows must survive.
    snapshot(store, "snap-new", NEW)
    evaluation(store, "eval-new", "snap-new", NEW)
    return store


def test_counts_describe_what_is_old_and_what_is_protected(tmp_path):
    store = build_store(tmp_path)
    try:
        counts = store.risk_audit_counts(CUTOFF)
        assert counts["risk_evaluations"] == 2
        assert counts["protected_evaluations"] == 1
        assert counts["risk_snapshots"] == 3
        assert counts["risk_analyses"] == 1
    finally:
        store.close()


def test_pruning_keeps_the_history_an_order_points_to(tmp_path):
    store = build_store(tmp_path)
    try:
        deleted = store.prune_risk_audit(CUTOFF)

        assert deleted["risk_evaluations"] == 1
        assert deleted["risk_analyses"] == 1

        assert store.get_risk_evaluation("eval-keep") is not None
        assert store.get_risk_evaluation("eval-drop") is None
        assert store.get_risk_evaluation("eval-new") is not None

        assert store.get_risk_snapshot("snap-keep") is not None
        assert store.get_risk_snapshot("snap-drop") is None
        assert store.get_risk_snapshot("snap-orphan") is None
        assert store.get_risk_snapshot("snap-new") is not None

        assert store.get_risk_analysis("old-hash") is None

        orders = store.list_orders(limit=10, account_id="paper")
        assert orders.iloc[0]["risk_evaluation_id"] == "eval-keep"
    finally:
        store.close()


def test_the_script_is_a_dry_run_unless_apply_is_given(tmp_path):
    database = tmp_path / "audit.db"
    store = build_store(tmp_path)
    store.close()

    assert main(["--older-than-days", "30", "--database", str(database)]) == 0

    check = ResultStore(database)
    try:
        assert check.get_risk_evaluation("eval-drop") is not None
        assert check.get_risk_snapshot("snap-orphan") is not None
    finally:
        check.close()

    assert main(["--older-than-days", "30", "--database", str(database), "--apply"]) == 0

    check = ResultStore(database)
    try:
        assert check.get_risk_evaluation("eval-drop") is None
        assert check.get_risk_evaluation("eval-keep") is not None
        assert check.get_risk_snapshot("snap-keep") is not None
    finally:
        check.close()

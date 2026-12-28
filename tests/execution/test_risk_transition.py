"""Transition windows, pre-existing breaches, and the publish-time impact.

A policy that tightens a state limit can leave an account in breach. These tests
pin the three behaviours that make that survivable:

* a breach is labelled ``pre_existing`` instead of looking like a new one;
* a dated transition window lets the account improve without blocking it, while
  still refusing any trade that enlarges the breach;
* publishing reports the impact against the account as it stands now.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from alphalab import ResultStore
from alphalab.execution.risk_guard import AccountSnapshot, PositionSnapshot, evaluate
from alphalab.execution.risk_policy import (
    PauseRules,
    RiskLimits,
    RiskPolicy,
    RiskPolicyError,
    TransitionRules,
    default_policy,
    policy_from_payload,
)
from apps.api.services.result_service import _policy_impact


def make_policy(*, transition: TransitionRules | None = None, **limits) -> RiskPolicy:
    values = {
        "max_order_value": 1_000_000.0,
        "max_order_weight": 1.0,
        "max_position_weight": 1.0,
        "max_gross_exposure": 1.0,
        "min_cash_weight": 0.0,
        "max_turnover": 2.0,
        "max_participation": None,
        "volume_lookback_days": 20,
    }
    values.update(limits)
    return RiskPolicy(
        policy_id="account:paper",
        version=2,
        limits=RiskLimits(**values),
        pause=PauseRules(),
        transition=transition or TransitionRules(),
        reason="Test policy",
    )


def make_snapshot(
    cash: float,
    positions: list[tuple[str, float, float]],
    *,
    equity: float | None = None,
    nav: tuple[tuple[str, float], ...] = (),
) -> AccountSnapshot:
    items = tuple(
        PositionSnapshot(
            symbol=symbol,
            quantity=quantity,
            avg_cost=price,
            price=price,
            market_value=quantity * price,
        )
        for symbol, quantity, price in positions
    )
    return AccountSnapshot(
        account_id="paper",
        cash=cash,
        initial_cash=1_000_000.0,
        equity=equity if equity is not None else cash + sum(quantity * price for _, quantity, price in positions),
        positions=items,
        prices={symbol: price for symbol, _, price in positions},
        price_date="2026-11-05",
        nav=nav,
    )


def cash_15_percent() -> AccountSnapshot:
    """15% cash, one position of 850,000 at 100."""
    return make_snapshot(150_000.0, [("AAA", 8_500.0, 100.0)])


def order(action: str, quantity: float = 200.0) -> dict:
    return {"symbol": "AAA", "action": action, "quantity": quantity, "price": 100.0}


def future_window() -> TransitionRules:
    return TransitionRules(enabled=True, until=(date.today() + timedelta(days=30)).isoformat())


# -- pre-existing breaches -------------------------------------------------


def test_a_buy_is_marked_as_worsening_a_preexisting_breach():
    policy = make_policy(min_cash_weight=0.20)
    verdict = evaluate(policy, cash_15_percent(), [order("buy")], door="manual_order")

    assert verdict.allowed is False
    finding = next(item for item in verdict.blocking if item.rule == "min_cash_weight")
    assert finding.pre_existing is True
    assert verdict.account_compliant is False
    assert verdict.as_dict()["account_compliant"] is False


def test_a_breach_created_by_the_order_is_not_pre_existing():
    snapshot = make_snapshot(300_000.0, [("AAA", 7_000.0, 100.0)])
    policy = make_policy(min_cash_weight=0.20, max_position_weight=0.80)
    verdict = evaluate(policy, snapshot, [order("buy", 2_500.0)], door="manual_order")

    assert verdict.allowed is False
    finding = next(item for item in verdict.blocking if item.rule == "max_position_weight")
    assert finding.pre_existing is False
    assert verdict.account_compliant is True


# -- the transition window -------------------------------------------------


def test_transition_allows_a_partial_improvement_with_a_warning():
    policy = make_policy(min_cash_weight=0.20, transition=future_window())
    verdict = evaluate(policy, cash_15_percent(), [order("sell")], door="manual_order")

    assert verdict.allowed is True
    assert verdict.transition_active is True
    assert verdict.transition_downgraded == ("min_cash_weight",)
    assert not verdict.blocking
    warning = next(item for item in verdict.warnings if item.rule == "min_cash_weight")
    assert warning.pre_existing is True
    assert "Transition until" in warning.message
    assert verdict.as_dict()["transition"]["active"] is True


def test_transition_refuses_a_trade_that_enlarges_the_breach():
    policy = make_policy(min_cash_weight=0.20, transition=future_window())
    verdict = evaluate(policy, cash_15_percent(), [order("buy")], door="manual_order")

    assert verdict.allowed is False
    finding = next(item for item in verdict.blocking if item.rule == "min_cash_weight")
    assert finding.pre_existing is True
    assert "do not enlarge" in finding.message
    # The window is not a blanket exemption: the rule stays blocking.
    assert verdict.transition_downgraded == ()


def test_transition_expires_to_the_day():
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    policy = make_policy(
        min_cash_weight=0.20, transition=TransitionRules(enabled=True, until=yesterday)
    )
    verdict = evaluate(policy, cash_15_percent(), [order("sell")], door="manual_order")

    assert verdict.allowed is False
    assert verdict.transition_active is False
    assert verdict.transition_downgraded == ()


def test_transition_never_excuses_a_flow_limit():
    policy = make_policy(
        min_cash_weight=0.20, max_order_value=10_000.0, transition=future_window()
    )
    verdict = evaluate(policy, cash_15_percent(), [order("sell")], door="manual_order")

    assert verdict.allowed is False
    assert [item.rule for item in verdict.blocking] == ["max_order_value"]
    # The cash breach improved, so that one was downgraded; the order cap was not.
    assert verdict.transition_downgraded == ("min_cash_weight",)


def test_transition_does_not_hide_a_pause_breach():
    policy = make_policy(min_cash_weight=0.20, transition=future_window())
    snapshot = make_snapshot(
        940_000.0,
        [],
        nav=(("2026-11-04", 1_000_000.0), ("2026-11-05", 940_000.0)),
    )
    verdict = evaluate(policy, snapshot, [{"symbol": "AAA", "action": "buy", "quantity": 100, "price": 100.0}])

    assert verdict.allowed is False
    assert any(item.rule == "pause_trigger" for item in verdict.blocking)
    assert verdict.account_compliant is False


def test_transition_checks_concentration_per_symbol_not_on_the_average():
    """A trade may not move the breach to another name while the worst weight stays level."""
    snapshot = make_snapshot(10_000.0, [("AAA", 6_000.0, 100.0), ("BBB", 4_000.0, 100.0)])
    policy = make_policy(max_position_weight=0.50, transition=future_window())
    orders = [
        {"symbol": "AAA", "action": "sell", "quantity": 2_000.0, "price": 100.0},
        {"symbol": "BBB", "action": "buy", "quantity": 2_000.0, "price": 100.0},
    ]
    verdict = evaluate(policy, snapshot, orders, door="manual_order")

    assert verdict.allowed is False
    assert [item.rule for item in verdict.blocking] == ["max_position_weight"]
    assert verdict.transition_downgraded == ()


def test_transition_allows_a_concentration_improvement_without_a_new_breach():
    snapshot = make_snapshot(100_000.0, [("AAA", 6_000.0, 100.0), ("BBB", 3_000.0, 100.0)])
    policy = make_policy(max_position_weight=0.50, transition=future_window())
    verdict = evaluate(
        policy,
        snapshot,
        [{"symbol": "AAA", "action": "sell", "quantity": 1_000.0, "price": 100.0}],
        door="manual_order",
    )

    assert verdict.allowed is True
    assert verdict.transition_downgraded == ("max_position_weight",)
    warning = next(item for item in verdict.warnings if item.rule == "max_position_weight")
    assert warning.pre_existing is True


# -- policy validation and persistence -------------------------------------


def test_transition_rules_reject_an_unusable_window():
    with pytest.raises(RiskPolicyError, match="until"):
        TransitionRules(enabled=True)
    with pytest.raises(RiskPolicyError, match="YYYY-MM-DD"):
        TransitionRules(enabled=True, until="next month")
    with pytest.raises(RiskPolicyError, match="mode"):
        TransitionRules(enabled=True, until="2099-01-01", mode="forgiving")
    with pytest.raises(RiskPolicyError, match="disabled"):
        TransitionRules(enabled=False, until="2099-01-01")
    with pytest.raises(RiskPolicyError, match="transition does not accept"):
        TransitionRules.from_dict({"enabled": False, "forever": True})


def test_transition_round_trips_through_record_and_payload():
    window = future_window()
    policy = default_policy().revise(reason="Give the account a window", transition=window.as_dict())
    restored = RiskPolicy.from_record(policy.to_record())

    assert restored.transition == window
    assert restored.to_json()["transition"]["until"] == window.until

    published = policy_from_payload(
        {"reason": "Start the window", "transition": window.as_dict()}, base=default_policy()
    )
    assert published.version == default_policy().version + 1
    assert published.transition == window


def test_revise_counts_a_transition_as_a_real_change():
    window = future_window()
    policy = default_policy().revise(reason="Window", transition=window.as_dict())
    assert policy.transition == window
    assert policy.version == 2
    with pytest.raises(RiskPolicyError, match="changes nothing"):
        policy.revise(reason="Same window", transition=window.as_dict())
    assert default_policy().transition.enabled is False


def test_store_persists_the_transition_and_never_rewrites_it(tmp_path):
    store = ResultStore(tmp_path / "risk.db")
    try:
        window = future_window()
        policy = default_policy().revise(reason="Window", transition=window.as_dict())
        stored = store.save_risk_policy(policy.to_record())

        assert stored["transition"]["enabled"] is True
        assert stored["transition"]["until"] == window.until
        assert store.list_risk_policy_versions(policy.policy_id)[-1]["transition"]["until"] == window.until

        with pytest.raises(ValueError, match="different content"):
            store.save_risk_policy(
                {**policy.to_record(), "transition": {"enabled": False, "until": None, "mode": "not_worse"}}
            )
    finally:
        store.close()


# -- the publish-time impact ------------------------------------------------


def test_impact_reports_the_limits_the_account_already_breaches():
    policy = make_policy(min_cash_weight=0.20, max_position_weight=0.80)
    account = {
        "cash": 150_000.0,
        "market_value": 850_000.0,
        "equity": 1_000_000.0,
        "updated_at": "2026-11-05 10:00:00",
    }
    impact = _policy_impact(policy, account, [{"market_value": 850_000.0}])

    assert impact["evaluated"] is True
    assert impact["would_block_trades"] is True
    rules = {item["rule"] for item in impact["breaches"]}
    assert rules == {"min_cash_weight", "max_position_weight"}
    assert impact["limits"]["min_cash_weight"]["current"] == pytest.approx(0.15)
    assert impact["limits"]["min_cash_weight"]["limit"] == pytest.approx(0.20)
    assert impact["as_of"] == "2026-11-05 10:00:00"


def test_impact_is_empty_when_the_account_already_complies():
    policy = make_policy(min_cash_weight=0.10, max_position_weight=0.80)
    account = {"cash": 300_000.0, "market_value": 700_000.0, "equity": 1_000_000.0}
    impact = _policy_impact(policy, account, [{"market_value": 700_000.0}])

    assert impact["evaluated"] is True
    assert impact["breaches"] == []
    assert impact["would_block_trades"] is False


def test_impact_refuses_to_guess_without_equity():
    impact = _policy_impact(make_policy(min_cash_weight=0.20), {"cash": 0.0, "equity": 0.0}, [])

    assert impact["evaluated"] is False
    assert impact["breaches"] == []
    assert "equity" in impact["reason"]

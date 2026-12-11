"""The price-freshness rule: stale prices are refused, unknown ages are warned.

The limit is optional and off by default, so enabling it is a recorded policy
change rather than a silent behaviour change.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from alphalab.execution.risk_guard import AccountSnapshot, evaluate
from alphalab.execution.risk_policy import (
    PauseRules,
    RiskLimits,
    RiskPolicy,
    RiskPolicyError,
)

TODAY = date(2026, 12, 9)
ORDER = {"symbol": "AAA", "action": "buy", "quantity": 100.0, "price": 100.0}


def make_policy(**limits) -> RiskPolicy:
    values = {
        "max_order_value": 1_000_000.0,
        "max_order_weight": 1.0,
        "max_position_weight": 1.0,
        "max_gross_exposure": 1.0,
        "min_cash_weight": 0.0,
        "max_turnover": 2.0,
        "max_participation": None,
        "volume_lookback_days": 20,
        "max_price_age_days": None,
    }
    values.update(limits)
    return RiskPolicy(
        policy_id="account:paper",
        version=2,
        limits=RiskLimits(**values),
        pause=PauseRules(),
        reason="Test policy",
    )


def snapshot(price_date: str | None) -> AccountSnapshot:
    return AccountSnapshot(
        account_id="paper",
        cash=1_000_000.0,
        initial_cash=1_000_000.0,
        equity=1_000_000.0,
        prices={"AAA": 100.0},
        price_date=price_date,
    )


def check_detail(verdict, name: str) -> str:
    return next(item["detail"] for item in verdict.checks if item["name"] == name)


def test_a_fresh_price_date_passes():
    policy = make_policy(max_price_age_days=7)
    verdict = evaluate(policy, snapshot((TODAY - timedelta(days=1)).isoformat()), [ORDER], today=TODAY)

    assert verdict.allowed is True
    assert not verdict.blocking
    assert check_detail(verdict, "price_freshness") == "1 day(s) old / limit 7"


def test_a_stale_price_date_is_blocked():
    policy = make_policy(max_price_age_days=7)
    verdict = evaluate(policy, snapshot((TODAY - timedelta(days=30)).isoformat()), [ORDER], today=TODAY)

    assert verdict.allowed is False
    finding = next(item for item in verdict.blocking if item.rule == "price_freshness")
    assert finding.observed == 30.0
    assert finding.limit == 7.0
    assert "30 day(s) old" in finding.message
    assert finding.pre_existing is False


def test_the_limit_is_inclusive():
    policy = make_policy(max_price_age_days=7)
    verdict = evaluate(policy, snapshot((TODAY - timedelta(days=7)).isoformat()), [ORDER], today=TODAY)

    assert verdict.allowed is True


def test_without_a_limit_a_stale_date_is_ignored():
    policy = make_policy(max_price_age_days=None)
    verdict = evaluate(policy, snapshot("2020-01-01"), [ORDER], today=TODAY)

    assert verdict.allowed is True
    assert check_detail(verdict, "price_freshness") == "disabled"


@pytest.mark.parametrize("value", [None, "", "not-a-date", "2999-01-01"])
def test_an_unknown_price_date_is_a_warning_not_a_guess(value):
    policy = make_policy(max_price_age_days=7)
    verdict = evaluate(policy, snapshot(value), [ORDER], today=TODAY)

    assert verdict.allowed is True
    assert any(item.rule == "price_date_unknown" for item in verdict.warnings)
    assert not verdict.blocking


def test_the_limit_rejects_impossible_values():
    with pytest.raises(RiskPolicyError, match="max_price_age_days"):
        RiskLimits(max_price_age_days=-1)
    with pytest.raises(RiskPolicyError, match="max_price_age_days"):
        RiskLimits(max_price_age_days=True)
    assert RiskLimits(max_price_age_days=None).max_price_age_days is None


def test_the_limit_survives_the_policy_record():
    policy = make_policy(max_price_age_days=14)
    restored = RiskPolicy.from_record(policy.to_record())

    assert restored.limits.max_price_age_days == 14
    assert restored.limits == policy.limits

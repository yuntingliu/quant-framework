from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from alphalab.pods.contracts import DeskRules
from alphalab.pods.desk import ACTIVE, BENCHED, WAITING, WARNED, DeskState, cap_shares, review
from alphalab.pods.planted import World, run_policy, simulate

RULES = DeskRules(conviction=4.0)
NO_CUTS = replace(RULES, warn_drawdown=99.0, cut_drawdown=99.0)


def noise(seed: int, days: int = 504, pods: int = 6, funds: int = 1) -> np.ndarray:
    return np.random.default_rng(seed).normal(0, 0.01, (funds, days, pods))


def decide(active, rules=NO_CUTS, number=0):
    return review(active, number, DeskState.fresh(active.shape[0], active.shape[2]), rules)


def test_equal_split_until_there_is_enough_history():
    verdict = decide(noise(1, days=RULES.min_history - 1))
    np.testing.assert_allclose(verdict.shares, 1 / 6)
    assert (verdict.status == WAITING).all()


@pytest.mark.parametrize("seed", range(8))
def test_shares_are_always_a_legal_split(seed):
    rules = replace(RULES, warn_drawdown=0.3, cut_drawdown=0.6)
    active = noise(seed, funds=20)
    verdict = decide(active, rules)
    np.testing.assert_allclose(verdict.shares.sum(axis=1), 1.0)
    assert (verdict.shares >= 0).all()
    live = (verdict.shares > 0).sum(axis=1)
    assert (verdict.shares.max(axis=1) <= np.maximum(rules.max_share, 1 / live) + 1e-9).all()


def test_better_record_earns_more_money():
    active = noise(2)
    active[0, :, 0] += 0.0012
    verdict = decide(active)
    assert verdict.shares[0, 0] == verdict.shares.max()


def test_short_records_are_doubted_more():
    active = noise(3)
    active[0, :, 0] += 0.001
    short, long = decide(active[:, -130:]), decide(active)
    trust = lambda v: v.skill[0, 0] / v.measured[0, 0]  # noqa: E731
    assert trust(short) < trust(long) < 1


def test_copycats_share_one_seat():
    active = noise(4)
    active[0, :, 1] = active[0, :, 0] + np.random.default_rng(5).normal(0, 0.001, 504)
    equal_view = replace(NO_CUTS, conviction=0.0, max_share=1.0)
    verdict = decide(active, equal_view)
    assert verdict.seats[0, 0] == verdict.seats[0, 1] == 2
    together = verdict.shares[0, 0] + verdict.shares[0, 1]
    assert together == pytest.approx(verdict.shares[0, 2:].mean(), rel=0.15)


def test_copies_of_copies_are_one_group():
    base = noise(6, pods=4)
    rng = np.random.default_rng(7)
    base[0, :, 1] = base[0, :, 0] + rng.normal(0, 0.007, 504)
    base[0, :, 2] = base[0, :, 1] + rng.normal(0, 0.007, 504)
    verdict = decide(base)
    assert list(verdict.seats[0]) == [3, 3, 3, 1]


def test_losing_pod_is_warned_then_benched_then_allowed_back():
    rules = replace(RULES, warn_drawdown=1.0, cut_drawdown=1.5, bench_reviews=2, conviction=0.0)
    active = noise(8, days=900, pods=4) * 0.3
    active[0, 400:520, 0] -= 0.0008
    state = DeskState.fresh(1, 4)
    seen = []
    for number, day in enumerate(range(200, 900, 21)):
        verdict = review(active[:, :day], number, state, rules)
        seen.append(int(verdict.status[0, 0]))
        if seen[-1] == BENCHED:
            assert verdict.shares[0, 0] == 0
    assert WARNED in seen and BENCHED in seen
    first = seen.index(BENCHED)
    assert seen[first:first + 2] == [BENCHED, BENCHED]
    assert ACTIVE in seen[first + 2:]


def test_nothing_after_the_review_can_matter():
    drawn = simulate(World(sessions=600), 5, seed=9)
    changed = drawn.active.copy()
    changed[:, 420:] = 0.05
    before = run_policy(drawn.active, "desk", RULES)
    after = run_policy(changed, "desk", RULES)
    known = before.reviews <= 420
    np.testing.assert_array_equal(before.shares[:, known], after.shares[:, known])
    np.testing.assert_array_equal(before.fund[:, :420], after.fund[:, :420])


def test_many_funds_at_once_give_the_same_answer_as_one_at_a_time():
    drawn = simulate(World(sessions=500), 4, seed=10)
    together = run_policy(drawn.active, "desk", RULES)
    for i in range(4):
        single = run_policy(drawn.active[[i]], "desk", RULES)
        np.testing.assert_allclose(single.fund[0], together.fund[i], atol=1e-13)


def test_cap_hands_the_excess_to_the_others():
    out = cap_shares(np.array([[8.0, 1.0, 1.0, 0.0]]), 0.4)
    np.testing.assert_allclose(out, [[0.4, 0.3, 0.3, 0.0]])
    np.testing.assert_allclose(cap_shares(np.zeros((1, 4)), 0.4), 0.25)
    np.testing.assert_allclose(cap_shares(np.array([[1.0, 0, 0, 0]]), 0.25), [[1, 0, 0, 0]])


@pytest.mark.parametrize("change", [
    {"min_history": 600}, {"prior_skill": 0}, {"conviction": -1}, {"copycat_correlation": 1.2},
    {"warn_drawdown": 2, "cut_drawdown": 1}, {"max_share": 0}, {"review_sessions": 0}])
def test_nonsense_rules_are_refused(change):
    with pytest.raises(ValueError):
        DeskRules(**change)


def test_planted_skill_is_what_it_says():
    world = World(sessions=2520, skilled=(5, 5), skill=(1.0, 1.0), unskilled=0.0,
                  breaks_per_year=(0, 0))
    drawn = simulate(world, 60, seed=11)
    ratio = drawn.active.mean(axis=1) / drawn.active.std(axis=1) * np.sqrt(252)
    assert ratio[drawn.skilled].mean() == pytest.approx(1.0, abs=0.06)
    assert ratio[~drawn.skilled].mean() == pytest.approx(0.0, abs=0.06)

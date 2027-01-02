"""Simulated pods whose true skill is known, so the desk's judgement can be marked.

Nothing here uses real pod results. The desk's rules are chosen on these funds only.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .contracts import TRADING_DAYS, DeskRules
from .desk import DeskState, cap_shares, review

MOVE_COST = 0.0030
SWING_CHARGE = 10.0


@dataclass(frozen=True)
class World:
    """What kind of fund to simulate. Ranges are drawn fresh for every fund."""

    pods: int = 10
    sessions: int = 1092
    skilled: tuple[int, int] = (0, 4)
    skill: tuple[float, float] = (0.25, 1.25)
    unskilled: float = -0.3
    breaks_per_year: tuple[float, float] = (0.0, 0.5)
    broken_skill: float = -0.5
    volatility: tuple[float, float] = (0.06, 0.18)
    copycats: bool = True


@dataclass(frozen=True)
class Funds:
    active: np.ndarray
    skilled: np.ndarray
    true_skill: np.ndarray


def simulate(world: World, funds: int, seed: int) -> Funds:
    """Draw ``active[fund, session, pod]`` with fat tails, shared swings and copycat pairs."""

    rng = np.random.default_rng(seed)
    w, t, p = funds, world.sessions, world.pods
    number = rng.integers(world.skilled[0], world.skilled[1] + 1, size=w)
    order = np.argsort(rng.random((w, p)), axis=1)
    skilled = order < number[:, None]
    skill = np.where(skilled, rng.uniform(*world.skill, size=(w, p)), world.unskilled)
    rows = np.arange(w)
    pair = np.argsort(rng.random((w, p)), axis=1)[:, :2]
    original, copy = pair[:, 0], pair[:, 1]
    hazard = rng.uniform(*world.breaks_per_year, size=(w, 1)) / TRADING_DAYS
    with np.errstate(divide="ignore"):
        life = np.where(hazard > 0, rng.exponential(1.0, (w, p)) / np.maximum(hazard, 1e-12), np.inf)
    if world.copycats:
        # One pod secretly runs another pod's book, so it shares that pod's skill and fate.
        skilled[rows, copy], skill[rows, copy] = skilled[rows, original], skill[rows, original]
        life[rows, copy] = life[rows, original]
    alive = np.arange(t)[None, :, None] < life[:, None, :]
    true_skill = np.where(skilled[:, None, :] & ~alive, world.broken_skill, skill[:, None, :])

    loads = rng.normal(0.0, 0.35, (w, p, 3))
    if world.copycats:
        loads[rows, copy] = loads[rows, original]
    common = rng.standard_t(5, (w, t, 3)) / np.sqrt(5 / 3)
    own = rng.standard_t(5, (w, t, p)) / np.sqrt(5 / 3)
    if world.copycats:
        own[rows, :, copy] = 0.9 * own[rows, :, original] + np.sqrt(1 - 0.81) * own[rows, :, copy]
    noise = common @ loads.transpose(0, 2, 1) + own
    noise /= np.sqrt(1.0 + (loads**2).sum(axis=2))[:, None, :]
    volatility = rng.uniform(*world.volatility, size=(w, 1, p))
    active = volatility * (true_skill / TRADING_DAYS + noise / np.sqrt(TRADING_DAYS))
    return Funds(active, skilled, true_skill)


def equal_split(active: np.ndarray, number: int, state: object, rules: DeskRules) -> np.ndarray:
    funds, _, pods = active.shape
    return np.full((funds, pods), 1.0 / pods)


def chase(active: np.ndarray, number: int, state: object, rules: DeskRules) -> np.ndarray:
    """What an impatient boss does: back last year's three best pods."""

    funds, seen, pods = active.shape
    if seen < rules.min_history:
        return np.full((funds, pods), 1.0 / pods)
    recent = active[:, -TRADING_DAYS:].sum(axis=1)
    top = np.argsort(np.argsort(-recent, axis=1), axis=1) < min(3, pods)
    return top / top.sum(axis=1, keepdims=True)


def calm(active: np.ndarray, number: int, state: object, rules: DeskRules) -> np.ndarray:
    """Give every pod the same risk, ignoring results."""

    funds, seen, pods = active.shape
    if seen < rules.min_history:
        return np.full((funds, pods), 1.0 / pods)
    window = active[:, -rules.lookback:]
    return cap_shares(1.0 / np.maximum(window.std(axis=1, ddof=1), 1e-9), rules.max_share)


def desk(active: np.ndarray, number: int, state: DeskState, rules: DeskRules) -> np.ndarray:
    return review(active, number, state, rules).shares


POLICIES = {"equal": equal_split, "chase": chase, "calm": calm, "desk": desk}


@dataclass(frozen=True)
class Outcome:
    fund: np.ndarray
    shares: np.ndarray
    reviews: np.ndarray


def run_policy(active: np.ndarray, policy: str, rules: DeskRules) -> Outcome:
    """Run one allocation policy over every simulated fund at once."""

    funds, sessions, pods = active.shape
    state = DeskState.fresh(funds, pods)
    fund = np.zeros((funds, sessions))
    reviews = np.arange(0, sessions, rules.review_sessions)
    history = np.zeros((funds, len(reviews), pods))
    current = np.full((funds, pods), 1.0 / pods)
    for number, day in enumerate(reviews):
        shares = POLICIES[policy](active[:, :day], number, state, rules)
        moved = np.abs(shares - current).sum(axis=1) / 2
        stop = min(day + rules.review_sessions, sessions)
        # The desk decides after the close, so new shares earn from the next session on.
        fund[:, day:stop] = (active[:, day:stop] @ shares[:, :, None])[:, :, 0]
        fund[:, day] -= moved * MOVE_COST
        history[:, number] = current = shares
    return Outcome(fund, history, reviews)


def score(outcome: Outcome) -> dict[str, np.ndarray]:
    mean = outcome.fund.mean(axis=1) * TRADING_DAYS
    volatility = outcome.fund.std(axis=1, ddof=1) * np.sqrt(TRADING_DAYS)
    equity = np.cumsum(outcome.fund, axis=1)
    fall = (np.maximum.accumulate(np.maximum(equity, 0.0), axis=1) - equity).max(axis=1)
    # A ratio would reward a hopeless fund for swinging more, so risk is charged for directly.
    worth = mean - SWING_CHARGE / 2 * volatility**2
    return {"annual": mean, "volatility": volatility, "worth": worth, "fall": fall}


__all__ = ["Funds", "MOVE_COST", "Outcome", "POLICIES", "SWING_CHARGE", "World", "run_policy", "score", "simulate"]

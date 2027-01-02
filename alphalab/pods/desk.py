"""The central desk: decides how much of the fund each pod gets.

The rules are plain arithmetic on past results. No model, and no AI, moves money. They run on
many funds at once (first axis), so the simulated funds used to choose the rules and the real
fund go through exactly the same code.

1. Doubt the record. A pod's measured skill is pulled toward zero by how short its history is.
2. Lean toward pods with better doubted skill, and give wild pods less money.
3. Make copycats share. Pods whose results move together split one seat.
4. Limit losses. A pod far below its own peak is halved, then benched.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .contracts import TRADING_DAYS, DeskRules


@dataclass
class DeskState:
    """What the desk must remember between reviews."""

    benched_until: np.ndarray
    peak: np.ndarray
    seen: int = 0

    @classmethod
    def fresh(cls, funds: int, pods: int) -> DeskState:
        return cls(np.zeros((funds, pods), dtype=int), np.zeros((funds, pods)))


@dataclass(frozen=True)
class DeskDecision:
    shares: np.ndarray
    skill: np.ndarray
    measured: np.ndarray
    drawdown: np.ndarray
    seats: np.ndarray
    status: np.ndarray


ACTIVE, WARNED, BENCHED, WAITING = 0, 1, 2, 3
STATUS_NAMES = ("active", "warned", "benched", "waiting")


def _correlation(window: np.ndarray) -> np.ndarray:
    centred = window - window.mean(axis=1, keepdims=True)
    scale = np.sqrt((centred**2).sum(axis=1))
    cross = centred.transpose(0, 2, 1) @ centred
    floor = np.maximum(scale[:, :, None] * scale[:, None, :], 1e-300)
    return cross / floor


def _seat_sizes(correlation: np.ndarray, threshold: float) -> np.ndarray:
    """Number of pods in each pod's group, joining pods linked by a chain of copies."""

    linked = correlation >= threshold
    pods = correlation.shape[1]
    linked = linked | np.eye(pods, dtype=bool)
    steps = 1
    while steps < pods:
        linked = (linked.astype(float) @ linked.astype(float)) > 0
        steps *= 2
    return linked.sum(axis=2)


def cap_shares(shares: np.ndarray, cap: float) -> np.ndarray:
    """Scale to one and hand any excess above ``cap`` to the uncapped pods."""

    funds, pods = shares.shape
    out = np.zeros_like(shares)
    for w in range(funds):
        row = np.maximum(shares[w], 0.0)
        live = row > 0
        if not live.any():
            out[w] = 1.0 / pods
            continue
        limit = max(cap, 1.0 / live.sum())
        fixed = np.zeros(pods, dtype=bool)
        value = np.zeros(pods)
        while True:
            free = live & ~fixed
            left = 1.0 - limit * fixed.sum()
            if not free.any():
                break
            value[free] = row[free] / row[free].sum() * left
            over = free & (value > limit + 1e-12)
            if not over.any():
                break
            fixed |= over
            value[over] = limit
        out[w] = value / value.sum()
    return out


def review(active: np.ndarray, number: int, state: DeskState, rules: DeskRules) -> DeskDecision:
    """Decide shares from ``active[fund, session, pod]``: past results minus the market's.

    ``active`` must end at the decision session. Nothing after it is visible here.
    """

    funds, seen, pods = active.shape
    equity = np.cumsum(np.log1p(np.maximum(active, -0.99)), axis=1)
    now = equity[:, -1] if seen else np.zeros((funds, pods))
    equal = np.full((funds, pods), 1.0 / pods)
    if seen < rules.min_history:
        zeros = np.zeros((funds, pods))
        return DeskDecision(equal, zeros, zeros, zeros, np.ones((funds, pods), dtype=int),
                            np.full((funds, pods), WAITING))

    window = active[:, -rules.lookback:]
    years = window.shape[1] / TRADING_DAYS
    spread = window.std(axis=1, ddof=1)
    volatility = np.maximum(spread * np.sqrt(TRADING_DAYS), 1e-6)
    measured = window.mean(axis=1) * TRADING_DAYS / volatility
    trust = rules.prior_skill**2 / (rules.prior_skill**2 + 1.0 / years)
    skill = measured * trust

    seats = _seat_sizes(_correlation(window), rules.copycat_correlation)
    typical = np.median(volatility, axis=1, keepdims=True)
    want = np.exp(rules.conviction * skill) * np.clip(typical / volatility, 0.5, 2.0) / seats

    # Falls are measured in units of the pod's own yearly swing, so calm and wild pods
    # face the same test. The peak restarts when a benched pod returns.
    state.peak = np.maximum(state.peak, equity[:, state.seen:].max(axis=1))
    returning = (state.benched_until > 0) & (number >= state.benched_until)
    state.peak = np.where(returning, now, state.peak)
    state.benched_until = np.where(returning, 0, state.benched_until)
    state.seen = seen
    drawdown = np.maximum(state.peak - now, 0.0) / volatility
    already = state.benched_until > 0
    cut = ~already & (drawdown >= rules.cut_drawdown)
    state.benched_until = np.where(cut, number + rules.bench_reviews, state.benched_until)
    benched = state.benched_until > 0
    warned = ~benched & (drawdown >= rules.warn_drawdown)
    want = np.where(benched, 0.0, np.where(warned, 0.5 * want, want))
    status = np.where(benched, BENCHED, np.where(warned, WARNED, ACTIVE))
    return DeskDecision(cap_shares(want, rules.max_share), skill, measured, drawdown, seats, status)


__all__ = ["ACTIVE", "BENCHED", "DeskDecision", "DeskState", "STATUS_NAMES", "WAITING", "WARNED",
           "cap_shares", "review"]

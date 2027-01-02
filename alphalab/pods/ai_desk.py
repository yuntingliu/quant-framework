"""Can a language model do the desk's job?

Every question shows the records of ten invented pods. The truth is known because the pods come
from ``planted.simulate``, and a model cannot have seen them before. Answers are marked on each
pod's true skill, not on how lucky it was afterwards, so a fair ranking needs few questions.

This module makes the questions, reads the answers and marks them. The network part lives in
``examples/pod_shop/ai_test.py``, so everything that can affect the result is here and locked.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import numpy as np
from scipy.optimize import minimize

from .contracts import TRADING_DAYS, DeskRules
from .desk import DeskState, review
from .planted import MOVE_COST, SWING_CHARGE, World, chase, simulate

LETTERS = "ABCDEFGHIJ"
CAP = 0.40
YEARS = (1, 2, 4)
QUARTER = 63
STYLES = ("plain", "notes")

TASK = """You run the central desk of a fund. Ten teams, called pods A to J, each trade part of its money. \
Split the money between them for the next year.

Your score is the fund's expected yearly gain above the market, in percent, minus a charge for risk \
and a cost for moving money:
- Risk charge: 5 x (yearly swing of the fund)^2. A 10% swing costs 5 x 0.10^2 = 5%. Pods that do not \
move together partly cancel out.
- Moving cost: the money is split equally today, 10% each. Moving it costs 0.30% of the amount moved.

Rules: shares are percentages from 0 to 40 and must add up to 100.
"""

NOTES = """
What is known about these pods:
- None to four of the ten were given real skill. The others lose slightly to costs: their true yearly \
gain is about -0.3 times their swing.
- A skilled pod's true yearly gain is 0.25 to 1.25 times its swing.
- Skill can vanish for good. In some funds that never happens, in others about once every two years \
per pod. After that the pod's true gain is about -0.5 times its swing.
- One pod secretly runs a near copy of another pod's trades and shares its skill, or lack of it.
- Short records mislead. Measured skill is yearly gain divided by yearly swing. A standard correction \
for a record of T years is: believed skill = measured skill x 0.25 / (0.25 + 1/T).
"""

REPLY = """
Think it through, then end your answer with one line of JSON and nothing after it, in this form, with \
a number for each of the ten pods:
{"shares": {"A": number, "B": number, ..., "J": number}, "reason": "one or two sentences"}
"""


@dataclass(frozen=True)
class Exam:
    """The questions, and separately the truth used to mark them."""

    questions: list[dict[str, Any]]
    truth: list[dict[str, Any]]


def record_table(active: np.ndarray, order: np.ndarray) -> str:
    """What the desk may know about one fund, as text. ``active`` is session x pod."""

    past = active[:, order]
    days, pods = past.shape
    gain = past.mean(axis=0) * TRADING_DAYS
    swing = past.std(axis=0, ddof=1) * np.sqrt(TRADING_DAYS)
    equity = np.vstack([np.zeros(pods), past.cumsum(axis=0)])
    fall = (np.maximum.accumulate(equity, axis=0) - equity).max(axis=0)
    links = np.corrcoef(past.T)
    quarters = past.reshape(-1, QUARTER, pods).sum(axis=1) * 100
    length = "1 year" if days == TRADING_DAYS else f"{days // TRADING_DAYS} years"
    lines = [f"Records cover {length}. All gains are above the market, in percent.", "",
             "Pod | yearly gain | yearly swing | measured skill | largest fall"]
    lines += [f"{LETTERS[p]} | {gain[p] * 100:+.1f} | {swing[p] * 100:.1f} | {gain[p] / swing[p]:+.2f} | "
              f"{fall[p] * 100:.1f}" for p in range(pods)]
    lines += ["", "Gain in each quarter, oldest first:"]
    lines += [f"{LETTERS[p]} | " + " ".join(f"{value:+.1f}" for value in quarters[:, p]) for p in range(pods)]
    lines += ["", "How closely pods move together (1 = the same, 0 = unrelated):", "  | " + " | ".join(LETTERS[:-1])]
    lines += [f"{LETTERS[p]} | " + " | ".join(f"{links[p, q]:.2f}" for q in range(p)) for p in range(1, pods)]
    return "\n".join(lines)


def prompt(style: str, table: str) -> str:
    if style not in STYLES:
        raise ValueError(f"unknown style {style!r}")
    return TASK + (NOTES if style == "notes" else "") + "\n" + table + "\n" + REPLY


def perfect(gain: np.ndarray, covariance: np.ndarray) -> np.ndarray:
    """The best split for someone who knows every pod's true skill. Nobody can; it sets the scale."""

    pods = len(gain)
    found = minimize(lambda s: SWING_CHARGE / 2 * s @ covariance @ s - s @ gain, np.full(pods, 1 / pods),
                     jac=lambda s: SWING_CHARGE * covariance @ s - gain, method="SLSQP",
                     bounds=[(0, CAP)] * pods, constraints={"type": "eq", "fun": lambda s: s.sum() - 1})
    shares = np.clip(found.x, 0, CAP)
    return shares / shares.sum()


def make_exam(seed: int, per_length: int, repeats: int, rules: DeskRules) -> Exam:
    """``per_length`` funds for each record length. ``repeats`` of each are asked twice, relabelled."""

    questions, truth = [], []
    shuffler = np.random.default_rng([seed, 99])
    for years in YEARS:
        seen = years * TRADING_DAYS
        world = replace(World(), sessions=max(YEARS) * TRADING_DAYS + TRADING_DAYS)
        funds = simulate(world, per_length, seed + years)
        past = funds.active[:, :seen]
        desk = review(past, 0, DeskState.fresh(per_length, world.pods), rules).shares
        chased = chase(past, 0, None, rules)
        for number in range(per_length):
            fund = f"y{years}-{number:03d}"
            active = funds.active[number]
            swing = active.std(axis=0, ddof=1) * np.sqrt(TRADING_DAYS)
            coming = funds.true_skill[number, seen:seen + TRADING_DAYS].mean(axis=0)
            links = np.corrcoef(active.T)
            gain, covariance = swing * coming, np.cov(active.T) * TRADING_DAYS
            copies = np.argwhere(np.triu(links, 1) > 0.7)
            truth.append({
                "fund": fund, "years": years, "gain": gain.tolist(),
                "covariance": covariance.tolist(), "perfect": perfect(gain, covariance).tolist(),
                "skilled": (coming > 0).tolist(), "copies": copies[:1].ravel().tolist(),
                "desk": desk[number].tolist(), "chase": chased[number].tolist()})
            orders = [np.arange(world.pods)]
            if number < repeats:
                orders.append(shuffler.permutation(world.pods))
            for asking, order in enumerate(orders):
                table = record_table(past[number], order)
                questions += [{"id": f"{fund}-{style}-{asking + 1}", "fund": fund, "style": style,
                               "asking": asking + 1, "order": order.tolist(),
                               "prompt": prompt(style, table)} for style in STYLES]
    return Exam(questions, truth)


class BadAnswer(ValueError):
    """The reply cannot be used. The message is sent back to the model once."""


def read_shares(text: str) -> tuple[np.ndarray, str]:
    """The last JSON object with ``shares`` in a reply, as fractions in label order."""

    decoder, found = json.JSONDecoder(), None
    for match in re.finditer(r"\{", text or ""):
        try:
            value, _ = decoder.raw_decode(text[match.start():])
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("shares"), dict):
            found = value
    if found is None:
        raise BadAnswer('The answer had no JSON object with "shares".')
    given = {str(key).strip().upper().removeprefix("POD").strip(): value for key, value in found["shares"].items()}
    if not set(given) <= set(LETTERS):
        raise BadAnswer("Use only the pods A to J.")
    try:
        shares = np.array([float(given.get(letter, 0)) for letter in LETTERS])
    except (TypeError, ValueError):
        raise BadAnswer("Every share must be a number.") from None
    if not np.isfinite(shares).all() or (shares < 0).any():
        raise BadAnswer("Shares cannot be negative.")
    if abs(shares.sum() - 100) > 1.0:
        raise BadAnswer(f"The shares add up to {shares.sum():g}, not 100.")
    return shares / shares.sum(), str(found.get("reason", ""))[:600]


def ask(question: dict[str, Any], call: Callable[[list[dict[str, str]]], str]) -> dict[str, Any]:
    """Put one question to a model. An unusable reply gets one chance to be corrected."""

    messages, replies, shares, reason = [{"role": "user", "content": question["prompt"]}], [], None, ""
    for _ in range(2):
        reply = call(list(messages))
        replies.append(reply)
        try:
            shares, reason = read_shares(reply)
            break
        except BadAnswer as exc:
            messages += [{"role": "assistant", "content": reply or "(empty)"},
                         {"role": "user", "content": f"{exc} Reply again with the one line of JSON only."}]
    return {"id": question["id"], "shares": None if shares is None else [round(float(s), 6) for s in shares],
            "reason": reason, "tries": len(replies), "replies": replies}


def keep_limit(shares: np.ndarray) -> np.ndarray:
    """Apply the 40% limit to an answer that ignored it. The excess goes to the other pods."""

    shares = shares.copy()
    for _ in range(len(shares)):
        over = shares > CAP + 1e-12
        if not over.any():
            break
        excess = (shares[over] - CAP).sum()
        shares[over] = CAP
        room = shares < CAP - 1e-12
        weight = np.where(room, shares, 0.0)
        if weight.sum() <= 0:
            weight = room.astype(float)
        shares += excess * weight / weight.sum()
    return shares


def worth(shares: np.ndarray, truth: dict[str, Any]) -> float:
    """Expected yearly gain after the risk charge and moving cost, in percent."""

    gain, covariance = np.array(truth["gain"]), np.array(truth["covariance"])
    moved = np.abs(shares - 1 / len(shares)).sum() / 2
    return float(shares @ gain - SWING_CHARGE / 2 * shares @ covariance @ shares - moved * MOVE_COST) * 100


def mean_range(values: np.ndarray, seed: int = 7, draws: int = 10_000) -> dict[str, float]:
    """Average over funds with a 95% bootstrap range."""

    values = np.asarray(values, dtype=float)
    picks = np.random.default_rng(seed).integers(0, len(values), (draws, len(values)))
    low, high = np.percentile(values[picks].mean(axis=1), [2.5, 97.5])
    return {"mean": float(values.mean()), "low": float(low), "high": float(high)}


def verdict(gap: dict[str, float]) -> str:
    return "better" if gap["low"] > 0 else "worse" if gap["high"] < 0 else "no clear difference"


def mark(exam: Exam, answers: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Mark a finished run. An unusable answer counts as an equal split, and is reported."""

    missing = [q["id"] for q in exam.questions if q["id"] not in answers]
    if missing:
        raise ValueError(f"{len(missing)} questions have no answer yet, starting with {missing[0]}")
    truth = {item["fund"]: item for item in exam.truth}
    given: dict[tuple[str, str, int], np.ndarray] = {}
    problems = dict.fromkeys(STYLES, 0)
    ignored = dict.fromkeys(STYLES, 0)
    for question in exam.questions:
        answer = answers[question["id"]]["shares"]
        if answer is None:
            problems[question["style"]] += 1
            shares = np.full(len(LETTERS), 1 / len(LETTERS))
        else:
            shown = np.array(answer, dtype=float)
            ignored[question["style"]] += bool(shown.max() > CAP + 0.005)
            shares = np.zeros(len(LETTERS))
            shares[question["order"]] = keep_limit(shown)
        given[question["fund"], question["style"], question["asking"]] = shares

    funds = [item["fund"] for item in exam.truth]
    equal = np.full(len(LETTERS), 1 / len(LETTERS))
    chosen = {"equal": [equal] * len(funds),
              "desk": [np.array(truth[f]["desk"]) for f in funds],
              "chase": [np.array(truth[f]["chase"]) for f in funds],
              "perfect": [np.array(truth[f]["perfect"]) for f in funds],
              **{f"ai_{style}": [given[f, style, 1] for f in funds] for style in STYLES}}
    marks = {name: np.array([worth(s, truth[f]) for s, f in zip(rows, funds)]) for name, rows in chosen.items()}
    years = np.array([truth[f]["years"] for f in funds])
    skilled = np.array([truth[f]["skilled"] for f in funds])
    pairs = {"ai_notes_vs_desk": ("ai_notes", "desk"), "ai_notes_vs_ai_plain": ("ai_notes", "ai_plain"),
             "ai_plain_vs_desk": ("ai_plain", "desk"), "ai_plain_vs_equal": ("ai_plain", "equal"),
             "ai_notes_vs_equal": ("ai_notes", "equal"), "desk_vs_equal": ("desk", "equal"),
             "chase_vs_equal": ("chase", "equal"), "perfect_vs_equal": ("perfect", "equal")}
    gaps = {name: mean_range(marks[a] - marks[b]) for name, (a, b) in pairs.items()}
    again = {style: [float(np.abs(given[f, style, 1] - given[f, style, 2]).sum() / 2)
                     for f in funds if (f, style, 2) in given] for style in STYLES}
    return {
        "funds": len(funds), "questions": len(exam.questions),
        "gaps": {name: gap | {"verdict": verdict(gap)} for name, gap in gaps.items()},
        "by_years": {name: {str(y): float((marks[name] - marks["equal"])[years == y].mean()) for y in YEARS}
                     for name in marks},
        "beat_equal": {name: float((marks[name] > marks["equal"] + 1e-9).mean()) for name in marks},
        "money_on_skill": {name: float((np.array(rows) * skilled).sum(axis=1).mean()) for name, rows in chosen.items()},
        "moved_when_asked_again": {style: mean_range(np.array(v)) for style, v in again.items() if v},
        "unusable_answers": problems, "ignored_limit": ignored,
        "marks": {name: [round(float(v), 4) for v in values] for name, values in marks.items()},
        "fund_ids": funds}


__all__ = ["BadAnswer", "CAP", "ask", "perfect", "Exam", "LETTERS", "NOTES", "STYLES", "TASK", "keep_limit", "make_exam",
           "mark", "mean_range", "prompt", "read_shares", "record_table", "verdict", "worth"]

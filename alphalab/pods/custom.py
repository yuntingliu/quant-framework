"""Build a fund from any saved AlphaLab strategies.

This is a tool, not part of the locked study. It reuses the study's desk rules and accounting on
strategies the user picks, so every answer describes the past and is labelled that way.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from alphalab.dataio import create_default_engine
from alphalab.strategy.engine import run_strategy_backtest
from alphalab.strategy.repository import StrategyRepository

from .book import market_returns, run_alone
from .contracts import CostModel
from .fund import PodDecisions, desk_shares, paired_interval, performance
from .library import FOUNDING_PODS
from .market import Market, load_market
from .mixed import run_mixed_book
from .study import END, START, WARMUP, chosen_rules

MINIMUM, MAXIMUM = 2, 10
SHORTEST = 60
READY = "ready:"
READY_DECISIONS = Path(__file__).with_name("ready_decisions.json.gz")
COPY_LIMIT = 0.70
_CACHE_SIZE = 64
_cache: OrderedDict[str, list[tuple[str, dict[str, float]]]] = OrderedDict()
_lock = threading.Lock()


class FundError(ValueError):
    """A request the user can fix. The message is shown to them as it is."""


@dataclass(frozen=True)
class Member:
    id: str
    name: str
    source: str
    settings: dict[str, Any]
    ready_made: bool


def available(repository: StrategyRepository) -> list[dict[str, Any]]:
    """Everything the user can put in a fund: their saved strategies, then the ready-made pods."""

    mine = [{"id": item["id"], "name": item["name"], "description": item.get("description") or "",
             "ready_made": False} for item in repository.list_projects()]
    return mine + [{"id": READY + pod.id, "name": pod.name, "description": pod.idea,
                    "ready_made": True} for pod in FOUNDING_PODS]


def find_members(repository: StrategyRepository, ids: Sequence[str]) -> list[Member]:
    if len(set(ids)) != len(ids):
        raise FundError("Each strategy can be in the fund only once.")
    if not MINIMUM <= len(ids) <= MAXIMUM:
        raise FundError(f"Choose between {MINIMUM} and {MAXIMUM} strategies.")
    ready = {READY + pod.id: pod for pod in FOUNDING_PODS}
    members, names = [], set()
    for item in ids:
        if item in ready:
            pod = ready[item]
            member = Member(item, pod.name, pod.source,
                            {"lookback_days": 130, "portfolio_value": 1e7}, True)
        else:
            project = None if item.startswith(READY) else repository.get_project(item)
            if project is None:
                raise FundError(f"There is no saved strategy called {item!r}.")
            member = Member(item, project["name"], repository.get_package(item)["source"],
                            dict(project["settings"]), False)
        if member.name in names:
            member = Member(member.id, f"{member.name} ({member.id})", member.source,
                            member.settings, member.ready_made)
        names.add(member.name)
        members.append(member)
    return members


def ready_decisions(pod_id: str, start: str, end: str,
                    sessions: pd.DatetimeIndex) -> list[tuple[str, dict[str, float]]]:
    """Saved choices of a founding pod. Its rules have no memory, so any period is a plain slice."""

    saved = json.loads(gzip.decompress(READY_DECISIONS.read_bytes()))
    last = f"{sessions[sessions <= pd.Timestamp(end)][-1]:%Y-%m-%d}"
    # A choice made on the last day has no next morning to trade on.
    return [(day, dict.fromkeys(stocks.split(), weight)) for day, weight, stocks in saved[pod_id]
            if start <= day < last]


def member_decisions(member: Member, start: str, end: str) -> list[tuple[str, dict[str, float]]]:
    """Run one strategy through AlphaLab's engine and keep what it asked for."""

    key = hashlib.sha256(json.dumps([member.source, member.settings, start, end], sort_keys=True,
                                    default=str).encode()).hexdigest()
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    with tempfile.TemporaryDirectory(prefix="fund-", ignore_cleanup_errors=True) as folder:
        repository = StrategyRepository(Path(folder) / "fund.db")
        try:
            repository.create_project("fund-member", name=member.name, source=member.source,
                                      settings=member.settings)
            run = run_strategy_backtest(repository, "fund-member", start, end,
                                        create_default_engine(),
                                        execution_data_policy="illustrative")
        except Exception as exc:
            raise FundError(f"{member.name} could not run on the sample data: {exc}") from exc
        finally:
            repository.close()
    if any(item["activation"] != "next_session_open" for item in run.executions):
        raise FundError(f"{member.name} trades at the closing price. The fund trades at the open, "
                        "so its results would not match.")
    rows = [(item["decision_date"], {str(k): float(v) for k, v in item["target_weights"].items()})
            for item in run.executions]
    if not rows:
        raise FundError(f"{member.name} made no trades between {start} and {end}.")
    with _lock:
        _cache[key] = rows
        while len(_cache) > _CACHE_SIZE:
            _cache.popitem(last=False)
    return rows


def combine(market: Market, names: Sequence[str],
            asked: Sequence[list[tuple[str, dict[str, float]]]]) -> tuple[PodDecisions, np.ndarray]:
    """Put strategies with different schedules on one calendar."""

    days = pd.DatetimeIndex(sorted({pd.Timestamp(day) for rows in asked for day, _ in rows}))
    row = {day: k for k, day in enumerate(days)}
    column = {symbol: i for i, symbol in enumerate(market.symbols)}
    targets = np.zeros((len(days), len(names), len(market.symbols)))
    decided = np.zeros((len(days), len(names)), dtype=bool)
    for p, rows in enumerate(asked):
        for day, weights in rows:
            k = row[pd.Timestamp(day)]
            decided[k, p] = True
            for symbol, weight in weights.items():
                if symbol not in column:
                    raise FundError(f"{names[p]} holds {symbol}, which is not in the sample data.")
                targets[k, p, column[symbol]] = weight
    return PodDecisions(tuple(names), days, targets), decided


def real_bets(shares: np.ndarray, active: pd.DataFrame) -> float:
    """How many equal, unrelated bets carry the same risk as this split of the money."""

    cov = active.cov().to_numpy()
    alone = float((shares * np.sqrt(np.diag(cov))).sum())
    risk = float(shares @ cov @ shares)
    return alone**2 / risk if risk > 0 else 1.0


def _common_holdings(decisions: PodDecisions, decided: np.ndarray) -> np.ndarray:
    """Average share of two strategies' money that sits in the same stocks, from 0 to 1."""

    current = np.zeros(decisions.targets.shape[1:])
    started = np.zeros(len(decisions.pods), dtype=bool)
    total = np.zeros((len(current), len(current)))
    seen = np.zeros_like(total)
    for k in range(len(decisions.days)):
        current = np.where(decided[k][:, None], decisions.targets[k], current)
        started |= decided[k]
        for a in range(len(current)):
            for b in range(len(current)):
                size = min(current[a].sum(), current[b].sum())
                if started[a] and started[b] and size > 0:
                    total[a, b] += np.minimum(current[a], current[b]).sum() / size
                    seen[a, b] += 1
    return np.divide(total, seen, out=np.zeros_like(total), where=seen > 0)


def _weekly(length: int) -> np.ndarray:
    return np.unique(np.r_[np.arange(0, length, 5), length - 1])


def build_fund(members: Sequence[Member], start: str = START, end: str = END, *,
               progress: Callable[[int, int], None] | None = None) -> dict[str, Any]:
    """Run the chosen strategies as one fund and say plainly what the past shows."""

    first, final = pd.Timestamp(start), pd.Timestamp(end)
    if not pd.Timestamp(START) <= first < final <= pd.Timestamp(END):
        raise FundError(f"Choose dates between {START} and {END}, the range of the sample data.")
    market = load_market(create_default_engine(), WARMUP, end).between(start, end)
    if len(market.sessions) < SHORTEST:
        raise FundError(f"Choose a period with at least {SHORTEST} trading days.")
    done = 0

    def work(member: Member) -> list[tuple[str, dict[str, float]]]:
        nonlocal done
        rows = (ready_decisions(member.id.removeprefix(READY), start, end, market.sessions)
                if member.ready_made else member_decisions(member, start, end))
        with _lock:
            done += 1
            if progress:
                progress(done, len(members))
        return rows

    with ThreadPoolExecutor(2, thread_name_prefix="fund") as pool:
        asked = list(pool.map(work, members))
    names = tuple(member.name for member in members)
    decisions, decided = combine(market, names, asked)
    positions, costs, rules = decisions.positions(market), CostModel(), chosen_rules()

    alone = pd.concat([run_alone(market, decisions.targets[decided[:, p]][:, [p]],
                                 positions[decided[:, p]], costs, (name,))
                       for p, name in enumerate(names)], axis=1)
    yardstick = market_returns(market)
    active = alone.sub(yardstick, axis=0)
    shares = {policy: desk_shares(active, decisions, market, policy, rules)
              for policy in ("equal", "desk")}
    books = {name: run_mixed_book(market, decisions.targets, decided, shares[policy][0], positions,
                                  costs, pods=names, crossing=crossing)
             for name, policy, crossing in (("equal", "equal", True), ("desk", "desk", True),
                                            ("separate", "equal", False))}
    equal = books["equal"]
    years = len(market.sessions) / 252
    wanted = float((equal.traded_alone / equal.fund).sum())
    sent = float((equal.traded_market / equal.fund).sum())
    links, common = active.corr().fillna(0.0).to_numpy(), _common_holdings(decisions, decided)
    pairs = [{"first": names[a], "second": names[b], "correlation": round(float(links[a, b]), 3),
              "common_holdings": round(float(common[a, b]), 3)}
             for a in range(len(names)) for b in range(a + 1, len(names))]
    pairs.sort(key=lambda item: -item["correlation"])
    last = shares["desk"][1][-1] if shares["desk"][1] else None
    judged = bool(last) and any(pod["status"] != "waiting" for pod in last["pods"])
    keep = _weekly(len(market.sessions))
    bets = real_bets(np.full(len(names), 1 / len(names)), active)
    result = {
        "start": f"{market.sessions[0]:%Y-%m-%d}", "end": f"{market.sessions[-1]:%Y-%m-%d}",
        "years": round(years, 2),
        "strategies": [{
            "id": member.id, "name": name, "ready_made": member.ready_made,
            "decisions": int(decided[:, p].sum()),
            "desk_share": round(last["pods"][p]["share"], 4) if last else 1 / len(names),
            **{key: round(value, 4) for key, value in performance(alone[name], yardstick).items()},
        } for p, (member, name) in enumerate(zip(members, names))],
        "funds": {name: {key: round(value, 4) for key, value in
                         performance(book.returns, yardstick).items()} for name, book in books.items()},
        "market": {key: round(value, 4) for key, value in
                   performance(yardstick, yardstick * 0).items()},
        "separate_bets": round(bets, 2), "pairs": pairs,
        "crossing": {
            "trading_avoided": round(1 - sent / wanted, 4) if wanted > 0 else 0.0,
            "saved_per_year": round(float(((equal.cost_alone - equal.cost_market)
                                           / equal.fund).sum() / years), 5)},
        "desk": {"judged": judged, "versus_equal": {
            key: round(value, 4) for key, value in
            paired_interval(books["desk"].returns, equal.returns, draws=2000).items()}},
        "paths": {"dates": [f"{day:%Y-%m-%d}" for day in market.sessions[keep]],
                  "market": [round(float(v), 4) for v in (1 + yardstick).cumprod().to_numpy()[keep]],
                  **{name: [round(float(v), 4) for v in book.fund[keep]]
                     for name, book in books.items()}},
    }
    return result | {"findings": findings(result),
                     "note": "Past results on the sample data. They do not show what happens next."}


def findings(result: dict[str, Any]) -> list[dict[str, Any]]:
    """The few things worth acting on, most important first. The screen words them."""

    rows: list[dict[str, Any]] = []
    count = len(result["strategies"])
    copies = [pair for pair in result["pairs"] if pair["correlation"] >= COPY_LIMIT]
    if copies:
        rows.append({"kind": "copies", "pairs": copies})
    bets = result["separate_bets"]
    rows.append({"kind": "few_bets" if bets < 0.6 * count else "enough_bets", "bets": bets,
                 "count": count})
    rows.append({"kind": "crossing" if result["crossing"]["trading_avoided"] >= 0.01
                 else "no_crossing", **result["crossing"]})
    gap = result["desk"]["versus_equal"]
    if not result["desk"]["judged"]:
        rows.append({"kind": "too_short"})
    elif count == 2:
        rows.append({"kind": "two_only"})
    else:
        kind = "desk_better" if gap["low"] > 0 else "desk_worse" if gap["high"] < 0 else "desk_unproven"
        rows.append({"kind": kind, **gap})
    return rows


__all__ = ["FundError", "MAXIMUM", "MINIMUM", "Member", "available", "build_fund", "combine",
           "find_members", "findings", "member_decisions", "ready_decisions",
           "real_bets"]

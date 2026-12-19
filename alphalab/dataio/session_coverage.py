"""Bounded daily bar coverage on an independent mainland cash-market calendar."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
import pandas as pd

SESSION_RULE = "coverage.sessions"
MAX_RANGES = 100
WINDOW_SESSIONS = 64
# Separate caps for each category, including symbols repeated across runs.
MAX_DETAIL_RANGES = 10_000
MAX_DETAIL_MEMBERS = 150_000
MAX_SESSION_KEYS = 5_000_000
# Use the documented XSHG holiday coverage, even if older dates are enumerable.
_FIRST_YEAR = 1999


class CalendarUnavailable(ValueError):
    """This range cannot be vouched for by the installed calendar."""


@lru_cache(maxsize=1)
def _calendar():
    # Keep calendar construction and imports off the application startup path.
    import exchange_calendars as xcals
    from exchange_calendars.exchange_calendar_xshg import XSHGExchangeCalendar

    return xcals.get_calendar(
        "XSHG", start=f"{_FIRST_YEAR}-01-01", end=XSHGExchangeCalendar.bound_max()
    ), xcals.__version__


def market_sessions(start: pd.Timestamp, end: pd.Timestamp) -> tuple[pd.DatetimeIndex, dict]:
    """Use date labels only. XSHG is an explicit shared-session proxy for .SZ."""
    if start > end:
        raise CalendarUnavailable("No research dates on or before the decision date")
    try:
        calendar, version = _calendar()
    except (ImportError, ValueError) as exc:
        raise CalendarUnavailable("Install a supported exchange-calendars release") from exc
    if start.year < _FIRST_YEAR or end > calendar.bound_max():
        raise CalendarUnavailable("Research dates exceed the supported XSHG holiday range")
    sessions = calendar.sessions
    days = sessions[sessions.slice_indexer(start, end)]
    source = {
        "calendar": "XSHG",
        "sz_proxy": True,
        "provider": "exchange_calendars",
        "version": version,
        "start": start.date().isoformat(),
        "end": end.date().isoformat(),
        "sessions": len(days),
        "digest": hashlib.sha256(",".join(days.strftime("%Y-%m-%d")).encode()).hexdigest()[:16],
    }
    return days, source


def known_states(frame: pd.DataFrame) -> pd.DataFrame:
    """Discard null, malformed or conflicting states without guessing a default."""
    cols = ["__date", "symbol", "paused"]
    if not set(cols).issubset(frame.columns):
        return pd.DataFrame(columns=cols)
    states = frame[cols].dropna(subset=cols[:2]).copy()
    states["symbol"] = states["symbol"].str.upper()
    # The runtime adapter publishes booleans. In particular, 0 == False in
    # Python, but a malformed numeric flag must not authorize a price request.
    if not pd.api.types.is_bool_dtype(states["paused"]):
        states["paused"] = states["paused"].map(
            lambda value: value if isinstance(value, (bool, np.bool_)) else None
        )
    # Deduplicate before dropping nulls: false + unknown is not reliable.
    states = states.drop_duplicates().drop_duplicates(cols[:2], keep=False)
    return states.dropna(subset=["paused"])


def _live_mask(
    symbols: pd.Index, days: pd.DatetimeIndex, instruments: pd.DataFrame, present: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Narrow the scope only with dated, unambiguous instrument evidence."""
    if instruments.empty or not {"symbol", "__date"}.issubset(instruments):
        return np.ones_like(present), np.zeros(len(symbols), dtype=bool)
    bounds = ["listed_date", "de_listed_date"]
    frame = instruments.reindex(columns=["symbol", "__date", *bounds])
    frame["symbol"] = frame["symbol"].str.upper()
    latest = frame.groupby("symbol")["__date"].transform("max")
    rows = frame.loc[frame["__date"].eq(latest)].copy()
    rows["invalid"] = False
    for column in bounds:
        # Parse labels, never numeric nanoseconds since 1970. Nullable integer
        # YYYYMMDD values can arrive as floats after combining partitions.
        text = rows[column].astype("string").str.strip()
        text = text.mask(text.isin({"", "0000-00-00", "00000000", "2999-12-31", "9999-12-31"}))
        text = text.str.replace(r"^(\d{8})\.0+$", r"\1", regex=True)
        complete = text.str.match(r"^(?:\d{4}-\d{2}-\d{2}|\d{8})(?:[ T].*)?$")
        dates = pd.to_datetime(text.where(complete), format="ISO8601", errors="coerce", utc=True)
        dates = dates.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None).dt.normalize()
        rows["invalid"] |= text.notna() & dates.isna()
        rows[column] = dates
    rows["invalid"] |= rows["listed_date"].gt(rows["de_listed_date"])
    for column in bounds:
        rows[column] = rows[column].where(rows[column].le(rows["__date"]))
    rows = rows.drop_duplicates()
    conflict = rows["invalid"] | rows.duplicated("symbol", keep=False)
    ambiguous = symbols.isin(rows.loc[conflict, "symbol"])
    rows = rows.drop_duplicates("symbol").set_index("symbol").reindex(symbols)
    rows.loc[ambiguous, bounds] = pd.NaT
    listed = rows["listed_date"].to_numpy()[:, None]
    delisted = rows["de_listed_date"].to_numpy()[:, None]
    dates = days.to_numpy()
    # The SDK stops requiring prices on the delisting date. Some feeds retain
    # a terminal observation on that date, which is not a post-delisting bar.
    outside = (dates < listed) | (dates > delisted) | ((dates == delisted) & ~present)
    return ~outside, ambiguous


def _positions(frame: pd.DataFrame, symbols: pd.Index, days: pd.DatetimeIndex):
    if frame.empty or not {"symbol", "__date"}.issubset(frame):
        return ([], [])
    rows = symbols.get_indexer(frame["symbol"].str.upper())
    columns = days.get_indexer(frame["__date"])
    keep = (rows >= 0) & (columns >= 0)
    return rows[keep], columns[keep]


@dataclass(frozen=True)
class Gap:
    start: str
    end: str
    symbols: tuple[str, ...]


def _ranges(
    mask: np.ndarray, symbols: pd.Index, days: pd.DatetimeIndex, summary: dict, category: str
) -> list[Gap]:
    """Assign each maximal run to the window containing its first session.

    Keep the small one-window path. On overflow, repartition just the existing
    run index. Endpoints come from whole rows, so a run crossing any number
    of window boundaries remains a single interval. Never rescan source files.
    """
    windows: dict[int, dict[tuple[int, int], list[str]]] = {0: {}}
    segmented = False
    ranges = members = 0
    for symbol, row in zip(symbols, mask):
        if not row.any():
            continue
        edges = np.flatnonzero(np.diff(row, prepend=False, append=False))
        for first, stop in edges.reshape(-1, 2):
            key = (first, stop)
            window = int(first // WINDOW_SESSIONS) if segmented else 0
            group = windows.setdefault(window, {})
            if key not in group:
                group[key] = []
                ranges += 1
            members += 1
            if ranges > MAX_DETAIL_RANGES or members > MAX_DETAIL_MEMBERS:
                summary["segmented"] |= segmented
                summary["windows"] = max(summary["windows"], len(windows))
                summary.setdefault("incomplete", []).append(category)
                summary["scan_complete"] = False
                return []
            group[key].append(symbol)
            if not segmented and ranges > MAX_RANGES:
                segmented = True
                windows = {}
                for span, codes in group.items():
                    windows.setdefault(int(span[0] // WINDOW_SESSIONS), {})[span] = codes
    if segmented:
        summary["segmented"] = True
        summary["windows"] = max(summary["windows"], len(windows))
    return [
        Gap(str(days[first].date()), str(days[stop - 1].date()), tuple(group[first, stop]))
        for _, group in sorted(windows.items())
        for first, stop in sorted(group)
    ]


def audit_sessions(
    symbols: tuple[str, ...],
    days: pd.DatetimeIndex,
    bars: pd.DataFrame,
    states: pd.DataFrame,
    instruments: pd.DataFrame,
) -> tuple[dict, list[Gap], list[Gap]]:
    """Return summary, confirmed gaps, and uncertain gaps. Caller budgets the grid."""
    codes = pd.Index(sorted(symbols))
    present = np.zeros((len(codes), len(days)), dtype=bool)
    present[_positions(bars, codes, days)] = True
    live, ambiguous = _live_mask(codes, days, instruments, present)
    # A three-state mask keeps absence of evidence distinct from a trading day.
    state = np.full(live.shape, -1, dtype=np.int8)
    for paused in (True, False):
        selected = states.loc[states["paused"].eq(paused)]
        state[_positions(selected, codes, days)] = int(paused)
    state[ambiguous] = -1
    missing = live & ~present
    confirmed = missing & (state == 0)
    uncertain = missing & (state == -1)
    outside = present & ~live
    summary = {
        "candidate_keys": int(live.sum()),
        "observed_keys": int((live & present).sum()),
        "suspended_without_bar": int((missing & (state == 1)).sum()),
        "missing_keys": int(confirmed.sum()),
        "unknown_keys": int(uncertain.sum()),
        "outside_lifetime": int(outside.sum()),
    }
    if ambiguous.any():
        summary["ambiguous_lifetimes"] = int(ambiguous.sum())
        summary["ambiguous_lifetime_examples"] = codes[ambiguous][:5].tolist()
    if summary["outside_lifetime"]:
        samples = []
        for i, row in enumerate(outside):
            for j in np.flatnonzero(row)[: 5 - len(samples)]:
                samples.append({"symbol": codes[i], "date": str(days[j].date())})
            if len(samples) == 5:
                break
        summary["outside_lifetime_examples"] = samples
    summary.update(segmented=False, windows=1, scan_complete=True)
    gaps = _ranges(confirmed, codes, days, summary, "missing_keys")
    unknown = _ranges(uncertain, codes, days, summary, "unknown_keys")
    return summary, gaps, unknown

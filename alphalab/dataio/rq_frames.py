"""Canonical frame adapters for raw results returned by public rqdatac calls."""

from __future__ import annotations

from typing import Any, Iterable

import pandas as pd

from alphalab.dataio.errors import DataValidationError
from alphalab.dataio.symbols import is_a_share_symbol, to_framework_symbol, to_rq_symbol

_REQUIRED_BAR_FIELDS = ("open", "high", "low", "close", "volume", "amount")
_RAW_PRICE_FIELDS = ("open", "high", "low", "close")


def rq_order_book_ids(symbols: Iterable[str]) -> list[str]:
    """Convert framework or RQ symbols into rqdatac order-book IDs."""

    return list(dict.fromkeys(to_rq_symbol(str(symbol)) for symbol in symbols))


def framework_symbols(symbols: Iterable[str]) -> list[str]:
    """Convert framework or RQ symbols into canonical framework symbols."""

    return list(dict.fromkeys(to_framework_symbol(to_rq_symbol(str(symbol))) for symbol in symbols))


def normalize_rq_instruments(
    raw: Any,
    *,
    snapshot_date: str,
    asset_type: str,
) -> pd.DataFrame:
    """Normalize one ``rq.all_instruments`` result for runtime publication."""

    frame = _reset(pd.DataFrame(raw))
    if frame.empty:
        return pd.DataFrame()
    columns = _columns(frame)
    symbol_column = columns.get("order_book_id") or columns.get("symbol")
    if symbol_column is None:
        raise DataValidationError("RQ instruments do not include order_book_id")
    output = pd.DataFrame(
        {
            "snapshot_date": pd.Timestamp(snapshot_date).normalize(),
            "retrieved_at": pd.Timestamp.now(tz="UTC").tz_localize(None),
            "symbol": frame[symbol_column].map(to_framework_symbol),
            "asset_type": str(asset_type).upper(),
            "name": _series(frame, columns, "symbol", "display_name", "name"),
            "listed_date": pd.to_datetime(
                _series(frame, columns, "listed_date", "listed_at"),
                errors="coerce",
            ),
            "de_listed_date": pd.to_datetime(
                _series(frame, columns, "de_listed_date", "de_listed_at"),
                errors="coerce",
            ),
            "status": _series(frame, columns, "status"),
            "is_st": _series(frame, columns, "is_st"),
            "industry": _series(
                frame,
                columns,
                "industry",
                "industry_name",
                "sector_code",
            ),
        }
    )
    for source_column in frame.columns:
        target = str(source_column).strip().lower()
        if source_column == symbol_column or not target or target in output.columns:
            continue
        output[target] = frame[source_column].to_numpy()
    # RQData exposes board_type as text for common stocks but as an integer
    # classification for ETFs.  Instrument snapshots share one dated Parquet
    # partition, so normalize this categorical provider field before a stock
    # snapshot and an ETF row are merged.
    if "board_type" in output:
        output["board_type"] = output["board_type"].astype("string")
    if str(asset_type).upper() == "CS":
        output = output.loc[output["symbol"].map(is_a_share_symbol)].copy()
    return output.dropna(subset=["symbol"]).drop_duplicates(["snapshot_date", "symbol"])


def normalize_rq_bars(adjusted_raw: Any, unadjusted_raw: Any) -> pd.DataFrame:
    """Combine adjusted and unadjusted ``rq.get_price`` OHLC results."""

    adjusted = _normalize_discovered_bars(adjusted_raw)
    unadjusted = _normalize_selected_bars(unadjusted_raw, _RAW_PRICE_FIELDS).rename(
        columns={field: f"raw_{field}" for field in _RAW_PRICE_FIELDS}
    )
    _require_same_keys(adjusted, unadjusted, ("date", "symbol"), label="adjusted/raw bars")
    if adjusted.empty:
        return pd.DataFrame()
    return (
        adjusted.merge(unadjusted, on=["date", "symbol"], how="inner")
        .drop_duplicates(["date", "symbol"], keep="last")
        .sort_values(["date", "symbol"])
        .reset_index(drop=True)
    )


def require_same_keys(
    left: pd.DataFrame,
    right: pd.DataFrame,
    keys: Iterable[str],
    *,
    label: str,
) -> None:
    """Reject a multi-query vendor response that would silently lose rows on merge."""

    _require_same_keys(left, right, keys, label=label)


def normalize_rq_market_state(raw: Any, *, field: str) -> pd.DataFrame:
    """Normalize ``is_suspended`` or ``is_st_stock`` to date/symbol/value rows."""

    target = str(field).strip().lower()
    if target not in {"paused", "is_st"}:
        raise ValueError("market-state field must be paused or is_st")
    frame = pd.DataFrame(raw)
    if frame.empty:
        return pd.DataFrame(columns=["date", "symbol", target])
    long = _wide_or_long_state(frame, target)
    long["date"] = pd.to_datetime(long["date"], errors="coerce").dt.normalize()
    long["symbol"] = long["symbol"].map(to_framework_symbol)
    long[target] = long[target].astype("boolean")
    return (
        long.dropna(subset=["date", "symbol", target])
        .drop_duplicates(["date", "symbol"], keep="last")
        .sort_values(["date", "symbol"])
        .reset_index(drop=True)
    )


def normalize_rq_suspension(
    filled_raw: Any,
    tradable_raw: Any,
) -> pd.DataFrame:
    """Infer suspension state from RQ prices with and without suspended rows.

    ``rq.is_suspended`` only accepts common stocks.  ``rq.get_price`` supports
    exchange-traded funds and other listed products: with ``skip_suspended``
    disabled it fills suspended sessions, while enabling it omits those rows.
    The key difference therefore provides the same daily state without treating
    an empty non-stock universe as a stock-status request.
    """

    filled = _normalize_selected_bars(filled_raw, ("close",))
    if filled.empty:
        return pd.DataFrame(columns=["date", "symbol", "paused"])
    tradable = _normalize_selected_bars(tradable_raw, ("close",))
    key_columns = ["date", "symbol"]
    filled_keys = filled[key_columns].drop_duplicates()
    if tradable.empty:
        filled_keys["paused"] = pd.Series(True, index=filled_keys.index, dtype="boolean")
        return filled_keys.sort_values(key_columns).reset_index(drop=True)
    tradable_keys = tradable[key_columns].drop_duplicates()
    unexpected = tradable_keys.merge(filled_keys, on=key_columns, how="left", indicator=True)
    if unexpected["_merge"].eq("left_only").any():
        raise DataValidationError(
            "RQData tradable-price response contains keys absent from filled prices"
        )
    merged = filled_keys.merge(
        tradable_keys.assign(_tradable=True),
        on=key_columns,
        how="left",
    )
    merged["paused"] = merged.pop("_tradable").isna().astype("boolean")
    return merged.sort_values(key_columns).reset_index(drop=True)


def normalize_rq_daily_factor(raw: Any, *, field: str) -> pd.DataFrame:
    """Normalize one RQ daily factor into the canonical long factor contract."""

    factor = str(field).strip()
    if not factor:
        raise ValueError("daily factor field must not be empty")
    frame = pd.DataFrame(raw)
    if frame.empty:
        return pd.DataFrame(columns=["date", "symbol", "field", "value"])
    state = _wide_or_long_state(frame, "value")
    result = pd.DataFrame(
        {
            "date": pd.to_datetime(state["date"], errors="coerce").dt.normalize(),
            "symbol": state["symbol"].map(to_framework_symbol),
            "field": factor,
            "value": pd.to_numeric(state["value"], errors="coerce"),
        }
    )
    return (
        result.dropna(subset=["date", "symbol", "value"])
        .drop_duplicates(["date", "symbol", "field"], keep="last")
        .sort_values(["date", "symbol", "field"])
        .reset_index(drop=True)
    )


def normalize_rq_index_components(
    raw: Any,
    *,
    index_symbol: str,
    snapshot_date: str,
    weights: Any = None,
    require_weights: bool = False,
) -> pd.DataFrame:
    """Normalize one dated ``rq.index_components`` response.

    ``weights`` is an optional ``rq.index_weights`` response for the same date.
    When supplied, the output gains a ``weight`` column of fractions; members
    without a provider weight keep a missing value rather than an invented one.
    When require_weights is true, a missing or incomplete weighted snapshot
    fails before publication. Dated responses must have one effective date
    no later than the requested snapshot.
    """

    if raw is None:
        values: list[str] = []
    elif isinstance(raw, pd.DataFrame):
        if raw.empty:
            values = []
        else:
            columns = _columns(raw)
            column = columns.get("order_book_id") or columns.get("symbol") or raw.columns[0]
            values = raw[column].dropna().astype(str).tolist()
    elif isinstance(raw, pd.Series):
        values = raw.dropna().astype(str).tolist()
    else:
        values = [str(value) for value in raw if value is not None]
    date = pd.Timestamp(snapshot_date).normalize()
    index = to_framework_symbol(str(index_symbol))
    output = pd.DataFrame(
        {
            "date": [date] * len(values),
            "index_symbol": [index] * len(values),
            "symbol": [to_framework_symbol(value) for value in values],
        }
    ).drop_duplicates(["date", "index_symbol", "symbol"])
    if weights is not None:
        output["weight"] = output["symbol"].map(
            _index_weight_map(weights, snapshot_date=date)
        ).astype(float)
    if require_weights and (
        output.empty or "weight" not in output or output["weight"].isna().any()
    ):
        raise DataValidationError(
            f"RQ index weights missing or incomplete for {index} on {date.date()}"
        )
    return output


def _index_weight_map(raw: Any, *, snapshot_date: pd.Timestamp) -> dict[str, float]:
    if isinstance(raw, pd.Series) and isinstance(raw.index, pd.MultiIndex):
        raw = raw.rename("weight").to_frame()
    if isinstance(raw, pd.DataFrame):
        frame = _reset(raw)
        columns = _columns(frame)
        date_column = columns.get("date") or columns.get("datetime") or columns.get("trading_date")
        if date_column is not None and not frame.empty:
            dates = pd.to_datetime(frame[date_column], errors="coerce")
            if dates.isna().any():
                raise DataValidationError("RQ index weights contain invalid effective dates")
            effective_dates = dates.dt.date.unique()
            if len(effective_dates) != 1 or effective_dates[0] > snapshot_date.date():
                raise DataValidationError(
                    "RQ index weights must have one effective date no later than "
                    f"the snapshot date {snapshot_date.date()}"
                )
        symbol_column = columns.get("order_book_id") or columns.get("symbol")
        weight_column = columns.get("weight")
        if symbol_column is None or weight_column is None:
            raise DataValidationError("RQ index weights do not include order_book_id and weight")
        series = pd.Series(frame[weight_column].to_numpy(), index=frame[symbol_column])
    elif isinstance(raw, pd.Series):
        series = raw
    else:
        raise DataValidationError("RQ index weights must be a Series or DataFrame")
    values = pd.to_numeric(series, errors="coerce")
    symbols = [to_framework_symbol(str(value)) for value in series.index]
    if len(set(symbols)) != len(symbols):
        raise DataValidationError("RQ index weights list a security more than once")
    return {symbol: float(value) for symbol, value in zip(symbols, values) if pd.notna(value)}


_INDUSTRY_CODE_COLUMNS = {
    1: "first_industry_code",
    2: "second_industry_code",
    3: "third_industry_code",
}


def normalize_rq_instrument_industry(
    raw: Any,
    *,
    classification: str,
    snapshot_date: str,
) -> pd.DataFrame:
    """Normalize ``rq.get_instrument_industry`` into dated daily-factor rows.

    ``classification`` is ``"<source>:<level>"``, for example ``"citics_2019:1"``.
    The rows use the ``rq.daily_factors`` contract with that identifier as the
    field and the provider's numeric industry code as the value.  Securities the
    provider leaves unclassified are omitted.
    """

    identifier = str(classification).strip()
    source, separator, level_text = identifier.partition(":")
    if not separator or not source or not level_text.isdigit():
        raise ValueError("classification must look like '<source>:<level>'")
    code_column = _INDUSTRY_CODE_COLUMNS.get(int(level_text))
    if code_column is None:
        raise ValueError("industry classification level must be 1, 2, or 3")
    columns = ["date", "symbol", "field", "value"]
    frame = _reset(pd.DataFrame(raw)) if raw is not None else pd.DataFrame()
    if frame.empty:
        return pd.DataFrame(columns=columns)
    names = _columns(frame)
    symbol_column = names.get("order_book_id") or names.get("symbol")
    if symbol_column is None or code_column not in names:
        raise DataValidationError(
            f"RQ industry response does not include order_book_id and {code_column}"
        )
    result = pd.DataFrame(
        {
            "date": pd.Timestamp(snapshot_date).normalize(),
            "symbol": frame[symbol_column].map(to_framework_symbol),
            "field": identifier,
            "value": pd.to_numeric(frame[names[code_column]], errors="coerce"),
        }
    )
    return (
        result.dropna(subset=["symbol", "value"])
        .drop_duplicates(["date", "symbol", "field"], keep="last")
        .sort_values(["date", "symbol"])
        .reset_index(drop=True)
    )


def normalize_rq_financials(raw: Any, fields: Iterable[str]) -> pd.DataFrame:
    """Normalize one ``rq.get_pit_financials_ex`` result."""

    requested = tuple(dict.fromkeys(str(field) for field in fields))
    frame = _reset(pd.DataFrame(raw))
    if frame.empty:
        return pd.DataFrame()
    columns = _columns(frame)
    symbol_column = columns.get("order_book_id") or columns.get("symbol")
    quarter_column = columns.get("quarter")
    info_column = columns.get("info_date") or columns.get("announce_date")
    if symbol_column is None or quarter_column is None or info_column is None:
        raise DataValidationError("RQ PIT financials require order_book_id, quarter, and info_date")
    output = pd.DataFrame(
        {
            "symbol": frame[symbol_column].map(to_framework_symbol),
            "quarter": frame[quarter_column].astype(str).str.lower(),
            "info_date": pd.to_datetime(frame[info_column], errors="coerce"),
            "if_adjusted": pd.to_numeric(
                (
                    frame[columns["if_adjusted"]]
                    if "if_adjusted" in columns
                    else pd.Series(0, index=frame.index)
                ),
                errors="coerce",
            )
            .fillna(0)
            .astype(int),
        }
    )
    for field in requested:
        column = columns.get(field.lower())
        output[field] = (
            pd.to_numeric(frame[column], errors="coerce")
            if column is not None
            else pd.Series(float("nan"), index=frame.index)
        )
    return output.dropna(subset=["symbol", "quarter", "info_date"])


def normalize_rq_yield_curve(raw: Any, *, tenor: str = "1M") -> pd.DataFrame:
    """Normalize ``rq.get_yield_curve`` into monthly risk-free returns."""

    frame = _reset(pd.DataFrame(raw))
    if frame.empty:
        return pd.DataFrame()
    columns = _columns(frame)
    date_column = columns.get("date") or columns.get("trade_date") or columns.get("datetime")
    value_column = columns.get(tenor.lower()) or columns.get("yield")
    if date_column is None and len(frame.columns):
        first = frame.columns[0]
        if pd.api.types.is_datetime64_any_dtype(frame[first]):
            date_column = first
    if value_column is None:
        value_column = next(
            (column for column in frame.columns if column != date_column),
            None,
        )
    if date_column is None or value_column is None:
        raise DataValidationError("RQ yield curve requires date and tenor values")
    annual = pd.to_numeric(frame[value_column], errors="coerce")
    if not annual.dropna().empty and annual.dropna().abs().median() > 1.0:
        annual = annual / 100.0
    monthly = (1.0 + annual.clip(lower=-0.999999)) ** (1.0 / 12.0) - 1.0
    return (
        pd.DataFrame(
            {
                "date": pd.to_datetime(frame[date_column], errors="coerce"),
                "rf": monthly,
            }
        )
        .dropna()
        .drop_duplicates("date", keep="last")
        .sort_values("date")
    )


def _normalize_discovered_bars(raw: Any) -> pd.DataFrame:
    frame = _reset(pd.DataFrame(raw))
    if frame.empty:
        return pd.DataFrame()
    columns = _columns(frame)
    symbol_column = columns.get("order_book_id") or columns.get("symbol")
    date_column = columns.get("datetime") or columns.get("date") or columns.get("trading_date")
    if symbol_column is None or date_column is None:
        raise DataValidationError("RQData bars must include order_book_id and date")
    output = pd.DataFrame(
        {
            "date": pd.to_datetime(frame[date_column], errors="coerce"),
            "symbol": frame[symbol_column].map(to_framework_symbol),
        }
    )
    for source_column in frame.columns:
        if source_column in {symbol_column, date_column}:
            continue
        source_name = str(source_column).strip().lower()
        target = "amount" if source_name == "total_turnover" else source_name
        if not target or target in output:
            continue
        values = frame[source_column]
        numeric = pd.to_numeric(values, errors="coerce")
        output[target] = (
            numeric
            if values.dropna().empty or numeric.notna().sum() >= values.notna().sum()
            else values
        )
    if "volume" in output:
        output["volume"] = pd.to_numeric(output["volume"], errors="coerce") / 100.0
    missing = sorted(set(_REQUIRED_BAR_FIELDS) - set(output))
    if missing:
        raise DataValidationError(f"RQData daily bars do not include required fields: {missing}")
    return output.dropna(subset=["date", "symbol"]).reset_index(drop=True)


def _normalize_selected_bars(raw: Any, fields: Iterable[str]) -> pd.DataFrame:
    frame = _reset(pd.DataFrame(raw))
    if frame.empty:
        return pd.DataFrame()
    columns = _columns(frame)
    symbol_column = columns.get("order_book_id") or columns.get("symbol")
    date_column = columns.get("datetime") or columns.get("date") or columns.get("trading_date")
    if symbol_column is None or date_column is None:
        raise DataValidationError("RQData bars must include order_book_id and date")
    output = pd.DataFrame(
        {
            "date": pd.to_datetime(frame[date_column], errors="coerce"),
            "symbol": frame[symbol_column].map(to_framework_symbol),
        }
    )
    for field in fields:
        source = "total_turnover" if field == "amount" else field
        column = columns.get(source)
        output[field] = (
            pd.to_numeric(frame[column], errors="coerce")
            if column is not None
            else pd.Series(float("nan"), index=frame.index)
        )
    return output.dropna(subset=["date", "symbol"]).reset_index(drop=True)


def _reset(frame: pd.DataFrame) -> pd.DataFrame:
    return (
        frame.reset_index() if isinstance(frame.index, pd.MultiIndex) or frame.index.name else frame
    )


def _columns(frame: pd.DataFrame) -> dict[str, Any]:
    return {str(column).lower(): column for column in frame.columns}


def _series(frame: pd.DataFrame, columns: dict[str, Any], *names: str) -> pd.Series:
    for name in names:
        if name in columns:
            return frame[columns[name]]
    return pd.Series(pd.NA, index=frame.index, dtype="object")


def _wide_or_long_state(frame: pd.DataFrame, value_name: str) -> pd.DataFrame:
    reset = _reset(frame)
    columns = _columns(reset)
    date_column = columns.get("date") or columns.get("datetime") or columns.get("trading_date")
    symbol_column = columns.get("order_book_id") or columns.get("symbol")
    value_column = columns.get(value_name.lower()) or columns.get("value")
    if date_column is not None and symbol_column is not None:
        if value_column is None:
            candidates = [
                column for column in reset.columns if column not in {date_column, symbol_column}
            ]
            value_column = candidates[-1] if candidates else None
        if value_column is None:
            raise DataValidationError("RQData state response has no value column")
        return reset[[date_column, symbol_column, value_column]].rename(
            columns={date_column: "date", symbol_column: "symbol", value_column: value_name}
        )

    wide = frame.copy()
    if isinstance(wide.index, pd.MultiIndex):
        stacked = wide.stack(dropna=False).rename(value_name).reset_index()
        stacked_columns = list(stacked.columns)
        date_column = next(
            (column for column in stacked_columns[:-1] if _date_like(stacked[column])),
            None,
        )
        symbol_column = next(
            (
                column
                for column in stacked_columns[:-1]
                if column != date_column and stacked[column].astype(str).str.contains("\\.").any()
            ),
            None,
        )
        if date_column is not None and symbol_column is not None:
            return stacked[[date_column, symbol_column, value_name]].rename(
                columns={date_column: "date", symbol_column: "symbol"}
            )

    if not _date_like(pd.Series(wide.index)):
        raise DataValidationError("RQData state response has no date index")
    wide.index = pd.to_datetime(wide.index, errors="coerce")
    wide.index.name = "date"
    return wide.reset_index().melt(
        id_vars="date",
        var_name="symbol",
        value_name=value_name,
    )


def _date_like(values: pd.Series | pd.Index) -> bool:
    sample = pd.Series(values).dropna().head(3)
    if sample.empty:
        return False
    return pd.to_datetime(sample, errors="coerce").notna().all()


def _require_same_keys(
    left: pd.DataFrame,
    right: pd.DataFrame,
    keys: Iterable[str],
    *,
    label: str,
) -> None:
    key_columns = list(keys)
    if any(key not in left or key not in right for key in key_columns):
        if left.empty and right.empty:
            return
        raise DataValidationError(f"RQData {label} response is missing key columns")
    left_keys = left[key_columns].drop_duplicates()
    right_keys = right[key_columns].drop_duplicates()
    mismatch = left_keys.merge(right_keys, on=key_columns, how="outer", indicator=True)
    unmatched = mismatch.loc[mismatch["_merge"].ne("both")]
    if not unmatched.empty:
        raise DataValidationError(f"RQData {label} key mismatch ({len(unmatched)} unmatched rows)")


__all__ = [
    "framework_symbols",
    "normalize_rq_bars",
    "normalize_rq_daily_factor",
    "normalize_rq_financials",
    "normalize_rq_index_components",
    "normalize_rq_instrument_industry",
    "normalize_rq_instruments",
    "normalize_rq_market_state",
    "normalize_rq_suspension",
    "normalize_rq_yield_curve",
    "require_same_keys",
    "rq_order_book_ids",
]

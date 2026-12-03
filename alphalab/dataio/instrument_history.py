"""As-of views over dated instrument master slices in a frozen dataset."""
from bisect import bisect_right

import pandas as pd


class InstrumentHistory:
    def __init__(self, frame: pd.DataFrame):
        self.empty = frame.iloc[:0]
        self.slices = []
        if "snapshot_date" in frame:
            groups = frame.groupby("asset_type", dropna=False, sort=False) if "asset_type" in frame else [(None, frame)]
            for _, group in groups:
                by_date = {date: rows for date, rows in group.groupby("snapshot_date", sort=True)}
                self.slices.append((list(by_date), by_date))
        self._last_key = None
        self._last_view = self.empty

    def at(self, cutoff: pd.Timestamp) -> pd.DataFrame:
        positions = tuple(bisect_right(dates, cutoff) - 1 for dates, _ in self.slices)
        if self._last_key != positions:
            parts = [frames[dates[i]] for (dates, frames), i in zip(self.slices, positions) if i >= 0]
            view = pd.concat(parts, ignore_index=True) if parts else self.empty
            if not view.empty and view["symbol"].duplicated().any():
                view = view.sort_values("snapshot_date", kind="stable").drop_duplicates("symbol", keep="last")
            self._last_view, self._last_key = view, positions
        return self._last_view

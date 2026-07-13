"""
asian_session.py
================
STEP 3 – identify the Asian session range in London time.

The Asian session is defined here as 00:00 -> 07:00 London time (handles the
GMT/BST daylight-saving switch automatically because all timestamps are
tz-aware and converted to Europe/London before slicing).

The key outputs are the Asian High and Asian Low, which are the liquidity pools
that the London open is expected to sweep.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time as dtime
from typing import Optional

from utils import get_tz


@dataclass
class AsianRange:
    """The high/low liquidity band built during the Asian session."""

    session_date: date
    high: float
    low: float
    high_time: object
    low_time: object
    n_bars: int

    @property
    def mid(self) -> float:
        return (self.high + self.low) / 2.0

    @property
    def range_size(self) -> float:
        return self.high - self.low

    def __str__(self) -> str:
        return (
            f"AsianRange({self.session_date} "
            f"high={self.high:.5f} low={self.low:.5f} "
            f"size={self.range_size:.5f} bars={self.n_bars})"
        )


class AsianSession:
    """
    Compute the Asian session high/low from intraday data.

    Parameters
    ----------
    market_tz : str
        IANA timezone name used to define session boundaries (Europe/London).
    start, end : datetime.time
        Session window in market-local time.
    """

    def __init__(
        self,
        market_tz: str = "Europe/London",
        start: dtime = dtime(0, 0),
        end: dtime = dtime(7, 0),
    ):
        self.tz = get_tz(market_tz)
        self.market_tz_name = market_tz
        self.start = start
        self.end = end

    def _localise(self, df):
        """Return ``df`` with its index converted to market-local time."""
        idx = df.index
        # Assume tz-aware index (data feed guarantees this). If naive, treat as
        # already market-local to avoid silent double conversion.
        if idx.tz is None:
            return df
        return df.tz_convert(self.market_tz_name)

    def compute(self, intraday_df, session_date: date) -> Optional[AsianRange]:
        """
        Build the Asian range for a specific calendar date.

        Parameters
        ----------
        intraday_df : pandas.DataFrame
            tz-aware OHLC bars (e.g. M5) spanning at least the requested day's
            Asian session.
        session_date : datetime.date
            The London-local date whose Asian session we want.

        Returns
        -------
        AsianRange or None if there are no bars inside the window.
        """
        local = self._localise(intraday_df)

        # Boolean mask: same London date AND inside [start, end).
        idx = local.index
        same_day = (idx.date == session_date)
        times = idx.time
        in_window = (times >= self.start) & (times < self.end)
        mask = same_day & in_window

        window = local[mask]
        if window.empty:
            return None

        high = float(window["high"].max())
        low = float(window["low"].min())
        high_time = window["high"].idxmax()
        low_time = window["low"].idxmin()

        return AsianRange(
            session_date=session_date,
            high=high,
            low=low,
            high_time=high_time,
            low_time=low_time,
            n_bars=len(window),
        )

    def session_slice(self, intraday_df, session_date: date, start: dtime, end: dtime):
        """
        Return the London-local slice of ``intraday_df`` between two times on
        ``session_date``. Used by the strategy to grab the post-open bars.
        """
        local = self._localise(intraday_df)
        idx = local.index
        mask = (idx.date == session_date) & (idx.time >= start) & (idx.time < end)
        return local[mask]

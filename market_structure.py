"""
market_structure.py
====================
Institutional price-action structure tools (STEP 2 and STEP 5).

Implements:
    * Fractal / pivot based swing high & swing low detection
      (does NOT just compare the last two candles).
    * Market structure classification: Bullish (HH/HL), Bearish (LH/LL),
      Neutral.
    * Market Structure Shift (MSS) detection: a confirmed close through the most
      recent opposing swing point.

Everything is pure-pandas so it can be reused identically by both the live
strategy and the backtester.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import List, Optional


class Trend(str, Enum):
    """Directional bias enum, str-based so it prints/serialises cleanly."""

    BULLISH = "Bullish"
    BEARISH = "Bearish"
    NEUTRAL = "Neutral"


@dataclass
class Swing:
    """A confirmed swing (pivot) point."""

    index: int          # positional index into the source DataFrame
    time: object        # timestamp (pandas Timestamp)
    price: float        # high (for a swing high) or low (for a swing low)
    kind: str           # "high" or "low"


@dataclass
class MSSResult:
    """Outcome of a Market Structure Shift check."""

    confirmed: bool
    direction: Trend
    broken_level: Optional[float] = None   # the swing level that was broken
    break_index: Optional[int] = None      # bar index where the break closed


class MarketStructure:
    """
    Swing-based market structure analyser.

    Parameters
    ----------
    left, right : int
        Fractal width. A bar at position i is a swing high if its high is the
        strict maximum of the window [i-left, i+right] (analogous for lows).
        ``right`` bars must exist to the right for the swing to be *confirmed*,
        which is what prevents look-ahead bias.
    """

    def __init__(self, left: int = 2, right: int = 2):
        self.left = max(1, int(left))
        self.right = max(1, int(right))

    # ------------------------------------------------------------------ #
    # Swing detection (STEP 5)
    # ------------------------------------------------------------------ #
    def find_swings(self, df) -> List[Swing]:
        """
        Return all confirmed swing highs and lows in chronological order.

        Uses a symmetric fractal: bar i is a pivot high when
            high[i] > high[i-k]  for k in 1..left   AND
            high[i] > high[i+k]  for k in 1..right
        Lows are the mirror image. Ties are treated as "not a pivot" so we only
        capture unambiguous turning points.
        """
        highs = df["high"].values
        lows = df["low"].values
        times = df.index
        n = len(df)
        swings: List[Swing] = []

        for i in range(self.left, n - self.right):
            hi = highs[i]
            lo = lows[i]

            is_high = True
            is_low = True
            for k in range(1, self.left + 1):
                if not (hi > highs[i - k]):
                    is_high = False
                if not (lo < lows[i - k]):
                    is_low = False
            if is_high or is_low:
                for k in range(1, self.right + 1):
                    if is_high and not (hi > highs[i + k]):
                        is_high = False
                    if is_low and not (lo < lows[i + k]):
                        is_low = False

            if is_high:
                swings.append(Swing(i, times[i], float(hi), "high"))
            elif is_low:
                swings.append(Swing(i, times[i], float(lo), "low"))

        return swings

    def swing_highs(self, df) -> List[Swing]:
        return [s for s in self.find_swings(df) if s.kind == "high"]

    def swing_lows(self, df) -> List[Swing]:
        return [s for s in self.find_swings(df) if s.kind == "low"]

    # ------------------------------------------------------------------ #
    # Structure classification (STEP 2)
    # ------------------------------------------------------------------ #
    def classify(self, df, n_swings: int = 4) -> Trend:
        """
        Classify market structure from the sequence of recent swings.

        Logic
        -----
        * Look at the last ``n_swings`` highs and lows.
        * Higher Highs AND Higher Lows  -> Bullish.
        * Lower Highs  AND Lower Lows    -> Bearish.
        * Anything else                  -> Neutral.

        We require at least two highs and two lows to make a call; otherwise the
        structure is undefined and we return Neutral.
        """
        highs = self.swing_highs(df)[-n_swings:]
        lows = self.swing_lows(df)[-n_swings:]

        if len(highs) < 2 or len(lows) < 2:
            return Trend.NEUTRAL

        higher_highs = all(
            highs[i].price > highs[i - 1].price for i in range(1, len(highs))
        )
        higher_lows = all(
            lows[i].price > lows[i - 1].price for i in range(1, len(lows))
        )
        lower_highs = all(
            highs[i].price < highs[i - 1].price for i in range(1, len(highs))
        )
        lower_lows = all(
            lows[i].price < lows[i - 1].price for i in range(1, len(lows))
        )

        if higher_highs and higher_lows:
            return Trend.BULLISH
        if lower_highs and lower_lows:
            return Trend.BEARISH
        return Trend.NEUTRAL

    # ------------------------------------------------------------------ #
    # Market Structure Shift (STEP 5)
    # ------------------------------------------------------------------ #
    def detect_mss(self, df, direction: Trend) -> MSSResult:
        """
        Detect a Market Structure Shift in ``direction``.

        A *bullish* MSS is confirmed when price **closes above** the most recent
        confirmed swing high that itself came after a swing low – i.e. the market
        stops making lower highs and breaks structure upward. The mirror applies
        for a *bearish* MSS (close below the most recent swing low).

        The check is done on the *last* bar of ``df`` so that, when called
        bar-by-bar in the backtester or once after the London open in live mode,
        it reflects "has structure just shifted as of now?".

        Returns
        -------
        MSSResult with ``confirmed`` and, when true, the broken level.
        """
        if len(df) == 0:
            return MSSResult(False, direction)

        swings = self.find_swings(df)
        last_close = float(df["close"].iloc[-1])
        last_index = len(df) - 1

        if direction == Trend.BULLISH:
            # Most recent confirmed swing high strictly before the current bar.
            highs = [s for s in swings if s.kind == "high" and s.index < last_index]
            if not highs:
                return MSSResult(False, direction)
            ref = highs[-1]
            if last_close > ref.price:
                return MSSResult(True, Trend.BULLISH, ref.price, last_index)

        elif direction == Trend.BEARISH:
            lows = [s for s in swings if s.kind == "low" and s.index < last_index]
            if not lows:
                return MSSResult(False, direction)
            ref = lows[-1]
            if last_close < ref.price:
                return MSSResult(True, Trend.BEARISH, ref.price, last_index)

        return MSSResult(False, direction)

    # ------------------------------------------------------------------ #
    def last_opposing_swing(self, df, direction: Trend) -> Optional[Swing]:
        """
        Return the swing that a fresh MSS in ``direction`` would break.

        Useful for annotating charts / reasons. For a bullish shift that is the
        latest swing high; for bearish, the latest swing low.
        """
        swings = self.find_swings(df)
        if direction == Trend.BULLISH:
            highs = [s for s in swings if s.kind == "high"]
            return highs[-1] if highs else None
        if direction == Trend.BEARISH:
            lows = [s for s in swings if s.kind == "low"]
            return lows[-1] if lows else None
        return None

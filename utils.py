"""
utils.py
========
Shared, dependency-light helpers used across the London Open Prediction System.

Contains:
    * Logging configuration (console + rotating file handler).
    * Timezone helpers that work on Python 3.8 (pytz) and 3.9+ (zoneinfo).
    * OHLC resampling.
    * Small numeric helpers (pip conversion, safe division, rounding to tick).

Keeping these here avoids duplicating boilerplate in every module and keeps the
trading modules focused on trading logic.
"""

from __future__ import annotations

import logging
import logging.handlers
import math
import os
from datetime import datetime, time as dtime
from typing import Optional

# --------------------------------------------------------------------------- #
# Timezone handling (portable across Python 3.8 -> 3.12)
# --------------------------------------------------------------------------- #
# We standardise on IANA timezone *names* (e.g. "Europe/London") and expose a
# single ``get_tz`` factory so the rest of the codebase never imports a specific
# tz backend directly.
try:  # Python 3.9+
    from zoneinfo import ZoneInfo  # type: ignore

    def get_tz(name: str):
        """Return a tzinfo object for an IANA timezone name."""
        return ZoneInfo(name)

except ImportError:  # pragma: no cover - Python 3.8 fallback
    try:
        from backports.zoneinfo import ZoneInfo  # type: ignore

        def get_tz(name: str):
            return ZoneInfo(name)

    except ImportError:  # final fallback: pytz
        import pytz  # type: ignore

        def get_tz(name: str):
            return pytz.timezone(name)


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
def setup_logging(
    name: str = "london_open",
    log_file: Optional[str] = "logs/london_open.log",
    level: int = logging.INFO,
) -> logging.Logger:
    """
    Configure and return a module logger.

    A console handler is always attached. If ``log_file`` is provided a rotating
    file handler (5 files x 5 MB) is attached as well. Safe to call repeatedly –
    handlers are only added once per logger name.
    """
    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.propagate = False

    if logger.handlers:  # already configured
        return logger

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler()
    console.setFormatter(fmt)
    logger.addHandler(console)

    if log_file:
        os.makedirs(os.path.dirname(log_file) or ".", exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(fmt)
        logger.addHandler(file_handler)

    return logger


# --------------------------------------------------------------------------- #
# OHLC helpers
# --------------------------------------------------------------------------- #
# pandas >= 2.2 deprecated, and pandas 3.0 *removed*, the uppercase "H"/"T"/"S"
# offset aliases in favour of "h"/"min"/"s". The lowercase forms are accepted on
# every pandas we support (1.x - 3.x), so normalise before resampling to keep the
# same rule strings ("4H", "1H", ...) working across versions.
_FREQ_UNIT_ALIASES = {"H": "h", "T": "min", "S": "s"}


def _normalize_freq(rule: str) -> str:
    """Map legacy uppercase offset units to their pandas-3-safe equivalents."""
    i = 0
    while i < len(rule) and rule[i].isdigit():
        i += 1
    num, unit = rule[:i], rule[i:]
    return num + _FREQ_UNIT_ALIASES.get(unit, unit)


def resample_ohlc(df, rule: str):
    """
    Resample a tz-aware OHLC DataFrame to a coarser timeframe.

    Parameters
    ----------
    df : pandas.DataFrame
        Must be indexed by a DatetimeIndex and contain
        ['open', 'high', 'low', 'close'] and optionally 'tick_volume'.
    rule : str
        A pandas offset alias, e.g. '4H', '1D', '1H'. Legacy uppercase units are
        normalised so the call works on pandas 3.0 (which removed them).

    Returns
    -------
    pandas.DataFrame resampled and with empty periods dropped.
    """
    agg = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
    }
    if "tick_volume" in df.columns:
        agg["tick_volume"] = "sum"
    if "spread" in df.columns:
        agg["spread"] = "mean"

    out = df.resample(
        _normalize_freq(rule), label="left", closed="left"
    ).agg(agg)
    return out.dropna(subset=["open", "high", "low", "close"])


def ema(series, period: int):
    """Exponential moving average using pandas' ewm (adjust=False)."""
    return series.ewm(span=period, adjust=False).mean()


def atr(df, period: int = 14):
    """
    Average True Range.

    Expects columns ['high', 'low', 'close']. Returns a pandas Series aligned to
    ``df`` (first ``period`` values will be NaN/partial as usual for a rolling
    mean).
    """
    import pandas as pd  # local import so module imports without pandas present

    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    true_range = pd.concat(
        [
            (high - low),
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return true_range.rolling(window=period, min_periods=period).mean()


# --------------------------------------------------------------------------- #
# Numeric helpers
# --------------------------------------------------------------------------- #
def price_to_pips(price_distance: float, pip_size: float) -> float:
    """Convert a raw price distance to pips given the instrument pip size."""
    return safe_div(price_distance, pip_size)


def safe_div(numerator: float, denominator: float, default: float = 0.0) -> float:
    """Division that returns ``default`` instead of raising on a zero divisor."""
    try:
        if denominator == 0 or denominator is None:
            return default
        return numerator / denominator
    except (TypeError, ZeroDivisionError):
        return default


def round_to_step(value: float, step: float) -> float:
    """Round ``value`` down to the nearest multiple of ``step`` (e.g. lot step)."""
    if step <= 0:
        return value
    return math.floor(value / step) * step


def within_time_window(
    now: datetime, start: dtime, end: dtime
) -> bool:
    """
    Return True if the *time* component of ``now`` is within [start, end).

    Handles windows that do not cross midnight (which is all we need for the
    Asian session 00:00-07:00 and the London session).
    """
    t = now.timetz().replace(tzinfo=None) if now.tzinfo else now.time()
    return start <= t < end

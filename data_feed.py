"""
data_feed.py
============
Data access abstraction so the strategy and backtester never talk to
MetaTrader5 (or CSV files) directly.

Three implementations:
    * ``MT5DataFeed``    – live/broker data via the MetaTrader5 Python package.
    * ``CSVDataFeed``    – historical data from a CSV (backtesting / offline).
    * ``YahooDataFeed``  – free, current spot data (GBPUSD=X) for a live daily
      signal *without* MT5. Alerts-only: it is a spot proxy, not a broker, so it
      cannot size or place orders.

Both return **tz-aware** OHLC DataFrames indexed in UTC with columns:
    open, high, low, close, tick_volume, spread
Downstream code converts to London time as needed.

The MetaTrader5 import is deferred and guarded so the whole project remains
importable on machines without MT5 installed.
"""

from __future__ import annotations

import logging
from typing import Optional

from utils import get_tz, resample_ohlc

logger = logging.getLogger("london_open.data")


# --------------------------------------------------------------------------- #
# Timeframe mapping helpers
# --------------------------------------------------------------------------- #
# Map our string timeframes to (pandas resample rule). MT5 native timeframe
# constants are resolved lazily inside MT5DataFeed so this module imports
# without MetaTrader5.
_RESAMPLE_RULE = {
    "1min": "1min",
    "5min": "5min",
    "15min": "15min",
    "30min": "30min",
    "1H": "1H",
    "4H": "4H",
    "1D": "1D",
}


class BaseDataFeed:
    """Interface every feed implements."""

    def get_rates(self, timeframe: str, count: int):
        raise NotImplementedError

    def get_symbol_info(self):
        """Return a dict-like with pip/tick/lot metadata (or None)."""
        return None

    def shutdown(self):
        pass


# --------------------------------------------------------------------------- #
# MetaTrader 5 live feed
# --------------------------------------------------------------------------- #
class MT5DataFeed(BaseDataFeed):
    """
    Live data + order metadata via MetaTrader5.

    Parameters mirror the MT5 login flow. ``connect()`` must succeed before
    ``get_rates`` is used. All MT5 timestamps are treated as ``broker_tz`` and
    converted to UTC on the way out.
    """

    # Native MT5 timeframe constants, resolved after import.
    def __init__(self, symbol: str, broker_tz: str = "UTC", config=None):
        self.symbol = symbol
        self.broker_tz = broker_tz
        self.config = config
        self._mt5 = None
        self._connected = False

    def _import_mt5(self):
        if self._mt5 is None:
            import MetaTrader5 as mt5  # type: ignore

            self._mt5 = mt5
        return self._mt5

    def _tf_const(self, timeframe: str):
        mt5 = self._import_mt5()
        mapping = {
            "1min": mt5.TIMEFRAME_M1,
            "5min": mt5.TIMEFRAME_M5,
            "15min": mt5.TIMEFRAME_M15,
            "30min": mt5.TIMEFRAME_M30,
            "1H": mt5.TIMEFRAME_H1,
            "4H": mt5.TIMEFRAME_H4,
            "1D": mt5.TIMEFRAME_D1,
        }
        if timeframe not in mapping:
            raise ValueError("Unsupported timeframe for MT5: %s" % timeframe)
        return mapping[timeframe]

    def connect(self) -> bool:
        """Initialise the MT5 terminal and log in. Returns success."""
        mt5 = self._import_mt5()
        cfg = self.config

        kwargs = {}
        if cfg and getattr(cfg, "MT5_PATH", ""):
            kwargs["path"] = cfg.MT5_PATH

        if not mt5.initialize(**kwargs):
            logger.error("MT5 initialize() failed: %s", mt5.last_error())
            return False

        if cfg and cfg.MT5_LOGIN:
            authorized = mt5.login(
                login=cfg.MT5_LOGIN,
                password=cfg.MT5_PASSWORD,
                server=cfg.MT5_SERVER,
            )
            if not authorized:
                logger.error("MT5 login() failed: %s", mt5.last_error())
                mt5.shutdown()
                return False

        # Ensure symbol is visible in Market Watch.
        if not mt5.symbol_select(self.symbol, True):
            logger.error("Could not select symbol %s", self.symbol)

        self._connected = True
        logger.info("Connected to MT5 (%s).", self.symbol)
        return True

    def get_rates(self, timeframe: str, count: int):
        """Return the last ``count`` bars of ``timeframe`` as a UTC DataFrame."""
        import pandas as pd

        mt5 = self._import_mt5()
        rates = mt5.copy_rates_from_pos(
            self.symbol, self._tf_const(timeframe), 0, count
        )
        if rates is None or len(rates) == 0:
            logger.warning("No rates returned for %s %s", self.symbol, timeframe)
            return pd.DataFrame(
                columns=["open", "high", "low", "close", "tick_volume", "spread"]
            )

        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"], unit="s")
        # MT5 stamps bars in broker/server time -> localise then convert to UTC.
        df = df.set_index("time")
        df.index = df.index.tz_localize(self.broker_tz).tz_convert("UTC")
        cols = ["open", "high", "low", "close"]
        for extra in ("tick_volume", "spread"):
            if extra in df.columns:
                cols.append(extra)
        return df[cols]

    def get_symbol_info(self):
        """Return the MT5 SymbolInfo object (has point, trade_tick_value, etc.)."""
        mt5 = self._import_mt5()
        info = mt5.symbol_info(self.symbol)
        if info is None:
            logger.warning("symbol_info(%s) returned None", self.symbol)
        return info

    def get_tick(self):
        """Latest tick (bid/ask/spread) for live entry & spread checks."""
        mt5 = self._import_mt5()
        return mt5.symbol_info_tick(self.symbol)

    def get_account_info(self):
        """Return the MT5 AccountInfo (login, server, balance, ...) or None."""
        mt5 = self._import_mt5()
        info = mt5.account_info()
        if info is None:
            logger.warning("account_info() returned None: %s", mt5.last_error())
        return info

    def shutdown(self):
        if self._connected and self._mt5 is not None:
            self._mt5.shutdown()
            self._connected = False
            logger.info("MT5 connection closed.")


# --------------------------------------------------------------------------- #
# CSV feed (backtest / offline)
# --------------------------------------------------------------------------- #
class CSVDataFeed(BaseDataFeed):
    """
    Historical feed built from a single intraday CSV.

    The CSV is expected to be the finest granularity available (M1 or M5). All
    coarser timeframes (H1/H4/D1) are produced by resampling, which guarantees
    perfect internal consistency between timeframes in the backtest.

    Expected CSV columns (case-insensitive), one of:
        time/datetime, open, high, low, close[, tick_volume/volume][, spread]

    ``time`` may be:
        * a UTC ISO string, or
        * broker-local (set ``source_tz`` accordingly).
    """

    def __init__(
        self,
        csv_path: str,
        base_timeframe: str = "5min",
        source_tz: str = "UTC",
        pip_size: float = 0.0001,
    ):
        self.csv_path = csv_path
        self.base_timeframe = base_timeframe
        self.source_tz = source_tz
        self.pip_size = pip_size
        self._base = None  # cached base-timeframe DataFrame (UTC)

    def _load(self):
        import pandas as pd

        if self._base is not None:
            return self._base

        df = pd.read_csv(self.csv_path)
        df.columns = [c.strip().lower() for c in df.columns]

        # Locate the timestamp column.
        time_col = None
        for candidate in ("time", "datetime", "date", "timestamp"):
            if candidate in df.columns:
                time_col = candidate
                break
        if time_col is None:
            raise ValueError("CSV must contain a time/datetime column.")

        df[time_col] = pd.to_datetime(df[time_col], utc=False)
        df = df.set_index(time_col).sort_index()

        # Normalise volume column name.
        if "volume" in df.columns and "tick_volume" not in df.columns:
            df = df.rename(columns={"volume": "tick_volume"})

        required = ["open", "high", "low", "close"]
        missing = [c for c in required if c not in df.columns]
        if missing:
            raise ValueError("CSV missing columns: %s" % ", ".join(missing))

        # Localise to source tz then convert to UTC for a single internal std.
        # DST-safe: ambiguous fall-back hours -> NaT (dropped), non-existent
        # spring-forward hours shifted forward. FX data rarely lands on these
        # (the market is shut over the weekend transition) but be robust anyway.
        if df.index.tz is None:
            df.index = df.index.tz_localize(
                self.source_tz, ambiguous="NaT", nonexistent="shift_forward"
            )
            df = df[df.index.notna()]
        df.index = df.index.tz_convert("UTC")

        keep = required + [
            c for c in ("tick_volume", "spread") if c in df.columns
        ]
        self._base = df[keep]
        return self._base

    def full_history(self, timeframe: str):
        """Return the entire history for ``timeframe`` (used by the backtester)."""
        base = self._load()
        if timeframe == self.base_timeframe:
            return base.copy()
        rule = _RESAMPLE_RULE.get(timeframe, timeframe)
        return resample_ohlc(base, rule)

    def get_rates(self, timeframe: str, count: int):
        """Return the last ``count`` bars – kept for interface parity."""
        return self.full_history(timeframe).tail(count)


# --------------------------------------------------------------------------- #
# Yahoo Finance live feed (free, no MT5) – GBPUSD=X spot proxy
# --------------------------------------------------------------------------- #
class YahooDataFeed(BaseDataFeed):
    """
    Current market data from Yahoo Finance's public chart endpoint.

    Intended for a quick **live daily signal** when you are not on the MT5 VPS.
    It is a *spot proxy* (symbol ``GBPUSD=X``): prices are close to, but not
    identical to, your broker's, and there is no bid/ask spread or order
    routing. The system therefore runs in **alerts-only** mode on this feed.

    Timeframe handling (Yahoo has no native 4H, so we resample):
        1D   -> interval=1d, range=1y
        4H   -> interval=60m, range=60d, resampled to 4H
        5min -> interval=5m,  range=5d
    All timestamps are returned tz-aware in UTC.
    """

    _PLAN = {
        "1D": ("1d", "1y", None),
        "4H": ("60m", "60d", "4H"),
        "1H": ("60m", "60d", None),
        "5min": ("5m", "5d", None),
        "15min": ("15m", "1mo", None),
    }

    def __init__(self, symbol: str = "GBPUSD", yahoo_symbol: str = "GBPUSD=X"):
        self.symbol = symbol
        self.yahoo_symbol = yahoo_symbol
        self._cache = {}

    def _fetch_json(self, interval: str, rng: str):
        import json
        import urllib.request

        url = (
            "https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{self.yahoo_symbol}?range={rng}&interval={interval}"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read())

    def _to_frame(self, payload):
        import pandas as pd

        result = payload["chart"]["result"][0]
        ts = result["timestamp"]
        q = result["indicators"]["quote"][0]
        df = pd.DataFrame(
            {
                "open": q.get("open"),
                "high": q.get("high"),
                "low": q.get("low"),
                "close": q.get("close"),
                "tick_volume": q.get("volume"),
            },
            index=pd.to_datetime(ts, unit="s", utc=True),
        )
        # Yahoo pads with nulls around market gaps – drop incomplete bars.
        df = df.dropna(subset=["open", "high", "low", "close"])
        df["tick_volume"] = df["tick_volume"].fillna(0)
        return df

    def get_rates(self, timeframe: str, count: int):
        import pandas as pd

        if timeframe not in self._PLAN:
            raise ValueError("Unsupported timeframe for Yahoo: %s" % timeframe)
        interval, rng, resample_to = self._PLAN[timeframe]

        key = (interval, rng)
        if key not in self._cache:
            try:
                self._cache[key] = self._to_frame(self._fetch_json(interval, rng))
            except Exception as exc:  # noqa: BLE001 – degrade gracefully
                logger.error("Yahoo fetch failed (%s %s): %s", interval, rng, exc)
                return pd.DataFrame(
                    columns=["open", "high", "low", "close", "tick_volume"]
                )

        df = self._cache[key]
        if resample_to:
            df = resample_ohlc(df, resample_to)
        return df.tail(count)

    def get_symbol_info(self):
        return None  # no broker metadata on a spot proxy

    def get_tick(self):
        return None  # no bid/ask -> spread filter is skipped

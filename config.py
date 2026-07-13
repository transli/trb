"""
config.py
=========
Central configuration for the GBPUSD London Open Prediction System.

All tunable parameters, credentials and feature flags live here. Secrets are
read from environment variables (optionally loaded from a local ``.env`` file)
so that nothing sensitive is hard-coded. Non-secret strategy parameters have
sensible defaults but can also be overridden via environment variables, which
makes it easy to run several parameter sets on a VPS without editing code.

Usage
-----
    from config import CONFIG
    print(CONFIG.SYMBOL, CONFIG.RISK_PER_TRADE)

The module exposes a single ready-to-use ``CONFIG`` instance.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import time as dtime
from typing import List


# --------------------------------------------------------------------------- #
# Minimal .env loader (avoids a hard dependency on python-dotenv)
# --------------------------------------------------------------------------- #
def _load_dotenv(path: str = ".env") -> None:
    """
    Populate os.environ from a simple KEY=VALUE .env file if present.

    Existing environment variables are never overwritten. Lines starting with
    '#' and blank lines are ignored. If python-dotenv is installed it is used
    instead for full compatibility.
    """
    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(path)
        return
    except ImportError:
        pass

    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)


_load_dotenv()


# --------------------------------------------------------------------------- #
# Typed helpers for reading env vars
# --------------------------------------------------------------------------- #
def _env_str(key: str, default: str) -> str:
    return os.getenv(key, default)


def _env_float(key: str, default: float) -> float:
    try:
        return float(os.getenv(key, default))
    except (TypeError, ValueError):
        return default


def _env_int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, default))
    except (TypeError, ValueError):
        return default


def _env_bool(key: str, default: bool) -> bool:
    val = os.getenv(key)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "y", "on")


@dataclass
class Config:
    """Immutable-ish container of every system parameter."""

    # ---------------------- Instrument & timeframes ------------------------ #
    SYMBOL: str = _env_str("SYMBOL", "GBPUSD")
    # Pip size for a 5-digit GBPUSD feed. 0.0001 = 1 pip.
    PIP_SIZE: float = _env_float("PIP_SIZE", 0.0001)
    # Timeframe strings understood by the data feed / resampler.
    DAILY_TF: str = "1D"
    STRUCTURE_TF: str = "4H"          # STEP 2 – 4H market structure
    INTRADAY_TF: str = "5min"         # session scan / execution granularity

    # ---------------------- Timezones -------------------------------------- #
    # All session logic is expressed in London time (handles GMT/BST DST).
    MARKET_TZ: str = "Europe/London"
    # Timezone the broker stamps on MT5 bars. Most brokers use a fixed
    # UTC+2/UTC+3 "server" time; set this to match yours so conversion to
    # London time is correct. "UTC" is a safe default for many feeds.
    BROKER_TZ: str = _env_str("BROKER_TZ", "UTC")

    # ---------------------- Session windows (London time) ------------------ #
    ASIAN_START: dtime = dtime(0, 0)      # 00:00 London
    ASIAN_END: dtime = dtime(7, 0)        # 07:00 London
    LONDON_OPEN: dtime = dtime(8, 0)      # 08:00 London
    # How long after the London open we keep hunting for a setup.
    SETUP_SCAN_END: dtime = dtime(12, 0)  # stop looking at 12:00 London
    NY_OPEN: dtime = dtime(13, 0)         # ~London time NY open (Friday filter)

    # ---------------------- Trend / EMA (STEP 1) --------------------------- #
    EMA_FAST: int = _env_int("EMA_FAST", 20)
    EMA_SLOW: int = _env_int("EMA_SLOW", 50)

    # ---------------------- Swing / MSS (STEP 5) --------------------------- #
    # Fractal pivot definition: a swing needs SWING_LEFT bars to its left and
    # SWING_RIGHT bars to its right that are lower (for a high) / higher (low).
    SWING_LEFT: int = _env_int("SWING_LEFT", 2)
    SWING_RIGHT: int = _env_int("SWING_RIGHT", 2)
    # How many recent confirmed swings define 4H structure (HH/HL vs LH/LL).
    STRUCTURE_SWINGS: int = _env_int("STRUCTURE_SWINGS", 4)

    # ---------------------- Momentum (displacement) ------------------------ #
    # A displacement candle's range must exceed this multiple of ATR.
    MOMENTUM_ATR_MULT: float = _env_float("MOMENTUM_ATR_MULT", 1.2)

    # ---------------------- Volatility filter ------------------------------ #
    ATR_PERIOD: int = _env_int("ATR_PERIOD", 14)
    ATR_LOOKBACK_DAYS: int = _env_int("ATR_LOOKBACK_DAYS", 20)

    # ---------------------- Risk / trade management ------------------------ #
    RISK_PER_TRADE: float = _env_float("RISK_PER_TRADE", 0.01)   # 1%
    RR_RATIO: float = _env_float("RR_RATIO", 2.0)               # TP = 2 x risk
    MAX_DAILY_LOSS: float = _env_float("MAX_DAILY_LOSS", 0.03)  # 3% of balance
    MAX_CONSECUTIVE_LOSSES: int = _env_int("MAX_CONSECUTIVE_LOSSES", 3)
    # Small buffer (in pips) placed beyond the Asian high/low for the stop.
    SL_BUFFER_PIPS: float = _env_float("SL_BUFFER_PIPS", 2.0)
    # Broker constraints (overridden at runtime from symbol_info when live).
    MIN_LOT: float = _env_float("MIN_LOT", 0.01)
    MAX_LOT: float = _env_float("MAX_LOT", 50.0)
    LOT_STEP: float = _env_float("LOT_STEP", 0.01)
    # Fallback account balance used only when MT5 is unavailable (e.g. backtest).
    DEFAULT_BALANCE: float = _env_float("DEFAULT_BALANCE", 10_000.0)

    # ---------------------- Execution filters ------------------------------ #
    MAX_SPREAD_PIPS: float = _env_float("MAX_SPREAD_PIPS", 2.5)
    # Minimum confidence (STEP 6) required to consider a trade valid.
    MIN_CONFIDENCE: float = _env_float("MIN_CONFIDENCE", 60.0)
    # Block trading on Fridays once NY has opened (thin, news-driven tape).
    AVOID_FRIDAY_AFTER_NY: bool = _env_bool("AVOID_FRIDAY_AFTER_NY", True)
    # Dates (YYYY-MM-DD) to skip entirely, e.g. bank holidays. Comma separated.
    HOLIDAYS: List[str] = field(
        default_factory=lambda: [
            d.strip()
            for d in _env_str("HOLIDAYS", "").split(",")
            if d.strip()
        ]
    )

    # ---------------------- News filter ------------------------------------ #
    NEWS_ENABLED: bool = _env_bool("NEWS_ENABLED", True)
    NEWS_BLACKOUT_MINUTES: int = _env_int("NEWS_BLACKOUT_MINUTES", 30)
    NEWS_CURRENCIES: List[str] = field(
        default_factory=lambda: ["GBP", "USD"]
    )
    NEWS_IMPACTS: List[str] = field(default_factory=lambda: ["High"])
    # Free Forex Factory weekly JSON mirror. Swap for your provider if desired.
    NEWS_CALENDAR_URL: str = _env_str(
        "NEWS_CALENDAR_URL",
        "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
    )
    # Optional manual CSV override (columns: datetime_utc,currency,impact,title).
    NEWS_CSV_PATH: str = _env_str("NEWS_CSV_PATH", "")

    # ---------------------- Confidence weights (STEP 6) -------------------- #
    W_DAILY: float = _env_float("W_DAILY", 25.0)
    W_STRUCTURE: float = _env_float("W_STRUCTURE", 25.0)
    W_SWEEP: float = _env_float("W_SWEEP", 20.0)
    W_MSS: float = _env_float("W_MSS", 20.0)
    W_MOMENTUM: float = _env_float("W_MOMENTUM", 10.0)

    # ---------------------- MT5 connection --------------------------------- #
    MT5_LOGIN: int = _env_int("MT5_LOGIN", 0)
    MT5_PASSWORD: str = _env_str("MT5_PASSWORD", "")
    MT5_SERVER: str = _env_str("MT5_SERVER", "")
    MT5_PATH: str = _env_str("MT5_PATH", "")  # optional terminal64.exe path
    MT5_MAGIC: int = _env_int("MT5_MAGIC", 20250713)
    MT5_DEVIATION: int = _env_int("MT5_DEVIATION", 20)  # max slippage in points

    # ---------------------- Auto trading ----------------------------------- #
    ENABLE_AUTO_TRADING: bool = _env_bool("ENABLE_AUTO_TRADING", False)

    # ---------------------- Email alerts ----------------------------------- #
    EMAIL_ENABLED: bool = _env_bool("EMAIL_ENABLED", False)
    SMTP_HOST: str = _env_str("SMTP_HOST", "smtp.gmail.com")
    SMTP_PORT: int = _env_int("SMTP_PORT", 587)
    SMTP_USER: str = _env_str("SMTP_USER", "")
    SMTP_PASSWORD: str = _env_str("SMTP_PASSWORD", "")
    EMAIL_FROM: str = _env_str("EMAIL_FROM", "")
    EMAIL_TO: List[str] = field(
        default_factory=lambda: [
            a.strip()
            for a in _env_str("EMAIL_TO", "").split(",")
            if a.strip()
        ]
    )

    # ---------------------- Telegram alerts -------------------------------- #
    TELEGRAM_ENABLED: bool = _env_bool("TELEGRAM_ENABLED", False)
    TELEGRAM_BOT_TOKEN: str = _env_str("TELEGRAM_BOT_TOKEN", "")
    TELEGRAM_CHAT_ID: str = _env_str("TELEGRAM_CHAT_ID", "")

    # ---------------------- Persistence / logging -------------------------- #
    STATE_FILE: str = _env_str("STATE_FILE", "state/risk_state.json")
    LOG_FILE: str = _env_str("LOG_FILE", "logs/london_open.log")
    REPORT_DIR: str = _env_str("REPORT_DIR", "reports")

    # ------------------------------------------------------------------ #
    def validate(self) -> List[str]:
        """
        Sanity-check configuration and return a list of human-readable warnings.

        Never raises – the caller decides whether warnings are fatal. This keeps
        the system runnable in "alerts only" mode even if, say, MT5 creds are
        missing.
        """
        warnings: List[str] = []
        if self.EMA_FAST >= self.EMA_SLOW:
            warnings.append("EMA_FAST should be < EMA_SLOW.")
        if self.RISK_PER_TRADE <= 0 or self.RISK_PER_TRADE > 0.1:
            warnings.append("RISK_PER_TRADE outside sane range (0, 0.1].")
        if self.ENABLE_AUTO_TRADING and not self.MT5_LOGIN:
            warnings.append(
                "ENABLE_AUTO_TRADING is True but MT5_LOGIN is not set."
            )
        if self.EMAIL_ENABLED and not (self.SMTP_USER and self.EMAIL_TO):
            warnings.append("EMAIL_ENABLED but SMTP_USER/EMAIL_TO incomplete.")
        if self.TELEGRAM_ENABLED and not (
            self.TELEGRAM_BOT_TOKEN and self.TELEGRAM_CHAT_ID
        ):
            warnings.append("TELEGRAM_ENABLED but bot token/chat id missing.")
        return warnings


# Ready-to-import singleton.
CONFIG = Config()

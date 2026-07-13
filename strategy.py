"""
strategy.py
===========
The decision engine. Combines every institutional-price-action confirmation into
a single probability-weighted directional bias and a concrete trade plan.

Pipeline (mirrors the specification):
    STEP 1  Daily trend    -> EMA20 vs EMA50 vs Close.
    STEP 2  4H structure   -> HH/HL (Bullish) vs LH/LL (Bearish).
    STEP 3  Asian session  -> high/low liquidity pools (asian_session.py).
    STEP 4  Liquidity sweep-> Asian high/low swept after the London open.
    STEP 5  MSS            -> fractal-based structure shift (market_structure.py).
    STEP 6  Confidence     -> weighted score /100.
    Filters -> daily neutral, no sweep, no MSS, low ATR, wide spread, news,
               Friday-after-NY, holiday, min-confidence.

The same ``Strategy.evaluate`` call powers both live trading and the backtester,
which guarantees the backtest tests exactly the code that trades.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import List, Optional

from asian_session import AsianRange, AsianSession
from config import Config
from market_structure import MarketStructure, Trend
from utils import atr as atr_series, ema, price_to_pips


# --------------------------------------------------------------------------- #
# Result / context data classes
# --------------------------------------------------------------------------- #
@dataclass
class FilterContext:
    """Runtime-only inputs the strategy cannot derive from price alone."""

    now_local: Optional[datetime] = None      # London-local decision time
    spread_pips: Optional[float] = None       # current spread (live)
    news_event: Optional[str] = None          # title of a blocking news event
    is_holiday: bool = False


@dataclass
class TradeSignal:
    """Full, self-describing trade plan produced by the strategy."""

    session_date: date
    bias: Trend = Trend.NEUTRAL
    valid: bool = False
    confidence: float = 0.0

    entry: Optional[float] = None
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    risk_reward: float = 0.0

    asian_high: Optional[float] = None
    asian_low: Optional[float] = None

    daily_trend: Trend = Trend.NEUTRAL
    structure: Trend = Trend.NEUTRAL
    swept: bool = False
    mss: bool = False
    momentum: bool = False

    signal_time: Optional[datetime] = None    # bar that fired the setup
    reasons: List[str] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        """Flat dict for CSV/report serialisation."""
        return {
            "session_date": str(self.session_date),
            "bias": self.bias.value,
            "valid": self.valid,
            "confidence": round(self.confidence, 1),
            "entry": self.entry,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "risk_reward": round(self.risk_reward, 2),
            "asian_high": self.asian_high,
            "asian_low": self.asian_low,
            "daily_trend": self.daily_trend.value,
            "structure": self.structure.value,
            "swept": self.swept,
            "mss": self.mss,
            "momentum": self.momentum,
            "signal_time": self.signal_time.isoformat()
            if self.signal_time
            else None,
            "reasons": " | ".join(self.reasons),
            "blockers": " | ".join(self.blockers),
        }


@dataclass
class _Setup:
    """Internal: a detected sweep+MSS candidate before scoring/filtering."""

    direction: Trend
    signal_pos: int
    signal_time: datetime
    signal_close: float
    swept: bool
    mss: bool
    momentum: bool
    mss_level: Optional[float]


# --------------------------------------------------------------------------- #
# Strategy
# --------------------------------------------------------------------------- #
class Strategy:
    """Stateless evaluator: give it data, get a TradeSignal back."""

    def __init__(self, config: Config):
        self.cfg = config
        self.ms = MarketStructure(config.SWING_LEFT, config.SWING_RIGHT)
        self.session = AsianSession(
            config.MARKET_TZ, config.ASIAN_START, config.ASIAN_END
        )

    # ------------------------------------------------------------------ #
    # STEP 1 – Daily trend
    # ------------------------------------------------------------------ #
    def daily_trend(self, daily_df) -> Trend:
        """EMA20/EMA50 stack relative to Close."""
        if daily_df is None or len(daily_df) < self.cfg.EMA_SLOW:
            return Trend.NEUTRAL
        close = daily_df["close"]
        ema_fast = ema(close, self.cfg.EMA_FAST).iloc[-1]
        ema_slow = ema(close, self.cfg.EMA_SLOW).iloc[-1]
        last = close.iloc[-1]
        if last > ema_fast > ema_slow:
            return Trend.BULLISH
        if last < ema_fast < ema_slow:
            return Trend.BEARISH
        return Trend.NEUTRAL

    # ------------------------------------------------------------------ #
    # STEP 2 – 4H structure
    # ------------------------------------------------------------------ #
    def structure(self, structure_df) -> Trend:
        return self.ms.classify(structure_df, self.cfg.STRUCTURE_SWINGS)

    # ------------------------------------------------------------------ #
    # Volatility filter – ATR(14) vs prior-N-day average
    # ------------------------------------------------------------------ #
    def _atr_ok(self, daily_df) -> Optional[bool]:
        """
        True if today's ATR(14) >= mean ATR over the previous
        ATR_LOOKBACK_DAYS days. None if not enough data (treated as pass).
        """
        need = self.cfg.ATR_PERIOD + self.cfg.ATR_LOOKBACK_DAYS + 1
        if daily_df is None or len(daily_df) < need:
            return None
        a = atr_series(daily_df, self.cfg.ATR_PERIOD).dropna()
        if len(a) < self.cfg.ATR_LOOKBACK_DAYS + 1:
            return None
        current = a.iloc[-1]
        baseline = a.iloc[-(self.cfg.ATR_LOOKBACK_DAYS + 1):-1].mean()
        return bool(current >= baseline)

    # ------------------------------------------------------------------ #
    # STEP 4 + 5 – sweep + MSS detection over the post-open window
    # ------------------------------------------------------------------ #
    def _intraday_atr_value(self, day_df, pos: int) -> float:
        """ATR(14) value at bar ``pos`` on the intraday series (for momentum)."""
        a = atr_series(day_df, self.cfg.ATR_PERIOD)
        val = a.iloc[pos] if pos < len(a) else None
        if val is None or val != val:  # NaN guard
            # Fall back to mean bar range so momentum can still be assessed.
            rng = (day_df["high"] - day_df["low"]).iloc[: pos + 1]
            return float(rng.mean()) if len(rng) else 0.0
        return float(val)

    def _momentum_ok(self, day_df, pos: int, direction: Trend) -> bool:
        """
        Displacement + breakout confirmation on the signal bar.

        * Range of the signal candle must exceed MOMENTUM_ATR_MULT x ATR.
        * Bullish: close above the previous bar's high.
        * Bearish: close below the previous bar's low.
        """
        if pos < 1:
            return False
        bar = day_df.iloc[pos]
        prev = day_df.iloc[pos - 1]
        candle_range = float(bar["high"] - bar["low"])
        atr_val = self._intraday_atr_value(day_df, pos)
        displacement = atr_val > 0 and candle_range >= self.cfg.MOMENTUM_ATR_MULT * atr_val

        if direction == Trend.BULLISH:
            breakout = float(bar["close"]) > float(prev["high"])
        else:
            breakout = float(bar["close"]) < float(prev["low"])
        return bool(displacement and breakout)

    def _detect_setup(
        self, day_df, asian: AsianRange
    ) -> Optional[_Setup]:
        """
        Walk the post-London-open bars looking for the first valid
        liquidity-sweep + MSS in either direction.

        ``day_df`` is the London-local intraday slice for the session date,
        spanning the Asian session through SETUP_SCAN_END (so that fractal
        swings have context on both sides).
        """
        if day_df is None or day_df.empty:
            return None

        times = day_df.index.time
        swept_low = False
        swept_high = False

        for pos in range(len(day_df)):
            # Only *act* on bars at/after the London open.
            if times[pos] < self.cfg.LONDON_OPEN:
                continue
            if times[pos] >= self.cfg.SETUP_SCAN_END:
                break

            low = float(day_df["low"].iloc[pos])
            high = float(day_df["high"].iloc[pos])
            if low < asian.low:
                swept_low = True
            if high > asian.high:
                swept_high = True

            window = day_df.iloc[: pos + 1]

            # Bullish: swept Asian low, then structure shifts up.
            if swept_low:
                res = self.ms.detect_mss(window, Trend.BULLISH)
                if res.confirmed:
                    return _Setup(
                        direction=Trend.BULLISH,
                        signal_pos=pos,
                        signal_time=day_df.index[pos],
                        signal_close=float(day_df["close"].iloc[pos]),
                        swept=True,
                        mss=True,
                        momentum=self._momentum_ok(day_df, pos, Trend.BULLISH),
                        mss_level=res.broken_level,
                    )

            # Bearish: swept Asian high, then structure shifts down.
            if swept_high:
                res = self.ms.detect_mss(window, Trend.BEARISH)
                if res.confirmed:
                    return _Setup(
                        direction=Trend.BEARISH,
                        signal_pos=pos,
                        signal_time=day_df.index[pos],
                        signal_close=float(day_df["close"].iloc[pos]),
                        swept=True,
                        mss=True,
                        momentum=self._momentum_ok(day_df, pos, Trend.BEARISH),
                        mss_level=res.broken_level,
                    )

        return None

    # ------------------------------------------------------------------ #
    # STEP 6 – confidence scoring
    # ------------------------------------------------------------------ #
    def _score(
        self,
        bias: Trend,
        daily: Trend,
        structure: Trend,
        swept: bool,
        mss: bool,
        momentum: bool,
    ) -> float:
        score = 0.0
        if bias != Trend.NEUTRAL and daily == bias:
            score += self.cfg.W_DAILY
        if bias != Trend.NEUTRAL and structure == bias:
            score += self.cfg.W_STRUCTURE
        if swept:
            score += self.cfg.W_SWEEP
        if mss:
            score += self.cfg.W_MSS
        if momentum:
            score += self.cfg.W_MOMENTUM
        return min(score, 100.0)

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    def evaluate(
        self,
        session_date: date,
        daily_df,
        structure_df,
        intraday_df,
        context: Optional[FilterContext] = None,
    ) -> TradeSignal:
        """
        Run the full pipeline for one session date and return a TradeSignal.

        Parameters
        ----------
        session_date : date
            London-local trading date to analyse.
        daily_df : DataFrame
            D1 bars up to (and including the most recent completed) day.
        structure_df : DataFrame
            H4 bars up to the London open of ``session_date``.
        intraday_df : DataFrame
            Fine-grained (e.g. M5) bars covering at least this day's Asian
            session and the post-open scan window. tz-aware.
        context : FilterContext
            Live-only filter inputs (spread, news, holiday, decision time).
        """
        cfg = self.cfg
        ctx = context or FilterContext()
        signal = TradeSignal(session_date=session_date)

        # ---- STEP 1 & 2 -------------------------------------------------
        signal.daily_trend = self.daily_trend(daily_df)
        signal.structure = self.structure(structure_df)

        # ---- STEP 3 : Asian range --------------------------------------
        asian = self.session.compute(intraday_df, session_date)
        if asian is None:
            signal.blockers.append("No Asian session data")
            return signal
        signal.asian_high = asian.high
        signal.asian_low = asian.low

        # Build the London-local day slice used for sweep/MSS scanning.
        day_df = self.session.session_slice(
            intraday_df,
            session_date,
            cfg.ASIAN_START,
            cfg.SETUP_SCAN_END,
        )

        # ---- STEP 4 & 5 : sweep + MSS ----------------------------------
        setup = self._detect_setup(day_df, asian)

        # ---------------- Hard structural filters -----------------------
        if signal.daily_trend == Trend.NEUTRAL:
            signal.blockers.append("Daily trend Neutral")
        if setup is None:
            signal.blockers.append("No liquidity sweep + MSS setup")
            # No setup means nothing else to price; return early.
            self._finalise_blockers_only(signal, ctx, daily_df, session_date)
            return signal

        signal.bias = setup.direction
        signal.swept = setup.swept
        signal.mss = setup.mss
        signal.momentum = setup.momentum
        signal.signal_time = setup.signal_time

        # ---------------- Confidence (STEP 6) ---------------------------
        signal.confidence = self._score(
            setup.direction,
            signal.daily_trend,
            signal.structure,
            setup.swept,
            setup.mss,
            setup.momentum,
        )

        # ---------------- Entry / SL / TP -------------------------------
        self._price_trade(signal, setup, asian)

        # ---------------- Remaining filters -----------------------------
        self._apply_filters(signal, ctx, daily_df, session_date)

        # ---------------- Reasons ---------------------------------------
        self._build_reasons(signal, asian)

        # Valid only when there are no blockers.
        signal.valid = len(signal.blockers) == 0
        return signal

    # ------------------------------------------------------------------ #
    # Helpers for pricing, filters and narrative
    # ------------------------------------------------------------------ #
    def _price_trade(self, signal: TradeSignal, setup: _Setup, asian: AsianRange):
        cfg = self.cfg
        buffer = cfg.SL_BUFFER_PIPS * cfg.PIP_SIZE
        entry = setup.signal_close

        if setup.direction == Trend.BULLISH:
            stop = asian.low - buffer
            risk = entry - stop
            take = entry + cfg.RR_RATIO * risk
        else:
            stop = asian.high + buffer
            risk = stop - entry
            take = entry - cfg.RR_RATIO * risk

        signal.entry = round(entry, 5)
        signal.stop_loss = round(stop, 5)
        signal.take_profit = round(take, 5)
        signal.risk_reward = cfg.RR_RATIO if risk > 0 else 0.0

        if risk <= 0:
            signal.blockers.append("Invalid stop (non-positive risk)")

    def _apply_filters(
        self, signal: TradeSignal, ctx: FilterContext, daily_df, session_date: date
    ):
        cfg = self.cfg

        # Note: the "Daily trend Neutral" hard block is added once in
        # ``evaluate`` before this method runs, so it is not repeated here.

        # Volatility filter (ATR too low).
        atr_ok = self._atr_ok(daily_df)
        if atr_ok is False:
            signal.blockers.append("ATR below 20-day average (low volatility)")

        # Spread filter (live only).
        if ctx.spread_pips is not None and ctx.spread_pips > cfg.MAX_SPREAD_PIPS:
            signal.blockers.append(
                "Spread too high (%.1f > %.1f pips)"
                % (ctx.spread_pips, cfg.MAX_SPREAD_PIPS)
            )

        # News filter.
        if ctx.news_event:
            signal.blockers.append("News blackout: %s" % ctx.news_event)

        # Holiday filter.
        if ctx.is_holiday or session_date.isoformat() in cfg.HOLIDAYS:
            signal.blockers.append("Holiday session")

        # Friday-after-NY filter.
        if cfg.AVOID_FRIDAY_AFTER_NY and session_date.weekday() == 4:
            decision_time = ctx.now_local
            if decision_time is not None and decision_time.time() >= cfg.NY_OPEN:
                signal.blockers.append("Friday after New York open")

        # Confidence floor.
        if signal.confidence < cfg.MIN_CONFIDENCE:
            signal.blockers.append(
                "Confidence %.0f%% below minimum %.0f%%"
                % (signal.confidence, cfg.MIN_CONFIDENCE)
            )

    def _finalise_blockers_only(
        self, signal: TradeSignal, ctx: FilterContext, daily_df, session_date
    ):
        """When no setup exists we still record the other filter states."""
        atr_ok = self._atr_ok(daily_df)
        if atr_ok is False:
            signal.blockers.append("ATR below 20-day average (low volatility)")
        if ctx.is_holiday or session_date.isoformat() in self.cfg.HOLIDAYS:
            signal.blockers.append("Holiday session")
        signal.valid = False

    def _build_reasons(self, signal: TradeSignal, asian: AsianRange):
        bias = signal.bias
        if signal.daily_trend == bias:
            signal.reasons.append("Daily Trend %s" % bias.value)
        if signal.structure == bias:
            signal.reasons.append("4H %s" % bias.value)
        if signal.swept:
            side = "Low" if bias == Trend.BULLISH else "High"
            level = asian.low if bias == Trend.BULLISH else asian.high
            signal.reasons.append("Asian %s Swept (%.5f)" % (side, level))
        if signal.mss:
            signal.reasons.append("%s MSS" % bias.value)
        if signal.momentum:
            signal.reasons.append("Momentum Confirmed")

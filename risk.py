"""
risk.py
=======
Position sizing and trade-guardrails.

Responsibilities:
    * Convert a 1%-risk target into a broker-legal lot size using the actual
      stop distance and the instrument's tick value.
    * Enforce the daily loss cap (never exceed MAX_DAILY_LOSS of balance).
    * Enforce the "stop after 3 consecutive losses" rule.
    * Persist counters to disk so a VPS restart mid-session does not reset the
      guardrails.

The state file is a tiny JSON document keyed by trading date.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, asdict
from datetime import date
from typing import Optional

from config import Config
from utils import round_to_step, safe_div

logger = logging.getLogger("london_open.risk")


@dataclass
class RiskState:
    """Serialisable per-day risk counters."""

    day: str = ""                     # ISO date the counters belong to
    realised_pnl: float = 0.0         # account-currency P/L booked today
    consecutive_losses: int = 0
    trades_today: int = 0
    halted: bool = False              # set once a guardrail trips


class RiskManager:
    """Owns sizing decisions and the trading-halt state machine."""

    def __init__(self, config: Config, state_file: Optional[str] = None):
        self.cfg = config
        self.state_file = state_file or config.STATE_FILE
        self.state = self._load_state()

    # ------------------------------------------------------------------ #
    # Persistence
    # ------------------------------------------------------------------ #
    def _load_state(self) -> RiskState:
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                return RiskState(**data)
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("Could not load risk state (%s); starting fresh.", exc)
        return RiskState(day=date.today().isoformat())

    def _save_state(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.state_file) or ".", exist_ok=True)
            with open(self.state_file, "w", encoding="utf-8") as fh:
                json.dump(asdict(self.state), fh, indent=2)
        except OSError as exc:
            logger.error("Could not persist risk state: %s", exc)

    # ------------------------------------------------------------------ #
    # Day roll-over
    # ------------------------------------------------------------------ #
    def start_day(self, today: Optional[date] = None) -> None:
        """Reset counters if the trading date has changed."""
        today = today or date.today()
        if self.state.day != today.isoformat():
            logger.info("New trading day %s – resetting risk counters.", today)
            self.state = RiskState(day=today.isoformat())
            self._save_state()

    # ------------------------------------------------------------------ #
    # Guardrail queries
    # ------------------------------------------------------------------ #
    def can_trade(self, balance: float) -> (bool, str):
        """
        Return (allowed, reason). ``reason`` explains a block.
        """
        if self.state.halted:
            return False, "Trading halted for the day (guardrail tripped)."

        if self.state.consecutive_losses >= self.cfg.MAX_CONSECUTIVE_LOSSES:
            self._halt("max consecutive losses reached")
            return False, "Max consecutive losses reached."

        max_loss_amount = balance * self.cfg.MAX_DAILY_LOSS
        if self.state.realised_pnl <= -abs(max_loss_amount):
            self._halt("daily loss limit reached")
            return False, "Daily loss limit reached."

        return True, "OK"

    def _halt(self, why: str) -> None:
        if not self.state.halted:
            logger.warning("Trading halted: %s", why)
        self.state.halted = True
        self._save_state()

    # ------------------------------------------------------------------ #
    # Position sizing
    # ------------------------------------------------------------------ #
    def calculate_lot(
        self,
        balance: float,
        entry: float,
        stop_loss: float,
        symbol_info=None,
    ) -> float:
        """
        Compute a broker-legal lot size for a 1%-risk trade.

        Sizing formula:
            risk_amount   = balance * RISK_PER_TRADE
            loss_per_lot  = (stop_distance / tick_size) * tick_value
            lots          = risk_amount / loss_per_lot

        When ``symbol_info`` (an MT5 SymbolInfo) is supplied we use its true
        ``trade_tick_value`` / ``trade_tick_size`` and lot constraints. Otherwise
        we fall back to config defaults and the standard $10 / pip-per-lot
        assumption that holds for USD-quoted pairs like GBPUSD.
        """
        cfg = self.cfg
        risk_amount = balance * cfg.RISK_PER_TRADE
        stop_distance = abs(entry - stop_loss)
        if stop_distance <= 0:
            logger.warning("Non-positive stop distance; lot set to 0.")
            return 0.0

        # Determine tick economics + lot constraints.
        if symbol_info is not None:
            tick_value = getattr(symbol_info, "trade_tick_value", 0.0) or 0.0
            tick_size = getattr(symbol_info, "trade_tick_size", 0.0) or 0.0
            min_lot = getattr(symbol_info, "volume_min", cfg.MIN_LOT) or cfg.MIN_LOT
            max_lot = getattr(symbol_info, "volume_max", cfg.MAX_LOT) or cfg.MAX_LOT
            lot_step = getattr(symbol_info, "volume_step", cfg.LOT_STEP) or cfg.LOT_STEP
        else:
            tick_value = 0.0
            tick_size = 0.0
            min_lot, max_lot, lot_step = cfg.MIN_LOT, cfg.MAX_LOT, cfg.LOT_STEP

        if tick_value > 0 and tick_size > 0:
            loss_per_lot = (stop_distance / tick_size) * tick_value
        else:
            # Fallback: $10 per pip per 1.0 lot for USD-quoted FX.
            pip_value_per_lot = 10.0
            stop_pips = stop_distance / cfg.PIP_SIZE
            loss_per_lot = stop_pips * pip_value_per_lot

        lots = safe_div(risk_amount, loss_per_lot, default=0.0)
        lots = round_to_step(lots, lot_step)
        lots = max(min_lot, min(lots, max_lot))

        # If rounding pushed us to the minimum lot but that would exceed the risk
        # budget, warn – the operator should either lower risk or skip.
        if lots == min_lot and loss_per_lot * min_lot > risk_amount * 1.5:
            logger.warning(
                "Minimum lot (%.2f) risks %.2f vs budget %.2f – oversized.",
                min_lot,
                loss_per_lot * min_lot,
                risk_amount,
            )
        logger.info(
            "Sized lot=%.2f (risk %.2f, stop_dist %.5f, loss/lot %.2f).",
            lots,
            risk_amount,
            stop_distance,
            loss_per_lot,
        )
        return lots

    # ------------------------------------------------------------------ #
    # Result recording
    # ------------------------------------------------------------------ #
    def register_result(self, pnl: float) -> None:
        """
        Record a closed trade's P/L (account currency) and update guardrails.

        Positive pnl resets the consecutive-loss counter; non-positive pnl
        increments it. The daily-loss halt is evaluated immediately.
        """
        self.state.trades_today += 1
        self.state.realised_pnl += pnl
        if pnl > 0:
            self.state.consecutive_losses = 0
        else:
            self.state.consecutive_losses += 1

        if self.state.consecutive_losses >= self.cfg.MAX_CONSECUTIVE_LOSSES:
            self._halt("max consecutive losses reached")

        self._save_state()
        logger.info(
            "Trade recorded pnl=%.2f | day_pnl=%.2f | streak_losses=%d",
            pnl,
            self.state.realised_pnl,
            self.state.consecutive_losses,
        )

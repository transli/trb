"""
executor.py
===========
Optional live order execution via the MetaTrader5 Python API.

Only used when ``ENABLE_AUTO_TRADING`` is True. When False the rest of the
system runs in alerts-only mode and this module is never invoked.

Safety features:
    * Re-checks the trading guardrails (RiskManager) immediately before sending.
    * Computes the lot size from the *live* symbol tick economics.
    * Uses a filling-mode fallback so it works across broker configurations.
    * Every failure is logged with the MT5 ``retcode`` for diagnosis.
"""

from __future__ import annotations

import logging
from typing import Optional

from config import Config
from market_structure import Trend

logger = logging.getLogger("london_open.executor")


class MT5Executor:
    """Places market orders with attached SL/TP on MetaTrader5."""

    def __init__(self, config: Config, data_feed, risk_manager):
        self.cfg = config
        self.feed = data_feed          # MT5DataFeed (provides tick + symbol info)
        self.risk = risk_manager

    def _mt5(self):
        import MetaTrader5 as mt5  # type: ignore

        return mt5

    # ------------------------------------------------------------------ #
    def execute(self, signal) -> Optional[dict]:
        """
        Execute ``signal`` as a market order. Returns a small result dict or
        None if the order was not sent (blocked or failed).
        """
        if not self.cfg.ENABLE_AUTO_TRADING:
            logger.info("Auto trading disabled – not executing.")
            return None
        if not signal.valid:
            logger.info("Signal not valid – nothing to execute.")
            return None

        mt5 = self._mt5()

        # Account + guardrail re-check at the last possible moment.
        account = mt5.account_info()
        balance = account.balance if account else self.cfg.DEFAULT_BALANCE
        allowed, reason = self.risk.can_trade(balance)
        if not allowed:
            logger.warning("Execution blocked by risk manager: %s", reason)
            return None

        symbol_info = self.feed.get_symbol_info()
        tick = self.feed.get_tick()
        if symbol_info is None or tick is None:
            logger.error("Missing symbol info / tick – cannot execute.")
            return None

        is_bull = signal.bias == Trend.BULLISH
        price = tick.ask if is_bull else tick.bid
        order_type = mt5.ORDER_TYPE_BUY if is_bull else mt5.ORDER_TYPE_SELL

        # Size from the live stop distance (price used as entry reference).
        lot = self.risk.calculate_lot(
            balance=balance,
            entry=price,
            stop_loss=signal.stop_loss,
            symbol_info=symbol_info,
        )
        if lot <= 0:
            logger.error("Computed lot is zero – aborting order.")
            return None

        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": self.cfg.SYMBOL,
            "volume": float(lot),
            "type": order_type,
            "price": float(price),
            "sl": float(signal.stop_loss),
            "tp": float(signal.take_profit),
            "deviation": self.cfg.MT5_DEVIATION,
            "magic": self.cfg.MT5_MAGIC,
            "comment": "LondonOpen %s %.0f%%" % (signal.bias.value, signal.confidence),
            "type_time": mt5.ORDER_TIME_GTC,
        }

        result = self._send_with_filling_fallback(request)
        if result is None:
            return None

        if result.retcode != mt5.TRADE_RETCODE_DONE:
            logger.error(
                "Order failed retcode=%s comment=%s", result.retcode, result.comment
            )
            return None

        logger.info(
            "Order EXECUTED %s %.2f lots @ %.5f (ticket %s)",
            signal.bias.value,
            lot,
            result.price,
            result.order,
        )
        return {
            "ticket": result.order,
            "volume": lot,
            "price": result.price,
            "bias": signal.bias.value,
        }

    def _send_with_filling_fallback(self, request: dict):
        """Try each filling mode until one is accepted by the broker."""
        mt5 = self._mt5()
        for fill in (
            mt5.ORDER_FILLING_FOK,
            mt5.ORDER_FILLING_IOC,
            mt5.ORDER_FILLING_RETURN,
        ):
            request["type_filling"] = fill
            result = mt5.order_send(request)
            if result is None:
                logger.error("order_send returned None: %s", mt5.last_error())
                continue
            if result.retcode == mt5.TRADE_RETCODE_DONE:
                return result
            # Retry only on "unsupported filling" style rejections.
            if result.retcode not in (
                mt5.TRADE_RETCODE_INVALID_FILL,
                mt5.TRADE_RETCODE_REQUOTE,
            ):
                return result
        return result

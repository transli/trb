"""
main.py
=======
Entry point / orchestrator for the GBPUSD London Open Prediction System.

Modes (``python main.py <mode>``):
    live        Run one evaluation for today and alert/execute. Intended to be
                triggered by cron a few minutes after the London open.
    monitor     Stay resident and re-evaluate every few minutes across the
                London session, firing at most one alert/trade per day.
    backtest    Run the CSV backtester and write the report bundle.
    test-alerts Send a dummy alert through the email + Telegram channels.

Typical VPS cron (server clock in UTC), fires 08:10 London year-round because
cron does not know about BST; use two lines or a TZ-aware scheduler:
    10 7 * * 1-5  cd /opt/london && /usr/bin/python main.py live   # BST
    10 8 * * 1-5  cd /opt/london && /usr/bin/python main.py live   # GMT
(or simply run ``monitor`` under systemd and let it self-gate on session time.)
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import date, datetime, timezone
from typing import Optional

from alert_format import format_console
from config import CONFIG
from email_alert import EmailAlert
from news_filter import NewsFilter
from strategy import FilterContext, Strategy
from telegram_alert import TelegramAlert
from utils import get_tz, setup_logging


class LondonOpenSystem:
    """Owns the live/monitor workflow and all its collaborators."""

    def __init__(self, config=CONFIG, source: str = "mt5"):
        self.cfg = config
        # Data source for live evaluation: "mt5" (broker) or "yahoo" (free spot,
        # alerts-only). Yahoo is handy for a quick signal off the VPS.
        self.source = source
        self.log = setup_logging("london_open", config.LOG_FILE)
        self.strategy = Strategy(config)
        self.email = EmailAlert(config)
        self.telegram = TelegramAlert(config)
        self.news = (
            NewsFilter(
                currencies=config.NEWS_CURRENCIES,
                impacts=config.NEWS_IMPACTS,
                blackout_minutes=config.NEWS_BLACKOUT_MINUTES,
                calendar_url=config.NEWS_CALENDAR_URL,
                csv_path=config.NEWS_CSV_PATH,
            )
            if config.NEWS_ENABLED
            else None
        )
        self.market_tz = get_tz(config.MARKET_TZ)
        self._feed = None
        self._risk = None
        self._executor = None

    # ------------------------------------------------------------------ #
    # Lazy collaborators that require MetaTrader5 (live only)
    # ------------------------------------------------------------------ #
    def _ensure_live_stack(self) -> bool:
        """Build the feed (+ risk/executor for MT5). Returns False on failure."""
        if self._feed is not None:
            return True
        try:
            from risk import RiskManager
        except ImportError as exc:
            self.log.error("Live dependencies unavailable: %s", exc)
            return False

        if self.source == "yahoo":
            # Free spot proxy: current data, no broker, alerts-only.
            from data_feed import YahooDataFeed

            self._feed = YahooDataFeed(self.cfg.SYMBOL)
            self._risk = RiskManager(self.cfg)
            self._executor = None  # cannot place orders on a spot proxy
            self.log.info("Live source: Yahoo Finance (alerts-only).")
            return True

        # Default: MetaTrader5 broker feed.
        try:
            from data_feed import MT5DataFeed
            from executor import MT5Executor
        except ImportError as exc:
            self.log.error("MT5 dependencies unavailable: %s", exc)
            return False

        feed = MT5DataFeed(self.cfg.SYMBOL, self.cfg.BROKER_TZ, self.cfg)
        if not feed.connect():
            self.log.error("Could not connect to MT5. Live mode unavailable.")
            return False

        self._feed = feed
        self._risk = RiskManager(self.cfg)
        self._executor = MT5Executor(self.cfg, feed, self._risk)
        return True

    # ------------------------------------------------------------------ #
    # Context building
    # ------------------------------------------------------------------ #
    def _build_context(self, now_local: datetime) -> FilterContext:
        """Assemble live-only filter inputs (spread, news, holiday)."""
        spread_pips = None
        if self._feed is not None:
            tick = self._feed.get_tick()
            if tick is not None and getattr(tick, "ask", 0):
                spread_pips = (tick.ask - tick.bid) / self.cfg.PIP_SIZE

        news_title = None
        if self.news is not None:
            now_utc = datetime.now(timezone.utc)
            conflict = self.news.next_conflict(now_utc)
            if conflict is not None:
                news_title = conflict.title or "%s %s" % (
                    conflict.currency,
                    conflict.impact,
                )

        return FilterContext(
            now_local=now_local,
            spread_pips=spread_pips,
            news_event=news_title,
            is_holiday=now_local.date().isoformat() in self.cfg.HOLIDAYS,
        )

    # ------------------------------------------------------------------ #
    # One evaluation
    # ------------------------------------------------------------------ #
    def evaluate_now(self, session_date: Optional[date] = None):
        """Fetch fresh data, run the strategy, return a TradeSignal (or None)."""
        if not self._ensure_live_stack():
            return None

        now_local = datetime.now(self.market_tz)
        session_date = session_date or now_local.date()
        self._risk.start_day(session_date)

        # Pull enough history for EMA50, ATR(14)+20d baseline, and swings.
        daily_df = self._feed.get_rates(self.cfg.DAILY_TF, 200)
        structure_df = self._feed.get_rates(self.cfg.STRUCTURE_TF, 300)
        intraday_df = self._feed.get_rates(self.cfg.INTRADAY_TF, 800)

        if daily_df.empty or structure_df.empty or intraday_df.empty:
            self.log.error("Incomplete market data; skipping evaluation.")
            return None

        ctx = self._build_context(now_local)
        signal = self.strategy.evaluate(
            session_date=session_date,
            daily_df=daily_df,
            structure_df=structure_df,
            intraday_df=intraday_df,
            context=ctx,
        )
        return signal

    # ------------------------------------------------------------------ #
    # Modes
    # ------------------------------------------------------------------ #
    def run_live(self, session_date: Optional[date] = None):
        """Single-shot evaluation + output + alerts + optional execution."""
        signal = self.evaluate_now(session_date)
        if signal is None:
            print("No evaluation produced (see logs).")
            return

        # Always print the daily block.
        print(format_console(signal, self.cfg.SYMBOL))

        if signal.valid:
            self.email.send_signal(signal)
            self.telegram.send_signal(signal)
            if self.cfg.ENABLE_AUTO_TRADING and self._executor is not None:
                self._executor.execute(signal)
        else:
            self.log.info(
                "No trade for %s: %s",
                signal.session_date,
                "; ".join(signal.blockers) or "filters not met",
            )
        return signal

    def run_monitor(self, poll_seconds: int = 300):
        """
        Resident loop for a VPS. Self-gates on the London session window and
        fires at most once per day. Ctrl-C / SIGTERM exits cleanly.
        """
        self.log.info("Monitor mode started (poll every %ss).", poll_seconds)
        alerted_on: Optional[date] = None
        try:
            while True:
                now_local = datetime.now(self.market_tz)
                today = now_local.date()
                in_window = (
                    self.cfg.LONDON_OPEN <= now_local.time() < self.cfg.SETUP_SCAN_END
                    and now_local.weekday() < 5
                )
                if in_window and alerted_on != today:
                    signal = self.run_live(session_date=today)
                    if signal is not None and signal.valid:
                        alerted_on = today  # one trade/alert per day
                time.sleep(poll_seconds)
        except KeyboardInterrupt:
            self.log.info("Monitor interrupted; shutting down.")
        finally:
            self.shutdown()

    def run_test_alerts(self):
        """Send a synthetic signal through both channels to verify config."""
        from market_structure import Trend
        from strategy import TradeSignal

        demo = TradeSignal(
            session_date=date.today(),
            bias=Trend.BULLISH,
            valid=True,
            confidence=87.0,
            entry=1.35210,
            stop_loss=1.35040,
            take_profit=1.35550,
            risk_reward=2.0,
            asian_high=1.35300,
            asian_low=1.35020,
            daily_trend=Trend.BULLISH,
            structure=Trend.BULLISH,
            swept=True,
            mss=True,
            momentum=True,
            signal_time=datetime.now(timezone.utc),
            reasons=[
                "Daily Trend Bullish",
                "4H Bullish",
                "Asian Low Swept",
                "Bullish MSS",
                "Momentum Confirmed",
            ],
        )
        print(format_console(demo, self.cfg.SYMBOL))
        ok_email = self.email.send_signal(demo)
        ok_tg = self.telegram.send_signal(demo)
        print("Email sent: %s | Telegram sent: %s" % (ok_email, ok_tg))

    def shutdown(self):
        if self._feed is not None:
            self._feed.shutdown()


# --------------------------------------------------------------------------- #
# Backtest wiring (kept out of the class so it needs no MT5)
# --------------------------------------------------------------------------- #
def run_backtest(args, config=CONFIG):
    from backtester import Backtester
    from data_feed import CSVDataFeed

    log = setup_logging("london_open", config.LOG_FILE)
    if not args.csv:
        log.error("Backtest requires --csv <path to intraday CSV>.")
        return

    feed = CSVDataFeed(
        csv_path=args.csv,
        base_timeframe=config.INTRADAY_TF,
        source_tz=args.source_tz or "UTC",
        pip_size=config.PIP_SIZE,
    )
    news = None
    if config.NEWS_CSV_PATH:
        news = NewsFilter(
            currencies=config.NEWS_CURRENCIES,
            impacts=config.NEWS_IMPACTS,
            blackout_minutes=config.NEWS_BLACKOUT_MINUTES,
            csv_path=config.NEWS_CSV_PATH,
        )

    bt = Backtester(config, feed, news_filter=news, starting_balance=args.balance)
    result = bt.run(start=args.start, end=args.end)
    paths = bt.save_reports(result)

    print("\n================ BACKTEST SUMMARY ================")
    for k, v in result.metrics.items():
        print("%-20s %s" % (k, v))
    print("\nMonthly returns:")
    for month, pnl in result.monthly_returns.items():
        print("  %s : %s" % (month, pnl))
    print("\nReports:")
    for name, path in paths.items():
        print("  %-8s %s" % (name, path))
    print("=================================================\n")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="GBPUSD London Open Prediction System",
    )
    sub = p.add_subparsers(dest="mode", required=True)

    live = sub.add_parser("live", help="Single evaluation for today (cron-friendly).")
    live.add_argument(
        "--source", choices=["mt5", "yahoo"], default="mt5",
        help="Data source: mt5 (broker, can trade) or yahoo (free spot, alerts-only).",
    )

    mon = sub.add_parser("monitor", help="Resident session monitor loop.")
    mon.add_argument("--poll", type=int, default=300, help="Poll seconds.")
    mon.add_argument(
        "--source", choices=["mt5", "yahoo"], default="mt5",
        help="Data source: mt5 (broker, can trade) or yahoo (free spot, alerts-only).",
    )

    bt = sub.add_parser("backtest", help="Run the CSV backtester.")
    bt.add_argument("--csv", required=True, help="Path to intraday OHLC CSV.")
    bt.add_argument("--start", help="Start date YYYY-MM-DD.")
    bt.add_argument("--end", help="End date YYYY-MM-DD.")
    bt.add_argument("--balance", type=float, default=CONFIG.DEFAULT_BALANCE)
    bt.add_argument("--source-tz", dest="source_tz", default="UTC")

    sub.add_parser("test-alerts", help="Send a demo alert to verify channels.")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)

    # Surface any config warnings up front.
    for warning in CONFIG.validate():
        logging.getLogger("london_open").warning("CONFIG: %s", warning)

    if args.mode == "backtest":
        run_backtest(args)
        return

    source = getattr(args, "source", "mt5")
    system = LondonOpenSystem(CONFIG, source=source)
    if args.mode == "live":
        system.run_live()
        system.shutdown()
    elif args.mode == "monitor":
        system.run_monitor(poll_seconds=args.poll)
    elif args.mode == "test-alerts":
        system.run_test_alerts()


if __name__ == "__main__":
    sys.exit(main())

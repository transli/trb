"""
backtester.py
=============
Event-driven backtester for the London Open strategy.

Design goals
------------
* **No look-ahead.** For each trading day only *completed* daily candles and H4
  candles that closed *before* the London open are used, and the intraday scan
  only reacts to bars at/after 08:00 London.
* **Same code path as live.** It calls the exact ``Strategy.evaluate`` used in
  production, so what you backtest is what you trade.
* **Honest fills.** Entry is the close of the MSS signal bar; the outcome is
  resolved by walking subsequent intraday bars until SL or TP is touched. When a
  single bar spans both levels the result is booked conservatively as a loss.

Outputs (STEP: BACKTEST ENGINE): win rate, loss rate, profit factor, average RR,
max drawdown, monthly returns, equity curve and a CSV report.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

from config import Config
from data_feed import CSVDataFeed
from market_structure import Trend
from strategy import FilterContext, Strategy

logger = logging.getLogger("london_open.backtest")


@dataclass
class BacktestResult:
    """Everything a run produces, ready to serialise."""

    trades: List[dict] = field(default_factory=list)
    equity_curve: List[dict] = field(default_factory=list)
    monthly_returns: Dict[str, float] = field(default_factory=dict)
    metrics: Dict[str, float] = field(default_factory=dict)


class Backtester:
    def __init__(
        self,
        config: Config,
        feed: CSVDataFeed,
        news_filter=None,
        starting_balance: Optional[float] = None,
    ):
        self.cfg = config
        self.feed = feed
        self.news = news_filter
        self.strategy = Strategy(config)
        self.start_balance = starting_balance or config.DEFAULT_BALANCE

    # ------------------------------------------------------------------ #
    def run(self, start: Optional[str] = None, end: Optional[str] = None) -> BacktestResult:
        """
        Execute the backtest.

        ``start``/``end`` are optional 'YYYY-MM-DD' bounds on the trading date.
        """
        import pandas as pd

        # Pre-compute the three timeframes once from the base CSV.
        daily_df = self.feed.full_history(self.cfg.DAILY_TF)
        structure_df = self.feed.full_history(self.cfg.STRUCTURE_TF)
        intraday_df = self.feed.full_history(self.cfg.INTRADAY_TF)

        if intraday_df.empty:
            logger.error("No intraday data – aborting backtest.")
            return BacktestResult()

        # Work in London-local time for day bucketing.
        intraday_local = intraday_df.tz_convert(self.cfg.MARKET_TZ)

        start_d = pd.to_datetime(start).date() if start else None
        end_d = pd.to_datetime(end).date() if end else None

        equity = self.start_balance
        peak = equity
        max_dd = 0.0
        trades: List[dict] = []
        equity_curve: List[dict] = [
            {"date": None, "equity": equity, "event": "start"}
        ]

        # Iterate each London-local calendar day.
        for day, day_df in intraday_local.groupby(intraday_local.index.date):
            if start_d and day < start_d:
                continue
            if end_d and day > end_d:
                continue
            if day.weekday() >= 5:  # skip Sat/Sun
                continue

            signal = self._evaluate_day(
                day, day_df, daily_df, structure_df
            )
            if signal is None or not signal.valid:
                continue

            trade = self._simulate_trade(signal, day_df)
            if trade is None:
                continue

            # Fixed-fractional compounding: risk 1% of current equity.
            risk_amount = equity * self.cfg.RISK_PER_TRADE
            pnl = trade["r_multiple"] * risk_amount
            equity += pnl
            peak = max(peak, equity)
            drawdown = (peak - equity) / peak if peak > 0 else 0.0
            max_dd = max(max_dd, drawdown)

            trade.update(
                {
                    "risk_amount": round(risk_amount, 2),
                    "pnl": round(pnl, 2),
                    "equity": round(equity, 2),
                }
            )
            trades.append(trade)
            equity_curve.append(
                {"date": str(day), "equity": round(equity, 2), "event": trade["outcome"]}
            )

        result = BacktestResult(
            trades=trades,
            equity_curve=equity_curve,
            monthly_returns=self._monthly_returns(trades),
            metrics=self._metrics(trades, equity, max_dd),
        )
        return result

    # ------------------------------------------------------------------ #
    def _evaluate_day(self, day, day_df, daily_df, structure_df):
        """Build no-look-ahead histories and run the strategy for one day."""
        import pandas as pd

        # London open of this day, in UTC, as the information cut-off.
        london_open_utc = pd.Timestamp(
            datetime.combine(day, self.cfg.LONDON_OPEN),
            tz=self.cfg.MARKET_TZ,
        ).tz_convert("UTC")
        midnight_utc = pd.Timestamp(day, tz=self.cfg.MARKET_TZ).tz_convert("UTC")

        daily_hist = daily_df[daily_df.index < midnight_utc]
        structure_hist = structure_df[structure_df.index < london_open_utc]
        if daily_hist.empty or structure_hist.empty:
            return None

        # News + holiday context (deterministic when a news CSV is supplied).
        news_title = None
        if self.news is not None:
            conflict = self.news.next_conflict(london_open_utc.to_pydatetime())
            if conflict is not None:
                news_title = conflict.title or "%s %s" % (
                    conflict.currency,
                    conflict.impact,
                )

        ctx = FilterContext(
            now_local=datetime.combine(day, self.cfg.LONDON_OPEN),
            spread_pips=None,
            news_event=news_title,
            is_holiday=day.isoformat() in self.cfg.HOLIDAYS,
        )

        return self.strategy.evaluate(
            session_date=day,
            daily_df=daily_hist,
            structure_df=structure_hist,
            intraday_df=day_df,
            context=ctx,
        )

    # ------------------------------------------------------------------ #
    def _simulate_trade(self, signal, day_df) -> Optional[dict]:
        """
        Resolve a valid signal against subsequent intraday bars.

        Returns a trade dict including the realised R multiple, or None if the
        trade could not be simulated (no forward bars).
        """
        entry = signal.entry
        sl = signal.stop_loss
        tp = signal.take_profit
        risk = abs(entry - sl)
        if risk <= 0:
            return None

        forward = day_df[day_df.index > signal.signal_time]
        if forward.empty:
            return None

        outcome = "timeout"
        exit_price = float(forward["close"].iloc[-1])
        exit_time = forward.index[-1]

        is_bull = signal.bias == Trend.BULLISH
        for ts, bar in forward.iterrows():
            hi, lo = float(bar["high"]), float(bar["low"])
            if is_bull:
                hit_sl = lo <= sl
                hit_tp = hi >= tp
            else:
                hit_sl = hi >= sl
                hit_tp = lo <= tp

            if hit_sl and hit_tp:
                # Ambiguous bar -> assume the stop was hit first (conservative).
                outcome, exit_price, exit_time = "loss", sl, ts
                break
            if hit_sl:
                outcome, exit_price, exit_time = "loss", sl, ts
                break
            if hit_tp:
                outcome, exit_price, exit_time = "win", tp, ts
                break

        # R multiple straight from prices (exact, not assumed).
        if is_bull:
            r_multiple = (exit_price - entry) / risk
        else:
            r_multiple = (entry - exit_price) / risk

        return {
            "date": str(signal.session_date),
            "bias": signal.bias.value,
            "confidence": round(signal.confidence, 1),
            "entry": round(entry, 5),
            "stop_loss": round(sl, 5),
            "take_profit": round(tp, 5),
            "signal_time": signal.signal_time.isoformat() if signal.signal_time else "",
            "exit_time": exit_time.isoformat(),
            "exit_price": round(float(exit_price), 5),
            "outcome": outcome,
            "r_multiple": round(float(r_multiple), 3),
            "reasons": " | ".join(signal.reasons),
        }

    # ------------------------------------------------------------------ #
    def _monthly_returns(self, trades: List[dict]) -> Dict[str, float]:
        """Sum of P/L grouped by YYYY-MM."""
        monthly: Dict[str, float] = {}
        for t in trades:
            month = t["date"][:7]
            monthly[month] = round(monthly.get(month, 0.0) + t.get("pnl", 0.0), 2)
        return dict(sorted(monthly.items()))

    def _metrics(self, trades: List[dict], final_equity: float, max_dd: float) -> Dict[str, float]:
        n = len(trades)
        if n == 0:
            return {"trades": 0}

        wins = [t for t in trades if t["r_multiple"] > 0]
        losses = [t for t in trades if t["r_multiple"] <= 0]
        gross_profit = sum(t["pnl"] for t in wins)
        gross_loss = abs(sum(t["pnl"] for t in losses))
        avg_r = sum(t["r_multiple"] for t in trades) / n

        avg_win_r = sum(t["r_multiple"] for t in wins) / len(wins) if wins else 0.0
        avg_loss_r = sum(t["r_multiple"] for t in losses) / len(losses) if losses else 0.0

        return {
            "trades": n,
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(100.0 * len(wins) / n, 2),
            "loss_rate": round(100.0 * len(losses) / n, 2),
            "profit_factor": round(gross_profit / gross_loss, 3)
            if gross_loss > 0
            else float("inf"),
            "avg_r_multiple": round(avg_r, 3),
            "avg_win_r": round(avg_win_r, 3),
            "avg_loss_r": round(avg_loss_r, 3),
            "expectancy_r": round(avg_r, 3),
            "max_drawdown_pct": round(100.0 * max_dd, 2),
            "start_balance": round(self.start_balance, 2),
            "final_equity": round(final_equity, 2),
            "total_return_pct": round(
                100.0 * (final_equity - self.start_balance) / self.start_balance, 2
            ),
        }

    # ------------------------------------------------------------------ #
    def save_reports(self, result: BacktestResult, out_dir: Optional[str] = None) -> Dict[str, str]:
        """Write trades / equity / monthly / summary CSVs. Returns their paths."""
        import csv

        out_dir = out_dir or self.cfg.REPORT_DIR
        os.makedirs(out_dir, exist_ok=True)
        paths = {}

        trades_path = os.path.join(out_dir, "backtest_trades.csv")
        if result.trades:
            with open(trades_path, "w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=list(result.trades[0].keys()))
                writer.writeheader()
                writer.writerows(result.trades)
            paths["trades"] = trades_path

        equity_path = os.path.join(out_dir, "equity_curve.csv")
        with open(equity_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=["date", "equity", "event"])
            writer.writeheader()
            writer.writerows(result.equity_curve)
        paths["equity"] = equity_path

        monthly_path = os.path.join(out_dir, "monthly_returns.csv")
        with open(monthly_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["month", "pnl"])
            for month, pnl in result.monthly_returns.items():
                writer.writerow([month, pnl])
        paths["monthly"] = monthly_path

        summary_path = os.path.join(out_dir, "summary.csv")
        with open(summary_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["metric", "value"])
            for k, v in result.metrics.items():
                writer.writerow([k, v])
        paths["summary"] = summary_path

        # Optional equity-curve chart if matplotlib is available.
        try:
            self._plot_equity(result, out_dir)
            paths["chart"] = os.path.join(out_dir, "equity_curve.png")
        except Exception as exc:  # noqa: BLE001 – plotting is best-effort
            logger.info("Equity chart skipped (%s).", exc)

        logger.info("Backtest reports written to %s", out_dir)
        return paths

    def _plot_equity(self, result: BacktestResult, out_dir: str):
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        equities = [p["equity"] for p in result.equity_curve]
        plt.figure(figsize=(11, 5))
        plt.plot(equities, linewidth=1.4)
        plt.title("%s London Open – Equity Curve" % self.cfg.SYMBOL)
        plt.xlabel("Trade #")
        plt.ylabel("Equity")
        plt.grid(True, alpha=0.3)
        plt.tight_layout()
        plt.savefig(os.path.join(out_dir, "equity_curve.png"), dpi=120)
        plt.close()

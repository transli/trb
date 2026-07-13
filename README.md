# GBPUSD London Open Prediction System

A modular, institutional-price-action trading system that predicts the major
directional move after the **London Open (08:00 London time)** on GBPUSD and
optionally executes it through MetaTrader 5.

It does **not** guess. It combines multiple confirmations into a weighted
confidence score and refuses to trade unless the structural conditions and risk
filters all agree.

---

## How it decides (the pipeline)

| Step | What it does | Module |
|------|--------------|--------|
| 1 | **Daily trend** – Close vs EMA20 vs EMA50 → Bullish / Bearish / Neutral | `strategy.py` |
| 2 | **4H structure** – HH/HL (Bullish) vs LH/LL (Bearish) via swing pivots | `market_structure.py` |
| 3 | **Asian session** – high/low liquidity pools, 00:00–07:00 London | `asian_session.py` |
| 4 | **Liquidity sweep** – Asian high/low taken after the open | `strategy.py` |
| 5 | **Market Structure Shift** – fractal-based close through the last opposing swing (not a two-candle compare) | `market_structure.py` |
| 6 | **Confidence** – Daily +25, 4H +25, Sweep +20, MSS +20, Momentum +10 → /100 | `strategy.py` |

A signal is only **valid** when every hard filter passes:
Daily not Neutral · sweep present · MSS confirmed · ATR ≥ 20-day average ·
spread OK · no GBP/USD high-impact news ±30 min · not Friday-after-NY · not a
holiday · confidence ≥ `MIN_CONFIDENCE`.

**Entry/SL/TP.** Enter at the MSS signal-bar close. Stop just beyond the Asian
low (long) / high (short). Take profit at 2× risk.

---

## Architecture

```
config.py            All parameters, secrets (via env/.env), feature flags
utils.py             Logging, timezones, resampling, ATR/EMA, numeric helpers
data_feed.py         MT5DataFeed (live) + CSVDataFeed (backtest/offline)
market_structure.py  Swing pivots, HH/HL/LH/LL classification, MSS detection
asian_session.py     Asian range (London-time aware, DST-safe)
news_filter.py       Economic-calendar blackout (JSON feed or manual CSV)
strategy.py          The decision engine → TradeSignal (entry/SL/TP/reasons)
risk.py              Lot sizing, daily-loss cap, 3-loss halt, persistent state
executor.py          Optional MT5 market-order execution
email_alert.py       SMTP alerts
telegram_alert.py    Telegram Bot API alerts
alert_format.py      Shared message/console formatting
backtester.py        2-year event-driven backtest + CSV reports + equity curve
main.py              CLI orchestrator: live / monitor / backtest / test-alerts
```

---

## Install

```bash
python -m venv .venv && source .venv/bin/activate   # (Windows: .venv\Scripts\activate)
pip install -r requirements.txt
cp .env.example .env        # then edit .env with your credentials
```

`MetaTrader5` is Windows-only and only needed for **live/auto-trading**. The
backtester and all analysis run anywhere (Linux/Mac included).

---

## Usage

```bash
# One evaluation for today (run via cron a few minutes after the London open)
python main.py live

# Stay resident and self-gate on the session window (systemd-friendly)
python main.py monitor --poll 300

# Backtest ≥ 2 years from an intraday CSV
python main.py backtest --csv data/GBPUSD_M5.csv --start 2023-01-01 --end 2025-01-01

# Verify email + Telegram wiring
python main.py test-alerts
```

### Backtest CSV format
Finest granularity you have (M1 or M5). Header (case-insensitive):

```
time,open,high,low,close,tick_volume
2023-01-02 00:00:00,1.20345,1.20360,1.20330,1.20351,142
...
```
`time` may be UTC (default) or broker-local (`--source-tz "Etc/GMT-2"`). Higher
timeframes (H1/H4/D1) are resampled internally so every timeframe stays
consistent. For a **deterministic** news filter in the backtest, provide
`NEWS_CSV_PATH` (`datetime_utc,currency,impact,title`).

### Reports written to `reports/`
`backtest_trades.csv`, `equity_curve.csv`, `monthly_returns.csv`, `summary.csv`,
and `equity_curve.png` (if matplotlib is installed). Metrics include win rate,
loss rate, profit factor, average R, expectancy, and max drawdown.

---

## Running on a VPS

- Use **`monitor`** under systemd (it gates itself on the London session and
  fires once per day), or schedule **`live`** with cron. Because cron ignores
  BST, use two cron lines (07:10 and 08:10 UTC) or a TZ-aware scheduler.
- Set `BROKER_TZ` to match your broker's server time so session boundaries are
  correct — this is the single most common source of "wrong Asian range" bugs.
- Risk counters persist in `state/risk_state.json`, so a restart mid-session
  does not reset the daily-loss cap or the consecutive-loss halt.

---

## Safety & disclaimer

- `ENABLE_AUTO_TRADING=false` by default → **alerts only**. Flip to `true` only
  after you have validated behaviour on a **demo account**.
- Risk is capped at 1% per trade, 3% per day, and trading halts after 3
  consecutive losses.
- This software is provided for educational and research purposes. Trading
  leveraged FX carries substantial risk of loss. Past backtested performance
  does not guarantee future results. Use at your own risk.

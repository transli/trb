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

# Verify your MetaTrader 5 login (Windows) — connects and prints your account
python main.py test-mt5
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

## Connecting to MetaTrader 5 (live / auto-trading)

Live data and order execution go through the **MetaTrader 5 Python API**, which
drives a locally installed MT5 **desktop terminal**. That package is
**Windows-only** — run this on a Windows PC (or Windows VPS). On Linux/Mac only
the backtester and `--source yahoo` (alerts-only) work.

**MT5 does not log in with your email.** Your broker email is only your website
login. The terminal needs three things, which your broker sends in the
account-opening email (or shows in its client dashboard) for demo *and* live:

| Credential | `.env` key | What it is |
|------------|-----------|------------|
| **Login** | `MT5_LOGIN` | The **numeric** account number (e.g. `51234567`) — not your email |
| **Password** | `MT5_PASSWORD` | The **master / trading** password — *not* the read-only "investor" password |
| **Server** | `MT5_SERVER` | The exact server name, e.g. `ICMarketsSC-Demo` or `Exness-MT5Real8` |

**Setup (Windows):**

1. Install your broker's MT5 terminal and **log in to the account manually once**
   so the terminal remembers it.
2. `pip install MetaTrader5` (plus `pip install -r requirements.txt`).
3. In `.env`, set `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER` (and optionally
   `MT5_PATH` to your `terminal64.exe` if it isn't found automatically).
4. **Verify the connection** — this only reads your account, it never trades:
   ```bash
   python main.py test-mt5
   ```
   You should see `[OK] Connected` with your account number, server, balance, the
   live GBPUSD spread, and a few sample bars. A `[FAIL]` prints a checklist.
5. Run the strategy against the broker feed:
   ```bash
   python main.py live --source mt5
   ```

**Turning on auto-trading.** Keep `ENABLE_AUTO_TRADING=false` while testing — the
bot still connects, reads data, and sends alerts, it just places no orders. When
you're ready, set it `true`; you must *also* enable the terminal's **AlgoTrading**
button (and "Allow algorithmic trading" in Tools → Options → Expert Advisors).
The `test-mt5` output shows `AlgoTrading allowed: True/False` so you can confirm.
**Validate on a demo account first.**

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

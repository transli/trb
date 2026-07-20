#!/usr/bin/env bash
#
# run.sh — one command to run the GBPUSD London Open bot on Windows/WSL.
#
# It makes sure the JustMarkets MetaTrader 5 terminal is running (it auto-logs
# into your saved account), waits for it to connect, then runs the bot with the
# Windows Python that can talk to MT5.
#
# Usage:
#   ./run.sh              # live evaluation for today (default)
#   ./run.sh monitor      # resident loop; self-gates on the London session
#   ./run.sh monitor 120  # monitor, polling every 120s
#   ./run.sh test-mt5     # just verify the MT5 connection
#   ./run.sh test-alerts  # send a demo alert email
#   ./run.sh backtest --csv data/GBPUSD_m_mt5.csv --start 2026-01-01
#
set -uo pipefail
cd "$(dirname "$(readlink -f "$0")")"

MODE="${1:-live}"
MT5_EXE="/mnt/c/Program Files/JustMarkets MetaTrader 5/terminal64.exe"

# Capture-then-grep (so tasklist's exit code can't trip `pipefail`), and treat a
# transient empty first result as "unknown" rather than "not running".
mt5_running() {
    local out
    out="$(tasklist.exe 2>/dev/null || true)"
    grep -qi 'terminal64.exe' <<<"$out"
}

# ----- 1) Ensure the MT5 terminal is up (skip for offline modes) ------------- #
if [[ "$MODE" != "backtest" && "$MODE" != "test-alerts" ]]; then
    if mt5_running || { sleep 1; mt5_running; }; then
        echo "[trb] MetaTrader 5 already running."
    else
        echo "[trb] Launching MetaTrader 5..."
        if [[ -x "$MT5_EXE" ]]; then
            "$MT5_EXE" >/dev/null 2>&1 &
            disown
        else
            echo "[trb] WARNING: terminal64.exe not found at:"
            echo "        $MT5_EXE"
            echo "        Open MT5 manually, then re-run."
        fi
        for _ in $(seq 1 30); do
            mt5_running && break
            sleep 1
        done
        echo "[trb] Waiting 12s for MT5 to log in and sync prices..."
        sleep 12
    fi
fi

# ----- 2) Run the bot -------------------------------------------------------- #
echo "[trb] Running: main.py ${*:-live}"
case "$MODE" in
    live)     exec python.exe main.py live --source mt5 ;;
    monitor)  exec python.exe main.py monitor --source mt5 --poll "${2:-300}" ;;
    *)        exec python.exe main.py "$@" ;;
esac

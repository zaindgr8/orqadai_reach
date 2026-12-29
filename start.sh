#!/usr/bin/env bash
# One-command launcher: dashboard (background) + engine (foreground).
set -u
cd "$(dirname "$0")" || exit 1
mkdir -p data

DASHBOARD_PID=""

cleanup() {
  if [ -n "$DASHBOARD_PID" ] && kill -0 "$DASHBOARD_PID" 2>/dev/null; then
    echo ""
    echo "Stopping dashboard (pid $DASHBOARD_PID)..."
    kill "$DASHBOARD_PID" 2>/dev/null
    wait "$DASHBOARD_PID" 2>/dev/null
    echo "Dashboard stopped."
  fi
}
trap cleanup EXIT INT TERM

echo "=== Orqad Reach ==="

if lsof -nP -iTCP:5556 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Dashboard already running on port 5556 - leaving it as is."
else
  echo "Starting dashboard on port 5556 (log: data/dashboard.log)..."
  .venv/bin/sellbird accounts --port 5556 >>data/dashboard.log 2>&1 &
  DASHBOARD_PID=$!
  sleep 2
  if kill -0 "$DASHBOARD_PID" 2>/dev/null; then
    echo "Dashboard started (pid $DASHBOARD_PID)."
  else
    echo "WARNING: dashboard exited early - check data/dashboard.log"
    DASHBOARD_PID=""
  fi
fi

echo "Dashboard: http://127.0.0.1:5556/"
echo "Starting engine in this window. Press Ctrl+C to stop engine + dashboard."
echo ""

.venv/bin/sellbird run

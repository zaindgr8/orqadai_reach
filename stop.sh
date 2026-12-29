#!/usr/bin/env bash
# Stop engine + dashboard for THIS app only.
set -u
cd "$(dirname "$0")" || exit 1

echo "=== Stopping Orqad AI Reach / Orqad Reach ==="

# Engine + dashboard started from this folder's venv (full or relative path).
pkill -f "$PWD/.venv/bin/sellbird" 2>/dev/null && echo "Stopped sellbird processes (full path)."
pkill -f "OrqadAI Emails/.venv/bin/sellbird" 2>/dev/null && echo "Stopped sellbird processes (app path)."

# Anything still listening on the dashboard port.
PIDS="$(lsof -nP -tiTCP:5556 -sTCP:LISTEN 2>/dev/null)"
if [ -n "$PIDS" ]; then
  echo "Stopping dashboard listener on port 5556 (pid: $PIDS)..."
  kill $PIDS 2>/dev/null
fi

sleep 1
if lsof -nP -iTCP:5556 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "WARNING: something is still listening on port 5556."
else
  echo "Dashboard port 5556 is free. All stopped."
fi

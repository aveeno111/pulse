#!/bin/bash
# Double-click to start Pulse in the macOS Terminal app.
cd "$(dirname "$0")"
if lsof -ti tcp:8765 >/dev/null 2>&1; then
  echo "Pulse is already running somewhere else (port 8765 is busy)."
  echo "Stop the other copy first (Ctrl+C in its window), then double-click this again."
  read -n 1 -p "Press any key to close…"; exit 1
fi
exec ./run.sh

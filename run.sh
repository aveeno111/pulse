#!/bin/bash
# Pulse launcher: sets up a virtualenv on first run, keeps yt-dlp fresh, opens the app.
cd "$(dirname "$0")"
PY=$(command -v python3.14 || command -v python3.13 || command -v python3.12 || command -v python3.11 || command -v python3.10 || command -v python3)
if ! "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
  echo "Pulse needs Python 3.10 or newer. Install it with:  brew install python"; read -n 1 -p "Press any key to close…"; exit 1
fi
# (Re)build the environment if it's missing or broken (e.g. after the folder was moved)
if ! .venv/bin/python -c "import flask, yt_dlp, ytmusicapi" >/dev/null 2>&1; then
  echo "Setting up Pulse (one time, about a minute)…"
  rm -rf .venv && "$PY" -m venv .venv && .venv/bin/python -m pip install -q -r requirements.txt || { echo "Setup failed."; exit 1; }
fi
# YouTube changes often; keeping yt-dlp current avoids most download errors (after the server has loaded).
(sleep 8; .venv/bin/python -m pip install -q -U "yt-dlp[default]" >/dev/null 2>&1) &
(sleep 1.5 && open "http://localhost:${PORT:-8765}") &
exec .venv/bin/python server.py

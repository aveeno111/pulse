#!/bin/bash
# Used by Pulse.app: start Pulse quietly in the background (if needed) and open its window.
cd "$(dirname "$0")"
PORT=${PORT:-8765}
URL="http://localhost:$PORT"
DATA=${PULSE_DATA_DIR:-data}

open_window() {
  [ -n "$PULSE_NO_WINDOW" ] && return
  if [ -d "/Applications/Google Chrome.app" ] || [ -d "$HOME/Applications/Google Chrome.app" ]; then
    # Chrome "app mode": its own window with no tabs or address bar, like a real app
    open -na "Google Chrome" --args --app="$URL" --window-size=1440,920
  else
    open "$URL"
  fi
}

up() { curl -s -o /dev/null --max-time 1 "$URL/api/auth"; }

start_server() {
  mkdir -p "$DATA"
  PORT=$PORT nohup .venv/bin/python server.py >> "$DATA/pulse.log" 2>&1 &
  for _ in $(seq 1 60); do up && break; sleep 0.25; done
}

# Can Pulse read the browser's sign-in? macOS asks "access data from other apps" the first time, but only
# while the Pulse icon is still open, so this runs before the icon finishes. Waits for the answer.
access() { curl -s --max-time 180 "$URL/api/browser-access" | grep -o '"ok": *[a-z]*' | grep -o '[a-z]*$'; }

ask_settings() {
  [ -n "$PULSE_NO_WINDOW" ] && return
  /usr/bin/osascript >/dev/null 2>&1 <<'APPLESCRIPT'
set r to button returned of (display dialog "Pulse needs your OK to read your YouTube Music sign-in from Chrome." & return & return & "In System Settings › Privacy & Security, find the section about data from other apps and turn on Pulse. Then quit Pulse and open it again." buttons {"Not now", "Open Settings"} default button 2 with title "Pulse" with icon note)
if r is "Open Settings" then do shell script "open 'x-apple.systempreferences:com.apple.preference.security?Privacy'"
APPLESCRIPT
}

if up; then
  if [ "$(access)" = "false" ]; then
    # This Pulse was started earlier without access (macOS couldn't ask then): restart it under this launch
    curl -s -o /dev/null --max-time 3 -X POST "$URL/api/quit"
    for _ in $(seq 1 20); do up || break; sleep 0.25; done
    start_server
    [ "$(access)" = "false" ] && ask_settings
  fi
  open_window; exit 0
fi

# First run, or the environment broke (e.g. folder moved): do the visible setup in Terminal instead
if ! .venv/bin/python -c "import flask, yt_dlp, ytmusicapi" >/dev/null 2>&1; then
  open -a Terminal "Start Pulse.command"; exit 0
fi

start_server
[ "$(access)" = "false" ] && ask_settings
# Keep yt-dlp fresh for next time (after the server has loaded the current one)
( .venv/bin/python -m pip install -q -U "yt-dlp[default]" >/dev/null 2>&1 & )
open_window

#!/usr/bin/env bash
# Builds "<APP_NAME>.app" (name from scripts/app.conf): a Dock launcher that starts the dashboard (if it isn't running yet)
# and opens it in its own window, like a normal Mac app.
# Usage: scripts/make_app.sh [output folder]   (default: ~/Applications)
# Then drag the app from that folder to your Dock. Run it again after moving the project folder or changing
# this script. Code updates need no rebuild: on the next click the launcher restarts the server if app files
# are newer than the running server.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/app.conf
PROJECT="${PROJECT:-$(pwd -P)}"
OUT="${1:-$HOME/Applications}"
APP="$OUT/$APP_NAME.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp app/static/icons/AppIcon.icns "$APP/Contents/Resources/AppIcon.icns"
printf '%s' "$PROJECT" > "$APP/Contents/Resources/project-path"   # lets the installer find this copy for updates

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>$APP_NAME</string>
  <key>CFBundleDisplayName</key><string>$APP_NAME</string>
  <key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>launcher</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>LSUIElement</key><false/>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST

# The launcher itself. PROJECT is baked in at build time.
{
  echo '#!/bin/bash'
  printf 'PROJECT=%q\n' "$PROJECT"
  printf 'APP_NAME=%q\n' "$APP_NAME"
  printf 'LOG=%q\n' "$PROJECT/data/server.log"
  printf 'AGENT="gui/$(id -u)/%s"\n' "$LAUNCHD_LABEL"
  cat <<'LAUNCH'
# Finder starts apps with a bare PATH, so add the usual places uv lives.
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
PORT=$( { sed -n 's/^PORT=//p' "$PROJECT/.env" 2>/dev/null || true; } | tail -1 | tr -d '"'"'"' \r')
PORT="${PORT:-8787}"
API="http://127.0.0.1:$PORT/"   # launcher checks go straight to the loopback address
URL="http://localhost:$PORT/"    # the browser opens localhost: passkeys need a domain
# The server writes this owner-only token so the launcher can check and restart it while the app is locked.
TOKEN_HDR="X-Launcher-Token: $(cat "$PROJECT/data/.launcher_token" 2>/dev/null)"

up() { curl -fsS -o /dev/null --max-time 1 "${API}api/auth/status"; }
TLOG="$PROJECT/data/launcher.log"; T0=$(perl -MTime::HiRes=time -e 'printf "%.2f", time')
mark() { printf '%s +%ss %s\n' "$(date '+%F %T')" "$(perl -MTime::HiRes=time -e "printf '%.1f', time-$T0")" "$1" >>"$TLOG"; }
mark "clicked"
PY="$PROJECT/.venv/bin/python"
STARTING="$PROJECT/data/.starting"   # when this launcher last started the server (epoch seconds)
WAIT_S=120                            # the first start after an update can take a minute or two (see below)
# Python's compiled cache for the app code, so the first start after an update doesn't build it. Quiet, never fatal.
precompile() { [ -x "$PY" ] && "$PY" -m compileall -q -j 0 "$PROJECT/app" >/dev/null 2>&1 || true; }
notify() { osascript -e "display notification \"$1\" with title \"$APP_NAME\"" >/dev/null 2>&1 || true; }

# Code updates apply on the next click: if any app file is newer than the running server, restart it.
# Skipped while a sync is running (it restarts on a later click instead).
if up; then
  INFO=$(curl -fsS --max-time 2 -H "$TOKEN_HDR" "${API}api/server" 2>/dev/null || true)
  UPTIME=$(printf '%s' "$INFO" | sed -n 's/.*"uptime_s":\([0-9]*\).*/\1/p')
  if [ -n "$UPTIME" ]; then
    SERVER_START=$(( $(date +%s) - UPTIME ))
    NEWEST=$(find "$PROJECT/app" "$PROJECT/pyproject.toml" "$PROJECT/uv.lock" -type f \
               ! -name '*.pyc' ! -path '*/__pycache__/*' -exec stat -f %m {} + 2>/dev/null | sort -n | tail -1)
    if [ -n "$NEWEST" ] && [ "$NEWEST" -gt "$SERVER_START" ]; then
      if printf '%s' "$INFO" | grep -q '"kind":"sync"'; then
        mark "code changed, but a sync is running: not restarting now"
      else
        mark "code changed since server start: restarting"
        notify "Updating to the new version: this first start can take a minute."
        precompile   # while the old server still answers, so the restart itself is quicker
        mark "precompiled"
        curl -fsS -o /dev/null --max-time 2 -H 'Content-Type: application/json' \
             -H 'X-Requested-With: coldbook' -H "$TOKEN_HDR" \
             -d '{"force":true}' "${API}api/server/stop" || true
        for _ in $(seq 1 40); do up || break; sleep 0.25; done
        RESTARTED=1
      fi
    fi
  fi
fi

if ! up; then
  STARTED=1
  NOW=$(date +%s); LAST=$(cat "$STARTING" 2>/dev/null || echo 0)
  case "$LAST" in ''|*[!0-9]*) LAST=0 ;; esac
  if [ $(( NOW - LAST )) -lt "$WAIT_S" ]; then
    # Another click already started it moments ago: starting it again would kill that start and begin over.
    mark "already starting (since $(( NOW - LAST ))s): waiting"
  else
    echo "$NOW" > "$STARTING"
    if launchctl print "$AGENT" >/dev/null 2>&1; then
      launchctl kickstart "$AGENT" >/dev/null 2>&1          # login agent installed: start it (no -k: never kill a start)
    else
      cd "$PROJECT" || exit 1
      ( nohup "$PROJECT/scripts/run.sh" >>"$LOG" 2>&1 & )    # detached, keeps running after this exits
    fi
  fi
  # The first start after an update can take a minute or two (macOS checks the new files), so wait up to WAIT_S.
  for i in $(seq 1 $(( WAIT_S * 4 ))); do
    up && break
    [ "$i" = 24 ] && notify "Starting… the first start after an update can take a minute."
    # Every 5 s: if launchd has no server process at all (say the old one was still exiting when it was asked to
    # start), start it now. A process that is running but not answering yet is left alone.
    if [ $(( i % 20 )) = 0 ] && launchctl print "$AGENT" >/dev/null 2>&1 \
       && ! launchctl print "$AGENT" 2>/dev/null | grep -q "state = running"; then
      launchctl kickstart "$AGENT" >/dev/null 2>&1; mark "not running yet: started again"
    fi
    sleep 0.25
  done
  mark "done waiting"
  rm -f "$STARTING"
  if ! up; then
    mark "server did not start"
    osascript - "$APP_NAME" "$LOG" >/dev/null <<'OSA'
on run argv
  display alert (item 1 of argv) & " didn't start" message "Details are in " & (item 2 of argv) & " and data/app.log." as critical
end run
OSA
    exit 1
  fi
fi

[ -n "${STARTED:-}" ] || mark "server was already running (code unchanged)"
# 0) Zen Browser, if installed: a new tab in the open Zen window (starts Zen if needed).
for z in "/Applications/Zen.app" "/Applications/Zen Browser.app" "$HOME/Applications/Zen.app" "$HOME/Applications/Zen Browser.app"; do
  if [ -d "$z" ]; then open -a "$z" "$URL"; mark "opened in Zen"; exit 0; fi
done
# 1) An installed web app (Chrome/Edge/Brave "Install Portfolio") opens as its own app.
for d in "$HOME/Applications/Chrome Apps.localized" "$HOME/Applications/Edge Apps.localized" "$HOME/Applications/Brave Browser Apps.localized"; do
  for a in "$d"/*Portfolio*.app; do [ -d "$a" ] && { open "$a"; exit 0; }; done
done
# 2) Otherwise a Chromium browser in app mode: its own window, no tabs or address bar.
for b in "Google Chrome" "Brave Browser" "Microsoft Edge" "Chromium"; do
  bin="/Applications/$b.app/Contents/MacOS/$b"
  [ -x "$bin" ] || bin="$HOME/Applications/$b.app/Contents/MacOS/$b"
  if [ -x "$bin" ]; then ( "$bin" --app="$URL" >/dev/null 2>&1 & ); exit 0; fi
done
# 3) Otherwise the default browser.
open "$URL"
LAUNCH
} > "$APP/Contents/MacOS/launcher"
chmod +x "$APP/Contents/MacOS/launcher"
touch "$APP"
echo "Built: $APP"
echo "Drag it to your Dock. It starts the dashboard if needed and opens it in its own window."

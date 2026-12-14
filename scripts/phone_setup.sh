#!/usr/bin/env bash
# Phone access through Tailscale, step by step. The installer runs this when you answer yes to
# "Also open Coldbook from your phone?"; you can also run it yourself any time: scripts/phone_setup.sh
#
# It never installs Tailscale or signs in for you: it opens the download page or the Tailscale app, waits
# while you do that, then turns on the Phone access plugin and runs `tailscale serve --bg <port>`.
# Press Enter at any "Waiting" line to skip that step. Settings → Plugins → Phone access does the same.
set -uo pipefail
cd "$(dirname "$0")/.."
PROJECT="$(pwd -P)"
# shellcheck source=app.conf
. scripts/app.conf
PY="$PROJECT/.venv/bin/python"
[ -x "$PY" ] || { echo "  Run the installer first (Install $APP_NAME.command)." >&2; exit 1; }
PORT=$( { sed -n 's/^PORT=//p' "$PROJECT/.env" 2>/dev/null || true; } | tail -1 | tr -d '"'"'"' \r')
PORT="${PORT:-8787}"

if [ -t 1 ]; then B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; D=$'\033[2m'; N=$'\033[0m'; else B=""; G=""; Y=""; D=""; N=""; fi
ok()   { printf '  %s✓%s %s\n' "$G" "$N" "$1"; }
note() { printf '  %s%s%s\n' "$D" "$1" "$N"; }
warn() { printf '  %s!%s %s\n' "$Y" "$N" "$1"; }

status() { (cd "$PROJECT" && "$PY" -m app.services.tailscale status "$PORT" 2>/dev/null) || true; }
field() { printf '%s\n' "$ST" | sed -n "s/^$1=//p" | head -1; }
refresh() { ST="$(status)"; }

# wait_until "message" check_function [seconds]: polls every 3 s; Enter skips. Returns 0 once the check passes.
wait_until() {
  local msg="$1" check="$2" limit="${3:-900}" waited=0
  note "$msg (press Enter to skip)"
  while ! "$check"; do
    if [ -t 0 ]; then read -r -t 3 _ && return 1; else sleep 3; fi
    waited=$((waited + 3)); [ "$waited" -ge "$limit" ] && return 1
  done
  return 0
}
installed() { refresh; [ "$(field installed)" = 1 ]; }
running()   { refresh; [ "$(field running)" = 1 ]; }
serving()   { refresh; [ "$(field serving)" = 1 ]; }

printf '\n%sPhone access (Tailscale)%s\n' "$B" "$N"
refresh

# 1. Tailscale on this Mac
if ! installed; then
  note "Tailscale is a free private network between your own devices. Install it on this Mac:"
  note "the Mac App Store version is easiest. Open it once after installing."
  open "https://tailscale.com/download/mac" 2>/dev/null || true
  if ! wait_until "Waiting for Tailscale to be installed..." installed; then
    warn "Skipped. Finish later in $APP_NAME → Settings → Plugins → Phone access, or run scripts/phone_setup.sh"; exit 0
  fi
fi
ok "Tailscale is installed"

# 2. Signed in
if ! running; then
  open -a Tailscale 2>/dev/null || true
  note "Sign in from the Tailscale window or its menu bar icon (Google, Apple, Microsoft, GitHub or email)."
  note "Remember which account: your phone signs in with the same one."
  if ! wait_until "Waiting for Tailscale to connect..." running; then
    warn "Skipped. Finish later in $APP_NAME → Settings → Plugins → Phone access, or run scripts/phone_setup.sh"; exit 0
  fi
fi
NAME="$(field name)"
ok "Signed in to Tailscale as ${NAME:-this Mac}"

# 3. Plugin on, and share the port in the tailnet
(cd "$PROJECT" && "$PY" -m app.services.remote_access on >/dev/null) && ok "Phone access plugin is on"
if serving; then
  ok "Already shared in your tailnet"
else
  TSBIN="$(field cli)"
  OUT="$(mktemp -t coldbook-serve)"
  TAILSCALE_BE_CLI=1 "$TSBIN" serve --bg "$PORT" >"$OUT" 2>&1 &
  PID=$!
  URL=""
  for _ in $(seq 1 40); do
    kill -0 "$PID" 2>/dev/null || break
    URL="$(grep -o 'https://login\.tailscale\.com/[^[:space:]]*' "$OUT" | head -1 || true)"
    [ -n "$URL" ] && break
    sleep 0.3
  done
  if [ -n "$URL" ]; then
    note "Your tailnet needs HTTPS turned on once. Opening Tailscale's page: click Enable there."
    open "$URL" 2>/dev/null || note "Open this link: $URL"
    done_serving() { ! kill -0 "$PID" 2>/dev/null; }
    if ! wait_until "Waiting for HTTPS to be enabled..." done_serving; then
      kill "$PID" 2>/dev/null || true
      warn "Skipped. Finish later in $APP_NAME → Settings → Plugins → Phone access"; rm -f "$OUT"; exit 0
    fi
  else
    wait "$PID" 2>/dev/null || true
  fi
  if serving; then ok "Shared in your tailnet"
  else warn "Tailscale didn't turn sharing on: $(tr -s '[:space:]' ' ' <"$OUT" | cut -c1-200)"; rm -f "$OUT"; exit 0; fi
  rm -f "$OUT"
fi

# 4. The phone
printf '\n%sNow on your phone:%s\n' "$B" "$N"
note "1. Install Tailscale: App Store (iPhone) or Google Play (Android). Sign in with the same account."
note "2. With Tailscale connected, open:  ${B}https://${NAME}/${N}"
note "3. Sign in with your $APP_NAME password. Tip: Add to Home Screen, and add a passkey in Settings → Security."
note "QR codes for all of this: $APP_NAME → Settings → Plugins → Phone access."

#!/usr/bin/env bash
# Install the launchd agent so the dashboard starts at login (127.0.0.1 only). The installer runs this for you.
# Label and log name come from scripts/app.conf.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/app.conf
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
DIR="$(pwd -P)"; DEST="$HOME/Library/LaunchAgents/$LAUNCHD_LABEL.plist"
PORT=$( { sed -n 's/^PORT=//p' .env 2>/dev/null || true; } | tail -1 | tr -d '"'"'"' \r'); PORT="${PORT:-8787}"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
# The plist template uses # as the sed separator, so escape &, # and \ in the values.
esc() { printf '%s' "$1" | sed -e 's/[&#\\]/\\&/g'; }
[ -x "$DIR/.venv/bin/python" ] || { echo "Run the installer first (it sets up .venv)." >&2; exit 1; }
sed -e "s#__PROJECT_DIR__#$(esc "$DIR")#g" \
    -e "s#__LABEL__#$(esc "$LAUNCHD_LABEL")#g" -e "s#__PORT__#$PORT#g" \
    deploy/launchd.plist > "$DEST"
SVC="gui/$(id -u)/$LAUNCHD_LABEL"
# Unloading is asynchronous: bootstrapping again too soon fails with "5: Input/output error". Wait, then retry.
launchctl bootout "$SVC" 2>/dev/null || true
for _ in $(seq 1 40); do launchctl print "$SVC" >/dev/null 2>&1 || break; sleep 0.25; done
ok=0
for _ in 1 2 3 4 5; do
  if launchctl bootstrap "gui/$(id -u)" "$DEST" 2>/dev/null; then ok=1; break; fi
  launchctl print "$SVC" >/dev/null 2>&1 && { ok=1; break; }   # already loaded is fine too
  sleep 1
done
[ "$ok" = 1 ] || { echo "macOS refused to load the login item ($DEST)." >&2; exit 1; }
echo "Installed. Open http://localhost:$PORT (log: data/server.log)"

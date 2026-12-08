#!/usr/bin/env bash
# Install the launchd agent so the dashboard starts at login (127.0.0.1 only). The installer runs this for you.
# Label and log name come from scripts/app.conf.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/app.conf
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
DIR="$(pwd -P)"; UV="$(command -v uv)"; DEST="$HOME/Library/LaunchAgents/$LAUNCHD_LABEL.plist"
PORT=$( { sed -n 's/^PORT=//p' .env 2>/dev/null || true; } | tail -1 | tr -d '"'"'"' \r'); PORT="${PORT:-8787}"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
# The plist template uses # as the sed separator, so escape &, # and \ in the values.
esc() { printf '%s' "$1" | sed -e 's/[&#\\]/\\&/g'; }
sed -e "s#__PROJECT_DIR__#$(esc "$DIR")#g" -e "s#__UV__#$(esc "$UV")#g" -e "s#__HOME__#$(esc "$HOME")#g" \
    -e "s#__LABEL__#$(esc "$LAUNCHD_LABEL")#g" -e "s#__LOG__#$(esc "$LOG_NAME")#g" -e "s#__PORT__#$PORT#g" \
    deploy/launchd.plist > "$DEST"
launchctl bootout "gui/$(id -u)/$LAUNCHD_LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$DEST"
echo "Installed. Open http://localhost:$PORT (logs: ~/Library/Logs/$LOG_NAME.log)"

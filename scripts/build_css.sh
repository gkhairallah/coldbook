#!/usr/bin/env bash
# Rebuild app/static/css/app.css with the Tailwind standalone CLI (no Node needed).
# The compiled CSS is committed, so you only need this after changing templates or styles.
set -euo pipefail
cd "$(dirname "$0")/.."
BIN=bin/tailwindcss
if [[ ! -x "$BIN" ]]; then
  mkdir -p bin
  ARCH=$(uname -m); [[ "$ARCH" == "arm64" ]] && T=macos-arm64 || T=macos-x64
  curl -sSL -o "$BIN" "https://github.com/tailwindlabs/tailwindcss/releases/latest/download/tailwindcss-$T"
  chmod +x "$BIN"
fi
"$BIN" -i app/static/css/input.css -o app/static/css/app.css --minify "$@"

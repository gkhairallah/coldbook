#!/usr/bin/env bash
# Start the dashboard on 127.0.0.1 only. Usage: scripts/run.sh [--reload]
set -euo pipefail
cd "$(dirname "$0")/.."
PORT="${PORT:-8787}"
exec uv run uvicorn app.main:app --host 127.0.0.1 --port "$PORT" --no-proxy-headers --timeout-graceful-shutdown 2 "$@"

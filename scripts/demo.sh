#!/usr/bin/env bash
# A second copy of the app on made-up sample data, with no sign-in: for screenshots and quick demos.
#   scripts/demo.sh [port]                    (default port 8788; your normal app keeps running on its own port)
#   DEMO_AS_OF=2026-12-01 scripts/demo.sh     (rebuild the sample dated that day, so screenshots repeat exactly)
# It never opens your own data or keys, makes no network connections, and can't buy or send (app/demo.py).
set -euo pipefail
cd "$(dirname "$0")/.."
PORT="${1:-${PORT:-8788}}"
if [ -n "${DEMO_AS_OF:-}" ]; then
  uv run python scripts/make_demo_db.py --as-of "$DEMO_AS_OF"
elif [ ! -f data/demo.db ]; then
  uv run python scripts/make_demo_db.py
fi
echo "Sample data at http://localhost:$PORT  (Ctrl+C to stop)"
COLDBOOK_DEMO=1 COLDBOOK_DEMO_OPEN=1 exec uv run uvicorn app.main:app --host 127.0.0.1 --port "$PORT" --no-proxy-headers

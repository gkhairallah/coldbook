#!/usr/bin/env python3
"""Build the demo database (made-up sample data) used by demo mode and for screenshots.

    uv run python scripts/make_demo_db.py                      # data/demo.db, dated today
    uv run python scripts/make_demo_db.py --as-of 2026-12-01   # same data every time (for screenshots)
    uv run python scripts/make_demo_db.py --seed 11 --out /tmp/other-demo.db
    uv run python scripts/make_demo_db.py --ship               # app/sample/demo.db, the sample that ships with the app

Rebuild the shipped sample (and commit it) whenever the database layout changes (app/db.py SCHEMA_VERSION);
tests/test_demo.py fails until you do. Demo mode copies it to data/demo.db when it is turned on.

Never touches your own database (data/crypto.db), your keys or the network.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    from app import demo_data

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "demo.db", help="where to write (default data/demo.db)")
    ap.add_argument("--seed", type=int, default=demo_data.DEFAULT_SEED, help="change it for a different sample")
    ap.add_argument("--as-of", type=date.fromisoformat, default=None, help="the demo's 'today' (default: today)")
    ap.add_argument("--ship", action="store_true", help="write app/sample/demo.db, the sample that ships with the app")
    args = ap.parse_args()
    if args.ship:
        args.out = ROOT / "app" / "sample" / "demo.db"
    if args.out.resolve().name == "crypto.db":
        ap.error("refusing to overwrite crypto.db (that's your real data)")
    info = demo_data.build(args.out, seed=args.seed, as_of=args.as_of)
    print(f"Demo database written to {info['path']} ({info['transactions']} transactions, dated {info['as_of']}, seed {info['seed']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

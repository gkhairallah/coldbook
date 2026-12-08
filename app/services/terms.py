"""First-run disclaimer: the app opens only after you accept it (see app/legal.py).

Acceptance lives in data/terms.json (version and time), apart from crypto.db so Reset Database
doesn't ask again. A new TERMS_VERSION asks everyone again.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from app.legal import TERMS_VERSION

_cache: dict | None = None


def terms_path() -> Path:
    from app.services.auth import data_dir

    return data_dir() / "terms.json"


def _load() -> dict:
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(terms_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _cache = {}
    return _cache


def accepted() -> bool:
    return _load().get("version") == TERMS_VERSION


def status() -> dict:
    d = _load()
    return {"version": TERMS_VERSION, "accepted": accepted(), "accepted_version": d.get("version"),
            "accepted_at": d.get("accepted_at")}


def accept() -> dict:
    global _cache
    d = {"version": TERMS_VERSION, "accepted_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    p = terms_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)
    _cache = d
    return status()

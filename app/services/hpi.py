"""FHFA House Price Index (all-transactions, quarterly, by metro area): a free, official index used to
carry a property's last purchase price forward to today ("last sale + market change").

Source: https://www.fhfa.gov/data/hpi/datasets  (hpi_at_metro.csv, updated quarterly)
Rows: "Metro name",cbsa,year,quarter,index,(stderr)    — index "-" when not available.
The file is cached in data/ and downloaded again when older than CACHE_DAYS.
"""
from __future__ import annotations

import csv
import io
import logging
import time
from datetime import date
from functools import lru_cache
from pathlib import Path

import httpx

from app.config import ROOT

log = logging.getLogger(__name__)

URL = "https://www.fhfa.gov/hpi/download/quarterly_datasets/hpi_at_metro.csv"
CACHE = ROOT / "data" / "hpi_at_metro.csv"
CACHE_DAYS = 7


class HpiError(Exception):
    pass


def ensure_file(path: Path | None = None, transport: httpx.BaseTransport | None = None, force: bool = False) -> Path:
    path = Path(path or CACHE)
    fresh = path.exists() and time.time() - path.stat().st_mtime < CACHE_DAYS * 86400
    if fresh and not force:
        return path
    try:
        with httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0), transport=transport, follow_redirects=True,
                          headers={"User-Agent": "local-portfolio-dashboard/0.3"}) as c:
            r = c.get(URL)
        r.raise_for_status()
        if b"," not in r.content[:200]:
            raise HpiError("FHFA returned an unexpected file")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(r.content)
        tmp.replace(path)
        _load.cache_clear()
    except (httpx.HTTPError, HpiError) as exc:
        if path.exists():
            log.warning("FHFA index refresh failed (%s); using the cached copy", exc)
            return path
        raise HpiError(f"Couldn't download the FHFA house price index: {exc}") from exc
    return path


@lru_cache(maxsize=2)
def _load(path_str: str, mtime: float) -> tuple[dict[str, str], dict[str, dict[tuple[int, int], float]]]:
    names: dict[str, str] = {}
    series: dict[str, dict[tuple[int, int], float]] = {}
    text = Path(path_str).read_text(encoding="utf-8", errors="replace")
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 5:
            continue
        name, cbsa, yr, q, idx = row[0].strip(), row[1].strip(), row[2], row[3], row[4].strip()
        try:
            key, val = (int(yr), int(q)), float(idx)
        except ValueError:
            continue
        names[cbsa] = name
        series.setdefault(cbsa, {})[key] = val
    return names, series


def load(path: Path | None = None):
    path = Path(path or CACHE)
    return _load(str(path), path.stat().st_mtime)


def metros(path: Path | None = None) -> list[dict]:
    names, _ = load(path)
    return sorted(({"id": k, "name": v} for k, v in names.items()), key=lambda m: m["name"])


def quarter_of(d: date) -> tuple[int, int]:
    return d.year, (d.month - 1) // 3 + 1


def estimate(price: float, bought: date, cbsa: str, path: Path | None = None) -> dict:
    """price × index(latest quarter) / index(quarter of purchase)."""
    names, series = load(path)
    s = series.get(cbsa)
    if not s:
        raise HpiError("No FHFA index for that metro area")
    start = quarter_of(bought)
    base = s.get(start)
    if base is None:  # purchase quarter not published yet / missing: use the nearest earlier one
        earlier = [k for k in s if k <= start]
        if not earlier:
            raise HpiError("The FHFA index doesn't go back to that purchase date")
        start = max(earlier)
        base = s[start]
    latest = max(s)
    factor = s[latest] / base
    return {"value": round(price * factor, 2), "factor": factor, "from": f"{start[0]} Q{start[1]}",
            "to": f"{latest[0]} Q{latest[1]}", "metro": names.get(cbsa, cbsa)}


def guess_metro(address: str | None, path: Path | None = None) -> str | None:
    """Best effort: a metro whose name contains the address's city. The user can always change it."""
    if not address:
        return None
    parts = [p.strip().lower() for p in address.split(",")]
    if len(parts) < 2:
        return None
    city = parts[-2] if len(parts) >= 3 else parts[-1]
    city = city.split()[0] if city else ""
    for m in metros(path):
        if city and city in m["name"].lower():
            return m["id"]
    return None

"""US dollars into the home currency (app/services/region.py).

Coin and metal prices come in US dollars. In the US nothing here does anything: the rate is 1 and no request is
made. In Canada:

  now    Coinbase's public exchange rates, the same call that brings the coin prices. When it has no Canadian
         dollar rate, the latest Bank of Canada rate if it's at most MAX_GAP days old.
  past   the Bank of Canada's daily rate (FXUSDCAD, free, no key, from January 2017), fetched once and cached in
         `pricecache` as asset CAD: the US dollar price of one Canadian dollar, at midnight UTC of that day.
         Weekends and holidays use the last business day's rate.

A day without a rate gives None, and callers leave the figure out. Nothing is ever shown in the wrong currency.
"""
from __future__ import annotations

import logging
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone

import httpx
from sqlmodel import Session, select

from app.models import PriceCache
from app.services import region

log = logging.getLogger(__name__)

BOC_URL = "https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json"
FIRST = date(2017, 1, 3)  # the series' first day; older days have no rate
MAX_GAP = 10  # days: the longest run without a published rate is a few days around New Year
ASSET = "CAD"


class Rates:
    """The daily rates, read once from the database. `on(day)` is Canadian dollars per US dollar."""

    def __init__(self, session: Session) -> None:
        rows = session.exec(select(PriceCache.hour_utc, PriceCache.usd).where(PriceCache.asset == ASSET)
                            .order_by(PriceCache.hour_utc)).all()
        self.days = [h.date() for h, _ in rows]
        self.rates = [1 / usd for _, usd in rows]

    def on(self, day: date) -> float | None:
        i = bisect_right(self.days, day)
        if i and (day - self.days[i - 1]).days <= MAX_GAP:
            return self.rates[i - 1]
        if i < len(self.days) and (self.days[i] - day).days <= MAX_GAP:
            return self.rates[i]
        return None

    def between(self, src: str, dst: str, day: date) -> float | None:
        """What one unit of `src` was worth in `dst` that day."""
        if src == dst:
            return 1.0
        cad = self.on(day)
        if cad is None:
            return None
        return cad if (src, dst) == ("USD", "CAD") else 1 / cad if (src, dst) == ("CAD", "USD") else None

    def home(self, day: date) -> float | None:
        """Home currency per US dollar that day."""
        return self.between("USD", region.currency(), day)


def now(prices=None, session: Session | None = None) -> float | None:
    """Home currency per US dollar right now. None when there is no recent rate."""
    if region.currency() == "USD":
        return 1.0
    usd = prices.usd_of(region.currency()) if prices is not None else None
    if usd:
        return 1 / usd
    if session is None:
        from app.db import get_engine

        with Session(get_engine()) as s:
            return Rates(s).on(date.today())
    return Rates(session).on(date.today())


class HomePrices:
    """A PriceService seen in the home currency: `current` and `of` are what every total uses."""

    def __init__(self, prices, session: Session | None = None) -> None:
        self.prices = prices
        self.rate = now(prices, session)

    def current(self) -> dict[str, float]:
        spot = self.prices.current()
        if self.rate is None:
            return {}  # shown as "no price", never as a US figure
        return spot if self.rate == 1.0 else {a: usd * self.rate for a, usd in spot.items()}

    def of(self, code: str) -> float | None:
        if code.upper() == region.currency():
            return 1.0
        usd = self.prices.usd_of(code)
        return usd * self.rate if usd is not None and self.rate is not None else None


def _fetch(start: date, end: date, transport: httpx.BaseTransport | None = None) -> dict[date, float]:
    """Canadian dollars per US dollar for each business day of the period."""
    with httpx.Client(timeout=15.0, transport=transport, headers={"User-Agent": "local-portfolio-dashboard/0.3"},
                      follow_redirects=True) as c:
        r = c.get(BOC_URL, params={"start_date": start.isoformat(), "end_date": end.isoformat()})
    r.raise_for_status()
    out = {}
    for o in r.json().get("observations") or []:
        try:
            v = float(o["FXUSDCAD"]["v"])
            if v > 0:
                out[date.fromisoformat(o["d"])] = v
        except (KeyError, TypeError, ValueError):
            continue
    return out


def refresh(session: Session, since: date | None = None, transport: httpx.BaseTransport | None = None) -> int:
    """Fetch the daily rates not cached yet, from `since` (default: the first published day) to today. Only in a
    region whose currency isn't the US dollar. Returns how many days were added; a failure is logged and tried
    again next time."""
    if region.currency() == "USD":
        return 0
    have = set(session.exec(select(PriceCache.hour_utc).where(PriceCache.asset == ASSET)).all())
    days = sorted(h.date() for h in have)
    first, today = max(since or FIRST, FIRST), date.today()
    if not days:
        spans = [(first, today)]
    else:
        spans = [(days[-1] + timedelta(days=1), today)]
        if first < days[0] - timedelta(days=MAX_GAP):
            spans.append((first, days[0] - timedelta(days=1)))
    n = 0
    for start, end in spans:
        if start > end:
            continue
        try:
            got = _fetch(start, end, transport)
        except Exception as exc:  # noqa: BLE001  no rate for now: figures that need it are left out
            log.warning("Bank of Canada exchange rates unavailable: %s", exc or type(exc).__name__)
            continue
        for d, cad in got.items():
            if d not in days:
                session.add(PriceCache(asset=ASSET, hour_utc=datetime(d.year, d.month, d.day, tzinfo=timezone.utc),
                                       usd=1 / cad))
                n += 1
    session.commit()
    return n

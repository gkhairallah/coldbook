"""USD prices for every coin (public endpoints, no keys).

Current:    Coinbase public exchange rates (one call covers every coin); for BTC mempool.space too.
Historical: BTC from mempool.space /v1/historical-price when it has that hour (it keeps only weekly
            prices for older dates; those are not used); every coin (and BTC as a fallback) from
            Coinbase Exchange candles. One candle request returns up to 300 hours, and all of them
            are cached, so a wallet's history needs few requests.
Daily:      closes for the net worth history (app/services/history.py) from Coinbase Exchange daily candles,
            300 days per request, cached at the hour the day ends (00:00 UTC of the next day).
Values are cached per coin per UTC hour in SQLite so re-syncs don't refetch.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone

import httpx
from sqlmodel import Session, select

from app.assets import ASSETS
from app.models import PriceCache
from app.services.esplora import EsploraClient

log = logging.getLogger(__name__)

PRICE_BASE = "https://mempool.space/api"
CANDLES = "https://api.exchange.coinbase.com/products/{product}/candles"
UA = {"User-Agent": "local-portfolio-dashboard/0.3"}
_current: dict[str, tuple[float, float]] = {}  # asset -> (fetched_at, usd)
_other: dict[str, float] = {}  # USD price of any other currency Coinbase knows (for Coinbase wallets)
_refreshing = False
_refresh_lock = threading.Lock()


def _hour(ts: datetime) -> datetime:
    ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def _coinbase_rates() -> dict[str, float]:
    """USD price of every currency Coinbase lists, in one public call."""
    r = httpx.get("https://api.coinbase.com/v2/exchange-rates", params={"currency": "USD"}, timeout=6.0, headers=UA)
    r.raise_for_status()
    rates = r.json()["data"]["rates"]
    out = {}
    for code in rates:
        try:
            rate = float(rates[code])
            if rate > 0:
                out[code] = 1 / rate
        except (KeyError, ValueError):
            continue
    return out


class PriceService:
    def __init__(self, client: EsploraClient | None = None, http: httpx.Client | None = None) -> None:
        self.client = client or EsploraClient(PRICE_BASE, min_interval=0.25)
        self.http = http or httpx.Client(timeout=8.0, headers=UA)

    # -- current -------------------------------------------------------------

    def current(self, max_age: float = 60.0) -> dict[str, float]:
        """Never blocks a page load: returns the last known prices at once and refreshes stale
        ones in the background."""
        global _refreshing
        now = time.time()
        if not _current:
            # First call after a start: wait for prices (a few seconds at most) rather than show
            # totals that count every coin as $0.
            with _refresh_lock:
                first = not _refreshing and not _current
                if first:
                    _refreshing = True
            if first:
                self._refresh()
        stale = not _current or any(now - t >= max_age for t, _ in _current.values())
        if stale:
            with _refresh_lock:
                if not _refreshing:
                    _refreshing = True
                    threading.Thread(target=self._refresh, name="price-refresh", daemon=True).start()
        return {a: usd for a, (_, usd) in _current.items()}

    def usd_of(self, code: str) -> float | None:
        """USD price of any currency (tracked coins, stablecoins, USD itself)."""
        code = code.upper()
        if code == "USD":
            return 1.0
        if code in ASSETS:
            return self.current().get(code)
        self.current()
        return _other.get(code)

    def current_usd(self, asset: str = "BTC", max_age: float = 60.0) -> float | None:
        return self.current(max_age).get(asset)

    def _refresh(self) -> None:
        global _refreshing
        try:
            try:
                for code, usd in _coinbase_rates().items():
                    if code in ASSETS:
                        _current[code] = (time.time(), usd)
                    else:
                        _other[code] = usd
            except Exception as exc:
                log.warning("Spot prices from Coinbase unavailable: %s", exc or type(exc).__name__)
            try:
                usd = float(self.client.get("/v1/prices", attempts=1)["USD"])
                if usd > 0:
                    _current["BTC"] = (time.time(), usd)
            except Exception as exc:
                log.warning("BTC spot price from mempool.space unavailable: %s", exc or type(exc).__name__)
        finally:
            _refreshing = False

    # -- historical ----------------------------------------------------------

    def historical_usd(self, session: Session, asset: str, ts: datetime) -> float | None:
        hour = _hour(ts)
        cached = session.get(PriceCache, (asset, hour))
        if cached:
            return cached.usd
        usd = self._mempool_hour(hour) if asset == "BTC" else None
        if not usd:
            usd = self._candles(session, asset, hour)
        if usd and usd > 0:
            if not session.get(PriceCache, (asset, hour)):
                session.add(PriceCache(asset=asset, hour_utc=hour, usd=usd))
                session.flush()
            return usd
        return None

    def _mempool_hour(self, hour: datetime) -> float | None:
        try:
            data = self.client.get(f"/v1/historical-price?currency=USD&timestamp={int(hour.timestamp())}", attempts=3)
            prices = data.get("prices") or []
            if not prices:
                return None
            # For older dates mempool.space only keeps one price a week and answers with the nearest one,
            # which can be days off (Dec 21, 2020 came back as Dec 17's price). Only use an hourly answer.
            if abs(int(prices[0].get("time", 0)) - int(hour.timestamp())) > 3600:
                return None
            return float(prices[0]["USD"])
        except Exception as exc:
            log.warning("BTC historical price unavailable for %s: %s", hour, exc)
            return None

    def _get_candles(self, product: str, gran: int, start: datetime, end: datetime):
        params = {"granularity": gran, "start": start.isoformat(), "end": end.isoformat()}
        for attempt in range(3):
            r = self.http.get(CANDLES.format(product=product), params=params)
            if r.status_code == 429:
                time.sleep(1.0 + attempt)
                continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()

    def _candles(self, session: Session, asset: str, hour: datetime) -> float | None:
        """Fetch ~12 days of hourly candles around `hour`, cache them all, return the one asked for.
        Falls back to daily candles (gaps in hourly data)."""
        product = ASSETS[asset].coinbase_product
        now = datetime.now(timezone.utc)
        for gran in (3600, 86400):
            start = hour - timedelta(seconds=gran * 150)
            end = min(hour + timedelta(seconds=gran * 149), now)
            try:
                rows = self._get_candles(product, gran, start, end)
            except Exception as exc:
                log.warning("%s historical price unavailable for %s: %s", asset, hour, exc or type(exc).__name__)
                return None
            found, best_gap = None, None
            for row in rows if isinstance(rows, list) else []:
                t = datetime.fromtimestamp(int(row[0]), tz=timezone.utc)
                close = float(row[4])
                if gran == 3600 and close > 0 and t != hour and not session.get(PriceCache, (asset, t)):
                    session.add(PriceCache(asset=asset, hour_utc=t, usd=close))
                gap = abs((t - hour).total_seconds())
                if close > 0 and gap < gran and (best_gap is None or gap < best_gap):
                    found, best_gap = close, gap
            session.flush()  # make the cached hours visible to the next lookup
            if found:
                return found
        return None

    # -- daily closes --------------------------------------------------------

    def daily_closes(self, session: Session, asset: str, days: list[date]) -> dict[date, float]:
        """USD close of each UTC day asked for (the price at 00:00 UTC of the next day). Days already cached
        cost nothing; the rest are fetched as daily candles, each 300-day stretch once (and committed). A day
        with no candle falls back to the last hourly price cached within it, and is left out when there is none."""
        if asset not in ASSETS or not days:
            return {}
        want = sorted(set(days))
        lo, hi = _close_hour(want[0]) - timedelta(days=1), _close_hour(want[-1])
        cached = {_hour(r.hour_utc): r.usd for r in session.exec(
            select(PriceCache).where(PriceCache.asset == asset, PriceCache.hour_utc >= lo,
                                     PriceCache.hour_utc <= hi)).all()}
        out = {d: cached[_close_hour(d)] for d in want if _close_hour(d) in cached}
        missing = [d for d in want if d not in out and _close_hour(d) <= datetime.now(timezone.utc)]
        product = ASSETS[asset].coinbase_product
        while missing:
            start = missing[0]
            end = start + timedelta(days=299)
            try:
                rows = self._get_candles(product, 86400, _close_hour(start) - timedelta(days=1), _close_hour(end))
            except Exception as exc:
                log.warning("%s daily prices unavailable from %s: %s", asset, start, exc or type(exc).__name__)
                break
            for row in rows if isinstance(rows, list) else []:
                t = datetime.fromtimestamp(int(row[0]), tz=timezone.utc) + timedelta(days=1)  # when the candle closed
                close = float(row[4])
                if close > 0 and lo <= t <= hi and t not in cached:  # outside lo..hi may already be stored
                    cached[t] = close
                    session.add(PriceCache(asset=asset, hour_utc=t, usd=close))
            session.commit()  # never hold the database locked across requests
            out.update({d: cached[_close_hour(d)] for d in missing if _close_hour(d) in cached})
            missing = [d for d in missing if d > end]
        for d in want:  # gaps in the daily candles: the latest hourly price already cached for that day
            if d not in out:
                hours = [h for h in cached if _close_hour(d) - timedelta(days=1) < h < _close_hour(d)]
                if hours:
                    out[d] = cached[max(hours)]
        return out


def _close_hour(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc) + timedelta(days=1)

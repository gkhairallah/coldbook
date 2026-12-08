"""Minimal Esplora (mempool.space / Blockstream) client with polite rate limiting and backoff.

Only public data is requested: address stats and transactions. No keys are involved.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)

PAGE_SIZE = 25  # Esplora returns 25 confirmed txs per page


class RetryableError(Exception):
    pass



class EsploraClient:
    def __init__(
        self,
        base_url: str,
        fallback_url: str | None = None,
        min_interval: float = 0.6,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.bases = [base_url.rstrip("/")] + ([fallback_url.rstrip("/")] if fallback_url else [])
        self.min_interval = min_interval
        self._last = 0.0
        self._active = 0  # index into self.bases of the indexer currently in use
        self._lock = threading.Lock()
        self.client = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=5.0),
            headers={"User-Agent": "local-btc-dashboard/0.1"},
            transport=transport,
        )

    def close(self) -> None:
        self.client.close()

    def _throttle(self) -> None:
        with self._lock:
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    def _get_once(self, base: str, path: str) -> Any:
        self._throttle()
        r = self.client.get(f"{base}{path}")
        if r.status_code == 429:
            # Adaptive pacing: indexers rate-limit bursts, so slow down for the rest of the sync.
            self.min_interval = min(max(self.min_interval, 0.5) * 1.6, 4.0)
        if r.status_code == 429 or r.status_code >= 500:
            raise RetryableError(f"HTTP {r.status_code} from {base.split('/')[2]}")
        r.raise_for_status()
        return r.json()

    def get(self, path: str, attempts: int = 6) -> Any:
        """GET with failover: when the current indexer rate-limits or times out, the next attempt
        goes straight to the other one, and we stay on whichever is answering."""
        last_exc: Exception | None = None
        for attempt in range(attempts):
            base = self.bases[self._active % len(self.bases)]
            try:
                return self._get_once(base, path)
            except (RetryableError, httpx.TransportError) as exc:
                last_exc = exc
                host = base.split("/")[2]
                if len(self.bases) > 1:
                    self._active += 1
                    log.warning("%s failed (%s); switching to %s", host, exc or type(exc).__name__,
                                self.bases[self._active % len(self.bases)].split("/")[2])
                else:
                    log.warning("%s failed (%s); retry %d", host, exc or type(exc).__name__, attempt + 1)
                # Short pause when we just switched hosts, exponential once both have failed.
                time.sleep(0.3 if attempt == 0 else min(0.5 * 2 ** attempt, 15) + random.random())
        assert last_exc is not None
        raise last_exc

    # -- endpoints ---------------------------------------------------------

    def address_stats(self, address: str) -> dict:
        """{chain_stats: {tx_count, funded_txo_sum, spent_txo_sum, ...}, mempool_stats: {...}}"""
        return self.get(f"/address/{address}")

    def address_txs(self, address: str) -> list[dict]:
        """All transactions touching an address: mempool first, then confirmed newest-first."""
        first = self.get(f"/address/{address}/txs")
        txs = list(first)
        confirmed = [t for t in first if t.get("status", {}).get("confirmed")]
        while len(confirmed) >= PAGE_SIZE:
            page = self.get(f"/address/{address}/txs/chain/{confirmed[-1]['txid']}")
            if not page:
                break
            txs.extend(page)
            confirmed = page
        return txs

    def tip_height(self) -> int:
        return int(self.get("/blocks/tip/height"))

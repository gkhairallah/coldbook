"""Litecoin lookups: litecoinspace.org (Esplora), with BlockCypher as the backup when it is down or behind.

There is no second public Esplora for Litecoin, so the backup speaks another API and its answers are translated into
Esplora's shape here; the rest of the app can't tell the two apart. Only public addresses are sent, as with Esplora.

BlockCypher is free without a key for 3 requests a second, 100 an hour and 1,000 a day. While it is in use the client
says so (`scarce`), and the scan in utxo.py looks up fewer of the addresses that were never used.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from app.services import online
from app.services.esplora import EsploraClient, RetryableError

log = logging.getLogger(__name__)

PRIMARY = "https://litecoinspace.org/api"
BACKUP = "https://api.blockcypher.com/v1/ltc/main"
# A block comes every 2.5 minutes on average, so hours without one mean the site stopped following the network. It can
# then still answer, with old balances and without your latest transactions.
STALE_AFTER = 3 * 3600


class LookupFailed(RuntimeError):
    """Neither source could answer. The message is shown to the person."""


class BlockCypherClient:
    """The few Esplora lookups a sync needs, answered by BlockCypher."""

    PAGE = 50  # transactions per page, the most it gives
    PARTS = 2000  # inputs and outputs per transaction; it leaves out all after the 20th unless asked

    def __init__(self, base: str = BACKUP, min_interval: float = 0.5, transport: httpx.BaseTransport | None = None) -> None:
        self.base, self.min_interval, self._last = base.rstrip("/"), min_interval, 0.0
        self.client = httpx.Client(timeout=httpx.Timeout(20.0, connect=5.0), transport=transport,
                                   headers={"User-Agent": "local-portfolio-dashboard/0.2"})

    def _get(self, path: str, params: dict | None = None, attempts: int = 3) -> Any:
        for attempt in range(1, attempts + 1):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                r = self.client.get(f"{self.base}{path}", params=params)
                if r.status_code == 429:
                    raise RetryableError("BlockCypher's free limit is used up for now")
                if r.status_code >= 500:
                    raise RetryableError(f"HTTP {r.status_code} from api.blockcypher.com")
                r.raise_for_status()
                return r.json()
            except (RetryableError, httpx.TransportError):
                if attempt == attempts:
                    raise
                time.sleep(1.5 * attempt)

    def address_stats(self, address: str) -> dict:
        d = self._get(f"/addrs/{address}/balance")
        pending = int(d.get("unconfirmed_balance") or 0)  # net of what is coming in and going out
        return {
            "chain_stats": {"tx_count": int(d["n_tx"]), "funded_txo_sum": int(d["total_received"]),
                            "spent_txo_sum": int(d["total_sent"])},
            "mempool_stats": {"tx_count": int(d.get("unconfirmed_n_tx") or 0), "funded_txo_sum": max(pending, 0),
                              "spent_txo_sum": max(-pending, 0)},
        }

    def address_txs(self, address: str) -> list[dict]:
        out: dict[str, dict] = {}
        before: int | None = None
        while True:
            params = {"limit": self.PAGE, "txlimit": self.PARTS, **({"before": before} if before else {})}
            d = self._get(f"/addrs/{address}/full", params)
            page = d.get("txs") or []
            new = [t for t in page if t["hash"] not in out]
            out.update({t["hash"]: to_esplora(t) for t in new})
            if not d.get("hasMore"):
                break
            heights = [t["block_height"] for t in page if t.get("block_height", -1) > 0]
            # `before` leaves out that height itself: ask for it again, since a page can end in the middle of a block.
            following = min(heights) + 1 if heights else None
            if not new or following is None:
                raise LookupFailed("BlockCypher gave an incomplete history for one of your addresses")
            before = following
        return list(out.values())

    def tx(self, txid: str) -> dict:
        return to_esplora(self._get(f"/txs/{txid}", {"limit": self.PARTS}))


def to_esplora(t: dict) -> dict:
    """A BlockCypher transaction in Esplora's shape (the parts that utxo.classify reads)."""
    vin, vout = t.get("inputs") or [], t.get("outputs") or []
    if len(vin) < int(t.get("vin_sz", 0)) or len(vout) < int(t.get("vout_sz", 0)):
        # A part that is missing could be yours, and the amount would be wrong without a sign of it.
        raise LookupFailed("BlockCypher left out part of a very large transaction")
    height = int(t.get("block_height") or -1)
    status: dict = {"confirmed": height > 0}
    if height > 0:
        when = datetime.fromisoformat(t["confirmed"].replace("Z", "+00:00"))
        status |= {"block_height": height, "block_time": int(when.timestamp())}

    def part(x: dict, value: str) -> dict:
        addresses = x.get("addresses") or []
        return {"scriptpubkey_address": addresses[0] if len(addresses) == 1 else None, "value": int(x.get(value) or 0)}

    return {"txid": t["hash"], "fee": int(t.get("fees") or 0), "status": status,
            "vin": [{"prevout": part(i, "output_value")} for i in vin], "vout": [part(o, "value") for o in vout]}


class LitecoinClient:
    """litecoinspace.org until it fails or turns out to be behind, then BlockCypher for the rest of the sync."""

    def __init__(self, primary: EsploraClient | None = None, backup: BlockCypherClient | None = None) -> None:
        self.primary = primary or EsploraClient(PRIMARY)
        self.backup = backup or BlockCypherClient()
        self.why: str | None = None  # what is wrong with the primary; set = the backup is in use
        self._checked = False

    @property
    def scarce(self) -> bool:
        return self.why is not None

    def _ask(self, path: str) -> Any:
        return self.primary.get(path, attempts=2)

    def _check_fresh(self) -> None:
        self._checked = True
        newest = datetime.fromtimestamp(max(int(b["timestamp"]) for b in self._ask("/blocks")), tz=timezone.utc)
        if (datetime.now(timezone.utc) - newest).total_seconds() > STALE_AFTER:
            raise LookupFailed(f"litecoinspace.org has no blocks since {newest:%B} {newest.day}")

    def _first(self, primary, backup) -> Any:
        if self.why is None:
            try:
                if not self._checked:
                    self._check_fresh()
                return primary()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    raise  # an answer: it doesn't know this transaction
                self.why = f"HTTP {exc.response.status_code} from litecoinspace.org"
            except (RetryableError, httpx.TransportError, LookupFailed) as exc:
                self.why = online.reason(exc)
            except (ValueError, KeyError, TypeError):
                self.why = "litecoinspace.org gave an answer that makes no sense"
            log.warning("Litecoin: %s; using BlockCypher for this sync", self.why)
        try:
            return backup()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise
            raise LookupFailed(f"{self.why}, and the backup failed too: "
                               f"HTTP {exc.response.status_code} from api.blockcypher.com") from exc
        except (RetryableError, httpx.TransportError, LookupFailed) as exc:
            raise LookupFailed(f"{self.why}, and the backup failed too: {online.reason(exc)}") from exc

    # -- what utxo.py asks for ---------------------------------------------

    def address_stats(self, address: str) -> dict:
        return self._first(lambda: self._ask(f"/address/{address}"), lambda: self.backup.address_stats(address))

    def address_txs(self, address: str) -> list[dict]:
        return self._first(lambda: self.primary.address_txs(address), lambda: self.backup.address_txs(address))

    def get(self, path: str) -> dict:
        txid = path.removeprefix("/tx/")
        return self._first(lambda: self._ask(path), lambda: self.backup.tx(txid))

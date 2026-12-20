"""Ethereum (ETH only, no tokens yet), read-only.

Balance: public JSON-RPC nodes (eth_getBalance, no key), with failover between providers.
History: the Blockscout Pro API (/addresses/{a}/transactions plus /internal-transactions for ETH sent
to you by contracts), newest first, paged with next_page_params. Blockscout ended keyless access in
December 2026 (its old eth.blockscout.com API now answers with a Cloudflare challenge), so history
needs a free key from dev.blockscout.com, saved in Settings. Without one, or while Blockscout is
down, the balance still updates; a balance that changed without its transactions is reported, and
the missed transactions are read on the next sync that reaches Blockscout (the cursors stay put).
Amounts are stored in gwei (1 ETH = 1e9 gwei); anything below 1 gwei is dropped.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Callable

import httpx

from app.services.chains.base import AddressResult, InvalidAddress, Movement
from app.services.chains.http import JsonHttp, RetryableError, RpcError

log = logging.getLogger(__name__)

PRO_BASE = "https://api.blockscout.com/1/api/v2"  # Blockscout Pro, chain id 1 = Ethereum mainnet
RPC_BASES = ["https://ethereum-rpc.publicnode.com", "https://eth.drpc.org", "https://cloudflare-eth.com"]
GWEI = 10 ** 9


NO_KEY = "No Blockscout key saved, so new Ethereum transactions can't be read. Add a free key in Settings → Sync and data"


def validate(address: str) -> str:
    a = address.strip()
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", a):
        raise InvalidAddress("That doesn't look like an Ethereum address (0x followed by 40 hex characters)")
    return a.lower()


def _wei_to_gwei(v) -> int:
    try:
        return int(v or 0) // GWEI
    except (TypeError, ValueError):
        return 0


def _ts(s: str | None) -> datetime:
    if not s:
        return datetime.now(timezone.utc)
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _addr(x) -> str | None:
    if isinstance(x, dict):
        x = x.get("hash")
    return x.lower() if isinstance(x, str) else None


class EthClient:
    def __init__(self, http: JsonHttp | None = None, api_key: str | None = None,
                 rpc: list[JsonHttp] | None = None, transport: httpx.BaseTransport | None = None) -> None:
        if http is None and api_key:
            http = JsonHttp([PRO_BASE], min_interval=0.3, transport=transport,
                            headers={"Authorization": f"Bearer {api_key}"})
        self.http = http  # None: no history source (no key saved)
        self.rpc = rpc if rpc is not None else [JsonHttp([b], min_interval=0.2) for b in RPC_BASES]

    def rpc_balance(self, address: str) -> int:
        """Balance in gwei from the first public node that answers."""
        last: Exception | None = None
        for node in self.rpc:
            try:
                return _wei_to_gwei(int(node.rpc("eth_getBalance", [address, "latest"], attempts=2), 16))
            except (RetryableError, RpcError, httpx.HTTPError, TypeError, ValueError) as exc:
                last = exc
                log.warning("ETH balance from %s failed (%s)", node.bases[0].split("/")[2], exc or type(exc).__name__)
        raise RuntimeError(f"No Ethereum node answered ({last})")

    def _balance_only(self, a: str, known: set[str], why: str) -> AddressResult:
        return AddressResult(self.rpc_balance(a), [], sorted(known), history=False, history_error=why)

    def _pages(self, path: str, known: set[str], key: str, progress, label: str, cursors: list[str]):
        params: dict | None = None
        page = 0
        first = True
        while True:
            data = self.http.get(path, params=params)
            page += 1
            if progress:
                progress(f"ETH {label} page {page}")
            for item in data.get("items", []):
                if first:
                    cursors.append(item.get(key))
                    first = False
                if item.get(key) in known:
                    return
                yield item
            params = data.get("next_page_params")
            if not params:
                return

    def fetch(self, address: str, known: set[str], progress: Callable[[str], None] | None = None) -> AddressResult:
        a = address.lower()
        if self.http is None:
            return self._balance_only(a, known, NO_KEY)
        try:
            return self._fetch_history(a, known, progress)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            why = (f"Blockscout refused the API key (HTTP {code}). Check it in Settings → Sync and data"
                   if code in (401, 402, 403) else f"Blockscout answered HTTP {code}")
        except (RetryableError, httpx.TransportError) as exc:
            why = f"Blockscout is not answering ({exc or type(exc).__name__})"
        log.warning("ETH history unavailable: %s; reading the balance only", why)
        return self._balance_only(a, known, why)

    def _fetch_history(self, a: str, known: set[str], progress) -> AddressResult:
        info = self.http.get(f"/addresses/{a}")
        balance = _wei_to_gwei(info.get("coin_balance"))
        by_hash: dict[str, Movement] = {}
        cursors: list[str] = []

        for t in self._pages(f"/addresses/{a}/transactions", known, "hash", progress, "transactions", cursors):
            ok = t.get("status") in (None, "ok", "success")
            value = _wei_to_gwei(t.get("value")) if ok else 0
            frm, to = _addr(t.get("from")), _addr(t.get("to"))
            delta = (value if to == a else 0) - (value if frm == a else 0)
            fee = _wei_to_gwei((t.get("fee") or {}).get("value")) if frm == a else 0
            by_hash[t["hash"]] = Movement(t["hash"], _ts(t.get("timestamp")), delta, fee,
                                          t.get("result") != "pending", t.get("block_number") or t.get("block"),
                                          not ok, None if ok else "Failed transaction (fee still paid)")

        for t in self._pages(f"/addresses/{a}/internal-transactions", known, "transaction_hash", progress, "internal", cursors):
            if t.get("success") is False:
                continue
            value = _wei_to_gwei(t.get("value"))
            frm, to = _addr(t.get("from")), _addr(t.get("to"))
            d = (value if to == a else 0) - (value if frm == a else 0)
            if not d:
                continue
            h = t.get("transaction_hash")
            m = by_hash.get(h)
            if m:
                m.delta += d
            else:
                by_hash[h] = Movement(h, _ts(t.get("timestamp")), d, 0, True, t.get("block_number") or t.get("block"),
                                      note="Contract transfer")
        return AddressResult(balance, list(by_hash.values()), cursors)

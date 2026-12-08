"""Ethereum (ETH only, no tokens yet), read-only via the public Blockscout API (no API key).

Balance: /addresses/{a} -> coin_balance. History: /addresses/{a}/transactions plus
/internal-transactions (ETH sent to you by contracts), newest first, paged with next_page_params.
Amounts are stored in gwei (1 ETH = 1e9 gwei); anything below 1 gwei is dropped.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Callable

from app.services.chains.base import AddressResult, InvalidAddress, Movement
from app.services.chains.http import JsonHttp

BASES = ["https://eth.blockscout.com/api/v2"]
GWEI = 10 ** 9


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
    def __init__(self, http: JsonHttp | None = None) -> None:
        self.http = http or JsonHttp(BASES, min_interval=0.3)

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

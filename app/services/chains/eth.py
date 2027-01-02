"""Ethereum, read-only: ETH, and the dollar stablecoins in app/assets.py (USDT, USDC). No other token is read.

Balance: public JSON-RPC nodes (eth_getBalance, no key), with failover between providers.
History: the Blockscout Pro API (/addresses/{a}/transactions plus /internal-transactions for ETH sent
to you by contracts), newest first, paged with next_page_params. Blockscout ended keyless access in
December 2026 (its old eth.blockscout.com API now answers with a Cloudflare challenge), so history
needs a free key from dev.blockscout.com, saved in Settings. Without one, or while Blockscout is
down, the balance still updates; a balance that changed without its transactions is reported, and
the missed transactions are read on the next sync that reaches Blockscout (the cursors stay put).
Amounts are stored in gwei (1 ETH = 1e9 gwei); anything below 1 gwei is dropped.

Stablecoins: the balance is the contract's own balanceOf (public nodes, no key); the transfers come from Blockscout
(/addresses/{a}/token-transfers). Only the token's one real contract counts, because anyone can make a token called
"USDT" and send it to you. Transfers of nothing are skipped: scammers log those from look-alike addresses.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Callable

import httpx

from app.services.chains.base import AddressResult, InvalidAddress, Movement
from app.services.chains.http import JsonHttp, RetryableError, RpcError
from app.services.online import reason

log = logging.getLogger(__name__)

PRO_BASE = "https://api.blockscout.com/1/api/v2"  # Blockscout Pro, chain id 1 = Ethereum mainnet
RPC_BASES = ["https://ethereum-rpc.publicnode.com", "https://eth.drpc.org", "https://cloudflare-eth.com"]
GWEI = 10 ** 9


NO_KEY = "No Blockscout key saved, so new Ethereum transactions can't be read. Add a free key in Settings → Sync and data"


DUST = 10_000  # one cent of USDT or USDC
DUST_NOTE = "Tiny amounts like this are often sent by scammers from a look-alike address. Never copy an address from it."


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


def _why(exc: Exception) -> str:
    """What to tell the person when Blockscout's history couldn't be read."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return (f"Blockscout refused the API key (HTTP {code}). Check it in Settings → Sync and data"
                if code in (401, 402, 403) else f"Blockscout answered HTTP {code}")
    return f"Blockscout is not answering ({reason(exc)})"


class EthClient:
    def __init__(self, http: JsonHttp | None = None, api_key: str | None = None,
                 rpc: list[JsonHttp] | None = None, transport: httpx.BaseTransport | None = None) -> None:
        if http is None and api_key:
            http = JsonHttp([PRO_BASE], min_interval=0.3, transport=transport,
                            headers={"Authorization": f"Bearer {api_key}"})
        self.http = http  # None: no history source (no key saved)
        self.history_down: str | None = None  # why Blockscout failed in this sync, so tokens don't wait for it again
        self.rpc = rpc if rpc is not None else [JsonHttp([b], min_interval=0.2) for b in RPC_BASES]

    def _node_int(self, method: str, params: list) -> int:
        """A number from the first public node that answers."""
        last: Exception | None = None
        for node in self.rpc:
            try:
                return int(node.rpc(method, params, attempts=2), 16)
            except (RetryableError, RpcError, httpx.HTTPError, TypeError, ValueError) as exc:
                last = exc
                log.warning("ETH balance from %s failed (%s)", node.bases[0].split("/")[2], exc or type(exc).__name__)
        raise RuntimeError(f"No Ethereum node answered ({reason(last) if last else 'none to ask'})")

    def rpc_balance(self, address: str) -> int:
        """Balance in gwei."""
        return _wei_to_gwei(self._node_int("eth_getBalance", [address, "latest"]))

    def token_balance(self, address: str, contract: str) -> int:
        """Token balance in the token's base units: balanceOf(address) on its contract."""
        data = "0x70a08231" + address.lower()[2:].rjust(64, "0")
        return self._node_int("eth_call", [{"to": contract, "data": data}, "latest"])

    def _balance_only(self, a: str, known: set[str], why: str) -> AddressResult:
        return AddressResult(self.rpc_balance(a), [], sorted(known), history=False, history_error=why)

    def _pages(self, path: str, known: set[str], key: str, progress, label: str, cursors: list[str],
               query: dict | None = None):
        params = query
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
            following = data.get("next_page_params")
            if not following:
                return
            params = {**(query or {}), **following}

    def fetch(self, address: str, known: set[str], progress: Callable[[str], None] | None = None) -> AddressResult:
        a = address.lower()
        if self.http is None:
            return self._balance_only(a, known, NO_KEY)
        try:
            return self._fetch_history(a, known, progress)
        except (httpx.HTTPStatusError, RetryableError, httpx.TransportError) as exc:
            why = self.history_down = _why(exc)
        log.warning("ETH history unavailable: %s; reading the balance only", why)
        return self._balance_only(a, known, why)

    def fetch_token(self, address: str, contract: str, known: set[str],
                    progress: Callable[[str], None] | None = None) -> AddressResult:
        """One ERC-20 token of one address, in the token's base units. The gas of a transfer you sent is paid in ETH
        and is already on the ETH side (a "network fee" row), so no fee is set here."""
        a, contract = address.lower(), contract.lower()
        balance = self.token_balance(a, contract)
        why = NO_KEY if self.http is None else self.history_down
        if why is None:
            try:
                moves, cursors = self._token_moves(a, contract, known, progress)
                return AddressResult(balance, moves, cursors)
            except (httpx.HTTPStatusError, RetryableError, httpx.TransportError) as exc:
                why = self.history_down = _why(exc)
                log.warning("Token history unavailable: %s; reading the balance only", why)
        return AddressResult(balance, [], sorted(known), history=False, history_error=why)

    def _token_moves(self, a: str, contract: str, known: set[str], progress) -> tuple[list[Movement], list[str]]:
        by_hash: dict[str, Movement] = {}
        cursors: list[str] = []
        for t in self._pages(f"/addresses/{a}/token-transfers", known, "transaction_hash", progress, "tokens", cursors,
                             {"type": "ERC-20", "token": contract}):
            token = t.get("token") or {}
            if (token.get("address_hash") or token.get("address") or "").lower() != contract:
                continue
            value = int((t.get("total") or {}).get("value") or 0)
            frm, to = _addr(t.get("from")), _addr(t.get("to"))
            d = (value if to == a else 0) - (value if frm == a else 0)
            if not d:
                continue
            h = t["transaction_hash"]
            if h in by_hash:
                by_hash[h].delta += d
            else:
                by_hash[h] = Movement(h, _ts(t.get("timestamp")), d, 0, True, t.get("block_number"))
        for m in by_hash.values():
            if 0 < m.delta < DUST:
                m.note = DUST_NOTE
        return [m for m in by_hash.values() if m.delta], cursors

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

"""Solana (SOL only, no SPL tokens yet), read-only via the public RPC (no API key).

Balance: getBalance. History: getSignaturesForAddress (newest first) then getTransaction for each
new signature; our change is postBalance - preBalance for our account index, and the fee is ours
when we are the fee payer (first account key). Amounts in lamports (1 SOL = 1e9 lamports).
The public endpoint is rate-limited, so first syncs of busy wallets are slow; later syncs only
fetch new signatures.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

from embit import base58

from app.services.chains.base import AddressResult, InvalidAddress, Movement
from app.services.chains.http import JsonHttp

RPC = ["https://api.mainnet-beta.solana.com"]


def validate(address: str) -> str:
    a = address.strip()
    try:
        raw = base58.decode(a)
    except Exception as exc:
        raise InvalidAddress("That doesn't look like a Solana address") from exc
    if len(raw) != 32:
        raise InvalidAddress("That doesn't look like a Solana address (wrong length)")
    return a


class SolClient:
    def __init__(self, http: JsonHttp | None = None) -> None:
        self.http = http or JsonHttp(RPC, min_interval=0.25)

    def fetch(self, address: str, known: set[str], progress: Callable[[str], None] | None = None) -> AddressResult:
        balance = int(self.http.rpc("getBalance", [address, {"commitment": "finalized"}])["value"])
        sigs: list[dict] = []
        cursors: list[str] = []
        before = None
        while True:
            opts = {"limit": 1000, "commitment": "finalized"}
            if before:
                opts["before"] = before
            page = self.http.rpc("getSignaturesForAddress", [address, opts]) or []
            stop = False
            if page and not cursors:
                cursors.append(page[0]["signature"])
            for s in page:
                if s["signature"] in known:
                    stop = True
                    break
                sigs.append(s)
            if stop or len(page) < 1000:
                break
            before = page[-1]["signature"]

        moves: list[Movement] = []
        for n, s in enumerate(sigs, 1):
            if progress and (n == 1 or n % 10 == 0):
                progress(f"SOL transaction {n} of {len(sigs)}")
            tx = self.http.rpc("getTransaction", [s["signature"], {"encoding": "json", "maxSupportedTransactionVersion": 0,
                                                                   "commitment": "finalized"}])
            if not tx:
                continue
            m = movement(address, s["signature"], tx)
            if m:
                moves.append(m)
        return AddressResult(balance, moves, cursors)


def movement(address: str, sig: str, tx: dict) -> Movement | None:
    meta = tx.get("meta") or {}
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys = [k if isinstance(k, str) else k.get("pubkey") for k in msg.get("accountKeys", [])]
    loaded = meta.get("loadedAddresses") or {}
    keys += loaded.get("writable", []) + loaded.get("readonly", [])
    if address not in keys:
        return None
    i = keys.index(address)
    pre, post = meta.get("preBalances", []), meta.get("postBalances", [])
    if i >= len(pre) or i >= len(post):
        return None
    fee = int(meta.get("fee", 0)) if i == 0 else 0
    delta = (int(post[i]) - int(pre[i])) + fee
    ts = datetime.fromtimestamp(tx["blockTime"], tz=timezone.utc) if tx.get("blockTime") else datetime.now(timezone.utc)
    failed = meta.get("err") is not None
    if delta == 0 and fee == 0:
        return None
    return Movement(sig, ts, delta, fee, True, tx.get("slot"), failed,
                    "Failed transaction (fee still paid)" if failed else None)

"""XRP Ledger, read-only, via public rippled/Clio servers (no API key).

Balance: account_info. History: account_tx, newest first, paged with `marker`.
Each transaction's effect on our account is read from the metadata (AccountRoot balance change),
which is correct for every transaction type (payments, offers, escrows...), not just Payments.
Amounts are in drops (1 XRP = 1,000,000 drops). Note: an XRP account always keeps a small
reserve locked; the balance shown is the full balance including that reserve.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Callable

from app.services.chains.base import AddressResult, InvalidAddress, Movement
from app.services.chains.http import JsonHttp, RetryableError

SERVERS = ["https://xrplcluster.com", "https://s2.ripple.com:51234", "https://s1.ripple.com:51234"]
RIPPLE_EPOCH = 946684800
_ALPHABET = "rpshnaf39wBUDNEGHJKLM4PQRST7VWXYZ2bcdeCg65jkm8oFqi1tuvAxyz"


def validate(address: str) -> str:
    a = address.strip()
    if not a.startswith("r") or not 25 <= len(a) <= 35 or any(c not in _ALPHABET for c in a):
        raise InvalidAddress("That doesn't look like an XRP address (it should start with r)")
    # base58check with the Ripple alphabet
    n = 0
    for c in a:
        n = n * 58 + _ALPHABET.index(c)
    raw = n.to_bytes(25, "big")
    if hashlib.sha256(hashlib.sha256(raw[:21]).digest()).digest()[:4] != raw[21:]:
        raise InvalidAddress("XRP address checksum doesn't match. Check for a typo")
    return a


class XrpClient:
    def __init__(self, http: JsonHttp | None = None) -> None:
        self.http = http or JsonHttp(SERVERS, min_interval=0.25)

    def _call(self, method: str, params: dict) -> dict:
        data = self.http.request("POST", "", json={"method": method, "params": [params]})
        res = data.get("result", {})
        if res.get("status") == "error" or res.get("error"):
            if res.get("error") in ("slowDown", "tooBusy"):
                raise RetryableError(res.get("error"))
            raise RuntimeError(f"XRP {method}: {res.get('error_message') or res.get('error')}")
        return res

    def fetch(self, address: str, known: set[str], progress: Callable[[str], None] | None = None) -> AddressResult:
        try:
            info = self._call("account_info", {"account": address, "ledger_index": "validated"})
            balance = int(info["account_data"]["Balance"])
        except RuntimeError as exc:
            if "actNotFound" in str(exc) or "Account not found" in str(exc):
                return AddressResult(0, [])
            raise

        moves: list[Movement] = []
        cursors: list[str] = []
        marker, page = None, 0
        while True:
            params = {"account": address, "ledger_index_min": -1, "ledger_index_max": -1, "limit": 200, "forward": False}
            if marker:
                params["marker"] = marker
            res = self._call("account_tx", params)
            page += 1
            if progress:
                progress(f"XRP history page {page}")
            stop = False
            for e in res.get("transactions", []):
                tx = e.get("tx") or e.get("tx_json") or {}
                h = tx.get("hash") or e.get("hash")
                if not h:
                    continue
                if not cursors:
                    cursors.append(h)
                if h in known:
                    stop = True
                    break
                m = movement(address, tx, e.get("meta") or e.get("metaData") or {}, e)
                if m:
                    moves.append(m)
            marker = res.get("marker")
            if stop or not marker:
                break
        return AddressResult(balance, moves, cursors)


def movement(address: str, tx: dict, meta: dict, entry: dict) -> Movement | None:
    h = tx.get("hash") or entry.get("hash")
    date = tx.get("date")
    if date is not None:
        ts = datetime.fromtimestamp(int(date) + RIPPLE_EPOCH, tz=timezone.utc)
    elif entry.get("close_time_iso"):
        ts = datetime.fromisoformat(entry["close_time_iso"].replace("Z", "+00:00"))
    else:
        ts = datetime.now(timezone.utc)
    before = after = None
    for node in meta.get("AffectedNodes", []):
        kind, body = next(iter(node.items()))
        if body.get("LedgerEntryType") != "AccountRoot":
            continue
        final = body.get("FinalFields") or body.get("NewFields") or {}
        if final.get("Account") != address:
            continue
        after = int(final.get("Balance", 0))
        prev = body.get("PreviousFields") or {}
        if kind == "CreatedNode":
            before = 0
        elif kind == "DeletedNode":
            before, after = int(prev.get("Balance", final.get("Balance", 0))), 0
        else:
            before = int(prev["Balance"]) if "Balance" in prev else after
    fee = int(tx.get("Fee", 0)) if tx.get("Account") == address else 0
    if before is None:
        if not fee:
            return None  # touched only our trust lines or similar; no XRP moved
        before = after = 0
    delta = (after - before) + fee  # balance change excluding the fee we paid
    failed = meta.get("TransactionResult", "tesSUCCESS") != "tesSUCCESS"
    return Movement(h, ts, delta, fee, bool(entry.get("validated", True)),
                    tx.get("ledger_index") or entry.get("ledger_index"), failed,
                    tx.get("TransactionType") if tx.get("TransactionType") not in (None, "Payment") else None)

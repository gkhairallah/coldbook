"""CSV imports for history the Coinbase API no longer returns (mainly Coinbase Pro / GDAX).

Supported files (detected from the header row):
- Coinbase Pro "fills" report:      portfolio, trade id, product, side, created at, size, size unit, price, fee, total, ...
- Coinbase Pro "account" statement: portfolio, type, time, amount, balance, amount/balance unit, transfer id, trade id, ...
- Coinbase transaction history:     Timestamp, Transaction Type, Asset, Quantity Transacted, ... (rows already synced
                                    from the API are skipped)
- A simple file of your own:        date, asset, type (BUY/SELL/INCOME/IN/OUT), quantity, usd[, wallet, note]
Row ids are hashes of the row content, so importing the same file twice changes nothing.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Callable

from sqlmodel import Session, select

from app.assets import CASH
from app.models import CoinbaseTx, TaxImport
from app.services.tax import CB, CB2, CBB, LEDGER, OUTSIDE, PRO

USDLIKE = set(CASH)
PriceFn = Callable[[str, datetime], float | None]


class ImportError_(ValueError):
    pass


def _num(x) -> Decimal:
    s = str(x or "").strip().replace("$", "").replace(",", "").replace("USD", "").strip()
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        return Decimal(s) if s else Decimal(0)
    except InvalidOperation as exc:
        raise ImportError_(f"“{x}” is not a number") from exc


def _ts(x: str) -> datetime:
    s = (x or "").strip().replace(" UTC", "+00:00").replace("Z", "+00:00")
    for fmt in (None, "%m/%d/%Y %H:%M:%S", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            dt = datetime.fromisoformat(s) if fmt is None else datetime.strptime(s, fmt)
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        except ValueError:
            continue
    raise ImportError_(f"“{x}” is not a date")


def _id(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:24]


def _rows(text: str) -> tuple[list[str], list[dict]]:
    lines = text.lstrip("﻿").splitlines()
    # Coinbase reports start with a few lines of preamble; find the real header.
    for n, line in enumerate(lines[:20]):
        low = line.lower()
        if ("timestamp" in low and "transaction type" in low) or ("trade id" in low) or ("amount/balance unit" in low) \
                or (low.startswith("date") and "asset" in low):
            lines = lines[n:]
            break
    reader = csv.DictReader(io.StringIO("\n".join(lines)))
    head = [h.strip().lower() for h in (reader.fieldnames or [])]
    rows = [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items()} for r in reader]
    return head, rows


def _value(qty: Decimal, quote: str, amount: Decimal, ts: datetime, price_fn: PriceFn | None) -> float | None:
    if quote in USDLIKE:
        return float(abs(amount))
    px = price_fn(quote, ts) if price_fn else None
    return float(abs(amount)) * px if px else None


def parse(text: str, file_name: str, session: Session | None = None, price_fn: PriceFn | None = None
          ) -> tuple[str, list[TaxImport], int]:
    head, rows = _rows(text)
    if not rows:
        raise ImportError_("The file has no rows.")
    if "trade id" in head and "product" in head and "side" in head:
        return "Coinbase Pro fills", _pro_fills(rows, file_name, price_fn), 0
    if "amount/balance unit" in head:
        return "Coinbase Pro account statement", _pro_account(rows, file_name, price_fn), 0
    if "transaction type" in head and "quantity transacted" in head:
        out, skipped = _coinbase_history(rows, file_name, session, _login_of(text))
        return "Coinbase transaction history", out, skipped
    if {"date", "asset", "type", "quantity"} <= set(head):
        return "Your own records", _generic(rows, file_name, session), 0
    raise ImportError_("This file's columns aren't recognised. Use a Coinbase Pro fills or account statement, "
                       "a Coinbase transaction history CSV, or columns: date, asset, type, quantity, usd.")


def _trade(file_name, ref, ts, base, quote, side, size, quote_amt, price_fn) -> list[TaxImport]:
    """One trade = the coin bought or sold, plus the other side when it's also a coin."""
    usd = _value(size, quote, quote_amt, ts, price_fn)
    out = [TaxImport(id=_id("pro", ref, base, side), file_name=file_name, wallet=PRO, kind=side, asset=base,
                     qty=str(abs(size)), usd=usd, ts=ts, ref=ref)]
    if quote not in USDLIKE:
        other = "SELL" if side == "BUY" else "BUY"
        out.append(TaxImport(id=_id("pro", ref, quote, other), file_name=file_name, wallet=PRO, kind=other, asset=quote,
                             qty=str(abs(quote_amt)), usd=usd, ts=ts, ref=ref))
    return out


def _pro_fills(rows, file_name, price_fn) -> list[TaxImport]:
    out = []
    for r in rows:
        base, _, quote = r["product"].upper().partition("-")
        side = r["side"].upper()
        size, total = _num(r["size"]), _num(r["total"])  # total: negative for buys (incl. fee), net for sells
        out += _trade(file_name, r["trade id"], _ts(r["created at"]), base, quote or "USD", side, size, total, price_fn)
    return out


def _pro_account(rows, file_name, price_fn) -> list[TaxImport]:
    out, trades = [], defaultdict(list)
    for r in rows:
        t, unit, amt = r["type"].lower(), r["amount/balance unit"].upper(), _num(r["amount"])
        ts = _ts(r["time"])
        if t in ("match", "fee") and r.get("trade id"):
            trades[r["trade id"]].append((t, unit, amt, ts))
        elif t in ("deposit", "withdrawal") and unit not in USDLIKE and amt:
            out.append(TaxImport(id=_id("pro-xfer", r.get("transfer id"), unit, amt, ts), file_name=file_name, wallet=PRO,
                                 kind="IN" if amt > 0 else "OUT", asset=unit, qty=str(abs(amt)), ts=ts,
                                 ref=r.get("transfer id")))
    for ref, legs in trades.items():
        coins = [(u, a) for t, u, a, _ in legs if t == "match" and u not in USDLIKE]
        usd = sum((a for t, u, a, _ in legs if t == "match" and u in USDLIKE), Decimal(0))
        fee = sum((a for t, u, a, _ in legs if t == "fee" and u in USDLIKE), Decimal(0))  # negative
        ts = legs[0][3]
        net = defaultdict(Decimal)
        for u, a in coins:
            net[u] += a
        coins = [(u, a) for u, a in net.items() if a]
        if len(coins) == 1:
            (u, a), = coins
            side = "BUY" if a > 0 else "SELL"
            out += _trade(file_name, ref, ts, u, "USD", side, a, usd + fee, price_fn)
        elif len(coins) == 2:
            (bu, ba), (su, sa) = sorted(coins, key=lambda c: -c[1])
            out += _trade(file_name, ref, ts, bu, su, "BUY", ba, sa, price_fn)
    return out


CB_BUY = {"buy", "advanced trade buy"}
CB_SELL = {"sell", "advanced trade sell"}
CB_INCOME = {"rewards income", "staking income", "learning reward", "coinbase earn", "inflation reward", "reward income",
             "interest income", "income"}


def _login_of(text: str) -> str | None:
    """Coinbase statements start with a 'User,<name>,<id>' line that identifies the login."""
    for line in text.lstrip("\ufeff").splitlines()[:12]:
        if line.lower().startswith("user,"):
            return line.strip()
    return None


ORDINAL = {2: "2nd", 3: "3rd"}


def _wallet_for_login(session: Session | None, login: str | None) -> tuple[str, str]:
    """Each extra Coinbase login gets its own wallet, remembered across imports.

    Returns (first name, current name). The first name ("Coinbase (2nd login)", ...) never changes and keeps
    row ids stable; the current name is what you renamed it to (Taxes → Method & imports → Wallets)."""
    if session is None or not login:
        return CB2, CB2
    import json

    from app.models import Setting

    key = hashlib.sha256(login.encode()).hexdigest()[:16]  # never store the name itself
    row = session.get(Setting, LOGINS_KEY) or Setting(key=LOGINS_KEY, value="{}")
    logins = json.loads(row.value)
    if key not in logins:
        n = len(logins) + 2
        logins[key] = CB2 if n == 2 else f"Coinbase ({ORDINAL.get(n, f'{n}th')} login)"
        row.value = json.dumps(logins)
        session.add(row)
    first = logins[key]
    return first, wallet_names(session).get(first, first)


# ---------------------------------------------------------------------------
# Wallet names: imported wallets can be renamed or merged; built-in ones keep their names.
# ---------------------------------------------------------------------------

LOGINS_KEY, NAMES_KEY = "tax:logins", "tax:wallet_names"
FIXED = {CB, CBB, PRO, LEDGER, OUTSIDE}  # filled by the Coinbase API, Coinbase Pro files and the Ledger sync


class WalletError(ValueError):
    pass


def _get_json(session: Session, key: str) -> dict:
    import json

    from app.models import Setting

    row = session.get(Setting, key)
    return json.loads(row.value) if row and row.value else {}


def _put_json(session: Session, key: str, value) -> None:
    import json

    from app.models import Setting

    row = session.get(Setting, key) or Setting(key=key, value="")
    row.value = json.dumps(value)
    session.add(row)


def wallet_names(session: Session) -> dict[str, str]:
    """The name each imported wallet was first given → the name it has now."""
    return _get_json(session, NAMES_KEY)


def known_logins(session: Session) -> set[str]:
    """First names of the wallets made so far for other Coinbase logins."""
    return set(_get_json(session, LOGINS_KEY).values())


def login_wallets(session: Session) -> set[str]:
    """Current names of the wallets made for other Coinbase logins (still Coinbase accounts on Form 8949)."""
    names = wallet_names(session)
    return {names.get(w, w) for w in {CB2, *_get_json(session, LOGINS_KEY).values()}}


def rename_wallet(session: Session, old: str, new: str, merge: bool = False) -> int:
    """Rename an imported wallet, or with merge=True fold it into another imported wallet.
    Updates its imported rows, your owner rules and future imports of the same login or file. Returns rows changed."""
    from app.services import tax as taxsvc

    new = " ".join((new or "").split())
    if not new or len(new) > 60:
        raise WalletError("Use a name of 1 to 60 characters.")
    if old in FIXED:
        raise WalletError(f"{old} is filled in automatically, so its name can't change.")
    if new.casefold() in {w.casefold() for w in FIXED}:
        raise WalletError(f"{new} is a built-in wallet. Pick another name.")
    rows = list(session.exec(select(TaxImport).where(TaxImport.wallet == old)).all())
    if not rows:
        raise WalletError("That wallet has no imported rows.")
    existing = {w for w in session.exec(select(TaxImport.wallet).distinct()).all()}
    clash = next((w for w in existing if w.casefold() == new.casefold() and w != old), None)
    if merge:
        if clash is None:
            raise WalletError("Pick a wallet to merge into.")
        new = clash
    elif clash is not None:
        raise WalletError(f"There's already a wallet called {clash}. Use Merge to combine them.")
    if new == old:
        return 0
    for r in rows:
        r.wallet = new
        session.add(r)
    names = {k: (new if v == old else v) for k, v in wallet_names(session).items()}
    names.setdefault(old, new)
    _put_json(session, NAMES_KEY, {k: v for k, v in names.items() if k != v})
    rules = taxsvc.owner_rules(session)
    if any(r.get("wallet") == old for r in rules):
        _put_json(session, taxsvc.RULES_KEY, [{**r, "wallet": new} if r.get("wallet") == old else r for r in rules])
    session.commit()
    return len(rows)


def _coinbase_history(rows, file_name, session, login=None) -> tuple[list[TaxImport], int]:
    known_ids, known = set(), []
    if session is not None:
        for c in session.exec(select(CoinbaseTx)).all():
            known_ids.add(c.id)
            known.append((c.currency.upper(), abs(_num(c.amount)), c.created_at.replace(tzinfo=timezone.utc)
                          if c.created_at.tzinfo is None else c.created_at))
    out, skipped = [], 0
    span = []
    for r in rows:
        t = r.get("transaction type", "").lower()
        asset = r.get("asset", "").upper()
        if not asset or asset in USDLIKE:
            continue
        ts, qty = _ts(r["timestamp"]), abs(_num(r.get("quantity transacted")))
        span.append(ts)
        rid = r.get("id") or ""
        if rid in known_ids or any(a == asset and abs(q - qty) <= qty * Decimal("0.0001") and abs((k - ts).total_seconds()) < 180
                                   for a, q, k in known):
            skipped += 1
            continue
        total = abs(_num(r.get("total (inclusive of fees and/or spread)") or r.get("total (inclusive of fees)")))
        subtotal = abs(_num(r.get("subtotal")))
        px = _num(r.get("price at transaction") or r.get("spot price at transaction"))
        base = dict(file_name=file_name, wallet=CB, asset=asset, qty=str(qty), ts=ts, ref=rid or None, note=r.get("notes"))
        key = _id("cbcsv", rid, t, asset, qty, ts)
        if t in CB_BUY:
            out.append(TaxImport(id=key, kind="BUY", usd=float(total or subtotal), **base))
        elif t in CB_SELL:
            out.append(TaxImport(id=key, kind="SELL", usd=float(total or subtotal), **base))
        elif t in CB_INCOME:
            out.append(TaxImport(id=key, kind="INCOME", usd=float(subtotal or qty * px), **base))
        elif t == "convert":
            out.append(TaxImport(id=key, kind="SELL", usd=float(subtotal or total), **base))
            m = re.search(r"to\s+([\d.,]+)\s+([A-Za-z0-9]+)", r.get("notes", ""))
            if m:
                out.append(TaxImport(id=_id(key, "to"), file_name=file_name, wallet=CB, kind="BUY", asset=m.group(2).upper(),
                                     qty=str(_num(m.group(1))), usd=float(subtotal or total), ts=ts, ref=rid or None))
        elif t == "send":
            out.append(TaxImport(id=key, kind="OUT", **base))
        elif t == "receive":
            out.append(TaxImport(id=key, kind="IN", **base))
    # A statement that overlaps the API's history in time but shares none of its transactions comes from
    # another Coinbase login: keep it as its own wallet so balances and lots don't mix.
    # The API returns the whole history of its own login, so a file sharing none of it is another login.
    if out and not skipped and known:
        first, wallet = _wallet_for_login(session, login)
        for it in out:
            it.wallet = wallet
            it.id = _id(it.id, first)  # the first name, so renaming doesn't change row ids
    return out, skipped


def _generic(rows, file_name, session: Session | None = None) -> list[TaxImport]:
    names = wallet_names(session) if session is not None else {}
    out = []
    for n, r in enumerate(rows, 2):
        kind = r["type"].upper()
        if kind not in ("BUY", "SELL", "INCOME", "IN", "OUT"):
            raise ImportError_(f"Row {n}: type must be BUY, SELL, INCOME, IN or OUT")
        usd = r.get("usd") or r.get("usd value") or ""
        out.append(TaxImport(id=_id("own", file_name, n, *r.values()), file_name=file_name,
                             wallet=names.get(r.get("wallet") or "Other", r.get("wallet") or "Other"),
                             kind=kind, asset=r["asset"].upper(), qty=str(abs(_num(r["quantity"]))),
                             usd=float(abs(_num(usd))) if usd else None, ts=_ts(r["date"]), note=r.get("note"),
                             network_hash=r.get("hash") or None))
    return out


def save(session: Session, items: list[TaxImport]) -> int:
    """Importing a file again replaces what it imported before. Returns how many rows are new."""
    files = {it.file_name for it in items}
    before = set()
    for f in files:
        for old in session.exec(select(TaxImport).where(TaxImport.file_name == f)).all():
            before.add(old.id)
            session.delete(old)
    session.flush()
    seen = set()
    for it in items:
        if it.id not in seen and session.get(TaxImport, it.id) is None:
            session.add(it)
            seen.add(it.id)
    session.commit()
    return len(seen - before)

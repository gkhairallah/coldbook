"""Copilot Money holdings: what each mirrored investment or retirement account holds, and how each holding did.

Read with the transactions (the "Also bring in transactions" switch, app/plugins/copilot_money/transactions.py),
because holdings sit under the mirrored accounts on the Accounts page:

  positions  each Copilot account document carries a `holdings` list (security_id, quantity, institution_price,
             institution_value, cost_basis, ...). They become Holding rows (source `copilot`, source_ref = the
             security id, locked) under the account's mirror, with the symbol and name from `securities`.
  history    items/<item>/accounts/<account>/holdings_history/<security>/history/<YYYY-MM> documents hold a map
             of {epoch ms: {price, quantity}}, one entry a day. They become HoldingDay rows, which Performance
             reads to show what each fund or stock did over a period.

Net worth is unchanged: the account's balance from Copilot already includes its holdings (app/services/ledger.py
`account_view`), so the holdings are its breakdown, never added on top. Crypto accounts are never mirrored (this
app reads those wallets itself), so their holdings are never read either.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from sqlmodel import Session, select

from app.models import Holding, HoldingDay, LedgerAccount, utcnow
from app.plugins.copilot_money.reader import FsDoc

SOURCE = "copilot"
KINDS = {"etf": "ETF", "mutual fund": "Mutual fund", "equity": "Stock", "cash": "Cash", "fixed income": "Bond",
         "derivative": "Option", "crypto": "Crypto", "other": "Other"}


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def _day(v: Any) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, str) and len(v) >= 10:
        try:
            return date.fromisoformat(v[:10])
        except ValueError:
            return None
    return None


def securities(docs: list[FsDoc]) -> dict[str, dict]:
    """{security id: {symbol, name, kind, price}} from the `securities` collection."""
    out = {}
    for d in docs:
        f = d.fields
        sid = str(f.get("security_id") or d.path.split("/")[-1])
        name = (f.get("name") or "").strip() if isinstance(f.get("name"), str) else ""
        sym = (f.get("ticker_symbol") or "").strip() if isinstance(f.get("ticker_symbol"), str) else ""
        kind = str(f.get("type") or "other").lower()
        out[sid] = {"symbol": sym, "name": name, "kind": kind, "cash": bool(f.get("is_cash_equivalent")),
                    "price": _num(f.get("current_price")) if _num(f.get("current_price")) is not None
                    else _num(f.get("close_price"))}
    return out


def positions(account_fields: dict, secs: dict[str, dict]) -> list[dict]:
    """One account document's `holdings` as plain rows; one row per security (Copilot can list a security twice,
    for example vested and unvested shares: they are added up)."""
    rows: dict[str, dict] = {}
    for h in account_fields.get("holdings") or []:
        if not isinstance(h, dict):
            continue
        sid = str(h.get("security_id") or "")
        qty = _num(h.get("quantity"))
        if not sid or qty is None:
            continue
        sec = secs.get(sid, {})
        price = _num(h.get("institution_price"))
        if price is None:
            price = sec.get("price")
        if price is None:
            value = _num(h.get("institution_value"))
            price = value / qty if value is not None and qty else None
        cost = _num(h.get("cost_basis"))
        sym = sec.get("symbol") or ""
        name = sec.get("name") or ""
        if not sym:
            sym = "Cash" if sec.get("kind") == "cash" or sec.get("cash") else (name[:12] or "Holding")
        r = rows.get(sid)
        if r is None:
            rows[sid] = {"ref": sid, "symbol": sym[:24], "name": (name or None) and name[:120],
                         "kind": sec.get("kind") or "other", "quantity": qty, "price": price, "cost_basis": cost,
                         "as_of": _day(h.get("institution_price_as_of"))}
        else:
            r["quantity"] += qty
            if cost is not None:
                r["cost_basis"] = (r["cost_basis"] or 0.0) + cost
    return list(rows.values())


def history(docs: list[FsDoc]) -> dict[tuple[str, str], dict[date, tuple[float, float | None]]]:
    """holdings_history documents -> {(account id, security id): {day: (quantity, price)}}. The map's keys are
    epoch milliseconds at midnight US Eastern, so their UTC date is the day."""
    out: dict[tuple[str, str], dict[date, tuple[float, float | None]]] = {}
    for d in docs:
        parts = d.path.split("/")
        if len(parts) < 8 or parts[-4] != "holdings_history":
            continue
        key = (parts[-5], parts[-3])
        days = out.setdefault(key, {})
        for ms, v in (d.fields.get("history") or {}).items():
            if not isinstance(v, dict):
                continue
            try:
                day = datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).date()
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            qty = _num(v.get("quantity"))
            if qty is None:
                continue
            days[day] = (qty, _num(v.get("price")))
    return out


def account_docs(docs: list[FsDoc]) -> dict[str, dict]:
    """{Copilot account id: fields}, the id as the plugin keys accounts (service.map_account)."""
    out = {}
    for d in docs:
        parts = d.path.split("/")
        out[str(d.fields.get("id") or parts[-1])] = d.fields
    return out


def mirror(s: Session, accts: dict[str, LedgerAccount], got: dict[str, list[FsDoc]], today: date) -> dict:
    """Write the holdings and their history under the mirrored accounts (no commit). Returns counts."""
    from app.services.ledger import HOLDING_CATEGORIES

    secs = securities(got.get("securities", []))
    fields = account_docs(got.get("accounts", []))
    hist = history(got.get("history", []))
    n_pos = n_days = n_accts = 0
    for cid, a in accts.items():
        want = positions(fields.get(cid, {}), secs) if a.category in HOLDING_CATEGORIES else []
        old = {h.source_ref: h for h in s.exec(select(Holding).where(Holding.account_id == a.id)).all()}
        for ref, h in old.items():
            if ref not in {p["ref"] for p in want}:
                s.delete(h)
        for p in want:
            h = old.get(p["ref"]) or Holding(account_id=a.id, symbol=p["symbol"], source=SOURCE, source_ref=p["ref"])
            vals = {"symbol": p["symbol"], "name": p["name"], "quantity": round(p["quantity"], 8),
                    "price": None if p["price"] is None else round(p["price"], 6),
                    "price_as_of": p["as_of"] or today, "cost_basis": None if p["cost_basis"] is None
                    else round(p["cost_basis"], 2), "source": SOURCE}
            if h.id is None or any(getattr(h, k) != v for k, v in vals.items()):
                for k, v in vals.items():
                    setattr(h, k, v)
                h.updated_at = utcnow()
                s.add(h)
        n_pos += len(want)
        n_accts += bool(want)
        # History: only for what the account holds now (a sold fund has nothing to compare at the end).
        refs = {p["ref"] for p in want}
        rows = {(r.source_ref, r.day): r for r in s.exec(select(HoldingDay).where(HoldingDay.account_id == a.id)).all()}
        keep = set()
        for ref in refs:
            for day, (qty, price) in hist.get((cid, ref), {}).items():
                if day > today:
                    continue
                keep.add((ref, day))
                r = rows.get((ref, day))
                qty, price = round(qty, 8), None if price is None else round(price, 6)
                if r is None:
                    s.add(HoldingDay(account_id=a.id, source_ref=ref, day=day, quantity=qty, price=price))
                elif (r.quantity, r.price) != (qty, price):
                    r.quantity, r.price = qty, price
                    s.add(r)
        for k, r in rows.items():
            if k not in keep:
                s.delete(r)
        n_days += len(keep)
    s.flush()
    return {"holdings": n_pos, "holding_accounts": n_accts, "holding_days": n_days}

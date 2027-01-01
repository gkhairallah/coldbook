"""Performance: how net worth and each part of it moved against an earlier date, from the daily snapshots
(app/services/history.py).

Periods end on the latest snapshot day ("now") and start a week, a month, three months or a year earlier, at the
end of last year (YTD), or at the first snapshot (ALL). "Then" is the latest snapshot day on or before the start.

Like for like
  History is not equally complete on every day: days rebuilt by the backfill hold crypto, manual accounts and
  dated property values only, and an account added last month has nothing before that. Comparing plain totals
  would show the day an item starts being recorded as a gain. So an item is compared only when it has a row on
  the "then" day:
    held    a row then and now: change = now - then
    closed  a row then, none now: counts as a change to zero
    new     no row then: listed with its first day, and left OUT of the change
  Except a crypto item that is known to have held nothing then: its history was rebuilt from its own transactions
  (its first row is backfilled, and the backfill writes a row from the first day it held coins), or its first
  coins came after the "then" day from another of your wallets that is compared (history.started_by_move). It is
  compared from zero ("held", `from_zero`), so coins moved from one of your wallets to a new one net out instead
  of showing as a loss on the old wallet with the new one left out. Such wallets, and crypto wallets emptied in the
  period, are flagged `moved`. The gainers and losers list crypto per coin instead of per wallet: the coins held at
  the start (all wallets) times the price change, so moves, buys and sells cancel out and the market move shows.
  `coverage_pct` says how much of today's holdings (by absolute value) the comparison covers. `partial` is set
  when the period starts before the first day recorded as it happened (`rebuilt`) or before history starts at
  all (`clipped`: the comparison then runs from the first snapshot instead).

Crypto items store a quantity and a price, so their change is split in two:
    price effect     quantity then x (price now - price then)
    quantity effect  (quantity now - quantity then) x price now
The two add up to the item's change.

Left out
  An item you leave out (Setting perf:left_out, a list of snapshot refs) is dropped from every comparison, the
  like-for-like line and the category lines, and listed under `left_out` so it can be put back. Net worth itself
  (the headline figure and its line) still counts it. Views (all / mine / ent:<ids>) scale every row exactly like the history
series do, with the shares as they are now.
"""
from __future__ import annotations

import calendar
import json
from bisect import bisect_right
from datetime import date, timedelta

from sqlmodel import Session, select

from app.models import Holding, HoldingDay, LedgerAccount, Setting, Snapshot
from app.services import region
from app.services.history import _View, _iso, started_by_move
from app.services.networth import CATEGORIES

PERIODS = {"1W": "1 week", "1M": "1 month", "3M": "3 months", "YTD": "Year to date", "1Y": "1 year",
           "ALL": "All time"}
TOP = 5  # gainers and losers listed
LEFT_OUT = "perf:left_out"
MIN_BASE = 0.01  # a percentage needs a start of at least 1% of the larger end


def left_out(session: Session) -> list[str]:
    row = session.get(Setting, LEFT_OUT)
    try:
        refs = json.loads(row.value) if row and row.value else []
    except ValueError:
        refs = []
    return [r for r in refs if isinstance(r, str)]


def set_left_out(session: Session, ref: str, out: bool) -> list[str]:
    """Leave one item (by its snapshot ref) out of Performance, or put it back."""
    refs = [r for r in left_out(session) if r != ref] + ([ref] if out else [])
    row = session.get(Setting, LEFT_OUT) or Setting(key=LEFT_OUT, value="[]")
    row.value = json.dumps(sorted(refs))
    session.add(row)
    session.commit()
    return sorted(refs)


def _months_back(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 - months, 12)
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def period_start(period: str, end: date, first_day: date | None = None) -> date | None:
    """The day a period ending on `end` is compared with. YTD compares with the last day of the year before;
    ALL with the first snapshot day."""
    if period == "1W":
        return end - timedelta(days=7)
    if period == "1M":
        return _months_back(end, 1)
    if period == "3M":
        return _months_back(end, 3)
    if period == "YTD":
        return date(end.year - 1, 12, 31)
    if period == "1Y":
        return _months_back(end, 12)
    if period == "ALL":
        return first_day
    raise ValueError("period is one of " + ", ".join(PERIODS))


def _pct(change: float, then: float) -> float | None:
    """Change as a percentage of the starting value. None when the start is too small to compare with: under
    1% of the larger end (a wallet that held $1 then and $1.2M now would read +100,000,000%)."""
    base = abs(then)
    if base < 0.005 or base < max(base, abs(then + change)) * MIN_BASE:
        return None
    return round(change / base * 100, 2)


def _coin_movers(items: list[dict]) -> list[dict]:
    """Crypto in the gainers and losers: one line per coin, what its price did to the coins held at the start
    across every wallet (closed ones too). Moving coins between wallets, buying and selling change how many coins
    you hold, not what they earned, so they cancel out here. A coin sold off completely has no price now and is
    left out; so is a coin nobody held at the start (its gain is bought coins, not price)."""
    coins: dict[str, list[dict]] = {}
    for i in items:
        if i["kind"] == "crypto" and i["status"] != "new" and i["asset"]:
            coins.setdefault(i["asset"], []).append(i)
    out = []
    for asset, rows in coins.items():
        held = [i for i in rows if i["quantity_then"] and i["price_then"] is not None]
        p_now = next((i["price_now"] for i in rows if i["price_now"] is not None), None)
        if not held or p_now is None:
            continue
        p_then = held[0]["price_then"]
        qty = sum(i["quantity_then"] * i["share_pct"] / 100 for i in held)
        if abs(qty) < 1e-12:
            continue
        change = qty * (p_now - p_then)
        wallets = [i for i in rows if i["status"] != "new"]
        out.append({"kind": "coin", "ref": asset, "asset": asset, "category": rows[0]["category"], "status": "held",
                    "label": wallets[0]["label"] if len(wallets) == 1 else f"{asset}, all wallets",
                    "wallets": len(wallets), "coin": True, "quantity_then": round(qty, 8),
                    "price_then": p_then, "price_now": p_now,
                    "change_usd": round(change, 2), "change_pct": _pct(change, qty * p_then),
                    "price_effect_usd": None, "quantity_effect_usd": None, "moved": False})
    return out


def _funds(session: Session, v: _View, then_day: date, end: date, skip: set) -> list[dict]:
    """Funds and stocks: each holding with a daily history (Copilot Money's, app/plugins/copilot_money/holdings.py),
    what its price did to the shares held at the start of the period. Like crypto per coin, buying and selling
    change how many shares you hold, not what they earned, so they are left out. A holding with no history at the
    start is listed as new and not compared. Scaled to the view by its account's share; an account left out of
    Performance leaves its holdings out too. Never part of the totals: the account's own change already counts it."""
    if not region.has("copilot"):
        return []
    accts = {a.id: a for a in session.exec(select(LedgerAccount).where(LedgerAccount.source == "copilot")).all()}
    if not accts:
        return []
    held = {(h.account_id, h.source_ref): h for h in session.exec(
        select(Holding).where(Holding.account_id.in_(list(accts)))).all()}
    series: dict[tuple[int, str], list[HoldingDay]] = {}
    for r in session.exec(select(HoldingDay).where(HoldingDay.day <= end)
                          .order_by(HoldingDay.account_id, HoldingDay.source_ref, HoldingDay.day)).all():
        series.setdefault((r.account_id, r.source_ref), []).append(r)
    out = []
    for key, rows in series.items():
        a, h = accts.get(key[0]), held.get(key)
        if a is None or h is None:
            continue
        ref = f"copilot:{a.source_ref}"
        f = v.factor(ref)
        if ref in skip or not v.shown(f):
            continue
        then = next((r for r in reversed(rows) if r.day <= then_day), None)
        now = rows[-1]
        base = {"kind": "fund", "ref": f"{a.id}:{h.source_ref}", "symbol": h.symbol, "name": h.name,
                "account": a.name, "category": a.category, "share_pct": round(f * 100, 2),
                "price_now": now.price, "quantity_now": now.quantity, "now_day": _iso(now.day),
                "now_usd": round(now.quantity * now.price * f, 2) if now.price is not None else None}
        if then is None or then.price is None or now.price is None or not then.quantity:
            out.append({**base, "status": "new", "first_day": _iso(rows[0].day), "change_usd": None,
                        "change_pct": None, "price_then": None, "quantity_then": None, "then_usd": None})
            continue
        change = then.quantity * (now.price - then.price) * f
        out.append({**base, "status": "held", "first_day": _iso(rows[0].day), "price_then": then.price,
                    "quantity_then": then.quantity, "then_usd": round(then.quantity * then.price * f, 2),
                    "change_usd": round(change, 2), "change_pct": _pct(change, then.quantity * then.price * f)})
    held_ = sorted((i for i in out if i["status"] == "held"), key=lambda i: -i["change_usd"])
    return held_ + sorted((i for i in out if i["status"] == "new"), key=lambda i: i["symbol"].lower())


def _compare(now: dict, then: dict, first: dict, from_zero: set | frozenset = frozenset()) -> tuple[list[dict], dict]:
    """Item by item, like for like. `now` and `then` map (kind, ref) to (row, factor). Keys in `from_zero` with
    no row then are compared from zero instead of left out."""
    items = []
    tot = {"now": 0.0, "compared_now": 0.0, "then": 0.0, "gross": 0.0, "gross_compared": 0.0, "new": 0, "closed": 0}
    for key in list(now) + [k for k in then if k not in now]:
        n, t = now.get(key), then.get(key)
        r, f = n or t
        v_now = n[0].value_usd * f if n else 0.0
        zero = bool(n) and not t and key in from_zero
        v_then = t[0].value_usd * f if t else 0.0 if zero else None
        status = "held" if n and (t or zero) else "new" if n else "closed"
        it = {"kind": r.kind, "ref": r.ref, "label": r.label, "category": r.category, "asset": r.asset,
              "status": status, "first_day": _iso(first.get(key)), "share_pct": round(f * 100, 4),
              "now_usd": round(v_now, 2), "then_usd": None if v_then is None else round(v_then, 2),
              "change_usd": None, "change_pct": None,
              "quantity_now": n[0].quantity if n else None, "quantity_then": t[0].quantity if t else None,
              "price_now": n[0].price if n else None, "price_then": t[0].price if t else None,
              "price_effect_usd": None, "quantity_effect_usd": None, "from_zero": zero,
              # A crypto wallet that was emptied or got its first coins in the period: its change is coins moving
              # between accounts (or sold/bought), not a gain or loss, so it stays out of the gainers and losers.
              "moved": r.kind == "crypto" and (zero or status == "closed")}
        tot["now"] += v_now
        tot["gross"] += abs(v_now)
        if status == "new":
            tot["new"] += 1
        else:
            change = v_now - v_then
            it["change_usd"], it["change_pct"] = round(change, 2), _pct(change, v_then)
            tot["compared_now"] += v_now
            tot["gross_compared"] += abs(v_now)
            tot["then"] += v_then
            tot["closed"] += status == "closed"
            if t and status == "held" and r.kind == "crypto" and None not in (n[0].quantity, n[0].price, t[0].quantity, t[0].price):
                price = t[0].quantity * (n[0].price - t[0].price) * f
                it["price_effect_usd"] = round(price, 2)
                it["quantity_effect_usd"] = round(change - price, 2)  # = (qty now - qty then) x price now
            elif zero:
                it["price_effect_usd"], it["quantity_effect_usd"] = 0.0, round(change, 2)
        items.append(it)
    return items, tot


def _headline(tot: dict) -> dict:
    change = tot["compared_now"] - tot["then"]
    return {"now_usd": round(tot["now"], 2), "compared_now_usd": round(tot["compared_now"], 2),
            "then_usd": round(tot["then"], 2), "change_usd": round(change, 2), "change_pct": _pct(change, tot["then"]),
            "coverage_pct": round(tot["gross_compared"] / tot["gross"] * 100, 1) if tot["gross"] > 0 else 100.0,
            "new_usd": round(tot["now"] - tot["compared_now"], 2), "new_count": tot["new"], "closed_count": tot["closed"]}


def _categories(items: list[dict]) -> list[dict]:
    out = []
    for cid, (label, color, liability) in CATEGORIES.items():
        rows = [i for i in items if i["category"] == cid]
        if not rows:
            continue
        cmp_ = [i for i in rows if i["status"] != "new"]
        now, cnow = sum(i["now_usd"] for i in rows), sum(i["now_usd"] for i in cmp_)
        then = sum(i["then_usd"] for i in cmp_)
        cat = {"id": cid, "label": label, "color": color, "liability": liability,
               "now_usd": round(now, 2), "compared_now_usd": round(cnow, 2),
               "then_usd": round(then, 2) if cmp_ else None,
               "change_usd": round(cnow - then, 2) if cmp_ else None, "change_pct": _pct(cnow - then, then) if cmp_ else None,
               "new_usd": round(now - cnow, 2), "new_count": len(rows) - len(cmp_),
               "closed_count": sum(i["status"] == "closed" for i in rows),
               "status": "new" if not cmp_ else "closed" if all(i["status"] == "closed" for i in rows) else "held"}
        split = [i for i in cmp_ if i["price_effect_usd"] is not None]
        if split:  # crypto: what the prices did, what buying, selling and moving did
            cat["price_effect_usd"] = round(sum(i["price_effect_usd"] for i in split), 2)
            cat["quantity_effect_usd"] = round(sum(i["quantity_effect_usd"] for i in split), 2)
            cat["unsplit_usd"] = round(sum((i["change_usd"] for i in cmp_ if i["price_effect_usd"] is None), 0.0), 2)
        rows.sort(key=lambda i: (i["status"] == "closed", -abs(i["now_usd"]), -abs(i["then_usd"] or 0.0)))
        cat["items"] = rows
        out.append(cat)
    return out


def performance(session: Session, view: str = "all", period: str = "1M") -> dict:
    """Every period's headline numbers, and the selected period's detail (categories with their items, gainers
    and losers, the series for the chart)."""
    period = period.upper()
    if period not in PERIODS:
        raise ValueError("period is one of " + ", ".join(PERIODS))
    v = _View(session, view)
    days = sorted(session.exec(select(Snapshot.day).distinct()).all())  # every snapshot day, whatever the view
    full = v.by_day()  # net worth counts everything
    skip = set(left_out(session))
    by_day = {d: [(r, f) for r, f in rows if r.ref not in skip] for d, rows in full.items()}
    latest: dict[str, tuple] = {}
    for r, f in v.rows:
        if r.ref in skip:
            latest[r.ref] = (r, f)
    out_items = [{"kind": r.kind, "ref": r.ref, "label": r.label, "category": r.category, "last_day": _iso(r.day),
                  "last_usd": round(r.value_usd * f, 2)} for r, f in latest.values()]
    head_extra = {"left_out": sorted(out_items, key=lambda i: i["label"].lower())}
    end = days[-1] if days else None
    head = {"view": view, "period": period, "as_of": _iso(end), "first_day": _iso(v.first_day),
            "first_live_day": _iso(v.first_live_day), "snapshot_days": len(days), **head_extra}
    if len(days) < 2 or v.first_day is None or v.first_day >= end:
        now = sum(r.value_usd * f for r, f in full.get(end, [])) if end else None
        return {**head, "enough": False, "net_worth_usd": None if now is None else round(now, 2), "periods": [],
                "detail": None}

    def rows_on(day: date) -> dict:
        return {(r.kind, r.ref): (r, f) for r, f in by_day.get(day, [])}

    now = rows_on(end)
    starts: dict[tuple[str, str], Snapshot] = {}
    for r, _ in v.rows:  # each item's first row (rows come in day order)
        if r.ref not in skip:
            starts.setdefault((r.kind, r.ref), r)
    rebuilt_items = {k for k, r in starts.items() if r.kind == "crypto" and r.backfilled}
    moves = started_by_move(session)
    periods, detail = [], None
    for pid, label in PERIODS.items():
        start = period_start(pid, end, v.first_day)
        i = bisect_right(days, start)
        then_day = days[i - 1] if i else None
        clipped = then_day is None or then_day < v.first_day  # history starts later: compare with its first day
        if clipped:
            then_day = v.first_day
        rebuilt = v.first_live_day is None or then_day < v.first_live_day
        then = rows_on(then_day)
        from_zero = set(rebuilt_items)
        for ref, (day, sources) in moves.items():  # oldest first, so a chain of moves is followed
            if day > then_day and ("crypto", ref) in starts and any(
                    ("crypto", r) in then or ("crypto", r) in from_zero for r in sources):
                from_zero.add(("crypto", ref))
        items, tot = _compare(now, then, v.first, from_zero)
        p = {"id": pid, "label": label, "start": start.isoformat(), "then_day": then_day.isoformat(),
             **_headline(tot), "partial": clipped or rebuilt, "clipped": clipped, "rebuilt": rebuilt}
        periods.append(p)
        if pid != period:
            continue
        cats = _categories(items)
        # Gainers and losers: accounts held at both ends, and crypto per coin (price only, see _coin_movers).
        moved = [i for i in items + _coin_movers(items)
                 if i["status"] != "new" and i["kind"] != "crypto" and abs(i["change_usd"]) >= 0.005]
        span = [d for d in days if then_day <= d <= end]
        nw, like, flags = [], [], []
        per_cat: dict[str, list] = {c["id"]: [] for c in cats}
        for d in span:
            rows = by_day.get(d, [])
            nw.append(round(sum(r.value_usd * f for r, f in full.get(d, [])), 2))
            like.append(round(sum(r.value_usd * f for r, f in rows if (r.kind, r.ref) in then or (r.kind, r.ref) in from_zero), 2))
            flags.append(bool(rows) and all(r.backfilled for r, _ in rows))
            sums: dict[str, float] = {}
            for r, f in rows:
                sums[r.category] = sums.get(r.category, 0.0) + r.value_usd * f
            for cid, vals in per_cat.items():
                first = v.first_cat.get(cid)
                vals.append(round(sums.get(cid, 0.0), 2) if first and d >= first else None)
        detail = {
            **p, "categories": cats,
            "gainers": sorted((i for i in moved if i["change_usd"] > 0), key=lambda i: -i["change_usd"])[:TOP],
            "losers": sorted((i for i in moved if i["change_usd"] < 0), key=lambda i: i["change_usd"])[:TOP],
            "funds": _funds(session, v, then_day, end, skip),
            "new": [i for i in items if i["status"] == "new"],
            "closed": [i for i in items if i["status"] == "closed"],
            "series": {"days": [d.isoformat() for d in span], "net_worth": nw, "like_for_like": like,
                       "backfilled": flags,
                       "categories": [{"id": c["id"], "label": c["label"], "color": c["color"],
                                       "liability": c["liability"], "values": per_cat[c["id"]]} for c in cats]},
        }
    return {**head, "enough": True, "net_worth_usd": round(sum(r.value_usd * f for r, f in full.get(end, [])), 2),
            "periods": periods, "detail": detail}

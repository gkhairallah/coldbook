"""Assets you enter yourself: manual accounts (e.g. a pension) and physical precious metals.

Manual accounts: a balance with an "as of" date. Older than `remind_days` -> flagged "needs updating".
Precious metals: pure ounces x spot. Gold and silver spot come from xaus.com (free, no key, cached);
gold falls back to Coinbase's PAX Gold price (1 PAXG = 1 troy oz). Platinum and palladium use a price
you enter. The last good price is kept, with its time, so a failed refresh never zeroes your metals.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime, timezone

import httpx
from sqlmodel import Session, select

from app.models import ManualAccount, ManualBalance, MetalItem, Setting

log = logging.getLogger(__name__)

OZT_PER = {"ozt": 1.0, "g": 1 / 31.1034768, "kg": 1000 / 31.1034768}
METALS = {  # id -> (label, color)
    "gold": ("Gold", "#e8b931"),
    "silver": ("Silver", "#b8c0cc"),
    "platinum": ("Platinum", "#8fa7b3"),
    "palladium": ("Palladium", "#a99c8a"),
}
MANUAL_CATEGORIES = ("retirement", "investment", "cash", "other", "loan")
SPOT_URL = "https://xaus.com/api/v1/spot"
SPOT_MAX_AGE = 6 * 3600

# (id, label, metal, form, gross weight, unit, purity). Pure metal per piece = weight x purity.
PRESETS = [
    ("age1", "American Gold Eagle 1 oz", "gold", "coin", 1.0909, "ozt", 0.9167),
    ("age12", "American Gold Eagle 1/2 oz", "gold", "coin", 0.5455, "ozt", 0.9167),
    ("age14", "American Gold Eagle 1/4 oz", "gold", "coin", 0.2727, "ozt", 0.9167),
    ("age110", "American Gold Eagle 1/10 oz", "gold", "coin", 0.1091, "ozt", 0.9167),
    ("agb1", "American Gold Buffalo 1 oz", "gold", "coin", 1.0, "ozt", 0.9999),
    ("gml1", "Canadian Gold Maple Leaf 1 oz", "gold", "coin", 1.0, "ozt", 0.9999),
    ("kru1", "South African Krugerrand 1 oz", "gold", "coin", 1.0909, "ozt", 0.9167),
    ("gph1", "Austrian Gold Philharmonic 1 oz", "gold", "coin", 1.0, "ozt", 0.9999),
    ("gbr1", "British Gold Britannia 1 oz", "gold", "coin", 1.0, "ozt", 0.9999),
    ("mx50", "Mexican 50 Pesos (Centenario)", "gold", "coin", 1.3396, "ozt", 0.900),
    ("gbar5g", "Gold bar 5 g", "gold", "bar", 5.0, "g", 0.9999),
    ("gbar10g", "Gold bar 10 g", "gold", "bar", 10.0, "g", 0.9999),
    ("gbar20g", "Gold bar 20 g", "gold", "bar", 20.0, "g", 0.9999),
    ("gbar50g", "Gold bar 50 g", "gold", "bar", 50.0, "g", 0.9999),
    ("gbar1", "Gold bar 1 oz", "gold", "bar", 1.0, "ozt", 0.9999),
    ("gbar5", "Gold bar 5 oz", "gold", "bar", 5.0, "ozt", 0.9999),
    ("gbar10", "Gold bar 10 oz", "gold", "bar", 10.0, "ozt", 0.9999),
    ("gbar100g", "Gold bar 100 g", "gold", "bar", 100.0, "g", 0.9999),
    ("gbar1kg", "Gold bar 1 kg", "gold", "bar", 1.0, "kg", 0.9999),
    ("ase1", "American Silver Eagle 1 oz", "silver", "coin", 1.0, "ozt", 0.999),
    ("sml1", "Canadian Silver Maple Leaf 1 oz", "silver", "coin", 1.0, "ozt", 0.9999),
    ("sph1", "Austrian Silver Philharmonic 1 oz", "silver", "coin", 1.0, "ozt", 0.999),
    ("sbr1", "British Silver Britannia 1 oz", "silver", "coin", 1.0, "ozt", 0.999),
    ("mor1", "Morgan or Peace silver dollar", "silver", "coin", 0.8594, "ozt", 0.900),
    ("junk1", "90% US silver coins ($1 face value)", "silver", "coin", 0.7945, "ozt", 0.900),
    ("srd1", "Silver round 1 oz", "silver", "round", 1.0, "ozt", 0.999),
    ("sbar1", "Silver bar 1 oz", "silver", "bar", 1.0, "ozt", 0.999),
    ("sbar5", "Silver bar 5 oz", "silver", "bar", 5.0, "ozt", 0.999),
    ("sbar10", "Silver bar 10 oz", "silver", "bar", 10.0, "ozt", 0.999),
    ("sbar100", "Silver bar 100 oz", "silver", "bar", 100.0, "ozt", 0.999),
    ("sbar1kg", "Silver bar 1 kg", "silver", "bar", 1.0, "kg", 0.999),
    ("gbarx", "Gold bar, other weight", "gold", "bar", 1.0, "ozt", 0.9999),
    ("sbarx", "Silver bar, other weight", "silver", "bar", 1.0, "ozt", 0.999),
    ("pte1", "American Platinum Eagle 1 oz", "platinum", "coin", 1.0, "ozt", 0.9995),
]


def _kv(s: Session, key: str) -> str | None:
    row = s.get(Setting, key)
    return row.value if row else None


def _kv_set(s: Session, key: str, value: str) -> None:
    row = s.get(Setting, key)
    if row:
        row.value = value
    else:
        s.add(Setting(key=key, value=value))


def _today() -> date:
    return datetime.now().date()  # the Mac's local date


# ---------------------------------------------------------------------------
# Manual accounts
# ---------------------------------------------------------------------------


def manual_view(s: Session, a: ManualAccount) -> dict:
    age = (_today() - a.as_of).days if a.as_of else None
    stale = bool(a.remind_days and (age is None or age > a.remind_days))
    hist = s.exec(select(ManualBalance).where(ManualBalance.account_id == a.id)
                  .order_by(ManualBalance.as_of.desc(), ManualBalance.id.desc())).all()
    value = -abs(a.balance) if a.category == "loan" else a.balance
    return {"id": a.id, "name": a.name, "category": a.category, "balance": a.balance, "value": value,
            "as_of": a.as_of.isoformat() if a.as_of else None, "age_days": age, "remind_days": a.remind_days,
            "stale": stale, "counted": a.counted, "notes": a.notes,
            "history": [{"balance": h.balance, "as_of": h.as_of.isoformat()} for h in hist[:24]]}


def manual_accounts(s: Session) -> list[dict]:
    rows = s.exec(select(ManualAccount).order_by(ManualAccount.id)).all()
    return [manual_view(s, a) for a in rows]


def save_manual(s: Session, a: ManualAccount, data: dict) -> ManualAccount:
    old = (a.balance, a.as_of) if a.id else None
    for k in ("name", "category", "balance", "as_of", "remind_days", "counted", "notes"):
        if k in data and data[k] is not None or k == "notes" and k in data:
            setattr(a, k, data[k])
    if not (a.name or "").strip():
        raise ValueError("Give the account a name")
    if a.category not in MANUAL_CATEGORIES:
        raise ValueError("Unknown category")
    a.name = a.name.strip()
    a.as_of = a.as_of or _today()
    s.add(a)
    s.flush()
    if old != (a.balance, a.as_of):
        s.add(ManualBalance(account_id=a.id, balance=a.balance, as_of=a.as_of))
    s.commit()
    s.refresh(a)
    return a


def delete_manual(s: Session, a: ManualAccount) -> None:
    for h in s.exec(select(ManualBalance).where(ManualBalance.account_id == a.id)).all():
        s.delete(h)
    s.delete(a)
    s.commit()


# ---------------------------------------------------------------------------
# Spot prices
# ---------------------------------------------------------------------------

_spot_lock = threading.Lock()
_refreshing = False
_transport: httpx.BaseTransport | None = None  # tests


def _load_spot(s: Session) -> dict:
    try:
        return json.loads(_kv(s, "metals:spot") or "{}")
    except ValueError:
        return {}


def fetch_spot(prices=None) -> dict:
    """{metal: {"price", "as_of", "source"}} for what could be fetched. Never raises."""
    out: dict = {}
    now = datetime.now(timezone.utc).isoformat()
    try:
        with httpx.Client(timeout=8.0, headers={"User-Agent": "local-portfolio-dashboard/0.3"},
                          transport=_transport) as c:
            r = c.get(SPOT_URL, params={"compact": 1})
            r.raise_for_status()
            d = r.json()
        as_of = d.get("price_as_of") or d.get("updated_at") or now
        gold = d.get("spot_usd_oz") or (d.get("xau") or {}).get("price")
        silver = d.get("silver_usd_oz") or (d.get("xag") or {}).get("price")
        if d.get("stale"):
            log.warning("Metals spot from xaus.com is marked stale (as of %s)", as_of)
        if gold and float(gold) > 0:
            out["gold"] = {"price": float(gold), "as_of": as_of, "source": "xaus.com"}
        if silver and float(silver) > 0:
            out["silver"] = {"price": float(silver), "as_of": as_of, "source": "xaus.com"}
    except Exception as exc:
        log.warning("Metals spot from xaus.com unavailable: %s", exc or type(exc).__name__)
    if "gold" not in out and prices is not None:
        try:
            paxg = prices.usd_of("PAXG")
            if paxg and paxg > 0:
                out["gold"] = {"price": float(paxg), "as_of": now, "source": "PAX Gold on Coinbase"}
        except Exception:
            pass
    return out


def refresh_spot(s: Session, prices=None) -> dict:
    global _refreshing
    got = fetch_spot(prices)
    spot = _load_spot(s)
    spot.update(got)
    _kv_set(s, "metals:spot", json.dumps(spot))
    _kv_set(s, "metals:spot_checked", str(time.time()))
    s.commit()
    _refreshing = False
    return spot


def spot_prices(s: Session, prices=None, background=True) -> dict:
    """Cached spot; refreshes when older than 6 h (in the background once a price is known)."""
    global _refreshing
    spot = _load_spot(s)
    checked = float(_kv(s, "metals:spot_checked") or 0)
    if time.time() - checked > SPOT_MAX_AGE:
        if not spot or not background:
            return refresh_spot(s, prices)
        with _spot_lock:
            if not _refreshing:
                _refreshing = True
                from app.db import get_engine

                def run():
                    with Session(get_engine()) as s2:
                        try:
                            refresh_spot(s2, prices)
                        except Exception:
                            log.exception("Metals spot refresh failed")
                threading.Thread(target=run, name="metals-spot", daemon=True).start()
    return spot


def manual_prices(s: Session) -> dict:
    try:
        return json.loads(_kv(s, "metals:manual_prices") or "{}")
    except ValueError:
        return {}


# ---------------------------------------------------------------------------
# Metals
# ---------------------------------------------------------------------------


def fine_oz(m: MetalItem) -> float:
    return m.quantity * m.weight * OZT_PER.get(m.weight_unit, 1.0) * m.purity


def _held(d: date | None) -> dict | None:
    if not d:
        return None
    today = _today()
    days = (today - d).days
    try:
        anniversary = d.replace(year=d.year + 1)
    except ValueError:  # Feb 29
        anniversary = d.replace(year=d.year + 1, day=28)
    return {"days": days, "long_term": today > anniversary}


def metals_view(s: Session, prices=None) -> dict:
    spot = spot_prices(s, prices)
    manual = manual_prices(s)
    price_of = {}
    for mid in METALS:
        if manual.get(mid):
            price_of[mid] = {"price": float(manual[mid]), "as_of": None, "source": "your price"}
        elif spot.get(mid):
            price_of[mid] = spot[mid]
    items, by_metal = [], {}
    for m in s.exec(select(MetalItem).order_by(MetalItem.metal, MetalItem.id)).all():
        oz = fine_oz(m)
        p = (price_of.get(m.metal) or {}).get("price")
        melt = oz * p if p else None
        value = melt * (1 + (m.premium_pct or 0) / 100) if melt is not None else None
        items.append({
            "id": m.id, "metal": m.metal, "product": m.product, "form": m.form, "quantity": m.quantity,
            "weight": m.weight, "weight_unit": m.weight_unit, "purity": m.purity, "premium_pct": m.premium_pct,
            "purchase_date": m.purchase_date.isoformat() if m.purchase_date else None, "cost_usd": m.cost_usd,
            "location": m.location, "notes": m.notes, "fine_oz": round(oz, 4),
            "melt_usd": round(melt, 2) if melt is not None else None,
            "value_usd": round(value, 2) if value is not None else None,
            "gain_usd": round(value - m.cost_usd, 2) if value is not None and m.cost_usd is not None else None,
            "held": _held(m.purchase_date),
        })
        b = by_metal.setdefault(m.metal, {"metal": m.metal, "label": METALS[m.metal][0], "color": METALS[m.metal][1],
                                          "fine_oz": 0.0, "value_usd": 0.0, "cost_usd": 0.0, "pieces": 0,
                                          "priced": p is not None})
        b["fine_oz"] += oz
        b["value_usd"] += value or 0.0
        b["cost_usd"] += m.cost_usd or 0.0
        b["pieces"] += m.quantity
    for b in by_metal.values():
        b["fine_oz"], b["value_usd"], b["cost_usd"] = round(b["fine_oz"], 4), round(b["value_usd"], 2), round(b["cost_usd"], 2)
    total = round(sum(b["value_usd"] for b in by_metal.values()), 2)
    cost_known = [i for i in items if i["cost_usd"] is not None and i["value_usd"] is not None]
    return {
        "spot": {mid: price_of.get(mid) for mid in METALS},
        "manual_prices": manual,
        "items": items,
        "by_metal": list(by_metal.values()),
        "total_usd": total,
        "gain_usd": round(sum(i["gain_usd"] for i in cost_known), 2) if cost_known else None,
        "unpriced": [b["label"] for b in by_metal.values() if not b["priced"]],
        "last_counted": _kv(s, "metals:last_counted"),
        "presets": [{"id": p[0], "label": p[1], "metal": p[2], "form": p[3], "weight": p[4], "weight_unit": p[5],
                     "purity": p[6]} for p in PRESETS],
    }


def save_metal(s: Session, m: MetalItem, data: dict) -> MetalItem:
    for k in ("metal", "product", "form", "quantity", "weight", "weight_unit", "purity", "premium_pct",
              "purchase_date", "cost_usd", "location", "notes"):
        if k in data:
            setattr(m, k, data[k])
    if m.metal not in METALS:
        raise ValueError("Pick gold, silver, platinum or palladium")
    if m.weight_unit not in OZT_PER:
        raise ValueError("Weight is in troy ounces, grams or kilograms")
    if not (m.quantity and m.quantity > 0):
        raise ValueError("Enter how many pieces")
    if not (m.weight and m.weight > 0):
        raise ValueError("Enter the weight of one piece")
    if not (0 < m.purity <= 1):
        raise ValueError("Purity is a fraction, e.g. 0.9999 or 0.9167")
    m.product = (m.product or "").strip() or f"{METALS[m.metal][0]} {m.form}"
    m.updated_at = datetime.now(timezone.utc)
    s.add(m)
    s.commit()
    s.refresh(m)
    return m

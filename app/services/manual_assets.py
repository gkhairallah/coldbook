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
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.models import ManualAccount, ManualBalance, MetalItem, Setting
from app.services import fx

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
    # US gold before 1933, by law 0.900 fine: 516, 258, 129 and 64.5 grains gross. Troy ounces are exact; grams
    # are a rounded conversion and add a tiny error (33.436238 g is 1.07500001 oz).
    ("us20", "US $20 Double Eagle (pre-1933)", "gold", "coin", 1.075, "ozt", 0.900),
    ("us10", "US $10 Eagle (pre-1933)", "gold", "coin", 0.5375, "ozt", 0.900),
    ("us5", "US $5 Half Eagle (pre-1933)", "gold", "coin", 0.26875, "ozt", 0.900),
    ("us250", "US $2.50 Quarter Eagle (pre-1933)", "gold", "coin", 0.134375, "ozt", 0.900),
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


GRADERS = ("PCGS", "NGC", "ANACS", "CACG", "ICG")
MATCHES = ("aligned", "probable", "printed_only", "unmatched")
TEXT_FIELDS = {"product": 120, "location": 20, "notes": 500, "issue": 16, "grader": 12, "grade": 12, "serial": 40,
               "tag": 20, "market_source": 80, "ref_invoice": 80, "ref_label": 80, "ref_match": 12, "pcgs_no": 12}
FIELDS = ("metal", "product", "form", "quantity", "weight", "weight_unit", "purity", "premium_pct", "purchase_date",
          "cost_usd", "location", "notes", "issue", "grader", "grade", "serial", "tag", "market_usd", "market_as_of",
          "market_source", "ref_invoice", "ref_line", "ref_label", "ref_price_usd", "ref_match", "pcgs_no")
STALE_ESTIMATE_DAYS = 365
G_PER_OZT = 31.1034768


def fine_oz(m: MetalItem) -> float:
    return m.quantity * m.weight * OZT_PER.get(m.weight_unit, 1.0) * m.purity


def weight_warning(metal: str, weight: float, unit: str, purity: float) -> str | None:
    """The usual way to get metal content wrong: typing a coin's pure weight where its gross weight goes, then
    applying purity again (0.9675 oz at 0.900 counts 0.871 oz of a $20 Double Eagle's 0.9675). Spots it by
    comparing with the presets."""
    try:
        w = float(weight) * OZT_PER.get(unit, 1.0)
        p = float(purity)
    except (TypeError, ValueError):
        return None
    if not (w > 0 and 0 < p < 0.999):
        return None
    for _pid, label, pm, _form, pw, pu, pp in PRESETS:
        if pm != metal or pp >= 0.999 or abs(pp - p) > 0.0005:
            continue
        gross = pw * OZT_PER[pu]
        pure = gross * pp
        if abs(w - pure) <= pure * 0.002 and abs(w - gross) > gross * 0.002:
            return (f"{label} holds {pure:.5g} oz pure in {gross:.5g} oz gross. This weight looks like the pure "
                    f"weight with purity applied again, which counts {w * p:.5g} oz.")
    return None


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


def _r(v: float | None, nd: int = 2) -> float | None:
    return round(v, nd) if v is not None else None


def metals_view(s: Session, prices=None) -> dict:
    from app.services import metal_locations as locs

    spot = spot_prices(s, prices)
    manual = manual_prices(s)
    price_of = {}
    rate = fx.now(prices, s)
    for mid in METALS:
        if manual.get(mid):
            price_of[mid] = {"price": float(manual[mid]), "as_of": None, "source": "your price"}
        elif spot.get(mid) and rate is not None:  # quoted in US dollars; no exchange rate: no price
            price_of[mid] = spot[mid] if rate == 1.0 else {**spot[mid], "price": spot[mid]["price"] * rate}
    today = _today()
    rows = s.exec(select(MetalItem).order_by(MetalItem.metal, MetalItem.id)).all()
    serials: dict[tuple, int] = {}
    for m in rows:
        if m.serial and not m.grader:
            serials[(m.product, m.serial)] = serials.get((m.product, m.serial), 0) + 1
    items, by_metal, invoices = [], {}, {}
    cov = {"pieces": 0.0, "with_cost": 0.0, "without_cost_oz": 0.0, "without_cost_value": 0.0}
    for m in rows:
        oz = fine_oz(m)
        p = (price_of.get(m.metal) or {}).get("price")
        melt = oz * p if p else None
        if m.market_usd is not None:
            value, basis = m.market_usd, "estimate"
        elif melt is not None:
            value, basis = melt * (1 + (m.premium_pct or 0) / 100), "premium" if m.premium_pct else "melt"
        else:
            value, basis = None, None
        stale = bool(m.market_usd is not None and (not m.market_as_of
                                                   or (today - m.market_as_of).days > STALE_ESTIMATE_DAYS))
        warnings = []
        w = weight_warning(m.metal, m.weight, m.weight_unit, m.purity)
        if w:
            warnings.append(w)
        if m.serial and not m.grader and serials.get((m.product, m.serial), 0) > 1:
            warnings.append(f"Another {m.product} has serial {m.serial}")
        items.append({
            "id": m.id, "metal": m.metal, "product": m.product, "form": m.form, "quantity": m.quantity,
            "weight": m.weight, "weight_unit": m.weight_unit, "purity": m.purity, "premium_pct": m.premium_pct,
            "purchase_date": m.purchase_date.isoformat() if m.purchase_date else None, "cost_usd": m.cost_usd,
            "location": m.location, "notes": m.notes,
            "issue": m.issue, "grader": m.grader, "grade": m.grade, "serial": m.serial, "tag": m.tag,
            "market_usd": m.market_usd, "market_as_of": m.market_as_of.isoformat() if m.market_as_of else None,
            "market_source": m.market_source, "pcgs_no": m.pcgs_no, "ref_invoice": m.ref_invoice, "ref_line": m.ref_line,
            "ref_label": m.ref_label, "ref_price_usd": m.ref_price_usd, "ref_match": m.ref_match,
            "fine_oz": round(oz, 6), "fine_g": round(oz * G_PER_OZT, 4),
            "melt_usd": _r(melt), "value_usd": _r(value), "value_basis": basis,
            "premium_usd": _r(value - melt) if value is not None and melt is not None else None,
            "estimate_stale": stale,
            "gain_usd": _r(value - m.cost_usd) if value is not None and m.cost_usd is not None else None,
            "held": _held(m.purchase_date),
            "warnings": warnings,
        })
        b = by_metal.setdefault(m.metal, {"metal": m.metal, "label": METALS[m.metal][0], "color": METALS[m.metal][1],
                                          "fine_oz": 0.0, "melt_usd": 0.0, "value_usd": 0.0, "cost_usd": 0.0,
                                          "pieces": 0, "pieces_without_cost": 0, "priced": p is not None})
        b["fine_oz"] += oz
        b["melt_usd"] += melt or 0.0
        b["value_usd"] += value or 0.0
        b["pieces"] += m.quantity
        cov["pieces"] += m.quantity
        if m.cost_usd is None:
            b["pieces_without_cost"] += m.quantity
            cov["without_cost_oz"] += oz
            cov["without_cost_value"] += value or 0.0
        else:
            b["cost_usd"] += m.cost_usd
            cov["with_cost"] += m.quantity
        if m.ref_invoice:
            inv = invoices.setdefault(m.ref_invoice, {"invoice": m.ref_invoice, "pieces": 0.0, "lines": set(),
                                                      "ref_total_usd": 0.0, "unpriced_pieces": 0.0, "by_match": {}})
            inv["pieces"] += m.quantity
            if m.ref_line is not None:
                inv["lines"].add(m.ref_line)
            amount = m.quantity * m.ref_price_usd if m.ref_price_usd is not None else None
            if amount is None:
                inv["unpriced_pieces"] += m.quantity
            else:
                inv["ref_total_usd"] += amount
            bm = inv["by_match"].setdefault(m.ref_match or "none", {"pieces": 0.0, "ref_usd": 0.0})
            bm["pieces"] += m.quantity
            bm["ref_usd"] += amount or 0.0
    for b in by_metal.values():
        b["fine_g"] = round(b["fine_oz"] * G_PER_OZT, 4)
        b["fine_oz"] = round(b["fine_oz"], 6)
        b["melt_usd"], b["value_usd"] = round(b["melt_usd"], 2), round(b["value_usd"], 2)
        # Unknown costs are unknown, not $0: the total paid only exists when every piece has one.
        b["cost_usd"] = None if b["pieces_without_cost"] else round(b["cost_usd"], 2)
    from app.services import metal_docs, metals_pcgs

    docs = metal_docs.by_invoice(s)
    for inv in invoices.values():
        inv["docs"] = docs.pop(inv["invoice"], [])
        inv["lines"] = sorted(inv["lines"])
        inv["line_count"] = len(inv["lines"])
        inv["ref_total_usd"] = round(inv["ref_total_usd"], 2)
        for bm in inv["by_match"].values():
            bm["ref_usd"] = round(bm["ref_usd"], 2)
    total = round(sum(b["value_usd"] for b in by_metal.values()), 2)
    cost_known = [i for i in items if i["cost_usd"] is not None and i["value_usd"] is not None]
    graders = sorted({m.grader for m in rows if m.grader})
    return {
        "spot": {mid: price_of.get(mid) for mid in METALS},
        "manual_prices": manual,
        "items": items,
        "by_metal": list(by_metal.values()),
        "total_usd": total,
        "melt_usd": round(sum(b["melt_usd"] for b in by_metal.values()), 2),
        # Gain covers only pieces with a cost; `cost_coverage` says how much is left out.
        "gain_usd": round(sum(i["gain_usd"] for i in cost_known), 2) if cost_known else None,
        "cost_coverage": {"pieces": cov["pieces"], "with_cost": cov["with_cost"],
                          "without_cost": cov["pieces"] - cov["with_cost"],
                          "without_cost_oz": round(cov["without_cost_oz"], 6),
                          "without_cost_value": round(cov["without_cost_value"], 2)},
        "invoices": sorted(invoices.values(), key=lambda v: v["invoice"]),
        # documents whose invoice no longer has any item (kept until you remove them)
        "loose_docs": [d for ds in docs.values() for d in ds],
        "pcgs": metals_pcgs.status(s),
        "graders": graders,
        "locations": locs.summary(s),
        "unpriced": [b["label"] for b in by_metal.values() if not b["priced"]],
        "last_counted": _kv(s, "metals:last_counted"),
        "presets": [{"id": p[0], "label": p[1], "metal": p[2], "form": p[3], "weight": p[4], "weight_unit": p[5],
                     "purity": p[6]} for p in PRESETS],
    }


def _clean(data: dict) -> dict:
    """Trim text, blank text becomes None, codes upper-case."""
    out = {}
    for k, v in data.items():
        if k not in FIELDS:
            continue
        if k in TEXT_FIELDS and k != "product":
            v = (v or "").strip() if isinstance(v, str) or v is None else str(v).strip()
            v = v or None
            if v and k in ("grader", "location"):
                v = v.upper()
            if v and k == "ref_match":
                v = v.lower().replace(" ", "_")
            if v and len(v) > TEXT_FIELDS[k]:
                raise ValueError(f"{k.replace('_', ' ').capitalize()} is too long (at most {TEXT_FIELDS[k]} characters)")
        out[k] = v
    return out


def validate_metal(s: Session, m: MetalItem, old_location: str | None = None) -> None:
    from app.services import metal_locations as locs

    if m.metal not in METALS:
        raise ValueError("Pick gold, silver, platinum or palladium")
    if m.weight_unit not in OZT_PER:
        raise ValueError("Weight is in troy ounces, grams or kilograms")
    if not (m.quantity and m.quantity > 0):
        raise ValueError("Enter how many pieces")
    if not (m.weight and m.weight > 0):
        raise ValueError("Enter the weight of one piece")
    if not (m.purity and 0 < m.purity <= 1):
        raise ValueError("Purity is a fraction, e.g. 0.9999 or 0.9167")
    if m.cost_usd is not None and m.cost_usd < 0:
        raise ValueError("What you paid can't be negative")
    if m.market_usd is not None and m.market_usd < 0:
        raise ValueError("The market estimate can't be negative")
    if m.ref_price_usd is not None and m.ref_price_usd < 0:
        raise ValueError("The reference price can't be negative")
    if m.ref_line is not None and m.ref_line < 1:
        raise ValueError("Invoice line is a number from 1")
    if m.ref_match and m.ref_match not in MATCHES:
        raise ValueError("Match is aligned, probable, printed only or unmatched")
    if m.grader and m.serial and m.quantity != 1:
        raise ValueError("A certified coin is one row per holder: set how many to 1")
    if m.location and m.location != old_location and m.location not in locs.codes(s):
        raise ValueError(f"{m.location} isn't a location code. Add it under Locations first.")
    if m.grader and m.serial:
        q = select(MetalItem).where(MetalItem.grader == m.grader, MetalItem.serial == m.serial)
        if m.id is not None:
            q = q.where(MetalItem.id != m.id)
        other = s.exec(q).first()
        if other:
            raise ValueError(f"{m.grader} {m.serial} is already in the inventory ({other.product}).")


def save_metal(s: Session, m: MetalItem, data: dict) -> MetalItem:
    old_location = m.location if m.id is not None else None
    old_invoice = m.ref_invoice if m.id is not None else None
    for k, v in _clean(data).items():
        setattr(m, k, v)
    if m.market_usd is not None and not m.market_as_of:
        m.market_as_of = _today()
    if m.market_usd is None:
        m.market_as_of = None
    validate_metal(s, m, old_location)
    m.product = (m.product or "").strip() or f"{METALS[m.metal][0]} {m.form}"
    m.updated_at = datetime.now(timezone.utc)
    s.add(m)
    try:
        s.commit()
    except IntegrityError:
        s.rollback()
        raise ValueError(f"{m.grader} {m.serial} is already in the inventory.") from None
    from app.services import metal_docs

    metal_docs.rename_invoice(s, old_invoice, m.ref_invoice)  # the last item moved: its documents follow
    s.commit()
    s.refresh(m)
    return m

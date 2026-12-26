"""Property values for net worth: one value per property from several estimates.

Sources per property
  zillow    Zillow's estimate as synced by Copilot (when the property is linked to a Copilot account)
  rentcast  RentCast's automated valuation (optional API key in the Keychain). It has its own job, separate
            from the full sync: each property at most every REFRESH_DAYS days, automatic refreshes stop at
            MONTHLY_BUDGET calls a month and "Check now" at HARD_LIMIT (the free plan's 50).
  hpi       last sale + market change: your purchase price carried forward with FHFA's house price index
            for the property's metro area (free, official, quarterly; app/services/hpi.py)
  yours     estimates you add (Redfin, Realtor.com, an appraisal, ...)
Value = your override when set, else the median of the estimates you haven't left out.

A Copilot real-estate account linked to a property is counted through the property only, never twice.
"""
from __future__ import annotations

import json
import logging
import statistics
from datetime import datetime, timedelta, timezone

import httpx
from sqlmodel import Session, select

from app.models import CopilotAccount, Property, PropertyEstimate, utcnow
from app.services import region

log = logging.getLogger(__name__)

RENTCAST_URL = "https://api.rentcast.io/v1/avm/value"
RENTCAST_ITEM = "RENTCAST_API_KEY"
REFRESH_DAYS = 30
MIN_MANUAL_REFRESH = timedelta(hours=20)
MONTHLY_BUDGET = 40  # of the free plan's 50 calls, so a few are always left for "Check now"
HARD_LIMIT = 50


class RentcastError(Exception):
    pass


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    dt = _aware(dt)
    return dt.isoformat() if dt else None


# ---------------------------------------------------------------------------
# RentCast key (Keychain) and client
# ---------------------------------------------------------------------------


def _keychain():
    from app.services import accounts

    return accounts.keychain


def rentcast_key() -> str | None:
    try:
        return _keychain().get(RENTCAST_ITEM) or None
    except Exception:
        return None


def rentcast_status() -> dict:
    key = rentcast_key()
    return {"configured": bool(key), "hint": ("…" + key[-4:]) if key else None}


def save_rentcast_key(key: str) -> None:
    key = key.strip()
    if len(key) < 16 or any(c.isspace() for c in key):
        raise ValueError("That doesn't look like a RentCast API key")
    _keychain().set(RENTCAST_ITEM, key)


def remove_rentcast_key() -> None:
    _keychain().delete(RENTCAST_ITEM)


def _month() -> str:
    return utcnow().strftime("%Y-%m")


def calls_this_month(s: Session) -> int:
    from app.models import Setting

    row = s.get(Setting, f"rentcast_calls:{_month()}")
    return int(row.value) if row else 0


def count_call(s: Session) -> None:
    from app.models import Setting

    key = f"rentcast_calls:{_month()}"
    row = s.get(Setting, key) or Setting(key=key, value="0")
    row.value = str(int(row.value) + 1)
    s.add(row)


def usage(s: Session) -> dict:
    return {"calls_this_month": calls_this_month(s), "monthly_budget": MONTHLY_BUDGET, "limit": HARD_LIMIT}


def rentcast_get(url: str, params: dict, key: str, transport: httpx.BaseTransport | None = None):
    with httpx.Client(timeout=httpx.Timeout(30.0, connect=8.0), transport=transport,
                      headers={"X-Api-Key": key, "Accept": "application/json"}) as c:
        r = c.get(url, params=params)
    if r.status_code in (401, 403):
        raise RentcastError("RentCast rejected the API key")
    if r.status_code == 400:
        raise RentcastError("RentCast couldn't place this address. Check that it has the street, city, state and ZIP")
    if r.status_code == 404:
        raise RentcastError("RentCast doesn't know this address")
    if r.status_code == 429:
        raise RentcastError("RentCast limit reached; try again later")
    if r.status_code >= 400:
        raise RentcastError(f"RentCast error (HTTP {r.status_code})")
    return r.json()


def fetch_rentcast(address: str, key: str, transport: httpx.BaseTransport | None = None,
                   details: dict | None = None) -> dict:
    """`details` (bedrooms, bathrooms, squareFootage) override RentCast's public-record attributes, which
    can be years out of date after a remodel or addition."""
    params = {"address": address, **{k: (int(v) if float(v).is_integer() else v)
                                     for k, v in (details or {}).items() if v}}
    data = rentcast_get(RENTCAST_URL, params, key, transport)
    if not isinstance(data.get("price"), (int, float)):
        raise RentcastError("RentCast returned no estimate for this address")
    return data


def details_pending(p: Property) -> bool:
    """Home details were edited since RentCast last valued the home."""
    if not p.rentcast_subject or not p.rentcast_at:
        return False
    try:
        asked = json.loads(p.rentcast_subject).get("asked")
    except ValueError:
        return False
    return asked is not None and asked != [p.beds, p.baths, p.sqft]


def refresh_rentcast(s: Session, p: Property, transport: httpx.BaseTransport | None = None,
                     limit: int = HARD_LIMIT, reason: str = "manual") -> bool:
    key = rentcast_key()
    if not key or not p.address or not region.has("us_home_values"):
        return False
    if calls_this_month(s) >= limit:
        p.rentcast_error = f"Monthly RentCast limit reached ({limit} calls); it resets next month"
        s.add(p)
        s.commit()
        return False
    count_call(s)
    log.info("RentCast call for property %s (%s); %d call(s) this month", p.id, reason, calls_this_month(s))
    try:
        details = {"bedrooms": p.beds, "bathrooms": p.baths, "squareFootage": p.sqft}
        d = fetch_rentcast(p.address, key, transport, details) if any(details.values()) else fetch_rentcast(p.address, key, transport)
        p.rentcast_value, p.rentcast_low, p.rentcast_high = float(d["price"]), d.get("priceRangeLow"), d.get("priceRangeHigh")
        subj = d.get("subjectProperty") or {}
        comps = [c for c in d.get("comparables") or [] if isinstance(c, dict)]
        p.rentcast_subject = json.dumps({
            "beds": subj.get("bedrooms"), "baths": subj.get("bathrooms"), "sqft": subj.get("squareFootage"),
            "year_built": subj.get("yearBuilt"), "lot_sqft": subj.get("lotSize"), "comps": len(comps),
            "comp_median_sqft": statistics.median([c["squareFootage"] for c in comps if c.get("squareFootage")])
            if any(c.get("squareFootage") for c in comps) else None,
            "used_your_details": any(details.values()),
            "asked": [p.beds, p.baths, p.sqft],
        })
        p.rentcast_error = None
    except (RentcastError, httpx.HTTPError, ValueError) as exc:
        p.rentcast_error = str(exc)[:160] or type(exc).__name__
        log.warning("RentCast lookup failed for property %s: %s", p.id, p.rentcast_error)
    p.rentcast_at = utcnow()
    s.add(p)
    s.commit()
    return p.rentcast_error is None


def refresh_due(s: Session, transport: httpx.BaseTransport | None = None) -> int:
    """Daily job (not the full sync): refresh RentCast for properties not checked in REFRESH_DAYS,
    within MONTHLY_BUDGET calls a month."""
    if not rentcast_key() or not region.has("us_home_values"):
        return 0
    n = 0
    cutoff = utcnow() - timedelta(days=REFRESH_DAYS)
    for p in s.exec(select(Property)).all():
        if calls_this_month(s) >= MONTHLY_BUDGET:
            break
        if p.address and (p.rentcast_at is None or _aware(p.rentcast_at) < cutoff):
            n += refresh_rentcast(s, p, transport, limit=MONTHLY_BUDGET, reason="monthly refresh")
    return n


# ---------------------------------------------------------------------------
# Last sale + market change (FHFA house price index)
# ---------------------------------------------------------------------------


def refresh_hpi(s: Session, p: Property, path=None, transport: httpx.BaseTransport | None = None) -> bool:
    from app.services import hpi

    if not region.has("us_home_values"):
        return False
    if not (p.purchase_price and p.purchase_date):
        p.hpi_value, p.hpi_detail = None, None
        s.add(p)
        s.commit()
        return False
    try:
        f = hpi.ensure_file(path, transport)
        if not p.hpi_cbsa:
            p.hpi_cbsa = hpi.guess_metro(p.address, f)
        if not p.hpi_cbsa:
            raise hpi.HpiError("Choose the metro area for the market index")
        est = hpi.estimate(p.purchase_price, p.purchase_date, p.hpi_cbsa, f)
        p.hpi_value = est["value"]
        p.hpi_detail = json.dumps(est)
    except (hpi.HpiError, OSError) as exc:
        p.hpi_value = None
        p.hpi_detail = json.dumps({"error": str(exc)[:160]})
    s.add(p)
    s.commit()
    return p.hpi_value is not None


def refresh_all_hpi(s: Session) -> int:
    return sum(refresh_hpi(s, p) for p in s.exec(select(Property)).all() if p.purchase_price and p.purchase_date)


def _excluded(p: Property) -> set[str]:
    try:
        return set(json.loads(p.excluded_sources or "[]"))
    except ValueError:
        return set()


def set_counted(s: Session, p: Property, key: str, counted: bool) -> None:
    ex = _excluded(p)
    (ex.discard if counted else ex.add)(key)
    p.excluded_sources = json.dumps(sorted(ex))
    s.add(p)
    s.commit()


# ---------------------------------------------------------------------------
# Linking with Copilot and the read model
# ---------------------------------------------------------------------------


def adopt_copilot_properties(s: Session) -> int:
    """Create a property for each Copilot real-estate account that isn't linked to one yet."""
    if not region.has("copilot"):
        return 0
    linked = {p.copilot_account_id for p in s.exec(select(Property)).all() if p.copilot_account_id}
    n = 0
    for a in s.exec(select(CopilotAccount).where(CopilotAccount.category == "property")).all():
        if a.id not in linked:
            s.add(Property(label=a.name or "Home", copilot_account_id=a.id))
            n += 1
    if n:
        s.commit()
    return n


def linked_copilot_ids(s: Session) -> set[str]:
    return {p.copilot_account_id for p in s.exec(select(Property)).all() if p.copilot_account_id}


def _estimates(s: Session, p: Property) -> list[dict]:
    out = []
    us = region.has("us_home_values")  # Zillow, RentCast and the FHFA index only know US homes, in US dollars
    if p.copilot_account_id and us:
        a = s.get(CopilotAccount, p.copilot_account_id)
        if a is not None and a.balance:
            out.append({"id": None, "source": "Zillow", "via": "Copilot", "kind": "zillow", "value": round(a.balance, 2),
                        "low": None, "high": None, "as_of": _iso(a.balance_as_of or a.updated_at)})
    if p.rentcast_value and us:
        out.append({"id": None, "source": "RentCast", "via": None, "kind": "rentcast", "value": round(p.rentcast_value, 2),
                    "low": p.rentcast_low, "high": p.rentcast_high, "as_of": _iso(p.rentcast_at)})
    if p.hpi_value and us:
        d = json.loads(p.hpi_detail or "{}")
        out.append({"id": None, "source": "Last sale + market", "via": "FHFA index", "kind": "hpi",
                    "value": round(p.hpi_value, 2), "low": None, "high": None, "as_of": None,
                    "note": f"{d.get('from')} → {d.get('to')}, {(d.get('factor', 1) - 1) * 100:+.1f}%"})
    for e in s.exec(select(PropertyEstimate).where(PropertyEstimate.property_id == p.id)
                    .order_by(PropertyEstimate.as_of.desc())).all():
        out.append({"id": e.id, "source": e.source, "via": None, "kind": "yours", "value": round(e.value, 2),
                    "low": e.low, "high": e.high, "as_of": _iso(e.as_of)})
    ex = _excluded(p)
    for e in out:
        e["key"] = f"e{e['id']}" if e["kind"] == "yours" else e["kind"]
        e["counted"] = e["key"] not in ex
    return out


def property_view(s: Session, p: Property) -> dict:
    ests = _estimates(s, p)
    counted = [e for e in ests if e["counted"]]
    values = [e["value"] for e in counted]
    if p.override_value is not None:
        value, method = p.override_value, "your value"
    elif values:
        value = statistics.median(values)
        method = "median of %d estimates" % len(values) if len(values) > 1 else f"{counted[0]['source']} estimate"
    else:
        value, method = 0.0, "no estimate yet"
    lows = [e["low"] for e in counted if e["low"]]
    highs = [e["high"] for e in counted if e["high"]]
    spread = (max(values) - min(values)) if len(values) > 1 else None
    a = s.get(CopilotAccount, p.copilot_account_id) if p.copilot_account_id else None
    return {
        "id": p.id, "label": p.label, "address": p.address, "copilot_account_id": p.copilot_account_id,
        "copilot_account_name": a.name if a else None,
        "value": round(value, 2), "method": method, "estimates": ests,
        "range": [min(lows + values), max(highs + values)] if values else None,
        "spread": round(spread, 2) if spread is not None else None,
        "override_value": p.override_value, "override_note": p.override_note,
        "rentcast_at": _iso(p.rentcast_at), "rentcast_error": p.rentcast_error,
        "rentcast_subject": json.loads(p.rentcast_subject) if p.rentcast_subject else None,
        "details_pending": details_pending(p),
        "beds": p.beds, "baths": p.baths, "sqft": p.sqft,
        "purchase_price": p.purchase_price, "purchase_date": p.purchase_date.isoformat() if p.purchase_date else None,
        "hpi_cbsa": p.hpi_cbsa, "hpi": json.loads(p.hpi_detail) if p.hpi_detail else None,
    }


def full_view(s: Session, p: Property) -> dict:
    """The value and what the property costs to own, for the Settings page."""
    from app.services import home_costs

    c = home_costs.view(s, p)
    v = property_view(s, p)
    return v | {"costs": c | {"now": home_costs.monthly(c, value=v["value"])}}


def properties_view(s: Session) -> list[dict]:
    return [full_view(s, p) for p in s.exec(select(Property).order_by(Property.id)).all()]

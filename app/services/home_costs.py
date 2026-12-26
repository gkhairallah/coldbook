"""What a property costs to own: property tax, home insurance and HOA dues, and the loan's interest when it has one.

Property tax comes from three places, each kept apart so none overwrites another:
  record    RentCast's public records: the yearly bills and assessed values of a US home (PropertyTax, source "record").
            One call per property every TAX_REFRESH_DAYS, within the same monthly budget as the value estimates;
  yours     bills you type in (PropertyTax, source "yours"); they win over the record of the same year;
  payments  payments among your transactions whose payee matches the property's `tax_match`. Nothing is stored.
Home insurance is found among the transactions the same way, or typed in. HOA dues are typed in, or taken from the
public record.

Loans collect tax and insurance with the payment (escrow). `monthly` never adds that on top of the same tax bill.
"""
from __future__ import annotations

import logging
import re
from datetime import date, timedelta

import httpx
from sqlalchemy import func, or_
from sqlmodel import Session, delete, select

from app.models import Category, LedgerTx, Property, PropertyTax, utcnow
from app.services import ledger as book
from app.services import properties as props
from app.services import region

log = logging.getLogger(__name__)

RECORDS_URL = "https://api.rentcast.io/v1/properties"
TAX_REFRESH_DAYS = 90  # bills change once a year, but counties publish them at different times
RETRY_DAYS = 7
RECENT_DAYS = 400  # payments that stopped longer ago than this don't say what the home costs today
YEAR_WINDOW = 345  # a year back from the last payment, less the few weeks by which a yearly payment can move
RECORD, YOURS = "record", "yours"
# Payees that usually are property tax or home insurance, used until you enter your own words. Only with one property:
# with more, nothing says which home a payment was for.
TAX_WORDS = ("tax coll", "property tax", "county tax", "county treas", "county of ")
INSURANCE_WORDS = ("homeowners ins", "home insurance")
# States whose property tax year runs from July to June, so that one bill is paid across two calendar years.
JULY_STATES = ("CA",)


# ---------------------------------------------------------------------------
# Tax years
# ---------------------------------------------------------------------------


def starts(p: Property) -> int:
    """The month the property's tax year starts in: yours, else July where the state does that, else January."""
    if p.tax_starts:
        return p.tax_starts
    m = re.search(r"\b([A-Z]{2})[,\s]+\d{5}(-\d{4})?\s*(,.*)?$", (p.address or "").strip().upper())
    return 7 if region.has("us_home_values") and m and m.group(1) in JULY_STATES else 1


def tax_year_of(d: date, start: int) -> int:
    return d.year if d.month >= start else d.year - 1


def year_label(y: int, start: int) -> str:
    return str(y) if start == 1 else f"{y}–{(y + 1) % 100:02d}"


# ---------------------------------------------------------------------------
# Public records (RentCast)
# ---------------------------------------------------------------------------


def fetch_record(address: str, key: str, transport: httpx.BaseTransport | None = None) -> dict:
    data = props.rentcast_get(RECORDS_URL, {"address": address, "limit": 1}, key, transport)
    rec = data[0] if isinstance(data, list) and data else data
    if not isinstance(rec, dict) or not rec:
        raise props.RentcastError("RentCast has no public record of this address")
    return rec


def _number(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def _by_year(rec: dict, key: str, field: str) -> dict[int, float]:
    out = {}
    for k, row in (rec.get(key) or {}).items():
        v = _number(row.get(field)) if isinstance(row, dict) else None
        if v and str(k).isdigit() and 1900 < int(k) < 2200:
            out[int(k)] = round(v, 2)
    return out


def refresh_record(s: Session, p: Property, transport: httpx.BaseTransport | None = None,
                   limit: int = props.HARD_LIMIT, reason: str = "manual") -> bool:
    """Looks the property's tax bills up. Uses one RentCast call; what you typed in is never changed."""
    key = props.rentcast_key()
    if not key or not p.address or not region.has("us_home_values"):
        return False
    if props.calls_this_month(s) >= limit:
        p.tax_error = f"Monthly RentCast limit reached ({limit} calls); it resets next month"
        s.add(p)
        s.commit()
        return False
    props.count_call(s)
    log.info("RentCast tax record for property %s (%s); %d call(s) this month", p.id, reason, props.calls_this_month(s))
    try:
        rec = fetch_record(p.address, key, transport)
        bills, assessed = _by_year(rec, "propertyTaxes", "total"), _by_year(rec, "taxAssessments", "value")
        if not bills:
            raise props.RentcastError("The public record of this address has no tax bills")
        s.exec(delete(PropertyTax).where(PropertyTax.property_id == p.id, PropertyTax.source == RECORD))
        for y, amount in bills.items():
            s.add(PropertyTax(property_id=p.id, year=y, amount=amount, assessed=assessed.get(y), source=RECORD))
        fee = _number((rec.get("hoa") or {}).get("fee"))
        if fee and p.hoa_month is None:
            p.hoa_month = fee
        p.tax_error = None
    except (props.RentcastError, httpx.HTTPError, ValueError) as exc:
        p.tax_error = str(exc)[:160] or type(exc).__name__
        log.warning("RentCast tax record failed for property %s: %s", p.id, type(exc).__name__)
    p.tax_checked_at = utcnow()
    s.add(p)
    s.commit()
    return p.tax_error is None


def refresh_due(s: Session, transport: httpx.BaseTransport | None = None) -> int:
    """Daily job: the tax record of each property not checked lately, within the monthly budget."""
    if not props.rentcast_key() or not region.has("us_home_values"):
        return 0
    n = 0
    for p in s.exec(select(Property)).all():
        if props.calls_this_month(s) >= props.MONTHLY_BUDGET:
            break
        wait = timedelta(days=RETRY_DAYS if p.tax_error else TAX_REFRESH_DAYS)
        last = props._aware(p.tax_checked_at)
        if p.address and (last is None or last < utcnow() - wait):
            n += refresh_record(s, p, transport, limit=props.MONTHLY_BUDGET, reason="scheduled")
    return n


# ---------------------------------------------------------------------------
# Your own bills and the payments among your transactions
# ---------------------------------------------------------------------------


def save_bill(s: Session, p: Property, year: int, amount: float, assessed: float | None) -> None:
    if not 1950 <= year <= book.today().year + 1:
        raise ValueError("Check the year of the bill")
    row = s.exec(select(PropertyTax).where(PropertyTax.property_id == p.id, PropertyTax.year == year,
                                           PropertyTax.source == YOURS)).first() \
        or PropertyTax(property_id=p.id, year=year, amount=amount, source=YOURS)
    row.amount, row.assessed = round(amount, 2), assessed
    s.add(row)
    s.commit()


def remove_bill(s: Session, p: Property, year: int) -> bool:
    row = s.exec(select(PropertyTax).where(PropertyTax.property_id == p.id, PropertyTax.year == year,
                                           PropertyTax.source == YOURS)).first()
    if row is None:
        return False
    s.delete(row)
    s.commit()
    return True


def forget_records(s: Session, p: Property) -> None:
    """The address changed: the public record was another home's (no commit)."""
    s.exec(delete(PropertyTax).where(PropertyTax.property_id == p.id, PropertyTax.source == RECORD))
    p.tax_checked_at = p.tax_error = None


def _words(text: str | None) -> tuple[str, ...]:
    return tuple(w for w in (re.sub(r"\s+", " ", x).strip().casefold() for x in (text or "").split(",")) if w)


def _like(col, words: tuple[str, ...]):
    return [func.lower(col).like("%" + re.sub(r"([\\%_])", r"\\\1", w) + "%", escape="\\") for w in words]


def _payments(s: Session, conds: list) -> list[tuple[date, float, str]]:
    if not conds:
        return []
    rows = s.exec(select(LedgerTx.date, LedgerTx.amount, LedgerTx.payee)
                  .where(LedgerTx.amount < 0, LedgerTx.date <= book.today(), LedgerTx.source.not_in(book.hidden_sources()),
                         or_(*conds)).order_by(LedgerTx.date)).all()
    return [(d, round(-a, 2), payee or "") for d, a, payee in rows]


def tax_payments(s: Session, p: Property, only_home: bool) -> list[tuple[date, float, str]]:
    """Your words when they find something. A bank rarely writes a payee the way you would, so words that find nothing
    don't hide the payments the usual ones do."""
    got = _payments(s, _like(LedgerTx.payee, _words(p.tax_match)))
    return got or (_payments(s, _like(LedgerTx.payee, TAX_WORDS)) if only_home else [])


def insurance_payments(s: Session, p: Property, only_home: bool) -> list[tuple[date, float, str]]:
    got = _payments(s, _like(LedgerTx.payee, _words(p.insurance_match)))
    if got or not only_home:
        return got
    cats = s.exec(select(Category.id).where(or_(*_like(Category.name, ("home insurance", "homeowner"))))).all()
    return _payments(s, _like(LedgerTx.payee, INSURANCE_WORDS) + ([LedgerTx.category_id.in_(cats)] if cats else []))


def _summary(got: list[tuple[date, float, str]], match: str | None) -> dict | None:
    """`year` is what the last year of payments added up to; None when they stopped. `match_missed`: your own words
    found nothing, so these are the usual ones' finds."""
    if not got:
        return None
    last = got[-1]
    year = [x for x in got if x[0] > last[0] - timedelta(days=YEAR_WINDOW)]
    return {"count": len(got), "since": got[0][0].isoformat(), "last": {"date": last[0].isoformat(), "amount": last[1]},
            "payees": sorted({x[2] for x in got})[:4],
            "match_missed": bool(_words(match)) and not any(w in x[2].casefold() for w in _words(match) for x in got),
            "list": [{"date": d.isoformat(), "amount": a, "payee": who} for d, a, who in reversed(got[-40:])],
            "year": round(sum(x[1] for x in year), 2) if (book.today() - last[0]).days <= RECENT_DAYS else None}


# ---------------------------------------------------------------------------
# The read model
# ---------------------------------------------------------------------------


def view(s: Session, p: Property) -> dict:
    """The bills by year, what was paid, and what the home costs a year now. No figure is made up: what isn't known
    is None."""
    only_home = len(s.exec(select(Property.id)).all()) == 1
    bills: dict[int, PropertyTax] = {}
    for row in s.exec(select(PropertyTax).where(PropertyTax.property_id == p.id)).all():
        if row.year not in bills or row.source == YOURS:
            bills[row.year] = row
    paid_tax, paid_ins = tax_payments(s, p, only_home), insurance_payments(s, p, only_home)
    by_year: dict[int, float] = {}
    start = starts(p)
    for d, amt, _ in paid_tax:
        y = tax_year_of(d, start)
        by_year[y] = round(by_year.get(y, 0.0) + amt, 2)
    years = []
    for y in sorted(set(bills) | set(by_year)):
        b, before = bills.get(y), bills.get(y - 1)
        years.append({"year": y, "label": year_label(y, start), "bill": b.amount if b else None, "assessed": b.assessed if b else None,
                      "source": b.source if b else None, "paid": by_year.get(y),
                      "change_pct": round((b.amount / before.amount - 1) * 100, 1) if b and before else None})
    years.reverse()

    tax = _summary(paid_tax, p.tax_match)
    ins = _summary(paid_ins, p.insurance_match)
    latest = bills[max(bills)] if bills else None
    paid = tax["year"] if tax else None
    tax_year = tax_from = tax_of = None
    if latest and latest.source == YOURS and (not paid or latest.year >= tax_year_of(paid_tax[-1][0], start)):
        tax_year, tax_from, tax_of = latest.amount, YOURS, latest.year
    elif paid and (latest is None or paid >= 0.6 * latest.amount):  # less: an instalment went out some other way
        tax_year, tax_from = paid, "payments"
    elif latest:
        tax_year, tax_from, tax_of = latest.amount, latest.source, latest.year
    ins_year = p.insurance_year if p.insurance_year is not None else (ins["year"] if ins else None)
    return {"years": years, "tax_year": tax_year, "tax_from": tax_from,
            "tax_of": year_label(tax_of, start) if tax_of else None, "starts": start, "starts_typed": p.tax_starts,
            "this_year": tax_year_of(book.today(), start), "tax_payments": tax,
            "tax_match": p.tax_match, "insurance_year": ins_year, "insurance_typed": p.insurance_year,
            "insurance_payments": ins, "insurance_match": p.insurance_match, "hoa_month": p.hoa_month,
            "checked_at": props._iso(p.tax_checked_at), "error": p.tax_error}


def monthly(c: dict, escrow: float = 0.0, interest: float = 0.0, value: float = 0.0) -> dict | None:
    """What owning the home costs a month: money that doesn't come back as equity. `escrow` is what the loan's payment
    collects for tax and insurance; it stands in for whichever of the two isn't known."""
    tax = round((c["tax_year"] or 0.0) / 12, 2)
    insurance, rest = round((c["insurance_year"] or 0.0) / 12, 2), 0.0
    if escrow and not tax and not insurance:
        rest = escrow
    elif escrow and not insurance:
        insurance = round(max(0.0, escrow - tax), 2)
    elif escrow and not tax:
        tax = round(max(0.0, escrow - insurance), 2)
    parts = [{"id": k, "amount": round(v, 2)} for k, v in (
        ("interest", interest), ("tax", tax), ("insurance", insurance), ("escrow", rest), ("hoa", c["hoa_month"] or 0.0)) if v > 0]
    if not parts:
        return None
    total = round(sum(x["amount"] for x in parts), 2)
    known = round(tax + insurance, 2) if c["tax_year"] and c["insurance_year"] else None
    return {"parts": parts, "month": total, "year": round(total * 12, 2),
            "tax_pct": round(c["tax_year"] / value * 100, 2) if c["tax_year"] and value else None,
            # A bill bigger than what the loan collects for it: the lender will ask for the rest.
            "escrow_short": round(known - escrow, 2) if escrow and known and known > escrow * 1.03 else None}


def since(p: Property, c: dict, today: date) -> dict | None:
    """Property tax since the home was bought: what was paid for each tax year, else that year's bill for the part of
    it you owned the home. `missing` lists the years with neither. The last weeks of a tax year right after the
    purchase aren't missing: seller and buyer settle them at the sale."""
    if not p.purchase_date or p.purchase_date >= today:
        return None
    rows = {y["year"]: y for y in c["years"]}
    total, missing = 0.0, []
    m = c["starts"]
    for y in range(tax_year_of(p.purchase_date, m), tax_year_of(today, m) + 1):
        r = rows.get(y)
        a, b = max(date(y, m, 1), p.purchase_date), min(date(y + 1, m, 1), today)
        if r and r["paid"]:
            total += r["paid"]
        elif r and r["bill"]:
            total += r["bill"] * (b - a).days / (date(y + 1, m, 1) - date(y, m, 1)).days
        elif b == today or (b - a).days >= 45:
            missing.append(year_label(y, m))
    return {"tax": round(total, 2), "missing": missing}

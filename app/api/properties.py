"""Properties (real estate) and their value estimates."""
from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, SecretStr
from sqlmodel import Session

from app.db import get_session
from app.models import CopilotAccount, Property, PropertyEstimate, utcnow
from app.services import properties as props
from app.services import region
from app.platform_info import P

router = APIRouter()


class NewProperty(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    address: str | None = Field(default=None, max_length=200)
    copilot_account_id: str | None = Field(default=None, max_length=120)


class EditProperty(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=80)
    address: str | None = Field(default=None, max_length=200)
    copilot_account_id: str | None = Field(default=None, max_length=120)
    override_value: float | None = Field(default=None, ge=0, le=1e10)
    override_note: str | None = Field(default=None, max_length=120)
    beds: float | None = Field(default=None, ge=0, le=50)
    baths: float | None = Field(default=None, ge=0, le=50)
    sqft: int | None = Field(default=None, ge=100, le=100000)
    purchase_price: float | None = Field(default=None, gt=0, le=1e10)
    purchase_date: date | None = None
    hpi_cbsa: str | None = Field(default=None, max_length=10)


class Counted(BaseModel):
    counted: bool


class NewEstimate(BaseModel):
    source: str = Field(min_length=1, max_length=40)
    value: float = Field(gt=0, le=1e10)
    low: float | None = Field(default=None, gt=0, le=1e10)
    high: float | None = Field(default=None, gt=0, le=1e10)
    as_of: datetime | None = None


class RentcastKey(BaseModel):
    api_key: SecretStr = Field(max_length=200)


def _get(s: Session, pid: int) -> Property:
    p = s.get(Property, pid)
    if p is None:
        raise HTTPException(404, "Property not found")
    return p


def _relink_loans(s: Session, old: int, new: int | None) -> None:
    """Loans that pay for a property being removed point at the one taking its place, or at none."""
    from sqlmodel import update

    from app.models import LoanTerms

    s.exec(update(LoanTerms).where(LoanTerms.property_id == old).values(property_id=new))


def _check_link(s: Session, acct_id: str | None, pid: int | None = None) -> None:
    """A Copilot account feeds exactly one property. Linking it here moves it from any other property;
    a property that was only a placeholder for it (created automatically, nothing added) is removed."""
    if not acct_id:
        return
    a = s.get(CopilotAccount, acct_id)
    if a is None:
        raise HTTPException(422, "That Copilot account wasn't found")
    from sqlmodel import select

    for other in s.exec(select(Property).where(Property.copilot_account_id == acct_id)).all():
        if other.id == pid:
            continue
        has_own = (other.address or other.override_value is not None or other.rentcast_value
                   or s.exec(select(PropertyEstimate.id).where(PropertyEstimate.property_id == other.id)).first())
        if has_own:
            other.copilot_account_id = None
            s.add(other)
        else:
            _relink_loans(s, other.id, pid)
            s.delete(other)
    s.flush()


@router.get("/api/properties")
def list_properties(s: Session = Depends(get_session)):
    from sqlmodel import select

    copilot = region.has("copilot")
    candidates = [{"id": a.id, "name": a.name, "institution": a.institution, "balance": a.balance}
                  for a in s.exec(select(CopilotAccount).where(CopilotAccount.category.in_(("property", "other")))).all()] if copilot else []
    return {"properties": props.properties_view(s), "rentcast": props.rentcast_status() | props.usage(s),
            "copilot_candidates": candidates}


@router.post("/api/properties")
def add_property(body: NewProperty, s: Session = Depends(get_session)):
    _check_link(s, body.copilot_account_id)
    p = Property(label=body.label.strip(), address=(body.address or "").strip() or None,
                 copilot_account_id=body.copilot_account_id or None)
    s.add(p)
    s.commit()
    s.refresh(p)
    if p.address:
        props.refresh_rentcast(s, p, reason="new property")
    return props.property_view(s, p)


@router.patch("/api/properties/{pid}")
def edit_property(pid: int, body: EditProperty, s: Session = Depends(get_session)):
    p = _get(s, pid)
    fields = body.model_fields_set
    if "label" in fields and body.label:
        p.label = body.label.strip()
    address_changed = False
    if "address" in fields:
        new = (body.address or "").strip() or None
        address_changed = new != p.address
        p.address = new
        if address_changed:
            p.rentcast_value = p.rentcast_low = p.rentcast_high = p.rentcast_at = p.rentcast_error = None
    if "copilot_account_id" in fields:
        _check_link(s, body.copilot_account_id, pid)
        p.copilot_account_id = body.copilot_account_id or None
    details_changed = False
    for k in ("beds", "baths", "sqft"):
        if k in fields and getattr(body, k) != getattr(p, k):
            setattr(p, k, getattr(body, k))
            details_changed = True
    hpi_changed = False
    for k in ("purchase_price", "purchase_date", "hpi_cbsa"):
        if k in fields and getattr(body, k) != getattr(p, k):
            setattr(p, k, getattr(body, k) or None)
            hpi_changed = True
    if "override_value" in fields:
        p.override_value = body.override_value
        p.override_note = (body.override_note or "").strip() or None if body.override_value is not None else None
    s.add(p)
    s.commit()
    if address_changed and p.address:
        props.refresh_rentcast(s, p, reason="address changed")
    # Beds/baths/sq ft edits don't call RentCast on their own (each field saves separately, so that
    # used a call per field). The user sends them with one "Check now", allowed even within 20 h.
    if hpi_changed or (address_changed and p.purchase_price and not p.hpi_cbsa):
        props.refresh_hpi(s, p)
    return props.property_view(s, p)


@router.put("/api/properties/{pid}/sources/{key}")
def set_source_counted(pid: int, key: str, body: Counted, s: Session = Depends(get_session)):
    """Leave an estimate out of the property's median (it stays visible), or count it again."""
    p = _get(s, pid)
    if key not in {e["key"] for e in props.property_view(s, p)["estimates"]}:
        raise HTTPException(404, "Estimate not found")
    props.set_counted(s, p, key, body.counted)
    return props.property_view(s, p)


@router.get("/api/properties/metros")
def list_metros():
    from app.services import hpi

    try:
        return {"metros": hpi.metros(hpi.ensure_file())}
    except hpi.HpiError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.delete("/api/properties/{pid}")
def delete_property(pid: int, s: Session = Depends(get_session)):
    from sqlmodel import delete

    p = _get(s, pid)
    s.exec(delete(PropertyEstimate).where(PropertyEstimate.property_id == pid))
    _relink_loans(s, pid, None)
    s.delete(p)
    s.commit()
    return {"ok": True}


@router.post("/api/properties/{pid}/estimates")
def add_estimate(pid: int, body: NewEstimate, s: Session = Depends(get_session)):
    p = _get(s, pid)
    if body.low and body.high and body.low > body.high:
        raise HTTPException(422, "Low must be below high")
    s.add(PropertyEstimate(property_id=pid, source=body.source.strip(), value=body.value, low=body.low,
                           high=body.high, as_of=body.as_of or utcnow()))
    s.commit()
    return props.property_view(s, p)


@router.delete("/api/properties/{pid}/estimates/{eid}")
def delete_estimate(pid: int, eid: int, s: Session = Depends(get_session)):
    p = _get(s, pid)
    e = s.get(PropertyEstimate, eid)
    if e is None or e.property_id != pid:
        raise HTTPException(404, "Estimate not found")
    s.delete(e)
    s.commit()
    return props.property_view(s, p)


@router.post("/api/properties/{pid}/rentcast")
def refresh_rentcast(pid: int, s: Session = Depends(get_session)):
    p = _get(s, pid)
    if not props.rentcast_key():
        raise HTTPException(422, "Add a RentCast API key first")
    if not p.address:
        raise HTTPException(422, "Add the property's address first")
    last = props._aware(p.rentcast_at)
    if last and utcnow() - last < props.MIN_MANUAL_REFRESH and not p.rentcast_error and not props.details_pending(p):
        raise HTTPException(429, "RentCast was checked in the last day; estimates rarely change faster")
    props.refresh_rentcast(s, p)
    return props.property_view(s, p)


@router.put("/api/settings/rentcast")
def set_rentcast(body: RentcastKey):
    try:
        props.save_rentcast_key(body.api_key.get_secret_value())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(503, f"The {P['keystore']} could not be written") from exc
    from app import scheduler

    scheduler.trigger_property_refresh_async()  # only properties never checked use a call
    return props.rentcast_status()


@router.delete("/api/settings/rentcast")
def delete_rentcast():
    props.remove_rentcast_key()
    return props.rentcast_status()

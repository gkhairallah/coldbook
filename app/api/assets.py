"""Manual accounts (e.g. a pension) and the precious metals inventory."""
from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlmodel import Session

from app.db import get_session
from app.models import ManualAccount, MetalItem
from app.services import manual_assets as ma

router = APIRouter()


def _prices():
    from app.api.routes import _prices as p

    return p


# ---- manual accounts ------------------------------------------------------


class ManualIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    category: str | None = None
    balance: float | None = None
    as_of: date | None = None
    remind_days: int | None = Field(default=None, ge=0, le=3660)
    counted: bool | None = None
    notes: str | None = Field(default=None, max_length=500)


@router.get("/api/manual-accounts")
def list_manual(s: Session = Depends(get_session)):
    return {"accounts": ma.manual_accounts(s), "categories": list(ma.MANUAL_CATEGORIES)}


@router.post("/api/manual-accounts")
def add_manual(body: ManualIn, s: Session = Depends(get_session)):
    if body.balance is None:
        raise HTTPException(400, "Enter the balance")
    try:
        a = ma.save_manual(s, ManualAccount(name=""), body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return ma.manual_view(s, a)


@router.put("/api/manual-accounts/{aid}")
def edit_manual(aid: int, body: ManualIn, s: Session = Depends(get_session)):
    a = s.get(ManualAccount, aid)
    if not a:
        raise HTTPException(404, "Account not found")
    try:
        a = ma.save_manual(s, a, body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return ma.manual_view(s, a)


@router.delete("/api/manual-accounts/{aid}")
def remove_manual(aid: int, s: Session = Depends(get_session)):
    a = s.get(ManualAccount, aid)
    if not a:
        raise HTTPException(404, "Account not found")
    ma.delete_manual(s, a)
    return {"ok": True}


# ---- precious metals ------------------------------------------------------


class MetalIn(BaseModel):
    metal: str | None = None
    product: str | None = Field(default=None, max_length=120)
    form: str | None = None
    quantity: float | None = Field(default=None, gt=0)
    weight: float | None = Field(default=None, gt=0)
    weight_unit: str | None = None
    purity: float | None = Field(default=None, gt=0, le=1)
    premium_pct: float | None = Field(default=None, ge=-50, le=10000)
    purchase_date: date | None = None
    cost_usd: float | None = Field(default=None, ge=0)
    location: str | None = Field(default=None, max_length=80)
    notes: str | None = Field(default=None, max_length=500)


@router.get("/api/metals")
def metals(s: Session = Depends(get_session)):
    return ma.metals_view(s, _prices())


@router.post("/api/metals/items")
def add_metal(body: MetalIn, s: Session = Depends(get_session)):
    try:
        ma.save_metal(s, MetalItem(), body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return ma.metals_view(s, _prices())


@router.put("/api/metals/items/{mid}")
def edit_metal(mid: int, body: MetalIn, s: Session = Depends(get_session)):
    m = s.get(MetalItem, mid)
    if not m:
        raise HTTPException(404, "Item not found")
    try:
        ma.save_metal(s, m, body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return ma.metals_view(s, _prices())


@router.delete("/api/metals/items/{mid}")
def remove_metal(mid: int, s: Session = Depends(get_session)):
    m = s.get(MetalItem, mid)
    if not m:
        raise HTTPException(404, "Item not found")
    s.delete(m)
    s.commit()
    return ma.metals_view(s, _prices())


@router.post("/api/metals/refresh")
def refresh_metals(s: Session = Depends(get_session)):
    ma.refresh_spot(s, _prices())
    return ma.metals_view(s, _prices())


class MetalSettings(BaseModel):
    manual_prices: dict[str, float | None] | None = None
    counted_today: bool = False


@router.put("/api/metals/settings")
def metals_settings(body: MetalSettings, s: Session = Depends(get_session)):
    import json

    if body.manual_prices is not None:
        mp = {k: v for k, v in body.manual_prices.items() if k in ma.METALS and v and v > 0}
        ma._kv_set(s, "metals:manual_prices", json.dumps(mp))
    if body.counted_today:
        ma._kv_set(s, "metals:last_counted", datetime.now().date().isoformat())
    s.commit()
    return ma.metals_view(s, _prices())


@router.get("/metals/print", response_class=HTMLResponse)
def metals_print(request: Request, s: Session = Depends(get_session)):
    from app.api.routes import _asset_version, templates

    v = ma.metals_view(s, _prices())
    return templates.TemplateResponse(request, "metals_print.html", {"m": v, "today": datetime.now().date(),
                                                                     "v": _asset_version()})

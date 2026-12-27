"""Real estate: the page (/real-estate) and what it lists (GET /api/real-estate).

A home's value and costs come from app/services/properties.py and home_costs.py, its loans from app/services/loans.py.
Changes go through the routes that already exist: /api/properties/... and /api/book/accounts/<id>/loan.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlmodel import Session

from app.api.properties import list_properties
from app.api.routes import _asset_version, templates
from app.db import get_session
from app.services import loans

router = APIRouter()


@router.get("/real-estate", response_class=HTMLResponse)
def real_estate_page(request: Request):
    return templates.TemplateResponse(request, "real_estate.html", {"v": _asset_version()})


@router.get("/api/real-estate")
def real_estate(s: Session = Depends(get_session)):
    """Every property with what is owed on it, and the open loan accounts (`property_id` None = for no home yet)."""
    out = list_properties(s)
    rows = loans.accounts(s)
    out["loans"] = rows
    for h in out["properties"]:
        owed = round(sum(max(0.0, x["balance"]) for x in rows if x["property_id"] == h["id"]), 2)
        h["owed"] = owed
        h["equity"] = round(h["value"] - owed, 2) if h["value"] else None
        h["ltv"] = round(owed / h["value"] * 100, 1) if h["value"] else None
        h["history"] = loans.home_values(s, h["id"])
    return out

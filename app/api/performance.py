"""Performance: the page (/performance) and its numbers (GET /api/performance).

The math is in app/services/performance.py. Values are scaled to the view exactly like /api/history/series:
view=all (full), view=mine (your share) or view=ent:<ids> (those entities' accounts in full).
"""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlmodel import Session

from app.api.routes import _asset_version, templates
from app.db import get_session
from app.services import ownership, performance as perf

router = APIRouter()


@router.get("/performance", response_class=HTMLResponse)
def performance_page(request: Request):
    return templates.TemplateResponse(request, "performance.html", {"v": _asset_version()})


@router.get("/api/performance")
def performance(s: Session = Depends(get_session), view: str = "all", period: str = "1M"):
    """Every period's headline change, and the detail of `period` (1W, 1M, 3M, YTD, 1Y or ALL)."""
    try:
        out = perf.performance(s, view, period)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    # For the page's All / Mine / Entity switch (the same entities as the dashboard's).
    out["entities"] = [{"id": ownership.ME, "name": "Personal"}] + [
        {"id": b["id"], "name": b["name"]} for b in ownership.businesses(s)]
    return out


@router.put("/api/performance/left-out")
def performance_left_out(s: Session = Depends(get_session), ref: str = Body(..., embed=True),
                         left_out: bool = Body(True, embed=True)):
    """Leave one account (its snapshot ref, as /api/performance lists it) out of Performance, or put it back.
    Net worth still counts it."""
    ref = ref.strip()
    if not ref or len(ref) > 200 or ":" not in ref:
        raise HTTPException(400, "Unknown account.")
    return {"left_out": perf.set_left_out(s, ref, left_out)}

"""Net worth history: the daily snapshots (app/services/history.py) as series for reports.

Paths sit under /api/history/; plain GET /api/history is the older per-coin running balance behind the
holdings chart (app/api/routes.py) and is unchanged. Values are scaled to the view exactly like /api/networth:
view=all (full), view=mine (your share) or view=ent:<ids> (those entities' accounts in full).
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlmodel import Session

from app.db import get_session
from app.services import history

router = APIRouter(prefix="/api/history")
GROUPS = {"total": history.totals, "category": history.by_category, "item": history.by_item}


@router.get("/series")
def series(s: Session = Depends(get_session), view: str = "all", group: str = "total",
           start: date | None = Query(None, alias="from"), end: date | None = Query(None, alias="to")):
    """One point per snapshot day. group=total: net worth, assets, liabilities; category; item."""
    if group not in GROUPS:
        raise HTTPException(400, "group is total, category or item")
    return GROUPS[group](s, view, start, end)


@router.get("/item")
def item(kind: str, ref: str, s: Session = Depends(get_session), view: str = "all",
         start: date | None = Query(None, alias="from"), end: date | None = Query(None, alias="to")):
    """Every recorded day of one item (quantity, price, value)."""
    out = history.item_series(s, kind, ref, view, start, end)
    if out is None:
        raise HTTPException(404, "No history for this item")
    return out


@router.get("/at")
def at(day: date, s: Session = Depends(get_session), view: str = "all"):
    """Totals and items of the latest snapshot on or before `day` (for "compared with a month ago")."""
    return history.value_at(s, day, view)


@router.post("/snapshot")
def snapshot(s: Session = Depends(get_session)):
    """Record today's values now. Later snapshots of the same day update it."""
    from app.services.sync import sync_in_progress

    if sync_in_progress():
        return {"taken": False, "reason": "A sync is running; a snapshot is taken when it finishes"}
    return {"taken": True, **history.take_snapshot(s)}

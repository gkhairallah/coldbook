"""Spending: the page (/spending), its numbers (GET /api/spending) and the CSV files.

The rules and the math are in app/services/spending.py. Everything here is read-only, so it all works in demo
mode; there the report is dated the sample's own day (its transactions stop there), like the Performance page
ends on the sample's last recorded day.
"""
from __future__ import annotations

import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request, Query
from fastapi.responses import HTMLResponse, Response
from sqlmodel import Session

from app import demo
from app.api.routes import _asset_version, templates
from app.db import get_session
from app.services import ownership, spending

router = APIRouter()


def _today() -> date | None:
    """None: this computer's date. In demo mode, the day the sample is dated."""
    if demo.ACTIVE:
        try:
            return date.fromisoformat(demo.info().get("as_of") or "")
        except ValueError:
            return None
    return None


def _args(view: str, period: str, compare: str, account, tag, start: date | None, end: date | None,
          category=None) -> dict:
    return {"view": view, "period": period.lower(), "compare": compare.lower(), "account": account or None,
            "tag": tag or None, "category": category or None, "start": start, "end": end, "today": _today()}


@router.get("/spending", response_class=HTMLResponse)
def spending_page(request: Request):
    return templates.TemplateResponse(request, "spending.html", {"v": _asset_version()})


@router.get("/api/spending")
def spending_report(s: Session = Depends(get_session), view: str = "all", period: str = "this_month",
                    compare: str = "previous", account: list[int] | None = Query(None),
                    tag: list[str] | None = Query(None), category: list[int] | None = Query(None),
                    start: date | None = None, end: date | None = None):
    """Income, spending and cash flow for `period`, against `compare` (previous, year_ago or none).
    `start` and `end` go with period=custom. `account` (ids), `category` (ids; a top-level one takes in its
    subcategories, 0 = no category) and `tag` (names) narrow it down; each can be repeated to pick several."""
    try:
        out = spending.report(s, **_args(view, period, compare, account, tag, start, end, category))
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    out["options"] = spending.options(s)
    out["entities"] = [{"id": ownership.ME, "name": "Personal"}] + [
        {"id": b["id"], "name": b["name"]} for b in ownership.businesses(s)]
    return out


@router.get("/api/spending/export.csv")
def spending_csv(s: Session = Depends(get_session), what: str = "categories", view: str = "all",
                 period: str = "this_month", compare: str = "previous", account: list[int] | None = Query(None),
                 tag: list[str] | None = Query(None), category: list[int] | None = Query(None),
                 start: date | None = None, end: date | None = None):
    """One of two files: what=categories (the breakdown) or what=transactions (the rows behind it)."""
    try:
        head, rows = spending.export(s, what.lower(), **_args(view, period, compare, account, tag, start, end, category))
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(head)
    w.writerows(rows)
    name = f"coldbook-spending-{what.lower()}.csv"
    return Response(("﻿" + buf.getvalue()).encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


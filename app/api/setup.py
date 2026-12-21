"""The setup guide (/setup): a new install lands here after the disclaimer, and Home offers it while nothing is
connected. It only walks through things that already exist; every step saves through the same routes as Settings
and the Accounts page, so their checks (password for keys, demo mode, country) apply here too.

What it remembers is one row in `setting` (`setup:guide`): which parts you picked, the step you were on, and whether
you finished or hid it. The guided tour (static/js/tour.js) keeps its place in the browser only.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlmodel import Session, select

from app import demo
from app.api.auth import templates
from app.db import get_session
from app.models import LedgerAccount, ManualAccount, MetalItem, Property, Setting
from app.services import region

router = APIRouter()

KEY = "setup:guide"
STATES = ("started", "done", "hidden")
PARTS = ("wallets", "coinbase", "accounts", "home", "metals", "business")  # what you can pick, in step order
STEPS = ("pick", *PARTS, "safety", "done")


def parts() -> list[str]:
    return [p for p in PARTS if p != "coinbase" or region.has("coinbase")]


def _load(s: Session) -> dict:
    row = s.get(Setting, KEY)
    try:
        d = json.loads(row.value) if row else {}
    except ValueError:
        d = {}
    return d if isinstance(d, dict) else {}


def _count(s: Session, model) -> int:
    return int(s.exec(select(func.count()).select_from(model)).one())


def have(s: Session) -> dict:
    """How much of each part is there already (counts only)."""
    from app.api.routes import _has_coinbase, _has_copilot, _has_plaid
    from app.services import ownership
    from app.services.accounts import KeychainUnavailable, stored_accounts

    try:
        wallets = len(stored_accounts())
    except KeychainUnavailable:
        wallets = 0
    return {"wallets": wallets, "coinbase": int(_has_coinbase()),
            "accounts": _count(s, LedgerAccount) + _count(s, ManualAccount) + int(_has_copilot()) + int(_has_plaid()),
            "home": _count(s, Property), "metals": _count(s, MetalItem), "business": len(ownership.businesses(s))}


def view(s: Session) -> dict:
    d, h = _load(s), have(s)
    state = d.get("state") if d.get("state") in STATES else None
    empty = not any(n for p, n in h.items() if p != "business")
    return {"state": state, "picks": [p for p in d.get("picks", []) if p in parts()],
            "step": d.get("step") if d.get("step") in STEPS else "pick", "parts": parts(), "have": h, "empty": empty,
            # Home's card: a setup left half way, or nothing connected yet; never after "Hide".
            "show": not demo.ACTIVE and state != "hidden" and (state == "started" or empty)}


@router.get("/setup", response_class=HTMLResponse)
def page(request: Request):
    from app.api.routes import _asset_version

    return templates.TemplateResponse(request, "setup.html", {"v": _asset_version()})


@router.get("/api/setup")
def get_setup(s: Session = Depends(get_session)):
    return view(s)


class SetupIn(BaseModel):
    state: str | None = None
    step: str | None = None
    picks: list[str] | None = Field(default=None, max_length=len(PARTS))


@router.put("/api/setup")
def put_setup(body: SetupIn, s: Session = Depends(get_session)):
    if (body.state is not None and body.state not in STATES) or (body.step is not None and body.step not in STEPS) \
            or any(p not in PARTS for p in body.picks or []):
        raise HTTPException(422, "Unknown setup step")
    d = _load(s) | body.model_dump(exclude_none=True)
    row = s.get(Setting, KEY) or Setting(key=KEY, value="{}")
    row.value = json.dumps(d)
    s.add(row)
    s.commit()
    return view(s)

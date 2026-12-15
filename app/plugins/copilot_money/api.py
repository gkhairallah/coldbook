"""Copilot Money plugin: turn on/off, per-account include/exclude."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session

from app import scheduler
from app.db import get_session
from app import plugins
from app.plugins.copilot_money import reader
from app.plugins.copilot_money import service as copilot
from app.platform_info import P

log = logging.getLogger(__name__)
router = APIRouter()


def _view(s: Session) -> dict:
    from app.services.sync import sync_errors

    from app.services.properties import linked_copilot_ids

    st = copilot.status(s)
    accounts = copilot.accounts_view(s) if st["connected"] else []
    linked = linked_copilot_ids(s)
    for a in accounts:  # counted through its property (median of estimates), never twice
        a["linked_property"] = a["id"] in linked
    return {**st, "error": sync_errors(s).get("COPILOT") if st["connected"] else None, "accounts": accounts}


@router.get("/api/copilot")
def copilot_view(s: Session = Depends(get_session)):
    return _view(s)


@router.get("/api/copilot/details")
def copilot_details(s: Session = Depends(get_session)):
    """What was found in the Copilot app's data: counts and field names only, no balances."""
    return copilot.debug_info(s)


@router.put("/api/settings/copilot")
def enable(s: Session = Depends(get_session)):
    if not plugins.is_on(s, "copilot_money"):
        raise HTTPException(409, "Turn on the Copilot Money plugin in Settings → Plugins first.")
    if not copilot.available():
        raise HTTPException(404, P["copilot_missing"])
    copilot.set_enabled(s, True)
    scheduler.trigger_ledger_sync_async()
    return _view(s)


@router.delete("/api/settings/copilot")
def disable(s: Session = Depends(get_session)):
    copilot.set_enabled(s, False)
    return _view(s)


class Include(BaseModel):
    included: bool


class Switch(BaseModel):
    enabled: bool


@router.put("/api/copilot/transactions")
def set_transactions(body: Switch, s: Session = Depends(get_session)):
    """"Also bring in transactions". On: the next sync (started now) mirrors the counted accounts with their
    transactions on the Accounts page. Off: those rows are removed; your notes and tags on them are kept."""
    from app.plugins.copilot_money import transactions as cptx

    if body.enabled:
        if not copilot.is_enabled(s):
            raise HTTPException(409, "Turn on Copilot Money first.")
        cptx.set_on(s, True)
        scheduler.trigger_ledger_sync_async()
    else:
        cptx.set_on(s, False)
    return _view(s)


@router.put("/api/copilot/accounts/{acct_id:path}")
def set_account_included(acct_id: str, body: Include, s: Session = Depends(get_session)):
    try:
        found = copilot.set_include(s, acct_id, body.included)
    except copilot.AlreadyCounted as exc:
        raise HTTPException(409, str(exc)) from exc
    if not found:
        raise HTTPException(404, "Account not found")
    return {"ok": True}


@router.post("/api/book/budgets/from-copilot")
def copy_copilot_budgets(s: Session = Depends(get_session)):
    """Copy Copilot's budgets into the Budgets tab (app/plugins/copilot_money/budgets.py)."""
    from app.plugins.copilot_money import budgets as cpb
    from app.plugins.copilot_money import transactions as cptx

    if not plugins.is_on(s, "copilot_money") or not cptx.is_on(s):
        raise HTTPException(400, "Turn on Copilot Money and \"Also bring in transactions\" first (Settings → Plugins)")
    try:
        out = cpb.copy_budgets(s, copilot.data_root())
    except reader.CopilotLocalError as e:
        raise HTTPException(400, str(e)) from None
    except PermissionError:
        raise HTTPException(403, copilot._permission_help()) from None
    return out

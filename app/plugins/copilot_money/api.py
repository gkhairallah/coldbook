"""Copilot Money plugin: turn on/off, per-account include/exclude."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session

from app import scheduler
from app.api.workbook import FILE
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


@router.put("/api/copilot/auto-open")
def set_auto_open(body: Switch, s: Session = Depends(get_session)):
    """"Open Copilot before each sync" (app/plugins/copilot_money/launch.py)."""
    copilot.set_auto_open(s, body.enabled)
    return _view(s)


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


# ---- Older history from a Copilot export (app/plugins/copilot_money/history.py) ----------------------------------

H = "/api/book/copilot-history"


def _history_file(token: str):
    from app.plugins.copilot_money import history
    from app.services import import_wizard as iw
    from app.services import workbook

    try:
        data, meta = iw.load(token)
    except workbook.WorkbookError as e:
        raise HTTPException(404, str(e)) from None
    try:
        return history.parse(data), meta, data
    except history.HistoryError as e:
        raise HTTPException(400, str(e)) from None


def _history_on(s: Session) -> None:
    from app.plugins.copilot_money import transactions as cptx

    if not plugins.is_on(s, "copilot_money") or not cptx.is_on(s):
        raise HTTPException(409, "Turn on Copilot Money and \"Also bring in transactions\" first (Settings → Plugins), "
                                 "so your Copilot accounts are here to receive their history.")


@router.post(H + "/inspect")
def history_inspect(data: bytes = FILE, name: str = "transactions.csv", s: Session = Depends(get_session)):
    """Read a Copilot export, keep it for the import step (data/import_tmp, an hour), and plan where it goes."""
    from app.plugins.copilot_money import history
    from app.services import import_wizard as iw

    _history_on(s)
    if len(data) > iw.MAX_BYTES:
        raise HTTPException(413, "This file is too big to read (over 25 MB).")
    try:
        parsed = history.parse(data)
    except history.HistoryError as e:
        raise HTTPException(400, str(e)) from None
    token = iw.store(data, iw.clean_name(name), {"kind": history.KIND})
    return {"token": token, "file_name": iw.clean_name(name), **history.plan(s, parsed)}


class HistoryMapping(BaseModel):
    token: str = Field(max_length=64)
    mapping: dict[str, str | int] = Field(default_factory=dict)


@router.post(H + "/counts")
def history_counts(body: HistoryMapping, s: Session = Depends(get_session)):
    from app.plugins.copilot_money import history

    parsed, _, _ = _history_file(body.token)
    return {"accounts": history.counts(s, parsed, body.mapping)}


@router.post(H + "/run")
def history_run(body: HistoryMapping, s: Session = Depends(get_session)):
    import hashlib

    from app.plugins.copilot_money import history
    from app.services import import_wizard as iw

    _history_on(s)
    parsed, meta, data = _history_file(body.token)
    try:
        out = history.run(s, parsed, body.mapping, meta.get("name", "transactions.csv"),
                          hashlib.sha256(data).hexdigest())
    except history.HistoryError as e:
        raise HTTPException(400, str(e)) from None
    iw.discard(body.token)
    log.info("Copilot history: %d transaction(s) imported, %d already here", out["new"], out["already_here"])
    return out

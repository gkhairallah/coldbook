"""Your country (Settings → Country): United States or Canada. The rules are in app/services/region.py."""
from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session, select

from app.db import get_engine, get_session
from app.models import LedgerAccount
from app.services import region

log = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/region")
def get_region():
    return region.info()


class RegionIn(BaseModel):
    code: str


@router.put("/api/region")
def put_region(body: RegionIn, s: Session = Depends(get_session)):
    """Switch countries. Nothing is deleted or converted in the database: parts the new country doesn't have are
    hidden, and amounts you entered yourself stay as you typed them."""
    from app.api.data import _blockers
    from app.services.sync import sync_in_progress

    if body.code not in region.REGIONS:
        raise HTTPException(422, "Choose the United States or Canada")
    if body.code == region.code():
        region.save(s, body.code)
        return region.info()
    if blockers := _blockers(s):  # an open buy or send must be followed to its end, and that stops in Canada
        raise HTTPException(409, "Not changed: " + " and ".join(blockers) + ". Wait for it to finish or cancel it first.")
    if sync_in_progress():
        raise HTTPException(409, "A sync is running. Try again when it finishes.")
    region.save(s, body.code)
    log.info("Country changed to %s", body.code)
    start_catch_up()
    return region.info()


def start_catch_up() -> None:
    threading.Thread(target=catch_up, name="region-switch", daemon=True).start()


def catch_up() -> None:
    """After a switch: fetch the exchange rates, give accounts in the new currency their past in history (they
    weren't counted until now), and record today's values in the new currency."""
    from app import scheduler
    from app.services import fx, history

    try:
        with Session(get_engine()) as s:
            fx.refresh(s)
            ids = s.exec(select(LedgerAccount.id).where(LedgerAccount.currency == region.currency())).all()
            for aid in ids:
                history.redraw_ledger_account(s, aid)
        scheduler.run_history_snapshot()
    except Exception:
        log.exception("Catching up after a change of country failed")

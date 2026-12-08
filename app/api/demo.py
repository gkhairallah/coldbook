"""Settings → Demo data: switch between your own data and the made-up sample data (see app/demo.py).

Going to demo data needs nothing extra. Going back to your data needs your password or passkey (step-up), so
someone you hand the app to can't switch to your real numbers. Each switch restarts the server on the other
database, a second or two.
"""
from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import Session

from app import demo
from app.api.auth import require_recent_auth
from app.db import get_session

log = logging.getLogger(__name__)
router = APIRouter()
_switching = threading.Lock()


@router.get("/api/demo")
def demo_status():
    return demo.info()


class SwitchBody(BaseModel):
    mode: str  # "demo" | "live"
    force: bool = False  # switch even with an open buy or pending send (they wait until you switch back)


def _restart_soon(mode: str) -> None:
    threading.Timer(0.6, demo.restart_into, args=(mode,)).start()


@router.post("/api/demo/switch")
def switch(body: SwitchBody, request: Request, s: Session = Depends(get_session)):
    if body.mode not in ("demo", "live"):
        raise HTTPException(422, "Pick demo or live")
    if demo.FORCED:
        raise HTTPException(409, "This run was started in demo mode from the command line "
                                 "(COLDBOOK_DEMO). Stop it and start the app normally to see your data.")
    if (body.mode == "demo") == demo.ACTIVE:
        return {"mode": body.mode, "restarting": False}
    if body.mode == "live":
        require_recent_auth(request)  # step-up: password or passkey within the last 5 minutes
    else:
        from app.api.server import _warnings
        from app.services.sync import sync_in_progress

        if sync_in_progress():
            raise HTTPException(409, "A sync is running. Try again when it finishes.")
        warnings = [w for w in _warnings(s) if w["kind"] in ("order", "send", "dca")]
        if warnings and not body.force:
            raise HTTPException(409, detail={"warnings": warnings})
    if not _switching.acquire(blocking=False):
        raise HTTPException(409, "Already switching")
    try:
        if body.mode == "demo":
            demo.ensure_db()  # first time: builds the sample database (a few seconds)
            from app.services import auth

            auth.forget_confirmations()  # switching back will ask for the password or passkey, whatever just happened
    except Exception:
        _switching.release()
        log.exception("Couldn't build the demo database")
        raise HTTPException(500, "Couldn't build the demo data. Details are in data/app.log") from None
    log.info("Switching to %s data", "demo" if body.mode == "demo" else "your own")
    _restart_soon(body.mode)
    return {"mode": body.mode, "restarting": True}


@router.post("/api/demo/rebuild")
def rebuild():
    """Start the sample data over (undoes any edits made while looking at it). Demo mode only."""
    if not demo.ACTIVE:
        raise HTTPException(409, "Only available while looking at demo data")
    if not _switching.acquire(blocking=False):
        raise HTTPException(409, "Already switching")
    try:
        from app import demo_data

        demo_data.build(demo.NEXT_DB)  # swapped in at the restart, before the database is opened
    except Exception:
        _switching.release()
        log.exception("Couldn't rebuild the demo database")
        raise HTTPException(500, "Couldn't rebuild the demo data. Details are in data/app.log") from None
    _restart_soon("demo")
    return {"mode": "demo", "restarting": True}

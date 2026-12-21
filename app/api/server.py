"""The local server from the UI: stop it (Settings → Sync and data), its version, and the check for a newer one.

Closing the browser tab never stops the server; this does. It warns first when stopping would skip work:
an open buy, a pending send, a running sync, or a recurring buy due within a day.
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import Session, select

from app.api.auth import _on_this_mac, require_recent_auth
from app.db import get_session
from app.models import DcaPlan, SendRequest, TradeOrder, utcnow
from app.services import region, updater, updates
from app.services.sync import sync_in_progress
from app.services.trading import _aware, _iso

log = logging.getLogger(__name__)
router = APIRouter()
STARTED = time.time()
LAUNCHD_LABEL = "com.local.coldbook"
stopping = False  # set by _shutdown; app/main.py then ends the process with exit code 0


def _warnings(s: Session) -> list[dict]:
    out: list[dict] = []
    working = s.exec(select(TradeOrder).where(TradeOrder.status == "working")).all()
    if working:
        out.append({"kind": "order", "text": f"{len(working)} buy order{'s are' if len(working) > 1 else ' is'} still open. "
                    "Without the server, nothing moves it to market or records the fill until you start it again."})
    sends = s.exec(select(SendRequest).where(SendRequest.status == "pending")).all()
    if sends:
        out.append({"kind": "send", "text": f"{len(sends)} send{'s are' if len(sends) > 1 else ' is'} still being confirmed by Coinbase."})
    if sync_in_progress():
        out.append({"kind": "sync", "text": "A sync is running and will be stopped."})
    soon = utcnow() + timedelta(hours=24)
    plans = s.exec(select(DcaPlan).where(DcaPlan.paused == False)).all() if region.has("coinbase") else []  # noqa: E712
    for p in plans:
        nr = _aware(p.next_run)
        if nr and nr <= soon:
            out.append({"kind": "dca", "at": _iso(nr), "text": f"A recurring buy of ${p.amount_usd:,.2f} {p.asset} is due. "
                        "It is skipped if the server isn't running that day."})
    return out


def _shutdown() -> None:
    """Ask uvicorn to stop the way Ctrl+C would: finish the reply, stop the scheduler, close the database.
    On Windows os.kill(pid, SIGTERM) would end the process at once (TerminateProcess), so raise the signal
    inside this process instead, where uvicorn's own handler catches it."""
    global stopping
    stopping = True
    if sys.platform == "win32":
        signal.raise_signal(signal.SIGINT)
    else:
        os.kill(os.getpid(), signal.SIGTERM)


def _managed_by_launchd() -> bool:
    return os.environ.get("XPC_SERVICE_NAME") in (LAUNCHD_LABEL, "com.local.cryptodashboard")  # old label until reinstalled


@router.get("/api/server")
def server_status(s: Session = Depends(get_session)):
    from app import release_notes

    return {"pid": os.getpid(), "version": release_notes.version(), "uptime_s": int(time.time() - STARTED), "launchd": _managed_by_launchd(),
            "warnings": _warnings(s)}


class StopBody(BaseModel):
    force: bool = False


@router.post("/api/server/stop")
def stop_server(body: StopBody, s: Session = Depends(get_session)):
    warnings = _warnings(s)
    if warnings and not body.force:
        raise HTTPException(409, detail={"warnings": warnings})
    log.info("Server stop requested from Settings%s", " (after warnings)" if warnings else "")
    # Reply first, then let uvicorn shut down cleanly (exit 0, so the launchd agent doesn't restart it).
    threading.Timer(0.6, _shutdown).start()
    return {"stopping": True, "launchd": _managed_by_launchd()}


@router.get("/api/about")
def about(request: Request, s: Session = Depends(get_session)):
    """Version, build number and release notes (Help → What's New), and whether a newer release is out."""
    from app import release_notes

    return {**release_notes.about(), "update": _update_status(request, s)}


def _update_status(request: Request, s: Session) -> dict:
    why = updater.blocked() or (None if _on_this_mac(request) else "To update, open Coldbook on the computer it runs on.")
    return {**updates.status(s), "cant_install": why, "last": updater.last_result()}


class UpdateCheckBody(BaseModel):
    on: bool


@router.put("/api/updates")
def set_update_check(body: UpdateCheckBody, request: Request, s: Session = Depends(get_session)):
    """The daily check for a new version, on or off. Turning it on checks right away."""
    updates.set_on(s, body.on)
    if body.on:
        try:
            updates.check(s)
        except updates.UpdateError as exc:
            log.info("Update check failed: %s", exc)
    return _update_status(request, s)


@router.post("/api/updates/check")
def check_for_update(request: Request, s: Session = Depends(get_session)):
    if not updates.is_on(s):
        raise HTTPException(409, "Checking for new versions is turned off.")
    try:
        updates.check(s)
    except updates.UpdateError as exc:
        raise HTTPException(502, str(exc)) from exc
    return _update_status(request, s)


@router.get("/api/updates/install")
def update_progress():
    return updater.job()


@router.post("/api/updates/install", dependencies=[Depends(require_recent_auth)])
def install_update(request: Request):
    """Update now: replaces the app's own code, so it needs a fresh password or passkey, on this computer."""
    if not _on_this_mac(request):
        raise HTTPException(403, "To update, open Coldbook on the computer it runs on.")
    try:
        return updater.start()
    except updater.CannotUpdate as exc:
        raise HTTPException(409, str(exc)) from exc

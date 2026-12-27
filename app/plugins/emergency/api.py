"""The Emergency packet page (/emergency) and its routes. Only on this computer, never over phone access.

    GET    /api/emergency/status        dates and what is due; readable without the emergency password
    POST   /api/emergency/setup         choose the emergency password and start (step-up)
    POST   /api/emergency/open|close    enter the emergency password; forget it again
    GET    /api/emergency/doc           what you wrote, the three codes, and the accounts not on the list yet
    PUT    /api/emergency/doc           save it (the page saves as you type)
    POST   /api/emergency/packet        make the packet file with the current codes
    POST   /api/emergency/codes         new codes: the old cards stop working for packets made from now on (step-up)
    PUT    /api/emergency/password      change the emergency password (step-up)
    DELETE /api/emergency               erase the working copy (step-up)
    POST   /api/emergency/practice      a packet with made-up content and its own codes, to rehearse with
"""
from __future__ import annotations

import hashlib
import logging
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field, SecretStr
from sqlmodel import Session

from app import demo, plugins
from app.api.auth import require_recent_auth, token_of
from app.api.routes import _asset_version, templates
from app.db import get_session
from app.plugins.emergency import packet, service, vault

log = logging.getLogger(__name__)
router = APIRouter()
STEP_UP = Depends(require_recent_auth)


def _here(request: Request, s: Session = Depends(get_session)) -> str:
    """The plugin is on and this is the computer Coldbook runs on. Returns the browser session's id for the vault."""
    if getattr(request.state, "remote", False):
        raise HTTPException(403, "The emergency packet only opens on the computer Coldbook runs on")
    if not plugins.is_on(s, "emergency"):
        raise HTTPException(409, "Turn on the Emergency packet plugin in Settings → Plugins first")
    return hashlib.sha256((token_of(request) or "local").encode()).hexdigest()


def _run(fn, *a):
    try:
        return fn(*a)
    except vault.VaultError as e:
        raise HTTPException(e.status, str(e)) from None


@router.get("/emergency", response_class=HTMLResponse)
def page(request: Request, s: Session = Depends(get_session)):
    if getattr(request.state, "remote", False) or not plugins.is_on(s, "emergency"):
        return RedirectResponse("/#settings/plugins", status_code=303)
    return templates.TemplateResponse(request, "emergency.html", {"v": _asset_version()})


@router.get("/api/emergency/status")
def get_status(me: str = Depends(_here), s: Session = Depends(get_session)):
    return _run(service.status, s, me)


class Password(BaseModel):
    password: SecretStr = Field(max_length=500)


@router.post("/api/emergency/setup", dependencies=[STEP_UP])
def setup(body: Password, me: str = Depends(_here), s: Session = Depends(get_session)):
    content = service.blank()
    _run(vault.create, me, body.password.get_secret_value(), content)
    log.info("Emergency packet set up")
    return _run(service.status, s, me)


@router.post("/api/emergency/open")
def open_vault(body: Password, me: str = Depends(_here), s: Session = Depends(get_session)):
    _run(vault.unlock, me, body.password.get_secret_value())
    return _run(service.status, s, me)


@router.post("/api/emergency/close")
def close_vault(me: str = Depends(_here)):
    vault.close(me)
    return {"ok": True}


def _load(me: str) -> dict:
    return service.demo_content() if demo.ACTIVE else _run(vault.load, me)


@router.get("/api/emergency/doc")
def get_doc(me: str = Depends(_here), s: Session = Depends(get_session)):
    c = _load(me)
    return {"doc": c["doc"], "codes": c["codes"], "rev": c["rev"],
            "known": [] if demo.ACTIVE else service.known_accounts(s)}


class Save(BaseModel):
    doc: service.Doc
    rev: int


@router.put("/api/emergency/doc")
def put_doc(body: Save, me: str = Depends(_here)):
    c = _load(me)
    if body.rev != c["rev"]:
        raise HTTPException(409, "This was changed in another window. Reload the page to see it.")
    doc = body.doc.model_dump()
    refused = service.take_out_secrets(doc)  # never stored; everything else is
    if doc != c["doc"]:
        c["doc"], c["rev"] = doc, c["rev"] + 1
        _run(vault.save, me, c, {"rev": c["rev"]})
    return {"rev": c["rev"], "refused": refused}


@router.post("/api/emergency/packet")
def make_packet(me: str = Depends(_here), s: Session = Depends(get_session)):
    c = _load(me)
    content = service.packet_content(c["doc"])
    if not (content["accounts"] or content["keys"] or content["people"] or content["places"]):
        raise HTTPException(400, "Add at least one account, person, place or way in first")
    sealed = packet.seal(content, c["codes"])
    _run(vault.save, me, c, {"packet_made": sealed["made"], "packet_rev": c["rev"], "rev": c["rev"],
                             "known": [a["ref"] for a in service.known_accounts(s)]})
    log.info("Emergency packet made")
    return {"filename": packet.filename(sealed), "html": packet.html(sealed), "status": _run(service.status, s, me)}


@router.post("/api/emergency/codes", dependencies=[STEP_UP])
def new_codes(me: str = Depends(_here), s: Session = Depends(get_session)):
    c = _load(me)
    c["codes"], c["rev"] = packet.new_codes(), c["rev"] + 1
    _run(vault.save, me, c, {"rev": c["rev"]})
    log.info("Emergency packet: new codes")
    return {"codes": c["codes"], "rev": c["rev"], "status": _run(service.status, s, me)}


class NewPassword(BaseModel):
    current: SecretStr = Field(max_length=500)
    new: SecretStr = Field(max_length=500)


@router.put("/api/emergency/password", dependencies=[STEP_UP])
def change_password(body: NewPassword, me: str = Depends(_here)):
    _run(vault.change_password, me, body.current.get_secret_value(), body.new.get_secret_value())
    return {"ok": True}


@router.delete("/api/emergency", dependencies=[STEP_UP])
def erase(me: str = Depends(_here), s: Session = Depends(get_session)):
    _run(vault.erase)
    log.info("Emergency packet erased from this computer")
    return _run(service.status, s, me)


@router.post("/api/emergency/practice")
def practice(me: str = Depends(_here)):
    codes = packet.new_codes()
    sealed = packet.seal(service.packet_content(service.demo_doc()), codes, practice=True, made=date.today())
    return {"filename": packet.filename(sealed), "html": packet.html(sealed), "codes": codes}

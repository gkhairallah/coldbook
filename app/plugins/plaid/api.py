"""HTTP routes of the Plaid plugin. Keys are write-only: only "saved" / "not saved" ever comes back.

    GET    /api/plaid                         what the card shows (environment, logins, Trial counter)
    PUT    /api/settings/plaid                client_id, secret (to the Keychain) and/or environment
    DELETE /api/settings/plaid                forget the client_id and secret (linked logins stay)
    POST   /api/plaid/link                    start Hosted Link: a new bank, or {item_id} to repair one
    POST   /api/plaid/link/check              has the person finished on Plaid's page? (polled by the card)
    DELETE /api/plaid/link                    stop waiting
    POST   /api/plaid/sync                    sync every login now
    POST   /api/plaid/items/{item_id}/refresh ask the bank for new transactions now
    DELETE /api/plaid/items/{item_id}?keep=1  unlink a login; keep=1 keeps its accounts as hand-kept ones
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, SecretStr
from sqlmodel import Session

from app import plugins
from app.db import get_session
from app.platform_info import P
from app.plugins.plaid import service as plaid

log = logging.getLogger(__name__)
router = APIRouter()


def _on(s: Session) -> None:
    if not plugins.is_on(s, "plaid"):
        raise HTTPException(409, "Turn on the Plaid plugin in Settings → Plugins first")


def _fail(exc: plaid.PlaidError):
    return HTTPException(exc.status, str(exc))


@router.get("/api/plaid")
def get_status(s: Session = Depends(get_session)):
    return {**plaid.status(s), "enabled": plugins.is_on(s, "plaid")}


class Keys(BaseModel):
    client_id: str | None = Field(default=None, max_length=80)
    secret: SecretStr | None = Field(default=None, max_length=80)  # SecretStr keeps it out of logs and errors
    env: str | None = Field(default=None, max_length=20)


@router.put("/api/settings/plaid")
def put_keys(body: Keys, s: Session = Depends(get_session)):
    _on(s)
    try:
        plaid.save_keys(s, body.client_id, body.secret.get_secret_value() if body.secret else None, body.env)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception:
        log.warning("Plaid keys couldn't be saved")
        raise HTTPException(503, f"The {P['keystore']} could not be written") from None
    return get_status(s)


@router.delete("/api/settings/plaid")
def delete_keys(s: Session = Depends(get_session)):
    plaid.remove_keys()
    return get_status(s)


class LinkStart(BaseModel):
    item_id: str | None = Field(default=None, max_length=80)


@router.post("/api/plaid/link")
def link_start(body: LinkStart, s: Session = Depends(get_session)):
    _on(s)
    try:
        return plaid.start_link(s, body.item_id)
    except plaid.PlaidError as exc:
        raise _fail(exc) from None


@router.post("/api/plaid/link/check")
def link_check(s: Session = Depends(get_session)):
    _on(s)
    try:
        out = plaid.link_status(s)
    except plaid.PlaidError as exc:
        raise _fail(exc) from None
    return {**out, "status": get_status(s)}


@router.delete("/api/plaid/link")
def link_cancel(s: Session = Depends(get_session)):
    plaid.cancel_link(s)
    return get_status(s)


@router.post("/api/plaid/sync")
def sync_now(s: Session = Depends(get_session)):
    _on(s)
    if not plaid.keys_saved():
        raise HTTPException(400, "Save your Plaid client_id and secret first")
    result = plaid.sync_all(s, force=True)
    return {"result": result, "status": get_status(s)}


@router.post("/api/plaid/items/{item_id}/refresh")
def refresh(item_id: str, s: Session = Depends(get_session)):
    _on(s)
    try:
        plaid.refresh_item(s, item_id)
    except plaid.PlaidError as exc:
        raise _fail(exc) from None
    return {"ok": True}


@router.delete("/api/plaid/items/{item_id}")
def remove(item_id: str, keep: bool = True, s: Session = Depends(get_session)):
    _on(s)
    try:
        out = plaid.remove_item(s, item_id, keep_rows=keep)
    except plaid.PlaidError as exc:
        raise _fail(exc) from None
    return {**out, "status": get_status(s)}

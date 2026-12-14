"""Settings → Plugins → Phone access: the guided steps (Tailscale on this computer, signed in, sharing on, phone).

Turning sharing on or off runs `tailscale serve` on this computer, so it needs a recent password or passkey and
must come from the computer itself, never from a phone.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.api.auth import require_recent_auth
from app.config import get_settings
from app.services import remote_access, tailscale

router = APIRouter()


def _local(request: Request) -> bool:
    return not getattr(request.state, "remote", False)


def _status(request: Request) -> dict:
    ts = tailscale.summary()
    port = get_settings().PORT
    on = remote_access.settings()
    serving = tailscale.serving(port) if ts["running"] else False
    if ts["running"]:
        remote_access.detect(force=True)  # pick up a name that just appeared
    return {
        "enabled": on["enabled"],
        "platform": tailscale.platform(),
        "port": port,
        "local": _local(request),
        "tailscale": ts,
        "serving": bool(serving),
        "serve_unknown": serving is None,
        "pending": tailscale.pending(),
        "url": f"https://{ts['name']}/" if ts["name"] else "",
        "downloads": tailscale.DOWNLOADS,
        "remote": remote_access.status(),
    }


@router.get("/api/phone")
async def phone_status(request: Request):
    return await run_in_threadpool(_status, request)


class ServeBody(BaseModel):
    on: bool


@router.post("/api/phone/serve")
async def phone_serve(body: ServeBody, request: Request):
    if not _local(request):
        raise HTTPException(403, "Turn sharing on or off from the computer Coldbook runs on")
    if not remote_access.settings()["enabled"]:
        raise HTTPException(409, "Turn on the Phone access plugin first")
    if body.on:
        require_recent_auth(request)
    port = get_settings().PORT
    try:
        res = await run_in_threadpool(tailscale.serve_on if body.on else tailscale.serve_off, port)
    except FileNotFoundError as e:
        raise HTTPException(400, str(e)) from e
    if res.get("error"):
        raise HTTPException(400, f"Tailscale said: {res['error']}")
    out = await run_in_threadpool(_status, request)
    out["result"] = res
    return out


@router.post("/api/phone/open-tailscale")
async def phone_open_tailscale(request: Request):
    if not _local(request):
        raise HTTPException(403, "Open Tailscale on the computer Coldbook runs on")
    if not await run_in_threadpool(tailscale.open_app):
        raise HTTPException(400, "Couldn't open the Tailscale app. Open it yourself from Applications or the Start menu")
    return {"ok": True}

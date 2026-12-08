"""Login lock endpoints: sign in (password or passkey), lock, step-up, recovery and Security settings."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.config import ROOT
from app.platform_info import P as PLATFORM_WORDS
from app.services import auth

router = APIRouter()
templates = Jinja2Templates(directory=str(ROOT / "app" / "templates"))
templates.env.globals["P"] = PLATFORM_WORDS
templates.env.globals["LEGAL"] = __import__("app.legal", fromlist=["legal"])
templates.env.globals["DEMO"] = __import__("app.demo", fromlist=["demo"])


# ---------------------------------------------------------------- helpers

def token_of(request: Request) -> str | None:
    return request.cookies.get(auth.COOKIE)


def require_recent_auth(request: Request) -> None:
    """Step-up: buys, sends and key changes need a password or passkey within the last 5 minutes."""
    if auth.BYPASS:
        return
    if not auth.recently_confirmed(token_of(request)):
        raise HTTPException(401, "Confirm it's you to continue", headers={"X-Auth": "step-up"})


def _rp(request: Request) -> tuple[str, str]:
    """Passkeys need a domain, so they work at http://localhost (not 127.0.0.1)."""
    host = request.headers.get("host", "")
    name = host.rsplit(":", 1)[0] if not host.startswith("[") else host
    if name != "localhost":
        raise HTTPException(400, f"Passkeys work at http://localhost. Open the app from {PLATFORM_WORDS['launcher']}")
    return "localhost", f"http://{host}"


def _with_cookie(resp: JSONResponse, token: str) -> JSONResponse:
    resp.set_cookie(auth.COOKIE, token, max_age=auth.MAX_SESSION_NO_LOCK, httponly=True, samesite="strict", path="/")
    return resp


def _rate_limited(e: auth.RateLimited) -> HTTPException:
    return HTTPException(429, f"Too many attempts. Try again in {_wait_text(e.wait)}", headers={"Retry-After": str(e.wait)})


def _wait_text(s: int) -> str:
    return f"{s} seconds" if s < 90 else f"{(s + 59) // 60} minutes"


def _safe_next(n: str | None) -> str:
    if not n or not n.startswith("/") or n.startswith("//") or "\\" in n:
        return "/"
    return n


# ---------------------------------------------------------------- page

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str | None = None):
    if auth.session(token_of(request)):
        return RedirectResponse(_safe_next(next), status_code=303)
    from app.api.routes import _asset_version

    return templates.TemplateResponse(request, "login.html", {"v": _asset_version()})


# ---------------------------------------------------------------- public (locked) endpoints

@router.get("/api/auth/status")
def status(request: Request):
    host = request.headers.get("host", "")
    from app import demo

    if demo.OPEN:  # screenshot run on sample data (COLDBOOK_DEMO_OPEN=1): no sign-in, no auto-lock
        return {"setup": True, "signed_in": True, "open": True, "passkeys": 0, "passkey_host": False,
                "retry_after": 0, "recovery": False, "prefs": {**auth.prefs(), "autolock": False}, "confirmed": True}
    signed_in = bool(auth.session(token_of(request)))
    out = {"setup": auth.is_setup(), "signed_in": signed_in, "passkeys": len(auth.passkeys()),
           "passkey_host": host.rsplit(":", 1)[0] == "localhost", "retry_after": auth.retry_after(),
           "recovery": auth.has_recovery()}
    if signed_in:
        out["prefs"] = auth.prefs()
        out["confirmed"] = auth.recently_confirmed(token_of(request))
    return out


class PasswordBody(BaseModel):
    password: str


@router.post("/api/auth/setup")
def setup(body: PasswordBody):
    try:
        token, code = auth.setup(body.password)
    except auth.AuthError as e:
        raise HTTPException(400, str(e)) from e
    return _with_cookie(JSONResponse({"recovery_code": code}), token)


@router.post("/api/auth/login")
def login(body: PasswordBody):
    if not auth.is_setup():
        raise HTTPException(409, "Create a password first")
    try:
        token = auth.login(body.password)
    except auth.RateLimited as e:
        raise _rate_limited(e) from e
    except auth.AuthError as e:
        left = auth.attempts_left()
        wait = auth.retry_after()
        msg = "Wrong password."
        if wait:
            msg += f" Wait {_wait_text(wait)} before trying again."
        elif left <= 2:
            msg += f" {left} more {'try' if left == 1 else 'tries'} before a short wait."
        raise HTTPException(401, msg, headers={"Retry-After": str(wait)} if wait else None) from e
    return _with_cookie(JSONResponse({"ok": True}), token)


class RecoverBody(BaseModel):
    code: str
    password: str


@router.post("/api/auth/recover")
def recover(body: RecoverBody):
    try:
        token, code = auth.recover(body.code, body.password)
    except auth.RateLimited as e:
        raise _rate_limited(e) from e
    except auth.AuthError as e:
        raise HTTPException(400, str(e)) from e
    return _with_cookie(JSONResponse({"recovery_code": code}), token)


class PurposeBody(BaseModel):
    purpose: str = "login"


@router.post("/api/auth/passkey/options")
def passkey_options(body: PurposeBody, request: Request):
    if body.purpose not in ("login", "reauth"):
        raise HTTPException(400, "Unknown purpose")
    if body.purpose == "reauth" and not auth.session(token_of(request)):
        raise HTTPException(401, "Locked", headers={"X-Auth": "locked"})
    rp_id, _ = _rp(request)
    try:
        return JSONResponse(json.loads(auth.authentication_options(rp_id, body.purpose)))
    except auth.AuthError as e:
        raise HTTPException(400, str(e)) from e


class CredentialBody(BaseModel):
    credential: dict
    purpose: str = "login"
    name: str = ""


@router.post("/api/auth/passkey/verify")
def passkey_verify(body: CredentialBody, request: Request):
    rp_id, origin = _rp(request)
    try:
        if body.purpose == "reauth":
            tok = token_of(request)
            if not auth.session(tok):
                raise HTTPException(401, "Locked", headers={"X-Auth": "locked"})
            auth.verify_passkey(body.credential, "reauth", rp_id, origin)
            auth.mark_confirmed(tok)
            return {"ok": True}
        token = auth.passkey_login(body.credential, rp_id, origin)
    except auth.RateLimited as e:
        raise _rate_limited(e) from e
    except auth.AuthError as e:
        raise HTTPException(400, str(e)) from e
    return _with_cookie(JSONResponse({"ok": True}), token)


# ---------------------------------------------------------------- signed-in endpoints

@router.post("/api/auth/lock")
def lock(request: Request):
    auth.end_session(token_of(request))
    resp = JSONResponse({"locked": True})
    resp.delete_cookie(auth.COOKIE, path="/")
    resp.headers["Clear-Site-Data"] = '"cache"'
    return resp


@router.post("/api/auth/ping")
def ping(request: Request):
    tok = token_of(request)
    if tok:
        auth.touch(tok)
    return {"ok": True}


@router.post("/api/auth/reauth")
def reauth(body: PasswordBody, request: Request):
    try:
        ok = auth.check_password(body.password)
    except auth.RateLimited as e:
        raise _rate_limited(e) from e
    if not ok:
        raise HTTPException(400, "Wrong password")
    auth.mark_confirmed(token_of(request))
    return {"ok": True}


def _security() -> dict:
    return {"prefs": auth.prefs(), "idle_choices": list(auth.IDLE_CHOICES), "passkeys": auth.passkeys(),
            "recovery": auth.has_recovery(), "step_up_minutes": auth.STEP_UP_SECONDS // 60}


@router.get("/api/auth/settings")
def security_settings():
    return _security()


class PrefsBody(BaseModel):
    autolock: bool | None = None
    idle_minutes: int | None = None
    lock_on_sleep: bool | None = None


@router.put("/api/auth/settings")
def update_security(body: PrefsBody, request: Request):
    new = body.model_dump(exclude_none=True)
    if auth.weakens(new):
        require_recent_auth(request)
    try:
        auth.set_prefs(**new)
    except auth.AuthError as e:
        raise HTTPException(400, str(e)) from e
    return _security()


@router.post("/api/auth/password", dependencies=[Depends(require_recent_auth)])
def change_password(body: PasswordBody, request: Request):
    try:
        auth.change_password(body.password, keep=token_of(request))
    except auth.AuthError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True}


@router.post("/api/auth/recovery", dependencies=[Depends(require_recent_auth)])
def regenerate_recovery():
    return {"recovery_code": auth.new_recovery_code()}


@router.post("/api/auth/passkey/register/options", dependencies=[Depends(require_recent_auth)])
def register_options(request: Request):
    rp_id, _ = _rp(request)
    return JSONResponse(json.loads(auth.registration_options(rp_id)))


@router.post("/api/auth/passkey/register", dependencies=[Depends(require_recent_auth)])
def register(body: CredentialBody, request: Request):
    rp_id, origin = _rp(request)
    try:
        auth.register_passkey(body.credential, body.name, rp_id, origin)
    except auth.AuthError as e:
        raise HTTPException(400, str(e)) from e
    return _security()


@router.delete("/api/auth/passkey/{cid}", dependencies=[Depends(require_recent_auth)])
def remove_passkey(cid: str):
    if not auth.remove_passkey(cid):
        raise HTTPException(404, "Passkey not found")
    return _security()


# ---------------------------------------------------------------- gate (used by the middleware in main.py)

PUBLIC_PATHS = {"/login", "/manifest.json", "/sw.js", "/favicon.ico", "/api/auth/status", "/api/auth/setup",
                "/api/auth/login", "/api/auth/recover", "/api/auth/passkey/options", "/api/auth/passkey/verify"}
LAUNCHER_ROUTES = {("GET", "/api/server"), ("POST", "/api/server/stop")}


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith("/static/")

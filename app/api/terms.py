"""First-run disclaimer page (/welcome) and its endpoints. The gate itself is in main.py."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from app import legal
from app.api.auth import _safe_next, templates
from app.services import terms

router = APIRouter()

# Reachable before the terms are accepted (the login lock still applies to them).
OPEN_PATHS = {"/welcome", "/api/terms", "/api/terms/accept", "/api/about", "/api/server", "/api/server/stop", "/manifest.json", "/sw.js",
              "/favicon.ico"}


def is_open(path: str) -> bool:
    return path in OPEN_PATHS or path.startswith(("/static/", "/api/auth/", "/login"))


@router.get("/welcome", response_class=HTMLResponse)
def welcome(request: Request, next: str | None = None):
    from app.api.routes import _asset_version

    return templates.TemplateResponse(request, "welcome.html", {
        "v": _asset_version(), "terms": legal.TERMS, "points": legal.ACCEPT_POINTS,
        "version": legal.TERMS_VERSION, "accepted": terms.accepted(), "next": _safe_next(next)})


@router.get("/api/terms")
def get_terms():
    return {**terms.status(), "sections": [{"title": t, "paragraphs": p} for t, p in legal.TERMS],
            "points": legal.ACCEPT_POINTS}


class Accept(BaseModel):
    version: str
    agree: bool


@router.post("/api/terms/accept")
def accept(body: Accept):
    if not body.agree:
        raise HTTPException(400, "Tick every box to continue.")
    if body.version != legal.TERMS_VERSION:
        raise HTTPException(409, "The terms changed while this page was open. Reload and read them again.")
    return terms.accept()


def gate(request: Request):
    """Pages redirect to /welcome and API calls answer 403 (X-Terms: required) until accepted."""
    if terms.accepted() or is_open(request.url.path):
        return None
    path = request.url.path
    if path.startswith(("/api/", "/ui/")) or request.method != "GET":
        from fastapi.responses import JSONResponse

        return JSONResponse({"detail": "Accept the terms on the welcome page first."}, status_code=403,
                            headers={"X-Terms": "required"})
    nxt = path + (f"?{request.url.query}" if request.url.query else "")
    from urllib.parse import quote

    return RedirectResponse("/welcome" + ("" if nxt == "/" else "?next=" + quote(nxt, safe="")), status_code=303)

"""FastAPI entry point. Run with scripts/run.sh (binds 127.0.0.1 only)."""
from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.responses import PlainTextResponse
from starlette.concurrency import run_in_threadpool

from app import scheduler
from app.api.routes import router
from app.api.settings import router as settings_router
from app.api.setup import router as setup_router
from app.api.tax import router as tax_router
from app.api.networth import router as networth_router
from app.api.history import router as history_router
from app.api.performance import router as performance_router
from app.api.real_estate import router as real_estate_router
from app.api.spending import router as spending_router
from app.api.budgets import router as budgets_router
from app.api.ledger import router as ledger_router
from app.api.workbook import router as workbook_router
from app.api.import_wizard import router as import_wizard_router
from app.plugins import router as plugins_router
from app.plugins.copilot_money.api import router as copilot_router
from app.plugins.phone_access.api import router as phone_router
from app.plugins.assistant.api import router as assistant_router
from app.plugins.plaid.api import router as plaid_router
from app.plugins.emergency.api import router as emergency_router
from app.api.properties import router as properties_router
from app.api.trading import router as trading_router
from app.api import server as server_api
from app.api.server import router as server_router
from app.api.assets import router as assets_router
from app.api.data import router as data_router
from app.api.ownership import router as ownership_router
from app.api.auth import router as auth_router
from app.api.demo import router as demo_router
from app.api import terms as terms_api
from app.api.region import router as region_router
from app.api import auth as auth_api
from app.services import auth, region, remote_access
from fastapi.exceptions import RequestValidationError
from app.config import ROOT, get_settings
from app.db import init_db

from logging.handlers import RotatingFileHandler

_fmt = "%(asctime)s %(levelname)s %(name)s: %(message)s"
logging.basicConfig(level=logging.INFO, format=_fmt)
# data/app.log: sync steps and errors for troubleshooting. Never contains keys.
(ROOT / "data").mkdir(exist_ok=True)
_fh = RotatingFileHandler(ROOT / "data" / "app.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")
_fh.setFormatter(logging.Formatter(_fmt))
logging.getLogger().addHandler(_fh)
logging.getLogger("httpx").setLevel(logging.WARNING)  # don't log every address lookup
STATIC = ROOT / "app" / "static"

from app import demo  # noqa: E402

demo.activate()  # demo mode (sample data): keys, network, scheduler and Copilot are blocked before anything runs

CSP = (
    "default-src 'self'; "
    # Alpine evaluates x-* expressions, which needs 'unsafe-eval'. No inline <script>, no remote origins.
    "script-src 'self' 'unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "manifest-src 'self'; "
    "worker-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


def _reset_stale_sync() -> None:
    """A sync can't survive a restart, so a 'running' state found at startup is stale."""
    from sqlmodel import Session, select

    from app.db import get_engine
    from app.models import SyncState

    with Session(get_engine()) as s:
        for st in s.exec(select(SyncState)).all():
            if st.status == "running":
                st.status, st.message = "idle", "Previous sync was interrupted"
                s.add(st)
        s.commit()


@asynccontextmanager
async def lifespan(_: FastAPI):
    t0 = time.perf_counter()
    init_db()
    _reset_stale_sync()
    from app.services.accounts import migrate_keychain_service, migrate_legacy_keychain_item

    if not demo.ACTIVE:  # demo mode never touches the Keychain
        migrate_keychain_service()
        migrate_legacy_keychain_item()
    from app.services import import_wizard

    import_wizard.sweep()  # uploaded files left waiting by the import wizard for over an hour
    auth.ensure_launcher_token()
    from app.services import updater

    updater.sweep()
    auth.start_sleep_watch()
    import threading

    threading.Thread(target=remote_access.detect, name="tailscale-name", daemon=True).start()  # phone access
    scheduler.start()
    logging.getLogger("app.timing").info("Startup took %.1f s", time.perf_counter() - t0)
    yield
    auth.stop_sleep_watch()
    scheduler.stop()
    if server_api.stopping:
        # Stop server and Update now: uvicorn would end with the signal's exit code, which launchd takes for a
        # crash and starts the server again. Everything is closed by now, so end with 0.
        from app.db import get_engine

        get_engine().dispose()
        logging.shutdown()
        os._exit(0)


app = FastAPI(title="Coldbook", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

# Host allow-list (blocks DNS rebinding): localhost / 127.0.0.1, plus this computer's own Tailscale name and any
# names added in Settings → Plugins → Phone access (app/services/remote_access.py). Checked first in security().
BLOCKED_HOST_TEXT = (
    "Invalid host header.\n\nColdbook only opens at localhost on its own computer{extra}.\n"
)


APP_HEADERS = {"coldbook", "crypto-dashboard"}  # X-Requested-With; the old value is accepted until 0.6.0


@app.middleware("http")
async def security(request: Request, call_next):
    host = request.headers.get("host", "")
    client = request.scope.get("client")
    ip = client[0] if client else None
    if remote_access.is_loopback_name(remote_access.split_host(host)):
        allowed, remote, name = True, False, ""
    else:  # may ask the Tailscale app for this computer's name: keep that off the event loop
        allowed, remote, name = await run_in_threadpool(remote_access.check, host, ip, request.headers)
    if not allowed:
        extra = ""
        if name.endswith(".ts.net"):
            extra = (" and at addresses you allow. To open it here, go to Coldbook on that computer, then Settings → "
                     "Plugins → Phone access, and allow " + name)
        return _harden(request, PlainTextResponse(BLOCKED_HOST_TEXT.format(extra=extra), status_code=400))
    if remote:
        # tailscale serve speaks HTTPS to the phone and plain HTTP to us; let URLs the app builds say https.
        request.scope["scheme"] = "http" if request.headers.get("x-forwarded-proto") == "http" else "https"
    request.state.remote = remote
    # Cross-site request guard: state-changing requests must come from our own page.
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        same_origin = origin == f"{request.scope['scheme']}://{host}" if origin else False
        has_app_header = "hx-request" in request.headers or request.headers.get("x-requested-with") in APP_HEADERS
        if not (has_app_header and (origin is None or same_origin)):
            return JSONResponse({"detail": "Forbidden"}, status_code=403)
    if (blocked := _gate(request)) is not None:
        return _harden(request, blocked)
    if (blocked := demo.gate(request)) is not None:  # demo mode: no trading, sending, syncing or key changes
        return _harden(request, blocked)
    if not demo.ACTIVE and (blocked := terms_api.gate(request)) is not None:  # first-run disclaimer (app/legal.py)
        return _harden(request, blocked)
    if (blocked := region.gate(request)) is not None:  # parts switched off in your country (Coinbase and Taxes in Canada)
        return _harden(request, blocked)
    t0 = time.perf_counter()
    response = await call_next(request)
    took = time.perf_counter() - t0
    if took > 0.4:  # slow requests are logged so a slow window can be traced to one call
        logging.getLogger("app.timing").info("Slow request %s %s took %.1f s", request.method, request.url.path, took)
    return _harden(request, response)


def _gate(request: Request):
    """Login lock: every route needs a signed-in session except the login page, its endpoints and
    static files. Returns a response to send instead, or None to let the request through."""
    if auth.BYPASS or demo.OPEN:  # OPEN: a screenshot run on sample data only (COLDBOOK_DEMO=1 COLDBOOK_DEMO_OPEN=1)
        return None
    path, method = request.url.path, request.method
    host = (request.url.hostname or "").strip("[]")
    # Passkeys only work on a domain, so pages always open at localhost (cookies are per host too).
    # Static files stay put: launchers check /manifest.json at 127.0.0.1, and on Windows a redirect to
    # localhost tries ::1 first, where nothing listens, which outlasts the launcher's 1 s check.
    if (host in ("127.0.0.1", "::1") and method == "GET" and not path.startswith(("/api/", "/ui/", "/static/"))
            and path not in ("/manifest.json", "/sw.js", "/favicon.ico")):
        port = request.url.port or get_settings().PORT
        q = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"http://localhost:{port}{path}{q}", status_code=307)
    if auth_api.is_public(path):
        return None
    if (method, path) in auth_api.LAUNCHER_ROUTES and auth.launcher_ok(request.headers.get(auth.LAUNCHER_HEADER)):
        return None
    token = request.cookies.get(auth.COOKIE)
    if not auth.session(token):
        if path.startswith(("/api/", "/ui/")) or method != "GET":
            resp = JSONResponse({"detail": "Locked"}, status_code=401, headers={"X-Auth": "locked"})
            if token:
                resp.delete_cookie(auth.COOKIE, path="/")
            return resp
        nxt = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/login" + ("" if nxt == "/" else "?next=" + quote(nxt, safe="")), status_code=303)
    # Activity keeps an auto-locking session open; background polling (API GETs) doesn't.
    if method != "GET" or not path.startswith(("/api/", "/ui/")):
        auth.touch(token)
    return None


def _harden(request: Request, response):
    response.headers["Content-Security-Policy"] = CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    if not request.url.path.startswith("/static/"):
        # Nothing with your figures is kept in the browser's cache (or its back/forward cache).
        response.headers["Cache-Control"] = "no-store"
    return response


app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.include_router(auth_router)
app.include_router(terms_api.router)
app.include_router(router)
app.include_router(settings_router)
app.include_router(tax_router)
app.include_router(networth_router)
app.include_router(history_router)
app.include_router(performance_router)
app.include_router(real_estate_router)
app.include_router(spending_router)
app.include_router(budgets_router)
app.include_router(ledger_router)
app.include_router(workbook_router)
app.include_router(import_wizard_router)  # any spreadsheet, through a mapping; the AI helper refuses until its plugin is on
app.include_router(plugins_router)
app.include_router(copilot_router)  # Copilot Money plugin: its endpoints refuse until the plugin is on
app.include_router(phone_router)  # Phone access plugin: Tailscale status and sharing on/off
app.include_router(plaid_router)  # Plaid plugin: its endpoints refuse until the plugin is on
app.include_router(assistant_router)  # Ask Coldbook plugin: its endpoints refuse until the plugin is on
app.include_router(emergency_router)  # Emergency packet plugin: its endpoints refuse until the plugin is on
app.include_router(properties_router)
app.include_router(server_router)
app.include_router(assets_router)
app.include_router(trading_router)
app.include_router(data_router)
app.include_router(ownership_router)
app.include_router(demo_router)
app.include_router(region_router)
app.include_router(setup_router)  # the setup guide (/setup) for a new install


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError):
    # FastAPI's default echoes the submitted values back; never do that for key fields.
    fields = sorted({".".join(str(p) for p in e.get("loc", [])[1:]) for e in exc.errors()})
    return JSONResponse({"detail": "Please check: " + ", ".join(fields)}, status_code=422)


@app.exception_handler(Exception)
async def _unexpected_error(request: Request, exc: Exception):
    # Unexpected errors go to data/app.log (with the traceback) so they can be diagnosed later.
    logging.getLogger("app").exception("Unexpected error on %s %s", request.method, request.url.path)
    return JSONResponse({"detail": "Something went wrong. Details are in data/app.log"}, status_code=500)


@app.get("/manifest.json", include_in_schema=False)
def manifest():
    return FileResponse(STATIC / "manifest.json", media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    # Served from the root so its scope covers the whole app.
    return FileResponse(STATIC / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC / "icons" / "icon.svg", media_type="image/svg+xml")


if __name__ == "__main__":
    import uvicorn

    s = get_settings()  # HOST is validated to be loopback-only
    uvicorn.run("app.main:app", host=s.HOST, port=s.PORT, proxy_headers=False)

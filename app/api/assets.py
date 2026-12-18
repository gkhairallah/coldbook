"""Manual accounts (e.g. a pension) and the precious metals inventory."""
from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlmodel import Session

from app.api.auth import require_recent_auth, token_of
from app.db import get_session
from app.models import ManualAccount, MetalItem
from app.services import auth as auth_service
from app.services import manual_assets as ma
from app.services import metal_locations as locs

router = APIRouter()
STEP_UP = Depends(require_recent_auth)  # confirm with password or passkey within 5 minutes


def _demo() -> bool:
    from app import demo

    return demo.ACTIVE


def _confirm_to_see_names(request: Request) -> None:
    """Showing location names needs a password or passkey typed just for this, every time: a recent sign-in or a
    confirmation given for something else doesn't count. Demo mode's names are made up and demo mode has no
    password, so it shows them directly (every change to them is blocked there anyway)."""
    if _demo() or auth_service.BYPASS:
        return
    tok = token_of(request)
    if not auth_service.take_fresh_confirmation(tok):
        raise HTTPException(401, "Confirm it's you to see location names", headers={"X-Auth": "step-up"})
    auth_service.open_names(tok, NAMES_SECONDS)


def _names_shown(request: Request) -> bool:
    return _demo() or auth_service.BYPASS or auth_service.names_open(token_of(request))


def _names_if_open(request: Request, s: Session) -> dict | None:
    """Names go back with a location change only while they are already shown on this screen."""
    if _names_shown(request):
        return _reveal(s)
    return None


NAMES_SECONDS = 5 * 60


def _prices():
    from app.api.routes import _prices as p

    return p


# ---- manual accounts ------------------------------------------------------


class ManualIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    category: str | None = None
    balance: float | None = None
    as_of: date | None = None
    remind_days: int | None = Field(default=None, ge=0, le=3660)
    counted: bool | None = None
    notes: str | None = Field(default=None, max_length=500)


@router.get("/api/manual-accounts")
def list_manual(s: Session = Depends(get_session)):
    return {"accounts": ma.manual_accounts(s), "categories": list(ma.MANUAL_CATEGORIES)}


@router.post("/api/manual-accounts")
def add_manual(body: ManualIn, s: Session = Depends(get_session)):
    if body.balance is None:
        raise HTTPException(400, "Enter the balance")
    try:
        a = ma.save_manual(s, ManualAccount(name=""), body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return ma.manual_view(s, a)


@router.put("/api/manual-accounts/{aid}")
def edit_manual(aid: int, body: ManualIn, s: Session = Depends(get_session)):
    a = s.get(ManualAccount, aid)
    if not a:
        raise HTTPException(404, "Account not found")
    try:
        a = ma.save_manual(s, a, body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return ma.manual_view(s, a)


@router.delete("/api/manual-accounts/{aid}")
def remove_manual(aid: int, s: Session = Depends(get_session)):
    a = s.get(ManualAccount, aid)
    if not a:
        raise HTTPException(404, "Account not found")
    ma.delete_manual(s, a)
    return {"ok": True}


# ---- precious metals ------------------------------------------------------


class MetalIn(BaseModel):
    metal: str | None = None
    product: str | None = Field(default=None, max_length=120)
    form: str | None = None
    quantity: float | None = Field(default=None, gt=0)
    weight: float | None = Field(default=None, gt=0)
    weight_unit: str | None = None
    purity: float | None = Field(default=None, gt=0, le=1)
    premium_pct: float | None = Field(default=None, ge=-50, le=10000)
    purchase_date: date | None = None
    cost_usd: float | None = Field(default=None, ge=0)
    location: str | None = Field(default=None, max_length=20)
    notes: str | None = Field(default=None, max_length=500)
    issue: str | None = Field(default=None, max_length=16)
    grader: str | None = Field(default=None, max_length=12)
    grade: str | None = Field(default=None, max_length=12)
    serial: str | None = Field(default=None, max_length=40)
    tag: str | None = Field(default=None, max_length=20)
    market_usd: float | None = Field(default=None, ge=0)
    market_as_of: date | None = None
    market_source: str | None = Field(default=None, max_length=80)
    ref_invoice: str | None = Field(default=None, max_length=80)
    ref_line: int | None = Field(default=None, ge=1)
    ref_label: str | None = Field(default=None, max_length=80)
    ref_price_usd: float | None = Field(default=None, ge=0)
    ref_match: str | None = Field(default=None, max_length=12)
    pcgs_no: str | None = Field(default=None, max_length=12)


@router.get("/api/metals")
def metals(s: Session = Depends(get_session)):
    return ma.metals_view(s, _prices())


@router.post("/api/metals/items")
def add_metal(body: MetalIn, s: Session = Depends(get_session)):
    try:
        ma.save_metal(s, MetalItem(), body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return ma.metals_view(s, _prices())


@router.put("/api/metals/items/{mid}")
def edit_metal(mid: int, body: MetalIn, s: Session = Depends(get_session)):
    m = s.get(MetalItem, mid)
    if not m:
        raise HTTPException(404, "Item not found")
    try:
        ma.save_metal(s, m, body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return ma.metals_view(s, _prices())


@router.delete("/api/metals/items/{mid}")
def remove_metal(mid: int, s: Session = Depends(get_session)):
    m = s.get(MetalItem, mid)
    if not m:
        raise HTTPException(404, "Item not found")
    s.delete(m)
    s.commit()
    return ma.metals_view(s, _prices())


@router.post("/api/metals/refresh")
def refresh_metals(s: Session = Depends(get_session)):
    ma.refresh_spot(s, _prices())
    return ma.metals_view(s, _prices())


class MetalSettings(BaseModel):
    manual_prices: dict[str, float | None] | None = None
    counted_today: bool = False


@router.put("/api/metals/settings")
def metals_settings(body: MetalSettings, s: Session = Depends(get_session)):
    import json

    if body.manual_prices is not None:
        mp = {k: v for k, v in body.manual_prices.items() if k in ma.METALS and v and v > 0}
        ma._kv_set(s, "metals:manual_prices", json.dumps(mp))
    if body.counted_today:
        ma._kv_set(s, "metals:last_counted", datetime.now().date().isoformat())
    s.commit()
    return ma.metals_view(s, _prices())


@router.get("/metals/print", response_class=HTMLResponse)
def metals_print(request: Request, names: bool = False, s: Session = Depends(get_session)):
    """The count sheet. Location codes only, unless `names=1` while the names are shown on screen (after a
    password or passkey confirmation just for them)."""
    from app.api.routes import _asset_version, templates

    v = ma.metals_view(s, _prices())
    where = {}
    if names:
        if not _names_shown(request):
            raise HTTPException(403, "Show the location names first (Settings → Precious metals → Locations)")
        where = _reveal(s)
    return templates.TemplateResponse(request, "metals_print.html", {"m": v, "today": datetime.now().date(),
                                                                     "names": where, "v": _asset_version()})


# ---- metals CSV -----------------------------------------------------------


# ---- PCGS price guide (market estimates for graded coins) ---------------------


class TokenIn(BaseModel):
    token: str = Field(max_length=4000)


@router.put("/api/metals/pcgs/token", dependencies=[STEP_UP])
def pcgs_token(body: TokenIn, s: Session = Depends(get_session)):
    from app.services import metals_pcgs
    from app.services.accounts import KeychainUnavailable

    try:
        metals_pcgs.set_token(body.token)
    except (ValueError, KeychainUnavailable) as exc:
        raise HTTPException(400, str(exc)) from None
    return metals_pcgs.status(s)


@router.delete("/api/metals/pcgs/token", dependencies=[STEP_UP])
def pcgs_token_remove(s: Session = Depends(get_session)):
    from app.services import metals_pcgs

    metals_pcgs.clear_token()
    return metals_pcgs.status(s)


@router.post("/api/metals/items/{mid}/pcgs")
def pcgs_lookup(mid: int, s: Session = Depends(get_session)):
    from app.services import metals_pcgs

    try:
        found = metals_pcgs.lookup_one(s, mid)
    except LookupError:
        raise HTTPException(404, "Item not found") from None
    except (ValueError, metals_pcgs.PcgsError) as exc:
        raise HTTPException(400, str(exc)) from None
    return {**ma.metals_view(s, _prices()), "found": found}


@router.post("/api/metals/pcgs/update")
def pcgs_update_all(s: Session = Depends(get_session)):
    from app.services import metals_pcgs

    result = metals_pcgs.update_all(s)
    return {**ma.metals_view(s, _prices()), "result": result}


# ---- invoice documents (stored inside the database) ---------------------------


@router.post("/api/metals/docs")
async def doc_add(request: Request, invoice: str, filename: str | None = None, s: Session = Depends(get_session)):
    from app.services import metal_docs

    size = request.headers.get("content-length")
    if size and size.isdigit() and int(size) > metal_docs.MAX_BYTES + 1024:
        raise HTTPException(413, f"Files up to {metal_docs.MAX_BYTES // (1024 * 1024)} MB")
    data = await request.body()
    try:
        metal_docs.add(s, invoice, filename, data)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return ma.metals_view(s, _prices())


@router.get("/api/metals/docs/{doc_id}")
def doc_open(doc_id: int, download: bool = False, s: Session = Depends(get_session)):
    from urllib.parse import quote

    from app.services import metal_docs

    try:
        d = metal_docs.get(s, doc_id)
    except LookupError:
        raise HTTPException(404, "Document not found") from None
    how = "attachment" if download else "inline"
    return Response(d.data, media_type=d.mime, headers={
        "Content-Disposition": f"{how}; filename*=UTF-8''{quote(d.filename)}"})


@router.delete("/api/metals/docs/{doc_id}", dependencies=[STEP_UP])
def doc_delete(doc_id: int, s: Session = Depends(get_session)):
    from app.services import metal_docs

    try:
        metal_docs.delete(s, doc_id)
    except LookupError:
        raise HTTPException(404, "Document not found") from None
    return ma.metals_view(s, _prices())


@router.get("/api/metals/export.csv")
def metals_export(s: Session = Depends(get_session)):
    from app.services import metals_csv

    name = f"coldbook-metals-{datetime.now().date().isoformat()}.csv"
    return Response(metals_csv.export_csv(s), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


class ImportIn(BaseModel):
    text: str = Field(max_length=2_000_000)


@router.post("/api/metals/import/preview")
def metals_import_preview(body: ImportIn, s: Session = Depends(get_session)):
    from app.services import metals_csv

    try:
        return metals_csv.public(metals_csv.preview(s, body.text))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/api/metals/import")
def metals_import(body: ImportIn, s: Session = Depends(get_session)):
    from app.services import metals_csv

    try:
        out = metals_csv.commit(s, body.text)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {**out, "metals": ma.metals_view(s, _prices())}


# ---- location codes (names in the OS keychain, shown only after step-up) ----


def _reveal(s: Session) -> dict:
    from app.services.accounts import KeychainUnavailable

    try:
        return locs.reveal(s)
    except KeychainUnavailable as exc:
        raise HTTPException(503, str(exc)) from None


@router.get("/api/metals/locations")
def locations_list(s: Session = Depends(get_session)):
    return locs.summary(s)


@router.post("/api/metals/locations/reveal", dependencies=[Depends(_confirm_to_see_names)])
def locations_reveal(s: Session = Depends(get_session)):
    return {"names": _reveal(s), "seconds": NAMES_SECONDS}


@router.post("/api/metals/locations/hide")
def locations_hide(request: Request):
    auth_service.close_names(token_of(request))
    return {"ok": True}


class LocationIn(BaseModel):
    code: str | None = Field(default=None, max_length=8)
    name: str | None = Field(default=None, max_length=locs.NAME_MAX)


def _loc_call(fn, *a):
    from app.services.accounts import KeychainUnavailable

    try:
        return fn(*a)
    except LookupError as exc:
        raise HTTPException(404, str(exc).strip("'\"")) from None
    except (ValueError, KeychainUnavailable) as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/api/metals/locations", dependencies=[STEP_UP])
def locations_add(request: Request, body: LocationIn, s: Session = Depends(get_session)):
    _loc_call(locs.add, s, body.code or "", body.name or "")
    return {**locs.summary(s), "names": _names_if_open(request, s)}


@router.put("/api/metals/locations/{code}", dependencies=[STEP_UP])
def locations_edit(request: Request, code: str, body: LocationIn, s: Session = Depends(get_session)):
    _loc_call(locs.update, s, code, body.name, body.code)
    return {**locs.summary(s), "names": _names_if_open(request, s)}


@router.delete("/api/metals/locations/{code}", dependencies=[STEP_UP])
def locations_delete(request: Request, code: str, s: Session = Depends(get_session)):
    _loc_call(locs.delete, s, code)
    return {**locs.summary(s), "names": _names_if_open(request, s)}


@router.post("/api/metals/locations/convert", dependencies=[STEP_UP])
def locations_convert(request: Request, s: Session = Depends(get_session)):
    made = _loc_call(locs.convert_plain, s)
    return {**locs.summary(s), "names": _names_if_open(request, s), "converted": made}

"""Tax pages and API: cost basis by tax year, your basis entries, lot method, CSV imports, CPA export."""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from app.api.routes import _asset_version, _prices, templates
from app.db import get_session
from app.models import CoinbaseTx, ManualBasis, Setting, TaxImport, TaxImportFile, Transaction
import uuid

from app.services import tax as taxsvc
from app.services.tax import build_engine, load_elections, tz_of, utc
from app.services import tax_import as taximp
from app.services.tax_import import ImportError_, parse, save
from app.services.tax_report import current_lots, export_name, export_zip, needs_input, report

log = logging.getLogger(__name__)
router = APIRouter()


def _prices_for(s: Session) -> dict[str, float]:
    codes = {c.upper() for c in s.exec(select(CoinbaseTx.currency).distinct()).all()}
    codes |= set(s.exec(select(Transaction.asset).distinct()).all())
    codes |= {c.upper() for c in s.exec(select(TaxImport.asset).distinct()).all()}
    out = {}
    for c in codes:
        try:
            px = _prices.usd_of(c)
        except Exception:  # pragma: no cover - price outage must never break tax pages
            px = None
        if px:
            out[c] = px
    return out


def _year_or_400(year: int) -> int:
    if not 2009 <= year <= 2100:
        raise HTTPException(400, "Pick a tax year between 2009 and 2100")
    return year


@router.get("/tax", response_class=HTMLResponse)
def tax_page(request: Request):
    return templates.TemplateResponse(request, "tax.html", {"v": _asset_version()})


def _owner(entity: str | None) -> str | None:
    return entity if entity and entity != "all" else None


@router.get("/api/tax/report/{year}")
def tax_report(year: int, entity: str | None = None, s: Session = Depends(get_session)):
    rep = report(s, _year_or_400(year), _prices_for(s), _owner(entity))
    eng = build_engine(s).run()
    rep["needs_input"] = needs_input(s, eng, tz_of(s), rep["entity"])
    return _jsonable(rep)


@router.get("/api/tax/holdings")
def tax_holdings(entity: str | None = None, s: Session = Depends(get_session)):
    prices = _prices_for(s)
    return _jsonable({**current_lots(s, prices, _owner(entity)), "prices_complete": bool(prices)})


def _report_html(request: Request | None, rep: dict) -> str:
    return templates.get_template("tax_report.html").render({"r": rep, "request": request})


@router.get("/tax/report/{year}", response_class=HTMLResponse)
def tax_report_page(year: int, request: Request, entity: str | None = None, s: Session = Depends(get_session)):
    rep = report(s, _year_or_400(year), _prices_for(s), _owner(entity))
    rep["needs_input"] = needs_input(s, build_engine(s).run(), tz_of(s), rep["entity"])
    return HTMLResponse(_report_html(request, rep))


@router.get("/api/tax/export/{year}")
def tax_export(year: int, entity: str | None = None, s: Session = Depends(get_session)):
    rep = report(s, _year_or_400(year), _prices_for(s), _owner(entity))
    rep["needs_input"] = needs_input(s, build_engine(s).run(), tz_of(s), rep["entity"])
    body = export_zip(rep, _report_html(None, rep))
    return Response(body, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{export_name(rep)}.zip"'})


# -- owners (taxes by entity) -------------------------------------------------


class OwnerRuleIn(BaseModel):
    entity: str = Field(min_length=1, max_length=80)
    asset: str | None = Field(default=None, max_length=20)
    wallet: str | None = Field(default=None, max_length=80)
    start: date | None = None
    end: date | None = None
    note: str | None = Field(default=None, max_length=200)


class OwnerTagIn(BaseModel):
    key: str = Field(min_length=3, max_length=200)
    entity: str | None = Field(default=None, max_length=80)


def _save_setting(s: Session, key: str, value) -> None:
    row = s.get(Setting, key) or Setting(key=key, value="")
    row.value = json.dumps(value)
    s.add(row)
    s.commit()


@router.get("/api/tax/owners")
def tax_owners(s: Session = Depends(get_session)):
    """Who each part of the history belongs to: the automatic sources, your rules and one-off changes."""
    eng = build_engine(s)
    tz = tz_of(s)
    names = taxsvc.owner_names(s)
    counts: dict[str, int] = {}
    for e in eng.events:
        counts[e.entity] = counts.get(e.entity, 0) + 1
    rules = []
    for r in taxsvc.owner_rules(s):
        n = sum(1 for e in eng.events if not e.fixed and taxsvc.rule_matches(r, e, tz))
        rules.append({**r, "owner": names.get(r.get("entity"), "(removed owner)"), "matches": n,
                      "active": r.get("entity") in names})
    default = taxsvc.default_owner(s)
    before = taxsvc.primary_before(s)
    if before:
        before = {**before, "name": names.get(before["entity"], "(removed owner)"),
                  "active": before["entity"] in names}
    return {"owners": [{"id": k, "name": v, "events": counts.get(k, 0)} for k, v in names.items()
                       if k != taxsvc.OTHER or counts.get(k)],
            "default": default, "default_name": names.get(default), "rules": rules, "primary_before": before,
            "tags": [{"key": k, "entity": v, "owner": names.get(v, "")} for k, v in taxsvc.owner_tags(s).items()],
            "assets": sorted({e.asset for e in eng.events}), "wallets": sorted({e.wallet for e in eng.events})}


class PrimaryBeforeIn(BaseModel):
    entity: str | None = Field(default=None, max_length=80)  # None clears it
    until: date | None = None


@router.put("/api/tax/owners/primary-before")
def set_primary_before(body: PrimaryBeforeIn, s: Session = Depends(get_session)):
    """Coinbase Primary changed hands: up to `until` (included) it belonged to `entity`."""
    if body.entity is None:
        row = s.get(Setting, taxsvc.PRIMARY_BEFORE_KEY)
        if row:
            s.delete(row)
            s.commit()
        return tax_owners(s)
    if body.entity not in taxsvc.owner_names(s) or body.entity == taxsvc.OTHER:
        raise HTTPException(400, "Pick Personal or one of your businesses")
    if body.until is None:
        raise HTTPException(400, "Pick the last day it belonged to them")
    if body.entity == taxsvc.default_owner(s):
        raise HTTPException(400, "That's who owns Primary now. Change Primary's owner in Settings → Ownership "
                                 "first, then say who owned it before.")
    _save_setting(s, taxsvc.PRIMARY_BEFORE_KEY, {"entity": body.entity, "until": body.until.isoformat()})
    log.info("Coinbase Primary earlier owner set")
    return tax_owners(s)


@router.post("/api/tax/owners/rules")
def add_owner_rule(body: OwnerRuleIn, s: Session = Depends(get_session)):
    if body.entity not in taxsvc.owner_names(s) or body.entity == taxsvc.OTHER:
        raise HTTPException(400, "Pick Personal or one of your businesses")
    if body.start and body.end and body.end < body.start:
        raise HTTPException(400, "The end date is before the start date")
    rules = taxsvc.owner_rules(s)
    rules.append({"id": uuid.uuid4().hex[:10], "entity": body.entity, "asset": (body.asset or "").upper() or None,
                  "wallet": body.wallet or None, "start": body.start.isoformat() if body.start else None,
                  "end": body.end.isoformat() if body.end else None, "note": (body.note or "").strip() or None})
    _save_setting(s, taxsvc.RULES_KEY, rules)
    log.info("Tax owner rule added (%d rules)", len(rules))
    return tax_owners(s)


@router.delete("/api/tax/owners/rules/{rule_id}")
def delete_owner_rule(rule_id: str, s: Session = Depends(get_session)):
    rules = taxsvc.owner_rules(s)
    keep = [r for r in rules if r.get("id") != rule_id]
    if len(keep) == len(rules):
        raise HTTPException(404, "Rule not found")
    _save_setting(s, taxsvc.RULES_KEY, keep)
    return tax_owners(s)


@router.put("/api/tax/owners/tags")
def set_owner_tag(body: OwnerTagIn, s: Session = Depends(get_session)):
    """Change the owner of one row (or clear the change with entity null)."""
    tags = taxsvc.owner_tags(s)
    if body.entity is None:
        tags.pop(body.key, None)
    elif body.entity not in taxsvc.owner_names(s) or body.entity == taxsvc.OTHER:
        raise HTTPException(400, "Pick Personal or one of your businesses")
    else:
        tags[body.key] = body.entity
    _save_setting(s, taxsvc.TAGS_KEY, tags)
    return {"ok": True, "tags": len(tags)}



# -- your basis entries ------------------------------------------------------


class BasisIn(BaseModel):
    event_key: str = Field(min_length=3, max_length=200)
    qty: str = Field(min_length=1, max_length=40)
    acquired_on: date
    cost_usd: float = Field(ge=0, le=1e11)
    note: str | None = Field(default=None, max_length=300)


def _basis_fields(body: BasisIn, s: Session):
    from decimal import Decimal, InvalidOperation

    try:
        q = Decimal(body.qty.replace(",", ""))
    except InvalidOperation:
        raise HTTPException(422, "Quantity must be a number")
    if q <= 0:
        raise HTTPException(422, "Quantity must be more than zero")
    return q, datetime.combine(body.acquired_on, time(12), tz_of(s)).astimezone(timezone.utc)


@router.post("/api/tax/basis")
def add_basis(body: BasisIn, s: Session = Depends(get_session)):
    q, acquired = _basis_fields(body, s)
    m = ManualBasis(event_key=body.event_key, qty=str(q), acquired_on=acquired, cost_usd=round(body.cost_usd, 2),
                    note=(body.note or "").strip() or None)
    s.add(m)
    s.commit()
    return {"ok": True, "id": m.id}


@router.put("/api/tax/basis/{entry_id}")
def edit_basis(entry_id: int, body: BasisIn, s: Session = Depends(get_session)):
    m = s.get(ManualBasis, entry_id)
    if not m:
        raise HTTPException(404, "That entry no longer exists")
    q, acquired = _basis_fields(body, s)
    m.qty, m.acquired_on, m.cost_usd = str(q), acquired, round(body.cost_usd, 2)
    m.note = (body.note or "").strip() or None
    s.add(m)
    s.commit()
    return {"ok": True, "id": m.id}


@router.delete("/api/tax/basis/{entry_id}")
def delete_basis(entry_id: int, s: Session = Depends(get_session)):
    m = s.get(ManualBasis, entry_id)
    if m:
        s.delete(m)
        s.commit()
    return {"ok": True}


# -- lot method (standing order) -----------------------------------------------


class MethodIn(BaseModel):
    method: str = Field(pattern="^(FIFO|HIFO)$")


@router.get("/api/tax/method")
def get_method(s: Session = Depends(get_session)):
    el = load_elections(s)
    return {"current": el[-1].method if el else "FIFO",
            "history": [{"method": e.method, "effective": e.effective.isoformat(), "recorded": e.recorded.isoformat()}
                        for e in el]}


@router.post("/api/tax/method")
def set_method(body: MethodIn, s: Session = Depends(get_session)):
    """Records a standing order that applies to sales from now on. It can't be backdated."""
    el = load_elections(s)
    if (el[-1].method if el else "FIFO") == body.method:
        return get_method(s)
    now = datetime.now(timezone.utc)
    items = [{"method": e.method, "effective": e.effective.isoformat(), "recorded": e.recorded.isoformat()} for e in el]
    items.append({"method": body.method, "effective": now.isoformat(), "recorded": now.isoformat()})
    row = s.get(Setting, "tax:elections") or Setting(key="tax:elections", value="[]")
    row.value = json.dumps(items)
    s.add(row)
    s.commit()
    log.info("Lot method standing order recorded: %s from %s", body.method, now.isoformat())
    return get_method(s)


# -- CSV imports ---------------------------------------------------------------


class ImportIn(BaseModel):
    file_name: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=20_000_000)


@router.post("/api/tax/import")
def import_csv(body: ImportIn, s: Session = Depends(get_session)):
    def price_fn(asset, ts):
        try:
            return _prices.historical_usd(s, asset, ts)
        except Exception:
            return None

    logins_before = taximp.known_logins(s)
    try:
        kind, items, skipped = parse(body.text, body.file_name, s, price_fn)
    except ImportError_ as exc:
        raise HTTPException(422, str(exc))
    except (KeyError, ValueError) as exc:
        raise HTTPException(422, f"Couldn't read this file ({exc}).")
    added = save(s, items)
    f = s.get(TaxImportFile, body.file_name) or TaxImportFile(file_name=body.file_name, text="")
    f.text, f.format, f.imported_at = body.text, kind, datetime.now(timezone.utc)
    s.add(f)
    s.commit()
    log.info("Tax import %s: %s, %d new rows, %d already known", body.file_name, kind, added, skipped)
    names = taximp.wallet_names(s)
    new_wallets = sorted({names.get(w, w) for w in taximp.known_logins(s) - logins_before})
    return {"format": kind, "rows": len(items), "added": added, "skipped": skipped,
            "new_wallet": new_wallets[0] if new_wallets else None}


# -- wallets ------------------------------------------------------------------

SOURCE_TEXT = {taxsvc.CB: "Coinbase, synced with your API key", taxsvc.PRO: "Coinbase Pro, from imported files",
               taxsvc.CBB: "Your Coinbase Business account, synced with its own keys",
               taxsvc.LEDGER: "Ledger, synced from your xpubs and addresses"}


@router.get("/api/tax/wallets")
def tax_wallets(s: Session = Depends(get_session)):
    """Every wallet the tax books keep apart, with where its history comes from."""
    eng = build_engine(s)
    logins = taximp.login_wallets(s)
    names = taximp.wallet_names(s)
    firsts = taximp.known_logins(s) | {taxsvc.CB2}
    merged_from: dict[str, list[str]] = {}
    for first, now in names.items():
        merged_from.setdefault(now, []).append(first)
    stats: dict[str, dict] = {}
    for e in eng.events:
        w = stats.setdefault(e.wallet, {"rows": 0, "assets": set(), "first": e.ts, "last": e.ts})
        w["rows"] += 1
        w["assets"].add(e.asset)
        w["first"], w["last"] = min(w["first"], e.ts), max(w["last"], e.ts)
    imported = set(s.exec(select(TaxImport.wallet).distinct()).all())
    out = []
    for name, w in stats.items():
        login = name in logins
        source = SOURCE_TEXT.get(name) or ("Another Coinbase login, from imported statements" if login
                                           else "Imported from your own files")
        out.append({"name": name, "source": source, "rows": w["rows"], "assets": sorted(w["assets"]),
                    "first": utc(w["first"]).date().isoformat(), "last": utc(w["last"]).date().isoformat(),
                    "editable": name in imported and name not in taximp.FIXED, "broker": name in eng.brokers,
                    "was": sorted(merged_from.get(name, []) + ([name] if name in merged_from and name in firsts and name not in names else []),
                                  key=str.casefold)})
    order = {taxsvc.CB: 0, taxsvc.CBB: 1, taxsvc.PRO: 2, taxsvc.LEDGER: 3}
    return sorted(out, key=lambda w: (order.get(w["name"], 4), w["name"].casefold()))


class WalletRenameIn(BaseModel):
    old: str = Field(min_length=1, max_length=80)
    new: str = Field(min_length=1, max_length=80)
    merge: bool = False


@router.post("/api/tax/wallets/rename")
def rename_tax_wallet(body: WalletRenameIn, s: Session = Depends(get_session)):
    try:
        n = taximp.rename_wallet(s, body.old, body.new, merge=body.merge)
    except taximp.WalletError as exc:
        raise HTTPException(400, str(exc))
    log.info("Tax wallet %s (%d rows)", "merged" if body.merge else "renamed", n)
    return {"rows": n, "wallets": tax_wallets(s)}


@router.get("/api/tax/imports")
def list_imports(s: Session = Depends(get_session)):
    files: dict[str, dict] = {}
    for r in s.exec(select(TaxImport)).all():
        f = files.setdefault(r.file_name, {"file_name": r.file_name, "rows": 0, "wallets": set(), "assets": set(),
                                           "first": r.ts, "last": r.ts})
        f["rows"] += 1
        f["wallets"].add(r.wallet)
        f["assets"].add(r.asset)
        f["first"], f["last"] = min(f["first"], r.ts), max(f["last"], r.ts)
    stored = {f.file_name for f in s.exec(select(TaxImportFile)).all()}
    return [{**f, "wallets": sorted(f["wallets"]), "assets": sorted(f["assets"]),
             "first": utc(f["first"]).date().isoformat(), "last": utc(f["last"]).date().isoformat(),
             "has_original": f["file_name"] in stored}
            for f in files.values()]


@router.get("/api/tax/imports/download")
def download_import(name: str, s: Session = Depends(get_session)):
    f = s.get(TaxImportFile, name)
    if not f:
        raise HTTPException(404, "The original file wasn't kept for this import. Drop it again once to keep a copy.")
    safe = "".join(c if c.isalnum() or c in "._- " else "_" for c in f.file_name) or "import.csv"
    return Response(f.text.encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{safe}"'})


class FileIn(BaseModel):
    file_name: str


@router.post("/api/tax/imports/remove")
def remove_import(body: FileIn, s: Session = Depends(get_session)):
    for r in s.exec(select(TaxImport).where(TaxImport.file_name == body.file_name)).all():
        s.delete(r)
    f = s.get(TaxImportFile, body.file_name)
    if f:
        s.delete(f)
    s.commit()
    return {"ok": True}


def _jsonable(x):
    from decimal import Decimal

    if isinstance(x, dict):
        return {k: _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple, set)):
        return [_jsonable(v) for v in x]
    if isinstance(x, Decimal):
        return str(x)
    if isinstance(x, datetime):
        return utc(x).isoformat()
    if isinstance(x, date):
        return x.isoformat()
    return x

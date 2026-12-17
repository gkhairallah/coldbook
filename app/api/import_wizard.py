"""The import wizard of the Accounts page (/api/book/import/...): any spreadsheet, read through a mapping.
The rules are in app/services/import_wizard.py (mapping, checks, reading), app/services/import_guess.py (the
built-in guessing) and app/plugins/ai_import/service.py (the optional AI helper).

    POST   /inspect            the file (raw body, ?name=) -> a token, each sheet's first rows, the guessed mapping
    POST   /preview            {token, recipe} -> what importing would do. Writes nothing.
    POST   /run                {token, recipe, save_as?} -> imports (ImportBatch kind `wizard`; undo as for any import)
    DELETE /{token}            forget the uploaded file
    GET    /recipes            saved mappings;  PUT /recipes/{id} renames one;  DELETE /recipes/{id} removes one
    GET    /ai                 whether the AI helper is on and has a key (never the key)
    POST   /suggest            {token, mask} -> the AI's mapping; ?dry_run=1 returns what would be sent, and sends nothing
    PUT/DELETE /api/settings/ai-import   the AI helper's key (write-only) and model

Demo mode: inspect, preview and cancel work (they touch only the temp folder of uploads, never the database);
importing, saved mappings, the AI helper and its key are blocked like every other write (app/demo.py).
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, SecretStr
from sqlmodel import Session

from app import plugins
from app.api.workbook import FILE
from app.db import get_session
from app.models import ImportRecipe
from app.platform_info import P
from app.plugins.ai_import import service as ai
from app.services import import_guess, workbook
from app.services import import_wizard as iw

log = logging.getLogger(__name__)
router = APIRouter()
B = "/api/book/import"


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except iw.RecipeError as e:
        raise HTTPException(422, str(e)) from None
    except workbook.WorkbookError as e:
        raise HTTPException(400, str(e)) from None


def _book(token: str) -> tuple[iw.Book, dict, bytes]:
    try:
        data, meta = iw.load(token)
    except workbook.WorkbookError as e:
        raise HTTPException(404, str(e)) from None
    return _run(iw.read_book, data, meta.get("name", "file.xlsx")), meta, data


class Mapped(BaseModel):
    token: str = Field(max_length=64)
    recipe: dict
    save_as: str | None = Field(default=None, max_length=80)
    recipe_id: int | None = None  # the saved mapping this one started from (its "last used" is updated)
    accounts: dict[str, int | str] | None = None  # which account each account in the file goes to: id or "new"


def _choices(body: Mapped) -> dict | None:
    if not body.accounts:
        return None
    out: dict = {}
    for k, v in list(body.accounts.items())[:200]:
        if v == "new" or (isinstance(v, int) and v > 0):
            out[str(k)[:200]] = v
        elif isinstance(v, str) and v.isdigit():
            out[str(k)[:200]] = int(v)
    return out


@router.post(B + "/inspect")
def inspect(data: bytes = FILE, name: str = "file.xlsx", s: Session = Depends(get_session)):
    """Read the file, keep it for the next steps, and say what Coldbook makes of it."""
    if len(data) > iw.MAX_BYTES:
        raise HTTPException(413, "This file is too big to read (over 25 MB).")
    bk = _run(iw.read_book, data, name)
    if iw.is_template(data, name, bk):
        return {"template": True, "file_name": bk.name}  # the plain workbook import takes it from here
    guess = import_guess.guess(bk)
    token = iw.store(data, name, {"fingerprint": guess["fingerprint"]})
    return {"template": False, "token": token, "file_name": bk.name, "kind": bk.kind,
            "sheets": [iw.sheet_view(sh) for sh in bk.sheets], "guess": {"recipe": guess["recipe"], "sheets": guess["sheets"]},
            "saved": iw.matching(s, guess["fingerprint"], bk), "low": import_guess.LOW,
            "fields": {k: [{"id": f, "name": iw.FIELD_NAMES[f]} for f in v] for k, v in iw.FIELDS.items()},
            "kinds": [{"id": k, "name": v} for k, v in iw.KIND_NAMES.items()]}


@router.post(B + "/preview")
def preview(body: Mapped, s: Session = Depends(get_session)):
    bk, _, _ = _book(body.token)
    return _run(iw.preview, s, bk, body.recipe, _choices(body))


@router.post(B + "/run")
def run(body: Mapped, s: Session = Depends(get_session)):
    bk, meta, _ = _book(body.token)
    report = _run(iw.run, s, bk, body.recipe, _choices(body))
    saved = None
    if body.save_as and body.save_as.strip():
        saved = iw.recipe_view(_commit(s, _run(iw.save_recipe, s, body.save_as, meta.get("fingerprint", ""), report["recipe"])))
    elif body.recipe_id and (row := s.get(ImportRecipe, body.recipe_id)) is not None:
        row.last_used_at = iw.utcnow()
        _commit(s, row)
    iw.discard(body.token)
    batch = s.get(workbook.ImportBatch, report["batch_id"]) if report.get("batch_id") else None
    return {**report, "batch": workbook.batch_view(batch) if batch else None, "saved": saved}


def _commit(s: Session, row):
    s.add(row)
    s.commit()
    s.refresh(row)
    return row


@router.get(B + "/account-matches")
def list_matches(s: Session = Depends(get_session)):
    """Accounts in bank files that you sent to an account with another name, remembered for the next import."""
    return {"matches": iw.account_matches(s)}


@router.delete(B + "/account-matches")
def forget_match(key: str, s: Session = Depends(get_session)):
    return {"matches": iw.forget_match(s, key)}


@router.get(B + "/recipes")
def list_recipes(s: Session = Depends(get_session)):
    return {"recipes": iw.recipes(s)}


class Name(BaseModel):
    name: str = Field(min_length=1, max_length=80)


@router.put(B + "/recipes/{rid}")
def rename_recipe(rid: int, body: Name, s: Session = Depends(get_session)):
    row = s.get(ImportRecipe, rid)
    if row is None or not body.name.strip():
        raise HTTPException(404 if row is None else 422, "Mapping not found" if row is None else "Give the mapping a name.")
    row.name = body.name.strip()
    _commit(s, row)
    return {"recipes": iw.recipes(s)}


@router.delete(B + "/recipes/{rid}")
def delete_recipe(rid: int, s: Session = Depends(get_session)):
    row = s.get(ImportRecipe, rid)
    if row is None:
        raise HTTPException(404, "Mapping not found")
    s.delete(row)
    s.commit()
    return {"recipes": iw.recipes(s)}


# ---- the optional AI helper ---------------------------------------------------------


@router.get(B + "/ai")
def ai_status(s: Session = Depends(get_session)):
    return ai.status(s)


class Ask(BaseModel):
    token: str = Field(max_length=64)
    mask: bool = True  # replace amounts and names in the sample by placeholders


@router.post(B + "/suggest")
def suggest(body: Ask, dry_run: bool = False, s: Session = Depends(get_session)):
    """The AI's mapping for the file's sample. It is checked like any mapping and only shown; nothing is imported."""
    if not plugins.is_on(s, ai.PLUGIN):
        raise HTTPException(403, "The AI import helper is off. Turn it on in Settings → Plugins.")
    bk, _, _ = _book(body.token)
    try:
        return ai.suggest(s, bk, import_guess.guess(bk), body.mask, dry_run)
    except ai.AiError as e:
        raise HTTPException(e.status, str(e)) from None


@router.delete(B + "/{token}")
def cancel(token: str):
    return {"ok": True, "removed": iw.discard(token)}


class AiSettings(BaseModel):
    api_key: SecretStr | None = Field(default=None, max_length=400)  # SecretStr keeps it out of logs and error output
    model: str | None = Field(default=None, max_length=80)


@router.put("/api/settings/ai-import")
def set_ai(body: AiSettings, s: Session = Depends(get_session)):
    """Save the key (to the Keychain; it never comes back out) and/or the model name."""
    try:
        if body.api_key is not None:
            ai.save_key(body.api_key.get_secret_value())
        if "model" in body.model_fields_set:
            ai.set_model(s, body.model)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception:
        raise HTTPException(503, f"The {P['keystore']} could not be written") from None
    return ai.status(s)


@router.delete("/api/settings/ai-import")
def delete_ai(s: Session = Depends(get_session)):
    ai.remove_key()
    return ai.status(s)

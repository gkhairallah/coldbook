"""Accounts & transactions: the page (/accounts) and its API (/api/book/...).

The rules are in app/services/ledger.py. "Ledger" here is the book of accounts you keep, never the Ledger
hardware wallet; the URLs say "book" so the two can't be mixed up.

A write to a row that belongs to its source (a linked workbook, Copilot Money) answers 423 Locked with a
message that names the source. Demo mode blocks every write under /api/book/ (app/demo.py).
"""
from __future__ import annotations

import datetime as dt
import logging
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from app.api.routes import _asset_version, templates
from app.db import get_session
from app.models import BalancePoint, Category, Holding, LedgerAccount, LedgerTx, LoanTerms, Tag
from app.services import ledger as book
from app.services import loans, looks, ownership, region
from app.services.networth import CATEGORIES

log = logging.getLogger(__name__)
router = APIRouter()
LOCKED = 423


def _run(fn, *args, **kwargs):
    """Service errors as HTTP: Locked -> 423, not found -> 404, a bad value -> 400."""
    try:
        return fn(*args, **kwargs)
    except book.Locked as e:
        raise HTTPException(LOCKED, str(e)) from None
    except book.NotFound as e:
        raise HTTPException(404, str(e)) from None
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


def _get(s: Session, model, rid: int, what: str):
    row = s.get(model, rid)
    if row is None:
        raise HTTPException(404, f"{what} not found")
    return row



def _redraw(s: Session, *account_ids) -> None:
    """After a change that can move an account's past worth: redraw its history (Performance), never failing the
    save itself."""
    from app.services import history
    for aid in dict.fromkeys(a for a in account_ids if a):
        try:
            history.redraw_ledger_account(s, aid)
        except Exception:  # noqa: BLE001
            log.exception("Couldn't redraw the history of account %s", aid)


def _tx_accounts(s: Session, tx) -> list[int]:
    """The transaction's account and, for a transfer, the other side's."""
    other = book._pair(s, tx) if tx.id else None
    return [tx.account_id] + ([other.account_id] if other is not None else [])

@router.get("/accounts", response_class=HTMLResponse)
def accounts_page(request: Request):
    return templates.TemplateResponse(request, "accounts.html", {"v": _asset_version()})


# ---- accounts ---------------------------------------------------------------


class AccountIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    institution: str | None = Field(default=None, max_length=80)
    category: str | None = None
    currency: str | None = Field(default=None, max_length=3)
    balance: float | None = None  # a new account's starting balance (same as opening_balance)
    opening_balance: float | None = None
    opening_date: date | None = None
    counted: bool | None = None
    closed: bool | None = None
    notes: str | None = Field(default=None, max_length=500)
    remind_days: int | None = Field(default=None, ge=0, le=3660)


def _account_data(body: AccountIn) -> dict:
    data = body.model_dump(exclude_unset=True)
    if data.get("balance") is not None and data.get("opening_balance") is None:
        data["opening_balance"] = data["balance"]
    data.pop("balance", None)
    return data


@router.get("/api/book/accounts")
def list_accounts(s: Session = Depends(get_session), view: str = "all"):
    """Every account with its balance, grouped by type. view=mine scales the counted accounts by your share,
    view=ent:<ids> keeps those entities' accounts; accounts outside net worth are always shown in full."""
    sh = ownership.Shares(s, view)
    rows = []
    views = book.accounts(s)
    paid_off = loans.payoffs(s, views)
    for a in views:
        a["paid_off_on"] = paid_off.get(a["id"])
        key = a["own_key"]  # copilot:<id> for an account mirrored from Copilot Money
        a.update(full_value=a["value"], full_balance=a["balance"], **sh.info(key))
        # In this page's totals: what net worth counts from here, plus the Copilot mirrors (net worth counts those
        # as Copilot accounts, with the same share).
        a["in_totals"] = a["in_net_worth"] or (a["counted_via_copilot"] and not a["closed"] and a["currency"] == region.currency())
        if a["in_totals"]:
            f = sh.factor(key)
            if sh.filtering and f == 0:
                continue
            a.update(value=ownership.scale(a["value"], f), balance=ownership.scale(a["balance"], f),
                     value_usd=ownership.scale(a["value_usd"], f))
        rows.append(a)
    groups = []
    for cid in CATEGORIES:
        mine = [a for a in rows if a["category"] == cid and not a["closed"]]
        if mine:
            label, color, liability = CATEGORIES[cid]
            groups.append({"id": cid, "label": label, "color": color, "liability": liability,
                           "total_usd": round(sum(a["value_usd"] for a in mine if a["in_totals"]), 2),
                           "accounts": mine})
    counted = [a for a in rows if a["in_totals"]]
    assets = round(sum(a["value_usd"] for a in counted if a["value_usd"] > 0), 2)
    debts = round(-sum(a["value_usd"] for a in counted if a["value_usd"] < 0), 2)
    return {
        "groups": groups, "closed": [a for a in rows if a["closed"]],
        "accounts": [{"id": a["id"], "name": a["name"], "category": a["category"], "currency": a["currency"],
                      "locked": a["locked"], "closed": a["closed"]} for a in book.accounts(s)],
        "totals": {"assets_usd": assets, "debts_usd": debts, "net_usd": round(assets - debts, 2),
                   "other_currency": sum(1 for a in rows if a["currency"] != region.currency() and not a["closed"]),
                   "not_counted": sum(1 for a in rows if not a["counted"] and not a["closed"])},
        "types": [{"id": c, "label": CATEGORIES[c][0], "liability": CATEGORIES[c][2]} for c in book.ACCOUNT_CATEGORIES],
        "entities": [{"id": ownership.ME, "name": "Personal"}] + [
            {"id": b["id"], "name": b["name"]} for b in ownership.businesses(s)],
        "today": book.today().isoformat(),
    }


@router.post("/api/book/accounts")
def add_account(body: AccountIn, s: Session = Depends(get_session)):
    a = _run(book.save_account, s, None, _account_data(body))
    _redraw(s, a.id)
    return book.account_view(s, a, detail=True)


@router.get("/api/book/accounts/{aid}")
def get_account(aid: int, s: Session = Depends(get_session)):
    return book.account_view(s, _get(s, LedgerAccount, aid, "Account"), detail=True)


@router.put("/api/book/accounts/{aid}")
def edit_account(aid: int, body: AccountIn, s: Session = Depends(get_session)):
    a = _run(book.save_account, s, _get(s, LedgerAccount, aid, "Account"), _account_data(body))
    _redraw(s, a.id)
    return book.account_view(s, a, detail=True)


def _same_name(typed: str | None, name: str) -> bool:
    return " ".join((typed or "").split()).casefold() == " ".join(name.split()).casefold()


@router.delete("/api/book/accounts/{aid}")
def remove_account(aid: int, confirm: str | None = Query(None, max_length=200), s: Session = Depends(get_session)):
    """Deleting takes the account's name in `confirm`, typed by the person, since it removes everything under it."""
    a = _get(s, LedgerAccount, aid, "Account")
    _run(book.ensure_editable, a)
    if not _same_name(confirm, a.name):
        raise HTTPException(400, "Type the account's name to delete it")
    _run(book.delete_account, s, a)
    return {"ok": True}


class BalanceIn(BaseModel):
    balance: float
    date: dt.date | None = None


@router.post("/api/book/accounts/{aid}/balances")
def add_balance(aid: int, body: BalanceIn, s: Session = Depends(get_session)):
    """Record the account's balance on a day (today by default). A second entry for the same day replaces it."""
    a = _get(s, LedgerAccount, aid, "Account")
    _run(book.set_balance, s, a, body.date, body.balance)
    _redraw(s, a.id)
    return book.account_view(s, a, detail=True)


@router.delete("/api/book/balances/{pid}")
def remove_balance(pid: int, s: Session = Depends(get_session)):
    p = _get(s, BalancePoint, pid, "Balance")
    a = _get(s, LedgerAccount, p.account_id, "Account")
    _run(book.delete_balance, s, p)
    _redraw(s, a.id)
    return book.account_view(s, a, detail=True)


class HoldingIn(BaseModel):
    symbol: str | None = Field(default=None, max_length=20)
    name: str | None = Field(default=None, max_length=80)
    quantity: float | None = None
    price: float | None = None
    price_as_of: date | None = None
    cost_basis: float | None = None


@router.post("/api/book/accounts/{aid}/holdings")
def add_holding(aid: int, body: HoldingIn, s: Session = Depends(get_session)):
    a = _get(s, LedgerAccount, aid, "Account")
    _run(book.save_holding, s, a, None, body.model_dump(exclude_unset=True))
    return book.account_view(s, a, detail=True)


@router.put("/api/book/holdings/{hid}")
def edit_holding(hid: int, body: HoldingIn, s: Session = Depends(get_session)):
    h = _get(s, Holding, hid, "Holding")
    a = _get(s, LedgerAccount, h.account_id, "Account")
    _run(book.save_holding, s, a, h, body.model_dump(exclude_unset=True))
    return book.account_view(s, a, detail=True)


@router.delete("/api/book/holdings/{hid}")
def remove_holding(hid: int, s: Session = Depends(get_session)):
    h = _get(s, Holding, hid, "Holding")
    a = _get(s, LedgerAccount, h.account_id, "Account")
    _run(book.delete_holding, s, h)
    return book.account_view(s, a, detail=True)


# ---- a loan's terms and payoff analysis (app/services/loans.py) ---------------


class LoanIn(BaseModel):
    rate_pct: float
    payment: float | None = None  # principal + interest; left out = worked out from the start of the loan
    extra: float | None = None  # principal only
    escrow: float | None = None
    original: float | None = None
    first_payment: date | None = None
    term_months: int | None = None
    compounding: str | None = None
    property_id: int | None = None
    payee: str | None = Field(default=None, max_length=60)


@router.get("/api/book/accounts/{aid}/loan")
def get_loan(aid: int, s: Session = Depends(get_session)):
    return loans.loan_view(s, _get(s, LedgerAccount, aid, "Account"))


@router.put("/api/book/accounts/{aid}/loan")
def save_loan(aid: int, body: LoanIn, s: Session = Depends(get_session)):
    a = _get(s, LedgerAccount, aid, "Account")
    _run(loans.save_terms, s, a, body.model_dump())
    return loans.loan_view(s, a)


@router.delete("/api/book/accounts/{aid}/loan")
def remove_loan(aid: int, s: Session = Depends(get_session)):
    a = _get(s, LedgerAccount, aid, "Account")
    loans.delete_terms(s, a)
    return loans.loan_view(s, a)


@router.get("/api/book/accounts/{aid}/loan/what-if")
def loan_what_if(aid: int, extra: float = Query(0, ge=0, le=1e9), once: float = Query(0, ge=0, le=1e12),
                 s: Session = Depends(get_session)):
    """The payoff with another extra payment a month, or one amount paid now. Saves nothing."""
    a = _get(s, LedgerAccount, aid, "Account")
    t = s.get(LoanTerms, book.own_key(a))
    if t is None:
        raise HTTPException(404, "Add the loan's details first")
    v = book.account_view(s, a)
    since = loans.known_balances(s, a, t, v)[-1][0]
    return {"result": loans.what_if(v["balance"], t, since, extra, once) if v["balance"] > 0 else None}


class OldBalanceIn(BaseModel):
    balance: float
    date: dt.date


@router.post("/api/book/accounts/{aid}/loan/balances")
def add_loan_balance(aid: int, body: OldBalanceIn, s: Session = Depends(get_session)):
    a = _get(s, LedgerAccount, aid, "Account")
    _run(loans.add_balance, s, a, body.date, body.balance)
    return loans.loan_view(s, a)


@router.delete("/api/book/accounts/{aid}/loan/balances/{bid}")
def remove_loan_balance(aid: int, bid: int, s: Session = Depends(get_session)):
    a = _get(s, LedgerAccount, aid, "Account")
    _run(loans.remove_balance, s, a, bid)
    return loans.loan_view(s, a)


# ---- transactions -----------------------------------------------------------


class TxIn(BaseModel):
    account_id: int | None = None
    date: dt.date | None = None
    amount: float | None = None  # negative = money out of the account
    payee: str | None = Field(default=None, max_length=120)
    memo: str | None = Field(default=None, max_length=300)
    category_id: int | None = None
    type: str | None = None  # left out or null: worked out from the category and the sign
    pending: bool | None = None
    tags: list[str] | None = Field(default=None, max_length=20)
    transfer_account_id: int | None = None  # type "transfer": the account on the other side
    to_amount: float | None = None  # what arrived there, when the two accounts use different currencies


@router.get("/api/book/transactions")
def list_transactions(s: Session = Depends(get_session), account_id: list[int] | None = Query(None),
                      start: date | None = None, end: date | None = None, period: str | None = None,
                      category_id: list[int] | None = Query(None), tag: list[str] | None = Query(None),
                      type: str | None = None, q: str | None = None,
                      uncategorized: bool = False, source: str | None = None, limit: int = 50, offset: int = 0):
    """Newest first. `period` (month, last_month, 30d, 90d, ytd, year, all) is a shortcut for start and end.
    Repeat account_id, category_id (0 = no category) or tag to match any of several."""
    if period:
        start, end = book.period(period)
    return book.list_tx(s, account_id=account_id, start=start, end=end, category_id=category_id, tag=tag, type=type,
                        q=q, uncategorized=uncategorized, source=source, limit=limit, offset=offset)


@router.post("/api/book/transactions")
def add_transaction(body: TxIn, s: Session = Depends(get_session)):
    if body.account_id is None:
        raise HTTPException(400, "Choose an account")
    tx = _run(book.save_tx, s, None, body.model_dump(exclude_unset=True))
    _redraw(s, tx.account_id, body.transfer_account_id)
    return book.tx_view(s, tx)


class BulkIn(BaseModel):
    ids: list[int] = Field(max_length=2000)
    action: str  # categorize | add_tag | remove_tag | delete
    category_id: int | None = None
    tag: str | None = Field(default=None, max_length=40)


@router.post("/api/book/transactions/bulk")
def bulk_transactions(body: BulkIn, s: Session = Depends(get_session)):
    """Set a category, add or remove a tag, or delete, for many at once. Locked ones are skipped and counted."""
    touched = set()
    if body.action == "delete":
        for t in s.exec(select(LedgerTx).where(LedgerTx.id.in_(body.ids))).all():
            touched |= set(_tx_accounts(s, t))
    out = _run(book.bulk, s, body.ids, body.action, body.category_id, body.tag)
    _redraw(s, *touched)
    return out


@router.get("/api/book/transactions/{tid}")
def get_transaction(tid: int, s: Session = Depends(get_session)):
    return book.tx_view(s, _get(s, LedgerTx, tid, "Transaction"))


@router.put("/api/book/transactions/{tid}")
def edit_transaction(tid: int, body: TxIn, s: Session = Depends(get_session)):
    tx = _get(s, LedgerTx, tid, "Transaction")
    before = _tx_accounts(s, tx)
    tx = _run(book.save_tx, s, tx, body.model_dump(exclude_unset=True))
    _redraw(s, *before, *_tx_accounts(s, tx))
    return book.tx_view(s, tx)


@router.delete("/api/book/transactions/{tid}")
def remove_transaction(tid: int, s: Session = Depends(get_session)):
    tx = _get(s, LedgerTx, tid, "Transaction")
    before = _tx_accounts(s, tx)
    out = {"ok": True, "deleted": _run(book.delete_tx, s, tx)}
    _redraw(s, *before)
    return out


class OverlayIn(BaseModel):
    note: str | None = Field(default=None, max_length=500)
    tags: list[str] = Field(default_factory=list, max_length=20)


@router.put("/api/book/transactions/{tid}/note")
def annotate_transaction(tid: int, body: OverlayIn, s: Session = Depends(get_session)):
    """Your own note and tags on a locked transaction: the only thing a locked row accepts."""
    tx = _get(s, LedgerTx, tid, "Transaction")
    _run(book.set_overlay, s, tx, body.note, body.tags)
    return book.tx_view(s, tx)


class SplitLineIn(BaseModel):
    category_id: int | None = None
    amount: float
    memo: str | None = Field(default=None, max_length=300)


class SplitIn(BaseModel):
    lines: list[SplitLineIn]


@router.put("/api/book/transactions/{tid}/split")
def split_transaction(tid: int, body: SplitIn, s: Session = Depends(get_session)):
    """Spread the transaction over several categories. The lines must add up to exactly its amount."""
    tx = _get(s, LedgerTx, tid, "Transaction")
    _run(book.set_split, s, tx, [ln.model_dump() for ln in body.lines])
    return book.tx_view(s, tx)


@router.delete("/api/book/transactions/{tid}/split")
def unsplit_transaction(tid: int, s: Session = Depends(get_session)):
    """Back to one category: the lines are removed, the transaction is as it was."""
    tx = _get(s, LedgerTx, tid, "Transaction")
    book.clear_split(s, tx)
    return book.tx_view(s, tx)


# ---- categories, tags, payees -----------------------------------------------


class CategoryIn(BaseModel):
    name: str | None = Field(default=None, max_length=60)
    parent_id: int | None = None
    kind: str | None = None
    archived: bool | None = None
    emoji: str | None = Field(default=None, max_length=32)  # one emoji; "" or null clears it
    color: str | None = Field(default=None, max_length=9)  # "#rrggbb"; "" or null clears it


@router.get("/api/book/categories")
def list_categories(s: Session = Depends(get_session)):
    return {"categories": book.categories(s), "kinds": list(book.CATEGORY_KINDS), "palette": list(looks.PALETTE)}


@router.post("/api/book/categories")
def add_category(body: CategoryIn, s: Session = Depends(get_session)):
    book.ensure_seeded(s)
    c = _run(book.save_category, s, None, body.model_dump(exclude_unset=True))
    return {"id": c.id, "categories": book.categories(s)}


@router.put("/api/book/categories/{cid}")
def edit_category(cid: int, body: CategoryIn, s: Session = Depends(get_session)):
    c = _run(book.save_category, s, _get(s, Category, cid, "Category"), body.model_dump(exclude_unset=True))
    return {"id": c.id, "categories": book.categories(s)}


@router.delete("/api/book/categories/{cid}")
def remove_category(cid: int, s: Session = Depends(get_session), reassign_to: int | None = None):
    """Its transactions move to `reassign_to`, or are left without a category."""
    out = _run(book.delete_category, s, _get(s, Category, cid, "Category"), reassign_to)
    return {**out, "categories": book.categories(s)}


class TagIn(BaseModel):
    name: str | None = Field(default=None, max_length=40)
    color: str | None = Field(default=None, max_length=9)  # "#rrggbb"; "" or null: the palette's, by the name


def _tag_args(body: TagIn) -> dict:
    data = body.model_dump(exclude_unset=True)
    return {"name": data.get("name"), **({"color": data["color"]} if "color" in data else {})}


@router.get("/api/book/tags")
def list_tags(s: Session = Depends(get_session)):
    return {"tags": book.tags(s), "palette": list(looks.PALETTE)}


@router.post("/api/book/tags")
def add_tag(body: TagIn, s: Session = Depends(get_session)):
    if not (body.name or "").strip():
        raise HTTPException(400, "Give the tag a name")
    t = _run(book.save_tag, s, None, **_tag_args(body))
    return {"id": t.id, "name": t.name, "color": t.color, "tags": book.tags(s)}


@router.put("/api/book/tags/{tid}")
def edit_tag(tid: int, body: TagIn, s: Session = Depends(get_session)):
    """Rename or recolor. Your tags on locked transactions follow a new name."""
    t = _run(book.save_tag, s, _get(s, Tag, tid, "Tag"), **_tag_args(body))
    return {"id": t.id, "name": t.name, "color": t.color, "tags": book.tags(s)}


@router.delete("/api/book/tags/{tid}")
def remove_tag(tid: int, s: Session = Depends(get_session)):
    """Removes it from every transaction it is on, your own tags on locked ones included."""
    book.delete_tag(s, _get(s, Tag, tid, "Tag"))
    return {"ok": True, "tags": book.tags(s)}


@router.get("/api/book/payees")
def list_payees(s: Session = Depends(get_session), q: str = ""):
    """Payees that match what was typed, each with the category you last gave it; `suggestion` is the one for
    exactly this payee. A suggestion only: nothing is filled in on the server."""
    return {"payees": book.payees(s, q), "suggestion": book.suggestion(s, q) if q.strip() else None}

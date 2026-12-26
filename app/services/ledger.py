"""Accounts & transactions: the hand-kept book behind the Accounts page (/accounts).

"Ledger" in this module means a book of accounts. It has nothing to do with the Ledger hardware wallet
(app/services/sync.py `ledger_accounts`, refs `ledger:<fingerprint>`). Net worth, history and ownership know an
account from here as kind `ledger`, ref and ownership key `ledger_account:<id>`.

Two ways to use it, and both are first class:
  balances only   an account with a balance you update now and then (BalancePoint), no transactions;
  transactions    every deposit and payment, the balance worked out from them.

Balance of an account on a day (`balance_on`, and today's in `account_view`):
  - the latest BalancePoint on or before the day, plus the transactions dated after that point (up to the day);
  - with no such point: the opening balance plus every transaction up to the day.
  An investment or retirement account with holdings is worth sum(quantity x price) of its priced holdings
  (unpriced ones are left out and reported), plus the cash from the rule above when the account has at least
  one balance point or transaction (otherwise the opening balance is taken to be the holdings themselves).
  Except an account mirrored from Copilot Money: its balance from Copilot already includes its holdings, so the
  holdings are only its breakdown and the rest of the balance is shown as cash.
  Debts (credit, loan) store the amount owed as a positive number; see app/models.py LedgerAccount.

Locking: rows whose `source` is `workbook` or `copilot` belong to that source. Every write path here calls
`ensure_editable` first, which raises `Locked` (the API answers HTTP 423). A locked account also refuses new
transactions, holdings and balances under it. A locked transaction accepts one thing: your own note and tags,
kept apart in TxOverlay under (source, source_ref) so they survive the source being read again.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from datetime import date, datetime, timedelta

from sqlalchemy import and_, case, func, or_, tuple_
from sqlmodel import Session, select

from app.models import (LOCKED_SOURCES, BalancePoint, Category, Holding, LedgerAccount, LedgerTx, LedgerTxTag,
                        PayeeMemory, Setting, Tag, TxOverlay, utcnow)
from app.models import Budget, HoldingDay, TxSplit
from app.services import looks, region
from app.services.networth import CATEGORIES

log = logging.getLogger(__name__)

REF = "ledger_account:"  # snapshot ref and ownership key prefix
ACCOUNT_CATEGORIES = ("cash", "investment", "retirement", "credit", "loan", "other")
HOLDING_CATEGORIES = ("investment", "retirement")
TX_TYPES = ("income", "expense", "transfer", "trade")
CATEGORY_KINDS = ("income", "expense", "transfer")
NOT_SPENDING = ("transfer", "trade")  # left out of the money in / money out totals
SEEDED_KEY = "book:categories_seeded"
STYLED_KEY = "book:categories_styled"  # the starter categories got their emoji and colors (once, see `style_defaults`)
SOURCE_NAMES = {"manual": "you", "import": "a file you imported", "workbook": "your Excel workbook",
                "copilot": "Copilot Money"}
SOURCE_LABELS = {"manual": "Kept by hand", "import": "Imported", "workbook": "Excel workbook",
                 "copilot": "Copilot Money", "plaid": "Plaid"}

# First-use categories: (name, kind, emoji, color, [(child, emoji)]). Seeded once (SEEDED_KEY), so one you delete
# stays deleted. A subcategory takes its parent's color.
DEFAULT_CATEGORIES = [
    ("Income", "income", "💰", "#22c55e", [("Salary", "💼"), ("Interest", "🏦"), ("Dividends", "📈"), ("Other income", "💵")]),
    ("Housing", "expense", "🏠", "#f97316", [("Rent or mortgage", "🔑"), ("Home maintenance", "🛠️")]),
    ("Food", "expense", "🍽️", "#eab308", [("Groceries", "🛒"), ("Restaurants", "🍔")]),
    ("Transport", "expense", "🚗", "#3b82f6", [("Fuel", "⛽"), ("Public transit", "🚌")]),
    ("Utilities", "expense", "💡", "#06b6d4", [("Electricity & gas", "🔌"), ("Internet & phone", "📱")]),
    ("Health", "expense", "🩺", "#ef4444", []),
    ("Insurance", "expense", "🛡️", "#6366f1", []),
    ("Shopping", "expense", "🛍️", "#ec4899", []),
    ("Travel", "expense", "✈️", "#14b8a6", []),
    ("Entertainment", "expense", "🎬", "#8b5cf6", [("Subscriptions", "🔁")]),
    ("Education", "expense", "🎓", "#0ea5e9", []),
    ("Gifts & donations", "expense", "🎁", "#d946ef", []),
    ("Taxes", "expense", "🏛️", "#f59e0b", []),
    ("Fees", "expense", "🧾", "#f43f5e", []),
    ("Transfers", "transfer", "🔄", "#64748b", []),
]


class Locked(Exception):
    """A write to a row that belongs to its source (workbook, Copilot). The API answers 423."""


class NotFound(LookupError):
    pass


def today() -> date:
    return datetime.now().date()  # this computer's local date, like manual accounts and the history


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------

_NOUNS = {LedgerAccount: "account", LedgerTx: "transaction", Category: "category", Holding: "holding",
          BalancePoint: "balance"}


def is_locked(row) -> bool:
    return getattr(row, "source", "manual") in LOCKED_SOURCES


def budgeted_category_ids(s: Session) -> set[int]:
    """Categories that have (or had) a budget, or that a split line uses. A source that cleans up categories it no
    longer has keeps these, as yours, like categories that transactions still use."""
    split = s.exec(select(TxSplit.category_id).where(TxSplit.category_id.is_not(None)).distinct()).all()
    return set(s.exec(select(Budget.category_id).distinct()).all()) | set(split)


def ensure_editable(row, noun: str | None = None) -> None:
    """The one check every write path goes through. Raises Locked for a row its source owns."""
    if row is not None and is_locked(row):
        noun = noun or _NOUNS.get(type(row), "entry")
        raise Locked(f"This {noun} comes from {SOURCE_NAMES.get(row.source, row.source)}. Change it there.")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _money(x, what: str = "amount") -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        raise ValueError(f"Enter the {what} as a number") from None
    if not math.isfinite(v) or abs(v) > 1e13:
        raise ValueError(f"Enter the {what} as a number")
    return round(v, 2)


def _text(x, limit: int) -> str:
    return re.sub(r"\s+", " ", str(x or "")).strip()[:limit]


def normalize_payee(payee: str) -> str:
    """Lower case, no punctuation, no store or reference numbers: "TRADER JOE'S #552" -> "trader joes"."""
    p = re.sub(r"[#*]\s*\d+", " ", (payee or "").casefold())
    p = re.sub(r"[^\w\s]", "", p)
    words = [w for w in p.split() if not (w.isdigit() and len(w) >= 3)]
    return " ".join(words)


def dedupe_hash(account_id: int, day: date, amount: float, payee: str, occurrence: int = 0) -> str:
    """Identifies a transaction by what it says. `occurrence` tells two identical ones on a day apart (0, 1, ...),
    so an import can match the first coffee of the day without swallowing the second."""
    raw = f"{account_id}|{day.isoformat()}|{amount:.2f}|{normalize_payee(payee)}|{occurrence}"
    return hashlib.sha1(raw.encode()).hexdigest()[:24]


def _next_hash(s: Session, tx: LedgerTx) -> str:
    q = select(LedgerTx.dedupe_hash).where(LedgerTx.account_id == tx.account_id, LedgerTx.date == tx.date)
    if tx.id is not None:
        q = q.where(LedgerTx.id != tx.id)
    taken = set(s.exec(q).all())
    n = 0
    while (h := dedupe_hash(tx.account_id, tx.date, tx.amount, tx.payee, n)) in taken:
        n += 1
    return h


def hidden_sources() -> tuple[str, ...]:
    """Sources whose accounts and transactions aren't shown or counted in your country (Copilot Money in Canada).
    Their rows stay in the database, for when you switch back."""
    return () if region.has("copilot") else ("copilot",)


def own_key(a: LedgerAccount) -> str:
    """The account's ownership key (app/services/ownership.py). An account mirrored from Copilot Money keeps the key
    its Copilot account always had (`copilot:<id>`), so a Mine / business share set on it applies here too."""
    if a.source == "copilot" and a.source_ref:
        return f"copilot:{a.source_ref}"
    return f"{REF}{a.id}"


def mirrored(a: LedgerAccount) -> bool:
    """An account mirrored from Copilot Money with its transactions. Net worth already counts it through the
    Copilot plugin (kind `copilot`, ref `copilot:<id>`), so it is never counted again as an account from here."""
    return a.source == "copilot"


def liability(category: str) -> bool:
    return CATEGORIES.get(category, CATEGORIES["other"])[2]


def _sign(a: LedgerAccount) -> float:
    return -1.0 if liability(a.category) else 1.0


def _account(s: Session, aid) -> LedgerAccount:
    a = s.get(LedgerAccount, aid) if aid is not None else None
    if a is None:
        raise NotFound("Account not found")
    return a


# ---------------------------------------------------------------------------
# Balances
# ---------------------------------------------------------------------------


def _cash_on(s: Session, a: LedgerAccount, day: date) -> tuple[float | None, date | None, bool]:
    """(cash as net worth counts it, the day it is known as of, whether a point or transaction backs it).
    The cash is None when the account didn't exist yet on `day`."""
    bp = s.exec(select(BalancePoint).where(BalancePoint.account_id == a.id, BalancePoint.date <= day)
                .order_by(BalancePoint.date.desc()).limit(1)).first()
    q = select(func.coalesce(func.sum(LedgerTx.amount), 0.0), func.count(LedgerTx.id), func.max(LedgerTx.date)) \
        .where(LedgerTx.account_id == a.id, LedgerTx.date <= day)
    if bp is not None:
        q = q.where(LedgerTx.date > bp.date)
    total, n, last = s.exec(q).one()
    if bp is not None:
        return _sign(a) * bp.balance + total, max(bp.date, last) if last else bp.date, True
    if not n and a.opening_date and a.opening_date > day:
        return None, None, False
    known = [d for d in (a.opening_date, last) if d]
    return _sign(a) * a.opening_balance + total, max(known) if known else None, bool(n)


def last_update(s: Session, a: LedgerAccount) -> date | None:
    """The day of the account's latest entered balance (its start when it has none)."""
    d = s.exec(select(func.max(BalancePoint.date)).where(BalancePoint.account_id == a.id)).one()
    return d or a.opening_date


def update_due(s: Session, a: LedgerAccount, day: date | None = None) -> bool:
    """An account with a reminder whose balance is older than its reminder (closed ones never nag)."""
    if not a.remind_days or a.closed or a.id is None:
        return False
    last = last_update(s, a)
    return last is None or ((day or today()) - last).days > a.remind_days


def due_for_update(s: Session) -> list[dict]:
    """{id, name, last} for every account whose balance needs updating (the dashboard's reminder)."""
    out = []
    for a in s.exec(select(LedgerAccount).where(LedgerAccount.remind_days > 0, LedgerAccount.closed == False)  # noqa: E712
                    .order_by(LedgerAccount.id)).all():
        if update_due(s, a):
            last = last_update(s, a)
            out.append({"id": a.id, "name": a.name, "last": last.isoformat() if last else None})
    return out


def move_manual_accounts(s: Session) -> int:
    """Every account kept in Settings → Net worth → Manual accounts (before 0.10.1) becomes an Accounts-page account you keep
    by hand, with its balance history as dated balances, its reminder, its counted switch and notes. Its Mine /
    business share, its history on Performance and a "leave out" there follow it to the new account. Returns how
    many moved."""
    from app.models import ManualAccount, ManualBalance, Snapshot

    olds = list(s.exec(select(ManualAccount).order_by(ManualAccount.id)).all())
    if not olds:
        return 0
    renames: dict[str, str] = {}
    for m in olds:
        hist = list(s.exec(select(ManualBalance).where(ManualBalance.account_id == m.id)
                           .order_by(ManualBalance.as_of, ManualBalance.id)).all())
        points: dict[date, float] = {h.as_of: h.balance for h in hist}  # the last update of a day wins
        if m.as_of is not None:
            points[m.as_of] = m.balance
        cat = m.category if m.category in ACCOUNT_CATEGORIES else "other"
        owed = cat == "loan"
        first = min(points) if points else (m.as_of or today())
        a = LedgerAccount(name=(m.name or "Account")[:80], category=cat, counted=m.counted, notes=m.notes,
                          remind_days=m.remind_days or 0, source="manual", opening_date=first,
                          opening_balance=abs(points[first]) if owed and points else (points[first] if points else 0.0),
                          created_at=m.created_at or utcnow())
        s.add(a)
        s.flush()
        for d, v in sorted(points.items()):
            s.add(BalancePoint(account_id=a.id, date=d, balance=round(abs(v) if owed else v, 2), source="manual"))
        renames[f"manual:{m.id}"] = f"{REF}{a.id}"
        for h in hist:
            s.delete(h)
        s.delete(m)
    for old_ref, new_ref in renames.items():
        # Leftovers of an earlier account that had the same id go first (SQLite can reuse a deleted row's id).
        for r in s.exec(select(Snapshot).where(Snapshot.ref == new_ref)).all():
            s.delete(r)
        s.flush()
        for r in s.exec(select(Snapshot).where(Snapshot.kind == "manual", Snapshot.ref == old_ref)).all():
            r.kind, r.ref = "ledger", new_ref
            s.add(r)
        own = s.get(Setting, f"own:acct:{old_ref}")
        stale = s.get(Setting, f"own:acct:{new_ref}")
        if stale is not None:
            s.delete(stale)
            s.flush()
        if own is not None:
            s.add(Setting(key=f"own:acct:{new_ref}", value=own.value))
            s.delete(own)
    left = s.get(Setting, "perf:left_out")
    if left is not None and renames:
        try:
            refs = json.loads(left.value or "[]")
            left.value = json.dumps([renames.get(r, r) for r in refs])
            s.add(left)
        except ValueError:
            pass
    s.commit()
    log.info("Moved %d manual account(s) to the Accounts page", len(olds))
    return len(olds)


def holdings_of(s: Session, a: LedgerAccount) -> list[Holding]:
    if a.category not in HOLDING_CATEGORIES:
        return []
    return list(s.exec(select(Holding).where(Holding.account_id == a.id).order_by(Holding.symbol, Holding.id)).all())


def balance_on(s: Session, a: LedgerAccount, day: date) -> float | None:
    """The account's worth on `day` in its own currency, debts negative; None before it existed. Holdings are
    valued at the price you last entered (there is no price history)."""
    cash, _, backed = _cash_on(s, a, day)
    hs = holdings_of(s, a)
    if not hs or mirrored(a):  # a Copilot account's balance already includes its holdings
        return None if cash is None else round(cash, 2)
    return round(sum(h.quantity * h.price for h in hs if h.price is not None) + (cash if backed and cash else 0.0), 2)


def holding_view(h: Holding) -> dict:
    value = round(h.quantity * h.price, 2) if h.price is not None else None
    gain = round(value - h.cost_basis, 2) if value is not None and h.cost_basis is not None else None
    return {"id": h.id, "account_id": h.account_id, "symbol": h.symbol, "name": h.name, "quantity": h.quantity,
            "price": h.price, "price_as_of": h.price_as_of.isoformat() if h.price_as_of else None,
            "value": value, "cost_basis": h.cost_basis, "gain": gain,
            "gain_pct": round(gain / h.cost_basis * 100, 2) if gain is not None and h.cost_basis else None,
            "source": h.source, "locked": is_locked(h)}


def account_view(s: Session, a: LedgerAccount, day: date | None = None, detail: bool = False) -> dict:
    """What the page and net worth show for one account. `balance` is as you'd say it (amount owed for a debt),
    `value` is what it adds to net worth (debts negative); both in the account's currency."""
    day = day or today()
    cash, as_of, backed = _cash_on(s, a, day)
    hs = holdings_of(s, a)
    label, color, liab = CATEGORIES.get(a.category, CATEGORIES["other"])
    if hs and mirrored(a):
        # Copilot's balance is the account's worth and already includes the holdings, which are shown as its
        # breakdown; whatever the holdings don't cover is the account's cash.
        hold_value = round(sum(h.quantity * h.price for h in hs if h.price is not None), 2)
        value = round(cash or 0.0, 2)
        cash = round(value - hold_value, 2)
        cash = 0.0 if abs(cash) < 1 else cash  # cents of rounding between Copilot's figures, not cash
    elif hs:
        priced = [h for h in hs if h.price is not None]
        hold_value = round(sum(h.quantity * h.price for h in priced), 2)
        cash = round(cash, 2) if backed and cash is not None else 0.0
        value = round(hold_value + cash, 2)
        dates = [h.price_as_of for h in priced if h.price_as_of]
        as_of = max(dates) if dates else as_of
    else:
        hold_value, value = None, round(cash or 0.0, 2)
        cash = value
    home = a.currency == region.currency()
    out = {
        "id": a.id, "name": a.name, "institution": a.institution, "category": a.category, "category_label": label,
        "color": color, "liability": liab, "currency": a.currency, "balance": round(_sign(a) * value, 2) + 0.0,
        "value": value, "value_usd": value if home else None, "as_of": as_of.isoformat() if as_of else None,
        "counted": a.counted, "closed": a.closed, "own_key": own_key(a),
        # A Copilot mirror is in net worth already, as its Copilot account: counted there, once.
        "in_net_worth": bool(a.counted and not a.closed and home and not mirrored(a)),
        "counted_via_copilot": mirrored(a),
        "notes": a.notes, "source": a.source, "source_label": SOURCE_LABELS.get(a.source, a.source),
        "remind_days": a.remind_days or 0, "update_due": update_due(s, a, day),
        "locked": is_locked(a), "opening_balance": a.opening_balance,
        "opening_date": a.opening_date.isoformat() if a.opening_date else None,
        "can_hold": a.category in HOLDING_CATEGORIES, "has_holdings": bool(hs), "holdings_value": hold_value,
        "cash": cash, "unpriced": [h.symbol for h in hs if h.price is None],
        "transactions": s.exec(select(func.count(LedgerTx.id)).where(LedgerTx.account_id == a.id)).one(),
    }
    if detail:
        pts = s.exec(select(BalancePoint).where(BalancePoint.account_id == a.id)
                     .order_by(BalancePoint.date.desc()).limit(60)).all()
        out["balances"] = [{"id": p.id, "date": p.date.isoformat(), "balance": p.balance, "source": p.source,
                            "locked": is_locked(p)} for p in pts]
        out["holdings"] = [holding_view(h) for h in hs]
        cost = [h.cost_basis for h in hs if h.cost_basis is not None and h.price is not None]
        out["holdings_cost"] = round(sum(cost), 2) if cost else None
    return out


def accounts(s: Session, include_closed: bool = True) -> list[dict]:
    q = select(LedgerAccount).where(LedgerAccount.source.not_in(hidden_sources())).order_by(LedgerAccount.id)
    if not include_closed:
        q = q.where(LedgerAccount.closed == False)  # noqa: E712
    day = today()
    return [account_view(s, a, day) for a in s.exec(q).all()]


def save_account(s: Session, a: LedgerAccount | None, data: dict) -> LedgerAccount:
    new = a is None
    a = a or LedgerAccount(name="", currency=region.currency())
    ensure_editable(a)
    if "name" in data or new:
        a.name = _text(data.get("name"), 80)
    if not a.name:
        raise ValueError("Give the account a name")
    if data.get("category") is not None:
        if data["category"] not in ACCOUNT_CATEGORIES:
            raise ValueError("Choose a type for the account")
        if a.id and data["category"] not in HOLDING_CATEGORIES and a.category in HOLDING_CATEGORIES \
                and s.exec(select(Holding.id).where(Holding.account_id == a.id).limit(1)).first():
            raise ValueError("This account has holdings. Remove them before changing its type.")
        a.category = data["category"]
    if data.get("currency") is not None:
        cur = str(data["currency"]).strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", cur):
            raise ValueError("Use a three-letter currency code, like USD or EUR")
        a.currency = cur
    if "institution" in data:
        a.institution = _text(data["institution"], 80) or None
    if "notes" in data:
        a.notes = _text(data["notes"], 500) or None
    if data.get("opening_balance") is not None:
        a.opening_balance = _money(data["opening_balance"], "balance")
    if "opening_date" in data:
        a.opening_date = data["opening_date"]
    if new and a.opening_date is None:
        a.opening_date = today()
    for k in ("counted", "closed"):
        if data.get(k) is not None:
            setattr(a, k, bool(data[k]))
    if data.get("remind_days") is not None:
        n = int(data["remind_days"])
        if not 0 <= n <= 3660:
            raise ValueError("Choose how often to be reminded")
        a.remind_days = n
    a.updated_at = utcnow()
    s.add(a)
    s.commit()
    s.refresh(a)
    return a


def delete_account(s: Session, a: LedgerAccount) -> None:
    """Removes the account with everything under it. The other side of a transfer stays, as a plain transfer."""
    ensure_editable(a)
    ids = list(s.exec(select(LedgerTx.id).where(LedgerTx.account_id == a.id)).all())
    if ids:
        for other in s.exec(select(LedgerTx).where(LedgerTx.transfer_pair_id.in_(ids),
                                                   LedgerTx.account_id != a.id)).all():
            other.transfer_pair_id = None
            s.add(other)
        for link in s.exec(select(LedgerTxTag).where(LedgerTxTag.tx_id.in_(ids))).all():
            s.delete(link)
        drop_splits(s, ids)
        s.flush()
        for t in s.exec(select(LedgerTx).where(LedgerTx.account_id == a.id)).all():
            s.delete(t)
    for model in (Holding, HoldingDay, BalancePoint):
        for r in s.exec(select(model).where(model.account_id == a.id)).all():
            s.delete(r)
    own = s.get(Setting, f"own:acct:{REF}{a.id}")
    if own:
        s.delete(own)
    from app.services import loans

    loans.forget(s, own_key(a))
    s.flush()
    s.delete(a)
    s.commit()


def set_balance(s: Session, a: LedgerAccount, day: date | None, balance) -> BalancePoint:
    """Record what the account held at the end of `day` (today when left out). One point per day."""
    ensure_editable(a)
    day = day or today()
    if day > today():
        raise ValueError("A balance can't be dated in the future")
    p = s.exec(select(BalancePoint).where(BalancePoint.account_id == a.id, BalancePoint.date == day)).first()
    ensure_editable(p)
    p = p or BalancePoint(account_id=a.id, date=day, balance=0.0)
    p.balance = _money(balance, "balance")
    a.updated_at = utcnow()
    s.add(p)
    s.add(a)
    s.commit()
    s.refresh(p)
    return p


def delete_balance(s: Session, p: BalancePoint) -> None:
    ensure_editable(_account(s, p.account_id))
    ensure_editable(p)
    s.delete(p)
    s.commit()


def save_holding(s: Session, a: LedgerAccount, h: Holding | None, data: dict) -> Holding:
    ensure_editable(a)
    ensure_editable(h)
    if a.category not in HOLDING_CATEGORIES:
        raise ValueError("Holdings belong in an investment or retirement account")
    new = h is None
    h = h or Holding(account_id=a.id, symbol="")
    if "symbol" in data or new:
        h.symbol = _text(data.get("symbol"), 20).upper()
    if not h.symbol:
        raise ValueError("Enter a symbol, like VTI")
    if "name" in data:
        h.name = _text(data["name"], 80) or None
    if data.get("quantity") is not None or new:
        try:
            q = float(data.get("quantity"))
        except (TypeError, ValueError):
            raise ValueError("Enter how many you hold") from None
        if not math.isfinite(q) or q < 0:
            raise ValueError("Enter how many you hold")
        h.quantity = round(q, 8)
    for k, what in (("price", "price"), ("cost_basis", "cost")):
        if k in data:
            v = None if data[k] in (None, "") else _money(data[k], what)
            if v is not None and v < 0:
                raise ValueError(f"The {what} can't be negative")
            if k == "price" and v != h.price:
                h.price_as_of = today() if v is not None else None
            setattr(h, k, v)
    if data.get("price_as_of") is not None and h.price is not None:
        h.price_as_of = data["price_as_of"]
    h.updated_at = utcnow()
    s.add(h)
    s.commit()
    s.refresh(h)
    return h


def delete_holding(s: Session, h: Holding) -> None:
    ensure_editable(_account(s, h.account_id))
    ensure_editable(h)
    s.delete(h)
    s.commit()


def daily_track(s: Session, a: LedgerAccount, until: date) -> list[tuple[date, float]]:
    """(day, value) on every day up to `until` the account's worth changed, for the history backfill. Empty for
    an account with holdings: there is no record of what they were worth before."""
    if holdings_of(s, a):
        return []
    days = set(s.exec(select(LedgerTx.date).where(LedgerTx.account_id == a.id, LedgerTx.date <= until)).all())
    days |= set(s.exec(select(BalancePoint.date).where(BalancePoint.account_id == a.id,
                                                       BalancePoint.date <= until)).all())
    if a.opening_date and a.opening_date <= until:
        days.add(a.opening_date)
    out = []
    for d in sorted(days):
        v = balance_on(s, a, d)
        if v is not None:
            out.append((d, v))
    return out


# ---------------------------------------------------------------------------
# Categories
# ---------------------------------------------------------------------------


def ensure_seeded(s: Session) -> bool:
    """Add the starter categories, once, and give the ones from before emoji and colors theirs (once). Returns True
    when it added them."""
    added = seed(s)
    styled = style_defaults(s)
    if added or styled:
        s.commit()
    return added


def seed(s: Session) -> bool:
    """`ensure_seeded` without the commit (the preview of an Excel import does it and rolls back)."""
    if s.get(Setting, SEEDED_KEY) is not None:
        return False
    if s.exec(select(Category.id).limit(1)).first() is None:
        for name, kind, emoji, color, children in DEFAULT_CATEGORIES:
            top = Category(name=name, kind=kind, emoji=emoji, color=color)
            s.add(top)
            s.flush()
            for child, child_emoji in children:
                s.add(Category(name=child, kind=kind, parent_id=top.id, emoji=child_emoji))
    s.add(Setting(key=SEEDED_KEY, value="1"))
    s.flush()
    return True


def style_defaults(s: Session) -> bool:
    """Once: the starter categories made before categories had an emoji and a color get the starter ones. Only a
    category of yours with a starter's name (at the same level) and nothing set yet; whatever you chose is kept, and
    so is a category from a linked workbook or Copilot. Returns True when it ran."""
    if s.get(Setting, STYLED_KEY) is not None:
        return False
    rows = [c for c in s.exec(select(Category)).all() if not is_locked(c)]
    by_id = {c.id: c for c in rows}
    want = {}
    for name, _, emoji, color, children in DEFAULT_CATEGORIES:
        want[(None, name.casefold())] = (emoji, color)
        for child, child_emoji in children:
            want[(name.casefold(), child.casefold())] = (child_emoji, None)
    for c in rows:
        parent = by_id.get(c.parent_id) if c.parent_id is not None else None
        if c.parent_id is not None and parent is None:
            continue
        got = want.get((parent.name.casefold() if parent else None, c.name.casefold()))
        if got is None:
            continue
        emoji, color = got
        if c.emoji is None and emoji:
            c.emoji = emoji
        if c.color is None and color:
            c.color = color
        s.add(c)
    s.add(Setting(key=STYLED_KEY, value="1"))
    s.flush()
    return True


def _looks(s: Session) -> dict[int, tuple[str | None, str]]:
    """id -> (emoji, color) as shown: its own, else its parent's; a color from the name when neither has one."""
    rows = {c.id: c for c in s.exec(select(Category)).all()}
    out = {}
    for c in rows.values():
        p = rows.get(c.parent_id) if c.parent_id is not None else None
        emoji = c.emoji or (p.emoji if p else None)
        color = c.color or (p.color if p else None) or looks.name_color(p.name if p else c.name)
        out[c.id] = (emoji, color)
    return out


def _cat_names(s: Session) -> dict[int, str]:
    """id -> "Food › Groceries"."""
    rows = {c.id: c for c in s.exec(select(Category)).all()}
    return {c.id: (f"{rows[c.parent_id].name} › {c.name}" if c.parent_id in rows else c.name) for c in rows.values()}


def categories(s: Session) -> list[dict]:
    """Top-level categories in kind then name order, each with its children and how many transactions use it."""
    ensure_seeded(s)
    rows = s.exec(select(Category).order_by(Category.name)).all()
    counts = dict(s.exec(select(LedgerTx.category_id, func.count(LedgerTx.id))
                         .where(LedgerTx.category_id.is_not(None)).group_by(LedgerTx.category_id)).all())
    for cid, n in s.exec(select(TxSplit.category_id, func.count(TxSplit.id)).where(TxSplit.category_id.is_not(None))
                         .group_by(TxSplit.category_id)).all():
        counts[cid] = counts.get(cid, 0) + n  # a split line uses its category too

    shown = _looks(s)

    def view(c: Category) -> dict:
        emoji, color = shown[c.id]
        return {"id": c.id, "name": c.name, "parent_id": c.parent_id, "kind": c.kind, "source": c.source,
                "source_label": SOURCE_LABELS.get(c.source, c.source), "archived": c.archived, "locked": is_locked(c),
                "transactions": counts.get(c.id, 0), "children": [],
                # emoji and color: what you chose (empty = not chosen); show_*: what the pages show
                "emoji": c.emoji, "color": c.color, "show_emoji": emoji, "show_color": color}

    tops = {c.id: view(c) for c in rows if c.parent_id is None}
    for c in rows:
        if c.parent_id is None:
            continue
        if c.parent_id in tops:
            tops[c.parent_id]["children"].append(view(c))
        else:  # its parent is gone: shown at the top level rather than lost
            tops[c.id] = {**view(c), "parent_id": None}
    _mark_spare_starters(s, tops)
    order = {k: i for i, k in enumerate(CATEGORY_KINDS)}
    return sorted(tops.values(), key=lambda c: (order.get(c["kind"], 9), c["name"].casefold()))


STARTER_NAMES = {(None, n.casefold()) for n, *_ in DEFAULT_CATEGORIES} | \
    {(n.casefold(), k.casefold()) for n, _, _, _, kids in DEFAULT_CATEGORIES for k, _ in kids}


def _mark_spare_starters(s: Session, tops: dict[int, dict]) -> None:
    """Sets `spare` on Coldbook's starter categories that nothing needs: when every account comes from Copilot Money
    (none kept here, imported or from a workbook), a starter category that no transaction uses only doubles Copilot's
    own. The pages leave spare ones out unless you ask to see them; nothing is deleted, and they all come back as
    soon as you add an account of your own. Categories you made, and starters in use, are never spare."""
    sources = set(s.exec(select(LedgerAccount.source).distinct()).all()) - set(hidden_sources())
    own = sources != {"copilot"}  # no accounts yet, or one of your own: every category shows
    for t in tops.values():
        kids_spare = True
        for k in t["children"]:
            k["spare"] = (not own and k["source"] == "manual" and not k["transactions"]
                          and (t["name"].casefold(), k["name"].casefold()) in STARTER_NAMES)
            kids_spare = kids_spare and k["spare"]
        t["spare"] = (not own and t["source"] == "manual" and not t["transactions"] and kids_spare
                      and (None, t["name"].casefold()) in STARTER_NAMES)


def _category(s: Session, cid) -> Category:
    c = s.get(Category, cid) if cid is not None else None
    if c is None:
        raise NotFound("Category not found")
    return c


def save_category(s: Session, c: Category | None, data: dict) -> Category:
    ensure_editable(c)
    new = c is None
    c = c or Category(name="")
    if "name" in data or new:
        c.name = _text(data.get("name"), 60)
    if not c.name:
        raise ValueError("Give the category a name")
    if data.get("kind") is not None:
        if data["kind"] not in CATEGORY_KINDS:
            raise ValueError("Unknown kind of category")
        c.kind = data["kind"]
    if "parent_id" in data:
        pid = data["parent_id"] or None
        if pid is not None:
            parent = _category(s, pid)
            if parent.id == c.id:
                raise ValueError("A category can't sit under itself")
            if parent.parent_id is not None:
                raise ValueError("Categories go two levels deep at most. Pick a top-level category.")
            if c.id and s.exec(select(Category.id).where(Category.parent_id == c.id).limit(1)).first():
                raise ValueError("This category has subcategories, so it can't go under another one")
        c.parent_id = pid
    if c.parent_id is not None:
        c.kind = _category(s, c.parent_id).kind  # a subcategory is the same kind as its parent
    if data.get("archived") is not None:
        c.archived = bool(data["archived"])
    if "emoji" in data:
        c.emoji = looks.clean_emoji(data["emoji"])
    if "color" in data:
        c.color = looks.clean_color(data["color"])
    clash = s.exec(select(Category).where(func.lower(Category.name) == c.name.lower(),
                                          Category.parent_id.is_(None) if c.parent_id is None
                                          else Category.parent_id == c.parent_id)).all()
    if any(x.id != c.id for x in clash):
        raise ValueError(f"There is already a category called {c.name} here")
    s.add(c)
    s.flush()
    for child in s.exec(select(Category).where(Category.parent_id == c.id)).all():
        if child.kind != c.kind:
            child.kind = c.kind
            s.add(child)
    s.commit()
    s.refresh(c)
    return c


def delete_category(s: Session, c: Category, reassign_to: int | None = None) -> dict:
    """Delete a category. Its transactions move to `reassign_to` (or are left without a category), locked ones
    included: the category is gone either way. Its subcategories become top-level categories."""
    ensure_editable(c)
    if reassign_to is not None:
        if reassign_to == c.id:
            raise ValueError("Pick a different category to move the transactions to")
        _category(s, reassign_to)
    moved = 0
    for t in s.exec(select(LedgerTx).where(LedgerTx.category_id == c.id)).all():
        t.category_id = reassign_to
        s.add(t)
        moved += 1
    for child in s.exec(select(Category).where(Category.parent_id == c.id)).all():
        child.parent_id = None
        s.add(child)
    for m in s.exec(select(PayeeMemory).where(PayeeMemory.category_id == c.id)).all():
        if reassign_to is None:
            s.delete(m)
        else:
            m.category_id = reassign_to
            s.add(m)
    for line in s.exec(select(TxSplit).where(TxSplit.category_id == c.id)).all():
        line.category_id = reassign_to
        s.add(line)
    for b in s.exec(select(Budget).where(Budget.category_id == c.id)).all():
        s.delete(b)  # a budget belongs to its category; it doesn't move with the transactions
    s.flush()
    s.delete(c)
    s.commit()
    return {"ok": True, "moved": moved}


# ---------------------------------------------------------------------------
# Tags
# ---------------------------------------------------------------------------


def _tag_names(names) -> list[str]:
    out, seen = [], set()
    for n in names or []:
        n = _text(n, 40).lstrip("#").strip()
        if n and n.casefold() not in seen:
            seen.add(n.casefold())
            out.append(n)
    return out[:20]


def _tag(s: Session, name: str, create: bool = True, color: str | None = None) -> Tag | None:
    """The tag with this name whatever the capitals; with `create`, a new one when there is none (in `color`, or
    one from the palette picked by the name)."""
    t = s.exec(select(Tag).where(func.lower(Tag.name) == name.lower())).first()
    if t is None and create:
        t = Tag(name=name, color=color or looks.name_color(name))
        s.add(t)
        s.flush()
    return t


def _set_tags(s: Session, tx: LedgerTx, names) -> None:
    want = {t.id: t for t in (_tag(s, n) for n in _tag_names(names))}
    have = {l.tag_id: l for l in s.exec(select(LedgerTxTag).where(LedgerTxTag.tx_id == tx.id)).all()}
    for tid, link in have.items():
        if tid not in want:
            s.delete(link)
    for tid in want:
        if tid not in have:
            s.add(LedgerTxTag(tx_id=tx.id, tag_id=tid))


def _overlays(s: Session) -> list[tuple[TxOverlay, list[str]]]:
    out = []
    for o in s.exec(select(TxOverlay)).all():
        try:
            names = [str(x) for x in json.loads(o.tags or "[]")]
        except ValueError:
            names = []
        out.append((o, names))
    return out


def tags(s: Session) -> list[dict]:
    counts = dict(s.exec(select(LedgerTxTag.tag_id, func.count()).group_by(LedgerTxTag.tag_id)).all())
    extra: dict[str, int] = {}
    for _, names in _overlays(s):
        for n in names:
            extra[n.casefold()] = extra.get(n.casefold(), 0) + 1
    rows = s.exec(select(Tag)).all()
    return sorted(({"id": t.id, "name": t.name, "color": t.color, "show_color": tag_color(t),
                    "transactions": counts.get(t.id, 0) + extra.get(t.name.casefold(), 0)}
                   for t in rows), key=lambda t: t["name"].casefold())


def tag_color(t: Tag) -> str:
    return t.color or looks.name_color(t.name)


def save_tag(s: Session, t: Tag | None, name: str | None = None, color=...) -> Tag:
    """Add a tag, or rename or recolor one. `name` None keeps the name; `color` left out keeps the color (a new tag
    gets one from the palette), None or "" goes back to the palette's."""
    old = t.name if t else None
    if name is not None or t is None:
        names = _tag_names([name])
        if not names:
            raise ValueError("Give the tag a name")
        other = _tag(s, names[0], create=False)
        if other is not None and (t is None or other.id != t.id):
            raise ValueError(f"There is already a tag called {other.name}")
    else:
        names = [t.name]
    new_color = looks.clean_color(color) if color is not ... else None
    t = t or Tag(name="")
    t.name = names[0]
    if color is not ...:
        t.color = new_color or looks.name_color(t.name)
    elif t.color is None:
        t.color = looks.name_color(t.name)
    s.add(t)
    if old and old != t.name:  # your tags on locked transactions are kept by name
        for o, tag_names in _overlays(s):
            if any(n.casefold() == old.casefold() for n in tag_names):
                o.tags = json.dumps([t.name if n.casefold() == old.casefold() else n for n in tag_names])
                s.add(o)
    s.commit()
    s.refresh(t)
    return t


def delete_tag(s: Session, t: Tag) -> None:
    for link in s.exec(select(LedgerTxTag).where(LedgerTxTag.tag_id == t.id)).all():
        s.delete(link)
    for o, names in _overlays(s):
        if any(n.casefold() == t.name.casefold() for n in names):
            o.tags = json.dumps([n for n in names if n.casefold() != t.name.casefold()])
            s.add(o)
    s.flush()
    s.delete(t)
    s.commit()


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------


def _tx(s: Session, tid) -> LedgerTx:
    t = s.get(LedgerTx, tid) if tid is not None else None
    if t is None:
        raise NotFound("Transaction not found")
    return t


def default_type(amount: float, category: Category | None) -> str:
    """The category decides (a refund filed under Shopping is still spending, just negative); without one,
    money in is income and money out is an expense."""
    if category is not None and category.kind in TX_TYPES:
        return category.kind
    return "income" if amount > 0 else "expense"


def _remember(s: Session, tx: LedgerTx) -> None:
    key = normalize_payee(tx.payee)
    if tx.source != "manual" or tx.category_id is None or not key or tx.type == "transfer":
        return
    m = s.get(PayeeMemory, key) or PayeeMemory(payee_key=key, payee=tx.payee)
    m.payee, m.category_id, m.updated_at = tx.payee, tx.category_id, utcnow()
    s.add(m)


def _pair(s: Session, tx: LedgerTx) -> LedgerTx | None:
    return s.get(LedgerTx, tx.transfer_pair_id) if tx.transfer_pair_id else None


def _transfer_payee(amount: float, other: LedgerAccount) -> str:
    return f"Transfer {'to' if amount < 0 else 'from'} {other.name}"


def save_tx(s: Session, tx: LedgerTx | None, data: dict) -> LedgerTx:
    """Add or change a transaction. With type "transfer" and `transfer_account_id`, the other side is written
    (or kept in step) in that account: same day, opposite amount, same category, memo and tags."""
    new = tx is None
    if new:
        acct = _account(s, data.get("account_id"))
        tx = LedgerTx(account_id=acct.id, date=today())
    else:
        ensure_editable(tx)
        acct = _account(s, tx.account_id)
    ensure_editable(acct)
    other = _pair(s, tx)
    other_acct = _account(s, other.account_id) if other else None
    if other is not None:
        ensure_editable(other)
        ensure_editable(other_acct)

    if not new and data.get("account_id") is not None and data["account_id"] != tx.account_id:
        acct = _account(s, data["account_id"])
        ensure_editable(acct)
        tx.account_id = acct.id
    if data.get("date") is not None:
        tx.date = data["date"]
    if data.get("amount") is not None or new:
        tx.amount = _money(data.get("amount"))
        if not tx.amount:
            raise ValueError("Enter an amount")
    cat = None
    if "category_id" in data:
        cid = data["category_id"] or None
        if cid is not None and cid != tx.category_id and _category(s, cid).archived:
            raise ValueError("That category is archived. Pick another one, or bring it back first.")
        tx.category_id = cid
    if tx.category_id is not None:
        cat = s.get(Category, tx.category_id)
    wanted = data.get("type")
    if wanted is not None and wanted not in TX_TYPES:
        raise ValueError("Unknown kind of transaction")
    if other is not None and wanted not in (None, "transfer"):
        raise ValueError("This is one side of a transfer. Delete the transfer to record something else.")
    if wanted is not None:
        tx.type = wanted
    elif other is not None:
        tx.type = "transfer"
    elif new or "type" in data or (tx.type in ("income", "expense") and ("category_id" in data or "amount" in data)):
        tx.type = default_type(tx.amount, cat)  # "type": None asks for the default; left out keeps a trade a trade
    if "memo" in data:
        tx.memo = _text(data["memo"], 300) or None
    if data.get("pending") is not None:
        tx.pending = bool(data["pending"])

    # The other side of a transfer between two of your accounts.
    to_id = data.get("transfer_account_id")
    if tx.type == "transfer" and to_id is not None and (other is None or to_id != other.account_id):
        other_acct = _account(s, to_id)
        ensure_editable(other_acct)
        if other is None:
            other = LedgerTx(account_id=other_acct.id, date=tx.date, type="transfer")
        else:
            other.account_id = other_acct.id
    if other is not None and other_acct.id == tx.account_id:
        raise ValueError("Pick two different accounts for a transfer")
    if "payee" in data or new:
        tx.payee = _text(data.get("payee"), 120)
    if other is not None and (not tx.payee or re.fullmatch(r"Transfer (to|from) .*", tx.payee)):
        tx.payee = _transfer_payee(tx.amount, other_acct)
    if other is not None:
        same = acct.currency == other_acct.currency
        if data.get("to_amount") is not None:
            other.amount = abs(_money(data["to_amount"])) * (1 if tx.amount < 0 else -1)
        elif same or other.id is None:
            if not same:
                raise ValueError(f"These accounts use different currencies. Enter the amount received in "
                                 f"{other_acct.currency} too.")
            other.amount = -tx.amount
        elif (other.amount > 0) == (tx.amount > 0):
            other.amount = -other.amount  # the direction was flipped; the other currency's amount stays
        other.date, other.type, other.category_id = tx.date, "transfer", tx.category_id
        other.memo, other.pending = tx.memo, tx.pending
        if not other.payee or re.fullmatch(r"Transfer (to|from) .*", other.payee) or "payee" in data:
            custom = tx.payee and not re.fullmatch(r"Transfer (to|from) .*", tx.payee)
            other.payee = tx.payee if custom else _transfer_payee(other.amount, acct)

    tx.updated_at = utcnow()
    s.add(tx)
    s.flush()
    tx.dedupe_hash = _next_hash(s, tx)
    if other is not None:
        other.transfer_pair_id, other.updated_at = tx.id, utcnow()
        s.add(other)
        s.flush()
        other.dedupe_hash = _next_hash(s, other)
        tx.transfer_pair_id = other.id
        s.add(other)
    s.add(tx)
    if "tags" in data and data["tags"] is not None:
        _set_tags(s, tx, data["tags"])
        if other is not None:
            _set_tags(s, other, data["tags"])
    _remember(s, tx)
    s.commit()
    s.refresh(tx)
    return tx


def _delete_rows(s: Session, rows: list[LedgerTx]) -> None:
    ids = [r.id for r in rows]
    for link in s.exec(select(LedgerTxTag).where(LedgerTxTag.tx_id.in_(ids))).all():
        s.delete(link)
    drop_splits(s, ids)
    s.flush()  # the tag links go first: the rows they point at can't be deleted before them (foreign keys)
    for r in rows:
        s.delete(r)


def _deletable(s: Session, tx: LedgerTx) -> list[LedgerTx]:
    """The transaction and, for a transfer, its other side; raises Locked when any of it can't be changed."""
    rows = [tx]
    other = _pair(s, tx)
    if other is not None:
        rows.append(other)
    for r in rows:
        ensure_editable(r)
        ensure_editable(_account(s, r.account_id))
    return rows


# ---------------------------------------------------------------------------
# Split transactions (TxSplit): one transaction spread over several categories
# ---------------------------------------------------------------------------

MAX_SPLIT_LINES = 30


def split_lines(s: Session, ids) -> dict[int, list[TxSplit]]:
    ids = list(ids)
    out: dict[int, list[TxSplit]] = {}
    if not ids:
        return out
    for x in s.exec(select(TxSplit).where(TxSplit.tx_id.in_(ids)).order_by(TxSplit.tx_id, TxSplit.position, TxSplit.id)).all():
        out.setdefault(x.tx_id, []).append(x)
    return out


def split_ok(tx: LedgerTx, lines: list[TxSplit] | None) -> bool:
    """The lines count only while they add up to the transaction's amount (to the cent) and it is income or
    spending: a source that later changes the amount, or a row turned into a transfer, sets them aside."""
    return bool(lines) and tx.type in ("income", "expense") and abs(sum(x.amount for x in lines) - tx.amount) < 0.005


def drop_splits(s: Session, ids) -> None:
    ids = list(ids)
    if ids:
        for x in s.exec(select(TxSplit).where(TxSplit.tx_id.in_(ids))).all():
            s.delete(x)


def set_split(s: Session, tx: LedgerTx, lines: list[dict]) -> list[TxSplit]:
    """Replace the transaction's split with `lines` ({category_id, amount, memo}). Amounts are entered as plain
    numbers (the transaction's sign is applied); together they must make exactly 100% of the amount. Allowed on
    a locked transaction too: the lines are your own, like a note, and the row itself is not changed."""
    if tx.type not in ("income", "expense") or tx.transfer_pair_id:
        raise ValueError("Only money in or money out can be split, not a transfer or a trade")
    if not tx.amount:
        raise ValueError("This transaction has no amount to split")
    if len(lines) < 2:
        raise ValueError("A split needs at least two lines")
    if len(lines) > MAX_SPLIT_LINES:
        raise ValueError(f"A split can have up to {MAX_SPLIT_LINES} lines")
    sign = 1 if tx.amount > 0 else -1
    rows = []
    for i, ln in enumerate(lines):
        amt = abs(_money(ln.get("amount"), "amount of each line"))
        if amt < 0.005:
            raise ValueError("Every line needs an amount above zero")
        cid = ln.get("category_id") or None
        if cid is not None:
            c = _category(s, int(cid))
            if c.archived:
                raise ValueError(f"{c.name} is archived. Pick another category, or bring it back first.")
            cid = c.id
        rows.append(TxSplit(tx_id=tx.id, position=i, category_id=cid, amount=round(sign * amt, 2),
                            memo=_text(ln.get("memo"), 300) or None))
    total = round(sum(abs(x.amount) for x in rows), 2)
    whole = round(abs(tx.amount), 2)
    if abs(total - whole) >= 0.005:
        more = total > whole
        raise ValueError(f"The lines add up to {total:,.2f}, {'more' if more else 'less'} than the transaction's "
                         f"{whole:,.2f}. Together they have to make exactly 100%.")
    drop_splits(s, [tx.id])
    s.flush()
    for x in rows:
        s.add(x)
    s.commit()
    return rows


def clear_split(s: Session, tx: LedgerTx) -> None:
    drop_splits(s, [tx.id])
    s.commit()


def delete_tx(s: Session, tx: LedgerTx) -> int:
    rows = _deletable(s, tx)
    _delete_rows(s, rows)
    s.commit()
    return len(rows)


def bulk(s: Session, ids: list[int], action: str, category_id: int | None = None, tag: str | None = None) -> dict:
    """One change for many transactions. Locked ones are skipped and counted, never changed."""
    if action not in ("categorize", "add_tag", "remove_tag", "delete"):
        raise ValueError("Unknown action")
    cat = None
    if action == "categorize" and category_id is not None:
        cat = _category(s, category_id)
        if cat.archived:
            raise ValueError("That category is archived. Pick another one, or bring it back first.")
    the_tag = None
    if action in ("add_tag", "remove_tag"):
        names = _tag_names([tag])
        if not names:
            raise ValueError("Name the tag")
        the_tag = _tag(s, names[0], create=action == "add_tag")
    ids = list(dict.fromkeys(ids))
    rows = {t.id: t for t in s.exec(select(LedgerTx).where(LedgerTx.id.in_(ids))).all()} if ids else {}
    accts = {a.id: a for a in s.exec(select(LedgerAccount)).all()}
    changed = skipped = 0
    gone: set[int] = set()
    for tid in ids:
        tx = rows.get(tid)
        if tx is None or tid in gone:
            continue
        try:
            ensure_editable(tx)
            ensure_editable(accts.get(tx.account_id))
            if action == "delete":
                doomed = _deletable(s, tx)
                _delete_rows(s, doomed)
                gone |= {r.id for r in doomed}
            elif action == "categorize":
                targets = [tx] + ([o] if (o := _pair(s, tx)) is not None and not is_locked(o) else [])
                for r in targets:
                    r.category_id = cat.id if cat else None
                    if r.type in ("income", "expense") and r.transfer_pair_id is None:
                        r.type = default_type(r.amount, cat)
                    r.updated_at = utcnow()
                    s.add(r)
                _remember(s, tx)
            elif the_tag is not None:
                link = s.get(LedgerTxTag, (tx.id, the_tag.id))
                if action == "add_tag" and link is None:
                    s.add(LedgerTxTag(tx_id=tx.id, tag_id=the_tag.id))
                    tx.updated_at = utcnow()
                elif action == "remove_tag" and link is not None:
                    s.delete(link)
                    tx.updated_at = utcnow()
        except Locked:
            skipped += 1
            continue
        changed += 1
    s.commit()
    return {"changed": changed, "skipped_locked": skipped, "missing": len([i for i in ids if i not in rows])}


def set_overlay(s: Session, tx: LedgerTx, note: str | None, tag_names) -> dict:
    """Your own note and tags on a locked transaction. The transaction itself is not touched."""
    if not is_locked(tx):
        raise ValueError("This transaction is yours to change: edit it directly.")
    if not tx.source_ref:
        raise ValueError("This transaction can't carry a note: its source gave it no id.")
    note = _text(note, 500) or None
    names = _tag_names(tag_names)
    o = s.get(TxOverlay, (tx.source, tx.source_ref))
    if note is None and not names:
        if o is not None:
            s.delete(o)
    else:
        names = [_tag(s, n).name for n in names]  # spelled like the tag that already exists
        o = o or TxOverlay(source=tx.source, source_ref=tx.source_ref)
        o.note, o.tags, o.updated_at = note, json.dumps(names), utcnow()
        s.add(o)
    s.commit()
    return {"note": note, "tags": names}


def _views(s: Session, rows: list[LedgerTx]) -> list[dict]:
    if not rows:
        return []
    accts = {a.id: a for a in s.exec(select(LedgerAccount)).all()}
    cats = _cat_names(s)
    ids = [t.id for t in rows]
    tag_of: dict[int, list[str]] = {}
    for tid, name in s.exec(select(LedgerTxTag.tx_id, Tag.name).join(Tag, Tag.id == LedgerTxTag.tag_id)
                            .where(LedgerTxTag.tx_id.in_(ids)).order_by(func.lower(Tag.name))).all():
        tag_of.setdefault(tid, []).append(name)
    pair_ids = [t.transfer_pair_id for t in rows if t.transfer_pair_id]
    pairs = {p.id: p for p in s.exec(select(LedgerTx).where(LedgerTx.id.in_(pair_ids))).all()} if pair_ids else {}
    overlays = {(o.source, o.source_ref): (o, names) for o, names in _overlays(s)} \
        if any(is_locked(t) for t in rows) else {}
    lines = split_lines(s, ids)
    out = []
    for t in rows:
        a = accts.get(t.account_id)
        locked = is_locked(t) or (a is not None and is_locked(a))
        o, o_tags = overlays.get((t.source, t.source_ref), (None, [])) if is_locked(t) else (None, [])
        p = pairs.get(t.transfer_pair_id)
        pa = accts.get(p.account_id) if p else None
        out.append({
            "id": t.id, "account_id": t.account_id, "account": a.name if a else "", "currency": a.currency if a else region.currency(),
            "date": t.date.isoformat(), "amount": t.amount, "payee": t.payee, "memo": t.memo,
            "category_id": t.category_id, "category": cats.get(t.category_id), "type": t.type,
            "transfer_pair_id": t.transfer_pair_id, "transfer_account_id": pa.id if pa else None,
            "transfer_account": pa.name if pa else None, "pending": t.pending, "source": t.source,
            "source_label": SOURCE_LABELS.get(t.source, t.source), "source_name": SOURCE_NAMES.get(t.source, t.source),
            "locked": locked, "can_annotate": is_locked(t) and bool(t.source_ref),
            # A locked row shows the tags its source gave it and, after them, the ones you added yourself.
            "tags": tag_of.get(t.id, []) + [n for n in o_tags if n.casefold() not in {x.casefold() for x in tag_of.get(t.id, [])}],
            "own_tags": o_tags if is_locked(t) else None, "note": o.note if o else None,
            "import_batch_id": t.import_batch_id,
            # Split: the lines, when they add up to the amount; split_stale: there are lines, but they don't.
            "split": [{"category_id": x.category_id, "category": cats.get(x.category_id), "amount": x.amount,
                       "memo": x.memo} for x in lines.get(t.id, [])] if split_ok(t, lines.get(t.id)) else None,
            "split_stale": bool(lines.get(t.id)) and not split_ok(t, lines.get(t.id)),
            "can_split": t.type in ("income", "expense") and not t.transfer_pair_id,
        })
    return out


def tx_view(s: Session, tx: LedgerTx) -> dict:
    return _views(s, [tx])[0]


def _many(v) -> list:
    """One value, a list of them, or none: as a list without blanks."""
    if v is None:
        return []
    return [x for x in (v if isinstance(v, (list, tuple, set)) else [v]) if x is not None and x != ""]


def list_tx(s: Session, *, account_id: int | list[int] | None = None, start: date | None = None,
            end: date | None = None, category_id: int | list[int] | None = None, tag: str | list[str] | None = None,
            type: str | None = None, q: str | None = None, uncategorized: bool = False, source: str | None = None,
            limit: int = 50, offset: int = 0) -> dict:
    """Transactions newest first (date, then id), filtered on the server, a page at a time, with the totals of
    everything the filter matches. Money in and out leave transfers and trades out, and count accounts in your own currency only.
    `account_id`, `category_id` and `tag` each take several values, matched as any of them (like Spending):
    category 0 is "no category" (`uncategorized` is the same), a parent category includes its subcategories."""
    cond = []
    if hidden_sources():
        cond.append(LedgerTx.account_id.not_in(select(LedgerAccount.id).where(LedgerAccount.source.in_(hidden_sources()))))
    accounts = [int(x) for x in _many(account_id)]
    if accounts:
        cond.append(LedgerTx.account_id.in_(accounts))
    if start:
        cond.append(LedgerTx.date >= start)
    if end:
        cond.append(LedgerTx.date <= end)
    cats = {int(x) for x in _many(category_id)}
    if uncategorized:
        cats.add(0)
    if cats:
        real = cats - {0}
        kids = list(s.exec(select(Category.id).where(Category.parent_id.in_(real))).all()) if real else []
        any_of = [LedgerTx.category_id.in_([*real, *kids]),
                  LedgerTx.id.in_(select(TxSplit.tx_id).where(TxSplit.category_id.in_([*real, *kids])))] if real else []
        if 0 in cats:
            any_of.append(and_(LedgerTx.category_id.is_(None), LedgerTx.type != "transfer"))
        cond.append(or_(*any_of))
    if type:
        cond.append(LedgerTx.type == type)
    if source:
        cond.append(LedgerTx.source == source)
    if q and q.strip():
        like = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        cond.append(or_(LedgerTx.payee.ilike(like, escape="\\"), LedgerTx.memo.ilike(like, escape="\\")))
    tag_names = [str(x).strip().lstrip("#") for x in _many(tag) if str(x).strip().lstrip("#")]
    if tag_names:
        ids = [t.id for t in (_tag(s, n, create=False) for n in tag_names) if t]
        linked = select(LedgerTxTag.tx_id).where(LedgerTxTag.tag_id.in_(ids or [-1]))
        folded = {n.casefold() for n in tag_names}
        noted = [(o.source, o.source_ref) for o, names in _overlays(s)
                 if any(n.casefold() in folded for n in names)]
        by_tag = LedgerTx.id.in_(linked)
        if noted:  # your tags on locked transactions
            by_tag = or_(by_tag, and_(LedgerTx.source.in_(LOCKED_SOURCES),
                                      tuple_(LedgerTx.source, LedgerTx.source_ref).in_(noted)))
        cond.append(by_tag)
    limit, offset = max(1, min(int(limit), 200)), max(0, int(offset))
    rows = s.exec(select(LedgerTx).where(*cond).order_by(LedgerTx.date.desc(), LedgerTx.id.desc())
                  .limit(limit).offset(offset)).all()
    count = s.exec(select(func.count(LedgerTx.id)).where(*cond)).one()
    spend = and_(LedgerTx.type.not_in(NOT_SPENDING), LedgerAccount.currency == region.currency())
    moved = and_(LedgerTx.type.in_(NOT_SPENDING), LedgerAccount.currency == region.currency())  # shown apart, never hidden
    money_in, money_out, other_cur, moved_in, moved_out = s.exec(
        select(func.coalesce(func.sum(case((and_(spend, LedgerTx.amount > 0), LedgerTx.amount), else_=0.0)), 0.0),
               func.coalesce(func.sum(case((and_(spend, LedgerTx.amount < 0), LedgerTx.amount), else_=0.0)), 0.0),
               func.coalesce(func.sum(case((LedgerAccount.currency != region.currency(), 1), else_=0)), 0),
               func.coalesce(func.sum(case((and_(moved, LedgerTx.amount > 0), LedgerTx.amount), else_=0.0)), 0.0),
               func.coalesce(func.sum(case((and_(moved, LedgerTx.amount < 0), LedgerTx.amount), else_=0.0)), 0.0))
        .join(LedgerAccount, LedgerAccount.id == LedgerTx.account_id).where(*cond)).one()
    return {"transactions": _views(s, list(rows)), "count": count, "limit": limit, "offset": offset,
            "has_more": offset + len(rows) < count,
            "totals": {"in": round(money_in, 2), "out": round(money_out, 2), "net": round(money_in + money_out, 2),
                       "other_currency": int(other_cur),
                       "transfers_in": round(moved_in, 2), "transfers_out": round(moved_out, 2)}}


def payees(s: Session, q: str = "", limit: int = 8) -> list[dict]:
    """Payees you've used that match `q`, newest first, each with the category you last gave it (if any)."""
    key = normalize_payee(q)
    cats = _cat_names(s)
    live = {c.id for c in s.exec(select(Category).where(Category.archived == False)).all()}  # noqa: E712
    out: dict[str, dict] = {}
    for m in s.exec(select(PayeeMemory).order_by(PayeeMemory.updated_at.desc())).all():
        if key in m.payee_key and len(out) < limit:
            cid = m.category_id if m.category_id in live else None
            out[m.payee_key] = {"payee": m.payee, "category_id": cid, "category": cats.get(cid)}
    if len(out) < limit:
        like = "%" + (q or "").strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        seen = s.exec(select(LedgerTx.payee, func.max(LedgerTx.date)).where(LedgerTx.payee != "",
                                                                             LedgerTx.type != "transfer",
                                                                             LedgerTx.payee.ilike(like, escape="\\"))
                      .group_by(LedgerTx.payee).order_by(func.max(LedgerTx.date).desc()).limit(limit * 3)).all()
        for payee, _ in seen:
            k = normalize_payee(payee)
            if k and k not in out and len(out) < limit:
                out[k] = {"payee": payee, "category_id": None, "category": None}
    return list(out.values())


def suggestion(s: Session, payee: str) -> dict | None:
    """The category remembered for this payee, if it still exists."""
    m = s.get(PayeeMemory, normalize_payee(payee))
    if m is None or m.category_id is None:
        return None
    c = s.get(Category, m.category_id)
    if c is None or c.archived:
        return None
    return {"payee": m.payee, "category_id": c.id, "category": _cat_names(s).get(c.id)}


def period(name: str, day: date | None = None) -> tuple[date | None, date | None]:
    """(start, end) of a named period for the transactions list: month, last_month, 30d, 90d, ytd, year, all."""
    d = day or today()
    if name == "month":
        return d.replace(day=1), None
    if name == "last_month":
        end = d.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end
    if name in ("30d", "90d"):
        return d - timedelta(days=int(name[:-1]) - 1), None
    if name == "ytd":
        return d.replace(month=1, day=1), None
    if name == "year":
        return d - timedelta(days=364), None
    return None, None

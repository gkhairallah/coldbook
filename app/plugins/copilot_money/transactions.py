"""Copilot Money transactions (opt-in inside the Copilot plugin: Settings → Plugins → Copilot Money, "Also bring in
transactions", setting `copilot_transactions`, off by default).

With it on, each Copilot account the plugin counts is mirrored on the Accounts page as a LOCKED account (LedgerAccount,
source `copilot`, source_ref = the Copilot account id) with its transactions (LedgerTx, source_ref = Copilot's
transaction id), Copilot's categories (Category, source_ref = Copilot's category id) and tags (Tag: shared labels,
matched by name whatever the capitals, never owned). It works like the linked Excel workbook (app/services/workbook.py):
every sync writes the rows again. A row that is no longer in Copilot's cache is KEPT (the Copilot Mac app holds only
recent months on disk, so a row leaving the cache is not a deletion); a row is removed only when the cache says it was
deleted (in Copilot or at the bank), when it was pending and is gone (it posted under a new id), or when it is still in
the cache but no longer brought in (split, excluded). Your own notes and tags on them (TxOverlay, keyed by
(source, source_ref)) survive all of this, and an account whose name is already taken by an account you
keep by hand or in the workbook is not merged: it is reported and skipped.

Which accounts: the ones net worth counts from Copilot (app/plugins/copilot_money/service.py `included`), in an
account type the Accounts page has (cash, investment, retirement, credit, loan, other). Never Coinbase or a crypto
wallet (this app reads those itself) and never a real-estate account linked to a property.

Net worth: a mirrored account is still counted ONCE, as its Copilot account (kind `copilot`, ref and ownership key
`copilot:<id>`, exactly as with the switch off). The mirror is left out of net worth as an Accounts-page account
(app/services/ledger.py `mirrored`), and uses the same ownership key, so its Mine / business share is the Copilot
account's. Spending counts its transactions like any other.

Amounts: Copilot stores amounts the way Plaid does, from the bank's side: money OUT of the account (a purchase, a card
charge) is POSITIVE, money IN (a paycheck, a card payment received) is NEGATIVE, for every kind of account. Coldbook
signs from the account's side (negative = money out), so the amount is negated (`to_amount`). The sync checks this on
the data itself (`detect_convention`): if Copilot's `income` transactions turn out to be mostly positive, the amounts
are taken as they are instead, and the report says which convention was used.

Types: `internal_transfer` -> transfer (paired with its other side when both are in the cache), `income` -> income,
`regular` -> expense (or income when money comes in under an income category). A transaction in a category Copilot
excludes from its budgets (`excluded`) is a transfer here too, so Spending leaves it out like Copilot does.

Skipped: deleted rows (user_deleted, plaid_deleted), a pending transaction whose posted version is in the cache, the
parent of a Copilot split whose parts are in the cache (the parts are imported instead), and rows of accounts that
aren't mirrored. Counts per reason are in the report (Settings → Plugins → Copilot Money).

Holdings of the mirrored investment and retirement accounts, and their daily history, are written by
app/plugins/copilot_money/holdings.py in the same run. Budgets are copied on request (budgets.py). Recurring items
are not read.
"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlmodel import Session, select

from app.models import (BalancePoint, Category, CopilotAccount, LedgerAccount, LedgerTx, LedgerTxTag, PayeeMemory,
                        Setting, Tag, TxOverlay, utcnow)
from app.plugins.copilot_money.reader import FsDoc
from app.services import looks

log = logging.getLogger(__name__)

SETTING = "copilot_transactions"  # "1" = on
REPORT = "copilot_tx_report"  # JSON, the last sync's report (counts, dates, account names; never amounts)
TAGS_MADE = "copilot_tags_made"  # JSON list of Tag ids this feature created (removed with it when unused)
SOURCE = "copilot"
TRANSFER_DAYS = 3  # the two sides of a transfer between your accounts are dated at most this far apart
SKIP_REASONS = {"deleted": "Deleted in Copilot or at the bank",
                "pending_duplicate": "Pending, and the posted version is there too",
                "split_parent": "Split in Copilot: its parts are brought in instead",
                "excluded_account": "In an account that isn't counted or isn't brought in",
                "name_conflict": "In an account whose name is already taken here",
                "unreadable": "No date or amount Coldbook could read"}
THIN_HISTORY_NOTE = ("Copilot keeps only recent months on this Mac. Coldbook keeps every transaction it has seen, so "
                     "history grows from here on. For older months, export your transactions from Copilot and use "
                     "Import older history.")
INCOME_WORDS = re.compile(r"\b(income|salary|salaries|paychecks?|payroll|wages?|interest|dividends?|bonus|"
                          r"reimbursements?)\b", re.I)


# ---------------------------------------------------------------------------
# The switch
# ---------------------------------------------------------------------------


def _get(s: Session, key: str) -> str | None:
    row = s.get(Setting, key)
    return row.value if row else None


def _set(s: Session, key: str, value: str | None) -> None:
    row = s.get(Setting, key)
    if value is None:
        if row is not None:
            s.delete(row)
        return
    row = row or Setting(key=key, value=value)
    row.value = value
    s.add(row)


def is_on(s: Session) -> bool:
    return _get(s, SETTING) == "1"


def set_on(s: Session, on: bool) -> None:
    """Off removes every row read from Copilot's transactions (accounts, transactions, balances, categories no
    longer used); your notes and tags on them are kept, and come back with the rows."""
    if on:
        _set(s, SETTING, "1")
        s.commit()
        return
    remove_all(s)
    _set(s, SETTING, "0")
    _set(s, REPORT, None)
    s.commit()


def report(s: Session) -> dict | None:
    try:
        r = json.loads(_get(s, REPORT) or "null")
    except ValueError:
        return None
    if isinstance(r, dict):
        r["note"] = THIN_HISTORY_NOTE
        r["reasons"] = SKIP_REASONS
    return r if isinstance(r, dict) else None


# ---------------------------------------------------------------------------
# Mapping (pure functions, no database)
# ---------------------------------------------------------------------------


def detect_convention(txs: list[dict]) -> str:
    """"plaid" (money out positive, Copilot's usual way) or "account" (money out negative), decided by Copilot's
    own `income` transactions: income is money in, so its sign tells which way the data is written. "plaid" when
    there is nothing to go by."""
    signs = Counter()
    for t in txs:
        if t.get("type") == "income" and not t.get("user_deleted") and not t.get("plaid_deleted"):
            a = _num(t.get("amount"))
            if a:
                signs["neg" if a < 0 else "pos"] += 1
    return "account" if signs["pos"] > signs["neg"] else "plaid"


def to_amount(copilot_amount: float, convention: str = "plaid") -> float:
    """Copilot's amount -> Coldbook's (negative = money out of the account, for every kind of account: a purchase on
    a card is negative, the payment that clears it positive)."""
    v = round(float(copilot_amount), 2)
    return (-v if convention == "plaid" else v) + 0.0  # never -0.0


@dataclass
class CatInfo:
    """A Copilot category as the mirror reads it."""

    id: str
    name: str
    parent: str | None  # the TOP-level category it sits under (Coldbook has two levels)
    excluded: bool  # excluded in Copilot, itself or through its parent
    kind: str = "expense"  # of its top-level category: income | expense | transfer
    emoji: str | None = None  # Copilot's emoji, when it is one
    color: str | None = None  # "#rrggbb": Copilot's `color`, else its `bg_color`


def tx_type(copilot_type: str | None, amount: float, cat: CatInfo | None) -> str:
    """Coldbook's type for a Copilot transaction. `amount` is already Coldbook's (positive = money in)."""
    if cat is not None and cat.excluded:
        return "transfer"  # Copilot leaves it out of spending and income; so does Coldbook
    if copilot_type == "internal_transfer":
        return "transfer"
    if copilot_type == "income":
        return "income"
    if amount > 0 and cat is not None and cat.kind == "income":
        return "income"  # money in, filed under income (Copilot calls it regular)
    return "expense"  # a purchase, or money back on one (a refund nets against spending)


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").replace("$", ""))
    except ValueError:
        return None


def _day(v: Any) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, str):
        try:
            return date.fromisoformat(v.strip()[:10])
        except ValueError:
            return None
    return None


def _text(v: Any, limit: int) -> str:
    return re.sub(r"\s+", " ", v).strip()[:limit] if isinstance(v, str) else ""


def _key(name: str) -> str:
    return re.sub(r"\s+", " ", name or "").strip().casefold()


GENMOJI_STANDIN = "\u2753"  # what Copilot stores as `emoji` for a category drawn with an Apple Genmoji


def _emoji(f: dict) -> str | None:
    """Copilot's emoji for a category. A Genmoji is a picture only Apple's apps can draw; Copilot keeps its id under
    `genmoji` and a red question mark as the emoji, so that question mark means "no emoji" (the pill shows a dot in
    the category's color instead)."""
    e = looks.emoji_or_none(f.get("emoji"))
    return None if e == GENMOJI_STANDIN and f.get("genmoji") else e


def categories(docs: list[FsDoc], txs: list[dict]) -> dict[str, CatInfo]:
    """Copilot's categories, flattened to two levels, each with its kind: excluded ones are transfers; a top-level
    category is income when Copilot's `income` transactions use it (or its subcategories) at least as often as all others,
    or, when no transaction uses it, when its name says so (Salary, Interest, Dividends...)."""
    raw = {d.path.split("/")[-1]: d.fields for d in docs}

    def top_of(cid: str) -> str:
        seen = {cid}
        while True:
            p = raw.get(cid, {}).get("parent_category_id")
            if not isinstance(p, str) or p not in raw or p in seen:
                return cid
            seen.add(p)
            cid = p

    def excluded(cid: str) -> bool:
        seen = set()
        while cid in raw and cid not in seen:
            seen.add(cid)
            if raw[cid].get("excluded") is True:
                return True
            p = raw[cid].get("parent_category_id")
            cid = p if isinstance(p, str) else ""
        return False

    out: dict[str, CatInfo] = {}
    for cid, f in raw.items():
        top = top_of(cid)
        out[cid] = CatInfo(id=cid, name=_text(f.get("name"), 60) or "Copilot category",
                           parent=None if top == cid else top, excluded=excluded(cid),
                           emoji=_emoji(f),
                           color=looks.color_or_none(f.get("color")) or looks.color_or_none(f.get("bg_color")))
    use: dict[str, Counter] = {}
    for t in txs:
        cid = t.get("category_id")
        if isinstance(cid, str) and cid in out:
            top = out[cid].parent or cid
            use.setdefault(top, Counter())[t.get("type") or "regular"] += 1
    for cid, c in out.items():
        if c.parent is not None:
            continue
        n = use.get(cid)
        if c.excluded:
            c.kind = "transfer"
        elif n and sum(n.values()):
            other = sum(v for k, v in n.items() if k != "income")
            c.kind = "income" if n["income"] and n["income"] >= other else "expense"
        else:
            c.kind = "income" if INCOME_WORDS.search(c.name) else "expense"
    for c in out.values():
        if c.parent is not None:
            c.kind = out[c.parent].kind  # a subcategory is the same kind as its parent, like everywhere in Coldbook
    return out


def tx_rows(docs: list[FsDoc]) -> list[dict]:
    """Transaction documents as plain dicts, each with `_account` (from its path) and `_id`."""
    out = []
    for d in docs:
        parts = d.path.split("/")
        row = dict(d.fields)
        row["_id"] = str(row.get("transaction_id") or parts[-1])[:120]
        acct = parts[-3] if len(parts) >= 4 and parts[-4] == "accounts" else row.get("account_id")
        row["_account"] = str(acct or "")[:120]
        out.append(row)
    return out


def balance_points(docs: list[FsDoc]) -> dict[str, list[tuple[date, float]]]:
    """balance_history documents (id = the day) -> {account id: [(day, balance as Copilot reports it)]}."""
    out: dict[str, dict[date, float]] = {}
    for d in docs:
        parts = d.path.split("/")
        if len(parts) < 4:
            continue
        day = _day(parts[-1])
        bal = _num(d.fields.get("current_balance"))
        if bal is None:
            bal = _num(d.fields.get("available_balance"))
        if day is None or bal is None:
            continue
        out.setdefault(parts[-3], {})[day] = bal
    return {k: sorted(v.items()) for k, v in out.items()}


def select_rows(txs: list[dict]) -> tuple[list[dict], Counter]:
    """The transactions to bring in, before accounts are looked at: deleted rows, pending rows whose posted version
    is there, and split parents whose parts are there are left out (counted by reason)."""
    skipped: Counter = Counter()
    live = [t for t in txs if not (t.get("user_deleted") or t.get("plaid_deleted"))]
    skipped["deleted"] = len(txs) - len(live)
    ids = {t["_id"] for t in live}
    superseded = {t.get("pending_transaction_id") for t in live
                  if not t.get("pending") and isinstance(t.get("pending_transaction_id"), str)}
    split_parents = {t["_id"] for t in live
                     if isinstance(t.get("children_transaction_ids"), list)
                     and any(isinstance(c, str) and c in ids for c in t["children_transaction_ids"])}
    split_parents |= {t.get("parent_transaction_id") for t in live if t.get("parent_transaction_id") in ids}
    keep = []
    for t in live:
        if t["_id"] in split_parents:
            skipped["split_parent"] += 1
        elif t.get("pending") and (t["_id"] in superseded or t.get("posted_transaction_id") in ids):
            skipped["pending_duplicate"] += 1
        else:
            keep.append(t)
    return keep, skipped


def pair_transfers(rows: list[tuple[str, int, date, float]]) -> dict[str, str]:
    """Pairs the two sides of transfers between your accounts: (ref, account, day, amount) -> {ref: other ref}.
    Same amount, opposite sign, different accounts, dated at most TRANSFER_DAYS apart; the closest dates first."""
    by_cents: dict[int, list] = {}
    for r in rows:
        by_cents.setdefault(round(r[3] * 100), []).append(r)
    cands = []
    for cents, outs in by_cents.items():
        if cents >= 0:
            continue
        for a in outs:
            for b in by_cents.get(-cents, []):
                gap = abs((a[2] - b[2]).days)
                if a[1] != b[1] and gap <= TRANSFER_DAYS:
                    cands.append((gap, a[2], a[0], b[0]))
    pairs: dict[str, str] = {}
    for _, _, x, y in sorted(cands):
        if x not in pairs and y not in pairs:
            pairs[x], pairs[y] = y, x
    return pairs


# ---------------------------------------------------------------------------
# Writing (the workbook's way: upsert by source_ref, remove what's gone)
# ---------------------------------------------------------------------------


def mirrorable(s: Session) -> tuple[list[CopilotAccount], dict[str, str]]:
    """(the Copilot accounts to mirror, {id: reason} for the ones that aren't)."""
    from app.plugins.copilot_money import service
    from app.services import ledger as book
    from app.services.properties import linked_copilot_ids

    linked = linked_copilot_ids(s)
    keep, why = [], {}
    for a in s.exec(select(CopilotAccount).order_by(CopilotAccount.id)).all():
        if a.excluded_reason or a.id in linked or a.category not in book.ACCOUNT_CATEGORIES \
                or not service.included(s, a):
            why[a.id] = "excluded_account"
        else:
            keep.append(a)
    return keep, why


class Mirror:
    def __init__(self, s: Session, got: dict[str, list[FsDoc]], today: date | None = None):
        from app.services import ledger as book

        self.s, self.got, self.today = s, got, today or book.today()
        self.skipped: Counter = Counter()
        self.conflicts: list[str] = []
        self.accts: dict[str, LedgerAccount] = {}  # Copilot account id -> its mirror
        self.cat_ids: dict[str, int] = {}  # Copilot category id -> Category.id
        self.cats: dict[str, CatInfo] = {}
        self.tag_ids: dict[str, int] = {}  # Copilot tag id -> Tag.id
        self.why: dict[str, str] = {}

    # ---- accounts -----------------------------------------------------------------

    def accounts(self) -> None:
        from app.services.workbook import drop_account

        s = self.s
        keep, self.why = mirrorable(s)
        mine = {a.source_ref: a for a in s.exec(select(LedgerAccount).where(LedgerAccount.source == SOURCE)).all()}
        taken = {_key(a.name): a for a in s.exec(select(LedgerAccount).where(LedgerAccount.source != SOURCE)).all()}
        for c in keep:
            if _key(c.name) in taken:
                self.why[c.id] = "name_conflict"
                self.conflicts.append(c.name)
                continue
            a = mine.get(c.id) or LedgerAccount(name="", source=SOURCE, source_ref=c.id)
            want = {"name": c.name[:80], "institution": (c.institution or "")[:80] or None, "category": c.category,
                    "currency": c.currency or "USD", "counted": True, "closed": False}
            if a.id is None or any(getattr(a, k) != v for k, v in want.items()):
                for k, v in want.items():
                    setattr(a, k, v)
                a.updated_at = utcnow()
                s.add(a)
            self.accts[c.id] = a
        s.flush()
        for ref, a in mine.items():
            if ref not in self.accts:
                drop_account(s, a)  # left Copilot, excluded, or its name is now taken: removed with its rows
        s.flush()

    # ---- categories and tags ------------------------------------------------------------

    def categories(self, txs: list[dict]) -> None:
        from app.services import ledger as book

        s = self.s
        book.seed(s)  # the starter categories first, as when the Accounts page is opened (once, ever)
        self.cats = categories(self.got.get("categories", []), txs)
        rows = list(s.exec(select(Category).order_by(Category.id)).all())
        mine = {c.source_ref: c for c in rows if c.source == SOURCE and c.source_ref}
        seen: set[int] = set()
        for info in sorted(self.cats.values(), key=lambda c: (c.parent is not None, c.name.casefold(), c.id)):
            parent_id = self.cat_ids.get(info.parent) if info.parent else None
            if info.parent and parent_id is None:
                continue
            c = mine.get(info.id)
            if c is None:  # one of yours with the same name at the same level is used as it is (not taken over)
                c = next((x for x in rows if x.source != SOURCE and x.parent_id == parent_id
                          and _key(x.name) == _key(info.name)), None)
            if c is None:
                c = Category(name=info.name, kind=info.kind, parent_id=parent_id, source=SOURCE, source_ref=info.id,
                             emoji=info.emoji, color=info.color)
                s.add(c)
                s.flush()
                rows.append(c)
            elif c.source == SOURCE and (c.name, c.kind, c.parent_id, c.emoji, c.color) != \
                    (info.name, info.kind, parent_id, info.emoji, info.color):
                c.name, c.kind, c.parent_id, c.emoji, c.color = info.name, info.kind, parent_id, info.emoji, info.color
                s.add(c)
            self.cat_ids[info.id] = c.id
            seen.add(c.id)
        s.flush()
        self._drop_categories([c for c in mine.values() if c.id not in seen])

    def _drop_categories(self, gone: list[Category]) -> None:
        """Categories that left Copilot: deleted when nothing uses them, otherwise kept as yours (like the workbook's)."""
        s = self.s
        if not gone:
            return
        s.flush()
        from app.services.ledger import budgeted_category_ids
        used = set(s.exec(select(LedgerTx.category_id).where(LedgerTx.category_id.is_not(None)).distinct()).all())
        used |= budgeted_category_ids(s)
        kids = set(s.exec(select(Category.parent_id).where(Category.parent_id.is_not(None))).all())
        for c in sorted(gone, key=lambda c: c.parent_id is None):  # subcategories first
            if c.id in used or c.id in kids:
                c.source, c.source_ref = "manual", None
                s.add(c)
            else:
                for m in s.exec(select(PayeeMemory).where(PayeeMemory.category_id == c.id)).all():
                    s.delete(m)
                s.delete(c)
                s.flush()
                kids = set(s.exec(select(Category.parent_id).where(Category.parent_id.is_not(None))).all())

    def tags(self) -> None:
        from app.services import ledger as book

        s = self.s
        made = set(_made_tags(s))
        for d in self.got.get("tags", []):
            names = book._tag_names([d.fields.get("name")])
            if not names:
                continue
            color = looks.color_or_none(d.fields.get("hex_color"))
            t = book._tag(s, names[0], create=False)
            if t is None:
                t = book._tag(s, names[0], color=color)
                made.add(t.id)
            elif color and t.color is None:  # a tag from before tags had colors; one you colored keeps yours
                t.color = color
                s.add(t)
            self.tag_ids[d.path.split("/")[-1]] = t.id
        _set(s, TAGS_MADE, json.dumps(sorted(made)))

    # ---- transactions --------------------------------------------------------------------

    def transactions(self, txs: list[dict], convention: str) -> dict:
        from app.services import ledger as book

        s = self.s
        keep, skipped = select_rows(txs)
        self.skipped.update(skipped)
        want: dict[str, dict] = {}
        tags_of: dict[str, set[int]] = {}
        internal: list[tuple[str, int, date, float]] = []
        for t in keep:
            a = self.accts.get(t["_account"])
            if a is None:
                self.skipped[self.why.get(t["_account"], "excluded_account")] += 1
                continue
            day = _day(t.get("date")) or _day(t.get("original_date"))
            amt = _num(t.get("amount"))
            if day is None or amt is None:
                self.skipped["unreadable"] += 1
                continue
            if t["_id"] in want:
                continue
            amount = to_amount(amt, convention)
            cid = t.get("category_id") if isinstance(t.get("category_id"), str) else None
            info = self.cats.get(cid) if cid else None
            typ = tx_type(t.get("type"), amount, info)
            payee = (_text(t.get("name_override"), 120) or _text(t.get("name"), 120)
                     or _text(t.get("original_clean_name"), 120) or _text(t.get("original_name"), 120))
            want[t["_id"]] = {"account_id": a.id, "date": day, "amount": amount, "payee": payee,
                              "memo": _text(t.get("user_note"), 300) or None,
                              "category_id": self.cat_ids.get(cid) if cid else None, "type": typ,
                              "pending": bool(t.get("pending"))}
            tags_of[t["_id"]] = {self.tag_ids[x] for x in (t.get("tag_ids") or []) if isinstance(x, str) and x in self.tag_ids}
            if typ == "transfer" and t.get("type") == "internal_transfer":
                internal.append((t["_id"], a.id, day, amount))
        pairs = pair_transfers(internal)

        # Identical rows on a day are told apart by their order (like an import's dedupe hash).
        occ: Counter = Counter()
        for ref in sorted(want, key=lambda r: (want[r]["date"], r)):
            w = want[ref]
            k = (w["account_id"], w["date"], w["amount"], book.normalize_payee(w["payee"]))
            w["dedupe_hash"] = book.dedupe_hash(w["account_id"], w["date"], w["amount"], w["payee"], occ[k])
            occ[k] += 1

        have = {t.source_ref: t for t in s.exec(select(LedgerTx).where(LedgerTx.source == SOURCE)).all()}
        # A row that left the cache is kept (history); one the cache still shows but that isn't brought in any more
        # (deleted, posted, split, excluded) goes, and so does a pending row that is gone (it posted under a new id).
        seen = {t["_id"] for t in txs}
        gone = [t for ref, t in have.items() if ref not in want and (ref in seen or t.pending)]
        kept = sum(1 for ref, t in have.items() if ref not in want and ref not in seen and not t.pending)
        if gone:
            ids = [t.id for t in gone]
            for link in s.exec(select(LedgerTxTag).where(LedgerTxTag.tx_id.in_(ids))).all():
                s.delete(link)
            _drop_splits(s, ids)
            for t in s.exec(select(LedgerTx).where(LedgerTx.transfer_pair_id.in_(ids))).all():
                t.transfer_pair_id = None
                s.add(t)
            s.flush()
            for t in gone:
                s.delete(t)
            s.flush()
        # Rows brought in from a Copilot export (history.py, source_ref "csv:…") that the cache now shows too are
        # taken over under Copilot's own id instead of being added twice.
        from_csv: dict[tuple[int, date, int], list[LedgerTx]] = {}
        for ref, t in have.items():
            if ref.startswith("csv:"):
                from_csv.setdefault((t.account_id, t.date, round(t.amount * 100)), []).append(t)
        new = changed = adopted = 0
        rows: dict[str, LedgerTx] = {}
        for ref, w in want.items():
            t = have.get(ref)
            if t is None and not w["pending"]:
                same = from_csv.get((w["account_id"], w["date"], round(w["amount"] * 100)))
                if same:
                    t = same.pop(0)
                    t.source_ref, t.import_batch_id = ref, None
                    for k, v in w.items():
                        setattr(t, k, v)
                    t.updated_at = utcnow()
                    adopted += 1
                    s.add(t)
                    rows[ref] = t
                    continue
            if t is None:
                t = LedgerTx(source=SOURCE, source_ref=ref, **w)
                new += 1
            elif any(getattr(t, k) != v for k, v in w.items()):
                for k, v in w.items():
                    setattr(t, k, v)
                t.updated_at = utcnow()
                changed += 1
            else:
                rows[ref] = t
                continue
            s.add(t)
            rows[ref] = t
        s.flush()
        for ref, t in rows.items():
            other = rows.get(pairs.get(ref, ""))
            pid = other.id if other is not None else None
            if t.transfer_pair_id != pid:
                t.transfer_pair_id = pid
                s.add(t)
        ids = [t.id for t in rows.values()]
        links: dict[int, set[int]] = {}
        for i in range(0, len(ids), 500):
            for link in s.exec(select(LedgerTxTag).where(LedgerTxTag.tx_id.in_(ids[i:i + 500]))).all():
                links.setdefault(link.tx_id, set()).add(link.tag_id)
        for ref, t in rows.items():
            cur, wanted = links.get(t.id, set()), tags_of.get(ref, set())
            for tid in cur - wanted:
                s.delete(s.get(LedgerTxTag, (t.id, tid)))
            for tid in wanted - cur:
                s.add(LedgerTxTag(tx_id=t.id, tag_id=tid))
        s.flush()
        # Counts and dates over every row held here (the cache's and the ones kept after leaving it).
        held = s.exec(select(LedgerTx.account_id, LedgerTx.date).where(LedgerTx.source == SOURCE)).all()
        per = Counter(aid for aid, _ in held)
        span: dict[int, list[date]] = {}
        for aid, day in held:
            lo_hi = span.setdefault(aid, [day, day])
            lo_hi[0], lo_hi[1] = min(lo_hi[0], day), max(lo_hi[1], day)
        days = [day for _, day in held]
        return {"imported": len(held), "in_cache": len(want), "new": new, "changed": changed, "removed": len(gone),
                "kept": kept, "adopted": adopted, "pairs": sum(1 for r in rows if r in pairs) // 2, "per_account": per,
                "earliest": min(days).isoformat() if days else None, "latest": max(days).isoformat() if days else None,
                "first_last": {aid: (lo.isoformat(), hi.isoformat()) for aid, (lo, hi) in span.items()}}

    # ---- balances ----------------------------------------------------------------------

    def balances(self, history: dict[str, list[tuple[date, float]]]) -> None:
        """Copilot's balance history as balance points, and its current balance on the day it was read (or on the
        last transaction's day, if later), so the account here shows exactly the balance net worth counts. The
        opening balance is worked back from the first point, so earlier days add up too."""
        from app.services.networth import CATEGORIES

        s = self.s
        for cid, a in self.accts.items():
            c = s.get(CopilotAccount, cid)
            liab = CATEGORIES.get(a.category, CATEGORIES["other"])[2]

            def said(v: float) -> float:  # as the Accounts page stores it: the amount owed, for a debt
                return round(abs(v) if liab else v, 2) + 0.0

            pts = {d: said(v) for d, v in history.get(cid, []) if d <= self.today}
            last_tx = s.exec(select(LedgerTx.date).where(LedgerTx.account_id == a.id)
                             .order_by(LedgerTx.date.desc()).limit(1)).first()
            if c is not None:
                as_of = (c.balance_as_of.astimezone().date() if c.balance_as_of and c.balance_as_of.tzinfo
                         else c.balance_as_of.date() if c.balance_as_of else self.today)
                day = min(max(as_of, last_tx or as_of), self.today)
                pts = {d: v for d, v in pts.items() if d < day}
                pts[day] = said(c.balance)
            old = {p.date: p for p in s.exec(select(BalancePoint).where(BalancePoint.account_id == a.id)).all()}
            if c is not None:  # Copilot's own history wins from its first day on
                pts = {**self._seen(cid, a, {d: p.balance for d, p in old.items()}, min(pts)), **pts}
            for d, p in old.items():
                if d not in pts:
                    s.delete(p)
            for d, v in pts.items():
                p = old.get(d) or BalancePoint(account_id=a.id, date=d, balance=v, source=SOURCE)
                if p.id is None or p.balance != v:
                    p.balance, p.source = v, SOURCE
                    s.add(p)
            first_tx = s.exec(select(LedgerTx.date).where(LedgerTx.account_id == a.id)
                              .order_by(LedgerTx.date).limit(1)).first()
            if pts:
                d0 = min(pts)
                before = s.exec(select(LedgerTx.amount).where(LedgerTx.account_id == a.id, LedgerTx.date <= d0)).all()
                opening = round(pts[d0] - (-1.0 if liab else 1.0) * sum(before), 2) + 0.0
                start = min(d0, first_tx) if first_tx else d0
            else:
                opening, start = 0.0, first_tx or self.today
            if (a.opening_balance, a.opening_date) != (opening, start):
                a.opening_balance, a.opening_date = opening, start
                s.add(a)
        s.flush()

    def _seen(self, cid: str, a: LedgerAccount, old: dict[date, float], before: date) -> dict[date, float]:
        """Balances from before Copilot's own history of an account starts. One you update by hand in Copilot has none, or
        only the latest: what past syncs saw, from the points already here and the net worth history. One point per change."""
        from app.models import Snapshot
        from app.services.networth import CATEGORIES

        sign = -1.0 if CATEGORIES.get(a.category, CATEGORIES["other"])[2] else 1.0
        rows = self.s.exec(select(Snapshot.day, Snapshot.value_usd).where(
            Snapshot.kind == "copilot", Snapshot.ref == f"copilot:{cid}", Snapshot.currency == a.currency,
            Snapshot.day < before)).all()
        seen = {day: round(sign * v, 2) + 0.0 for day, v in rows}
        seen.update({d: v for d, v in old.items() if d < before})
        out: dict[date, float] = {}
        last = None
        for d in sorted(seen):
            if seen[d] != last:
                out[d] = last = seen[d]
        return out

    # ---- the whole thing ----------------------------------------------------------------

    def run(self) -> dict:
        txs = tx_rows(self.got.get("transactions", []))
        convention = detect_convention(txs)
        self.accounts()
        self.categories(txs)
        self.tags()
        res = self.transactions(txs, convention)
        self.balances(balance_points(self.got.get("balance_history", [])))
        from app.plugins.copilot_money import holdings

        res.update(holdings.mirror(self.s, self.accts, self.got, self.today))
        names = {a.id: a.name for a in self.accts.values()}
        per = res.pop("per_account")
        spans = res.pop("first_last")
        rep = {"at": utcnow().isoformat(), "convention": convention, **res,
               "accounts": sorted(({"id": aid, "name": names.get(aid, ""), "count": n, "first": spans[aid][0],
                                    "last": spans[aid][1]} for aid, n in per.items()), key=lambda x: -x["count"]),
               "mirrored": len(self.accts), "categories": len(self.cat_ids), "tags": len(self.tag_ids),
               "skipped": {k: int(self.skipped.get(k, 0)) for k in SKIP_REASONS},
               "conflicts": sorted(set(self.conflicts)), "error": None}
        _set(self.s, REPORT, json.dumps(rep))
        self.s.commit()
        log.info("Copilot transactions: %d in %d account(s) (%d new, %d changed, %d removed), %d skipped, "
                 "%d name conflict(s)", res["imported"], len(self.accts), res["new"], res["changed"], res["removed"],
                 sum(self.skipped.values()), len(set(self.conflicts)))
        return rep


def _drop_splits(s: Session, ids) -> None:
    from app.services.ledger import drop_splits

    drop_splits(s, ids)


def _made_tags(s: Session) -> list[int]:
    try:
        return [int(x) for x in json.loads(_get(s, TAGS_MADE) or "[]")]
    except (ValueError, TypeError):
        return []


def record_error(s: Session, message: str) -> None:
    """A failed read of the transactions: the last good rows stay, the report says what went wrong."""
    rep = report(s) or {}
    rep.pop("note", None)
    rep.pop("reasons", None)
    rep["error"] = message[:200]
    rep["error_at"] = utcnow().isoformat()
    _set(s, REPORT, json.dumps(rep))
    s.commit()


def remove_all(s: Session) -> dict:
    """Every row the transactions mirror wrote: its transactions, accounts (with their balances), the categories it
    owns that nothing else uses, and the tags it created that nothing uses. Your notes and tags (TxOverlay) stay.
    No commit."""
    from app.services.workbook import drop_account

    txs = list(s.exec(select(LedgerTx).where(LedgerTx.source == SOURCE)).all())
    if txs:
        ids = [t.id for t in txs]
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for link in s.exec(select(LedgerTxTag).where(LedgerTxTag.tx_id.in_(chunk))).all():
                s.delete(link)
            _drop_splits(s, chunk)
            for t in s.exec(select(LedgerTx).where(LedgerTx.transfer_pair_id.in_(chunk),
                                                   LedgerTx.source != SOURCE)).all():
                t.transfer_pair_id = None
                s.add(t)
        s.flush()
        for t in txs:
            s.delete(t)
        s.flush()
    accts = list(s.exec(select(LedgerAccount).where(LedgerAccount.source == SOURCE)).all())
    for a in accts:
        drop_account(s, a)
    m = Mirror(s, {})
    m._drop_categories(list(s.exec(select(Category).where(Category.source == SOURCE)).all()))
    used = set(s.exec(select(LedgerTxTag.tag_id).distinct()).all())
    noted = {n.casefold() for o in s.exec(select(TxOverlay)).all() for n in _names(o.tags)}
    dropped = 0
    for tid in _made_tags(s):
        t = s.get(Tag, tid)
        if t is not None and tid not in used and t.name.casefold() not in noted:
            s.delete(t)
            dropped += 1
    _set(s, TAGS_MADE, None)
    s.flush()
    return {"transactions": len(txs), "accounts": len(accts), "tags": dropped}


def _names(raw: str | None) -> list[str]:
    try:
        return [str(x) for x in json.loads(raw or "[]")]
    except ValueError:
        return []

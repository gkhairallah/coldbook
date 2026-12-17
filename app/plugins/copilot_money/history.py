"""Older Copilot history from Copilot's own CSV export ("Import older history", Settings → Plugins → Copilot Money).

The Copilot Mac app keeps only recent months on disk, so the live mirror (transactions.py) starts there. Copilot can
export every transaction to a CSV file (iPhone: Settings → Account → Export your transactions; Mac and web: the
Transactions tab). Its columns: date, name, amount, status, category, parent category, excluded, tags (", "
between them), type (regular | income | internal transfer), account, account mask, note, recurring. Amounts are
written the way Plaid writes them (money out positive), checked on the file's income rows like the live mirror.

Two steps, like the import wizard: `plan` reads the file and says, per account in the file, which Coldbook account it
goes to (matched by name; you can change it, make a new closed account for it, or skip it) and how many of its rows
are new; `run` imports. Nothing is merged twice: in each account a row is skipped when the account already has as
many rows with the same date and amount (the live mirror's, a hand-kept one's, or an earlier import's). Pending rows
are never imported (the posted version comes with a later sync).

Rows going into a Copilot-mirrored account are written as Copilot rows (source `copilot`, locked like the rest, your
notes and tags on them work the same way) with source_ref `csv:<hash>`. The live mirror keeps them (they are not in
its cache) and, when Copilot's cache later shows the same transaction, takes the row over under Copilot's own id
instead of adding it again. Rows going into any other account are ordinary imported rows (source `import`).

Everything written carries an ImportBatch (kind `copilot_csv`), so Accounts → Import → Undo removes it again.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date

from sqlmodel import Session, func, select

from app.models import Category, ImportBatch, LedgerAccount, LedgerTx, LedgerTxTag, Tag, utcnow
from app.services import ledger as book

KIND = "copilot_csv"
REF_PREFIX = "csv:"
REQUIRED = ("date", "name", "amount", "account")
MAX_ROWS = 200_000


class HistoryError(ValueError):
    """The file isn't a Copilot transactions export Coldbook can read (the message says why, for the person)."""


@dataclass
class Row:
    n: int  # line in the file (2 = the first row under the headings)
    day: date
    name: str
    amount: float  # as Copilot wrote it
    pending: bool
    category: str
    parent: str
    excluded: bool
    tags: list[str]
    type: str  # regular | income | internal transfer
    account: str
    mask: str
    note: str


@dataclass
class Parsed:
    rows: list[Row]
    convention: str  # plaid | account
    bad: int = 0  # rows without a readable date, amount or account
    accounts: dict[str, list[Row]] = field(default_factory=dict)  # account key -> its rows


def _clean(v) -> str:
    return re.sub(r"\s+", " ", str(v or "").replace("\xa0", " ")).strip()


def account_key(name: str, mask: str = "") -> str:
    return f"{_clean(name).casefold()}|{_clean(mask)}"


def _match_name(name: str) -> str:
    """Names compare without capitals, extra spaces, non-breaking spaces or a leading @ (Venmo handles)."""
    return _clean(name).lstrip("@").casefold()


def _day(v: str) -> date | None:
    v = _clean(v)
    try:
        return date.fromisoformat(v[:10])
    except ValueError:
        pass
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", v)
    if m:
        y = int(m.group(3))
        try:
            return date(y + 2000 if y < 100 else y, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    return None


def _num(v: str) -> float | None:
    v = _clean(v).replace("$", "").replace(",", "")
    if v.startswith("(") and v.endswith(")"):
        v = "-" + v[1:-1]
    try:
        return float(v)
    except ValueError:
        return None


def parse(data: bytes) -> Parsed:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        head = [_clean(h).casefold() for h in next(reader)]
    except StopIteration:
        raise HistoryError("The file is empty.") from None
    missing = [c for c in REQUIRED if c not in head]
    if missing:
        raise HistoryError("This doesn't look like a Copilot transactions export: it has no "
                           + ", ".join(f'"{c}"' for c in missing) + " column. Export your transactions from "
                           "Copilot (iPhone: Settings → Account → Export your transactions) and choose that file.")
    col = {h: i for i, h in enumerate(head)}

    def get(r: list[str], name: str) -> str:
        i = col.get(name)
        return r[i] if i is not None and i < len(r) else ""

    rows, bad = [], 0
    for n, r in enumerate(reader, start=2):
        if n > MAX_ROWS + 1:
            raise HistoryError(f"This file has more than {MAX_ROWS:,} transactions; export a shorter date range.")
        if not any(_clean(x) for x in r):
            continue
        day, amt, acct = _day(get(r, "date")), _num(get(r, "amount")), _clean(get(r, "account"))
        if day is None or amt is None or not acct:
            bad += 1
            continue
        rows.append(Row(n=n, day=day, name=_clean(get(r, "name"))[:120], amount=round(amt, 2),
                        pending=_clean(get(r, "status")).casefold() == "pending",
                        category=_clean(get(r, "category"))[:60], parent=_clean(get(r, "parent category"))[:60],
                        excluded=_clean(get(r, "excluded")).casefold() == "true",
                        tags=[t for t in (_clean(x) for x in get(r, "tags").split(",")) if t],
                        type=_clean(get(r, "type")).casefold().replace("_", " ") or "regular",
                        account=acct[:80], mask=_clean(get(r, "account mask"))[:8], note=_clean(get(r, "note"))[:300]))
    signs = Counter("neg" if r.amount < 0 else "pos" for r in rows if r.type == "income" and r.amount)
    out = Parsed(rows, "account" if signs["pos"] > signs["neg"] else "plaid", bad)
    for r in rows:
        out.accounts.setdefault(account_key(r.account, r.mask), []).append(r)
    if not rows:
        raise HistoryError("No transactions could be read from this file.")
    return out


def to_amount(r: Row, convention: str) -> float:
    return (-r.amount if convention == "plaid" else r.amount) + 0.0


def tx_type(r: Row, amount: float, cat_kind: str | None) -> str:
    if r.type == "internal transfer":
        return "transfer"
    if r.type == "income":
        return "income"
    if r.excluded:
        return "transfer"  # left out of spending in Copilot: so here too
    if amount > 0 and cat_kind == "income":
        return "income"
    return "expense"


# ---------------------------------------------------------------------------
# Which account each file account goes to
# ---------------------------------------------------------------------------


def _accounts(s: Session) -> list[LedgerAccount]:
    return list(s.exec(select(LedgerAccount).order_by(LedgerAccount.id)).all())


def suggest(s: Session, name: str) -> LedgerAccount | None:
    """The Coldbook account with this name (Copilot's mirror first)."""
    want = _match_name(name)
    hits = [a for a in _accounts(s) if _match_name(a.name) == want]
    hits.sort(key=lambda a: (a.source != "copilot", a.closed, a.id))
    return hits[0] if hits else None


def _existing_keys(s: Session, account_id: int) -> Counter:
    return Counter((d, round(a * 100)) for d, a in
                   s.exec(select(LedgerTx.date, LedgerTx.amount).where(LedgerTx.account_id == account_id)).all())


def _new_rows(s: Session, rows: list[Row], account_id: int | None, convention: str) -> tuple[list[Row], int, int]:
    """(rows to import, already here, pending) for one file account going to `account_id` (None = a new account)."""
    have = _existing_keys(s, account_id) if account_id else Counter()
    todo, dup, pending = [], 0, 0
    for r in sorted(rows, key=lambda r: (r.day, r.n)):
        if r.pending:
            pending += 1
            continue
        k = (r.day, round(to_amount(r, convention) * 100))
        if have[k] > 0:
            have[k] -= 1
            dup += 1
        else:
            todo.append(r)
    return todo, dup, pending


def plan(s: Session, parsed: Parsed) -> dict:
    """Per file account: its rows, dates, the suggested Coldbook account and how many rows are new. Writes nothing."""
    accts = []
    for key, rows in sorted(parsed.accounts.items(), key=lambda kv: -len(kv[1])):
        a = suggest(s, rows[0].account)
        todo, dup, pending = _new_rows(s, rows, a.id if a else None, parsed.convention)
        accts.append({"key": key, "name": rows[0].account, "mask": rows[0].mask, "rows": len(rows),
                      "first": min(r.day for r in rows).isoformat(), "last": max(r.day for r in rows).isoformat(),
                      "target": a.id if a else "skip", "new": len(todo), "already": dup, "pending": pending})
    targets = [{"id": a.id, "name": a.name, "copilot": a.source == "copilot", "closed": a.closed}
               for a in _accounts(s)]
    return {"accounts": accts, "targets": targets, "rows": len(parsed.rows), "unreadable": parsed.bad,
            "convention": parsed.convention, "first": min(r.day for r in parsed.rows).isoformat(),
            "last": max(r.day for r in parsed.rows).isoformat()}


def counts(s: Session, parsed: Parsed, mapping: dict) -> list[dict]:
    """New / already-here counts for a chosen mapping (the preview refreshes as you change a row)."""
    out = []
    for key, rows in parsed.accounts.items():
        t = mapping.get(key, "skip")
        if t == "skip":
            out.append({"key": key, "new": 0, "already": 0, "pending": sum(r.pending for r in rows)})
            continue
        todo, dup, pending = _new_rows(s, rows, None if t == "new" else int(t), parsed.convention)
        out.append({"key": key, "new": len(todo), "already": dup, "pending": pending})
    return out


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _guess_category(name: str) -> str:
    n = name.casefold()
    if re.search(r"\b(card|visa|amex|mastercard|credit)\b", n):
        return "credit"
    if re.search(r"\b(mortgage|loan)\b", n):
        return "loan"
    if re.search(r"\b(401k|ira|retirement|pension)\b", n):
        return "retirement"
    if re.search(r"\b(invest|brokerage|holdings)\b", n):
        return "investment"
    return "cash"


class _Writer:
    def __init__(self, s: Session, parsed: Parsed, batch: ImportBatch):
        self.s, self.p, self.batch = s, parsed, batch
        self.stamp = batch.created_at
        self.cats: dict[tuple[str, str], Category] = {}
        self.kinds = self._kinds()
        self.made_cats = 0
        self.made_accounts = 0

    def _kinds(self) -> dict[str, str]:
        """A category whose rows are mostly income is an income category."""
        c: dict[str, Counter] = {}
        for r in self.p.rows:
            if r.category:
                c.setdefault(r.category.casefold(), Counter())[r.type == "income"] += 1
        return {k: ("income" if v[True] > v[False] else "expense") for k, v in c.items()}

    def _find(self, name: str, parent_id: int | None) -> Category | None:
        q = select(Category).where(func.lower(Category.name) == name.casefold())
        q = q.where(Category.parent_id == parent_id) if parent_id is not None else q
        hits = list(self.s.exec(q).all())
        hits.sort(key=lambda c: (c.archived, c.parent_id is not None if parent_id is None else False, c.id))
        return hits[0] if hits else None

    def category(self, name: str, parent: str) -> Category | None:
        if not name:
            return None
        key = (name.casefold(), parent.casefold())
        if key in self.cats:
            return self.cats[key]
        kind = self.kinds.get(name.casefold(), "expense")
        top = None
        if parent and parent.casefold() != name.casefold():
            top = self._find(parent, None)
            top = top if top is not None and top.parent_id is None else None
            if top is None:
                top = Category(name=parent, kind=kind, source="import", import_batch_id=self.batch.id)
                self.s.add(top)
                self.s.flush()
                self.made_cats += 1
        c = self._find(name, top.id) if top is not None else self._find(name, None)
        if c is None:
            c = Category(name=name, kind=top.kind if top is not None else kind, parent_id=top.id if top else None,
                         source="import", import_batch_id=self.batch.id)
            self.s.add(c)
            self.s.flush()
            self.made_cats += 1
        self.cats[key] = c
        return c

    def account(self, rows: list[Row]) -> LedgerAccount:
        name = rows[0].account
        taken = {_match_name(a.name) for a in _accounts(self.s)}
        label, n = name, 2
        while _match_name(label) in taken:
            label, n = f"{name} ({n})", n + 1
        a = LedgerAccount(name=label[:80], institution=None, category=_guess_category(name), closed=True,
                          opening_balance=0.0, opening_date=min(r.day for r in rows), source="import",
                          import_batch_id=self.batch.id, notes="From a Copilot export", updated_at=self.stamp)
        self.s.add(a)
        self.s.flush()
        self.made_accounts += 1
        return a

    def rows(self, account: LedgerAccount, rows: list[Row]) -> list[tuple[LedgerTx, Row]]:
        mirrored = account.source == "copilot"
        occ: Counter = Counter()
        hashes = set(self.s.exec(select(LedgerTx.dedupe_hash).where(LedgerTx.account_id == account.id)).all())
        out = []
        for r in rows:
            amount = to_amount(r, self.p.convention)
            cat = self.category(r.category, r.parent)
            typ = tx_type(r, amount, cat.kind if cat is not None else None)
            k = (r.day, amount, book.normalize_payee(r.name))
            h = book.dedupe_hash(account.id, r.day, amount, r.name, occ[k])
            occ[k] += 1
            while h in hashes:
                h = book.dedupe_hash(account.id, r.day, amount, r.name, occ[k])
                occ[k] += 1
            hashes.add(h)
            ref = REF_PREFIX + hashlib.sha1(f"{account.id}|{h}".encode()).hexdigest()[:24]
            t = LedgerTx(account_id=account.id, date=r.day, amount=amount, payee=r.name, memo=r.note or None,
                         category_id=cat.id if cat is not None else None, type=typ, pending=False,
                         source="copilot" if mirrored else "import", source_ref=ref if mirrored else None,
                         import_batch_id=self.batch.id, dedupe_hash=h, created_at=self.stamp, updated_at=self.stamp)
            self.s.add(t)
            out.append((t, r))
        self.s.flush()
        for t, r in out:
            for name in book._tag_names(r.tags):
                tag = book._tag(self.s, name)
                self.s.add(LedgerTxTag(tx_id=t.id, tag_id=tag.id))
        return out


def run(s: Session, parsed: Parsed, mapping: dict, file_name: str = "transactions.csv", digest: str = "") -> dict:
    """Import with this mapping ({file account key: Coldbook account id | "new" | "skip"})."""
    from app.plugins.copilot_money.transactions import pair_transfers

    valid = {a.id for a in _accounts(s)}
    batch = ImportBatch(kind=KIND, file_name=file_name[:200], file_hash=digest)
    s.add(batch)
    s.flush()
    w = _Writer(s, parsed, batch)
    written: list[tuple[LedgerTx, Row]] = []
    per: dict[str, int] = {}
    skipped = Counter()
    try:
        for key, rows in parsed.accounts.items():
            t = mapping.get(key, "skip")
            if t == "skip":
                skipped["account_skipped"] += len(rows)
                continue
            if t != "new":
                try:
                    t = int(t)
                except (TypeError, ValueError):
                    raise HistoryError("Pick an account for every line, or Skip.") from None
                if t not in valid:
                    raise HistoryError("One of the chosen accounts no longer exists. Start again.")
            todo, dup, pending = _new_rows(s, rows, None if t == "new" else t, parsed.convention)
            skipped["already_here"] += dup
            skipped["pending"] += pending
            if not todo:
                continue
            acct = w.account(rows) if t == "new" else s.get(LedgerAccount, t)
            got = w.rows(acct, todo)
            written += got
            per[acct.name] = per.get(acct.name, 0) + len(got)
        internal = [(str(t.id), t.account_id, t.date, t.amount) for t, r in written if r.type == "internal transfer"]
        by_id = {str(t.id): t for t, _ in written}
        pairs = pair_transfers(internal)
        for ref, other in pairs.items():
            by_id[ref].transfer_pair_id = by_id[other].id
            s.add(by_id[ref])
        res = {"new": len(written), "already_here": skipped["already_here"], "pending": skipped["pending"],
               "skipped": skipped["account_skipped"], "categories": w.made_cats, "accounts": w.made_accounts,
               "pairs": len(pairs) // 2, "per_account": per}
        batch.counts = json.dumps({"transactions": {"new": len(written), "changed": 0, "unchanged": skipped["already_here"],
                                                    "removed": 0, "skipped": skipped["pending"] + skipped["account_skipped"]},
                                   "accounts": {"new": w.made_accounts}, "categories": {"new": w.made_cats}})
        s.add(batch)
        s.commit()
    except Exception:
        s.rollback()
        raise
    from app.services import workbook

    return {**res, "batch": workbook.batch_view(batch)}


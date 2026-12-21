"""Spending and cash flow: where money came from and went over a period, against an earlier one.

Built from the transactions kept on the Accounts page (app/services/ledger.py), whatever wrote them: by hand,
an import, a linked workbook. Nothing here is stored; every number is worked out from the transactions on read.

What counts
  income     rows of type `income`: their amounts added up (a reversed deposit nets against it)
  spending   rows of type `expense`: minus their amounts added up, so a purchase (negative, money out of the
             account) adds to spending and a refund (positive, in an expense category) nets against it.
             A category whose refunds outweigh its purchases shows as a net refund (a negative amount).
  left out   `transfer` rows (moves between your own accounts, card payments) and `trade` rows. They are in the
             cash flow by account and in `reconciliation`, never in income or spending.
  A credit card works like any account: a purchase is a negative amount on the card (spending), paying the
  card is a transfer (left out), so nothing is counted twice.

  For any period:  income - spending + transfers + trades = the sum of every included transaction amount.

Which accounts
  USD accounts only, like the totals of the Transactions list; accounts in another currency are listed in
  `excluded`. Closed accounts and accounts not counted in net worth ARE included: the Transactions list totals
  count them too, and money spent from an account doesn't stop being spent when the account closes.
  Pending rows are included and also added up apart in `pending_usd`. Rows dated after today are left out.

Views (all / mine / ent:<ids>): each transaction is scaled by its account's share (`ownership.Shares`, key
`ledger_account:<id>`, or `copilot:<id>` for an account mirrored from Copilot Money), like balances are.

Periods (calendar ones run to today) and what they are compared with (`compare=previous`):
  this_week      Monday to today            the same weekdays of the week before
  this_month     the 1st to today           the same days of the month before (to its last day at most)
  this_quarter   quarter start to today     the same number of days from the start of the quarter before
  this_year      Jan 1 to today             Jan 1 to the same date of the year before
  last_30/90/365 that many days to today    the same number of days right before
  last_month, last_quarter, last_year       the full month, quarter or year before that
  custom         from..to                   whole months: the same number of months before; else the same
                                            number of days right before
`compare=year_ago` is the same dates one year earlier (Feb 29 becomes Feb 28; a range of whole months stays
whole months). When no transaction at all is dated in the comparison period, `compare.available` is false and
no change is given (rather than -100%).
"""
from __future__ import annotations

import calendar
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import func
from sqlmodel import Session, select

from app.models import Category, LedgerAccount, LedgerTx, LedgerTxTag, Tag
from app.services import ledger as book
from app.services import looks, ownership, region

PERIODS = {"this_week": "This week", "this_month": "This month", "this_quarter": "This quarter",
           "this_year": "This year", "last_30": "Last 30 days", "last_90": "Last 90 days",
           "last_365": "Last 365 days", "last_month": "Last month", "last_quarter": "Last quarter",
           "last_year": "Last year", "custom": "Custom range"}
COMPARE = {"previous": "Previous period", "year_ago": "A year ago", "none": "Off"}
WEEK_START = 0  # Monday (date.weekday()); the app has no setting for it
MONTHS = 13  # the monthly series: this month and the twelve before
TOP_SERIES = 6  # categories with their own monthly series
TOP = 8  # payees and largest transactions listed
NO_CATEGORY = "No category"
# A category without a color of its own gets one from its name (app/services/looks.py); no category is gray.
GRAY = "#94a3b8"


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------


def _month_start(d: date, back: int = 0) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 - back, 12)
    return date(y, m + 1, 1)


def _month_end(d: date) -> date:
    return date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])


def _quarter_start(d: date, back: int = 0) -> date:
    return _month_start(date(d.year, 3 * ((d.month - 1) // 3) + 1, 1), 3 * back)


def _year_before(d: date) -> date:
    return date(d.year - 1, d.month, min(d.day, calendar.monthrange(d.year - 1, d.month)[1]))


def period_range(period: str, today: date, start: date | None = None, end: date | None = None) -> tuple[date, date]:
    """(first day, last day) of a period, both included. Never runs past `today`."""
    if period == "this_week":
        return today - timedelta(days=(today.weekday() - WEEK_START) % 7), today
    if period == "this_month":
        return today.replace(day=1), today
    if period == "this_quarter":
        return _quarter_start(today), today
    if period == "this_year":
        return date(today.year, 1, 1), today
    if period in ("last_30", "last_90", "last_365"):
        return today - timedelta(days=int(period[5:]) - 1), today
    if period == "last_month":
        first = _month_start(today, 1)
        return first, _month_end(first)
    if period == "last_quarter":
        first = _quarter_start(today, 1)
        return first, _month_end(_month_start(first, -2))
    if period == "last_year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    if period == "custom":
        if start is None or end is None:
            raise ValueError("Choose both dates of the range")
        if start > end:
            raise ValueError("The range ends before it starts")
        if start > today:
            raise ValueError("The range starts in the future")
        return start, min(end, today)
    raise ValueError("period is one of " + ", ".join(PERIODS))


def compare_range(period: str, mode: str, start: date, end: date) -> tuple[date, date] | None:
    """The period `start`..`end` is compared with; None when comparing is off. See the module docstring."""
    if mode not in COMPARE:
        raise ValueError("compare is one of " + ", ".join(COMPARE))
    if mode == "none":
        return None
    whole_months = start.day == 1 and end == _month_end(end)
    if mode == "year_ago":
        e = _year_before(end)
        return _year_before(start), _month_end(e) if whole_months else e
    days = end - start
    if period == "this_week":
        return start - timedelta(days=7), end - timedelta(days=7)
    if period == "this_month":
        first = _month_start(start, 1)
        return first, min(first + days, _month_end(first))
    if period == "this_quarter":
        first = _quarter_start(start, 1)
        return first, min(first + days, start - timedelta(days=1))
    if period == "this_year":
        return _year_before(start), _year_before(end)
    if whole_months:  # last month, quarter, year, or a custom range of whole months
        n = (end.year - start.year) * 12 + end.month - start.month + 1
        return _month_start(start, n), start - timedelta(days=1)
    return start - days - timedelta(days=1), start - timedelta(days=1)


# ---------------------------------------------------------------------------
# Reading the transactions
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Row:
    """One transaction as the report counts it: `amount` is already scaled to the view."""

    id: int
    day: date
    amount: float
    type: str
    top: int | None  # top-level category id
    sub: int | None  # its subcategory id, if the transaction sits in one
    tags: tuple[str, ...]
    payee: str
    memo: str | None
    account_id: int
    pending: bool
    part: int = 0  # a split transaction gives one Row per line: 1, 2, ... (0: not split)


@dataclass
class Loaded:
    rows: list[Row]
    accounts: dict[int, LedgerAccount]
    factors: dict[int, float]
    cats: dict[int, Category]
    foreign: list[tuple[int, date]]  # (account, day) of rows left out for their currency
    first_day: date | None  # the earliest transaction in an account in your currency, whatever the view


def _ids(v) -> set[int]:
    """One id, several, or none (None / empty) as a set."""
    if v is None:
        return set()
    return {int(x) for x in (v if isinstance(v, (list, tuple, set)) else [v]) if str(x).strip() != ""}


def _tags(v) -> set[str]:
    if v is None:
        return set()
    items = v if isinstance(v, (list, tuple, set)) else [v]
    return {t.strip().lstrip("#").casefold() for t in items if t and t.strip().lstrip("#")}


def load(s: Session, view: str = "all", since: date | None = None, until: date | None = None,
         account=None, tag=None, category=None) -> Loaded:
    """The transactions the report counts, dated `since`..`until`, each scaled by its account's share.
    `account`, `tag` and `category` each take one value or a list: a row passes when its account is one of the
    accounts, it carries any of the tags, and its category is one of the categories (a top-level category takes
    in its subcategories; 0 means no category). Filters left empty pass everything."""
    sh = ownership.Shares(s, view)
    accts = {a.id: a for a in s.exec(select(LedgerAccount)).all()}
    cats = {c.id: c for c in s.exec(select(Category)).all()}
    until = until or book.today()
    cond = [LedgerTx.date <= until]
    acc_ids = _ids(account)
    if acc_ids:
        cond.append(LedgerTx.account_id.in_(acc_ids))
    first = s.exec(select(func.min(LedgerTx.date)).join(LedgerAccount, LedgerAccount.id == LedgerTx.account_id)
                   .where(*cond, LedgerAccount.currency == region.currency(),
                          LedgerAccount.source.not_in(book.hidden_sources()))).one()
    if since is not None:
        cond.append(LedgerTx.date >= since)
    txs = s.exec(select(LedgerTx).where(*cond).order_by(LedgerTx.date, LedgerTx.id)).all()
    tag_of: dict[int, list[str]] = {}
    for tid, name in s.exec(select(LedgerTxTag.tx_id, Tag.name).join(Tag, Tag.id == LedgerTxTag.tag_id)
                            .order_by(func.lower(Tag.name))).all():
        tag_of.setdefault(tid, []).append(name)
    # Your own tags on locked rows (TxOverlay) count like any tag, as in the Transactions list.
    overlays = {(o.source, o.source_ref): names for o, names in book._overlays(s)} \
        if any(book.is_locked(t) for t in txs) else {}
    want = _tags(tag)
    cat_ids = _ids(category)
    lines = book.split_lines(s, [t.id for t in txs]) if txs else {}
    factors: dict[int, float] = {}
    rows, foreign = [], []
    for t in txs:
        a = accts.get(t.account_id)
        if a is None or a.source in book.hidden_sources():
            continue
        if a.id not in factors:
            factors[a.id] = sh.factor(book.own_key(a))
        f = factors[a.id]
        if sh.filtering and f == 0:
            continue
        names = tag_of.get(t.id, [])
        if book.is_locked(t):
            have = {n.casefold() for n in names}
            names = names + [n for n in overlays.get((t.source, t.source_ref), []) if n.casefold() not in have]
        if want and not want & {n.casefold() for n in names}:
            continue
        if a.currency != region.currency():
            foreign.append((a.id, t.date))
            continue
        # A split transaction counts as its lines, each in its own category (see app/models.py TxSplit).
        parts = [(n, x.category_id, x.amount, x.memo or t.memo) for n, x in enumerate(lines[t.id], 1)] \
            if book.split_ok(t, lines.get(t.id)) else [(0, t.category_id, t.amount, t.memo)]
        for part, cid, amount, memo in parts:
            c = cats.get(cid)
            parent = cats.get(c.parent_id) if c is not None and c.parent_id else None
            if cat_ids and not ((c is None and 0 in cat_ids) or (c is not None and c.id in cat_ids)
                                or (parent is not None and parent.id in cat_ids)):
                continue
            typ = t.type if not part else book.default_type(amount, c)
            rows.append(Row(id=t.id, day=t.date, amount=amount * f, type=typ,
                            top=parent.id if parent else c.id if c else None, sub=c.id if parent else None,
                            tags=tuple(names), payee=t.payee, memo=memo, account_id=a.id, pending=t.pending, part=part))
    return Loaded(rows=rows, accounts=accts, factors=factors, cats=cats, foreign=foreign, first_day=first)


# ---------------------------------------------------------------------------
# The math (no database below this line)
# ---------------------------------------------------------------------------


def _between(rows: list[Row], span: tuple[date, date] | None) -> list[Row]:
    return [r for r in rows if span[0] <= r.day <= span[1]] if span else []


def income_of(rows: list[Row]) -> float:
    return sum(r.amount for r in rows if r.type == "income")


def spending_of(rows: list[Row]) -> float:
    return -sum(r.amount for r in rows if r.type == "expense")


def _r(x: float) -> float:
    return round(x, 2) + 0.0  # never -0.0


def _pct(change: float, base: float) -> float | None:
    return round(change / abs(base) * 100, 1) if abs(base) >= 0.005 else None


def _vs(value: float, compare: float | None) -> dict:
    """A number with what it was in the comparison period. `compare` None: nothing to compare with."""
    if compare is None:
        return {"value": _r(value), "compare": None, "change": None, "change_pct": None}
    return {"value": _r(value), "compare": _r(compare), "change": _r(value - compare),
            "change_pct": _pct(value - compare, compare)}


def _rate(income: float, spending: float) -> float | None:
    return round((income - spending) / income * 100, 1) if income > 0.005 else None


def headline(cur: list[Row], prev: list[Row] | None) -> dict:
    inc, sp = income_of(cur), spending_of(cur)
    p_inc, p_sp = (income_of(prev), spending_of(prev)) if prev is not None else (None, None)
    rate = _rate(inc, sp)
    p_rate = _rate(p_inc, p_sp) if prev is not None else None
    return {"income": _vs(inc, p_inc), "spending": _vs(sp, p_sp),
            "net": _vs(inc - sp, None if prev is None else p_inc - p_sp),
            "savings_rate": {"value": rate, "compare": p_rate,  # change in percentage points
                             "change": round(rate - p_rate, 1) if rate is not None and p_rate is not None else None}}


def color_of(cats: dict[int, Category], top: int | None) -> str:
    """The category's own color (the one shown on the Accounts page), or one picked by its name."""
    if top is None or top not in cats:
        return GRAY
    return cats[top].color or looks.name_color(cats[top].name)


def emoji_of(cats: dict[int, Category], cid: int | None) -> str | None:
    """Its own emoji, else its parent's (like the Accounts page)."""
    c = cats.get(cid) if cid is not None else None
    if c is None:
        return None
    p = cats.get(c.parent_id) if c.parent_id is not None else None
    return c.emoji or (p.emoji if p else None)


def breakdown(cur: list[Row], prev: list[Row] | None, cats: dict[int, Category], kind: str) -> dict:
    """Spending (kind "expense") or income by top-level category, children nested, largest first. Amounts are
    positive for the usual direction; a negative spending amount is a net refund. `share_pct` is the share of
    the categories that have something to share (net refunds aside), so the shares add up to 100."""
    sign = -1.0 if kind == "expense" else 1.0

    def sums(rows):
        top, sub, n = defaultdict(float), defaultdict(float), Counter()
        for r in rows:
            if r.type == kind:
                top[r.top] += sign * r.amount
                sub[(r.top, r.sub)] += sign * r.amount
                n[r.top] += 1
                n[(r.top, r.sub)] += 1
        return top, sub, n

    top, sub, n = sums(cur)
    p_top, p_sub, _ = sums(prev) if prev is not None else ({}, {}, None)
    total = sum(top.values())
    base = sum(v for v in top.values() if v > 0)
    out = []
    for t in sorted(set(top) | {k for k, v in p_top.items() if abs(v) >= 0.005}, key=lambda k: (k is None, k or 0)):
        amount = top.get(t, 0.0)
        c = cats.get(t)
        row = {"id": t, "name": c.name if c else NO_CATEGORY, "uncategorized": t is None, "color": color_of(cats, t),
               "emoji": emoji_of(cats, t),
               "amount": _r(amount), "share_pct": round(amount / base * 100, 1) if amount > 0 and base > 0 else None,
               "count": n[t], "net_refund": kind == "expense" and amount <= -0.005,
               **{k: v for k, v in _vs(amount, p_top.get(t, 0.0) if prev is not None else None).items() if k != "value"},
               "children": []}
        keys = {k for k in sub if k[0] == t} | {k for k, v in p_sub.items() if k[0] == t and abs(v) >= 0.005}
        if t is not None and any(k[1] is not None for k in keys):
            for k in keys:
                a = sub.get(k, 0.0)
                kid = cats.get(k[1])
                row["children"].append({
                    "id": k[1] or t, "name": kid.name if kid else "Not in a subcategory", "direct": k[1] is None,
                    "emoji": emoji_of(cats, k[1]) if k[1] is not None else None,
                    "amount": _r(a), "share_pct": round(a / base * 100, 1) if a > 0 and base > 0 else None,
                    "count": n[k], "net_refund": kind == "expense" and a <= -0.005,
                    **{x: v for x, v in _vs(a, p_sub.get(k, 0.0) if prev is not None else None).items() if x != "value"}})
            row["children"].sort(key=lambda r: (-r["amount"], r["name"].casefold()))
        out.append(row)
    out.sort(key=lambda r: (-r["amount"], r["name"].casefold()))
    return {"total": _r(total), "compare_total": _r(sum(p_top.values())) if prev is not None else None,
            "categories": out}


def by_tag(cur: list[Row], prev: list[Row] | None, colors: dict[str, str] | None = None) -> list[dict]:
    """Spending and income under each tag. A transaction with several tags counts under each of them. `colors`:
    lower-case tag name -> its color."""
    colors = colors or {}

    def sums(rows):
        sp, inc, n = defaultdict(float), defaultdict(float), Counter()
        for r in rows:
            if r.type in ("income", "expense"):
                for name in r.tags:
                    (inc if r.type == "income" else sp)[name] += r.amount if r.type == "income" else -r.amount
                    n[name] += 1
        return sp, inc, n

    sp, inc, n = sums(cur)
    p_sp = sums(prev)[0] if prev is not None else None
    out = [{"name": name, "count": n[name], "income": _r(inc.get(name, 0.0)),
            "color": colors.get(name.casefold()) or looks.name_color(name),
            **{("spending" if k == "value" else k): v
               for k, v in _vs(sp.get(name, 0.0), p_sp.get(name, 0.0) if p_sp is not None else None).items()}}
           for name in n]
    return sorted(out, key=lambda t: (-t["spending"], -t["income"], t["name"].casefold()))


def top_payees(cur: list[Row], prev: list[Row] | None, limit: int = TOP) -> list[dict]:
    """Who the spending went to, by payee whatever its spelling ("TRADER JOE'S #552" is "Trader Joe's")."""

    def sums(rows):
        total, n, names = defaultdict(float), Counter(), defaultdict(Counter)
        for r in rows:
            if r.type == "expense":
                key = book.normalize_payee(r.payee)
                total[key] -= r.amount
                n[key] += 0 if r.part > 1 else 1  # a split transaction is one payment
                names[key][r.payee] += 1
        return total, n, names

    total, n, names = sums(cur)
    p_total = sums(prev)[0] if prev is not None else None
    out = [{"key": key, "payee": names[key].most_common(1)[0][0] if key else "", "count": n[key],
            **{("total" if k == "value" else k): v
               for k, v in _vs(total[key], p_total.get(key, 0.0) if p_total is not None else None).items()}}
           for key in total]
    return sorted(out, key=lambda p: (-p["total"], p["key"]))[:limit]


def cat_name(cats: dict[int, Category], r: Row) -> str | None:
    """ "Food › Groceries", like the Transactions list."""
    names = [cats[i].name for i in (r.top, r.sub) if i is not None and i in cats]
    return " › ".join(names) or None


def largest(cur: list[Row], loaded: Loaded, limit: int = TOP) -> list[dict]:
    rows = sorted((r for r in cur if r.type == "expense" and r.amount < 0), key=lambda r: (r.amount, r.day, r.id))
    return [{"id": r.id, "key": f"{r.id}-{r.part}", "split": r.part > 0, "date": r.day.isoformat(), "payee": r.payee, "amount": _r(-r.amount),
             "category": cat_name(loaded.cats, r), "category_id": r.sub or r.top,
             "category_emoji": emoji_of(loaded.cats, r.sub or r.top),
             "category_color": color_of(loaded.cats, r.top) if r.top is not None else None,
             "account": loaded.accounts[r.account_id].name, "account_id": r.account_id, "pending": r.pending}
            for r in rows[:limit]]


def monthly(rows: list[Row], cats: dict[int, Category], today: date, span: tuple[date, date]) -> dict:
    """Income, spending and net for each of the last MONTHS months (this month to date), whatever the selected
    period, and the same for the TOP_SERIES biggest spending categories. `selected` marks the months the
    selected period touches."""
    firsts = [_month_start(today, MONTHS - 1 - i) for i in range(MONTHS)]
    index = {(d.year, d.month): i for i, d in enumerate(firsts)}
    inc, sp = [0.0] * MONTHS, [0.0] * MONTHS
    per_cat: dict[int | None, list[float]] = defaultdict(lambda: [0.0] * MONTHS)
    for r in rows:
        i = index.get((r.day.year, r.day.month))
        if i is None:
            continue
        if r.type == "income":
            inc[i] += r.amount
        elif r.type == "expense":
            sp[i] -= r.amount
            per_cat[r.top][i] -= r.amount
    top = sorted(per_cat, key=lambda k: -sum(per_cat[k]))[:TOP_SERIES]
    return {
        "months": [d.strftime("%Y-%m") for d in firsts],
        "income": [_r(v) for v in inc], "spending": [_r(v) for v in sp],
        "net": [_r(a - b) for a, b in zip(inc, sp)],
        "selected": [d <= span[1] and _month_end(d) >= span[0] for d in firsts],
        "to_date": today.isoformat(),  # the last month is only this far along
        "categories": [{"id": k, "name": cats[k].name if k in cats else NO_CATEGORY, "color": color_of(cats, k),
                        "emoji": emoji_of(cats, k),
                        "values": [_r(v) for v in per_cat[k]]} for k in top if sum(per_cat[k]) > 0],
    }


def cash_flow(cur: list[Row], loaded: Loaded) -> list[dict]:
    """Per account: money in and out (income and spending rows by their sign), transfers in and out (transfers
    and trades), and the net of all four, which is how far its transactions moved the balance."""
    acc: dict[int, dict] = {}
    for r in cur:
        a = acc.setdefault(r.account_id, {"in": 0.0, "out": 0.0, "transfers_in": 0.0, "transfers_out": 0.0, "count": 0})
        moved = r.type in book.NOT_SPENDING
        a[("transfers_" if moved else "") + ("in" if r.amount > 0 else "out")] += abs(r.amount)
        a["count"] += 1
    out = []
    for aid, v in acc.items():
        a = loaded.accounts[aid]
        out.append({"id": aid, "name": a.name, "institution": a.institution, "category": a.category, "closed": a.closed,
                    "counted": a.counted, "share_pct": round(loaded.factors.get(aid, 1.0) * 100, 4),
                    "in": _r(v["in"]), "out": _r(v["out"]), "transfers_in": _r(v["transfers_in"]),
                    "transfers_out": _r(v["transfers_out"]), "count": v["count"],
                    "net": _r(v["in"] - v["out"] + v["transfers_in"] - v["transfers_out"])})
    return sorted(out, key=lambda a: (-(a["in"] + a["out"] + a["transfers_in"] + a["transfers_out"]), a["id"]))


def reconciliation(cur: list[Row]) -> dict:
    """income - spending + transfers + trades = total, the sum of every included transaction amount."""
    return {"income": _r(income_of(cur)), "spending": _r(spending_of(cur)),
            "transfers": _r(sum(r.amount for r in cur if r.type == "transfer")),
            "trades": _r(sum(r.amount for r in cur if r.type == "trade")),
            "total": _r(sum(r.amount for r in cur)), "count": len(cur)}


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


@dataclass
class _Ctx:
    loaded: Loaded
    today: date
    period: str
    span: tuple[date, date]
    mode: str
    cmp_span: tuple[date, date] | None
    cur: list[Row]
    prev: list[Row] | None  # None: comparing is off, or the comparison period has no transactions


def _context(s: Session, view: str, period: str, compare: str, account, tag,
             start: date | None, end: date | None, today: date | None, category=None) -> _Ctx:
    today = today or book.today()
    if period not in PERIODS:
        raise ValueError("period is one of " + ", ".join(PERIODS))
    span = period_range(period, today, start, end)
    cmp_span = compare_range(period, compare, *span)
    since = min([span[0], _month_start(today, MONTHS - 1)] + ([cmp_span[0]] if cmp_span else []))
    loaded = load(s, view, since, today, account, tag, category)
    prev = _between(loaded.rows, cmp_span)
    return _Ctx(loaded=loaded, today=today, period=period, span=span, mode=compare, cmp_span=cmp_span,
                cur=_between(loaded.rows, span), prev=prev if cmp_span and prev else None)


def report(s: Session, view: str = "all", period: str = "this_month", compare: str = "previous",
           account=None, tag=None, start: date | None = None, end: date | None = None,
           today: date | None = None, category=None) -> dict:
    c = _context(s, view, period, compare, account, tag, start, end, today, category)
    L, cur, prev = c.loaded, c.cur, c.prev
    sp = breakdown(cur, prev, L.cats, "expense")
    unc = next((r for r in sp["categories"] if r["uncategorized"]), None)
    pending = [r for r in cur if r.pending and r.type in ("income", "expense")]
    foreign = Counter(aid for aid, d in L.foreign if c.span[0] <= d <= c.span[1])
    n_tx = s.exec(select(func.count(LedgerTx.id))).one()
    return {
        "view": view, "today": c.today.isoformat(),
        "period": {"id": c.period, "label": PERIODS[c.period], "start": c.span[0].isoformat(),
                   "end": c.span[1].isoformat(), "days": (c.span[1] - c.span[0]).days + 1},
        "compare": {"mode": c.mode, "label": COMPARE[c.mode],
                    "start": c.cmp_span[0].isoformat() if c.cmp_span else None,
                    "end": c.cmp_span[1].isoformat() if c.cmp_span else None,
                    "days": (c.cmp_span[1] - c.cmp_span[0]).days + 1 if c.cmp_span else None,
                    # False: no transaction is dated in it (history doesn't reach that far), so no change is given.
                    "available": prev is not None,
                    # The transactions start part-way through it: the comparison period is not all there.
                    "partial": bool(prev is not None and L.first_day and L.first_day > c.cmp_span[0])},
        "compare_available": prev is not None,
        "filters": {"accounts": sorted(_ids(account)), "categories": sorted(_ids(category)),
                    "tags": sorted({t.strip().lstrip("#") for t in ([tag] if isinstance(tag, str) else tag or [])
                                    if t and t.strip().lstrip("#")}, key=str.casefold)},
        "has_transactions": n_tx > 0, "has_accounts": bool(L.accounts),
        "first_day": L.first_day.isoformat() if L.first_day else None,
        "count": len({r.id for r in cur if r.type in ("income", "expense")}),
        "headline": headline(cur, prev),
        "pending_usd": {"count": len(pending), "income": _r(income_of(pending)), "spending": _r(spending_of(pending))},
        "spending": sp, "income": breakdown(cur, prev, L.cats, "income"),
        "uncategorized": {"count": unc["count"] if unc else 0, "amount": unc["amount"] if unc else 0.0,
                          "share_pct": (unc["share_pct"] or 0.0) if unc else 0.0},
        "tags": by_tag(cur, prev, {t.name.casefold(): book.tag_color(t) for t in s.exec(select(Tag)).all()}),
        "payees": top_payees(cur, prev), "largest": largest(cur, L),
        "monthly": monthly(L.rows, L.cats, c.today, c.span),
        "accounts": cash_flow(cur, L),
        "reconciliation": reconciliation(cur),
        "excluded": [{"id": aid, "name": L.accounts[aid].name, "currency": L.accounts[aid].currency, "transactions": n}
                     for aid, n in sorted(foreign.items())],
        "periods": [{"id": k, "label": v} for k, v in PERIODS.items()],
    }


def options(s: Session) -> dict:
    """What the page's account and tag filters offer."""
    accts = s.exec(select(LedgerAccount).where(LedgerAccount.source.not_in(book.hidden_sources()))
                   .order_by(LedgerAccount.closed, func.lower(LedgerAccount.name))).all()
    out = []
    for t in book.categories(s):
        for c in [t] + t["children"]:
            if c.get("spare"):  # an unused starter category next to Copilot's (see ledger._mark_spare_starters)
                continue
            out.append({"id": c["id"], "name": c["name"], "parent_id": c["parent_id"], "kind": c["kind"],
                        "emoji": c["show_emoji"], "color": c["show_color"], "archived": c["archived"],
                        "transactions": c["transactions"]})
    return {"accounts": [{"id": a.id, "name": a.name, "currency": a.currency, "closed": a.closed} for a in accts],
            "tags": [t["name"] for t in book.tags(s) if t["transactions"]], "categories": out}


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

EXPORTS = ("categories", "transactions")
_COUNTED = {"income": "Income", "expense": "Spending", "transfer": "Transfer (not counted)",
            "trade": "Trade (not counted)"}


def _cell(v) -> str:
    """Text a spreadsheet won't run as a formula."""
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def export(s: Session, what: str = "categories", view: str = "all", period: str = "this_month",
           compare: str = "previous", account=None, tag=None,
           start: date | None = None, end: date | None = None, today: date | None = None,
           category=None) -> tuple[list[str], list[list]]:
    """(header, rows) of one of the two files: the category breakdown, or the transactions behind it (every
    included row of the period, with how it was counted; amounts scaled to the view)."""
    if what not in EXPORTS:
        raise ValueError("what is one of " + ", ".join(EXPORTS))
    c = _context(s, view, period, compare, account, tag, start, end, today, category)
    L = c.loaded
    if what == "transactions":
        head = ["Date", "Account", "Payee", "Category", "Counted as", "Amount", "Tags", "Pending", "Memo"]
        rows = [[r.day.isoformat(), _cell(L.accounts[r.account_id].name), _cell(r.payee), _cell(cat_name(L.cats, r)),
                 _COUNTED.get(r.type, r.type), f"{_r(r.amount):.2f}", _cell(", ".join(r.tags)),
                 "yes" if r.pending else "", _cell(r.memo)]
                for r in sorted(c.cur, key=lambda r: (r.day, r.id), reverse=True)]
        return head, rows
    head = ["Kind", "Category", "Subcategory", "Amount", "Share %", "Transactions", "From", "To"]
    if c.cmp_span:
        head += ["Compared amount", "Change", "Compared from", "Compared to"]
    rows = []

    def line(kind, top, sub, r):
        out = [kind, _cell(top), _cell(sub), f"{r['amount']:.2f}", "" if r["share_pct"] is None else r["share_pct"],
               r["count"], c.span[0].isoformat(), c.span[1].isoformat()]
        if c.cmp_span:
            out += ["" if r["compare"] is None else f"{r['compare']:.2f}",
                    "" if r["change"] is None else f"{r['change']:.2f}", c.cmp_span[0].isoformat(), c.cmp_span[1].isoformat()]
        rows.append(out)

    for kind, key in (("Spending", "expense"), ("Income", "income")):
        for cat in breakdown(c.cur, c.prev, L.cats, key)["categories"]:
            line(kind, cat["name"], "", cat)
            for kid in cat["children"]:
                line(kind, cat["name"], kid["name"], kid)
    return head, rows

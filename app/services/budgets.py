"""Budgets: a monthly amount per spending category, and how the month is going against it.

Stored in `Budget` (app/models.py): one row per category and month it was set or changed, valid from that month
until the category's next row. Changing a budget "from this month" leaves the months before as they were, so the
history of a past month is compared with the budget it had then. Amount 0 ends a budget.

What a budget counts is what the Spending page counts (app/services/spending.py): expense rows, a refund nets
against its category, transfers and trades are left out, the same accounts and the same All / Mine / entity view.

  A top-level category      takes in its subcategories' spending. Its budget is its own amount when it has one,
                            otherwise the sum of its subcategories' budgets.
  A subcategory             is shown under its parent with its own spending and budget, when it has a budget.
  Rollover (per category)   what was left at the end of each earlier month (negative when overspent) is added to
                            this month's budget, counted from the month you choose (`rollover_from`), else from
                            the category's first budget month; never before its first budget month or the month
                            of the first transaction.
  Pace (the current month)  the budget times the share of the month gone by. Spent above that: "ahead" of pace;
                            above the whole budget: "over".
  Average                   the monthly spending of the 6 full months before, counting only months the
                            transactions reach (so a new book doesn't average in empty months).

Nothing is fetched; every number is worked out from the transactions on read.
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date

from sqlmodel import Session, select

from app.models import Budget, Category, utcnow
from app.services import ledger as book
from app.services import spending

HISTORY = 6  # months shown behind each category, and averaged
MAX_AMOUNT = 10_000_000


def month_start(d: date) -> date:
    return d.replace(day=1)


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return date(y, m + 1, 1)


def month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _ym(d: date | None) -> str | None:
    return d.isoformat()[:7] if d else None


def parse_month(v: str | None, today: date) -> date:
    """'2026-12' (or a full date) to the first of that month; empty: this month."""
    if not v:
        return month_start(today)
    try:
        y, m = (int(x) for x in v.strip()[:7].split("-"))
        return date(y, m, 1)
    except ValueError:
        raise ValueError("Give the month as YYYY-MM") from None


# ---------------------------------------------------------------------------
# Stored budgets
# ---------------------------------------------------------------------------


class Plan:
    """Every budget row, by category, oldest first: answers "what was the budget of category c in month m"."""

    def __init__(self, rows: list[Budget]):
        self.by_cat: dict[int, list[Budget]] = defaultdict(list)
        for b in sorted(rows, key=lambda b: (b.category_id, b.month)):
            self.by_cat[b.category_id].append(b)

    def row(self, cid: int, month: date) -> Budget | None:
        got = None
        for b in self.by_cat.get(cid, ()):
            if b.month <= month:
                got = b
            else:
                break
        return got

    def amount(self, cid: int, month: date) -> float:
        b = self.row(cid, month)
        return b.amount if b else 0.0

    def rollover(self, cid: int, month: date) -> bool:
        b = self.row(cid, month)
        return bool(b and b.rollover and b.amount > 0)

    def rollover_from(self, cid: int, month: date) -> date | None:
        b = self.row(cid, month)
        return b.rollover_from if b and b.rollover and b.amount > 0 else None

    def first_month(self, cid: int) -> date | None:
        rows = [b for b in self.by_cat.get(cid, ()) if b.amount > 0]
        return rows[0].month if rows else None


def load_plan(s: Session) -> Plan:
    return Plan(list(s.exec(select(Budget)).all()))


def _expense_category(s: Session, cid: int) -> Category:
    c = s.get(Category, cid)
    if c is None:
        raise book.NotFound("Category not found")
    if c.kind != "expense":
        raise ValueError("Budgets are for spending categories")
    return c


_KEEP = object()


def set_budget(s: Session, cid: int, amount: float, rollover: bool | None = None, start: date | None = None,
               rollover_from=_KEEP) -> Budget:
    """The budget of category `cid` from month `start` (default this month) on. Months before keep theirs; a row
    already set for a later month stays and takes over from its month. `rollover_from`: the first month whose
    leftover carries over (None: from the first budget month); left out, the category keeps what it had."""
    _expense_category(s, cid)
    amount = book._money(amount, "budget")
    if amount < 0:
        raise ValueError("A budget can't be negative")
    if amount > MAX_AMOUNT:
        raise ValueError("That budget is too large")
    start = month_start(start or book.today())
    plan = load_plan(s)
    before = plan.row(cid, start)
    b = s.exec(select(Budget).where(Budget.category_id == cid, Budget.month == start)).first()
    if b is None:
        if amount == 0 and (before is None or before.amount == 0):
            later = [r for r in plan.by_cat.get(cid, ()) if r.month > start]
            if not later:  # nothing to end
                return Budget(category_id=cid, month=start, amount=0.0)
        b = Budget(category_id=cid, month=start)
    b.amount = round(amount, 2)
    b.rollover = bool(rollover) if rollover is not None else bool(before and before.rollover)
    if rollover_from is _KEEP:
        rollover_from = before.rollover_from if before else b.rollover_from
    elif rollover_from is not None:
        rollover_from = month_start(rollover_from)
        if rollover_from > start:
            raise ValueError("Carry over can't start after the month the budget applies from")
    b.rollover_from = rollover_from if b.rollover else None
    b.source = "manual"
    b.updated_at = utcnow()
    s.add(b)
    s.commit()
    s.refresh(b)
    if b.rollover:  # one carry-over start for the category, whatever row it is read from
        for other in s.exec(select(Budget).where(Budget.category_id == cid, Budget.id != b.id)).all():
            if other.rollover:
                other.rollover_from = b.rollover_from
                s.add(other)
        s.commit()
    _tidy(s, cid)
    return b


def _tidy(s: Session, cid: int) -> None:
    """Drop rows that change nothing (same amount and rollover as the row before), and leading zero rows."""
    rows = list(s.exec(select(Budget).where(Budget.category_id == cid).order_by(Budget.month)).all())
    prev = None
    for b in rows:
        if (prev is None and b.amount == 0) or (prev is not None and prev.amount == b.amount
                                                 and prev.rollover == b.rollover
                                                 and prev.rollover_from == b.rollover_from):
            s.delete(b)
            continue
        prev = b
    s.commit()


def clear_budgets(s: Session, cid: int) -> int:
    """Remove every budget of a category, past months included."""
    n = 0
    for b in s.exec(select(Budget).where(Budget.category_id == cid)).all():
        s.delete(b)
        n += 1
    s.commit()
    return n


# ---------------------------------------------------------------------------
# The month
# ---------------------------------------------------------------------------


def _spent_by_month(rows: list[spending.Row]) -> dict[tuple[int | None, date], float]:
    """Spending (purchases minus refunds) by (category, month): each row counts for its own category and, when
    it is a subcategory, for its top-level category too. Key category None: transactions without a category."""
    out: dict[tuple[int | None, date], float] = defaultdict(float)
    for r in rows:
        if r.type != "expense":
            continue
        m = month_start(r.day)
        out[(r.top, m)] -= r.amount
        if r.sub is not None:
            out[(r.sub, m)] -= r.amount
    return out


def _pace(spent: float, available: float, share: float | None) -> str:
    """ok | ahead | over (| none: no budget). `share`: part of the month gone by, None for a past month."""
    if available <= 0.005:
        return "over" if spent > 0.005 else "none"
    if spent > available + 0.005:
        return "over"
    if share is not None and spent > available * share + 0.005 and share < 1:
        return "ahead"
    return "ok"


def month_view(s: Session, month: date | None = None, view: str = "all", today: date | None = None) -> dict:
    today = today or book.today()
    month = month_start(month or today)
    end = month_end(month)
    current = month <= today <= end
    share = (today.day / calendar.monthrange(month.year, month.month)[1]) if current else None
    plan = load_plan(s)
    first_budget = min((m for c in plan.by_cat if (m := plan.first_month(c))), default=None)
    since = add_months(month, -HISTORY)
    if first_budget and first_budget < since:
        since = first_budget  # rollover needs every month since the first budget
    loaded = spending.load(s, view, since=since, until=min(end, today))
    spent = _spent_by_month(loaded.rows)
    cats = loaded.cats
    offered = {c["id"] for c in spending.options(s)["categories"]}  # leaves out spare starter categories
    first_day = loaded.first_day

    def avg(cid: int | None) -> float | None:
        months = [add_months(month, -i) for i in range(1, HISTORY + 1)]
        months = [m for m in months if first_day and month_end(m) >= first_day]
        if not months:
            return None
        return spending._r(sum(spent.get((cid, m), 0.0) for m in months) / len(months))

    def carry(cid: int) -> float:
        if not plan.rollover(cid, month):
            return 0.0
        m, total = plan.first_month(cid), 0.0
        chosen = plan.rollover_from(cid, month)
        if m is not None and chosen is not None and chosen > m:
            m = chosen
        if m is not None and first_day is not None and m < month_start(first_day):
            m = month_start(first_day)  # nothing to carry from months before any transaction
        while m is not None and m < month:
            total += budget_of(cid, m) - spent.get((cid, m), 0.0)
            m = add_months(m, 1)
        return spending._r(total)

    kids: dict[int, list[Category]] = defaultdict(list)
    for c in cats.values():
        if c.parent_id:
            kids[c.parent_id].append(c)

    def budget_of(cid: int, m: date) -> float:
        own = plan.amount(cid, m)
        if own > 0 or cats.get(cid) is None or cats[cid].parent_id:
            return own
        return sum(plan.amount(k.id, m) for k in kids.get(cid, ()))

    def line(c: Category, parent: Category | None) -> dict:
        b = budget_of(c.id, month)
        own = plan.amount(c.id, month)
        cv = carry(c.id)
        avail = b + cv
        sp = spending._r(spent.get((c.id, month), 0.0))
        hist = [{"month": add_months(month, -i).isoformat()[:7],
                 "spent": spending._r(spent.get((c.id, add_months(month, -i)), 0.0)),
                 "budget": spending._r(budget_of(c.id, add_months(month, -i)))} for i in range(HISTORY, 0, -1)]
        return {"id": c.id, "name": c.name, "parent_id": parent.id if parent else None,
                "emoji": spending.emoji_of(cats, c.id), "color": spending.color_of(cats, (parent or c).id),
                "budget": spending._r(b), "own_budget": spending._r(own),
                "from_subcategories": own <= 0 and b > 0, "rollover": plan.rollover(c.id, month),
                "rollover_from": _ym(plan.rollover_from(c.id, month)), "first_budget": _ym(plan.first_month(c.id)),
                "carried": cv, "available": spending._r(avail), "spent": sp, "left": spending._r(avail - sp),
                "used_pct": round(sp / avail * 100, 1) if avail > 0.005 else None,
                "pace": _pace(sp, avail, share), "average": avg(c.id), "history": hist,
                "archived": c.archived, "locked": book.is_locked(c), "children": []}

    budgeted, unbudgeted = [], []
    tops = sorted((c for c in cats.values() if not c.parent_id and c.kind == "expense"), key=lambda c: c.name.casefold())
    for t in tops:
        row = line(t, None)
        for k in sorted(kids.get(t.id, ()), key=lambda c: c.name.casefold()):
            if k.kind == "expense" and (plan.amount(k.id, month) > 0 or plan.first_month(k.id)):
                sub = line(k, t)
                if sub["budget"] > 0 or sub["spent"]:
                    row["children"].append(sub)
        if row["budget"] > 0 or row["carried"]:
            budgeted.append(row)
        elif abs(row["spent"]) >= 0.005 and not t.archived:
            unbudgeted.append({k: row[k] for k in ("id", "name", "emoji", "color", "spent", "average")})
    none_spent = spending._r(spent.get((None, month), 0.0))
    if abs(none_spent) >= 0.005:
        unbudgeted.append({"id": 0, "name": spending.NO_CATEGORY, "emoji": None, "color": spending.GRAY,
                           "spent": none_spent, "average": avg(None)})
    unbudgeted.sort(key=lambda r: -r["spent"])
    budgeted.sort(key=lambda r: (-(r["used_pct"] or 0), r["name"].casefold()))
    total_budget = sum(r["available"] for r in budgeted)
    total_spent = sum(r["spent"] for r in budgeted)
    other = sum(r["spent"] for r in unbudgeted)
    income = sum(r.amount for r in loaded.rows if r.type == "income" and month <= r.day <= end)
    return {
        "month": month.isoformat()[:7], "label": month.strftime("%B %Y"), "today": today.isoformat(),
        "current": current, "future": month > today, "month_share_pct": round(share * 100, 1) if share else None,
        "days_left": (end - today).days if current else None,
        "prev": add_months(month, -1).isoformat()[:7], "next": add_months(month, 1).isoformat()[:7],
        "has_budgets": any(plan.first_month(c) for c in plan.by_cat),
        "has_transactions": first_day is not None,
        "totals": {"budget": spending._r(total_budget), "spent": spending._r(total_spent),
                   "left": spending._r(total_budget - total_spent),
                   "used_pct": round(total_spent / total_budget * 100, 1) if total_budget > 0.005 else None,
                   "pace": _pace(total_spent, total_budget, share),
                   "unbudgeted": spending._r(other), "all_spending": spending._r(total_spent + other),
                   "income": spending._r(income)},
        "budgets": budgeted, "unbudgeted": unbudgeted,
        "categories": [{"id": c.id, "name": c.name, "parent_id": c.parent_id,
                        "emoji": spending.emoji_of(cats, c.id), "color": spending.color_of(cats, c.parent_id or c.id),
                        "budget": spending._r(plan.amount(c.id, month)), "rollover": plan.rollover(c.id, month),
                        "rollover_from": _ym(plan.rollover_from(c.id, month)), "first_budget": _ym(plan.first_month(c.id)),
                        "average": avg(c.id)}
                       for c in sorted(cats.values(), key=lambda c: ((cats[c.parent_id].name if c.parent_id and c.parent_id in cats else c.name).casefold(), c.parent_id is not None, c.name.casefold()))
                       if c.kind == "expense" and not c.archived and c.id in offered],
    }

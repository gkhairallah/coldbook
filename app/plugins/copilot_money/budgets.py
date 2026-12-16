"""Copy Copilot Money's budgets into Coldbook (Budgets tab → "Copy from Copilot"), once, as a starting point.

Copilot keeps one document per category under users/*/budgets: `amount` is the monthly budget and `amounts` maps
"YYYY-MM" to that one month's amount when it differs. Coldbook keeps "from this month on" rows (app/models.py
Budget), so a one-month amount becomes a row for that month and a row the month after going back to `amount`.

What is copied
  - budgets of Copilot categories mirrored here (Category.source copilot, source_ref = Copilot's id) that are
    spending categories; excluded categories are transfers here and have no budget;
  - from twelve months back, so recent months have their budget to compare with;
  - amounts under $1 are 0 (Copilot stores a top-level category's budget as the sum of its subcategories, with
    rounding left over); rollover is left off: Copilot's own switch for it isn't in this data.
The copies are ordinary budgets afterwards (source `copilot` only says where they came from). Copying again
replaces the earlier copies; a category whose budget you set yourself in Coldbook is left alone.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

from sqlmodel import Session, select

from app.models import Budget, Category, utcnow
from app.services import budgets as bd
from app.services import ledger as book

BACK = 12  # months of history copied


def _month(key: str) -> date | None:
    try:
        y, m = (int(x) for x in str(key)[:7].split("-"))
        return date(y, m, 1)
    except ValueError:
        return None


def _amt(v) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return round(x, 2) if x >= 1 else 0.0


def rows_for(fields: dict, today: date) -> list[tuple[date, float]]:
    """One Copilot budget document as Coldbook's (month, amount) rows, from BACK months ago on."""
    start = bd.add_months(bd.month_start(today), -BACK)
    base = _amt(fields.get("amount"))
    over = {m: _amt(v) for k, v in (fields.get("amounts") or {}).items() if (m := _month(k)) and m >= start}
    out = {start: over.get(start, base)}
    for m in sorted(over):
        out[m] = over[m]
        nxt = bd.add_months(m, 1)
        if nxt not in over:
            out[nxt] = base
    rows, prev = [], None
    for m in sorted(out):
        if out[m] != prev:
            rows.append((m, out[m]))
            prev = out[m]
    while rows and rows[0][1] == 0:
        rows.pop(0)
    return rows


def copy_budgets(s: Session, root: Path | None = None, today: date | None = None, docs=None) -> dict:
    """Copy (or copy again) Copilot's budgets. `docs`: the budget documents, for tests; otherwise read from the
    Copilot Mac app's local database."""
    from app.plugins.copilot_money import reader

    today = today or book.today()
    if docs is None:
        docs = reader.read_collections(reader.find_db(root), ["budgets"]).get("budgets", [])
    cats = {c.source_ref: c for c in s.exec(select(Category).where(Category.source == "copilot")).all() if c.source_ref}
    mine = {b.category_id for b in s.exec(select(Budget).where(Budget.source != "copilot")).all()}
    copied, skipped = 0, {"no_category": 0, "not_spending": 0, "yours": 0, "zero": 0}
    for d in docs:
        f = d.fields
        c = cats.get(f.get("category_id"))
        if c is None:
            skipped["no_category"] += 1
            continue
        if c.kind != "expense":
            skipped["not_spending"] += 1
            continue
        if c.id in mine:
            skipped["yours"] += 1
            continue
        for old in s.exec(select(Budget).where(Budget.category_id == c.id)).all():
            s.delete(old)
        s.flush()
        rows = rows_for(f, today)
        if not rows:
            skipped["zero"] += 1
            continue
        ref = str(f.get("id") or d.path.rsplit("/", 1)[-1])
        for m, amount in rows:
            s.add(Budget(category_id=c.id, month=m, amount=amount, source="copilot", source_ref=ref, updated_at=utcnow()))
        copied += 1
    s.commit()
    return {"copied": copied, "skipped": skipped, "found": len(docs)}


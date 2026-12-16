"""Budgets: the numbers of the Budgets tab on the Spending page (GET /api/budgets, read-only, so it works in demo
mode) and setting them (/api/book/budgets/*, blocked in demo mode with the rest of /api/book/). The rules and the
math are in app/services/budgets.py."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session

from app.api.ledger import _run
from app.api.spending import _today
from app.db import get_session
from app.services import budgets, ownership
from app.services import ledger as book

router = APIRouter()


def _copilot_on(s: Session) -> bool:
    """Copilot's budgets can be copied: the plugin and its transactions (which bring the categories) are on."""
    from app import plugins

    if not plugins.is_on(s, "copilot_money"):
        return False
    from app.plugins.copilot_money import transactions as cptx  # only once the plugin is on

    return cptx.is_on(s)


class BudgetIn(BaseModel):
    amount: float
    rollover: bool | None = None  # None: keep what the category had
    start: str | None = None  # "YYYY-MM": from this month on (default: the month shown, else this month)
    rollover_from: str | None = None  # "YYYY-MM": first month carried over; "" = from the first budget month


@router.get("/api/budgets")
def budgets_month(s: Session = Depends(get_session), month: str | None = None, view: str = "all"):
    """The month's budgets, what was spent against them and the spending outside any budget."""
    today = _today() or book.today()
    try:
        m = budgets.parse_month(month, today)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    out = budgets.month_view(s, m, view, today)
    out["copilot"] = _copilot_on(s)
    out["entities"] = [{"id": ownership.ME, "name": "Personal"}] + [
        {"id": b["id"], "name": b["name"]} for b in ownership.businesses(s)]
    return out


@router.put("/api/book/budgets/{cid}")
def save_budget(cid: int, body: BudgetIn, s: Session = Depends(get_session)):
    """Set a category's monthly budget from `start` on; 0 ends it from that month. Earlier months keep theirs."""
    today = _today() or book.today()
    try:
        start = budgets.parse_month(body.start, today)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    extra = {}
    if "rollover_from" in body.model_fields_set:
        try:
            extra["rollover_from"] = budgets.parse_month(body.rollover_from, today) if body.rollover_from else None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
    b = _run(budgets.set_budget, s, cid, body.amount, body.rollover, start, **extra)
    return {"ok": True, "category_id": cid, "amount": b.amount, "rollover": b.rollover,
            "rollover_from": b.rollover_from.isoformat()[:7] if b.rollover_from else None, "start": start.isoformat()[:7]}


@router.delete("/api/book/budgets/{cid}")
def remove_budgets(cid: int, s: Session = Depends(get_session)):
    """Remove every budget of a category, past months included (to end it from a month on, set it to 0)."""
    return {"ok": True, "removed": budgets.clear_budgets(s, cid)}

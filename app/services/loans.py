"""Loans: what a mortgage, car loan or other debt on the Accounts page costs, and when it is paid off.

The account gives the balance (typed in here, or mirrored from Copilot Money or Plaid). You add the terms (LoanTerms):
the rate, the required payment (principal + interest), what you pay on top (principal only), and optionally how the
loan started and the home it paid for. From those:

  ahead   the balance month by month until it is paid off, with and without the extra payment (`project`);
  behind  how the balance came down between the balances Coldbook knows (`past`). Between two known balances the
          months are filled in with the even payment that leads from one to the other at the loan's rate, so the
          interest is an estimate, while the principal paid is exact at every known balance;
  start   the plan the loan started with (`plan`), to say how far ahead or behind you are;
  home    the linked property's value against the balance: equity and loan-to-value.

Assumes a fixed rate and a payment every month. Payments fall on the first payment's day of the month (the 1st when
that isn't known). Nothing here is written back to the account.
"""
from __future__ import annotations

import calendar
import math
import re
from collections import Counter
from datetime import date, timedelta

from sqlalchemy import func
from sqlmodel import Session, select

from app.models import (BalancePoint, LedgerAccount, LedgerTx, LoanBalance, LoanTerms, Property, utcnow)
from app.services import region
from app.services import ledger as book

CATEGORY = "loan"
MAX_MONTHS = 1200  # a payoff further away than this counts as never
STALE_DAYS = 45  # a loan is paid monthly: a balance unchanged for longer needs a look
COMPOUNDING = ("monthly", "semiannual")
OWN_SOURCES = ("manual", "import", "workbook")  # accounts whose starting balance is a real one, typed in
# Words that don't identify a lender when the payee of the payments is guessed from the account's name.
_GENERIC = {"home", "house", "mortgage", "mortgages", "loan", "loans", "auto", "car", "student", "personal", "bank",
            "credit", "union", "first", "second", "heloc", "line", "equity", "property", "rental", "account", "the",
            "my", "our", "servicing", "financial", "lending", "federal", "national", "debt", "payment", "refinance"}


# ---------------------------------------------------------------------------
# The arithmetic
# ---------------------------------------------------------------------------


def monthly_rate(rate_pct: float, compounding: str = "monthly") -> float:
    if compounding == "semiannual":  # how Canadian mortgages quote their rate
        return (1 + rate_pct / 200) ** (1 / 6) - 1
    return rate_pct / 1200


def standard_payment(amount: float, i: float, months: int) -> float:
    """The even payment that pays `amount` off in `months`."""
    if i == 0:
        return round(amount / months, 2)
    return round(amount * i / (1 - (1 + i) ** -months), 2)


def add_months(d: date, n: int, dom: int | None = None) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return date(y, m + 1, min(dom or d.day, calendar.monthrange(y, m + 1)[1]))


def next_due(after: date, dom: int) -> date:
    """The first payment day after `after`."""
    d = add_months(after, 0, dom)
    return d if d > after else add_months(after, 1, dom)


def due_between(a: date, b: date, dom: int) -> list[date]:
    """Payment days after `a`, up to and including `b`."""
    out, d = [], next_due(a, dom)
    while d <= b:
        out.append(d)
        d = add_months(d, 1, dom)
    return out


def project(balance: float, i: float, pay: float, first: date, dom: int, once: float = 0.0) -> list[tuple[date, float, float]] | None:
    """[(payment day, balance after it, interest in it)] until paid off, `once` paid off the balance today. None when
    the payment doesn't cover the interest, so the loan never ends."""
    bal = round(balance - once, 2)
    out: list[tuple[date, float, float]] = []
    d = first
    while bal > 0.005:
        interest = round(bal * i, 2)
        if pay <= interest or len(out) >= MAX_MONTHS:
            return None
        bal = max(0.0, round(bal + interest - pay, 2))
        out.append((d, bal, interest))
        d = add_months(d, 1, dom)
    return out


def plan(original: float, i: float, months: int, first: date) -> list[tuple[date, float]]:
    """The schedule the loan started with: [(payment day, balance after it)]."""
    pay, bal, out = standard_payment(original, i, months), original, []
    for n in range(months):
        bal = max(0.0, bal * (1 + i) - pay) if n < months - 1 else 0.0
        out.append((add_months(first, n), round(bal, 2)))
    return out


def past(points: list[tuple[date, float]], i: float, dom: int) -> list[dict]:
    """The months between the known balances: [{date, balance, principal, interest}], one per payment day, and one
    without interest for a balance that changed with no payment day in between (a payment written down late, or one
    straight off the principal)."""
    out: list[dict] = []
    for (d0, p), (d1, q) in zip(points, points[1:]):
        days = due_between(d0, d1, dom)
        if not days:
            if p != q:
                out.append({"date": d1, "balance": q, "principal": p - q, "interest": 0.0})
            continue
        n = len(days)
        g = (1 + i) ** n
        pay = (p * g - q) * i / (g - 1) if i else (p - q) / n
        bal = p
        for k, d in enumerate(days):
            interest = bal * i
            new = q if k == n - 1 else bal + interest - pay
            out.append({"date": d, "balance": new, "principal": bal - new, "interest": interest})
            bal = new
    return out


# ---------------------------------------------------------------------------
# What is known about one loan
# ---------------------------------------------------------------------------


def forget(s: Session, ref: str) -> None:
    """The account was deleted: its terms and typed-in balances go with it (no commit)."""
    t = s.get(LoanTerms, ref)
    if t is not None:
        s.delete(t)
    for b in s.exec(select(LoanBalance).where(LoanBalance.ref == ref)).all():
        s.delete(b)


def typed_balances(s: Session, ref: str) -> list[LoanBalance]:
    return list(s.exec(select(LoanBalance).where(LoanBalance.ref == ref).order_by(LoanBalance.date.desc())).all())


def known_balances(s: Session, a: LedgerAccount, t: LoanTerms | None, view: dict) -> list[tuple[date, float]]:
    """Every balance Coldbook knows, oldest first, one per change: the amount borrowed, the account's own balances,
    the ones you typed in, and today's."""
    pts: dict[date, float] = {}
    if a.source in OWN_SOURCES and a.opening_date and a.opening_balance > 0:
        pts[a.opening_date] = a.opening_balance
    for p in s.exec(select(BalancePoint).where(BalancePoint.account_id == a.id)).all():
        pts[p.date] = p.balance
    for b in typed_balances(s, book.own_key(a)):
        pts[b.date] = b.balance
    now = date.fromisoformat(view["as_of"]) if view["as_of"] else book.today()
    pts[now] = view["balance"]
    pts = {d: v for d, v in pts.items() if d <= now}
    if t is not None and t.original and t.first_payment:
        start = add_months(t.first_payment, -1)
        if start < now:
            pts = {d: v for d, v in pts.items() if d > start}
            pts[start] = t.original
    out: list[tuple[date, float]] = []
    for d in sorted(pts):
        if not out or abs(out[-1][1] - pts[d]) >= 0.005:
            out.append((d, round(pts[d], 2)))
    return out


def guess_payee(a: LedgerAccount) -> str | None:
    """The word of the account's name most likely to be in the payee of its payments: "Example Mortgage" -> "example"."""
    for w in re.findall(r"[^\W\d_]+", a.name.casefold()):
        if len(w) >= 4 and w not in _GENERIC:
            return w
    return None


def payments(s: Session, a: LedgerAccount, match: str | None, since: date) -> list[tuple[date, float]]:
    """Payments found among the transactions: money that left another account for a payee containing `match`, plus the
    ones recorded on the loan itself that no such row explains (the same amount within 20 days is the same payment)."""
    out: list[tuple[date, float]] = []
    hidden = book.hidden_sources()
    if match:
        like = "%" + re.sub(r"([\\%_])", r"\\\1", match.casefold()) + "%"
        out = [(d, round(-amt, 2)) for d, amt in s.exec(
            select(LedgerTx.date, LedgerTx.amount).where(
                LedgerTx.account_id != a.id, LedgerTx.amount < 0, LedgerTx.date >= since,
                LedgerTx.source.not_in(hidden), func.lower(LedgerTx.payee).like(like, escape="\\"))).all()]
    free = list(out)
    for d, amt in s.exec(select(LedgerTx.date, LedgerTx.amount).where(
            LedgerTx.account_id == a.id, LedgerTx.amount > 0, LedgerTx.date >= since).order_by(LedgerTx.date)).all():
        same = [x for x in free if abs(x[1] - amt) < 0.005 and abs((x[0] - d).days) <= 20]
        if same:
            free.remove(min(same, key=lambda x: abs((x[0] - d).days)))
        else:
            out.append((d, round(amt, 2)))
    return sorted(out)


# ---------------------------------------------------------------------------
# The analysis
# ---------------------------------------------------------------------------


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def required_payment(t: LoanTerms) -> float | None:
    if t.payment:
        return t.payment
    if t.original and t.term_months:
        return standard_payment(t.original, monthly_rate(t.rate_pct, t.compounding), t.term_months)
    return None


def _dom(t: LoanTerms | None) -> int:
    return t.first_payment.day if t is not None and t.first_payment else 1


def _run(rows: list[tuple[date, float, float]]) -> dict:
    return {"payoff": _iso(rows[-1][0]) if rows else None, "months": len(rows),
            "interest": round(sum(r[2] for r in rows), 2)}


def what_if(balance: float, t: LoanTerms, since: date, extra: float, once: float) -> dict | None:
    """The payoff with `extra` a month on top of the required payment and `once` paid now, against what you do today."""
    pay = required_payment(t)
    if not pay:
        return None
    i, dom = monthly_rate(t.rate_pct, t.compounding), _dom(t)
    first = next_due(since, dom)
    once = min(once, balance)
    now, new = project(balance, i, pay + t.extra, first, dom), project(balance, i, pay + extra, first, dom, once)
    if new is None:
        return None
    a, b = _run(now) if now is not None else None, _run(new)
    return {**b, "months_saved": a["months"] - b["months"] if a else None,
            "interest_saved": round(a["interest"] - b["interest"], 2) if a else None}


def _years(steps: list[dict]) -> list[dict]:
    out: dict[int, dict] = {}
    for x in steps:
        y = out.setdefault(x["date"].year, {"year": x["date"].year, "principal": 0.0, "interest": 0.0, "balance": 0.0})
        y["principal"] += x["principal"]
        y["interest"] += x["interest"]
        y["balance"] = x["balance"]
    return [{"year": y["year"], **{k: round(y[k], 2) for k in ("principal", "interest", "balance")}}
            for _, y in sorted(out.items(), reverse=True)]


def _balance_at(line: list[tuple[date, float]], d: date) -> float | None:
    last = None
    for day, v in line:
        if day > d:
            break
        last = v
    return last


def _thin(rows: list, n: int = 160) -> list:
    if len(rows) <= n:
        return rows
    step = (len(rows) - 1) / (n - 1)
    return [rows[round(k * step)] for k in range(n)]


def _home(s: Session, t: LoanTerms, balance: float, line: list[tuple[date, float]], ahead, interest: float,
          so_far: dict) -> dict | None:
    from app.services import history, home_costs
    from app.services.properties import property_view

    p = s.get(Property, t.property_id) if t.property_id else None
    if p is None:
        return None
    v = property_view(s, p)
    value = v["value"]
    out = {"id": p.id, "label": p.label, "value": value, "method": v["method"], "range": v["range"]}
    if not value:
        return out
    others, escrow = 0.0, t.escrow  # a second mortgage or credit line on the same home
    for o in s.exec(select(LoanTerms).where(LoanTerms.property_id == p.id, LoanTerms.ref != t.ref)).all():
        acct = _account_of(s, o.ref)
        if acct is not None and not acct.closed:
            owes_too = max(0.0, book.account_view(s, acct)["balance"])
            others += owes_too
            interest = round(interest + owes_too * monthly_rate(o.rate_pct, o.compounding), 2)
            escrow += o.escrow if owes_too else 0.0
    owed = balance + others
    out.update(equity=round(value - owed, 2), ltv=round(owed / value * 100, 1), other_loans=round(others, 2))
    out["marks"] = []
    if ahead and not others:
        for pct in (80, 50):
            if balance / value * 100 > pct:
                day = next((d for d, b, _ in ahead if b <= value * pct / 100), None)
                out["marks"].append({"ltv": pct, "date": _iso(day)})
    if p.purchase_price and t.original and not others:
        out["from"] = {"down": round(p.purchase_price - t.original, 2), "paid": round(t.original - balance, 2),
                       "market": round(value - p.purchase_price, 2), "price": p.purchase_price}
    c = home_costs.view(s, p)
    out["costs"] = c | {"now": home_costs.monthly(c, escrow, interest, value)}
    # The whole picture since the home was bought: only when this loan is the one that bought it.
    bought = home_costs.since(p, c, book.today())
    if "from" in out and so_far["from_start"] and bought and bought["tax"] and abs((t.first_payment - p.purchase_date).days) <= 120:
        out["owned"] = {"market": out["from"]["market"], "interest": so_far["interest"], **bought,
                        "net": round(out["from"]["market"] - so_far["interest"] - bought["tax"], 2)}
    hist = history.item_series(s, "property", f"property:{p.id}")
    rows = []
    for x in (hist or {}).get("points", []):
        day = date.fromisoformat(x["day"])
        owes = _balance_at(line, day)
        if owes is not None:
            rows.append({"date": x["day"], "home": x["full_value_usd"], "loan": round(owes, 2)})
    out["history"] = _thin(rows)
    return out


def accounts(s: Session) -> list[dict]:
    """The open loan accounts and the home each one pays for (None = no home chosen, or no details entered)."""
    terms = {t.ref: t for t in s.exec(select(LoanTerms)).all()}
    out = []
    for a in s.exec(select(LedgerAccount).where(LedgerAccount.category == CATEGORY, LedgerAccount.closed == False)  # noqa: E712
                    .order_by(LedgerAccount.name)).all():
        t = terms.get(book.own_key(a))
        out.append({"id": a.id, "name": a.name, "institution": a.institution, "currency": a.currency,
                    "balance": book.account_view(s, a)["balance"], "has_terms": t is not None,
                    "property_id": t.property_id if t else None})
    return out


def home_values(s: Session, pid: int) -> list[dict]:
    """A property's recorded value by day, thinned for a chart."""
    from app.services import history

    hist = history.item_series(s, "property", f"property:{pid}")
    return _thin([{"date": x["day"], "home": x["full_value_usd"]} for x in (hist or {}).get("points", [])])


def _account_of(s: Session, ref: str) -> LedgerAccount | None:
    if ref.startswith(book.REF):
        return s.get(LedgerAccount, int(ref[len(book.REF):]))
    return s.exec(select(LedgerAccount).where(LedgerAccount.source == "copilot",
                                              LedgerAccount.source_ref == ref.split(":", 1)[1])).first()


def analysis(s: Session, a: LedgerAccount, t: LoanTerms, view: dict | None = None) -> dict:
    view = view or book.account_view(s, a)
    balance, today = view["balance"], book.today()
    i, dom, pay = monthly_rate(t.rate_pct, t.compounding), _dom(t), required_payment(t)
    pts = known_balances(s, a, t, view)
    changed = pts[-1][0] if pts else today
    out: dict = {"balance": balance, "changed_on": _iso(changed), "stale": (today - changed).days > STALE_DAYS,
                 "payment": pay, "problem": None, "points": [{"date": _iso(d), "balance": v} for d, v in pts]}
    if balance <= 0:
        out["problem"] = "paid_off"
        return out
    if not pay:
        out["problem"] = "no_payment"
        return out

    interest = round(balance * i, 2)
    principal = round(pay - interest, 2)
    out["month"] = {"interest": interest, "principal": principal, "extra": t.extra, "escrow": t.escrow,
                    "total": round(pay + t.extra + t.escrow, 2), "interest_per_day": round(balance * i * 12 / 365, 2)}
    first = next_due(changed, dom)
    ahead, plain = project(balance, i, pay + t.extra, first, dom), project(balance, i, pay, first, dom)
    if ahead is None:
        out["problem"] = "never"
    else:
        out["ahead"] = _run(ahead)
        out["ahead"]["line"] = [{"date": _iso(d), "balance": b} for d, b, _ in _thin(ahead)]
        # The first payment of which more goes to the loan than to interest.
        out["ahead"]["tips_on"] = _iso(next((d for d, _, n in ahead if pay + t.extra - n > n), None))
        if t.extra > 0 and plain is not None:
            r = _run(plain)
            out["plain"] = {**r, "months_saved": r["months"] - len(ahead),
                            "interest_saved": round(r["interest"] - out["ahead"]["interest"], 2),
                            "line": [{"date": _iso(d), "balance": b} for d, b, _ in _thin(plain)]}

    steps = past(pts, i, dom)
    line = ([pts[0]] if pts else []) + [(x["date"], round(x["balance"], 2)) for x in steps]
    out["past"] = [{"date": _iso(d), "balance": v} for d, v in _thin(line)]
    out["years"] = _years(steps)
    n = sum(1 for x in steps if x["interest"])
    paid_i, paid_p = sum(x["interest"] for x in steps), sum(x["principal"] for x in steps)
    from_start = bool(t.original and t.first_payment and pts and pts[0][1] == round(t.original, 2))
    out["so_far"] = {"since": _iso(pts[0][0]) if pts else None, "from_start": from_start, "payments": n,
                     "principal": round(paid_p, 2), "interest": round(paid_i, 2),
                     "average": round((paid_p + paid_i) / n, 2) if n else None}
    if t.original:
        out["paid_pct"] = round(max(0.0, 1 - balance / t.original) * 100, 1)

    if t.original and t.first_payment and t.term_months:
        sched = plan(t.original, i, t.term_months, t.first_payment)
        due = _balance_at([(add_months(t.first_payment, -1), t.original)] + sched, changed)
        end = sched[-1][0]
        out["plan"] = {"payoff": _iso(end), "payment": standard_payment(t.original, i, t.term_months),
                       "balance_now": due, "ahead_by": round(due - balance, 2) if due is not None else None,
                       "line": [{"date": _iso(d), "balance": b} for d, b in _thin(sched)]}
        if ahead:
            e = ahead[-1][0]
            out["plan"]["months_early"] = (end.year - e.year) * 12 + end.month - e.month

    out["payments"] = _payment_summary(s, a, t, today)
    out["home"] = _home(s, t, balance, line, ahead, interest, out["so_far"])
    return out


def _payment_summary(s: Session, a: LedgerAccount, t: LoanTerms, today: date) -> dict | None:
    """The payments among your transactions, to check the terms against what really leaves your account."""
    since = t.first_payment - timedelta(days=5) if t.first_payment else today - timedelta(days=366)
    got = payments(s, a, t.payee, since)
    if not got:
        return None
    year = [x for x in got if x[0] > today - timedelta(days=365)]
    return {"match": t.payee, "count": len(got), "since": _iso(got[0][0]), "total": round(sum(x[1] for x in got), 2),
            "last": {"date": _iso(got[-1][0]), "amount": got[-1][1]},
            "usual": Counter(x[1] for x in got[-6:]).most_common(1)[0][0],
            "year": {"count": len(year), "total": round(sum(x[1] for x in year), 2)}}


# ---------------------------------------------------------------------------
# Reading and saving
# ---------------------------------------------------------------------------


def terms_view(t: LoanTerms) -> dict:
    return {"rate_pct": t.rate_pct, "payment": t.payment, "extra": t.extra, "escrow": t.escrow, "original": t.original,
            "first_payment": _iso(t.first_payment), "term_months": t.term_months, "compounding": t.compounding,
            "property_id": t.property_id, "payee": t.payee}


def _suggest(s: Session, a: LedgerAccount, homes: list[Property]) -> dict:
    """What the form starts with, before you have entered anything."""
    match = guess_payee(a)
    got = payments(s, a, match, book.today() - timedelta(days=200)) if match else []
    mortgage = "mortgage" in a.name.casefold()
    return {"payee": match, "last_payment": {"date": _iso(got[-1][0]), "amount": got[-1][1]} if got else None,
            "property_id": homes[0].id if mortgage and len(homes) == 1 else None,
            "compounding": "semiannual" if region.is_ca() and mortgage else "monthly"}


def loan_view(s: Session, a: LedgerAccount) -> dict:
    ref = book.own_key(a)
    t = s.get(LoanTerms, ref)
    homes = list(s.exec(select(Property).order_by(Property.id)).all())
    return {"terms": terms_view(t) if t else None, "suggest": None if t else _suggest(s, a, homes),
            "homes": [{"id": p.id, "label": p.label} for p in homes],
            "typed": [{"id": b.id, "date": _iso(b.date), "balance": b.balance} for b in typed_balances(s, ref)],
            "analysis": analysis(s, a, t) if t else None}


def _check(a: LedgerAccount) -> None:
    if a.category != CATEGORY:
        raise ValueError("Loan details belong to a loan account")


def save_terms(s: Session, a: LedgerAccount, data: dict) -> LoanTerms:
    """The terms are yours, so they can be set on a read-only account (Copilot, Plaid) too."""
    _check(a)

    def money(k: str, what: str) -> float | None:
        if data.get(k) is None:
            return None
        v = book._money(data[k], what)
        if v < 0:
            raise ValueError(f"The {what} can't be negative")
        return v or None

    rate = data.get("rate_pct")
    if rate is None or not math.isfinite(rate) or not 0 <= rate <= 60:
        raise ValueError("Enter the yearly interest rate, like 6.25")
    months = data.get("term_months")
    if months is not None and not 1 <= months <= 600:
        raise ValueError("The length of the loan can be up to 50 years")
    first = data.get("first_payment")
    if first is not None and not date(1950, 1, 1) <= first <= add_months(book.today(), 6):
        raise ValueError("Check the date of the first payment")
    if data.get("property_id") is not None and s.get(Property, data["property_id"]) is None:
        raise ValueError("That property wasn't found")
    if (data.get("compounding") or "monthly") not in COMPOUNDING:
        raise ValueError("Choose how the rate is compounded")
    t = s.get(LoanTerms, book.own_key(a)) or LoanTerms(ref=book.own_key(a), rate_pct=rate)
    t.rate_pct, t.term_months, t.first_payment = round(rate, 4), months, first
    t.payment, t.original = money("payment", "payment"), money("original", "amount borrowed")
    t.extra, t.escrow = money("extra", "extra payment") or 0.0, money("escrow", "taxes and insurance") or 0.0
    t.property_id, t.compounding = data.get("property_id"), data.get("compounding") or "monthly"
    t.payee = book._text(data.get("payee"), 60) or None
    if required_payment(t) is None:
        raise ValueError("Enter the monthly payment, or the amount borrowed and the length of the loan")
    t.updated_at = utcnow()
    s.add(t)
    s.commit()
    s.refresh(t)
    return t


def delete_terms(s: Session, a: LedgerAccount) -> None:
    """Stops the analysis. Balances you typed in stay, in case you set it up again."""
    t = s.get(LoanTerms, book.own_key(a))
    if t is not None:
        s.delete(t)
        s.commit()


def add_balance(s: Session, a: LedgerAccount, day: date, balance: float) -> None:
    """A balance from an old statement, for a read-only account. A hand-kept account has its own balances for that."""
    _check(a)
    if not book.is_locked(a):
        raise ValueError("Enter it with Update amount owed: this account keeps its own balances")
    if day >= book.today():
        raise ValueError("Enter a balance from an earlier day")
    v = book._money(balance, "balance")
    if v < 0:
        raise ValueError("Enter what you owed as a plain number")
    ref = book.own_key(a)
    b = s.exec(select(LoanBalance).where(LoanBalance.ref == ref, LoanBalance.date == day)).first() \
        or LoanBalance(ref=ref, date=day, balance=v)
    b.balance = v
    s.add(b)
    s.commit()


def remove_balance(s: Session, a: LedgerAccount, bid: int) -> None:
    b = s.get(LoanBalance, bid)
    if b is None or b.ref != book.own_key(a):
        raise book.NotFound("Balance not found")
    s.delete(b)
    s.commit()


def payoffs(s: Session, views: list[dict]) -> dict[int, str]:
    """{account id: the day it is paid off}, for the accounts list. `views` are unscaled account views."""
    terms = {t.ref: t for t in s.exec(select(LoanTerms)).all()}
    out = {}
    for v in views:
        t = terms.get(v["own_key"])
        pay = required_payment(t) if t else None
        if not pay or v["category"] != CATEGORY or v["balance"] <= 0:
            continue
        a = s.get(LedgerAccount, v["id"])
        pts = known_balances(s, a, t, v)
        rows = project(v["balance"], monthly_rate(t.rate_pct, t.compounding), pay + t.extra,
                       next_due(pts[-1][0], _dom(t)), _dom(t))
        if rows:
            out[v["id"]] = _iso(rows[-1][0])
    return out

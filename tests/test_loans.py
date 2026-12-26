"""Loan details and the payoff analysis (app/services/loans.py, /api/book/accounts/{id}/loan)."""
from datetime import date, timedelta

import pytest
from sqlmodel import Session, select

from app import db
from app.models import LoanBalance, LoanTerms, Property, Snapshot
from app.services import loans
from tests.test_assets import H, client  # noqa: F401
from tests.test_ledger import _acct, _tx

B = "/api/book"
TODAY = date.today()


def _loan(client, aid, **body):  # noqa: F811
    return client.put(f"{B}/accounts/{aid}/loan", json=body, headers=H)


def test_payment_and_schedule_match_a_textbook_mortgage():
    i = loans.monthly_rate(6.0)
    assert loans.standard_payment(200_000, i, 360) == 1199.10
    rows = loans.project(200_000, i, 1199.10, date(2026, 1, 1), 1)
    assert len(rows) in (360, 361) and rows[0] == (date(2026, 1, 1), 199_800.90, 1000.0)
    assert sum(r[2] for r in rows) == pytest.approx(231_676, abs=5)
    assert loans.project(200_000, i, 1000.0, date(2026, 1, 1), 1) is None  # interest only: never ends
    assert loans.standard_payment(1200, 0, 12) == 100
    # Canadian mortgages compound twice a year, so the same rate costs a little less.
    assert loans.monthly_rate(6.0, "semiannual") == pytest.approx(0.0049386, abs=1e-7)
    plan = loans.plan(200_000, i, 360, date(2026, 1, 31))
    assert plan[-1] == (date(2055, 12, 31), 0.0) and plan[1][0] == date(2026, 2, 28)


def test_past_fills_in_the_months_between_known_balances():
    i = loans.monthly_rate(6.0)
    rows = loans.project(200_000, i, 1199.10, date(2025, 2, 1), 1)
    steps = loans.past([(date(2025, 1, 1), 200_000.0), (date(2025, 12, 15), rows[10][1])], i, 1)
    assert len(steps) == 11
    for x, (d, b, n) in zip(steps, rows):  # an even payment is found again, month by month
        assert x["date"] == d and x["balance"] == pytest.approx(b, abs=0.1) and x["interest"] == pytest.approx(n, abs=0.1)
    # A change with no payment day in between went to the balance in full; interest isn't counted twice.
    late = loans.past([(date(2025, 1, 5), 1000.0), (date(2025, 1, 20), 900.0)], i, 1)
    assert late == [{"date": date(2025, 1, 20), "balance": 900.0, "principal": 100.0, "interest": 0.0}]


def test_loan_analysis_of_a_hand_kept_account(client):  # noqa: F811
    first = loans.add_months(TODAY.replace(day=1), -23)
    i = loans.monthly_rate(6.0)
    sched = loans.plan(300_000, i, 360, first)
    owed = round(sched[23][1] - 5_000, 2)  # 24 payments made, and 5,000 more than the plan
    a = _acct(client, "Example Mortgage", "loan", 300_000, opening_date=loans.add_months(first, -1).isoformat())
    client.post(f"{B}/accounts/{a['id']}/balances", json={"balance": owed}, headers=H)
    chk = _acct(client, "Checking", "cash", 90_000)
    pay = loans.standard_payment(300_000, i, 360)
    _tx(client, chk["id"], -(pay + 400), "EXAMPLE SERVICING ACH", date=loans.add_months(first, 22).isoformat())
    _tx(client, chk["id"], -(pay + 400), "Example Servicing", date=loans.add_months(first, 23).isoformat())
    _tx(client, chk["id"], -50, "Groceries")

    v = client.get(f"{B}/accounts/{a['id']}/loan").json()
    assert v["terms"] is None and v["analysis"] is None
    assert v["suggest"]["payee"] == "example" and v["suggest"]["last_payment"]["amount"] == pay + 400
    with Session(db.get_engine()) as s:
        s.add(Property(label="Home", override_value=400_000, purchase_price=375_000))
        s.commit()
        home = s.exec(select(Property)).one().id
        for back, val in ((40, 390_000), (1, 400_000)):
            s.add(Snapshot(day=TODAY - timedelta(days=back), kind="property", ref=f"property:{home}", label="Home",
                           category="property", asset="USD", value_usd=val))
        s.commit()
    v = _loan(client, a["id"], rate_pct=6, extra=200, escrow=400, original=300_000, first_payment=first.isoformat(),
              term_months=360, property_id=home, payee="example").json()
    x = v["analysis"]
    assert x["payment"] == pay and x["problem"] is None and not x["stale"]
    assert x["month"]["interest"] == pytest.approx(owed * i, abs=0.01)
    assert x["month"]["principal"] + x["month"]["interest"] == pytest.approx(pay, abs=0.01)
    assert x["month"]["total"] == pytest.approx(pay + 600, abs=0.01)
    assert x["plan"]["ahead_by"] == pytest.approx(5_000, abs=0.02) and x["plan"]["months_early"] > 0
    assert x["plan"]["payoff"] == loans.add_months(first, 359).isoformat()
    assert x["ahead"]["months"] < x["plain"]["months"] and x["plain"]["interest_saved"] > 0
    assert x["so_far"]["from_start"] and x["so_far"]["payments"] == 24
    assert x["so_far"]["principal"] == pytest.approx(300_000 - owed, abs=0.01)
    assert sum(y["principal"] for y in x["years"]) == pytest.approx(300_000 - owed, abs=0.05)
    assert x["payments"]["count"] == 2 and x["payments"]["usual"] == pay + 400
    h = x["home"]
    assert h["equity"] == pytest.approx(400_000 - owed) and h["ltv"] == round(owed / 4000, 1)
    assert sum(h["from"][k] for k in ("down", "paid", "market")) == pytest.approx(h["equity"], abs=0.01)
    assert [p["home"] for p in h["history"]] == [390_000, 400_000]

    # Paying more ends it sooner; the same as today changes nothing. Nothing is saved.
    w = client.get(f"{B}/accounts/{a['id']}/loan/what-if?extra=500&once=10000").json()["result"]
    assert w["months_saved"] > 0 and w["interest_saved"] > 0 and w["months"] == x["ahead"]["months"] - w["months_saved"]
    assert client.get(f"{B}/accounts/{a['id']}/loan/what-if?extra=200").json()["result"]["months_saved"] == 0
    lst = client.get(f"{B}/accounts").json()
    assert next(r for g in lst["groups"] for r in g["accounts"] if r["id"] == a["id"])["paid_off_on"] == x["ahead"]["payoff"]

    # A hand-kept account has its own dated balances. Deleting it takes the terms along.
    assert client.post(f"{B}/accounts/{a['id']}/loan/balances", json={"balance": 1, "date": "2026-01-01"}, headers=H).status_code == 400
    client.delete(f"/api/properties/{home}", headers=H)
    assert client.get(f"{B}/accounts/{a['id']}/loan").json()["terms"]["property_id"] is None
    client.delete(f"{B}/accounts/{a['id']}?confirm=Example%20Mortgage", headers=H)
    with Session(db.get_engine()) as s:
        assert s.exec(select(LoanTerms)).all() == [] and s.exec(select(LoanBalance)).all() == []


def test_terms_are_checked_and_a_payment_too_small_is_said(client):  # noqa: F811
    a = _acct(client, "Car loan", "loan", 10_000)
    assert _loan(client, a["id"], rate_pct=5).status_code == 400  # no payment, nor a way to work it out
    assert _loan(client, a["id"], rate_pct=500, payment=100).status_code == 400
    assert _loan(client, a["id"], rate_pct=5, payment=-1).status_code == 400
    assert _loan(client, a["id"], rate_pct=5, payment=100, property_id=99).status_code == 400
    assert _loan(client, _acct(client)["id"], rate_pct=5, payment=100).status_code == 400  # not a loan
    x = _loan(client, a["id"], rate_pct=12, payment=90).json()["analysis"]
    assert x["problem"] == "never" and "ahead" not in x
    x = _loan(client, a["id"], rate_pct=0, payment=1000).json()["analysis"]
    assert x["ahead"]["months"] == 10 and x["ahead"]["interest"] == 0
    client.post(f"{B}/accounts/{a['id']}/balances", json={"balance": 0}, headers=H)
    assert client.get(f"{B}/accounts/{a['id']}/loan").json()["analysis"]["problem"] == "paid_off"
    assert client.delete(f"{B}/accounts/{a['id']}/loan", headers=H).json()["terms"] is None

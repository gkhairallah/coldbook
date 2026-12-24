"""Spending and cash flow reports (app/services/spending.py, /api/spending): periods, comparisons, what counts
as income and spending, views, and the identities that tie the report to the Transactions list."""
import csv
import io
import json
from datetime import date, timedelta

import pytest
from sqlmodel import Session, select

from app import db, demo
from app.models import Category, LedgerAccount, LedgerTx, LedgerTxTag, Tag, TxOverlay
from app.services import ledger as book
from app.services import ownership
from app.services import spending as sp
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)

TODAY = date(2026, 6, 20)  # a Saturday
B = "/api/book"


def _session() -> Session:
    return Session(db.get_engine())


def _cats(s) -> dict[str, int]:
    """ "Food/Groceries" -> id, from the starter categories."""
    book.ensure_seeded(s)
    rows = {c.id: c for c in s.exec(select(Category)).all()}
    return {(f"{rows[c.parent_id].name}/{c.name}" if c.parent_id else c.name): c.id for c in rows.values()}


def _acct(s, name="Checking", category="cash", **kw) -> int:
    a = LedgerAccount(name=name, category=category, opening_date=date(2024, 1, 1), **kw)
    s.add(a)
    s.commit()
    return a.id


def _tx(s, aid, day, amount, cat=None, typ=None, payee="", tags=(), **kw) -> int:
    """A transaction typed the way the app types it: the category decides, else the sign."""
    c = s.get(Category, cat) if cat else None
    t = LedgerTx(account_id=aid, date=day, amount=amount, category_id=cat, payee=payee,
                 type=typ or book.default_type(amount, c), **kw)
    s.add(t)
    s.flush()
    for name in tags:
        s.add(LedgerTxTag(tx_id=t.id, tag_id=book._tag(s, name).id))
    s.commit()
    return t.id


def _row(side: dict, name: str) -> dict:
    return next(c for c in side["categories"] if c["name"] == name)


def _report(s, **kw) -> dict:
    kw.setdefault("today", TODAY)
    return sp.report(s, **kw)


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------


def test_period_ranges_for_every_preset():
    t = date(2026, 3, 31)  # a Tuesday, the last day of a month and of a quarter
    assert sp.period_range("this_week", t) == (date(2026, 3, 30), t)  # weeks start on Monday
    assert sp.period_range("this_month", t) == (date(2026, 3, 1), t)
    assert sp.period_range("this_quarter", t) == (date(2026, 1, 1), t)
    assert sp.period_range("this_year", t) == (date(2026, 1, 1), t)
    assert sp.period_range("last_30", t) == (date(2026, 3, 2), t)  # 30 days counting today
    assert sp.period_range("last_90", t) == (date(2026, 1, 1), t)
    assert sp.period_range("last_365", t) == (date(2025, 4, 1), t)
    assert sp.period_range("last_month", t) == (date(2026, 2, 1), date(2026, 2, 28))
    assert sp.period_range("last_quarter", t) == (date(2025, 10, 1), date(2025, 12, 31))
    assert sp.period_range("last_year", t) == (date(2025, 1, 1), date(2025, 12, 31))
    assert set(sp.PERIODS) == {"this_week", "this_month", "this_quarter", "this_year", "last_30", "last_90", "last_365",
                               "last_month", "last_quarter", "last_year", "custom"}


def test_period_edges_week_year_start_and_leap_day():
    assert sp.period_range("this_week", date(2026, 6, 21)) == (date(2026, 6, 15), date(2026, 6, 21))  # a Sunday
    assert sp.period_range("this_week", date(2026, 6, 22)) == (date(2026, 6, 22), date(2026, 6, 22))  # a Monday
    ny = date(2027, 1, 1)
    assert sp.period_range("this_week", ny) == (date(2026, 12, 28), ny)  # the week reaches back over the year end
    assert sp.period_range("this_month", ny) == sp.period_range("this_quarter", ny) == sp.period_range("this_year", ny) == (ny, ny)
    assert sp.period_range("last_month", ny) == (date(2026, 12, 1), date(2026, 12, 31))
    assert sp.period_range("last_quarter", ny) == (date(2026, 10, 1), date(2026, 12, 31))
    assert sp.period_range("last_year", ny) == (date(2026, 1, 1), date(2026, 12, 31))
    assert sp.period_range("this_quarter", date(2026, 4, 1)) == (date(2026, 4, 1), date(2026, 4, 1))
    assert sp.period_range("last_quarter", date(2026, 4, 1)) == (date(2026, 1, 1), date(2026, 3, 31))
    leap = date(2028, 2, 29)
    assert sp.period_range("this_month", leap) == (date(2028, 2, 1), leap)
    assert sp.period_range("last_month", date(2028, 3, 15)) == (date(2028, 2, 1), leap)
    assert sp.period_range("last_365", leap) == (date(2027, 3, 2), leap)  # 365 days, the leap day among them
    assert sp.period_range("last_month", date(2027, 3, 15)) == (date(2027, 2, 1), date(2027, 2, 28))


def test_custom_range_is_checked_and_never_runs_past_today():
    assert sp.period_range("custom", TODAY, date(2026, 5, 3), date(2026, 5, 9)) == (date(2026, 5, 3), date(2026, 5, 9))
    assert sp.period_range("custom", TODAY, date(2026, 6, 1), date(2026, 12, 31)) == (date(2026, 6, 1), TODAY)
    for start, end in ((None, TODAY), (TODAY, None), (date(2026, 6, 2), date(2026, 6, 1)), (date(2026, 7, 1), date(2026, 7, 9))):
        with pytest.raises(ValueError):
            sp.period_range("custom", TODAY, start, end)
    with pytest.raises(ValueError):
        sp.period_range("decade", TODAY)


def test_previous_period_is_the_same_length_and_aligned():
    def prev(period, today, **kw):
        return sp.compare_range(period, "previous", *sp.period_range(period, today, **kw))

    # Month to date against the same days of the month before.
    assert prev("this_month", date(2026, 12, 7)) == (date(2026, 11, 1), date(2026, 11, 7))
    assert prev("this_month", date(2026, 3, 31)) == (date(2026, 2, 1), date(2026, 2, 28))  # February has no 31st
    assert prev("this_month", date(2026, 1, 15)) == (date(2025, 12, 1), date(2025, 12, 15))
    assert prev("this_week", date(2026, 6, 17)) == (date(2026, 6, 8), date(2026, 6, 10))  # Mon-Wed, the week before
    assert prev("this_quarter", date(2026, 5, 15)) == (date(2026, 1, 1), date(2026, 2, 14))  # 45 days into each
    assert prev("this_quarter", date(2026, 6, 30)) == (date(2026, 1, 1), date(2026, 3, 31))  # 91 days don't fit in 90
    assert prev("this_year", date(2026, 12, 7)) == (date(2025, 1, 1), date(2025, 12, 7))
    assert prev("this_year", date(2028, 2, 29)) == (date(2027, 1, 1), date(2027, 2, 28))
    # Full periods against the full one before, whatever their lengths.
    assert prev("last_month", date(2026, 3, 10)) == (date(2026, 1, 1), date(2026, 1, 31))
    assert prev("last_quarter", date(2026, 5, 15)) == (date(2025, 10, 1), date(2025, 12, 31))
    assert prev("last_year", date(2026, 5, 15)) == (date(2024, 1, 1), date(2024, 12, 31))
    # Rolling days and odd custom ranges: the same number of days right before.
    assert prev("last_30", date(2026, 3, 31)) == (date(2026, 1, 31), date(2026, 3, 1))
    assert prev("last_365", date(2026, 3, 31)) == (date(2024, 4, 1), date(2025, 3, 31))
    assert prev("custom", TODAY, start=date(2026, 5, 11), end=date(2026, 5, 20)) == (date(2026, 5, 1), date(2026, 5, 10))
    # A custom range of whole months: the same number of whole months before.
    assert prev("custom", TODAY, start=date(2026, 1, 1), end=date(2026, 3, 31)) == (date(2025, 10, 1), date(2025, 12, 31))


def test_a_year_ago_is_the_same_dates_one_year_earlier():
    def ago(period, today, **kw):
        return sp.compare_range(period, "year_ago", *sp.period_range(period, today, **kw))

    assert ago("this_month", date(2026, 12, 7)) == (date(2025, 12, 1), date(2025, 12, 7))
    assert ago("this_year", date(2026, 12, 7)) == (date(2025, 1, 1), date(2025, 12, 7))
    assert ago("last_30", date(2026, 3, 31)) == (date(2025, 3, 2), date(2025, 3, 31))
    assert ago("this_month", date(2028, 2, 29)) == (date(2027, 2, 1), date(2027, 2, 28))  # no Feb 29 a year before
    assert ago("last_month", date(2025, 3, 10)) == (date(2024, 2, 1), date(2024, 2, 29))  # whole months stay whole
    assert ago("last_year", date(2026, 3, 10)) == (date(2024, 1, 1), date(2024, 12, 31))
    assert ago("this_week", date(2026, 6, 17)) == (date(2025, 6, 15), date(2025, 6, 17))
    assert sp.compare_range("this_month", "none", date(2026, 6, 1), TODAY) is None
    with pytest.raises(ValueError):
        sp.compare_range("this_month", "decade_ago", date(2026, 6, 1), TODAY)


# ---------------------------------------------------------------------------
# What counts
# ---------------------------------------------------------------------------


def test_headline_comparison_and_period_boundaries(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        _tx(s, a, date(2026, 6, 1), 3000.0, c["Income/Salary"], payee="Acme LLC payroll")  # first day: in
        _tx(s, a, date(2026, 6, 20), -600.0, c["Housing/Rent or mortgage"])                 # today: in
        _tx(s, a, date(2026, 5, 31), -77.0, c["Shopping"])                                  # the day before: out
        _tx(s, a, date(2026, 5, 1), 2500.0, c["Income/Salary"])
        _tx(s, a, date(2026, 5, 20), -1000.0, c["Housing/Rent or mortgage"])
        _tx(s, a, date(2026, 5, 21), -400.0, c["Housing/Rent or mortgage"])                 # after May 20: not compared
        r = _report(s)
    assert r["period"] == {"id": "this_month", "label": "This month", "start": "2026-06-01", "end": "2026-06-20", "days": 20}
    assert (r["compare"]["start"], r["compare"]["end"], r["compare"]["days"]) == ("2026-05-01", "2026-05-20", 20)
    assert r["compare"]["available"] is True and r["compare_available"] is True and r["compare"]["partial"] is False
    h = r["headline"]
    assert h["income"] == {"value": 3000.0, "compare": 2500.0, "change": 500.0, "change_pct": 20.0}
    assert h["spending"] == {"value": 600.0, "compare": 1000.0, "change": -400.0, "change_pct": -40.0}
    assert h["net"] == {"value": 2400.0, "compare": 1500.0, "change": 900.0, "change_pct": 60.0}
    assert h["savings_rate"] == {"value": 80.0, "compare": 60.0, "change": 20.0}
    assert r["count"] == 2 and r["has_transactions"] and r["has_accounts"] and r["first_day"] == "2026-05-01"
    housing = _row(r["spending"], "Housing")
    assert (housing["amount"], housing["compare"], housing["change"], housing["change_pct"]) == (600.0, 1000.0, -400.0, -40.0)


def test_compare_unavailable_when_history_does_not_reach_that_far(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        _tx(s, a, date(2026, 6, 3), 1000.0, c["Income/Salary"])
        _tx(s, a, date(2026, 6, 5), -250.0, c["Food/Groceries"], payee="Corner Shop")
        r = _report(s)  # nothing at all in May
        assert r["compare"]["available"] is False and r["compare_available"] is False
        assert r["compare"]["start"] == "2026-05-01"  # the range is still stated
        for k in ("income", "spending", "net"):
            assert r["headline"][k]["compare"] is None and r["headline"][k]["change"] is None and r["headline"][k]["change_pct"] is None
        assert r["headline"]["savings_rate"] == {"value": 75.0, "compare": None, "change": None}
        food = _row(r["spending"], "Food")
        assert food["compare"] is None and food["change"] is None and food["children"][0]["compare"] is None
        assert r["payees"][0]["compare"] is None and r["spending"]["compare_total"] is None
        off = _report(s, compare="none")
        assert off["compare"] == {"mode": "none", "label": "Off", "start": None, "end": None, "days": None,
                                  "available": False, "partial": False}
        # History starting part-way through the comparison period is compared, and flagged.
        _tx(s, a, date(2026, 5, 18), -40.0, c["Food/Groceries"])
        r = _report(s)
        assert r["compare"]["available"] is True and r["compare"]["partial"] is True
        assert r["headline"]["spending"]["compare"] == 40.0
        # A one-day range against the (empty) day before it: said so, not shown as a jump from zero.
        r = _report(s, period="custom", start=date(2026, 6, 5), end=date(2026, 6, 5))
        assert (r["compare"]["start"], r["compare"]["end"], r["compare"]["available"]) == ("2026-06-04", "2026-06-04", False)
        # A transfer alone makes the earlier period "there": zero spending then is a real zero.
        _tx(s, a, date(2026, 6, 4), -10.0, typ="transfer")
        r = _report(s, period="custom", start=date(2026, 6, 5), end=date(2026, 6, 5))
        assert r["compare"]["available"] is True and r["headline"]["spending"] == {
            "value": 250.0, "compare": 0.0, "change": 250.0, "change_pct": None}


def test_change_from_zero_has_no_percentage(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        _tx(s, a, date(2026, 5, 10), 900.0, c["Income/Salary"])
        _tx(s, a, date(2026, 6, 10), -120.0, c["Travel"])
        r = _report(s)
    assert r["headline"]["spending"] == {"value": 120.0, "compare": 0.0, "change": 120.0, "change_pct": None}
    assert r["headline"]["income"] == {"value": 0.0, "compare": 900.0, "change": -900.0, "change_pct": -100.0}
    assert r["headline"]["savings_rate"]["value"] is None  # no income: no rate
    assert _row(r["income"], "Income")["amount"] == 0.0  # still listed, so the drop is visible


def test_refunds_net_against_their_category_and_a_net_refund_is_shown(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        _tx(s, a, date(2026, 6, 2), -100.0, c["Shopping"], payee="Acme Outfitters")
        refund = _tx(s, a, date(2026, 6, 9), 30.0, c["Shopping"], payee="Acme Outfitters")
        _tx(s, a, date(2026, 6, 3), -20.0, c["Health"])
        _tx(s, a, date(2026, 6, 4), 50.0, c["Health"], payee="Insurer")  # more came back than was spent
        assert s.get(LedgerTx, refund).type == "expense"  # the category decides: a refund, not income
        r = _report(s, compare="none")
    shopping, health = _row(r["spending"], "Shopping"), _row(r["spending"], "Health")
    assert (shopping["amount"], shopping["count"], shopping["net_refund"], shopping["share_pct"]) == (70.0, 2, False, 100.0)
    assert (health["amount"], health["net_refund"], health["share_pct"]) == (-30.0, True, None)
    assert r["spending"]["total"] == 40.0 and r["headline"]["spending"]["value"] == 40.0
    assert r["headline"]["income"]["value"] == 0.0 and r["income"]["categories"] == []
    assert [x["name"] for x in r["spending"]["categories"]] == ["Shopping", "Health"]  # the net refund is not hidden
    assert [p["payee"] for p in r["payees"]][:1] == ["Acme Outfitters"] and r["payees"][0]["total"] == 70.0
    assert [t["amount"] for t in r["largest"]] == [100.0, 20.0]  # purchases only, never the refunds


def test_transfers_and_trades_are_left_out_and_everything_reconciles(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        chk, sav, brk = _acct(s), _acct(s, "Savings"), _acct(s, "Brokerage", "investment")
        _tx(s, chk, date(2026, 6, 1), 2000.0, c["Income/Salary"])
        _tx(s, chk, date(2026, 6, 2), -300.0, c["Food/Groceries"])
        _tx(s, chk, date(2026, 6, 3), -500.0, c["Transfers"], "transfer")
        _tx(s, sav, date(2026, 6, 3), 500.0, c["Transfers"], "transfer")
        _tx(s, chk, date(2026, 6, 4), -250.0, typ="transfer")  # one side only (the other account isn't kept here)
        _tx(s, brk, date(2026, 6, 5), -400.0, typ="trade", payee="Buy VTI")
        _tx(s, brk, date(2026, 6, 6), 12.5, c["Income/Dividends"])
        r = _report(s, compare="none")
        every = sum(t.amount for t in s.exec(select(LedgerTx)).all())
    h, rec = r["headline"], r["reconciliation"]
    assert (h["income"]["value"], h["spending"]["value"], h["net"]["value"]) == (2012.5, 300.0, 1712.5)
    assert rec == {"income": 2012.5, "spending": 300.0, "transfers": -250.0, "trades": -400.0, "total": 1062.5, "count": 7}
    assert rec["income"] - rec["spending"] + rec["transfers"] + rec["trades"] == pytest.approx(rec["total"]) == pytest.approx(every)
    assert "Transfers" not in [x["name"] for x in r["spending"]["categories"] + r["income"]["categories"]]
    assert all(p["payee"] != "Buy VTI" for p in r["payees"]) and r["count"] == 3
    flow = {a["name"]: a for a in r["accounts"]}
    assert (flow["Checking"]["in"], flow["Checking"]["out"], flow["Checking"]["transfers_out"], flow["Checking"]["net"]) == (2000.0, 300.0, 750.0, 950.0)
    assert (flow["Savings"]["transfers_in"], flow["Savings"]["in"], flow["Savings"]["net"]) == (500.0, 0.0, 500.0)
    assert (flow["Brokerage"]["in"], flow["Brokerage"]["transfers_out"], flow["Brokerage"]["net"]) == (12.5, 400.0, -387.5)
    assert sum(a["net"] for a in r["accounts"]) == pytest.approx(rec["total"])


def test_credit_card_purchases_are_spending_and_paying_the_card_is_not(client):  # noqa: F811
    """Through the API, so the model's own signs are what is tested: a purchase is a negative amount on the card."""
    day = (date.today() - timedelta(days=1)).isoformat()
    chk = client.post(f"{B}/accounts", json={"name": "Checking", "category": "cash", "balance": 1000}, headers=H).json()
    card = client.post(f"{B}/accounts", json={"name": "Card", "category": "credit", "balance": 0}, headers=H).json()
    cats = {c["name"]: c for c in client.get(f"{B}/categories").json()["categories"]}
    food = next(k["id"] for k in cats["Food"]["children"] if k["name"] == "Restaurants")
    buy = client.post(f"{B}/transactions", json={"account_id": card["id"], "amount": -80, "payee": "Luna Trattoria",
                                                 "category_id": food, "date": day}, headers=H).json()
    assert buy["type"] == "expense"
    assert client.get(f"{B}/accounts/{card['id']}").json()["balance"] == 80.0  # owed, as a positive number
    pay = client.post(f"{B}/transactions", json={"account_id": chk["id"], "amount": -80, "type": "transfer",
                                                 "transfer_account_id": card["id"], "date": day}, headers=H).json()
    assert pay["type"] == "transfer" and client.get(f"{B}/accounts/{card['id']}").json()["balance"] == 0.0
    r = client.get("/api/spending?period=last_30&compare=none").json()
    assert r["headline"]["spending"]["value"] == 80.0 and r["headline"]["income"]["value"] == 0.0  # once, not twice
    assert r["reconciliation"]["transfers"] == 0.0 and r["reconciliation"]["total"] == -80.0
    flow = {a["name"]: a for a in r["accounts"]}
    assert (flow["Card"]["out"], flow["Card"]["transfers_in"], flow["Card"]["net"]) == (80.0, 80.0, 0.0)
    assert (flow["Checking"]["out"], flow["Checking"]["transfers_out"], flow["Checking"]["net"]) == (0.0, 80.0, -80.0)
    assert r["largest"][0]["account"] == "Card" and r["largest"][0]["category"] == "Food › Restaurants"


def test_children_roll_up_into_their_top_level_category(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        _tx(s, a, date(2026, 6, 2), -60.0, c["Food/Groceries"])
        _tx(s, a, date(2026, 6, 3), -25.0, c["Food/Restaurants"])
        _tx(s, a, date(2026, 6, 4), -15.0, c["Food/Restaurants"])
        _tx(s, a, date(2026, 6, 5), -10.0, c["Food"])  # filed on the top-level category itself
        _tx(s, a, date(2026, 6, 6), -90.0, c["Insurance"])
        _tx(s, a, date(2026, 5, 6), -30.0, c["Food/Groceries"])
        _tx(s, a, date(2026, 5, 7), -45.0, c["Transport/Fuel"])  # only in the comparison period
        r = _report(s)
    assert [(x["name"], x["amount"], x["share_pct"]) for x in r["spending"]["categories"]] == [
        ("Food", 110.0, 55.0), ("Insurance", 90.0, 45.0), ("Transport", 0.0, None)]
    food = _row(r["spending"], "Food")
    assert food["count"] == 4 and (food["compare"], food["change"]) == (30.0, 80.0) and food["id"] == c["Food"]
    assert [(k["name"], k["amount"], k["count"], k["direct"]) for k in food["children"]] == [
        ("Groceries", 60.0, 1, False), ("Restaurants", 40.0, 2, False), ("Not in a subcategory", 10.0, 1, True)]
    assert sum(k["amount"] for k in food["children"]) == food["amount"]
    assert food["children"][0]["compare"] == 30.0 and food["children"][1]["compare"] == 0.0
    assert _row(r["spending"], "Insurance")["children"] == []  # no subcategories used: nothing to open
    transport = _row(r["spending"], "Transport")  # gone this period: still listed, with the drop
    assert (transport["compare"], transport["change"], transport["change_pct"]) == (45.0, -45.0, -100.0)
    assert transport["children"][0]["name"] == "Fuel"
    assert r["spending"]["total"] == 200.0 and r["spending"]["compare_total"] == 75.0


def test_uncategorized_is_its_own_row_with_a_count(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        _tx(s, a, date(2026, 6, 2), -30.0, payee="Cash machine")
        _tx(s, a, date(2026, 6, 3), -20.0, payee="Online order 4471")
        _tx(s, a, date(2026, 6, 4), -150.0, c["Insurance"])
        _tx(s, a, date(2026, 6, 5), 40.0, payee="Jane Doe")  # no category, money in: income
        r = _report(s, compare="none")
        listed = book.list_tx(s, uncategorized=True, start=date(2026, 6, 1), end=TODAY)
    row = _row(r["spending"], sp.NO_CATEGORY)
    assert row["uncategorized"] and row["id"] is None and (row["amount"], row["count"], row["share_pct"]) == (50.0, 2, 25.0)
    assert r["uncategorized"] == {"count": 2, "amount": 50.0, "share_pct": 25.0}
    inc = _row(r["income"], sp.NO_CATEGORY)
    assert (inc["amount"], inc["count"]) == (40.0, 1)
    # The link the page gives (Transactions, No category, same dates) lands on the same rows.
    assert listed["count"] == row["count"] + inc["count"] and listed["totals"]["net"] == inc["amount"] - row["amount"]


def test_a_transaction_with_several_tags_counts_under_each(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        _tx(s, a, date(2026, 6, 2), -100.0, c["Travel"], tags=("Vacation", "Reimbursable"))
        _tx(s, a, date(2026, 6, 3), -40.0, c["Food/Restaurants"], tags=("Vacation",))
        _tx(s, a, date(2026, 6, 4), 100.0, c["Income/Other income"], tags=("Reimbursable",))
        _tx(s, a, date(2026, 6, 5), -9.0, c["Shopping"])
        _tx(s, a, date(2026, 6, 6), -500.0, typ="transfer", tags=("Vacation",))  # a tagged transfer still isn't spending
        _tx(s, a, date(2026, 5, 6), -70.0, c["Travel"], tags=("Vacation",))
        # Your own tag on a locked row (kept in TxOverlay) counts like any tag.
        locked = _tx(s, a, date(2026, 6, 7), -25.0, c["Shopping"], source="workbook", source_ref="tx-9")
        s.add(TxOverlay(source="workbook", source_ref="tx-9", tags=json.dumps(["Vacation"])))
        s.commit()
        assert "Vacation" in book.tx_view(s, s.get(LedgerTx, locked))["tags"]
        r = _report(s)
        tags = {t["name"]: t for t in r["tags"]}
        assert [t["name"] for t in r["tags"]] == ["Vacation", "Reimbursable"]
        assert (tags["Vacation"]["spending"], tags["Vacation"]["count"], tags["Vacation"]["compare"], tags["Vacation"]["change"]) == (165.0, 3, 70.0, 95.0)
        assert (tags["Reimbursable"]["spending"], tags["Reimbursable"]["income"], tags["Reimbursable"]["count"]) == (100.0, 100.0, 2)
        assert sum(t["spending"] for t in r["tags"]) == 265.0 > r["headline"]["spending"]["value"] == 174.0
        # Filtered to one tag, the whole report is about those transactions (same rows as the Transactions list).
        only = _report(s, tag="#vacation")
        assert only["filters"]["tags"] == ["vacation"] and only["headline"]["spending"]["value"] == 165.0
        assert only["headline"]["income"]["value"] == 0.0 and only["reconciliation"]["transfers"] == -500.0
        listed = book.list_tx(s, tag="Vacation", start=date(2026, 6, 1), end=TODAY)
        assert listed["totals"]["net"] == -165.0 and listed["count"] == only["reconciliation"]["count"] == 4
        assert _report(s, tag="Nope")["count"] == 0



def test_several_accounts_categories_and_tags_at_once(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        chk, card, sav = _acct(s, "Checking"), _acct(s, "Card", "credit_card"), _acct(s, "Savings")
        d = date(2026, 6, 10)
        _tx(s, chk, d, -50.0, c["Food/Groceries"], tags=("Trip",))
        _tx(s, chk, d, -30.0, c["Food/Restaurants"])
        _tx(s, card, d, -20.0, c["Shopping"], tags=("Gift",))
        _tx(s, card, d, -10.0)  # no category
        _tx(s, sav, d, -99.0, c["Food/Groceries"])
        both = _report(s, account=[chk, card])
        assert both["headline"]["spending"]["value"] == 110.0
        assert both["filters"] == {"accounts": sorted([chk, card]), "categories": [], "tags": []}
        # A top-level category takes in its subcategories; a subcategory only itself; 0 = no category.
        assert _report(s, category=[c["Food"]])["headline"]["spending"]["value"] == 179.0
        assert _report(s, category=[c["Food/Groceries"]])["headline"]["spending"]["value"] == 149.0
        mix = _report(s, account=[chk, card], category=[c["Food/Groceries"], c["Shopping"], 0])
        assert mix["headline"]["spending"]["value"] == 80.0 and mix["count"] == 3
        assert _report(s, tag=["trip", "#Gift"])["headline"]["spending"]["value"] == 70.0  # any of the tags
        assert _report(s, account=[sav], category=[c["Shopping"]])["count"] == 0
        assert _report(s, account=chk)["headline"]["spending"]["value"] == 80.0  # one value still works
    q = f"/api/spending?period=custom&start=2026-06-01&end=2026-06-30&compare=none&account={chk}&account={card}&category={c['Food']}&category=0"
    out = client.get(q).json()
    assert out["headline"]["spending"]["value"] == 90.0 and out["filters"]["categories"] == sorted([c["Food"], 0])
    csv_text = client.get(q.replace("/api/spending?", "/api/spending/export.csv?what=transactions&")).text
    assert len(list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff"))))) == 1 + 3

def test_top_payees_ignore_spelling_and_largest_are_listed(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        _tx(s, a, date(2026, 6, 2), -40.0, c["Food/Groceries"], payee="TRADER JOE'S #552")
        _tx(s, a, date(2026, 6, 9), -35.0, c["Food/Groceries"], payee="Trader Joe's")
        _tx(s, a, date(2026, 6, 16), -25.0, c["Food/Groceries"], payee="Trader Joe's")
        _tx(s, a, date(2026, 6, 3), -90.0, c["Insurance"], payee="Acme Mutual", pending=True)
        _tx(s, a, date(2026, 6, 4), 2000.0, c["Income/Salary"], payee="Acme LLC")  # income is not a payee you paid
        _tx(s, a, date(2026, 5, 4), -60.0, c["Food/Groceries"], payee="trader joes")
        r = _report(s)
    assert [(p["payee"], p["key"], p["count"], p["total"], p["compare"], p["change"]) for p in r["payees"]] == [
        ("Trader Joe's", "trader joes", 3, 100.0, 60.0, 40.0), ("Acme Mutual", "acme mutual", 1, 90.0, 0.0, 90.0)]
    assert [(t["payee"], t["amount"], t["pending"], t["category"]) for t in r["largest"]] == [
        ("Acme Mutual", 90.0, True, "Insurance"), ("TRADER JOE'S #552", 40.0, False, "Food › Groceries"),
        ("Trader Joe's", 35.0, False, "Food › Groceries"), ("Trader Joe's", 25.0, False, "Food › Groceries")]
    assert r["pending_usd"] == {"count": 1, "income": 0.0, "spending": 90.0}
    assert r["headline"]["spending"]["value"] == 190.0  # pending rows are counted


def test_ownership_views_scale_each_transaction_by_its_account_share(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        mine, biz, theirs = _acct(s, "Mine"), _acct(s, "Acme LLC Checking"), _acct(s, "Not mine")
        b = ownership.save_business(s, "Acme LLC", 50)
        ownership.set_account(s, f"ledger_account:{biz}", True, b["id"])
        ownership.set_account(s, f"ledger_account:{theirs}", False, None)
        _tx(s, mine, date(2026, 6, 2), -100.0, c["Food/Groceries"])
        _tx(s, mine, date(2026, 6, 3), 1000.0, c["Income/Salary"])
        _tx(s, biz, date(2026, 6, 4), -300.0, c["Insurance"], payee="Acme Mutual")
        _tx(s, biz, date(2026, 6, 5), 2000.0, c["Income/Other income"])
        _tx(s, biz, date(2026, 6, 6), -400.0, typ="transfer")
        _tx(s, theirs, date(2026, 6, 7), -999.0, c["Travel"])
        full, own = _report(s, compare="none"), _report(s, view="mine", compare="none")
        ent, me = _report(s, view=f"ent:{b['id']}", compare="none"), _report(s, view="ent:me", compare="none")
    assert (full["headline"]["spending"]["value"], full["headline"]["income"]["value"]) == (1399.0, 3000.0)
    assert (own["headline"]["spending"]["value"], own["headline"]["income"]["value"]) == (250.0, 2000.0)  # 100 + 300/2
    assert _row(own["spending"], "Insurance")["amount"] == 150.0 and "Travel" not in [x["name"] for x in own["spending"]["categories"]]
    assert own["payees"][0]["total"] == 150.0 and own["largest"][0]["amount"] == 150.0
    flow = {a["name"]: a for a in own["accounts"]}
    assert set(flow) == {"Mine", "Acme LLC Checking"} and flow["Acme LLC Checking"]["share_pct"] == 50.0
    assert (flow["Acme LLC Checking"]["out"], flow["Acme LLC Checking"]["transfers_out"], flow["Acme LLC Checking"]["net"]) == (150.0, 200.0, 650.0)
    assert own["reconciliation"]["total"] == pytest.approx(900.0 + 650.0)
    # An entity alone: its accounts in full, nothing else.
    assert (ent["headline"]["spending"]["value"], ent["headline"]["income"]["value"]) == (300.0, 2000.0)
    assert [a["name"] for a in ent["accounts"]] == ["Acme LLC Checking"]
    assert (me["headline"]["spending"]["value"], me["headline"]["income"]["value"]) == (100.0, 1000.0)


def test_other_currencies_future_dates_closed_and_uncounted_accounts(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        usd, eur = _acct(s), _acct(s, "Euro account", currency="EUR")
        closed, apart = _acct(s, "Old card", "credit", closed=True), _acct(s, "Side account", counted=False)
        _tx(s, usd, date(2026, 6, 2), -10.0, c["Shopping"])
        _tx(s, eur, date(2026, 6, 3), -500.0, c["Travel"])
        _tx(s, eur, date(2026, 6, 4), -70.0, c["Travel"])
        _tx(s, eur, date(2026, 5, 4), -70.0, c["Travel"])  # outside the period: not in the count
        _tx(s, usd, date(2026, 6, 21), -5000.0, c["Travel"])  # tomorrow
        _tx(s, usd, date(2026, 6, 30), 9000.0, c["Income/Salary"])
        _tx(s, closed, date(2026, 6, 5), -20.0, c["Shopping"])
        _tx(s, apart, date(2026, 6, 6), -30.0, c["Shopping"])
        r = _report(s, compare="none")
        month = _report(s, period="custom", start=date(2026, 6, 1), end=date(2026, 6, 30), compare="none")
        listed = book.list_tx(s, start=date(2026, 6, 1), end=TODAY)
    # USD only, like the Transactions totals; the other currency is named, not converted.
    assert r["headline"]["spending"]["value"] == 60.0 and r["headline"]["income"]["value"] == 0.0
    assert r["excluded"] == [{"id": eur, "name": "Euro account", "currency": "EUR", "transactions": 2}]
    assert "Travel" not in [x["name"] for x in r["spending"]["categories"]]
    # Closed and not-counted accounts are included, exactly as the Transactions list totals include them.
    assert {a["name"]: (a["closed"], a["counted"]) for a in r["accounts"]} == {
        "Checking": (False, True), "Old card": (True, True), "Side account": (False, False)}
    assert listed["totals"]["net"] == -60.0 and listed["totals"]["other_currency"] == 2
    # A range that runs past today stops at today: future-dated rows never count.
    assert month["period"]["end"] == "2026-06-20" and month["headline"] == r["headline"]
    assert r["monthly"]["spending"][-1] == 60.0 and r["monthly"]["income"][-1] == 0.0


def test_report_totals_equal_the_transactions_list_for_the_same_filter(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a, b = _acct(s), _acct(s, "Card", "credit")
        rows = [(a, 1, 2400.0, "Income/Salary"), (a, 1, -1150.0, "Housing/Rent or mortgage"), (b, 2, -64.2, "Food/Groceries"),
                (b, 3, -18.75, "Food/Restaurants"), (b, 5, 18.75, "Food/Restaurants"), (b, 6, -120.0, "Shopping"),
                (b, 9, 45.0, "Shopping"), (a, 10, -33.33, None), (a, 11, 7.01, "Income/Interest"), (b, 12, -9.99, "Food"),
                (a, 13, -88.0, "Health"), (a, 14, 130.0, "Health"), (a, 15, -200.0, "Transfers"), (b, 15, 200.0, "Transfers")]
        for acct, day, amount, cat in rows:
            _tx(s, acct, date(2026, 6, day), amount, c[cat] if cat else None, tags=("Household",) if day % 2 else ())
        for period, kw in (("this_month", {}), ("custom", {"start": date(2026, 6, 2), "end": date(2026, 6, 12)})):
            r = _report(s, period=period, compare="none", **kw)
            start, end = date.fromisoformat(r["period"]["start"]), date.fromisoformat(r["period"]["end"])
            whole = book.list_tx(s, start=start, end=end)["totals"]
            h = r["headline"]
            assert h["income"]["value"] - h["spending"]["value"] == pytest.approx(whole["net"])  # in - out, either way
            assert h["net"]["value"] == pytest.approx(whole["in"] + whole["out"])
            net = 0.0
            for kind, sign in (("spending", -1), ("income", 1)):
                assert sum(x["amount"] for x in r[kind]["categories"]) == pytest.approx(r[kind]["total"])
                assert r[kind]["total"] == pytest.approx(h[kind]["value"])
                for cat in r[kind]["categories"]:
                    flt = {"uncategorized": True} if cat["uncategorized"] else {"category_id": cat["id"]}
                    listed = book.list_tx(s, start=start, end=end, **flt)
                    assert sign * cat["amount"] == pytest.approx(listed["totals"]["net"]), cat["name"]
                    assert cat["count"] == listed["count"], cat["name"]
                    for kid in (k for k in cat["children"] if not k["direct"]):
                        sub = book.list_tx(s, start=start, end=end, category_id=kid["id"])
                        assert sign * kid["amount"] == pytest.approx(sub["totals"]["net"]) and kid["count"] == sub["count"]
                    net += sign * cat["amount"]
            assert net == pytest.approx(whole["net"])
            # The identity, for the report and by account.
            rec = r["reconciliation"]
            raw = sum(t.amount for t in s.exec(select(LedgerTx).where(LedgerTx.date >= start, LedgerTx.date <= end)).all())
            assert rec["income"] - rec["spending"] + rec["transfers"] + rec["trades"] == pytest.approx(rec["total"]) == pytest.approx(raw)
            for acct in r["accounts"]:
                one = book.list_tx(s, account_id=acct["id"], start=start, end=end)["totals"]
                assert (acct["in"], -acct["out"]) == (pytest.approx(one["in"]), pytest.approx(one["out"]))
        tagged = _report(s, tag="Household", compare="none")
        listed = book.list_tx(s, tag="Household", start=date(2026, 6, 1), end=TODAY)["totals"]
        assert tagged["headline"]["net"]["value"] == pytest.approx(listed["net"])
        one = _report(s, account=b, compare="none")
        assert one["headline"]["net"]["value"] == pytest.approx(book.list_tx(s, account_id=b, start=date(2026, 6, 1), end=TODAY)["totals"]["net"])
        assert [x["name"] for x in one["accounts"]] == ["Card"]
        health = _row(_report(s, compare="none")["spending"], "Health")
        assert health["net_refund"] and health["amount"] == -42.0


def test_monthly_series_covers_thirteen_months_whatever_the_period(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        for back in range(15):
            first = sp._month_start(TODAY, back)
            _tx(s, a, first, 1000.0 + back, c["Income/Salary"])
            _tx(s, a, first + timedelta(days=4), -(100.0 + back), c["Housing/Rent or mortgage"])
            _tx(s, a, first + timedelta(days=5), -20.0, c["Food/Groceries"])
        _tx(s, a, date(2026, 4, 9), -5.0, c["Shopping"])
        _tx(s, a, date(2026, 4, 10), 50.0, c["Shopping"])  # a net refund never makes the top categories
        _tx(s, a, date(2026, 6, 6), -300.0, typ="transfer")
        r = _report(s, period="last_month")
        week = _report(s, period="this_week")
    m = r["monthly"]
    assert m["months"][0] == "2025-06" and m["months"][-1] == "2026-06" and len(m["months"]) == sp.MONTHS == 13
    assert m["income"][-1] == 1000.0 and m["spending"][-1] == 120.0 and m["net"][-1] == 880.0
    assert m["income"][0] == 1012.0 and m["spending"][0] == 132.0  # twelve months back; older ones are not in it
    assert m["spending"][-3] == 122.0 - 45.0  # April, with the refund taken off
    assert m["selected"] == [False] * 11 + [True, False]
    assert m["to_date"] == "2026-06-20"
    assert [(x["name"], len(x["values"])) for x in m["categories"]] == [("Housing", 13), ("Food", 13)]
    assert m["categories"][0]["values"][-1] == 100.0 and m["categories"][0]["color"].startswith("#")
    assert week["monthly"]["income"] == m["income"] and week["monthly"]["selected"] == [False] * 12 + [True]
    assert week["period"]["start"] == "2026-06-15" and week["compare"]["start"] == "2026-06-08"


def test_empty_states(client):  # noqa: F811
    with _session() as s:
        r = _report(s)
        assert not r["has_transactions"] and not r["has_accounts"] and r["first_day"] is None
        assert r["headline"]["income"]["value"] == 0.0 and r["spending"]["categories"] == [] and r["accounts"] == []
        assert len(r["monthly"]["months"]) == 13 and r["monthly"]["categories"] == []
        _acct(s, "Savings")  # balances only: an account, no transactions
        r = _report(s)
        assert not r["has_transactions"] and r["has_accounts"]


# ---------------------------------------------------------------------------
# API, CSV, the page, demo mode
# ---------------------------------------------------------------------------


def _seed_api(s) -> dict:
    c = _cats(s)
    a = _acct(s)
    today = book.today()
    _tx(s, a, today, 1200.0, c["Income/Salary"], payee="Acme LLC")
    _tx(s, a, today, -80.0, c["Food/Groceries"], payee="=SUM(A1)", tags=("Household",), memo="weekly shop")
    _tx(s, a, today, -20.0, c["Food/Groceries"], payee="Corner Shop")
    _tx(s, a, today, -50.0, typ="transfer", payee="Transfer to Savings")
    return {"account": a, "today": today}


def test_api_report_and_errors(client):  # noqa: F811
    with _session() as s:
        seed = _seed_api(s)
    r = client.get("/api/spending")
    assert r.status_code == 200
    out = r.json()
    assert out["period"]["id"] == "this_month" and out["compare"]["mode"] == "previous" and out["view"] == "all"
    assert out["today"] == seed["today"].isoformat() == out["period"]["end"]
    assert out["headline"]["income"]["value"] == 1200.0 and out["headline"]["spending"]["value"] == 100.0
    assert set(out) >= {"headline", "spending", "income", "tags", "payees", "largest", "monthly", "accounts", "pending_usd",
                        "uncategorized", "reconciliation", "excluded", "compare_available", "periods", "options", "entities"}
    assert {k: out["options"][k] for k in ("accounts", "tags")} == {
        "accounts": [{"id": seed["account"], "name": "Checking", "currency": "USD", "closed": False}], "tags": ["Household"]}
    assert out["options"]["categories"] and {"id", "name", "parent_id", "emoji", "color"} <= set(out["options"]["categories"][0])
    assert out["entities"][0] == {"id": "me", "name": "Personal"} and len(out["periods"]) == 11
    for pid in sp.PERIODS:
        q = "&start=2026-01-01&end=2026-01-31" if pid == "custom" else ""
        for mode in sp.COMPARE:
            assert client.get(f"/api/spending?period={pid}&compare={mode}{q}").status_code == 200, (pid, mode)
    assert client.get("/api/spending?period=THIS_YEAR&compare=Year_Ago&view=mine").json()["compare"]["mode"] == "year_ago"
    one = client.get(f"/api/spending?account={seed['account']}&tag=Household&compare=none").json()
    assert one["headline"]["spending"]["value"] == 80.0 and one["filters"] == {"accounts": [seed["account"]], "categories": [], "tags": ["Household"]}
    for bad in ("period=decade", "compare=never", "period=custom", "period=custom&start=2026-02-02&end=2026-02-01",
                "period=custom&start=2999-01-01&end=2999-01-02"):
        r = client.get("/api/spending?" + bad)
        assert r.status_code == 400 and r.json()["detail"], bad
    assert client.get("/api/spending?account=abc").status_code == 422


def test_csv_exports(client):  # noqa: F811
    with _session() as s:
        _seed_api(s)
    r = client.get("/api/spending/export.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert 'filename="coldbook-spending-categories.csv"' in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert rows[0] == ["Kind", "Category", "Subcategory", "Amount", "Share %", "Transactions", "From", "To",
                       "Compared amount", "Change", "Compared from", "Compared to"]
    assert [x[:6] for x in rows[1:]] == [["Spending", "Food", "", "100.00", "100.0", "2"], ["Spending", "Food", "Groceries", "100.00", "100.0", "2"],
                                         ["Income", "Income", "", "1200.00", "100.0", "1"], ["Income", "Income", "Salary", "1200.00", "100.0", "1"]]
    assert rows[1][8:10] == ["", ""]  # nothing to compare with: left empty, not zero
    assert len(list(csv.reader(io.StringIO(client.get("/api/spending/export.csv?compare=none").text)))[0]) == 8
    r = client.get("/api/spending/export.csv?what=transactions&period=last_30")
    assert 'filename="coldbook-spending-transactions.csv"' in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert rows[0] == ["Date", "Account", "Payee", "Category", "Counted as", "Amount", "Tags", "Pending", "Memo"]
    by_payee = {x[2]: x for x in rows[1:]}
    assert len(rows) == 5 and by_payee["Acme LLC"][3:6] == ["Income › Salary", "Income", "1200.00"]
    assert by_payee["'=SUM(A1)"][4:9] == ["Spending", "-80.00", "Household", "", "weekly shop"]  # never a formula
    assert by_payee["Transfer to Savings"][4:6] == ["Transfer (not counted)", "-50.00"]
    assert sum(float(x[5]) for x in rows[1:]) == 1050.0  # every included row: the reconciliation total
    assert client.get("/api/spending/export.csv?what=everything").status_code == 400
    assert client.get("/api/spending/export.csv?period=custom").status_code == 400


def test_the_page_and_how_it_is_reached(client):  # noqa: F811
    r = client.get("/spending")
    assert r.status_code == 200 and "spending.js" in r.text and 'x-data="spend"' in r.text
    assert "ledger" not in r.text.lower()  # plain wording: never "ledger" on this page
    assert 'x-init="init()"' not in r.text  # Alpine calls init() itself
    assert 'href="/spending"' in client.get("/").text and 'href="/spending"' in client.get("/accounts").text
    assert "helpTab === 'spending'" in client.get("/").text
    from app.api.routes import _asset_version
    from app.config import ROOT

    assert "/static/js/spending.js" in (ROOT / "app" / "static" / "sw.js").read_text()
    assert _asset_version()
    for css in ("app.css", "input.css"):  # hand-written rules go in both files
        assert ".sp-tile" in (ROOT / "app" / "static" / "css" / css).read_text()


def test_filter_menus_open_on_screen_on_phones():
    """The menus are position: fixed on a phone. A blur or a kept transform on the box around them would pin them to
    that box instead of the screen (0.19.3: they opened at the end of the transactions list, out of sight)."""
    from app.config import ROOT

    for page, box in (("accounts.html", 'class="card ac-list sp-fhost enter"'), ("spending.html", 'class="sp-bar2 sp-fhost enter"')):
        html = (ROOT / "app" / "templates" / page).read_text()
        assert box in html and html.index(box) < html.index("sp-fmenu"), page
    for css in ("app.css", "input.css"):
        text = (ROOT / "app" / "static" / "css" / css).read_text()
        assert ".sp-fhost { backdrop-filter: none; -webkit-backdrop-filter: none; animation-fill-mode: backwards; }" in text, css


def test_demo_mode_allows_the_reports(client, monkeypatch):  # noqa: F811
    with _session() as s:
        _seed_api(s)
    monkeypatch.setattr(demo, "ACTIVE", True)
    for path in ("/spending", "/api/spending", "/api/spending?period=last_year&compare=year_ago&view=mine",
                 "/api/spending/export.csv", "/api/spending/export.csv?what=transactions"):
        assert demo.blocked_reason("GET", path.split("?")[0]) is None
        assert client.get(path).status_code == 200, path
    from app.api.spending import router

    assert {m for r in router.routes for m in r.methods} <= {"GET", "HEAD"}  # nothing here writes


def test_demo_reports_are_dated_the_sample_day(client, monkeypatch):  # noqa: F811
    from app.api import spending as api

    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        _tx(s, a, date(2020, 3, 2), -40.0, c["Shopping"])
    monkeypatch.setattr(demo, "ACTIVE", True)
    monkeypatch.setattr(demo, "info", lambda: {"as_of": "2020-03-05"})
    r = client.get("/api/spending").json()
    assert r["today"] == "2020-03-05" and r["period"]["start"] == "2020-03-01" and r["headline"]["spending"]["value"] == 40.0
    monkeypatch.setattr(demo, "info", lambda: {"as_of": None})
    assert api._today() is None  # no date on the sample: this computer's date

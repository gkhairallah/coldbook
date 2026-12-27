"""The Real estate page: each home with its loans, equity and costs (app/api/real_estate.py)."""
from datetime import date, timedelta

import pytest

from tests.test_assets import H, client  # noqa: F401
from tests.test_ledger import _acct


def _home(client, label, value=None):  # noqa: F811
    pid = client.post("/api/properties", json={"label": label}, headers=H).json()["id"]
    if value:
        client.patch(f"/api/properties/{pid}", json={"override_value": value}, headers=H)
    return pid


def _terms(client, aid, **kw):  # noqa: F811
    r = client.put(f"/api/book/accounts/{aid}/loan", json={"rate_pct": 6, "payment": 2000} | kw, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def test_each_home_gets_its_own_loans(client):  # noqa: F811
    home, cabin, empty = _home(client, "Home", 500_000), _home(client, "Cabin", 200_000), _home(client, "Lot")
    first, second = _acct(client, "First Mortgage", "loan", 240_000), _acct(client, "Credit Line", "loan", 60_000)
    car = _acct(client, "Car Loan", "loan", 9_000)
    _acct(client, "Checking", "cash", 1_000)
    _terms(client, first["id"], property_id=home, escrow=300)
    x = _terms(client, second["id"], property_id=home, rate_pct=9, payment=900)["analysis"]["home"]
    d = client.get("/api/real-estate").json()
    by = {p["id"]: p for p in d["properties"]}
    assert (by[home]["owed"], by[home]["equity"], by[home]["ltv"]) == (300_000, 200_000, 60.0)
    assert (by[cabin]["owed"], by[cabin]["equity"], by[cabin]["ltv"]) == (0, 200_000, 0.0)
    assert by[empty]["equity"] is None and by[empty]["ltv"] is None
    loans = {a["id"]: a for a in d["loans"]}
    assert set(loans) == {first["id"], second["id"], car["id"]}
    assert loans[first["id"]]["property_id"] == home and loans[first["id"]]["has_terms"]
    assert loans[car["id"]]["property_id"] is None and not loans[car["id"]]["has_terms"]
    # The home's cost has the interest and escrow of every loan on it, whichever loan is open.
    assert x["equity"] == 200_000 and x["costs"]["now"]["parts"] == [
        {"id": "interest", "amount": pytest.approx(240_000 * 0.06 / 12 + 60_000 * 0.09 / 12)}, {"id": "escrow", "amount": 300}]


def test_a_closed_loan_is_left_out_and_removing_the_home_frees_its_loan(client):  # noqa: F811
    home = _home(client, "Home", 300_000)
    a = _acct(client, "Mortgage", "loan", 100_000)
    _terms(client, a["id"], property_id=home)
    client.delete(f"/api/properties/{home}", headers=H)
    d = client.get("/api/real-estate").json()
    assert d["properties"] == [] and d["loans"][0]["property_id"] is None
    client.put(f"/api/book/accounts/{a['id']}", json={"closed": True}, headers=H)
    assert client.get("/api/real-estate").json()["loans"] == []


def test_the_value_by_day_is_there_without_a_loan(client):  # noqa: F811
    from sqlmodel import Session

    from app import db
    from app.models import Snapshot

    pid = _home(client, "Home", 300_000)
    with Session(db.get_engine()) as s:
        for k in (3, 2, 1):
            s.add(Snapshot(day=date.today() - timedelta(days=k), kind="property", ref=f"property:{pid}", label="Home",
                           category="property", asset="USD", value_usd=300_000 - k))
        s.commit()
    pts = client.get("/api/real-estate").json()["properties"][0]["history"]
    assert [p["home"] for p in pts][:3] == [299_997, 299_998, 299_999]


def test_the_page_opens_and_every_page_links_to_it(client):  # noqa: F811
    page = client.get("/real-estate").text
    assert 'x-data="estate"' in page and "/static/js/real-estate.js" in page and "/static/js/loan.js" in page
    for path in ("/", "/accounts", "/spending", "/performance", "/tax"):
        assert client.get(path).text.count('href="/real-estate"') >= 2, path  # the top bar and the phone's More sheet

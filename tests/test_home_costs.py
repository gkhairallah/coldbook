"""What a home costs to own: property tax, insurance and HOA dues (app/services/home_costs.py)."""
from datetime import date, timedelta

import httpx
import pytest
from sqlmodel import Session, select

from app import db
from app.models import Property, PropertyTax
from app.services import home_costs, loans
from app.services import properties as props
from tests.test_assets import H, client  # noqa: F401
from tests.test_ledger import _acct, _tx

TODAY = date.today()
KEY = "rc_test_key_0123456789abcdef"


def _home(**kw) -> int:
    with Session(db.get_engine()) as s:
        p = Property(**({"label": "Home", "override_value": 500_000} | kw))
        s.add(p)
        s.commit()
        return p.id


def _costs(client, pid):  # noqa: F811
    return next(p for p in client.get("/api/properties").json()["properties"] if p["id"] == pid)["costs"]


def _ago(days):
    return (TODAY - timedelta(days=days)).isoformat()


def test_tax_payments_are_found_and_a_year_counts_each_instalment_once(client):  # noqa: F811
    pid = _home()
    chk = _acct(client, "Checking", "cash", 90_000)
    for days, amt, payee in ((750, 1900, "Example County Tax Coll"), (620, 1900, "Example County Tax Coll"),
                             (385, 2000, "Example County Tax Coll"), (258, 2000, "County Of Example Internet"),
                             (18, 2100, "County Of Example Internet"), (30, 900, "IRS Tax Payment"), (40, 60, "Groceries")):
        _tx(client, chk["id"], -amt, payee, date=_ago(days))
    _tx(client, chk["id"], 300, "County Of Example Internet", date=_ago(5))  # a refund isn't a payment
    c = _costs(client, pid)
    assert c["tax_payments"]["count"] == 5 and c["tax_year"] == 4100 and c["tax_from"] == "payments"
    assert c["now"]["parts"] == [{"id": "tax", "amount": round(4100 / 12, 2)}] and c["now"]["tax_pct"] == 0.82
    assert sum(y["paid"] for y in c["years"]) == 9900

    # Your own words replace the usual ones; a second home gets nothing until it has its own.
    client.patch(f"/api/properties/{pid}", json={"tax_match": "tax coll, nothing%"}, headers=H)
    assert _costs(client, pid)["tax_payments"]["count"] == 3
    # Words no bank would write find nothing: the usual ones step in, and it says so.
    client.patch(f"/api/properties/{pid}", json={"tax_match": "Example County Tax Collector Office"}, headers=H)
    c = _costs(client, pid)["tax_payments"]
    assert c["count"] == 5 and c["match_missed"] and len(c["list"]) == 5 and c["list"][0]["amount"] == 2100
    client.patch(f"/api/properties/{pid}", json={"tax_match": ""}, headers=H)
    other = _home(label="Cabin")
    assert _costs(client, pid)["tax_payments"] is None and _costs(client, other)["tax_year"] is None


def test_typed_bills_win_over_the_record_and_can_be_removed(client):  # noqa: F811
    pid = _home()
    y = TODAY.year
    with Session(db.get_engine()) as s:
        for k, amt in ((1, 4000), (2, 3200)):
            s.add(PropertyTax(property_id=pid, year=y - k, amount=amt, source="record"))
        s.commit()
    c = _costs(client, pid)
    assert (c["tax_year"], c["tax_from"], c["tax_of"]) == (4000, "record", str(y - 1)) and c["years"][0]["change_pct"] == 25.0
    c = client.post(f"/api/properties/{pid}/taxes", json={"year": y - 1, "amount": 4400}, headers=H).json()["costs"]
    assert (c["tax_year"], c["tax_from"]) == (4400, "yours") and len(c["years"]) == 2
    client.post(f"/api/properties/{pid}/taxes", json={"year": y - 1, "amount": 4500}, headers=H)  # a correction
    assert _costs(client, pid)["tax_year"] == 4500
    assert client.post(f"/api/properties/{pid}/taxes", json={"year": 1200, "amount": 1}, headers=H).status_code == 422
    assert client.delete(f"/api/properties/{pid}/taxes/{y - 1}", headers=H).json()["costs"]["tax_year"] == 4000
    assert client.delete(f"/api/properties/{pid}/taxes/{y - 1}", headers=H).status_code == 404
    client.delete(f"/api/properties/{pid}", headers=H)
    with Session(db.get_engine()) as s:
        assert s.exec(select(PropertyTax)).all() == []


def test_the_public_record_is_looked_up_within_the_budget(client, fake_keychain):  # noqa: F811
    pid = _home(address="1 Test Way, Somewhere, CA 90000")
    fake_keychain.items[props.RENTCAST_ITEM] = KEY
    calls, answer = [], {"status": 200, "json": [{"propertyTaxes": {"2024": {"year": 2024, "total": 4065}, "x": {"total": 1}},
                                                  "taxAssessments": {"2024": {"value": 216_513}}, "hoa": {"fee": 175}}]}

    def rentcast(req):
        calls.append(req)
        assert req.url.path == "/v1/properties" and req.headers["x-api-key"] == KEY
        return httpx.Response(answer["status"], json=answer["json"])

    net = httpx.MockTransport(rentcast)
    with Session(db.get_engine()) as s:
        p = s.get(Property, pid)
        assert home_costs.refresh_due(s, net) == 1 and home_costs.refresh_due(s, net) == 0
        assert len(calls) == 1 and props.calls_this_month(s) == 1 and p.hoa_month == 175
        home_costs.save_bill(s, p, 2023, 3900, None)
        row = s.exec(select(PropertyTax).where(PropertyTax.year == 2024)).one()
        assert (row.amount, row.assessed, row.source) == (4065, 216_513, "record")
        # A failure keeps the bills already known, and is tried again after a week, not every day.
        p.tax_checked_at = props.utcnow() - timedelta(days=91)
        answer.update(status=404, json={})
        assert home_costs.refresh_due(s, net) == 0 and p.tax_error and len(s.exec(select(PropertyTax)).all()) == 2
        home_costs.refresh_due(s, net)
        assert len(calls) == 2
        for _ in range(props.MONTHLY_BUDGET):
            props.count_call(s)
        p.tax_checked_at = None
        home_costs.refresh_due(s, net)
        assert len(calls) == 2
        p.tax_checked_at, p.tax_error = props.utcnow(), None
        s.add(p)
        s.commit()
    assert client.post(f"/api/properties/{pid}/taxes/check", headers=H).status_code == 429
    # Another address is another home: its record goes, your bills stay.
    fake_keychain.items.pop(props.RENTCAST_ITEM)
    c = client.patch(f"/api/properties/{pid}", json={"address": "2 Test Way, Somewhere, CA 90000"}, headers=H).json()["costs"]
    assert [y["year"] for y in c["years"]] == [2023] and c["checked_at"] is None


def test_escrow_is_never_added_to_the_same_bill():
    c = {"tax_year": 4800.0, "insurance_year": None, "hoa_month": 50.0}
    parts = {x["id"]: x["amount"] for x in home_costs.monthly(c, escrow=540, interest=1000)["parts"]}
    assert parts == {"interest": 1000, "tax": 400, "insurance": 140, "hoa": 50}
    assert home_costs.monthly(c | {"tax_year": None, "hoa_month": None}, escrow=540)["parts"] == [{"id": "escrow", "amount": 540}]
    both = home_costs.monthly(c | {"insurance_year": 2400.0}, escrow=540)
    assert both["escrow_short"] == 60 and {x["id"] for x in both["parts"]} == {"tax", "insurance", "hoa"}
    assert home_costs.monthly({"tax_year": None, "insurance_year": None, "hoa_month": None}) is None


def test_a_mortgage_shows_the_whole_cost_of_the_home(client):  # noqa: F811
    first = loans.add_months(TODAY.replace(day=1), -23)
    bought = loans.add_months(first, -1)
    pid = _home(purchase_price=375_000, purchase_date=bought, insurance_year=1200)
    owed = loans.plan(300_000, loans.monthly_rate(6.0), 360, first)[23][1]
    a = _acct(client, "Example Mortgage", "loan", 300_000, opening_date=bought.isoformat())
    client.post(f"/api/book/accounts/{a['id']}/balances", json={"balance": owed}, headers=H)
    for y in range(bought.year, TODAY.year + 1):
        client.post(f"/api/properties/{pid}/taxes", json={"year": y, "amount": 3650}, headers=H)
    h = client.put(f"/api/book/accounts/{a['id']}/loan", headers=H, json={
        "rate_pct": 6, "original": 300_000, "first_payment": first.isoformat(), "term_months": 360, "property_id": pid,
        "payee": "example"}).json()["analysis"]["home"]
    assert [x["id"] for x in h["costs"]["now"]["parts"]] == ["interest", "tax", "insurance"]
    o = h["owned"]
    assert o["market"] == 125_000 and o["missing"] == [] and o["tax"] == pytest.approx(10 * (TODAY - bought).days, rel=0.01)
    assert o["net"] == pytest.approx(o["market"] - o["interest"] - o["tax"], abs=0.01)
    client.delete(f"/api/properties/{pid}/taxes/{bought.year + 1}", headers=H)
    o = client.get(f"/api/book/accounts/{a['id']}/loan").json()["analysis"]["home"]["owned"]
    assert o["missing"] == [str(bought.year + 1)]


def test_a_july_tax_year_puts_december_and_april_on_one_bill(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr("app.services.ledger.today", lambda: date(2026, 12, 26))
    ca = _home(address="1 Test Way, Somewhere, CA 90000", purchase_date=date(2024, 6, 20))
    chk = _acct(client, "Checking", "cash", 90_000, opening_date="2024-01-01")
    for d, amt in (("2024-12-03", 2000), ("2025-04-03", 2000), ("2025-12-08", 2100), ("2026-04-13", 2100), ("2026-12-08", 2200)):
        _tx(client, chk["id"], -amt, "Example County Tax Coll", date=d)
    c = _costs(client, ca)
    assert [(y["label"], y["paid"]) for y in c["years"]] == [("2026–27", 2200), ("2025–26", 4200), ("2024–25", 4000)]
    assert c["starts"] == 7 and c["this_year"] == 2026 and c["tax_year"] == 4300
    with Session(db.get_engine()) as s:  # ten days of 2023–24 at the purchase aren't a missing bill
        p = s.get(Property, ca)
        assert home_costs.since(p, home_costs.view(s, p), date(2026, 12, 26)) == {"tax": 10_400, "missing": []}
        assert home_costs.starts(Property(label="x", address="5 Elm St, Reno, NV 89501")) == 1
        assert home_costs.starts(Property(label="x", address="5 Elm St, Reno, CA 90001-1234, USA")) == 7
    c = client.patch(f"/api/properties/{ca}", json={"tax_starts": 1}, headers=H).json()["costs"]
    assert [y["paid"] for y in c["years"]] == [4300, 4100, 2000] and c["years"][0]["label"] == "2026"


def test_a_restart_does_not_put_the_next_sync_off(client):  # noqa: F811
    from datetime import datetime, timezone

    from app import scheduler
    from app.models import Source, SyncState

    def wait():
        return (scheduler._next_sync(60) - datetime.now(timezone.utc)).total_seconds() / 60

    assert wait() == pytest.approx(60, abs=0.2)  # never synced
    with Session(db.get_engine()) as s:
        st = s.get(SyncState, Source.LEDGER) or SyncState(source=Source.LEDGER)
        for ago, due in ((20, 40), (300, 1)):
            st.last_started = datetime.now(timezone.utc) - timedelta(minutes=ago)
            s.add(st)
            s.commit()
            assert wait() == pytest.approx(due, abs=0.2)

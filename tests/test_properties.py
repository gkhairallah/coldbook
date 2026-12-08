"""Properties: estimates from Zillow (via Copilot), RentCast and your own, the median, and net worth."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine
from sqlmodel.pool import StaticPool

from app import db
from app.models import CopilotAccount
from app.services import properties as props

H = {"X-Requested-With": "coldbook"}
KEY = "rc_test_key_0123456789abcdef"


@pytest.fixture()
def client(monkeypatch, fake_keychain):
    from app import main, scheduler

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    db.set_engine(eng)
    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(scheduler, "reschedule", lambda *a: None)
    monkeypatch.setattr(scheduler, "trigger_ledger_sync_async", lambda: None)
    monkeypatch.setattr(scheduler, "trigger_property_refresh_async", lambda: None)
    monkeypatch.setattr("app.api.routes._prices.current", lambda: {})
    calls = []

    def rentcast(req: httpx.Request):
        calls.append(req)
        assert req.headers["x-api-key"] == KEY
        if req.url.params.get("squareFootage") == "2210":
            return httpx.Response(200, json={"price": 800_000, "subjectProperty": {"squareFootage": 2210, "bedrooms": 5}})
        return httpx.Response(200, json={"price": 810_000, "priceRangeLow": 700_000, "priceRangeHigh": 950_000,
                                         "subjectProperty": {"squareFootage": 1450, "bedrooms": 4, "bathrooms": 2},
                                         "comparables": [{"squareFootage": 1800}, {"squareFootage": 2000}]})

    real = props.fetch_rentcast
    monkeypatch.setattr(props, "fetch_rentcast", lambda a, k, t=None, d=None: real(a, k, httpx.MockTransport(rentcast), d))
    with Session(eng) as s:
        s.add(CopilotAccount(id="z1", name="Single Family", institution="Zillow", type="real-estate real estate",
                             category="property", balance=761_000))
        s.add(CopilotAccount(id="c1", name="Checking", institution="Chase", type="depository checking",
                             category="cash", balance=10_000))
        s.commit()
        from app.plugins.copilot_money.service import set_enabled
        set_enabled(s, True)
        assert props.adopt_copilot_properties(s) == 1 and props.adopt_copilot_properties(s) == 0
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        c.calls = calls
        yield c


def test_median_of_sources_and_no_double_count(client, fake_keychain):
    data = client.get("/api/properties").json()
    (home,) = data["properties"]
    assert home["value"] == 761_000 and home["method"] == "Zillow estimate"
    nw = client.get("/api/networth").json()
    assert nw["net_worth_usd"] == 771_000  # the Zillow account is counted once, through the property
    assert all(a["id"] != "z1" for a in nw["accounts"])

    # RentCast key: write-only, then a lookup once the address is saved
    assert client.put("/api/settings/rentcast", json={"api_key": KEY}, headers=H).json()["configured"] is True
    assert KEY not in client.get("/api/properties").text
    assert fake_keychain.items[props.RENTCAST_ITEM] == KEY
    home = client.patch(f"/api/properties/{home['id']}", json={"address": "1 Test Way, Somewhere, CA 90000"}, headers=H).json()
    assert len(client.calls) == 1 and home["value"] == (761_000 + 810_000) / 2
    # A manual check right after is refused (protects the 50 lookups/month free plan)
    assert client.post(f"/api/properties/{home['id']}/rentcast", headers=H).status_code == 429

    home = client.post(f"/api/properties/{home['id']}/estimates", json={"source": "Redfin", "value": 824_204}, headers=H).json()
    assert home["value"] == 810_000 and home["method"] == "median of 3 estimates"
    assert home["range"] == [700_000, 950_000] and home["spread"] == 63_204

    home = client.patch(f"/api/properties/{home['id']}", json={"override_value": 800_000}, headers=H).json()
    assert home["value"] == 800_000 and home["method"] == "your value"
    home = client.patch(f"/api/properties/{home['id']}", json={"override_value": None}, headers=H).json()
    assert home["value"] == 810_000


def test_multiple_properties_and_removal(client):
    r = client.post("/api/properties", json={"label": "Rental"}, headers=H).json()
    client.post(f"/api/properties/{r['id']}/estimates", json={"source": "Appraisal", "value": 750_000}, headers=H)
    nw = client.get("/api/networth").json()
    prop = next(b for b in nw["breakdown"] if b["id"] == "property")
    assert prop["usd"] == 761_000 + 750_000 and prop["accounts"] == 2
    assert client.post("/api/properties", json={"label": "Ghost", "copilot_account_id": "nope"}, headers=H).status_code == 422
    est_id = client.get("/api/properties").json()["properties"][1]["estimates"][0]["id"]
    assert client.delete(f"/api/properties/{r['id']}/estimates/{est_id}", headers=H).json()["value"] == 0
    assert client.delete(f"/api/properties/{r['id']}", headers=H).status_code == 200
    assert len(client.get("/api/properties").json()["properties"]) == 1


def test_rentcast_errors_are_stored_not_raised(client, fake_keychain, monkeypatch):
    fake_keychain.items[props.RENTCAST_ITEM] = KEY
    monkeypatch.setattr(props, "fetch_rentcast", lambda *a, **k: (_ for _ in ()).throw(props.RentcastError("RentCast rejected the API key")))
    pid = client.get("/api/properties").json()["properties"][0]["id"]
    home = client.patch(f"/api/properties/{pid}", json={"address": "2 Test Way"}, headers=H).json()
    assert home["rentcast_error"] == "RentCast rejected the API key" and home["value"] == 761_000


def test_rentcast_is_separate_from_sync_and_budgeted(client, fake_keychain):
    from app.config import Settings
    from app.services.sync import run_sync

    fake_keychain.items[props.RENTCAST_ITEM] = KEY
    with Session(db.get_engine()) as s:
        p = s.exec(__import__("sqlmodel").select(props.Property)).first()
        p.address = "1 Test Way"
        s.add(p)
        s.commit()
        run_sync(s, Settings(), specs=[])
        assert client.calls == []  # the full sync never spends RentCast calls
        assert props.refresh_due(s) == 1 and len(client.calls) == 1
        assert props.refresh_due(s) == 0  # checked recently: nothing more this month
        assert props.usage(s)["calls_this_month"] == 1
        from app.models import Setting
        s.merge(Setting(key=f"rentcast_calls:{props._month()}", value=str(props.HARD_LIMIT)))
        s.commit()
        p.rentcast_at = None
        assert props.refresh_rentcast(s, p) is False and "limit" in p.rentcast_error
        assert len(client.calls) == 1


def test_relinking_zillow_moves_it_and_drops_the_placeholder(client):
    # The Copilot home was auto-created as a placeholder (no address, nothing added)
    (auto,) = client.get("/api/properties").json()["properties"]
    mine = client.post("/api/properties", json={"label": "Home", "address": "1 Test Way"}, headers=H).json()
    mine = client.patch(f"/api/properties/{mine['id']}", json={"copilot_account_id": "z1"}, headers=H).json()
    assert mine["value"] == 761_000
    ids = [p["id"] for p in client.get("/api/properties").json()["properties"]]
    assert ids == [mine["id"]] and auto["id"] not in ids
    # A property with its own data keeps existing when the Zillow link moves away
    other = client.post("/api/properties", json={"label": "Rental", "address": "2 Test Way"}, headers=H).json()
    client.patch(f"/api/properties/{other['id']}", json={"copilot_account_id": "z1"}, headers=H)
    homes = {p["id"]: p for p in client.get("/api/properties").json()["properties"]}
    assert homes[mine["id"]]["copilot_account_id"] is None and homes[other["id"]]["copilot_account_id"] == "z1"


def test_correcting_home_details_revalues_with_rentcast(client, fake_keychain):
    fake_keychain.items[props.RENTCAST_ITEM] = KEY
    pid = client.get("/api/properties").json()["properties"][0]["id"]
    home = client.patch(f"/api/properties/{pid}", json={"address": "1 Test Way"}, headers=H).json()
    assert home["rentcast_subject"]["sqft"] == 1450 and home["rentcast_subject"]["comp_median_sqft"] == 1900
    n = len(client.calls)
    for field, v in (("beds", 5), ("baths", 3.5), ("sqft", 2210)):  # each field saves on its own
        home = client.patch(f"/api/properties/{pid}", json={field: v}, headers=H).json()
    assert len(client.calls) == n and home["details_pending"] is True  # no call per field
    home = client.post(f"/api/properties/{pid}/rentcast", headers=H).json()  # allowed within 20 h
    assert len(client.calls) == n + 1 and home["details_pending"] is False
    assert client.calls[-1].url.params["squareFootage"] == "2210" and client.calls[-1].url.params["bedrooms"] == "5"
    assert client.post(f"/api/properties/{pid}/rentcast", headers=H).status_code == 429
    rc = next(e for e in home["estimates"] if e["kind"] == "rentcast")
    assert rc["value"] == 800_000 and home["rentcast_subject"]["used_your_details"] is True


HPI_CSV = (
    '"Austin-Round Rock-San Marcos, TX",12420,2024,2,542.86,( 2.44)\n'
    '"Austin-Round Rock-San Marcos, TX",12420,2026,2,583.00,( 3.47)\n'
    '"Austin-Round Rock-San Marcos, TX",12420,2026,3,581.77,( 5.19)\n'
    '"Abilene, TX",10180,2026,3,-,-\n'
)


def test_last_sale_plus_market_and_leaving_a_source_out(client, monkeypatch, tmp_path):
    from app.services import hpi

    f = tmp_path / "hpi.csv"
    f.write_text(HPI_CSV)
    monkeypatch.setattr(hpi, "CACHE", f)
    pid = client.get("/api/properties").json()["properties"][0]["id"]
    home = client.patch(f"/api/properties/{pid}", json={"purchase_price": 740_000, "purchase_date": "2024-05-14",
                                                        "hpi_cbsa": "12420"}, headers=H).json()
    est = next(e for e in home["estimates"] if e["kind"] == "hpi")
    assert est["value"] == round(740_000 * 581.77 / 542.86, 2) and "2024 Q2 → 2026 Q3" in est["note"]
    assert home["value"] == pytest.approx((761_000 + est["value"]) / 2, abs=0.01)
    # Leave Zillow out: still shown, not counted
    home = client.put(f"/api/properties/{pid}/sources/zillow", json={"counted": False}, headers=H).json()
    assert home["value"] == est["value"] and not next(e for e in home["estimates"] if e["kind"] == "zillow")["counted"]
    home = client.put(f"/api/properties/{pid}/sources/zillow", json={"counted": True}, headers=H).json()
    assert home["value"] == pytest.approx((761_000 + est["value"]) / 2, abs=0.01)
    assert client.put(f"/api/properties/{pid}/sources/bogus", json={"counted": False}, headers=H).status_code == 404
    assert [m["id"] for m in client.get("/api/properties/metros").json()["metros"]] == ["12420"]  # metros with no published index are left out


def test_metro_guess_from_city(tmp_path):
    from app.services import hpi

    f = tmp_path / "hpi.csv"
    f.write_text(HPI_CSV)
    assert hpi.guess_metro("1 Main St, Austin, TX 78701", f) == "12420"
    assert hpi.guess_metro("1 Main St, Pflugerville, TX 78660", f) is None

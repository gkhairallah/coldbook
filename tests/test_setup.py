"""The setup guide (/setup) and the guided tour's anchors."""
import json
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.config import ROOT
from app.services import region

H = {"X-Requested-With": "coldbook"}
TEMPLATES = ROOT / "app" / "templates"


@pytest.fixture
def client(monkeypatch):
    import app.api.routes as routes
    import app.db as db
    from app import main, scheduler
    from app.db import get_session

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(db, "_engine", engine)
    monkeypatch.setattr(routes, "get_engine", lambda: engine)
    monkeypatch.setattr("app.services.manual_assets.fetch_spot", lambda prices=None: {})
    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(scheduler, "trigger_ledger_sync_async", lambda *a, **k: None)

    def session():
        with Session(engine) as s:
            yield s

    main.app.dependency_overrides[get_session] = session
    with TestClient(main.app, base_url="http://localhost:8787") as c:
        yield c
    main.app.dependency_overrides.pop(get_session, None)


def test_offered_while_empty_then_gone(client):
    d = client.get("/api/setup").json()
    assert d["empty"] and d["show"] and d["state"] is None and "coinbase" in d["parts"]
    client.post("/api/ownership/businesses", json={"name": "Acme LLC", "pct": 50}, headers=H)
    assert client.get("/api/setup").json()["empty"]  # a business alone holds nothing
    assert client.post("/api/book/accounts", json={"name": "Checking", "category": "cash", "balance": 10}, headers=H).status_code == 200
    d = client.get("/api/setup").json()
    assert d["have"]["accounts"] == 1 and not d["empty"] and not d["show"]  # an install in use is never nagged


def test_left_half_way_finished_and_hidden(client):
    put = lambda **b: client.put("/api/setup", json=b, headers=H)
    d = put(state="started", step="accounts", picks=["wallets", "accounts"]).json()
    assert d["step"] == "accounts" and d["picks"] == ["wallets", "accounts"] and d["show"]
    client.post("/api/book/accounts", json={"name": "Checking", "category": "cash", "balance": 10}, headers=H)
    assert client.get("/api/setup").json()["show"]  # still half way
    d = put(state="done", step="done").json()
    assert not d["show"] and d["picks"] == ["wallets", "accounts"]
    assert not put(state="hidden").json()["show"]
    assert put(state="nope").status_code == put(step="nope").status_code == put(picks=["nope"]).status_code == 422


def test_hidden_stays_hidden_with_nothing_added(client):
    assert client.get("/api/setup").json()["show"]
    client.put("/api/setup", json={"state": "hidden"}, headers=H)
    assert not client.get("/api/setup").json()["show"]


def test_the_requests_the_guide_makes(client):
    """The bodies static/js/setup.js sends must keep being accepted by the routes it borrows."""
    p = client.post("/api/properties", json={"label": "Home"}, headers=H).json()
    assert client.patch(f"/api/properties/{p['id']}", json={"override_value": 350000}, headers=H).json()["value"] == 350000
    r = client.post("/api/metals/items", json={"metal": "gold", "form": "coin", "weight": 1, "weight_unit": "ozt",
                                               "purity": 1, "quantity": 2, "product": None}, headers=H)
    assert r.status_code == 200, r.text
    r = client.post("/api/settings/ledger", json={"key": "0x52908400098527886E0F7030069857D2E4169EE7", "label": None,
                                                  "script_type": "auto", "asset": "ETH"}, headers=H)
    assert r.status_code == 200, r.text
    h = client.get("/api/setup").json()["have"]
    assert (h["home"], h["metals"], h["wallets"]) == (1, 1, 1)


def test_home_shows_crypto_parts_only_with_crypto(client):
    assert 'data-crypto=""' in client.get("/").text
    client.post("/api/book/accounts", json={"name": "Everyday checking", "type": "checking", "balance": 100}, headers=H)
    assert client.get("/api/portfolio").json()["configured"]["crypto"] is False
    r = client.post("/api/settings/ledger", json={"key": "0x52908400098527886E0F7030069857D2E4169EE7", "label": None,
                                                  "script_type": "auto", "asset": "ETH"}, headers=H)
    assert r.status_code == 200, r.text
    assert client.get("/api/portfolio").json()["configured"]["crypto"] is True
    assert 'data-crypto="1"' in client.get("/").text


def test_canada_leaves_coinbase_out(client):
    assert 'x-show="step === \'coinbase\'"' in client.get("/setup").text
    client.put("/api/setup", json={"picks": ["coinbase", "accounts"]}, headers=H)
    region._code = "CA"
    d = client.get("/api/setup").json()
    assert "coinbase" not in d["parts"] and d["picks"] == ["accounts"]
    assert 'x-show="step === \'coinbase\'"' not in client.get("/setup").text


def test_new_install_goes_to_the_guide(client, monkeypatch):
    from app.services import terms

    monkeypatch.setattr(terms, "_cache", None)
    assert 'data-next="/setup"' in client.get("/welcome").text
    monkeypatch.setattr(terms, "_cache", {"version": "0"})  # an install that accepted earlier terms
    assert 'data-next="/"' in client.get("/welcome").text


def test_tour_points_at_things_that_exist():
    js = (ROOT / "app" / "static" / "js" / "tour.js").read_text(encoding="utf-8")
    html = {p.name: p.read_text(encoding="utf-8") for p in TEMPLATES.glob("*.html")}
    shared = html["_topnav.html"] + html["_mnav.html"] + html["_assistant.html"]
    page = {"/": html["index.html"] + shared, "/accounts": html["accounts.html"] + html["_metals.html"] + shared,
            "/real-estate": html["real_estate.html"] + shared, "/spending": html["spending.html"] + shared, "/performance": html["performance.html"] + shared,
            "/tax": html["tax.html"] + shared}
    steps = re.findall(r'\{ part: "(\w+)",(?: us: true,)? page: "([^"]+)"(?:, at: "([\w-]+)")?', js)
    assert len(steps) == js.count('{ part: "') > 20
    for _, where, at in steps:
        assert "tour.js" in page[where]
        assert not at or f'data-tour="{at}"' in page[where] or f"'{at}' : null" in page[where], (where, at)
    app_js = (ROOT / "app" / "static" / "js" / "app.js").read_text(encoding="utf-8")
    for section in re.findall(r'open: "(\w+)"', js):
        assert f'{{ id: "{section}"' in app_js, section

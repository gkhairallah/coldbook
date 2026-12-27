"""The Canadian version: Canadian dollar totals, what is hidden there, the exchange rates, switching and back.
Every name and number is made up; the Bank of Canada is a fake."""
import json
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app import db
from app.models import CoinbaseAccount, CoinbaseTx, DcaPlan, LedgerAccount, PriceCache, Setting, Snapshot
from app.services import fx, history, region
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)
from tests.test_import_wizard import _s
from tests.test_plaid import _link, _on, fake  # noqa: F401

TODAY = date.today()
CAD = 0.8  # US dollars per Canadian dollar: 1 USD = 1.25 CAD


@pytest.fixture()
def rate(client, monkeypatch):  # noqa: F811
    usd = {"BTC": 50000.0, "PAXG": 2410.0, "CAD": CAD}
    monkeypatch.setattr("app.api.routes._prices.usd_of", lambda c: usd.get(c, 1.0))
    monkeypatch.setattr("app.api.region.start_catch_up", lambda: None)
    return client


def _switch(c, code):
    r = c.put("/api/region", json={"code": code}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def _account(c, name, cur, balance, category="cash"):
    r = c.post("/api/book/accounts", json={"name": name, "category": category, "balance": balance, "currency": cur,
                                           "opening_date": (TODAY - timedelta(days=5)).isoformat()}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def _put_rate(s, day, cad_per_usd):
    s.add(PriceCache(asset="CAD", hour_utc=datetime(day.year, day.month, day.day, tzinfo=timezone.utc), usd=1 / cad_per_usd))


# ---- what counts and what is shown -------------------------------------------------------------------------

def test_united_states_is_the_default_and_unchanged(rate):
    assert rate.get("/api/region").json()["code"] == "US"
    _account(rate, "Checking", "USD", 1000)
    _account(rate, "Chequing", "CAD", 700)
    assert rate.get("/api/networth").json()["net_worth_usd"] == 1000
    page = rate.get("/").text
    assert "openTrade()" in page and 'href="/tax"' in page and "Request Coinbase support" not in page
    assert rate.get("/tax").status_code == 200 and rate.get("/api/coinbase/activity").status_code == 200


def test_canada_counts_canadian_accounts_and_not_us_ones(rate):
    _account(rate, "Checking", "USD", 1000)
    _account(rate, "Chequing", "CAD", 700)
    assert _switch(rate, "CA")["currency"] == "CAD"
    nw = rate.get("/api/networth").json()
    assert nw["net_worth_usd"] == 700
    assert {a["name"]: a["in_net_worth"] for a in nw["ledger"]} == {"Checking": False, "Chequing": True}
    r = rate.post("/api/book/accounts", json={"name": "New one", "category": "cash", "balance": 5}, headers=H)
    assert r.status_code == 200
    with _s() as s:
        assert s.exec(select(LedgerAccount).where(LedgerAccount.name == "New one")).one().currency == "CAD"
    _switch(rate, "US")
    assert rate.get("/api/networth").json()["net_worth_usd"] == 1000


def test_metals_are_valued_in_canadian_dollars(rate):
    item = {"metal": "gold", "product": "Maple Leaf 1 oz", "form": "coin", "quantity": 2, "weight": 1,
            "weight_unit": "ozt", "purity": 0.9999}
    r = rate.post("/api/metals/items", json=item, headers=H)
    assert r.status_code == 200, r.text
    us = rate.get("/api/networth").json()["metals"]["total_usd"]
    assert us > 0
    _switch(rate, "CA")
    assert rate.get("/api/networth").json()["metals"]["total_usd"] == pytest.approx(us / CAD, abs=0.02)


def test_without_an_exchange_rate_nothing_is_shown_in_the_wrong_currency(rate, monkeypatch):
    region._code = "CA"
    monkeypatch.setattr("app.api.routes._prices.usd_of", lambda c: None)
    from app.api.routes import _prices

    with _s() as s:
        hp = fx.HomePrices(_prices, s)
        assert hp.current() == {} and hp.of("BTC") is None and hp.of("CAD") == 1.0
        _put_rate(s, TODAY - timedelta(days=2), 1.25)  # the Bank of Canada's last rate steps in
        s.commit()
        assert fx.HomePrices(_prices, s).current()["BTC"] == pytest.approx(62500)


def test_canada_hides_coinbase_taxes_and_copilot(rate):
    _switch(rate, "CA")
    for path in ("/api/coinbase/activity", "/api/trading", "/api/tax/holdings", "/api/copilot"):
        r = rate.get(path)
        assert r.status_code == 403 and r.headers["X-Region"] == "blocked", path
    r = rate.get("/tax", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    # Money can't move, whatever a page left open still offers.
    for path in ("/api/trading/preview", "/api/trading/confirm", "/api/transfers/preview", "/api/transfers/confirm",
                 "/api/dca", "/api/moves", "/api/trading/enable"):
        assert rate.post(path, json={}, headers=H).status_code == 403, path
    page = rate.get("/").text
    assert "Request Coinbase support" in page and region.COINBASE_REQUEST_URL.replace("&", "&amp;") in page
    assert 'data-region="CA"' in page and 'data-cur="CAD"' in page
    assert "openTrade()" not in page and 'href="/tax"' not in page and "RentCast" not in page
    assert "copilot_money" not in {p["id"] for p in rate.get("/api/plugins").json()["plugins"]}
    for path in ("/accounts", "/real-estate", "/spending", "/performance"):
        text = rate.get(path).text
        assert 'href="/tax"' not in text and 'data-cur="CAD"' in text and "RentCast" not in text, path


def test_every_money_moving_route_is_refused_in_canada():
    from app.main import app

    region._code = "CA"
    paths = [p for p in app.openapi()["paths"] if re.search(r"trading|dca|transfers|moves|coinbase|/tax(?!es)", p)]  # /taxes: a home's tax bills, kept by hand
    assert len(paths) > 30
    for p in paths:
        assert region.blocked_reason(re.sub(r"\{[^}]+\}", "1", p)), p
    assert region.blocked_reason("/api/properties/1/taxes/check") and not region.blocked_reason("/api/properties/1/taxes")


# ---- hidden, not deleted -----------------------------------------------------------------------------------

def test_sync_and_recurring_buys_leave_hidden_coinbase_alone(rate, monkeypatch):
    from app import scheduler
    from app.config import Settings
    from app.services import trading
    from app.services.sync import run_sync

    ran = []
    monkeypatch.setattr(trading, "trade_portfolios", lambda *a: ran.append(1) or [])
    with _s() as s:
        s.add(CoinbaseAccount(id="usd", currency="USD", balance="250"))
        s.add(CoinbaseTx(id="t1", account_id="usd", currency="USD", type="fiat_deposit", amount="250", native_usd=250,
                         created_at=datetime(2026, 1, 5, tzinfo=timezone.utc)))
        s.add(DcaPlan(asset="BTC", amount_usd=25))
        s.commit()
    _switch(rate, "CA")
    scheduler.run_trade_tick()
    assert ran == []
    with _s() as s:
        run_sync(s, Settings(_env_file=None), specs=[], clients={})  # in the US, no key means the rows go
        assert s.get(CoinbaseTx, "t1") and s.get(CoinbaseAccount, "usd")
        assert s.exec(select(DcaPlan)).one().paused is False
    assert not rate.get("/api/portfolio").json()["configured"]["coinbase"]
    _switch(rate, "US")
    scheduler.run_trade_tick()
    assert ran == [1]


def test_switch_waits_for_an_open_order(rate, monkeypatch):
    monkeypatch.setattr("app.api.data._blockers", lambda s: ["a buy order is open"])
    r = rate.put("/api/region", json={"code": "CA"}, headers=H)
    assert r.status_code == 409 and "a buy order is open" in r.json()["detail"]
    assert rate.put("/api/region", json={"code": "FR"}, headers=H).status_code == 422
    assert region.code() == "US"


def test_choice_survives_a_restart(rate):
    _switch(rate, "CA")
    region._code = "US"
    with _s() as s:
        assert region.load(s) == "CA"


# ---- history -----------------------------------------------------------------------------------------------

def test_history_converts_old_rows_and_never_rewrites_them(rate):
    day = TODAY - timedelta(days=30)
    with _s() as s:
        s.add(Snapshot(day=day, kind="crypto", ref="ledger:x", label="Bitcoin", category="crypto", asset="BTC",
                       quantity=1, price=40000, value_usd=40000))
        s.add(Snapshot(day=day, kind="crypto", ref="coinbase:BTC", label="Coinbase", category="crypto", asset="BTC",
                       quantity=1, price=40000, value_usd=40000))
        s.add(Snapshot(day=day, kind="copilot", ref="copilot:a", label="Bank", category="cash", value_usd=900))
        _put_rate(s, day, 1.4)
        s.commit()

    def total(s):
        return history.totals(s, "all", day, day)["series"][0]["values"]

    with _s() as s:
        assert total(s) == [80900]
        region._code = "CA"
        assert total(s) == [56000]
        assert {r.value_usd for r in s.exec(select(Snapshot)).all()} == {40000, 900}
        region._code = "US"
        assert total(s) == [80900]


def test_catch_up_gives_canadian_accounts_their_past(rate, monkeypatch):
    from app import scheduler
    from app.api import region as api

    _account(rate, "Chequing", "CAD", 700)
    with _s() as s:  # Coldbook was already recording history, without this account
        for n in (2, 1):
            s.add(Snapshot(day=TODAY - timedelta(days=n), kind="metals", ref="metals:gold", category="metals", value_usd=1))
        s.commit()
    monkeypatch.setattr(fx, "_fetch", lambda a, b, t=None: {TODAY - timedelta(days=1): 1.25})
    monkeypatch.setattr(scheduler, "run_history_snapshot", lambda: None)
    _switch(rate, "CA")
    api.catch_up()
    with _s() as s:
        rows = s.exec(select(Snapshot).where(Snapshot.kind == "ledger")).all()
        assert rows and {(r.currency, r.value_usd) for r in rows} == {("CAD", 700.0)}


# ---- exchange rates ----------------------------------------------------------------------------------------

def _mem():
    eng = create_engine("sqlite://")
    SQLModel.metadata.create_all(eng)
    return Session(eng)


def test_bank_of_canada_rates_are_fetched_once_and_cached():
    asked = []

    def boc(req):
        asked.append(dict(req.url.params))
        fri = date(2026, 11, 6)
        return httpx.Response(200, json={"observations": [
            {"d": "2017-01-03", "FXUSDCAD": {"v": "1.34"}}, {"d": fri.isoformat(), "FXUSDCAD": {"v": "1.40"}}, {"d": "2026-11-09", "FXUSDCAD": {"v": "1.41"}},
            {"d": "2026-11-11", "FXUSDCAD": {}}, {"d": TODAY.isoformat(), "FXUSDCAD": {"v": "1.38"}}]})

    t = httpx.MockTransport(boc)
    with _mem() as s:
        assert fx.refresh(s, transport=t) == 0 and not asked  # the US never asks
        region._code = "CA"
        assert fx.refresh(s, transport=t) == 4
        assert asked[0]["start_date"] == "2017-01-03"
        assert fx.refresh(s, transport=t) == 0 and len(asked) == 1  # today's rate is there already
        r = fx.Rates(s)
        assert r.on(date(2026, 11, 8)) == pytest.approx(1.40)  # a Sunday uses Friday's
        assert r.on(date(2016, 5, 1)) is None
        assert r.between("CAD", "USD", date(2026, 11, 9)) == pytest.approx(1 / 1.41)


def test_rates_unavailable_is_not_fatal():
    region._code = "CA"
    with _mem() as s:
        assert fx.refresh(s, transport=httpx.MockTransport(lambda r: httpx.Response(503))) == 0
        assert fx.Rates(s).home(TODAY) is None


# ---- setup, plugins, demo ----------------------------------------------------------------------------------

def test_setup_asks_new_installs_only(rate, monkeypatch):
    from app import legal
    from app.services import terms

    monkeypatch.setattr(terms, "_cache", None)
    assert "Where do you live?" in rate.get("/welcome").text
    ok = {"version": legal.TERMS_VERSION, "agree": True}
    assert rate.post("/api/terms/accept", json={**ok, "region": "XX"}, headers=H).status_code == 422
    assert not terms.accepted()
    assert rate.post("/api/terms/accept", json={**ok, "region": "CA"}, headers=H).status_code == 200
    assert region.code() == "CA"
    # Someone who already used Coldbook and only meets a new version of the terms isn't asked or switched.
    with _s() as s:
        s.delete(s.get(Setting, region.KEY))
        s.commit()
    region._code = "US"
    monkeypatch.setattr(terms, "TERMS_VERSION", "999")
    assert "Where do you live?" not in rate.get("/welcome").text


def test_plaid_asks_for_banks_of_your_country(rate, fake):  # noqa: F811
    _switch(rate, "CA")
    _on(rate)
    _link(rate, fake)
    create = next(b for p, b in fake.calls if p == "/link/token/create")
    assert create["country_codes"] == ["CA"]
    p = rate.get("/api/portfolio").json()
    assert p["configured"]["plaid"] and p["currency"] == "CAD"
    # A login linked in Canada is repaired as a Canadian one, also after moving.
    _switch(rate, "US")
    from app.plugins.plaid import service as plaid

    with _s() as s:
        [it] = plaid.items(s)
    fake.finished = False
    r = rate.post("/api/plaid/link", json={"item_id": it["item_id"]}, headers=H)
    assert r.status_code == 200, r.text
    last = [b for p, b in fake.calls if p == "/link/token/create"][-1]
    assert last["country_codes"] == ["CA"]


def test_assistant_knows_the_country(rate):
    from app.plugins.assistant import prompt, tools

    names = {t["name"] for t in tools.schemas()}
    assert {"get_tax_summary", "get_lots"} <= names
    _switch(rate, "CA")
    assert {t["name"] for t in tools.schemas()} == names - {"get_tax_summary", "get_lots"}
    with _s() as s:
        assert tools.run(s, "get_lots", {}, {"view": "all"})["error"]
        assert not tools.run(s, "get_crypto_holdings", {}, {"view": "all"})["error"]
        assert "Canadian dollars" in prompt.dynamic(s, "all", "/")


def test_demo_sample_can_be_canadian(tmp_path):
    from app import demo

    dest = tmp_path / "demo.db"
    dest.write_bytes(demo.SHIPPED_DB.read_bytes())
    demo.localize(dest, "US")
    assert demo.region_of(dest) == "US" and dest.read_bytes() == demo.SHIPPED_DB.read_bytes()
    demo.localize(dest, "CA")
    assert demo.region_of(dest) == "CA"
    con = sqlite3.connect(dest)
    assert con.execute("SELECT DISTINCT currency FROM ledgeraccount").fetchall() == [("CAD",)]
    assert con.execute("SELECT count(*) FROM ledgeraccount WHERE source = 'copilot'").fetchone() == (0,)
    names = json.dumps(con.execute("SELECT name FROM ledgeraccount").fetchall())
    con.close()
    # the balance already includes what Copilot listed: nothing counts twice
    assert "RRSP" in names and "401(k)" not in names and "Roth" not in names

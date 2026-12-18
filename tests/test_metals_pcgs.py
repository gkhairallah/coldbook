"""PCGS price-guide lookups: faked HTTP, made-up certificates and coin numbers."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, create_engine
from sqlmodel.pool import StaticPool

from app import db
from app.services import manual_assets as ma
from app.services import metals_pcgs as pc

H = {"X-Requested-With": "coldbook"}
TOKEN = "t" * 40


@pytest.fixture()
def calls(monkeypatch):
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        assert req.headers["authorization"] == f"bearer {TOKEN}"
        if "GetCoinFactsByCertNo/000123" in req.url.path:
            return httpx.Response(200, json={"PCGSNo": "8950", "CertNo": "000123", "Grade": "MS63",
                                             "PriceGuideValue": 4100.0, "IsValidRequest": True,
                                             "ServerMessage": "Request successful"})
        if "GetCoinFactsByCertNo" in req.url.path:
            return httpx.Response(200, json={"IsValidRequest": False, "ServerMessage": "Invalid CertNo"})
        if req.url.path.endswith("GetCoinFactsByGrade"):
            q = req.url.params
            price = {("8950", "64", "true"): 5200.0, ("8950", "62", "false"): 0}.get(
                (q["PCGSNo"], q["GradeNo"], q["PlusGrade"]), 3500.0)
            return httpx.Response(200, json={"PCGSNo": q["PCGSNo"], "PriceGuideValue": price, "IsValidRequest": True})
        return httpx.Response(404)

    monkeypatch.setattr(pc, "_transport", httpx.MockTransport(handler))
    return seen


@pytest.fixture()
def client(monkeypatch, fake_keychain, calls):
    from app import main, scheduler

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    db.set_engine(eng)
    for name in ("start", "trigger_ledger_sync_async", "trigger_trade_tick_soon"):
        monkeypatch.setattr(scheduler, name, lambda *a: None)
    monkeypatch.setattr("app.api.routes._prices.current", lambda: {"BTC": 50000.0})
    monkeypatch.setattr("app.api.routes._prices.usd_of", lambda c: {"BTC": 50000.0}.get(c, 1.0))
    monkeypatch.setattr(ma, "_transport", httpx.MockTransport(
        lambda req: httpx.Response(200, json={"spot_usd_oz": 4000.0, "silver_usd_oz": 50.0, "stale": False})))
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        c.kc = fake_keychain
        yield c


def coin(client, **kw):
    body = {"metal": "gold", "product": "$20 Liberty Head Double Eagle", "form": "coin", "quantity": 1,
            "weight": 1.075, "weight_unit": "ozt", "purity": 0.9, **kw}
    r = client.post("/api/metals/items", json=body, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["items"][-1]


def test_grades_parse():
    assert pc.parse_grade("MS64+") == (64, True)
    assert pc.parse_grade("PR65") == (65, False)
    assert pc.parse_grade("63") == (63, False)
    assert pc.parse_grade("AU 58") == (58, False)
    assert pc.parse_grade("") is None and pc.parse_grade("Genuine") is None and pc.parse_grade("MS99") is None


def test_token_is_write_only_and_needed(client):
    i = coin(client, grader="PCGS", grade="MS63", serial="000123")
    r = client.post(f"/api/metals/items/{i['id']}/pcgs", headers=H)
    assert r.status_code == 400 and "token" in r.json()["detail"]
    assert client.put("/api/metals/pcgs/token", json={"token": "short"}, headers=H).status_code == 400
    r = client.put("/api/metals/pcgs/token", json={"token": "Bearer " + TOKEN}, headers=H)
    assert r.status_code == 200 and r.json()["has_token"] is True and TOKEN not in r.text
    assert client.kc.items[pc.TOKEN_ITEM] == TOKEN
    assert TOKEN not in client.get("/api/metals").text


def test_lookup_by_cert_and_by_grade(client, calls):
    client.put("/api/metals/pcgs/token", json={"token": TOKEN}, headers=H)
    a = coin(client, grader="PCGS", grade="MS63", serial="000123")
    r = client.post(f"/api/metals/items/{a['id']}/pcgs", headers=H).json()
    item = next(i for i in r["items"] if i["id"] == a["id"])
    assert item["market_usd"] == 4100.0 and item["market_source"] == "PCGS price guide, cert 000123"
    assert item["pcgs_no"] == "8950" and item["value_basis"] == "estimate"
    # an NGC coin: by PCGS number and grade, plus grade passed through; a row of 2 counts both pieces
    b = coin(client, grader="NGC", grade="MS64+", pcgs_no="8950", quantity=2)
    r = client.post(f"/api/metals/items/{b['id']}/pcgs", headers=H).json()
    item = next(i for i in r["items"] if i["id"] == b["id"])
    assert item["market_usd"] == 10400.0 and item["market_source"] == "PCGS price guide, #8950 grade 64+"
    assert r["pcgs"]["calls_today"] == 2


def test_errors_are_plain(client):
    client.put("/api/metals/pcgs/token", json={"token": TOKEN}, headers=H)
    raw = coin(client)  # no grade, no number
    assert "PCGS coin number" in client.post(f"/api/metals/items/{raw['id']}/pcgs", headers=H).json()["detail"]
    bad = coin(client, grader="PCGS", grade="MS63", serial="999")
    assert client.post(f"/api/metals/items/{bad['id']}/pcgs", headers=H).json()["detail"] == "PCGS: Invalid CertNo"
    none = coin(client, grader="NGC", grade="MS62", pcgs_no="8950")
    r = client.post(f"/api/metals/items/{none['id']}/pcgs", headers=H)
    assert r.status_code == 400 and "no price-guide value" in r.json()["detail"]


def test_update_all_shares_calls_and_keeps_your_estimates(client, calls):
    client.put("/api/metals/pcgs/token", json={"token": TOKEN}, headers=H)
    for _ in range(3):
        coin(client, grader="NGC", grade="MS63", pcgs_no="8950")
    coin(client, grader="NGC", grade="MS63", pcgs_no="8950", market_usd=9999.0, market_source="Dealer quote")
    coin(client, grader="NGC", grade="MS61")  # no PCGS number: can't be looked up
    r = client.post("/api/metals/pcgs/update", headers=H).json()
    x = r["result"]
    assert x["updated"] == 3 and x["kept_yours"] == 1 and x["not_lookupable"] == 1 and len(calls) == 1
    vals = sorted(i["market_usd"] or 0 for i in r["items"])
    assert vals == [0, 3500.0, 3500.0, 3500.0, 9999.0]


def test_daily_limit(client, calls):
    from sqlmodel import Session

    client.put("/api/metals/pcgs/token", json={"token": TOKEN}, headers=H)
    with Session(db.get_engine()) as s:
        from datetime import date

        ma._kv_set(s, pc.CALLS_KEY, json.dumps({"date": date.today().isoformat(), "count": pc.DAILY_LIMIT}))
        s.commit()
    i = coin(client, grader="PCGS", grade="MS63", serial="000123")
    r = client.post(f"/api/metals/items/{i['id']}/pcgs", headers=H)
    assert r.status_code == 400 and "used up" in r.json()["detail"] and not calls
    x = client.post("/api/metals/pcgs/update", headers=H).json()["result"]
    assert x["updated"] == 0 and x["skipped"] == 1 and not calls


def test_reset_with_remove_keys_forgets_the_token():
    from app.api.data import keychain_items

    assert pc.TOKEN_ITEM in keychain_items()


def test_demo_blocks_lookups(monkeypatch):
    from app import demo

    monkeypatch.setattr(demo, "ACTIVE", True)
    assert demo.blocked_reason("POST", "/api/metals/items/3/pcgs")
    assert demo.blocked_reason("POST", "/api/metals/pcgs/update")
    assert demo.blocked_reason("PUT", "/api/metals/pcgs/token")

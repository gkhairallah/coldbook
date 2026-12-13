"""Manual accounts (pension-style) and the precious metals inventory."""
from datetime import date, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, create_engine
from sqlmodel.pool import StaticPool

from app import db
from app.services import manual_assets as ma

H = {"X-Requested-With": "coldbook"}


@pytest.fixture()
def client(monkeypatch, fake_keychain):
    from app import main, scheduler

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    SQLModel.metadata.create_all(eng)
    db.set_engine(eng)
    for name in ("start", "trigger_ledger_sync_async", "trigger_trade_tick_soon"):
        monkeypatch.setattr(scheduler, name, lambda *a: None)
    monkeypatch.setattr("app.api.routes._prices.current", lambda: {"BTC": 50000.0})
    monkeypatch.setattr("app.api.routes._prices.usd_of", lambda c: {"BTC": 50000.0, "PAXG": 2410.0}.get(c, 1.0))
    calls = []

    def spot(req):
        calls.append(req.url.path)
        return httpx.Response(200, json={"spot_usd_oz": 2400.0, "silver_usd_oz": 30.0, "stale": False,
                                         "updated_at": "2026-12-06T05:00:00Z"})
    monkeypatch.setattr(ma, "_transport", httpx.MockTransport(spot))
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        c.spot_calls = calls
        with eng.connect() as conn:  # like the app's engine (app/db.py): foreign keys enforced (one shared connection)
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        yield c


def test_manual_account_counts_keeps_history_and_flags_stale(client):
    old = (date.today() - timedelta(days=120)).isoformat()
    r = client.post("/api/manual-accounts", json={"name": "State pension", "category": "retirement", "balance": 150000,
                                                   "as_of": old, "remind_days": 90}, headers=H)
    assert r.status_code == 200, r.text
    a = r.json()
    assert a["stale"] and a["age_days"] == 120
    nw = client.get("/api/networth").json()
    ret = next(b for b in nw["breakdown"] if b["id"] == "retirement")
    assert ret["usd"] == 150000 and nw["stale_manual"] == ["State pension"]
    r = client.put(f"/api/manual-accounts/{a['id']}", json={"balance": 155000, "as_of": date.today().isoformat()}, headers=H)
    b = r.json()
    assert not b["stale"] and [h["balance"] for h in b["history"]] == [155000, 150000]
    # Left out of the total, still listed
    client.put(f"/api/manual-accounts/{a['id']}", json={"counted": False}, headers=H)
    nw = client.get("/api/networth").json()
    assert not any(x["id"] == "retirement" and x["usd"] for x in nw["breakdown"])
    assert nw["manual"][0]["name"] == "State pension"


def test_metals_value_from_pure_ounces_and_spot(client):
    r = client.post("/api/metals/items", json={"metal": "gold", "product": "American Gold Eagle 1 oz", "form": "coin",
                                               "quantity": 10, "weight": 1.0909, "weight_unit": "ozt", "purity": 0.9167,
                                               "cost_usd": 20000, "purchase_date": "2020-01-15"}, headers=H)
    assert r.status_code == 200, r.text
    r = client.post("/api/metals/items", json={"metal": "silver", "product": "Silver bar 1 kg", "form": "bar",
                                               "quantity": 2, "weight": 1, "weight_unit": "kg", "purity": 0.999,
                                               "premium_pct": 5}, headers=H)
    v = r.json()
    gold = next(i for i in v["items"] if i["metal"] == "gold")
    assert abs(gold["fine_oz"] - 10.0) < 0.001 and abs(gold["value_usd"] - 24000) < 5
    assert gold["held"]["long_term"] and abs(gold["gain_usd"] - 4000) < 5
    silver = next(i for i in v["items"] if i["metal"] == "silver")
    assert abs(silver["fine_oz"] - 64.237) < 0.01 and abs(silver["value_usd"] - 64.237 * 30 * 1.05) < 1
    nw = client.get("/api/networth").json()
    met = next(b for b in nw["breakdown"] if b["id"] == "metals")
    assert abs(met["usd"] - v["total_usd"]) < 0.01 and met["accounts"] == 2
    assert client.spot_calls == ["/api/v1/spot"]  # cached after the first fetch
    # Platinum has no feed: your own price is used
    client.post("/api/metals/items", json={"metal": "platinum", "quantity": 1, "weight": 1, "weight_unit": "ozt",
                                           "purity": 0.9995}, headers=H)
    assert client.get("/api/metals").json()["unpriced"] == ["Platinum"]
    v = client.put("/api/metals/settings", json={"manual_prices": {"platinum": 1000}, "counted_today": True}, headers=H).json()
    assert v["unpriced"] == [] and v["last_counted"] == date.today().isoformat()
    assert "Precious metals inventory" in client.get("/metals/print").text


def test_gold_falls_back_to_paxg_and_keeps_last_silver(client, monkeypatch):
    from app.api.routes import _prices
    from app.db import get_engine
    from sqlmodel import Session

    with Session(get_engine()) as s:
        ma.refresh_spot(s, _prices)  # good prices first
        monkeypatch.setattr(ma, "_transport", httpx.MockTransport(lambda r: httpx.Response(503)))
        spot = ma.refresh_spot(s, _prices)
    assert spot["gold"]["price"] == 2410.0 and spot["gold"]["source"].startswith("PAX Gold")
    assert spot["silver"]["price"] == 30.0  # last good price kept


def test_bad_metal_input_is_refused(client):
    r = client.post("/api/metals/items", json={"metal": "copper", "quantity": 1, "weight": 1, "weight_unit": "ozt",
                                               "purity": 0.9}, headers=H)
    assert r.status_code == 400

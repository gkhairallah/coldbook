"""Precious metals 0.12.0: graded coins, market estimates, unknown costs, invoice evidence, location codes, CSV.

All data here is made up (the repository is public): "Acme Coins", certificate 000123 and the like.
"""
from __future__ import annotations

import csv
import io
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine as sa_create_engine
from sqlalchemy import inspect, text
from sqlmodel import SQLModel, create_engine
from sqlmodel.pool import StaticPool

from app import db
from app.services import manual_assets as ma

H = {"X-Requested-With": "coldbook"}
SPOT = 4000.0


@pytest.fixture()
def client(monkeypatch, fake_keychain):
    from app import main, scheduler

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    db.set_engine(eng)
    for name in ("start", "trigger_ledger_sync_async", "trigger_trade_tick_soon"):
        monkeypatch.setattr(scheduler, name, lambda *a: None)
    monkeypatch.setattr("app.api.routes._prices.current", lambda: {"BTC": 50000.0})
    monkeypatch.setattr("app.api.routes._prices.usd_of", lambda c: {"BTC": 50000.0}.get(c, 1.0))
    monkeypatch.setattr(ma, "_transport", httpx.MockTransport(
        lambda req: httpx.Response(200, json={"spot_usd_oz": SPOT, "silver_usd_oz": 50.0, "stale": False})))
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        c.kc = fake_keychain
        yield c


def coin(**kw):
    body = {"metal": "gold", "product": "$20 Liberty Head Double Eagle", "form": "coin", "quantity": 1,
            "weight": 1.075, "weight_unit": "ozt", "purity": 0.9}
    body.update(kw)
    return body


def add(client, **kw):
    r = client.post("/api/metals/items", json=coin(**kw), headers=H)
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------- synthetic inventory (made up)

def fixture_rows() -> list[dict]:
    """11 holders with the awkward cases: 3 identical uncertified eagles, a '+' grade, an invoice '*', one invoice
    line linking 4 holders across two graders, one linking 3 of a larger printed quantity, 1 unlinked, no costs."""
    rows = []
    for i in range(3):  # identical, no certificate: must stay 3 rows
        rows.append({"tag": f"T{i + 1}", "product": "$10 Liberty Head Eagle", "issue": "1900", "grader": "NGC",
                     "grade": "MS62+", "gross_g": "16.718119", "fineness": "0.900", "fine_gold_ozt": "0.48375",
                     "invoice_line": "4", "invoice_grade": "MS62", "reference_price_usd": "1700.00", "match": "Probable"})
    for i in range(4):  # one line, two grading services
        rows.append({"tag": f"U{i + 1}", "product": "$20 Liberty Head Double Eagle", "issue": "1890-S",
                     "grader": "NGC" if i < 3 else "PCGS", "grade": "MS61", "gross_g": "33.436238", "fineness": "0.900",
                     "fine_gold_ozt": "0.9675", "invoice_line": "2", "invoice_grade": "MS61",
                     "reference_price_usd": "3000.25", "match": "Aligned"})
    for i in range(3):
        rows.append({"tag": f"V{i + 1}", "product": "$20 Saint-Gaudens Double Eagle", "issue": "1925",
                     "grader": "PCGS", "grade": "MS63", "gross_g": "33.436238", "fineness": "0.900",
                     "fine_gold_ozt": "0.9675", "invoice_line": "9", "invoice_grade": "MS63*",
                     "reference_price_usd": "3050.50", "match": "Printed only" if i == 0 else "Aligned"})
    for i in range(1):  # not on the invoice
        rows.append({"tag": f"W{i + 1}", "product": "$20 Liberty Head Double Eagle", "issue": "1895-?",
                     "grader": "PCGS", "grade": "MS60", "gross_g": "33.436238", "fineness": "0.900",
                     "fine_gold_ozt": "0.9675", "match": "Unmatched"})
    for r in rows:
        r.update(metal="Gold", form="Coin", quantity="1", reference_dealer="Acme Coins",
                 reference_order="1001" if r.get("invoice_line") else "", certification_number="",
                 personal_cost_usd="", acquisition_date="")
    return rows


def to_csv(rows: list[dict]) -> str:
    cols = sorted({k for r in rows for k in r})
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


def expected(rows):
    fine = sum(Decimal(r["fine_gold_ozt"]) * int(r["quantity"]) for r in rows)
    linked = [r for r in rows if r.get("invoice_line")]
    return fine, sum(Decimal(r["reference_price_usd"]) for r in linked), len(linked)


# ---------------------------------------------------------------- weights and value

def test_pre_1933_presets_are_exact(client):
    for _ in range(5):
        add(client)
    for _ in range(3):
        add(client, product="$10 Liberty Head Eagle", weight=0.5375)
    v = client.get("/api/metals").json()
    gold = v["by_metal"][0]
    assert gold["fine_oz"] == 6.28875 and gold["value_usd"] == 25155.00 == v["melt_usd"] == v["total_usd"]
    assert abs(gold["fine_g"] - 195.6020) < 0.0001
    assert v["items"][0]["fine_oz"] == 0.9675 and v["items"][-1]["fine_oz"] == 0.48375  # 6 decimals, not 4
    labels = {p["label"] for p in v["presets"]}
    assert "US $20 Double Eagle (pre-1933)" in labels and "US $10 Eagle (pre-1933)" in labels


def test_double_discount_is_flagged(client):
    v = add(client, weight=0.9675)  # the pure weight typed as the gross weight, then 0.900 applied again
    i = v["items"][0]
    assert abs(i["fine_oz"] - 0.87075) < 1e-9 and i["warnings"] and "pure weight" in i["warnings"][0]
    assert ma.weight_warning("gold", 1.075, "ozt", 0.9) is None
    assert ma.weight_warning("gold", 1.0, "ozt", 0.9167)  # demo data's old Gold Eagle mistake
    assert ma.weight_warning("gold", 1.0909, "ozt", 0.9167) is None


def test_market_estimate_replaces_premium_and_ignores_spot(client):
    v = add(client, market_usd=4200, premium_pct=50, market_source="Price guide")
    i = v["items"][0]
    assert i["melt_usd"] == 3870.00 and i["value_usd"] == 4200.00 and i["premium_usd"] == 330.00
    assert i["value_basis"] == "estimate" and i["market_as_of"] == date.today().isoformat() and not i["estimate_stale"]
    assert v["total_usd"] == 4200.00 and v["melt_usd"] == 3870.00
    # spot falls: the estimate stays, the premium grows
    from app.db import get_engine
    from sqlmodel import Session

    with Session(get_engine()) as s:
        ma._kv_set(s, "metals:manual_prices", '{"gold": 3500}')
        s.commit()
    i = client.get("/api/metals").json()["items"][0]
    assert i["melt_usd"] == 3386.25 and i["value_usd"] == 4200.00 and i["premium_usd"] == 813.75
    # an old estimate is flagged
    old = (date.today() - timedelta(days=400)).isoformat()
    i = client.put(f"/api/metals/items/{i['id']}", json={"market_as_of": old}, headers=H).json()["items"][0]
    assert i["estimate_stale"]
    # clearing the estimate goes back to melt x (1 + premium)
    i = client.put(f"/api/metals/items/{i['id']}", json={"market_usd": None, "premium_pct": 0}, headers=H).json()["items"][0]
    assert i["value_basis"] == "melt" and i["value_usd"] == 3386.25 and i["market_as_of"] is None


def test_unknown_cost_is_disclosed_not_zero(client):
    for _ in range(3):
        add(client)
    v = client.get("/api/metals").json()
    assert v["gain_usd"] is None and v["by_metal"][0]["cost_usd"] is None
    assert v["cost_coverage"] == {"pieces": 3, "with_cost": 0, "without_cost": 3, "without_cost_oz": 2.9025,
                                  "without_cost_value": 11610.0}
    first = v["items"][0]["id"]
    v = client.put(f"/api/metals/items/{first}", json={"cost_usd": 3000}, headers=H).json()
    assert v["gain_usd"] == 870.0 and v["cost_coverage"]["with_cost"] == 1 and v["cost_coverage"]["without_cost"] == 2
    assert v["by_metal"][0]["cost_usd"] is None  # still incomplete: no total paid
    nw = client.get("/api/networth").json()
    assert nw["metals"]["gain_usd"] == 870.0


def test_invoice_evidence_never_becomes_cost_and_never_multiplies(client):
    for _ in range(5):  # five holders on one line, two graders
        add(client, ref_invoice="Acme Coins 1001", ref_line=2, ref_price_usd=3000.25, ref_label="MS61*",
            ref_match="aligned", grader="NGC")
    add(client, ref_invoice="Acme Coins 1001", ref_line=9, ref_price_usd=3050.5, ref_match="printed_only")
    add(client, ref_invoice="Acme Coins 1001", ref_line=None, ref_match="unmatched")
    v = client.get("/api/metals").json()
    (inv,) = v["invoices"]
    assert inv["pieces"] == 7 and inv["lines"] == [2, 9] and inv["line_count"] == 2
    assert inv["ref_total_usd"] == 5 * 3000.25 + 3050.5 and inv["unpriced_pieces"] == 1
    assert inv["by_match"]["aligned"] == {"pieces": 5, "ref_usd": 15001.25}
    assert all(i["cost_usd"] is None for i in v["items"]) and v["gain_usd"] is None
    assert v["items"][0]["ref_label"] == "MS61*"
    # moving one holder to the other line keeps the row count and changes the totals by exactly the difference
    one = v["items"][0]["id"]
    v = client.put(f"/api/metals/items/{one}", json={"ref_line": 9, "ref_price_usd": 3050.5}, headers=H).json()
    assert len(v["items"]) == 7 and v["invoices"][0]["ref_total_usd"] == 4 * 3000.25 + 2 * 3050.5
    assert v["by_metal"][0]["fine_oz"] == 7 * 0.9675  # evidence never changes the metal


def test_certificate_is_unique_per_grader(client):
    add(client, grader="ngc", serial="000123", grade="MS64+")
    v = client.get("/api/metals").json()["items"][0]
    assert v["grader"] == "NGC" and v["serial"] == "000123" and v["grade"] == "MS64+"
    r = client.post("/api/metals/items", json=coin(grader="NGC", serial="000123"), headers=H)
    assert r.status_code == 400 and "already in the inventory" in r.json()["detail"]
    assert client.post("/api/metals/items", json=coin(grader="PCGS", serial="000123"), headers=H).status_code == 200
    r = client.post("/api/metals/items", json=coin(grader="PCGS", serial="555", quantity=2), headers=H)
    assert r.status_code == 400 and "one row per holder" in r.json()["detail"]
    for _ in range(2):  # uncertified twins are fine
        assert client.post("/api/metals/items", json=coin(grader="NGC"), headers=H).status_code == 200


def test_bars_with_the_same_serial_are_flagged_not_refused(client):
    for _ in range(2):
        r = client.post("/api/metals/items", json={"metal": "gold", "product": "Gold bar 100 g", "form": "bar",
                                                   "quantity": 1, "weight": 100, "weight_unit": "g", "purity": 0.9999,
                                                   "serial": "AB123"}, headers=H)
        assert r.status_code == 200
    items = r.json()["items"]
    assert all("serial AB123" in i["warnings"][0] for i in items)


# ---------------------------------------------------------------- location codes

def test_location_names_stay_in_the_keychain(client):
    r = client.post("/api/metals/locations", json={"code": "hv1", "name": "Home vault"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["names"] == {"HV1": "Home vault"}
    assert client.kc.items["location:HV1"] == "Home vault"
    assert client.post("/api/metals/locations", json={"code": "HV", "name": "H V"}, headers=H).status_code == 400
    assert client.post("/api/metals/locations", json={"code": "too-long-1", "name": "Bank"}, headers=H).status_code == 422
    # an item can only point at a code
    assert client.post("/api/metals/items", json=coin(location="Home vault"), headers=H).status_code in (400, 422)
    v = add(client, location="hv1")
    assert v["items"][0]["location"] == "HV1"
    assert v["locations"] == {"codes": [{"code": "HV1", "items": 1, "pieces": 1, "named": True}], "plain_items": 0}
    # the name appears nowhere but the reveal call
    for path in ("/api/metals", "/metals/print", "/api/metals/export.csv", "/api/networth", "/api/metals/locations"):
        assert "Home vault" not in client.get(path).text, path
    assert "Home vault" in client.get("/metals/print?names=1").text  # (step-up is bypassed in this test)
    from app.db import get_engine

    with get_engine().connect() as conn:
        dump = "\n".join(conn.connection.iterdump())
    assert "Home vault" not in dump and "HV1" in dump
    # rename the code: items follow, the old keychain item goes
    r = client.put("/api/metals/locations/HV1", json={"code": "HV2", "name": "Home vault, upstairs"}, headers=H)
    assert r.json()["names"] == {"HV2": "Home vault, upstairs"} and "location:HV1" not in client.kc.items
    assert client.get("/api/metals").json()["items"][0]["location"] == "HV2"
    # a code in use can't be removed
    r = client.delete("/api/metals/locations/HV2", headers=H)
    assert r.status_code == 400 and "Move them first" in r.json()["detail"]
    item = client.get("/api/metals").json()["items"][0]["id"]
    client.put(f"/api/metals/items/{item}", json={"location": None}, headers=H)
    assert client.delete("/api/metals/locations/HV2", headers=H).status_code == 200
    assert client.kc.items == {}


def test_plain_locations_convert_to_codes(client):
    from app.db import get_engine
    from app.models import MetalItem
    from sqlmodel import Session

    with Session(get_engine()) as s:  # rows saved before 0.12.0 carry the place in plain words
        for where in ("Home safe", "Home safe", "Bank box"):
            s.add(MetalItem(metal="gold", product="Coin", quantity=1, weight=1, purity=0.9999, location=where))
        s.commit()
    assert client.get("/api/metals/locations").json()["plain_items"] == 3
    item = client.get("/api/metals").json()["items"][0]
    # editing something else keeps the old words
    assert client.put(f"/api/metals/items/{item['id']}", json={"notes": "x"}, headers=H).status_code == 200
    r = client.post("/api/metals/locations/convert", headers=H).json()
    assert r["converted"] == {"L1": "Bank box", "L2": "Home safe"} and r["plain_items"] == 0
    assert sorted(i["location"] for i in client.get("/api/metals").json()["items"]) == ["L1", "L2", "L2"]


def test_location_routes_need_step_up(tmp_path, monkeypatch, auth_store):
    from argon2 import PasswordHasher

    from app import main, scheduler
    from app.config import get_settings

    monkeypatch.setattr(auth_store, "BYPASS", False)
    monkeypatch.setattr(auth_store, "_ph", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
    dbfile = tmp_path / "crypto.db"
    monkeypatch.setattr(get_settings(), "DATABASE_PATH", dbfile)
    db.set_engine(sa_create_engine(f"sqlite:///{dbfile}", connect_args={"check_same_thread": False}))
    db.init_db()
    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(scheduler, "reschedule", lambda *a: None)
    monkeypatch.setattr(ma, "_transport", httpx.MockTransport(lambda req: httpx.Response(503)))
    pw = "correct horse battery staple"
    with TestClient(main.app, base_url="http://localhost:8787") as c:
        assert c.post("/api/auth/setup", json={"password": pw}, headers=H).status_code == 200
        d = auth_store._load()
        for sess in d["sessions"].values():
            sess["auth"] -= 600
        auth_store._save(d)
        assert c.get("/api/metals/locations").status_code == 200  # codes only: no step-up
        for method, path in (("post", "/api/metals/locations/reveal"), ("post", "/api/metals/locations"),
                             ("put", "/api/metals/locations/HV1"), ("delete", "/api/metals/locations/HV1"),
                             ("post", "/api/metals/locations/convert")):
            kw = {"json": {"code": "HV1", "name": "Vault"}} if method in ("post", "put") else {}
            r = getattr(c, method)(path, headers=H, **kw)
            assert r.status_code == 401 and r.headers.get("x-auth") == "step-up", path
        assert c.get("/metals/print?names=1").status_code == 403
        assert c.get("/metals/print").status_code == 200
        assert c.post("/api/auth/reauth", json={"password": pw}, headers=H).status_code == 200
        r = c.post("/api/metals/locations", json={"code": "HV1", "name": "Vault"}, headers=H)
        assert r.status_code == 200 and r.json()["names"] is None  # adding a place doesn't show names
        assert c.post("/api/metals/locations/reveal", headers=H).json()["names"] == {"HV1": "Vault"}
        assert c.get("/metals/print?names=1").status_code == 200
        # the confirmation is used up: showing them again asks again, even though one was just given
        assert c.post("/api/metals/locations/reveal", headers=H).status_code == 401
        assert c.post("/api/metals/locations/hide", headers=H).status_code == 200
        assert c.get("/metals/print?names=1").status_code == 403
        r = c.put("/api/metals/locations/HV1", json={"name": "Vault 2"}, headers=H)
        assert r.status_code == 200 and r.json()["names"] is None


def test_names_need_a_confirmation_even_right_after_sign_in(tmp_path, monkeypatch, auth_store):
    from argon2 import PasswordHasher

    from app import main, scheduler
    from app.config import get_settings

    monkeypatch.setattr(auth_store, "BYPASS", False)
    monkeypatch.setattr(auth_store, "_ph", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
    dbfile = tmp_path / "crypto.db"
    monkeypatch.setattr(get_settings(), "DATABASE_PATH", dbfile)
    db.set_engine(sa_create_engine(f"sqlite:///{dbfile}", connect_args={"check_same_thread": False}))
    db.init_db()
    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(scheduler, "reschedule", lambda *a: None)
    monkeypatch.setattr(ma, "_transport", httpx.MockTransport(lambda req: httpx.Response(503)))
    pw = "correct horse battery staple"
    with TestClient(main.app, base_url="http://localhost:8787") as c:
        assert c.post("/api/auth/setup", json={"password": pw}, headers=H).status_code == 200  # signs in
        assert c.post("/api/metals/locations", json={"code": "HV1", "name": "Vault"}, headers=H).status_code == 200
        r = c.post("/api/metals/locations/reveal", headers=H)
        assert r.status_code == 401 and r.headers.get("x-auth") == "step-up"  # a fresh sign-in isn't enough
        assert "Vault" not in c.get("/api/metals").text and "Vault" not in c.get("/").text
        assert c.post("/api/auth/reauth", json={"password": pw}, headers=H).status_code == 200
        d = auth_store._load()
        for sess in d["sessions"].values():
            sess["reauth"] -= 120  # a confirmation older than a minute doesn't count
        auth_store._save(d)
        assert c.post("/api/metals/locations/reveal", headers=H).status_code == 401
        assert c.post("/api/auth/reauth", json={"password": pw}, headers=H).status_code == 200
        assert c.post("/api/metals/locations/reveal", headers=H).json()["names"] == {"HV1": "Vault"}


# ---------------------------------------------------------------- CSV import and export

def test_import_preview_repeat_and_controls(client):
    rows = fixture_rows()
    text_ = to_csv(rows)
    fine, ref_total, linked = expected(rows)
    p = client.post("/api/metals/import/preview", json={"text": text_}, headers=H).json()
    assert p["counts"] == {"new": 11, "duplicate": 0, "invalid": 0}, p
    assert Decimal(str(p["new_fine_oz"])) == fine and p["without_cost"] == 11
    assert client.get("/api/metals").json()["items"] == []  # the preview writes nothing
    r = client.post("/api/metals/import", json={"text": text_}, headers=H).json()
    assert r["added"] == 11
    v = r["metals"]
    gold = v["by_metal"][0]
    assert Decimal(str(gold["fine_oz"])) == fine  # gram weights snapped to the exact troy-ounce figures
    assert Decimal(str(v["melt_usd"])) == (fine * Decimal(str(SPOT))).quantize(Decimal("0.01"))
    assert all(i["weight_unit"] == "ozt" and i["weight"] in (1.075, 0.5375) for i in v["items"])
    assert v["gain_usd"] is None and v["cost_coverage"]["without_cost"] == 11
    (inv,) = v["invoices"]
    assert inv["invoice"] == "Acme Coins 1001" and inv["pieces"] == linked == 10
    assert Decimal(str(inv["ref_total_usd"])) == ref_total and inv["lines"] == [2, 4, 9]
    assert len([i for i in v["items"] if i["issue"] == "1900"]) == 3  # identical holders stay separate rows
    assert {i["grade"] for i in v["items"]} >= {"MS62+"} and {i["ref_label"] for i in v["items"]} >= {"MS63*"}
    assert any(i["issue"] == "1895-?" for i in v["items"])
    # the same file again adds nothing
    p = client.post("/api/metals/import/preview", json={"text": text_}, headers=H).json()
    assert p["counts"] == {"new": 0, "duplicate": 11, "invalid": 0}
    assert client.post("/api/metals/import", json={"text": text_}, headers=H).json()["added"] == 0


def test_import_refuses_bad_rows_and_never_guesses(client):
    rows = fixture_rows()[:3]
    rows[0]["fine_gold_ozt"] = "0.43538"  # purity applied twice somewhere: must not be used silently
    rows[1]["gross_g"] = ""
    rows[2]["location"] = "Bank vault"  # plain words, not a code
    p = client.post("/api/metals/import/preview", json={"text": to_csv(rows)}, headers=H).json()
    assert p["counts"] == {"new": 0, "duplicate": 0, "invalid": 3}
    reasons = [r["reason"] for r in p["rows"]]
    assert "doesn't match" in reasons[0] and "gross weight" in reasons[1] and "location code" in reasons[2]
    assert client.post("/api/metals/import/preview", json={"text": ""}, headers=H).status_code == 400


def test_export_round_trip_keeps_text_exactly(client):
    client.post("/api/metals/locations", json={"code": "HV1", "name": "Home vault"}, headers=H)
    add(client, grader="NGC", serial="000123", grade="MS64+", ref_label="MS63*", issue="1910-?", tag="A7",
        location="HV1", notes="=SUM(A1) is not a formula", cost_usd=None, market_usd=4200,
        market_as_of="2026-11-01", ref_invoice="Acme Coins 1001", ref_line=8, ref_price_usd=3197.25)
    add(client, grade="AU58", serial=None, tag="A8")
    out = client.get("/api/metals/export.csv")
    assert out.headers["content-type"].startswith("text/csv") and "attachment" in out.headers["content-disposition"]
    assert "Home vault" not in out.text and "'=SUM(A1)" in out.text
    before = client.get("/api/metals").json()["items"]
    for i in before:
        client.delete(f"/api/metals/items/{i['id']}", headers=H)
    r = client.post("/api/metals/import", json={"text": out.text}, headers=H).json()
    assert r["added"] == 2
    after = r["metals"]["items"]
    keys = ("grader", "serial", "grade", "ref_label", "issue", "tag", "location", "notes", "cost_usd", "market_usd",
            "market_as_of", "ref_invoice", "ref_line", "ref_price_usd", "fine_oz", "weight", "weight_unit", "purity")
    assert [{k: i[k] for k in keys} for i in after] == [{k: i[k] for k in keys} for i in before]
    assert after[1]["serial"] is None and after[0]["serial"] == "000123"


# ---------------------------------------------------------------- migration

def test_new_columns_are_added_in_place(tmp_path, monkeypatch):
    """A 0.11.0 database: its metals rows keep their values, the new columns and the certificate index appear once."""
    from app.config import get_settings

    path = tmp_path / "crypto.db"
    eng = sa_create_engine(f"sqlite:///{path}")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE metalitem (id INTEGER PRIMARY KEY, metal VARCHAR NOT NULL, product VARCHAR NOT NULL, "
                          "form VARCHAR NOT NULL, quantity FLOAT NOT NULL, weight FLOAT NOT NULL, weight_unit VARCHAR NOT NULL, "
                          "purity FLOAT NOT NULL, premium_pct FLOAT NOT NULL, purchase_date DATE, cost_usd FLOAT, "
                          "location VARCHAR, notes VARCHAR, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"))
        conn.execute(text("INSERT INTO metalitem VALUES (1, 'gold', 'Old coin', 'coin', 2, 1.0909, 'ozt', 0.9167, 5, "
                          "'2020-01-02', 4000, 'Safe', NULL, '2026-01-01', '2026-01-01')"))
    monkeypatch.setattr(get_settings(), "DATABASE_PATH", path)
    db.set_engine(eng)
    db.init_db()
    db.init_db()  # twice: nothing changes the second time
    cols = {c["name"] for c in inspect(eng).get_columns("metalitem")}
    assert {"issue", "grader", "grade", "serial", "tag", "market_usd", "market_as_of", "market_source", "ref_invoice",
            "ref_line", "ref_label", "ref_price_usd", "ref_match"} <= cols
    assert "uq_metalitem_cert" in {i["name"] for i in inspect(eng).get_indexes("metalitem")}
    with eng.connect() as conn:
        row = conn.execute(text("SELECT product, quantity, cost_usd, location, premium_pct, grader FROM metalitem")).one()
    assert tuple(row) == ("Old coin", 2, 4000, "Safe", 5, None)

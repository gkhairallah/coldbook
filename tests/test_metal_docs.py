"""Invoice documents for metals: stored inside the database, typed by their first bytes. Made-up data only."""
from __future__ import annotations

import io

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine as sa_create_engine
from sqlmodel import SQLModel, create_engine
from sqlmodel.pool import StaticPool

from app import db
from app.services import manual_assets as ma

H = {"X-Requested-With": "coldbook"}
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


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
        lambda req: httpx.Response(200, json={"spot_usd_oz": 4000.0, "silver_usd_oz": 50.0, "stale": False})))
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        yield c


def coin(client, invoice="Acme Coins 1001", **kw):
    body = {"metal": "gold", "product": "$20 Liberty Head Double Eagle", "form": "coin", "quantity": 1,
            "weight": 1.075, "weight_unit": "ozt", "purity": 0.9, "ref_invoice": invoice, **kw}
    r = client.post("/api/metals/items", json=body, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def attach(client, data, invoice="Acme Coins 1001", filename="invoice.pdf"):
    return client.post("/api/metals/docs", params={"invoice": invoice, "filename": filename}, content=data,
                       headers={**H, "Content-Type": "application/octet-stream"})


def test_attach_open_and_remove(client):
    coin(client)
    coin(client)
    r = attach(client, PDF)
    assert r.status_code == 200, r.text
    (inv,) = r.json()["invoices"]
    (d,) = inv["docs"]
    assert d["filename"] == "invoice.pdf" and d["mime"] == "application/pdf" and d["size"] == len(PDF)
    assert "data" not in d  # lists never carry the file itself
    got = client.get(f"/api/metals/docs/{d['id']}")
    assert got.status_code == 200 and got.content == PDF and got.headers["content-type"] == "application/pdf"
    assert got.headers["content-disposition"].startswith("inline;")
    assert got.headers["x-content-type-options"] == "nosniff"
    assert attach(client, PDF).status_code == 400  # the same file twice
    assert attach(client, PNG, filename="photo").json()["invoices"][0]["docs"][1]["filename"] == "photo.png"
    r = client.delete(f"/api/metals/docs/{d['id']}", headers=H)
    assert r.status_code == 200 and len(r.json()["invoices"][0]["docs"]) == 1


def test_only_safe_types_and_known_invoices(client):
    coin(client)
    assert attach(client, b"<html><script>alert(1)</script>", filename="x.pdf").status_code == 400
    assert attach(client, b"").status_code == 400
    assert attach(client, PDF, invoice="Nobody 9").status_code == 400  # no item points to it
    r = attach(client, PDF, filename='../../etc/"evil".pdf')
    assert r.status_code == 200
    name = r.json()["invoices"][0]["docs"][0]["filename"]
    assert "/" not in name and '"' not in name


def test_documents_are_in_the_database_and_follow_the_invoice(client):
    from sqlmodel import Session, select

    from app.models import MetalDoc

    m = coin(client)["items"][0]
    attach(client, PDF)
    with Session(db.get_engine()) as s:
        (d,) = s.exec(select(MetalDoc)).all()
        assert d.data == PDF and d.invoice == "Acme Coins 1001"
    # renaming the invoice on its only item takes the document along
    r = client.put(f"/api/metals/items/{m['id']}", json={**{k: m[k] for k in ("metal", "product", "form", "quantity",
                   "weight", "weight_unit", "purity")}, "ref_invoice": "Acme Coins 1002"}, headers=H)
    inv = r.json()["invoices"][0]
    assert inv["invoice"] == "Acme Coins 1002" and len(inv["docs"]) == 1
    # deleting the item keeps the document, listed as loose until removed
    r = client.delete(f"/api/metals/items/{m['id']}", headers=H)
    assert r.json()["invoices"] == [] and r.json()["loose_docs"][0]["filename"] == "invoice.pdf"


def test_oversized_upload_is_refused(client, monkeypatch):
    from app.services import metal_docs

    monkeypatch.setattr(metal_docs, "MAX_BYTES", 100)
    coin(client)
    assert attach(client, PDF + b"x" * 200).status_code in (400, 413)


def test_removing_needs_step_up(tmp_path, monkeypatch, auth_store):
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
    with TestClient(main.app, base_url="http://localhost:8787") as c:
        assert c.post("/api/auth/setup", json={"password": "correct horse battery staple"}, headers=H).status_code == 200
        coin(c)
        d = attach(c, PDF).json()["invoices"][0]["docs"][0]
        data = auth_store._load()
        for sess in data["sessions"].values():
            sess["auth"] -= 600
        auth_store._save(data)
        r = c.delete(f"/api/metals/docs/{d['id']}", headers=H)
        assert r.status_code == 401 and r.headers.get("x-auth") == "step-up"
    with TestClient(main.app, base_url="http://localhost:8787") as c2:  # signed out: nothing to open
        assert c2.get(f"/api/metals/docs/{d['id']}").status_code == 401


def test_demo_blocks_document_changes(monkeypatch):
    from app import demo

    monkeypatch.setattr(demo, "ACTIVE", True)
    assert demo.blocked_reason("POST", "/api/metals/docs")
    assert demo.blocked_reason("DELETE", "/api/metals/docs/3")
    assert demo.blocked_reason("GET", "/api/metals/docs/3") is None


def test_inventory_lives_on_accounts_and_setup_in_settings(client):
    """0.14.0: the inventory is the Metals tab of the Accounts page; Settings keeps only the setup."""
    acc = client.get("/accounts").text
    assert "showTab('metals')" in acc and "assets.js" in acc
    assert 'id="met-form"' in acc and "/api/metals/export.csv" in acc and "attachDoc(" in acc and "updateAllPcgs()" in acc
    home = client.get("/").text
    i = home.index("setTab === 'metals'")
    pane = home[i:home.index("setTab === 'sync'", i)]
    assert 'id="met-form"' not in pane and "attachDoc(" not in pane and "export.csv" not in pane
    assert "savePcgsToken()" in pane and "addLocation()" in pane and "saveMetalPrices()" in pane
    assert 'href="/accounts#metals"' in pane and 'href="/accounts#metals"' in home[:i]  # Settings and the Home net worth card link there

"""Settings → Danger zone: backup and reset."""
import sqlite3

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine

from app import db

H = {"X-Requested-With": "coldbook"}


@pytest.fixture()
def client(monkeypatch, tmp_path):
    from app import main, scheduler
    from app.api import data as data_mod
    from app.config import get_settings

    dbfile = tmp_path / "crypto.db"
    monkeypatch.setattr(get_settings(), "DATABASE_PATH", dbfile)
    eng = create_engine(f"sqlite:///{dbfile}", connect_args={"check_same_thread": False})
    db.set_engine(eng)
    db.init_db()
    monkeypatch.setattr(data_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(data_mod, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(scheduler, "reschedule", lambda *a: None)
    monkeypatch.setattr(scheduler, "trigger_ledger_sync_async", lambda: None)
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        yield c, tmp_path, eng


def _add_row(eng):
    from app.models import ManualAccount

    with Session(eng) as s:
        s.add(ManualAccount(name="Pension", category="retirement"))
        s.commit()


def _count(path, table):
    con = sqlite3.connect(path)
    try:
        return con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    finally:
        con.close()


def test_reset_needs_the_confirm_word(client):
    c, _, eng = client
    _add_row(eng)
    r = c.post("/api/data/reset", json={"confirm": "yes"}, headers=H)
    assert r.status_code == 400
    assert _count(eng.url.database, "manualaccount") == 1


def test_reset_backs_up_wipes_and_keeps_keys(client, fake_keychain):
    c, tmp, eng = client
    _add_row(eng)
    fake_keychain.set("LEDGER_ACCOUNTS", "[]")
    (tmp / "app.log").write_text("something personal\n")
    r = c.post("/api/data/reset", json={"confirm": "RESET"}, headers=H)
    assert r.status_code == 200, r.text
    backups = list((tmp / "backups").glob("crypto-*.db"))
    assert len(backups) == 1 and _count(backups[0], "manualaccount") == 1
    assert _count(eng.url.database, "manualaccount") == 0
    assert (tmp / "app.log").read_text() == ""
    assert "LEDGER_ACCOUNTS" in fake_keychain.items and r.json()["keys_removed"] == 0


def test_reset_can_remove_keychain_items(client, fake_keychain):
    c, _, _ = client
    for k in ("LEDGER_ACCOUNTS", "COINBASE_API_KEY_NAME", "COINBASE_TRADE_PRIVATE_KEY", "RENTCAST_API_KEY"):
        fake_keychain.set(k, "x")
    r = c.post("/api/data/reset", json={"confirm": "RESET", "remove_keys": True}, headers=H)
    assert r.status_code == 200 and r.json()["keys_removed"] == 4
    assert fake_keychain.items == {}


def test_reset_needs_the_app_header(client):
    c, _, _ = client
    assert c.post("/api/data/reset", json={"confirm": "RESET"}).status_code == 403


def test_download_backup(client):
    c, _, eng = client
    _add_row(eng)
    r = c.get("/api/data/backup")
    assert r.status_code == 200 and r.content[:15] == b"SQLite format 3"

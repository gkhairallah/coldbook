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


def test_reset_keeps_the_country(client):
    from app.services import region

    c, _, eng = client
    with Session(eng) as s:
        region.save(s, "CA")
    assert c.post("/api/data/reset", json={"confirm": "RESET"}, headers=H).status_code == 200
    with Session(eng) as s:
        assert region.chosen(s) == "CA" and region.code() == "CA"


def test_reset_can_remove_keychain_items(client, fake_keychain):
    c, _, _ = client
    for k in ("LEDGER_ACCOUNTS", "COINBASE_API_KEY_NAME", "COINBASE_TRADE_PRIVATE_KEY", "RENTCAST_API_KEY", "ANTHROPIC_API_KEY"):
        fake_keychain.set(k, "x")
    r = c.post("/api/data/reset", json={"confirm": "RESET", "remove_keys": True}, headers=H)
    assert r.status_code == 200 and r.json()["keys_removed"] == 5
    assert fake_keychain.items == {}


def test_reset_needs_the_app_header(client):
    c, _, _ = client
    assert c.post("/api/data/reset", json={"confirm": "RESET"}).status_code == 403


def test_download_backup(client):
    c, _, eng = client
    _add_row(eng)
    r = c.get("/api/data/backup")
    assert r.status_code == 200 and r.content[:15] == b"SQLite format 3"


def _add_history(eng):
    from datetime import date

    from app.models import Snapshot

    with Session(eng) as s:
        s.add(Snapshot(day=date(2026, 6, 1), kind="manual", ref="manual:1", label="Pension", category="retirement",
                       value_usd=1000.0))
        s.commit()


def test_reset_clears_the_net_worth_history_and_the_backup_keeps_it(client):
    c, tmp, eng = client
    _add_history(eng)
    assert c.post("/api/data/reset", json={"confirm": "RESET"}, headers=H).status_code == 200
    assert _count(eng.url.database, "snapshot") == 0
    assert _count(next((tmp / "backups").glob("crypto-*.db")), "snapshot") == 1


def test_rebuilding_synced_data_keeps_the_net_worth_history(client):
    """An older database layout drops what a sync can rebuild (app/db.py), never your own history."""
    from sqlalchemy import text

    from app.models import Source, Transaction, utcnow

    c, _, eng = client
    _add_history(eng)
    with Session(eng) as s:
        s.add(Transaction(asset="BTC", tx_hash="h1", timestamp_utc=utcnow(), source=Source.LEDGER, tx_type="BUY"))
        s.commit()
    with eng.begin() as conn:
        conn.execute(text("UPDATE setting SET value = '1' WHERE key = 'schema_version'"))
    db.init_db()
    assert _count(eng.url.database, "transaction") == 0 and _count(eng.url.database, "snapshot") == 1


def _add_accounts(eng):
    """An account kept by hand with everything that hangs off it."""
    from datetime import date

    from app.models import (BalancePoint, Category, Holding, ImportBatch, ImportRecipe, LedgerAccount, LedgerTx,
                            LedgerTxTag, PayeeMemory, Setting, Tag, TxOverlay)

    with Session(eng) as s:
        s.add(LedgerAccount(id=1, name="Credit union checking", category="cash", opening_balance=100.0))
        s.add(Category(id=1, name="Groceries", kind="expense"))
        s.add(Tag(id=1, name="Household"))
        s.add(LedgerTx(id=1, account_id=1, date=date(2026, 6, 1), amount=-20.0, payee="Grocer", category_id=1, type="expense"))
        s.add(LedgerTxTag(tx_id=1, tag_id=1))
        s.add(TxOverlay(source="copilot", source_ref="t-1", note="Split with Jane Doe", tags='["Household"]'))
        s.add(Holding(account_id=1, symbol="VTI", quantity=2.0, price=250.0))
        s.add(BalancePoint(account_id=1, date=date(2026, 6, 2), balance=80.0))
        s.add(PayeeMemory(payee_key="grocer", payee="Grocer", category_id=1))
        s.add(ImportBatch(id=1, kind="workbook", file_name="january.xlsx", file_hash="0" * 64))
        s.add(ImportRecipe(id=1, name="Bank export", fingerprint="1" * 64, recipe='{"version": 1, "sheets": []}'))  # a saved mapping
        s.add(Setting(key=LINK_KEY, value='[{"path": "/home/jane/Money.xlsx"}]'))  # the linked workbook
        s.commit()


BOOK_TABLES = ("ledgeraccount", "ledgertx", "category", "tag", "ledgertxtag", "txoverlay", "holding", "balancepoint",
               "payeememory", "importbatch", "importrecipe")
LINK_KEY = "book:workbook_links"


def _linked(path) -> int:
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT COUNT(*) FROM setting WHERE key = ?", (LINK_KEY,)).fetchone()[0]
    finally:
        con.close()


def test_reset_clears_accounts_and_transactions_and_the_backup_keeps_them(client):
    c, tmp, eng = client
    _add_accounts(eng)
    assert c.post("/api/data/reset", json={"confirm": "RESET"}, headers=H).status_code == 200
    backup = next((tmp / "backups").glob("crypto-*.db"))
    for table in BOOK_TABLES:
        assert _count(eng.url.database, table) == 0, table
        assert _count(backup, table) == 1, table
    # The linked workbook is forgotten too (the file itself is never touched); the backup remembers it.
    assert (_linked(eng.url.database), _linked(backup)) == (0, 1)
    assert c.get("/api/book/workbook/link").json() == {"linked": False} and c.get("/api/book/imports").json() == {"imports": []}
    # A fresh start: the standard categories come back the first time the page asks for them.
    assert len(c.get("/api/book/categories").json()["categories"]) > 5
    assert c.get("/api/book/accounts").json()["accounts"] == []


def test_rebuilding_synced_data_keeps_accounts_and_transactions(client):
    """Accounts and transactions you keep by hand are your own records: a layout change never drops them."""
    from sqlalchemy import text

    c, _, eng = client
    _add_accounts(eng)
    with eng.begin() as conn:
        conn.execute(text("UPDATE setting SET value = '1' WHERE key = 'schema_version'"))
    db.init_db()
    for table in BOOK_TABLES:
        assert _count(eng.url.database, table) == 1, table
    assert _linked(eng.url.database) == 1


def test_download_backup_needs_a_fresh_password_or_passkey(client, monkeypatch):
    from app.services import auth

    c, _, eng = client
    _add_row(eng)
    monkeypatch.setattr(auth, "BYPASS", False)
    monkeypatch.setattr(auth, "session", lambda token: True)
    monkeypatch.setattr(auth, "touch", lambda token: None)
    monkeypatch.setattr(auth, "recently_confirmed", lambda token: False)
    for r in (c.get("/api/data/backup"), c.post("/api/data/backup/confirm", headers=H)):
        assert r.status_code == 401 and r.headers.get("X-Auth") == "step-up"
    monkeypatch.setattr(auth, "recently_confirmed", lambda token: True)
    assert c.post("/api/data/backup/confirm", headers=H).json() == {"ok": True}
    r = c.get("/api/data/backup")
    assert r.status_code == 200 and r.content[:15] == b"SQLite format 3"

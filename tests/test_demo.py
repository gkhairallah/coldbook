"""Demo mode: the sample database, and the hard blocks that keep demo mode away from keys, network and money."""
import json
import os
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from app import demo, demo_data

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def demo_db(tmp_path_factory):
    path = tmp_path_factory.mktemp("demo") / "demo.db"
    info = demo_data.build(path, seed=7, as_of=date(2026, 12, 1))
    return path, info


def _rows(path, sql):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_sample_database_has_every_kind_of_data(demo_db):
    path, info = demo_db
    assert info["transactions"] > 500
    assert not Path(str(path) + "-wal").exists()
    counts = {t: _rows(path, f'SELECT COUNT(*) FROM "{t}"')[0][0] for t in
              ("transaction", "walletaddress", "coinbaseaccount", "coinbasetx", "taxlot", "dcaplan", "tradeorder",
               "sendrequest", "copilotaccount", "property", "metalitem", "pricecache", "manualbasis",
               "ledgeraccount", "ledgertx", "category", "tag", "ledgertxtag", "holding", "balancepoint", "payeememory")}
    assert all(n > 0 for t, n in counts.items() if t != "taxlot"), counts
    assets = {r[0] for r in _rows(path, "SELECT DISTINCT asset FROM \"transaction\" WHERE upper(source) = 'LEDGER'")}
    assert assets == {"BTC", "ETH", "SOL", "XRP", "LTC"}
    portfolios = {r[0] for r in _rows(path, "SELECT DISTINCT portfolio FROM coinbaseaccount")}
    assert portfolios == {"primary", "personal"}
    biz = json.loads(_rows(path, "SELECT value FROM setting WHERE key = 'own:businesses'")[0][0])
    assert biz == [{"id": "b1", "name": "Acme LLC", "pct": 50.0}]
    # Accounts kept by hand: all editable, with a good run of transactions, and none dated after the sample's day.
    # Next to them, the Copilot accounts mirrored by the plugin's transactions switch (every one but Coinbase),
    # locked, with a few months of transactions in the checking account and the card.
    assert counts["ledgertx"] > 300 and counts["holding"] >= 4
    assert _rows(path, "SELECT source, COUNT(*) FROM ledgeraccount GROUP BY source ORDER BY source") == \
        [("copilot", 9), ("manual", 5)]  # 3 kept by hand + the pension and HSA (moved from manual accounts)
    assert _rows(path, "SELECT COUNT(*) FROM ledgeraccount WHERE source = 'copilot' AND source_ref = 'cp-cb'")[0][0] == 0
    by = dict(_rows(path, "SELECT source, COUNT(*) FROM ledgertx GROUP BY source"))
    assert by["manual"] > 300 and 40 < by["copilot"] < 150
    assert _rows(path, "SELECT MAX(date) FROM ledgertx")[0][0] <= "2026-12-01"
    assert _rows(path, "SELECT COUNT(*) FROM ledgertx WHERE type = 'transfer' AND transfer_pair_id IS NULL "
                       "AND source = 'manual'")[0][0] == 0
    # Copilot's card payments are paired; the one unpaired Copilot transfer is the dinner Copilot excludes.
    assert _rows(path, "SELECT COUNT(*) FROM ledgertx WHERE type = 'transfer' AND transfer_pair_id IS NULL "
                       "AND source = 'copilot'")[0][0] == 1
    rep = json.loads(_rows(path, "SELECT value FROM setting WHERE key = 'copilot_tx_report'")[0][0])
    assert rep["skipped"]["split_parent"] == 1 and rep["skipped"]["deleted"] == 1 and rep["conflicts"] == []


def test_sample_is_repeatable(demo_db, tmp_path):
    path, _ = demo_db
    again = tmp_path / "again.db"
    demo_data.build(again, seed=7, as_of=date(2026, 12, 1))
    q = 'SELECT tx_hash, amount_base FROM "transaction" ORDER BY tx_hash'
    assert _rows(path, q) == _rows(again, q)
    q = "SELECT day, kind, ref, quantity, price, value_usd, backfilled FROM snapshot ORDER BY day, kind, ref"
    assert _rows(path, q) == _rows(again, q)
    q = "SELECT account_id, date, amount, payee, category_id, type, dedupe_hash FROM ledgertx ORDER BY id"
    assert _rows(path, q) == _rows(again, q)


def test_sample_has_a_net_worth_history(demo_db):
    """About three years back (daily for the last 400 days), ending in a full snapshot on the sample's date."""
    path, _ = demo_db
    days = [r[0] for r in _rows(path, "SELECT DISTINCT day FROM snapshot ORDER BY day")]
    assert len(days) > 450 and days[-1] == "2026-12-01" and days[0] < "2024-01-01"
    gaps = [(date.fromisoformat(b) - date.fromisoformat(a)).days for a, b in zip(days, days[1:])]
    assert set(gaps[-400:]) == {1} and set(gaps[:-400]) == {7}
    assert _rows(path, "SELECT COUNT(*) FROM snapshot WHERE day = '2026-12-01' AND backfilled")[0][0] == 0
    assert _rows(path, "SELECT COUNT(*) FROM snapshot WHERE day < '2026-12-01' AND NOT backfilled")[0][0] == 0
    kinds = {r[0] for r in _rows(path, "SELECT DISTINCT kind FROM snapshot WHERE day = '2026-12-01'")}
    assert kinds == {"crypto", "copilot", "property", "metals", "ledger"}  # manual accounts moved to ledger (0.10.1)
    year_ago = {r[0] for r in _rows(path, "SELECT DISTINCT kind FROM snapshot WHERE day = '2025-12-01'")}
    assert year_ago == kinds
    # No cliffs: the day before the sample's date is within a few percent of it.
    today, before = (_rows(path, f"SELECT SUM(value_usd) FROM snapshot WHERE day = '{d}'")[0][0]
                     for d in ("2026-12-01", "2026-11-30"))
    assert today > 1_000_000 and abs(today / before - 1) < 0.05
    state = json.loads(_rows(path, "SELECT value FROM setting WHERE key = 'history:backfill'")[0][0])
    assert state["done"] and state["skipped"] == [] and state["no_prices"] == []


def test_sample_holds_no_private_keys_or_real_names(demo_db):
    path, _ = demo_db
    raw = path.read_bytes()
    for bad in (b"PRIVATE KEY", b"xprv", b"zprv", b"Ltpv"):
        assert bad not in raw
    words_file = ROOT / "data" / "privacy_words.txt"  # the maintainer's own words (gitignored), if present
    if words_file.exists():
        for w in words_file.read_text().split("\n"):
            w = w.strip()
            if w and not w.startswith("#"):
                assert w.lower().encode() not in raw.lower(), "a private word is in the demo data"


def test_sample_tax_reports_are_complete(demo_db, monkeypatch):
    from sqlmodel import Session, create_engine

    from app import db
    from app.services import tax_report

    eng = create_engine(f"sqlite:///{demo_db[0]}")
    monkeypatch.setattr(db, "_engine", eng)
    with Session(eng) as s:
        for year in (2025, 2026):
            r = tax_report.report(s, year, prices=demo_data.PRICES_NOW)
            assert r["summary"]["complete"], (year, r["needs_input"])


def test_refuses_to_overwrite_real_database(tmp_path):
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "make_demo_db.py"), "--out", str(tmp_path / "crypto.db")],
                         capture_output=True, text=True)
    assert out.returncode != 0 and "refusing" in out.stderr


def test_blocked_requests(monkeypatch):
    monkeypatch.setattr(demo, "ACTIVE", True)
    for method, path in [("POST", "/api/trading/preview"), ("POST", "/api/trading/confirm"), ("POST", "/api/dca"),
                         ("PUT", "/api/dca/1"), ("POST", "/api/transfers/confirm"), ("POST", "/api/moves"),
                         ("POST", "/api/sync"), ("POST", "/ui/sync"), ("POST", "/api/data/reset"),
                         ("GET", "/api/data/backup"), ("PUT", "/api/settings/coinbase"),
                         ("PUT", "/api/settings/coinbase-keys/trade"), ("POST", "/api/settings/ledger"),
                         ("PUT", "/api/plugins/copilot_money"), ("POST", "/api/auth/password"),
                         ("POST", "/api/auth/passkey/register"), ("DELETE", "/api/auth/passkey/abc"),
                         ("PUT", "/api/auth/settings"), ("POST", "/api/properties/3/rentcast"),
                         ("POST", "/api/book/accounts"), ("PUT", "/api/book/transactions/4"),
                         ("PUT", "/api/book/transactions/4/note"), ("DELETE", "/api/book/categories/2"),
                         ("POST", "/api/book/transactions/bulk"), ("POST", "/api/book/import/run"),
                         ("POST", "/api/book/import/suggest"), ("PUT", "/api/book/import/recipes/1"),
                         ("DELETE", "/api/book/import/recipes/1"), ("PUT", "/api/plugins/ai_import"),
                         ("PUT", "/api/settings/ai-import"), ("DELETE", "/api/settings/ai-import")]:
        assert demo.blocked_reason(method, path), (method, path)
    for method, path in [("GET", "/api/portfolio"), ("GET", "/api/trading"), ("POST", "/api/auth/login"),
                         ("GET", "/api/book/accounts"), ("GET", "/api/book/transactions"), ("GET", "/accounts"),
                         ("POST", "/api/demo/switch"), ("PUT", "/api/ownership/accounts/coinbase"),
                         ("POST", "/api/book/import/inspect"), ("POST", "/api/book/import/preview"),
                         ("DELETE", "/api/book/import/" + "t" * 32), ("GET", "/api/book/import/recipes")]:
        assert demo.blocked_reason(method, path) is None, (method, path)
    monkeypatch.setattr(demo, "ACTIVE", False)
    assert demo.blocked_reason("POST", "/api/trading/confirm") is None


def test_demo_keychain_is_read_only(monkeypatch):
    from app.services.accounts import KeychainUnavailable

    kc = demo.DemoKeychain()
    kc._items = {"LEDGER_ACCOUNTS": "[]"}
    with pytest.raises(KeychainUnavailable):
        kc.set("COINBASE_API_KEY_NAME", "x")
    kc.delete("LEDGER_ACCOUNTS")
    assert kc.get("LEDGER_ACCOUNTS") == "[]" and kc.get_legacy("LEDGER_ACCOUNTS") is None


@pytest.fixture()
def engine():
    from sqlmodel import SQLModel, create_engine
    from sqlmodel.pool import StaticPool

    from app import db

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    db.set_engine(eng)
    return eng


def test_switch_api(monkeypatch, tmp_path, engine):
    from fastapi.testclient import TestClient

    from app.api import demo as demo_api
    from app.main import app

    restarts = []
    monkeypatch.setattr(demo_api, "_restart_soon", lambda mode: restarts.append(mode))
    monkeypatch.setattr(demo_api, "_switching", __import__("threading").Lock())  # held until the restart
    monkeypatch.setattr(demo, "DEMO_DB", tmp_path / "demo.db")
    (tmp_path / "demo.db").write_bytes(b"")
    c = TestClient(app, headers={"X-Requested-With": "coldbook"})
    assert c.get("/api/demo").json()["active"] is False
    assert c.post("/api/demo/switch", json={"mode": "demo"}).json() == {"mode": "demo", "restarting": True}
    assert restarts == ["demo"]
    monkeypatch.setattr(demo, "FORCED", True)
    assert c.post("/api/demo/switch", json={"mode": "demo"}).status_code == 409


def test_back_to_live_needs_step_up(monkeypatch, engine):
    from fastapi.testclient import TestClient

    from app.api import demo as demo_api
    from app.main import app
    from app.services import auth

    monkeypatch.setattr(demo_api, "_restart_soon", lambda mode: None)
    monkeypatch.setattr(demo_api, "_switching", __import__("threading").Lock())
    monkeypatch.setattr(demo, "ACTIVE", True)
    monkeypatch.setattr(auth, "BYPASS", False)
    monkeypatch.setattr(auth, "session", lambda token: True)
    monkeypatch.setattr(auth, "touch", lambda token: None)
    monkeypatch.setattr(auth, "recently_confirmed", lambda token: False)
    c = TestClient(app, headers={"X-Requested-With": "coldbook"}, base_url="http://localhost")
    r = c.post("/api/demo/switch", json={"mode": "live"})
    assert r.status_code == 401 and r.headers.get("X-Auth") == "step-up"
    monkeypatch.setattr(auth, "recently_confirmed", lambda token: True)
    r = c.post("/api/demo/switch", json={"mode": "live"})
    assert r.json().get("restarting") is True, r.text


def test_network_guard_blocks_outside_connections():
    """Run in a separate process: the guard patches the socket module for good."""
    code = (
        "import socket, threading\n"
        "from app import demo\n"
        "demo.install_network_guard()\n"
        "for host in ('example.com', '93.184.215.14'):\n"
        "    try:\n"
        "        socket.create_connection((host, 443), timeout=2); print('LEAK', host)\n"
        "    except demo.DemoNetworkBlocked: pass\n"
        "import httpx\n"
        "try:\n"
        "    httpx.get('https://api.coinbase.com/v2/exchange-rates', timeout=2); print('LEAK httpx')\n"
        "except Exception as e: print('httpx blocked', type(e).__name__)\n"
        "srv = socket.socket(); srv.bind(('127.0.0.1', 0)); srv.listen(1)\n"
        "socket.create_connection(srv.getsockname(), timeout=2).close(); print('loopback ok')\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT,
                         env={**os.environ, "COLDBOOK_DEMO": "0"})
    assert out.returncode == 0, out.stderr
    assert "LEAK" not in out.stdout and "loopback ok" in out.stdout and "httpx blocked" in out.stdout


def test_shipped_sample_is_current_and_clean():
    """app/sample/demo.db ships with the app. Rebuild it with `scripts/make_demo_db.py --ship` when this fails."""
    from app.db import SCHEMA_VERSION

    path = demo.SHIPPED_DB
    assert path.exists(), "run: uv run python scripts/make_demo_db.py --ship"
    assert demo.schema_of(path) == SCHEMA_VERSION, "the shipped sample is out of date: scripts/make_demo_db.py --ship"
    raw = path.read_bytes()
    for bad in (b"PRIVATE KEY", b"xprv", b"zprv", b"Ltpv", b"zpub", b"xpub6", b"Ltub", b"/Users/"):
        assert bad not in raw, bad
    for name in (Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        assert not name.exists()
    tables = {r[0] for r in _rows(path, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    from sqlmodel import SQLModel

    import app.models  # noqa: F401
    assert set(SQLModel.metadata.tables) <= tables, "the shipped sample is missing tables: --ship again"


def test_turning_demo_on_copies_the_shipped_sample(monkeypatch, tmp_path):
    monkeypatch.setattr(demo, "DEMO_DB", tmp_path / "demo.db")
    monkeypatch.setattr(demo, "ACTIVE", False)
    demo.ensure_db()
    assert (tmp_path / "demo.db").read_bytes() == demo.SHIPPED_DB.read_bytes()
    # An out-of-date copy (older app version) is replaced; a current one is left alone (keeps your edits).
    con = sqlite3.connect(tmp_path / "demo.db")
    con.execute("UPDATE setting SET value = '1' WHERE key = 'schema_version'")
    con.commit()
    con.close()
    demo.ensure_db()
    assert demo.schema_of(tmp_path / "demo.db") == demo.schema_of(demo.SHIPPED_DB)
    # So is a copy from before the net worth history existed: nothing records snapshots in demo mode.
    con = sqlite3.connect(tmp_path / "demo.db")
    con.execute("DROP TABLE snapshot")
    con.commit()
    con.close()
    demo.ensure_db()
    assert _rows(tmp_path / "demo.db", "SELECT COUNT(*) FROM snapshot")[0][0] > 10_000


def test_demo_accounts_come_from_the_seed():
    accts = demo_data.demo_keychain(7)["LEDGER_ACCOUNTS"]
    assert [a["asset"] for a in accts] == ["BTC", "BTC", "ETH", "SOL", "XRP", "LTC"]
    assert accts == demo_data.demo_keychain(7)["LEDGER_ACCOUNTS"]

"""End-to-end sync against a fake Esplora, plus API security checks."""
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlmodel import Session, SQLModel, create_engine, select
from sqlmodel.pool import StaticPool

from app import db
from app.config import Settings
from app.models import CostBasisMethod, Transaction, TxType
from app.services.cost_basis import LotView, select_lots
from app.services.esplora import EsploraClient
from app.services.sync import balances, run_sync
from app.services.utxo import AccountKey, signed_delta

ZPUB = "zpub6rFR7y4Q2AijBEqTUquhVz398htDFrtymD9xYYfG1m4wAcvPhXNfE3EfH1r1ADqtfSdVCToUG868RvUUkgDKf31mGDtKsAYz2oz2AGutZYs"
ACCT = AccountKey.from_string(ZPUB)
R0, R1, C0 = ACCT.address(0, 0), ACCT.address(0, 1), ACCT.address(1, 0)
T = 1_700_000_000

TXS = {
    "a" * 64: {  # receive 1.0 BTC to R0
        "txid": "a" * 64, "fee": 2_000, "status": {"confirmed": True, "block_time": T, "block_height": 800_000},
        "vin": [{"prevout": {"scriptpubkey_address": "bc1qexternal", "value": 100_100_000}}],
        "vout": [{"scriptpubkey_address": R0, "value": 100_000_000}, {"scriptpubkey_address": "bc1qexternal2", "value": 98_000}],
    },
    "b" * 64: {  # send 0.3 BTC out, change 0.6999 to C0, fee 10k sat
        "txid": "b" * 64, "fee": 10_000, "status": {"confirmed": True, "block_time": T + 86_400, "block_height": 800_100},
        "vin": [{"prevout": {"scriptpubkey_address": R0, "value": 100_000_000}}],
        "vout": [{"scriptpubkey_address": "bc1qmerchant", "value": 30_000_000}, {"scriptpubkey_address": C0, "value": 69_990_000}],
    },
    "c" * 64: {  # consolidate change to R1 (self-transfer), fee 1k
        "txid": "c" * 64, "fee": 1_000, "status": {"confirmed": False},
        "vin": [{"prevout": {"scriptpubkey_address": C0, "value": 69_990_000}}],
        "vout": [{"scriptpubkey_address": R1, "value": 69_989_000}],
    },
}


def _stats(addr):
    chain_txs = [t for t in TXS.values() if t["status"]["confirmed"]]
    mem_txs = [t for t in TXS.values() if not t["status"]["confirmed"]]

    def s(txs):
        touched = [t for t in txs if any(o["scriptpubkey_address"] == addr for o in t["vout"])
                   or any(i["prevout"]["scriptpubkey_address"] == addr for i in t["vin"])]
        funded = sum(o["value"] for t in txs for o in t["vout"] if o["scriptpubkey_address"] == addr)
        spent = sum(i["prevout"]["value"] for t in txs for i in t["vin"] if i["prevout"]["scriptpubkey_address"] == addr)
        return {"tx_count": len(touched), "funded_txo_sum": funded, "spent_txo_sum": spent}

    return {"chain_stats": s(chain_txs), "mempool_stats": s(mem_txs)}


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path.removeprefix("/api")
    parts = path.strip("/").split("/")
    if parts[0] == "address" and len(parts) == 2:
        return httpx.Response(200, json=_stats(parts[1]))
    if parts[0] == "address" and parts[2] == "txs":
        addr = parts[1]
        if len(parts) > 3:
            return httpx.Response(200, json=[])
        touched = [t for t in TXS.values() if any(o["scriptpubkey_address"] == addr for o in t["vout"])
                   or any(i["prevout"]["scriptpubkey_address"] == addr for i in t["vin"])]
        return httpx.Response(200, json=touched)
    if parts[0] == "tx":
        return httpx.Response(200, json=TXS[parts[1]])
    if path.startswith("/v1/historical-price"):
        return httpx.Response(200, json={"prices": [{"time": T, "USD": 40_000}]})
    if path.startswith("/v1/prices"):
        return httpx.Response(200, json={"USD": 100_000})
    return httpx.Response(404)


@pytest.fixture()
def engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    db.set_engine(eng)
    return eng


def _settings(**kw):
    kw.setdefault("LEDGER_BTC_XPUB", SecretStr(ZPUB))
    return Settings(_env_file=None, GAP_LIMIT=5, **kw)


def _client():
    return EsploraClient("https://fake/api", min_interval=0, transport=httpx.MockTransport(handler))


def _sync(s, settings=None, client=None, full_scan=False):
    from app.services.prices import PriceService

    return run_sync(s, settings or _settings(), clients={"BTC": client or _client()},
                    prices=PriceService(_client()), full_scan=full_scan)


def ledger_balance_sat(s):
    return balances(s).get("BTC", 0)


def test_full_sync(engine):
    from app.services.prices import PriceService

    with Session(engine) as s:
        state = _sync(s)
        assert state.status == "ok", state.message
        rows = {t.tx_hash[0]: t for t in s.exec(select(Transaction))}
        assert rows["a"].tx_type == TxType.TRANSFER_IN and rows["a"].amount_base == 100_000_000
        assert rows["a"].fiat_value_usd == 40_000.0
        assert rows["b"].tx_type == TxType.TRANSFER_OUT and rows["b"].amount_base == 30_000_000 and rows["b"].fee_base == 10_000
        assert rows["c"].tx_type == TxType.SELF_TRANSFER and rows["c"].confirmed is False
        # Transaction-derived balance equals the indexer's UTXO balance.
        assert sum(signed_delta(t) for t in rows.values()) == ledger_balance_sat(s) == 69_989_000

        # Second sync is incremental and idempotent, and skips the emptied address R0.
        seen = []
        c2 = _client()
        orig = c2.address_stats
        c2.address_stats = lambda a: (seen.append(a), orig(a))[1]
        _sync(s, client=c2)
        assert len(s.exec(select(Transaction)).all()) == 3
        assert R0 not in seen and R1 in seen
        # A full scan checks everything again.
        seen.clear()
        _sync(s, client=c2, full_scan=True)
        assert R0 in seen


def test_fifo_hifo():
    lots = [
        LotView(1, datetime(2021, 1, 1), 50_000_000, 30_000),
        LotView(2, datetime(2022, 1, 1), 50_000_000, 60_000),
    ]
    fifo = select_lots(lots, 60_000_000, CostBasisMethod.FIFO)
    assert [(a.lot_id, a.amount_sat) for a in fifo] == [(1, 50_000_000), (2, 10_000_000)]
    hifo = select_lots(lots, 60_000_000, CostBasisMethod.HIFO)
    assert [(a.lot_id, a.amount_sat) for a in hifo] == [(2, 50_000_000), (1, 10_000_000)]
    with pytest.raises(ValueError):
        select_lots(lots, 200_000_000, CostBasisMethod.FIFO)


def test_api_security(engine, monkeypatch):
    from app import main, scheduler

    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr("app.api.routes._prices.current", lambda: {"BTC": 100_000.0})
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        assert c.get("/api/portfolio").status_code == 200
        # The xpub is never part of any response.
        assert ZPUB not in c.get("/api/portfolio").text
        # Non-loopback Host header (DNS rebinding) is refused.
        assert c.get("/api/portfolio", headers={"host": "evil.example"}).status_code == 400
        # Cross-site POST without our header or with a foreign Origin is refused.
        assert c.post("/api/sync").status_code == 403
        assert c.post("/api/sync", headers={"X-Requested-With": "coldbook", "Origin": "https://evil.example"}).status_code == 403
        r = c.get("/")
        assert r.status_code == 200 and "Content-Security-Policy" in r.headers
        assert c.get("/manifest.json").json()["display"] == "standalone"


def test_host_must_be_loopback():
    with pytest.raises(ValueError):
        Settings(_env_file=None, HOST="0.0.0.0")


LEGACY_XPUB = "xpub6BosfCnifzxcFwrSzQiqu2DBVTshkCXacvNsWGYJVVhhawA7d4R5WSWGFNbi8Aw6ZRc1brxMyWMzG3DSSSSoekkudhUd9yLb6qx39T9nMdj"
LEGACY_R0 = AccountKey.from_string(LEGACY_XPUB, "p2pkh").address(0, 0)


def test_two_accounts_auto_detect_and_self_transfer(engine, monkeypatch):
    """A legacy account and a native segwit account; moving coins between them is a self-transfer."""
    from app.services.prices import PriceService
    from app.services.sync import ledger_accounts

    extra = {
        "d" * 64: {  # legacy account receives 0.5 BTC
            "txid": "d" * 64, "fee": 1_000, "status": {"confirmed": True, "block_time": T - 86_400, "block_height": 799_000},
            "vin": [{"prevout": {"scriptpubkey_address": "bc1qexternal", "value": 50_001_000}}],
            "vout": [{"scriptpubkey_address": LEGACY_R0, "value": 50_000_000}],
        },
        "e" * 64: {  # legacy -> segwit R2 (between own accounts)
            "txid": "e" * 64, "fee": 3_000, "status": {"confirmed": True, "block_time": T + 3 * 86_400, "block_height": 800_200},
            "vin": [{"prevout": {"scriptpubkey_address": LEGACY_R0, "value": 50_000_000}}],
            "vout": [{"scriptpubkey_address": ACCT.address(0, 2), "value": 49_997_000}],
        },
    }
    monkeypatch.setattr("tests.test_sync_and_api.TXS", {**TXS, **extra})
    with Session(engine) as s:
        st = _sync(s, _settings(LEDGER_BTC_XPUB=SecretStr(f"{ZPUB}, {LEGACY_XPUB}")))
        assert st.status == "ok", st.message
        rows = {t.tx_hash[0]: t for t in s.exec(select(Transaction))}
        assert rows["e"].tx_type == TxType.SELF_TRANSFER and rows["e"].fee_base == 3_000
        assert sum(signed_delta(t) for t in rows.values()) == ledger_balance_sat(s)
        types = {a["account_type"] for a in ledger_accounts(s)}
        assert types == {"Native SegWit", "Legacy"}


def test_self_transfer_lists_what_moved_and_between_which_accounts(engine, monkeypatch):
    from datetime import datetime, timezone

    from app.api import routes

    monkeypatch.setattr(routes, "_account_labels", lambda: {"a1": "Jane Doe old", "a2": "Jane Doe new"})
    with Session(engine) as s:
        when = datetime(2026, 1, 5, tzinfo=timezone.utc)
        s.add(Transaction(tx_hash="a" * 64, asset="BTC", source="ledger", tx_type=TxType.SELF_TRANSFER, timestamp_utc=when,
                          amount_base=50_000_000, fee_base=500, usd_price=100_000.0, fiat_value_usd=50_000.0,
                          accounts='{"a1": -50000500, "a2": 50000000}'))
        s.add(Transaction(tx_hash="b" * 64, asset="BTC", source="ledger", tx_type=TxType.TRANSFER_IN, timestamp_utc=when,
                          amount_base=1_000, accounts='{"a1": 1000}'))
        s.commit()
        rows = {t["tx_hash"][0]: t for t in routes.transactions(s)}
    moved = rows["a"]
    assert (moved["amount"], moved["fee"], moved["delta"]) == (0.5, 0.000005, -0.000005)  # the total loses only the fee
    assert moved["fiat_value_usd"] == 50_000.0
    assert (moved["from_accounts"], moved["to_accounts"]) == (["Jane Doe old"], ["Jane Doe new"])
    assert "from_accounts" not in rows["b"]


def test_indexer_failover(monkeypatch):
    monkeypatch.setattr("app.services.esplora.time.sleep", lambda s: None)
    hits = []

    def h(req):
        hits.append(req.url.host)
        if req.url.host == "primary":
            return httpx.Response(429)
        return httpx.Response(200, json={"ok": True})

    c = EsploraClient("https://primary/api", "https://backup/api", min_interval=0, transport=httpx.MockTransport(h))
    assert c.get("/x") == {"ok": True}
    assert c.get("/y") == {"ok": True}
    assert hits == ["primary", "backup", "backup"]  # sticks with the host that answers


def test_interrupted_sync_refetches_history(engine):
    """If history fetching dies mid-sync, the next sync must still fetch it."""
    from app.services.prices import PriceService

    with Session(engine) as s:
        broken = _client()
        broken.address_txs = lambda a: (_ for _ in ()).throw(RuntimeError("network died"))
        st = _sync(s, client=broken)
        assert st.status == "error" and not s.exec(select(Transaction)).all()

        st = _sync(s)
        assert st.status == "ok"
        assert len(s.exec(select(Transaction)).all()) == 3


def test_migration_rebuilds_old_bitcoin_only_db(tmp_path):
    """v0.x databases (Bitcoin only) are rebuilt; detected account types and prefs survive."""
    import sqlite3

    from sqlalchemy import inspect

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute('CREATE TABLE walletaddress (id INTEGER PRIMARY KEY, address VARCHAR UNIQUE, account VARCHAR, '
                'script_type VARCHAR, chain INTEGER, "index" INTEGER, tx_count INTEGER, funded_sat INTEGER, '
                'spent_sat INTEGER, last_checked DATETIME)')
    con.execute('CREATE TABLE "transaction" (id INTEGER PRIMARY KEY, tx_hash VARCHAR, btc_amount_sat INTEGER)')
    con.execute("CREATE TABLE setting (key VARCHAR PRIMARY KEY, value VARCHAR)")
    con.executemany("INSERT INTO setting VALUES (?, ?)", [("script:abc", "p2pkh"), ("ledger_accounts", "abc/p2pkh"),
                                                         ("pref:sync_interval", "30")])
    con.execute("INSERT INTO walletaddress VALUES (1,'1abc','fp','p2pkh',0,0,2,10,0,NULL)")
    con.commit()
    con.close()
    db.set_engine(create_engine(f"sqlite:///{path}"))
    db.init_db()
    insp = inspect(db.get_engine())
    assert "asset" in {c["name"] for c in insp.get_columns("walletaddress")}
    assert "amount_base" in {c["name"] for c in insp.get_columns("transaction")}
    with Session(db.get_engine()) as s:
        from app.models import Setting, WalletAddress

        assert not s.exec(select(WalletAddress)).all()
        keys = {r.key: r.value for r in s.exec(select(Setting))}
        assert keys["script:abc"] == "p2pkh" and keys["pref:sync_interval"] == "30"
        assert "ledger_accounts" not in keys and keys["schema_version"] == "4"
    db.init_db()  # idempotent: a second start keeps data

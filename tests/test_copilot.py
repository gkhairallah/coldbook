"""Copilot Money from the Mac app's local Firestore cache: LevelDB/protobuf reading, account
mapping, Coinbase and wallet dedupe, and the net worth API."""
import struct
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, select
from sqlmodel.pool import StaticPool

from app import db
from app.models import CopilotAccount
from app.plugins.copilot_money import reader as cl, service as copilot

H = {"X-Requested-With": "coldbook"}
PREFIX = "projects/copilot-production-22904/databases/(default)/documents/"


# -- tiny protobuf / LevelDB writers (test fixtures only) -------------------------------------------

def _v(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _f(no, payload):  # length-delimited field
    return _v(no << 3 | 2) + _v(len(payload)) + payload


def _vi(no, n):
    return _v(no << 3) + _v(n)


def _value(x):
    if x is None:
        return _vi(11, 0)
    if isinstance(x, bool):
        return _vi(1, int(x))
    if isinstance(x, int):
        return _vi(2, x & (2 ** 64 - 1))
    if isinstance(x, float):
        return _v(3 << 3 | 1) + struct.pack("<d", x)
    if isinstance(x, datetime):
        return _f(10, _vi(1, int(x.timestamp())))
    if isinstance(x, str):
        return _f(17, x.encode())
    raise TypeError(x)


def _doc(path, fields, updated=1_700_000_000):
    body = _f(1, (PREFIX + path).encode())
    for k, x in fields.items():
        body += _f(2, _f(1, k.encode()) + _f(2, _value(x)))
    body += _f(4, _vi(1, updated))
    return _f(2, body)  # MaybeDocument.document


def _key(path):
    return b"\x85remote_document\x00\x01" + b"\x00\x01".join(p.encode() for p in path.split("/")) + b"\x00\x01"


def _block(entries):
    out = bytearray()
    for k, v in entries:
        out += _v(0) + _v(len(k)) + _v(len(v)) + k + v
    out += struct.pack("<I", 0) + struct.pack("<I", 1)
    return bytes(out)


def write_table(path, kvs, seq=1):
    ikeys = sorted((k + struct.pack("<Q", (seq + i) << 8 | 1), v) for i, (k, v) in enumerate(kvs))
    data = _block(ikeys)
    blob = bytearray(data + b"\x00" + b"\x00" * 4)
    index = _block([(ikeys[-1][0], _v(0) + _v(len(data)))])
    ioff = len(blob)
    blob += index + b"\x00" + b"\x00" * 4
    meta_off = len(blob)
    blob += _block([]) + b"\x00" + b"\x00" * 4
    footer = _v(meta_off) + _v(len(_block([]))) + _v(ioff) + _v(len(index))
    footer += b"\x00" * (40 - len(footer)) + struct.pack("<Q", cl.TABLE_MAGIC)
    path.write_bytes(bytes(blob) + footer)


def write_log(path, seq, ops):
    batch = struct.pack("<Q", seq) + struct.pack("<I", len(ops))
    for k, v in ops:
        batch += (b"\x01" + _v(len(k)) + k + _v(len(v)) + v) if v is not None else (b"\x00" + _v(len(k)) + k)
    path.write_bytes(b"\x00\x00\x00\x00" + struct.pack("<H", len(batch)) + b"\x01" + batch)


ACCTS = {
    "items/i1/accounts/a1": {"name": "Everyday Checking", "institution_name": "Chase", "type": "depository",
                             "subtype": "checking", "current_balance": 5200.55, "iso_currency_code": "USD",
                             "latest_balance_update": datetime(2026, 12, 5, 18, tzinfo=timezone.utc)},
    "items/i2/accounts/a2": {"name": "Brokerage", "institution_name": "Fidelity", "type": "investment",
                             "subtype": "brokerage", "current_balance": 100000},
    "items/i1/accounts/a3": {"name": "Sapphire", "nickname": "Travel card", "institution_name": "Chase",
                             "type": "credit", "subtype": "credit card", "current_balance": 1250.0},
    "items/i3/accounts/a4": {"name": "Jane Doe", "institution_name": "Coinbase", "type": "investment",
                             "subtype": "crypto", "current_balance": 40000},
    "items/i4/accounts/a5": {"name": "Mortgage", "type": "loan", "subtype": "loan", "current_balance": -300000},
    "items/i5/accounts/a6": {"name": "Bitcoin-xpub xpub6D1g", "institution_name": "Bitcoin Extended Public Key (xPub)",
                             "type": "investment", "subtype": "crypto_by_address", "current_balance": 90000},
    "items/i6/accounts/a7": {"name": "Single Family", "institution_name": "Zillow", "type": "real-estate",
                             "subtype": "real estate", "current_balance": 800000},
    "items/i1/accounts/a8": {"name": "Old business", "institution_name": "Chase", "type": "depository",
                             "subtype": "checking", "current_balance": 10, "user_closed": True, "user_hidden": True},
    "items/i2/accounts/a9": {"name": "Gone", "type": "investment", "current_balance": 5, "provider_deleted": True},
}


@pytest.fixture()
def cache(tmp_path):
    main = tmp_path / "__FIRAPP_DEFAULT" / "copilot-production-22904.copilot-production-firestore" / "main"
    main.mkdir(parents=True)
    kvs = [(_key(p), _doc(p, f)) for p, f in ACCTS.items()]
    kvs.append((_key("users/u1/categories/c1"), _doc("users/u1/categories/c1", {"name": "Food"})))
    write_table(main / "000010.ldb", kvs, seq=1)
    # Newer write in the log: checking balance changed; an extra account was deleted
    newer = dict(ACCTS["items/i1/accounts/a1"], current_balance=6000.0)
    write_log(main / "000020.log", 1000, [(_key("items/i1/accounts/a1"), _doc("items/i1/accounts/a1", newer, 1_800_000_000)),
                                          (_key("items/i2/accounts/a2"), None)])
    write_log(main / "000021.log", 2000, [(_key("items/i2/accounts/a2"), _doc("items/i2/accounts/a2", ACCTS["items/i2/accounts/a2"]))])
    return tmp_path


@pytest.fixture()
def session():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    db.set_engine(eng)
    with Session(eng) as s:
        yield s


def test_snappy_matches_reference():
    cramjam = pytest.importorskip("cramjam")
    import os

    data = os.urandom(3000) + b"copilot" * 5000 + os.urandom(100)
    assert cl._snappy_py(bytes(cramjam.snappy.compress_raw(data))) == data


def test_reads_latest_versions_from_tables_and_log(cache):
    rows, shape = cl.read_accounts(cache)
    by_id = {r["id"]: r for r in rows}
    assert len(rows) == len(ACCTS)
    assert by_id["a1"]["current_balance"] == 6000.0  # the log's newer write wins
    assert by_id["a2"]["current_balance"] == 100000  # deleted, then written again
    assert by_id["a1"]["_item_id"] == "i1"
    assert "current_balance" in shape["keys"] and "6000" not in str(shape)


def test_sync_maps_and_dedupes(cache, session):
    assert copilot.CopilotSync(session, cache).run() == 8  # provider-deleted account skipped
    rows = {a.id: a for a in session.exec(select(CopilotAccount)).all()}
    assert rows["a1"].category == "cash" and rows["a1"].balance == 6000.0
    assert rows["a3"].name == "Travel card" and rows["a3"].category == "credit"
    assert rows["a5"].category == "loan" and rows["a7"].category == "property"
    assert rows["a4"].excluded_reason == copilot.COINBASE_REASON
    assert rows["a6"].excluded_reason == copilot.WALLET_REASON
    view = {a["id"]: a for a in copilot.accounts_view(session)}
    assert not view["a4"]["included"] and not view["a6"]["included"]
    assert not view["a8"]["included"] and view["a8"]["excluded_reason"] == "Closed or hidden in Copilot"
    assert view["a3"]["value"] == -1250.0 and view["a5"]["value"] == -300000.0


def test_missing_app_is_a_clear_error(tmp_path, session):
    with pytest.raises(copilot.CopilotError, match="wasn't found"):
        copilot.CopilotSync(session, tmp_path / "nope").run()


def test_macos_privacy_block_is_not_reported_as_missing(cache, session, monkeypatch):
    # macOS without Full Disk Access: the folder exists but listing it is refused. Path.glob would hide
    # that and say "wasn't found"; the sync must name the permission and the real Python binary.
    import os
    import sys

    def refuse(path):
        raise PermissionError(1, "Operation not permitted", str(path))

    monkeypatch.setattr(cl.os, "scandir", refuse)
    with pytest.raises(copilot.CopilotError, match="Full Disk Access") as err:
        copilot.CopilotSync(session, cache).run()
    assert os.path.realpath(sys.executable) in str(err.value)


def test_networth_api_toggle_and_disable(cache, session, monkeypatch):
    from app import main, scheduler

    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(scheduler, "reschedule", lambda *a: None)
    monkeypatch.setattr(scheduler, "trigger_ledger_sync_async", lambda: None)
    monkeypatch.setattr("app.api.routes._prices.current", lambda: {})
    monkeypatch.setenv("COPILOT_DATA_DIR", str(cache))
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        nw0 = c.get("/api/networth").json()["copilot"]
        assert nw0["connected"] is False and nw0["plugin"] is False  # plugin off by default
        assert c.put("/api/settings/copilot", headers=H).status_code == 409
        assert c.put("/api/plugins/copilot_money", json={"enabled": True}, headers=H).status_code == 400  # no ack
        plug = c.put("/api/plugins/copilot_money", json={"enabled": True, "acknowledged": True}, headers=H).json()
        assert plug["plugins"][0]["enabled"] is True
        r = c.put("/api/settings/copilot", headers=H)
        assert r.status_code == 200 and r.json()["connected"] is True
        copilot.CopilotSync(session).run()
        nw = c.get("/api/networth").json()
        # 6000 + 100000 + 800000 - 1250 - 300000; Coinbase, the xpub wallet and the closed account aren't added
        assert nw["net_worth_usd"] == 604750.0 and nw["liabilities_usd"] == 301250.0
        assert {b["id"] for b in nw["breakdown"]} >= {"crypto", "cash", "investment", "property", "credit", "loan"}
        assert c.put("/api/copilot/accounts/a7", json={"included": False}, headers=H).status_code == 200
        assert c.get("/api/networth").json()["net_worth_usd"] == 604750.0 - 800000
        assert c.put("/api/copilot/accounts/a7", json={"included": True}).status_code == 403  # no app header
        # Copilot's copy of a wallet this app syncs can't be switched on (that counted the BTC twice), even
        # if an older version saved an override for it
        assert c.put("/api/copilot/accounts/a6", json={"included": True}, headers=H).status_code == 409
        assert c.put("/api/copilot/accounts/a4", json={"included": True}, headers=H).status_code == 409
        copilot._kv_set(session, "copilot_include:a6", "1")
        session.commit()
        assert c.get("/api/networth").json()["net_worth_usd"] == 604750.0 - 800000
        assert c.put("/api/copilot/accounts/a6", json={"included": False}, headers=H).status_code == 200
        assert c.get("/api/copilot/details").json()["accounts_found"] == 9
        assert c.delete("/api/settings/copilot", headers=H).json()["connected"] is False
        assert c.get("/api/networth").json()["accounts"] == []
        c.put("/api/settings/copilot", headers=H)
        copilot.CopilotSync(session).run()
        # Turning the plugin off removes everything read from Copilot
        assert c.put("/api/plugins/copilot_money", json={"enabled": False}, headers=H).status_code == 200
        nw = c.get("/api/networth").json()
        assert nw["copilot"]["plugin"] is False and nw["accounts"] == []
        assert c.get("/api/copilot").json()["connected"] is False

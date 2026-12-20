"""Settings API: keys can be stored and removed, but are never returned."""
import json

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, create_engine
from sqlmodel.pool import StaticPool

from app import db

ZPUB = "zpub6rFR7y4Q2AijBEqTUquhVz398htDFrtymD9xYYfG1m4wAcvPhXNfE3EfH1r1ADqtfSdVCToUG868RvUUkgDKf31mGDtKsAYz2oz2AGutZYs"
LEGACY = "xpub6BosfCnifzxcFwrSzQiqu2DBVTshkCXacvNsWGYJVVhhawA7d4R5WSWGFNbi8Aw6ZRc1brxMyWMzG3DSSSSoekkudhUd9yLb6qx39T9nMdj"
H = {"X-Requested-With": "coldbook"}


@pytest.fixture()
def client(monkeypatch):
    from app import main, scheduler
    from app.config import get_settings

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    db.set_engine(eng)
    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(scheduler, "reschedule", lambda *a: None)
    monkeypatch.setattr(scheduler, "trigger_ledger_sync_async", lambda: None)
    monkeypatch.setattr("app.api.routes._prices.current", lambda: {})
    monkeypatch.setattr(get_settings(), "LEDGER_BTC_XPUB", __import__("pydantic").SecretStr(""))
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        yield c


def test_add_list_rename_remove(client, fake_keychain):
    r = client.post("/api/settings/ledger", json={"key": f"js:2:bitcoin:{LEGACY}:", "label": "Cold"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["script_type"] == "p2pkh" and r.json()["asset"] == "BTC"
    acct_id = r.json()["id"]

    # Stored in the Keychain...
    stored = json.loads(fake_keychain.items["LEDGER_ACCOUNTS"])
    assert stored[0]["key"] == LEGACY
    # ...but never returned by any endpoint.
    view = client.get("/api/settings")
    assert LEGACY not in view.text and view.json()["ledger"]["accounts"][0]["label"] == "Cold"
    assert LEGACY not in client.get("/api/portfolio").text

    assert client.post("/api/settings/ledger", json={"key": LEGACY}, headers=H).status_code == 422  # duplicate
    assert client.patch(f"/api/settings/ledger/{acct_id}", json={"label": "Vault"}, headers=H).status_code == 200
    assert client.get("/api/settings").json()["ledger"]["accounts"][0]["label"] == "Vault"
    assert client.delete(f"/api/settings/ledger/{acct_id}", headers=H).status_code == 200
    assert client.get("/api/settings").json()["ledger"]["accounts"] == []


def test_rejects_private_key_without_echo(client):
    xprv = "xprv9s21ZrQH143K3QTDL4LXw2F7HEK3wJUD2nW2nRk4stbPy6cq3jPPqjiChkVvvNKmPGJxWUtg6LnF5kejMRNNU3TGtRBeJgk33yuGBxrMPHi"
    r = client.post("/api/settings/ledger", json={"key": xprv}, headers=H)
    assert r.status_code == 422 and "PRIVATE" in r.text and xprv not in r.text
    # Validation errors don't echo submitted values either.
    r = client.post("/api/settings/ledger", json={"key": xprv, "label": "x" * 500}, headers=H)
    assert r.status_code == 422 and xprv not in r.text


def test_requires_app_header(client):
    assert client.post("/api/settings/ledger", json={"key": ZPUB}).status_code == 403
    assert client.delete("/api/settings/coinbase").status_code == 403


def test_coinbase_write_only(client, fake_keychain):
    pem = TEST_EC_PEM
    r = client.put("/api/settings/coinbase", json={"key_name": "organizations/x/apiKeys/abcd1234", "private_key": pem}, headers=H)
    assert r.status_code == 200 and r.json() == {"configured": True, "source": "keychain", "hint": "…1234", "issue": None}
    assert "MHcCAQEEIK" not in client.get("/api/settings").text
    assert client.get("/api/settings").json()["coinbase"]["issue"] is None
    assert client.put("/api/settings/coinbase", json={"key_name": "n", "private_key": "nope"}, headers=H).status_code == 422
    assert client.delete("/api/settings/coinbase", headers=H).json()["configured"] is False


# Throwaway P-256 key generated for tests only; it controls nothing.
TEST_EC_PEM = (
    "-----BEGIN EC PRIVATE KEY-----\n"
    "MHcCAQEEIK+8nG4nhE3dYe+Wm1TNBG6XUXY/0zhj4UxoarlOsBkjoAoGCCqGSM49\n"
    "AwEHoUQDQgAEXkN8BSbfqqozgIrbVmjVULp5WE2RqGLJhDt03uEL5twYl+5lGMfA\n"
    "cnxRDHUp8kuIPHmRa6cSzTI+/X3cxtOGew==\n"
    "-----END EC PRIVATE KEY-----"
)
TEST_ED25519 = "Nuwqsn/sEHdVNVqEXqlo082p276+uvNB4aRQz7ZZLonEiiAFzJ3dlgGqDtVCdZxMDcfbB0raqHJvzLyFeRbrfA=="


def test_coinbase_key_formats(client, fake_keychain):
    name = "organizations/x/apiKeys/abcd1234"
    r = client.put("/api/settings/coinbase", json={"key_name": name, "private_key": TEST_ED25519}, headers=H)
    assert r.status_code == 422 and "ECDSA" in r.text and TEST_ED25519 not in r.text
    r = client.put("/api/settings/coinbase", json={"key_name": "4f1c2b9e-uuid-only", "private_key": TEST_EC_PEM}, headers=H)
    assert r.status_code == 422 and "organizations/" in r.text
    cut = TEST_EC_PEM.rsplit("\n", 1)[0]
    assert client.put("/api/settings/coinbase", json={"key_name": name, "private_key": cut}, headers=H).status_code == 422
    one_line = TEST_EC_PEM.replace("\n", "\\n")  # pasted from a JSON file with literal \n
    assert client.put("/api/settings/coinbase", json={"key_name": name, "private_key": one_line}, headers=H).status_code == 200


def test_coinbase_status_flags_saved_ed25519(client, fake_keychain):
    fake_keychain.items["COINBASE_API_KEY_NAME"] = "organizations/x/apiKeys/abcd1234"
    fake_keychain.items["COINBASE_API_PRIVATE_KEY"] = TEST_ED25519
    cb = client.get("/api/settings").json()["coinbase"]
    assert cb["configured"] is True and "Ed25519" in cb["issue"]


def test_sync_prefs(client):
    assert client.put("/api/settings/sync", json={"interval_minutes": 15, "indexer": "blockstream"}, headers=H).status_code == 200
    v = client.get("/api/settings").json()["sync"]
    assert v["interval_minutes"] == 15 and v["indexer"] == "blockstream"
    bad = client.put("/api/settings/sync", json={"interval_minutes": 15, "indexer": "custom", "indexer_url": "http://evil.example"}, headers=H)
    assert bad.status_code == 422


def test_legacy_keychain_item_migrates(fake_keychain):
    from app.services.accounts import migrate_legacy_keychain_item, stored_accounts
    from app.config import Settings

    fake_keychain.items["LEDGER_BTC_XPUB"] = f"{LEGACY}, {ZPUB}"
    migrate_legacy_keychain_item()
    assert "LEDGER_BTC_XPUB" not in fake_keychain.items
    accts = stored_accounts(Settings(_env_file=None))
    assert [a.key for a in accts] == [LEGACY, ZPUB] and all(a.source == "keychain" for a in accts)


ETH = "0x" + "Ab" * 20
XRP = "rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh"


def test_add_other_coins(client, fake_keychain):
    r = client.post("/api/settings/ledger", json={"key": ETH, "asset": "ETH"}, headers=H)
    assert r.status_code == 200, r.text and r.json()["asset"] == "ETH"
    # Coin inferred from the address shape when not picked.
    assert client.post("/api/settings/ledger", json={"key": XRP}, headers=H).json()["asset"] == "XRP"
    # Same address twice (any case) is a duplicate.
    assert client.post("/api/settings/ledger", json={"key": ETH.lower(), "asset": "ETH"}, headers=H).status_code == 422
    # Wrong coin for the address.
    bad = client.post("/api/settings/ledger", json={"key": XRP, "asset": "SOL"}, headers=H)
    assert bad.status_code == 422
    # Bad XRP checksum.
    assert client.post("/api/settings/ledger", json={"key": XRP[:-1] + "a", "asset": "XRP"}, headers=H).status_code == 422
    stored = json.loads(fake_keychain.items["LEDGER_ACCOUNTS"])
    assert [(i["asset"], i["key"]) for i in stored] == [("ETH", ETH.lower()), ("XRP", XRP)]
    view = client.get("/api/settings").json()
    assert [(a["asset"], a["account_type"]) for a in view["ledger"]["accounts"]] == [("ETH", "Address"), ("XRP", "Address")]
    assert {a["code"] for a in view["assets"]} == {"BTC", "ETH", "SOL", "XRP", "LTC"}
    p = client.get("/api/portfolio").json()
    assert [a["code"] for a in p["assets"]] == ["ETH", "XRP"]


def test_items_without_asset_are_bitcoin(fake_keychain):
    from app.config import Settings
    from app.services.accounts import stored_accounts

    fake_keychain.items["LEDGER_ACCOUNTS"] = json.dumps([{"key": LEGACY, "script_type": "p2pkh", "label": "Old"}])
    assert [(a.asset, a.script_type) for a in stored_accounts(Settings(_env_file=None))] == [("BTC", "p2pkh")]


def test_broken_entry_can_be_removed(client, fake_keychain):
    fake_keychain.items["LEDGER_ACCOUNTS"] = json.dumps([{"asset": "BTC", "key": "garbage", "label": "Oops"}])
    row = client.get("/api/settings").json()["ledger"]["accounts"][0]
    assert row["error"] and row["id"] and "garbage" not in client.get("/api/settings").text
    assert client.delete(f"/api/settings/ledger/{row['id']}", headers=H).status_code == 200
    assert client.get("/api/settings").json()["ledger"]["accounts"] == []


def test_portfolio_shows_account_names(client, fake_keychain, engine_rows=None):
    from sqlmodel import Session

    from app.models import WalletAddress
    from app.services.sync import KeySpec, account_id

    eth = "0x" + "cd" * 20
    assert client.post("/api/settings/ledger", json={"key": eth, "asset": "ETH", "label": "MetaMask"}, headers=H).status_code == 200
    with Session(db.get_engine()) as s:
        s.add(WalletAddress(address=eth, asset="ETH", account=account_id(KeySpec(eth, None, "ETH")),
                            script_type="account", chain=0, index=0, funded_sat=10 ** 9))
        s.commit()
    eth_card = next(a for a in client.get("/api/portfolio").json()["assets"] if a["code"] == "ETH")
    assert eth_card["accounts"][0]["label"] == "MetaMask"


def test_about_matches_pyproject_version():
    from app import release_notes

    a = release_notes.about()
    assert a["version"] == release_notes.version() == a["releases"][0]["version"]
    assert a["build"] == max(r["build"] for r in a["releases"])
    builds = [r["build"] for r in a["releases"]]
    assert builds == sorted(builds, reverse=True) and len(set(builds)) == len(builds)
    assert all(h["title"] and h["text"] for r in a["releases"] for h in r["highlights"])


def test_keys_move_to_the_new_keychain_name(monkeypatch, fake_keychain):
    """Renamed to Coldbook in 0.5.0: keys under the old service name are copied, never overwriting newer ones."""
    from app.services import accounts

    old = {accounts.CB_NAME_ITEM: "old-name", accounts.LEDGER_ITEM: "old-ledger"}
    monkeypatch.setattr(fake_keychain, "get_legacy", lambda name: old.get(name), raising=False)
    fake_keychain.items[accounts.LEDGER_ITEM] = "new-ledger"
    assert accounts.migrate_keychain_service() == 1
    assert fake_keychain.items[accounts.CB_NAME_ITEM] == "old-name"
    assert fake_keychain.items[accounts.LEDGER_ITEM] == "new-ledger"
    assert accounts.migrate_keychain_service() == 0


def test_blockscout_key_write_only(client, fake_keychain):
    assert client.get("/api/settings").json()["blockscout"] == {"configured": False, "hint": None}
    assert client.put("/api/settings/blockscout", json={"key": "not a key"}, headers=H).status_code == 422
    r = client.put("/api/settings/blockscout", json={"key": " proapi_testonly0000wxyz "}, headers=H)
    assert r.status_code == 200 and r.json() == {"configured": True, "hint": "…wxyz"}
    assert "proapi_testonly" not in client.get("/api/settings").text
    from app.services import accounts as acc
    assert acc.blockscout_key() == "proapi_testonly0000wxyz"
    assert client.delete("/api/settings/blockscout", headers=H).json()["configured"] is False

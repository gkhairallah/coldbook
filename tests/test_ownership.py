"""Ownership: businesses with one owner %, per-account include/exclude, and the Personal ("Mine") view."""
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)

from app import db
from app.models import WalletAddress
from sqlmodel import Session


def _wallets():
    with Session(db.get_engine()) as s:
        s.add(WalletAddress(address="1biz", asset="BTC", account="acct-biz", script_type="p2pkh", chain=0, index=0,
                            funded_sat=10 * 10**8))
        s.add(WalletAddress(address="bc1me", asset="BTC", account="acct-me", script_type="p2wpkh", chain=0, index=0,
                            funded_sat=1 * 10**8))
        s.commit()


def test_business_share_and_exclude_scale_mine_view_only(client):  # noqa: F811
    _wallets()
    client.post("/api/manual-accounts", json={"name": "State pension", "category": "retirement", "balance": 100000}, headers=H)
    p = client.get("/api/portfolio").json()
    btc = next(a for a in p["assets"] if a["code"] == "BTC")
    assert btc["amount"] == 11 and p["ownership"]["active"] is False

    r = client.post("/api/ownership/businesses", json={"name": "Acme LLC", "pct": 50}, headers=H)
    assert r.status_code == 200, r.text
    biz = r.json()["id"]
    assert client.post("/api/ownership/businesses", json={"name": "ACME llc", "pct": 10}, headers=H).status_code == 400
    assert client.post("/api/ownership/businesses", json={"name": "x", "pct": 150}, headers=H).status_code == 400

    acc = client.get("/api/ownership").json()["accounts"]
    keys = {a["key"] for a in acc}
    assert {"ledger:acct-biz", "ledger:acct-me", "metals"} - keys == {"metals"}  # no metals yet
    man = next(a for a in acc if a["group"] == "Manual accounts")
    assert client.put("/api/ownership/accounts/ledger:acct-biz", json={"include": True, "business": biz}, headers=H).status_code == 200
    assert client.put(f"/api/ownership/accounts/{man['key']}", json={"include": False}, headers=H).status_code == 200
    assert client.put("/api/ownership/accounts/coinbase", json={"include": True, "business": "nope"}, headers=H).status_code == 400

    # All view is unchanged
    p = client.get("/api/portfolio").json()
    assert next(a for a in p["assets"] if a["code"] == "BTC")["amount"] == 11
    nw_all = client.get("/api/networth").json()
    # Mine: 10 BTC at 50% + 1 BTC = 6 BTC; State pension hidden
    p = client.get("/api/portfolio?view=mine").json()
    btc = next(a for a in p["assets"] if a["code"] == "BTC")
    assert btc["amount"] == 6 and btc["usd"] == 300000
    biz_acct = next(x for x in btc["accounts"] if x["key"] == "ledger:acct-biz")
    assert biz_acct["amount"] == 5 and biz_acct["full_amount"] == 10 and biz_acct["share_pct"] == 50
    nw = client.get("/api/networth?view=mine").json()
    assert nw["net_worth_usd"] == 300000 and nw_all["net_worth_usd"] == 550000 + 100000
    assert nw["ownership"]["hidden"] == 1 and nw["ownership"]["partial"] == 1 and nw["ownership"]["active"]

    # Change the business % once: every assigned account follows
    client.put(f"/api/ownership/businesses/{biz}", json={"name": "Acme LLC", "pct": 25}, headers=H)
    btc = next(a for a in client.get("/api/portfolio?view=mine").json()["assets"] if a["code"] == "BTC")
    assert btc["amount"] == 3.5
    # Deleting the business makes its accounts fully yours again
    assert client.delete(f"/api/ownership/businesses/{biz}", headers=H).status_code == 200
    btc = next(a for a in client.get("/api/portfolio?view=mine").json()["assets"] if a["code"] == "BTC")
    assert btc["amount"] == 11


def test_entity_view_shows_whole_accounts_of_chosen_entities(client):  # noqa: F811
    _wallets()
    with Session(db.get_engine()) as s:
        s.add(WalletAddress(address="0xeth", asset="ETH", account="acct-eth", script_type="account", chain=0, index=0,
                            funded_sat=2 * 10**9))
        s.commit()
    client.post("/api/manual-accounts", json={"name": "State pension", "category": "retirement", "balance": 100000}, headers=H)
    biz = client.post("/api/ownership/businesses", json={"name": "Acme LLC", "pct": 50}, headers=H).json()["id"]
    client.put("/api/ownership/accounts/ledger:acct-biz", json={"include": True, "business": biz}, headers=H)

    # Acme LLC alone: its whole 10 BTC (not your 50%), nothing personal
    p = client.get(f"/api/portfolio?view=ent:{biz}").json()
    assert [a["code"] for a in p["assets"]] == ["BTC"]
    btc = p["assets"][0]
    assert btc["amount"] == 10 and [x["key"] for x in btc["accounts"] if x["shown"]] == ["ledger:acct-biz"]
    assert p["ownership"]["view"] == "entity" and p["ownership"]["entities"] == [biz]
    nw = client.get(f"/api/networth?view=ent:{biz}").json()
    assert nw["net_worth_usd"] == 500000 and nw["manual"] == []
    # Personal alone: 1 BTC, the ETH address and State pension
    p = client.get("/api/portfolio?view=ent:me").json()
    assert next(a for a in p["assets"] if a["code"] == "BTC")["amount"] == 1
    nw = client.get("/api/networth?view=ent:me").json()
    assert [m["name"] for m in nw["manual"]] == ["State pension"]
    # Both together = everything you hold, each in full
    both = client.get(f"/api/portfolio?view=ent:me,{biz}").json()
    assert next(a for a in both["assets"] if a["code"] == "BTC")["amount"] == 11
    # Unknown ids fall back to Personal rather than showing everything
    assert client.get("/api/portfolio?view=ent:zzz").json()["ownership"]["entities"] == ["me"]

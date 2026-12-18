"""A separate Coinbase Business login: its own keys (told apart from Primary's though both are default portfolios),
its own sync, sends and deposit addresses, no portfolio moves to the other login, its own tax wallet, sends
between your own Coinbase logins kept as transfers, and an earlier owner of Primary up to a date."""
import base64
import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest
from sqlmodel import Session, select

from app.config import Settings
from app.models import CoinbaseAccount, CoinbaseTx, SendRequest, WalletAddress
from app.services import accounts as acc
from app.services import trading
from app.services.coinbase import CoinbaseClient
from app.services.sync import run_sync
from app.services.tax import CB, CBB, build_engine
from tests.test_trading import TRADE, XFER, FakeCoinbase, H, _pem, _save, client  # noqa: F401

BVIEW = ("organizations/b/apiKeys/bview0011", _pem())
BTRADE = ("organizations/b/apiKeys/btrade0012", _pem())
BXFER = ("organizations/b/apiKeys/bxfer0013", _pem())
BPERMS = {BVIEW[0]: (False, False), BTRADE[0]: (True, False), BXFER[0]: (False, True)}


def _kid(req):
    tok = req.headers["authorization"].split()[1]
    return json.loads(base64.urlsafe_b64decode(tok.split(".")[0] + "=="))["kid"]


class BusinessFake(FakeCoinbase):
    """Business keys report the default portfolio of another login (uuid b1); Primary's report p1."""

    def __init__(self):
        super().__init__()
        self.business_sends = []
        self.business_addresses = 0

    def __call__(self, req):
        kid, path = _kid(req), req.url.path
        if kid in BPERMS:
            t, x = BPERMS[kid]
            if path.endswith("/key_permissions"):
                return httpx.Response(200, json={"can_view": True, "can_trade": t, "can_transfer": x,
                                                 "portfolio_uuid": "b1", "portfolio_type": "DEFAULT"})
            if path.endswith("/portfolios"):
                return httpx.Response(200, json={"portfolios": [{"uuid": "b1", "name": "Default", "type": "DEFAULT"}]})
            if path.endswith("/addresses"):
                assert kid == BXFER[0]
                self.business_addresses += 1
                return httpx.Response(200, json={"data": {"id": "a2", "address": "bc1qbusinessdeposit",
                                                          "network": "bitcoin"}})
            if path.endswith("/transactions") and req.method == "POST":
                assert kid == BXFER[0], "Business sends must use the Business Transfer key"
                self.business_sends.append((path, json.loads(req.content)))
                return httpx.Response(201, json={"data": {"id": "bt1", "status": "pending", "network": {}}})
            if "/transactions/" in path:
                return httpx.Response(200, json={"data": {"id": "bt1", "status": "completed",
                                                          "network": {"hash": "ef" * 32}}})
        return super().__call__(req)


@pytest.fixture()
def cb(monkeypatch):
    fake = BusinessFake()
    monkeypatch.setattr("app.services.coinbase.time.sleep", lambda s: None)
    monkeypatch.setattr(trading, "_transport", httpx.MockTransport(fake))
    trading._products.clear()
    trading._fee_rate = None
    return fake


def test_key_checks_tell_primary_and_business_apart():
    dflt = {"portfolio_type": "DEFAULT"}
    # Business: a default portfolio, but not Primary's
    assert acc.check_key_portfolio("business_view", {**dflt, "portfolio_uuid": "b1"}, {"primary": "p1"}) is None
    r = acc.check_key_portfolio("business_trade", {**dflt, "portfolio_uuid": "p1"}, {"primary": "p1"})
    assert r and "Primary portfolio" in r and "Coinbase Business" in r
    assert "different portfolio" in acc.check_key_portfolio("business_trade", {**dflt, "portfolio_uuid": "b2"},
                                                            {"primary": "p1", "business": "b1"})
    assert acc.check_key_portfolio("business_view", {"portfolio_type": "CONSUMER", "portfolio_uuid": "x"}, {})
    # and Primary refuses a Business key
    r = acc.check_key_portfolio("trade", {**dflt, "portfolio_uuid": "b1"}, {"business": "b1"})
    assert r and "Business portfolio" in r
    # Personal still refuses any default-portfolio key
    assert acc.check_key_portfolio("personal_trade", {**dflt, "portfolio_uuid": "b1"}, {}) is not None
    assert acc.check_write_permissions("business_view", {"can_view": True, "can_trade": True}) is not None
    assert acc.check_write_permissions("business_trade", {"can_trade": True}) is None


def test_business_keys_save_and_show_as_their_own_account(client, cb):
    assert _save(client, "trade", TRADE).status_code == 200  # Primary: uuid p1
    r = _save(client, "business_trade", TRADE)
    assert r.status_code == 422  # same key for another use
    assert _save(client, "business_view", BTRADE).status_code == 422  # can trade: not view-only
    for role, key in (("business_view", BVIEW), ("business_trade", BTRADE), ("business_transfer", BXFER)):
        assert _save(client, role, key).status_code == 200, role
    body = client.get("/api/trading").json()
    assert BXFER[1] not in json.dumps(body)
    ports = {p["id"]: p for p in body["portfolios"]}
    assert ports["business"]["can_trade"] and ports["business"]["can_transfer"] and ports["business"]["default"]
    assert ports["business"]["login"] == "business" and ports["primary"]["login"] == "main"


def test_business_receives_and_sends_with_its_own_key(client, cb):
    for role, key in (("transfer", XFER), ("business_view", BVIEW), ("business_transfer", BXFER)):
        _save(client, role, key)
    biz = client.post("/api/ownership/businesses", json={"name": "Acme LLC", "pct": 50}, headers=H).json()["id"]
    with Session(client.engine) as s:
        s.add(CoinbaseAccount(id="bacc-btc", currency="BTC", balance="0.2", portfolio="business"))
        for i in range(3):
            s.add(WalletAddress(address=f"1Biz{i}", asset="BTC", account="acct2", script_type="p2pkh", chain=0, index=i))
        s.commit()
    for key in ("coinbase:business", "ledger:acct2"):
        client.put(f"/api/ownership/accounts/{key}", json={"include": True, "business": biz}, headers=H)

    r = client.post("/api/transfers/receive", json={"asset": "BTC", "portfolio": "business"}, headers=H).json()
    assert r["address"] == "bc1qbusinessdeposit" and r["portfolio"] == "business" and cb.business_addresses == 1
    assert client.post("/api/transfers/receive", json={"asset": "BTC", "portfolio": "personal"},
                       headers=H).status_code == 422  # sends and deposits only from a default portfolio

    d = client.get("/api/transfers/destinations?asset=BTC&portfolio=business").json()
    assert d["primary_entity"] == biz and [e["id"] for e in d["entities"]] == [biz]
    assert d["coinbase_balance"] == 0.2 and d["moved_in"] == {}

    def preview(account, entity=None):
        return client.post("/api/transfers/preview", json={"asset": "BTC", "amount": "0.01", "account": account,
                                                           "entity": entity, "portfolio": "business"}, headers=H)

    assert preview("acct1").status_code == 422  # the business's coins can't go to my Ledger account
    r = preview("acct2", "me")
    assert r.status_code == 422 and "only sends Acme LLC coins" in r.json()["detail"]
    q = preview("acct2").json()
    assert q["portfolio"] == "business" and q["needs_move_ack"] is False and q["coinbase_balance"] == 0.2
    r = client.post("/api/transfers/confirm", json={"token": q["token"], "address_checked": True}, headers=H)
    assert r.status_code == 200 and r.json()["portfolio"] == "business"
    assert cb.business_sends and cb.business_sends[0][0] == "/v2/accounts/bacc-btc/transactions"
    assert not cb.sends  # nothing left from Primary
    with Session(client.engine) as s:
        from app.services import transfers

        transfers.tick_sends(s)  # followed with the Business key
        assert s.exec(select(SendRequest)).one().status == "completed"


def test_no_portfolio_moves_between_two_logins(client, cb):
    _save(client, "transfer", XFER)
    _save(client, "business_view", BVIEW)
    _save(client, "business_transfer", BXFER)
    with Session(client.engine) as s:
        s.add(CoinbaseAccount(id="bacc-usd", currency="USD", balance="10", portfolio="business"))
        s.commit()
    r = client.post("/api/moves", json={"source": "primary", "target": "business", "currency": "USD", "amount": "5",
                                        "note": "the business's cash", "idem": "move-b001"}, headers=H)
    assert r.status_code == 422 and "two different Coinbase accounts" in r.json()["detail"]


V3_BUSINESS = [{"uuid": "bacc-usd", "currency": "USD", "available_balance": {"value": "700", "currency": "USD"},
                "hold": {"value": "0", "currency": "USD"}},
               {"uuid": "bacc-btc", "currency": "BTC", "available_balance": {"value": "0.3", "currency": "BTC"},
                "hold": {"value": "0", "currency": "BTC"}}]


def _primary_client():
    def h(req):
        p = req.url.path
        if p == "/v2/accounts":
            return httpx.Response(200, json={"pagination": {"next_uri": None}, "data": [
                {"id": "acc-usd", "currency": {"code": "USD"}, "name": "Cash", "type": "fiat",
                 "balance": {"amount": "100", "currency": "USD"}}]})
        if p.endswith("/transactions"):
            return httpx.Response(200, json={"pagination": {"next_uri": None}, "data": []})
        return httpx.Response(404)
    return CoinbaseClient("organizations/o/apiKeys/primary", _pem(), transport=httpx.MockTransport(h), min_interval=0)


def _business_client():
    def h(req):
        p = req.url.path
        if p == "/api/v3/brokerage/accounts":
            return httpx.Response(200, json={"accounts": V3_BUSINESS, "has_next": False, "cursor": ""})
        if p.endswith("/transactions"):
            aid = p.split("/")[3]
            data = [{"id": "btx-1", "type": "send", "status": "completed",
                     "amount": {"amount": "0.3", "currency": "BTC"}, "native_amount": {"amount": "30000", "currency": "USD"},
                     "created_at": "2026-12-20T10:00:00Z"}] if aid == "bacc-btc" else []
            return httpx.Response(200, json={"pagination": {"next_uri": None}, "data": data})
        return httpx.Response(404)
    return CoinbaseClient("organizations/b/apiKeys/business", _pem(), transport=httpx.MockTransport(h), min_interval=0)


def test_sync_mirrors_the_business_account_and_drops_it_when_its_key_goes(client, fake_keychain):
    with Session(client.engine) as s:
        for r in s.exec(select(CoinbaseAccount)).all():
            s.delete(r)
        s.commit()
        st = run_sync(s, Settings(_env_file=None), specs=[],
                      clients={"COINBASE": _primary_client(), "COINBASE_BUSINESS": _business_client()})
        assert st.status == "ok", st.message
        assert {r.id: (r.portfolio, r.balance) for r in s.exec(select(CoinbaseAccount)).all()} == {
            "acc-usd": ("primary", "100"), "bacc-usd": ("business", "700"), "bacc-btc": ("business", "0.3")}
        assert s.get(CoinbaseTx, "btx-1").portfolio == "business"
        run_sync(s, Settings(_env_file=None), specs=[], clients={"COINBASE": _primary_client()})
        assert {r.portfolio for r in s.exec(select(CoinbaseAccount)).all()} == {"primary"}
        assert s.get(CoinbaseTx, "btx-1") is None


# ---------------------------------------------------------------------------
# Taxes
# ---------------------------------------------------------------------------

def _ts(y, m, d, h=18):
    return datetime(y, m, d, h, 0, tzinfo=timezone.utc)


def _cb(s, tid, cur, typ, amount, usd, when, **kw):
    s.add(CoinbaseTx(id=tid, account_id=f"acct-{cur}", currency=cur, type=typ, amount=str(amount), native_usd=usd,
                     created_at=when, **kw))


def test_business_is_its_own_wallet_and_a_send_between_logins_keeps_basis(client):
    from app.services import ownership as own

    with Session(client.engine) as s:
        biz = own.save_business(s, "Acme LLC", 50)["id"]
        own.set_account(s, "coinbase", True, biz)
        own.set_account(s, "coinbase:business", True, biz)
        _cb(s, "b1", "BTC", "buy", "1", 10_000, _ts(2025, 1, 2))                       # Primary lot, $10k
        _cb(s, "b2", "BTC", "send", "-0.4", -40_000, _ts(2026, 12, 20, 9))             # Primary -> Business, no hash
        _cb(s, "b3", "BTC", "send", "0.4", 40_000, _ts(2026, 12, 20, 10), portfolio="business")
        _cb(s, "b4", "BTC", "sell", "-0.4", -44_000, _ts(2026, 12, 21), portfolio="business")
        s.commit()
        e = build_engine(s).run()
    assert not e.income  # not a reward: the coins came from your other Coinbase account
    [sale] = e.disposals
    assert sale["wallet"] == CBB and sale["cost"] == pytest.approx(4_000) and sale["entity"] == biz
    [t] = e.transfers
    assert (t["from"], t["to"], t["matched"], t["qty"]) == (CB, CBB, True, Decimal("0.4"))
    assert {(l.wallet, l.qty) for l in e.holdings() if l.asset == "BTC"} == {(CB, Decimal("0.6"))}
    w = {x["name"]: x for x in client.get("/api/tax/wallets").json()}
    assert w[CBB]["broker"] and "Business" in w[CBB]["source"] and not w[CBB]["editable"]


def test_primary_changes_hands_on_a_date(client):
    from app.services import ownership as own

    with Session(client.engine) as s:
        biz = own.save_business(s, "Acme LLC", 50)["id"]
        own.set_account(s, "coinbase", True, biz)
        _cb(s, "p1", "BTC", "buy", "1", 10_000, _ts(2025, 1, 2))
        _cb(s, "p2", "BTC", "buy", "1", 30_000, _ts(2027, 1, 5))
        s.commit()
    assert client.put("/api/tax/owners/primary-before", json={"entity": biz, "until": "2026-12-31"},
                      headers=H).status_code == 400  # Acme still owns Primary: change that first
    with Session(client.engine) as s:
        own.set_account(s, "coinbase", True, None)  # Primary is mine from now on
    r = client.put("/api/tax/owners/primary-before", json={"entity": biz, "until": "2026-12-31"}, headers=H)
    assert r.status_code == 200 and r.json()["primary_before"]["name"] == "Acme LLC"
    with Session(client.engine) as s:
        owners = {ev.key: ev.entity for ev in build_engine(s).events}
    assert owners == {"cb:p1": biz, "cb:p2": "me"}
    r = client.put("/api/tax/owners/primary-before", json={"entity": None}, headers=H)
    assert r.json()["primary_before"] is None
    with Session(client.engine) as s:
        assert {ev.entity for ev in build_engine(s).events} == {"me"}

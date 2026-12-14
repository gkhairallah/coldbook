"""Coinbase portfolios: Personal keys checked against their portfolio, buys routed by portfolio, balances synced
per portfolio and counted by entity (Primary = a business, Personal = me)."""
import base64
import json

import httpx
import pytest
from sqlmodel import Session, select

from app.config import Settings
from app.models import CoinbaseAccount, CoinbaseTx, TradeOrder
from app.services import accounts as acc
from app.services import trading
from app.services.coinbase import CoinbaseClient
from app.services.sync import run_sync
from tests.test_trading import TRADE, XFER, FakeCoinbase, H, _pem, _save, client  # noqa: F401

PVIEW = ("organizations/o/apiKeys/pview0004", _pem())
PTRADE = ("organizations/o/apiKeys/ptrade0005", _pem())
OTHER = ("organizations/o/apiKeys/other0006", _pem())  # a trade key from a third portfolio
PXFER = ("organizations/o/apiKeys/pxfer0007", _pem())
PPERMS = {PVIEW[0]: (False, False, "p2"), PTRADE[0]: (True, False, "p2"), OTHER[0]: (True, False, "p3"),
          PXFER[0]: (False, True, "p2")}


def _kid(req):
    tok = req.headers["authorization"].split()[1]
    return json.loads(base64.urlsafe_b64decode(tok.split(".")[0] + "=="))["kid"]


class PortfolioFake(FakeCoinbase):
    def __init__(self):
        super().__init__()
        self.personal_posted = []
        self.moves = []
        self.refuse_moves_from_other_portfolio = False
        self.lose_move_answers = 0

    def __call__(self, req):
        kid, path = _kid(req), req.url.path
        if path.endswith("/portfolios/move_funds"):
            body = json.loads(req.content)
            key_uuid = PPERMS[kid][2] if kid in PPERMS else "p1"
            if self.refuse_moves_from_other_portfolio and body["source_portfolio_uuid"] != key_uuid:
                return httpx.Response(403, json={"message": "permission denied"})
            assert kid in (XFER[0], PXFER[0]), "moves must use a Transfer key"
            self.moves.append((kid, body))
            if self.lose_move_answers:
                self.lose_move_answers -= 1
                raise httpx.ReadTimeout("answer lost")
            return httpx.Response(200, json={"source_portfolio_uuid": body["source_portfolio_uuid"],
                                             "target_portfolio_uuid": body["target_portfolio_uuid"]})
        if path.endswith("/portfolios") and req.method == "GET":
            return httpx.Response(200, json={"portfolios": [
                {"uuid": "p1", "name": "Primary", "type": "DEFAULT"},
                {"uuid": "p2", "name": "Personal", "type": "CONSUMER"}]})
        if kid in PPERMS:
            t, x, uuid = PPERMS[kid]
            if path.endswith("/key_permissions"):
                return httpx.Response(200, json={"can_view": True, "can_trade": t, "can_transfer": x,
                                                 "portfolio_uuid": uuid, "portfolio_type": "CONSUMER"})
            if path.endswith("/portfolios"):
                return httpx.Response(200, json={"portfolios": [
                    {"uuid": "p1", "name": "Primary", "type": "DEFAULT"},
                    {"uuid": "p2", "name": "Personal", "type": "CONSUMER"}]})
            if path.endswith("/orders") and req.method == "POST":
                assert kid == PTRADE[0], "Personal orders must use the Personal Trade key"
                body = json.loads(req.content)
                self.personal_posted.append(body)
                oid = f"po{len(self.personal_posted)}"
                self.orders[oid] = {"order_id": oid, "status": "OPEN", "filled_size": "0", "filled_value": "0",
                                    "total_fees": "0"}
                return httpx.Response(200, json={"success": True, "success_response": {"order_id": oid}})
            req.headers["authorization"] = "Bearer " + _swap_kid(req)
        return super().__call__(req)


def _swap_kid(req):
    """Let the base fake answer market data for Personal keys (it only knows the Primary key ids)."""
    tok = req.headers["authorization"].split()[1]
    head = json.loads(base64.urlsafe_b64decode(tok.split(".")[0] + "=="))
    head["kid"] = TRADE[0]
    return base64.urlsafe_b64encode(json.dumps(head).encode()).rstrip(b"=").decode() + "." + tok.split(".", 1)[1]


@pytest.fixture()
def cb(monkeypatch):
    fake = PortfolioFake()
    monkeypatch.setattr("app.services.coinbase.time.sleep", lambda s: None)
    monkeypatch.setattr(trading, "_transport", httpx.MockTransport(fake))
    trading._products.clear()
    trading._fee_rate = None
    return fake


def test_personal_keys_must_come_from_the_personal_portfolio(client):
    r = _save(client, "personal_trade", TRADE)  # a Primary (DEFAULT) key
    assert r.status_code == 422 and "Primary portfolio" in r.json()["detail"]
    assert _save(client, "personal_view", PTRADE).status_code == 422  # can trade: not view-only
    assert _save(client, "personal_view", PVIEW).status_code == 200
    assert _save(client, "personal_trade", OTHER).status_code == 422  # a third portfolio
    assert _save(client, "personal_trade", PTRADE).status_code == 200
    assert _save(client, "trade", OTHER).status_code == 422  # Primary slot, Personal-type key
    body = client.get("/api/trading").json()
    assert PTRADE[1] not in json.dumps(body)
    ports = {p["id"]: p for p in body["portfolios"]}
    assert ports["personal"]["name"] == "Personal" and ports["personal"]["can_trade"]


def test_buy_goes_to_the_chosen_portfolio(client, cb):
    _save(client, "trade", TRADE)
    r = client.post("/api/trading/preview", json={"asset": "BTC", "amount_usd": 5, "portfolio": "personal"}, headers=H)
    assert r.status_code == 422 and "Personal Trade" in r.json()["detail"]
    _save(client, "personal_view", PVIEW)
    _save(client, "personal_trade", PTRADE)
    pv = client.post("/api/trading/preview", json={"asset": "BTC", "amount_usd": 5, "portfolio": "personal"},
                     headers=H).json()
    o = client.post("/api/trading/confirm", json={"token": pv["token"]}, headers=H).json()
    assert o["portfolio"] == "personal" and len(cb.personal_posted) == 1 and not cb.posted
    with Session(client.engine) as s:
        assert s.get(TradeOrder, o["id"]).portfolio == "personal"
        trading.tick(s)  # followed with the Personal key (the base fake would fail on an unknown order)
    # A Primary buy still uses the Primary key.
    pv = client.post("/api/trading/preview", json={"asset": "BTC", "amount_usd": 5}, headers=H).json()
    client.post("/api/trading/confirm", json={"token": pv["token"]}, headers=H)
    assert len(cb.posted) == 1 and len(cb.personal_posted) == 1
    r = client.post("/api/dca", json={"asset": "BTC", "amount_usd": 10, "frequency": "weekly", "portfolio": "personal"},
                    headers=H)
    assert r.status_code == 200 and r.json()["portfolio"] == "personal"


# ---------------------------------------------------------------------------
# Sync and views
# ---------------------------------------------------------------------------

V2_ACCOUNTS = [  # what the App API lists for the Primary key; pretend it also shows a Personal wallet
    {"id": "acc-usd", "currency": {"code": "USD"}, "name": "Cash (USD)", "type": "fiat", "balance": {"amount": "1000", "currency": "USD"}},
    {"id": "acc-btc", "currency": {"code": "BTC"}, "name": "BTC Wallet", "type": "wallet", "balance": {"amount": "0.1", "currency": "BTC"}},
    {"id": "pacc-usd", "currency": {"code": "USD"}, "name": "Cash (USD)", "type": "fiat", "balance": {"amount": "400", "currency": "USD"}},
]
V3 = {
    "primary": [{"uuid": "acc-usd", "currency": "USD"}, {"uuid": "acc-btc", "currency": "BTC"}],
    "personal": [{"uuid": "pacc-usd", "currency": "USD", "type": "ACCOUNT_TYPE_FIAT",
                  "available_balance": {"value": "300", "currency": "USD"}, "hold": {"value": "100", "currency": "USD"}},
                 {"uuid": "pacc-btc", "currency": "BTC", "type": "ACCOUNT_TYPE_CRYPTO",
                  "available_balance": {"value": "0.02", "currency": "BTC"}, "hold": {"value": "0", "currency": "BTC"}}],
}
PRIMARY_PEM, PERSONAL_PEM = _pem(), _pem()


def _sync_client(which):
    def h(req):
        p = req.url.path
        if p == "/api/v3/brokerage/accounts":
            return httpx.Response(200, json={"accounts": V3[which], "has_next": False, "cursor": ""})
        if p == "/v2/accounts":
            return httpx.Response(200, json={"pagination": {"next_uri": None}, "data": V2_ACCOUNTS})
        if p.endswith("/transactions"):
            aid = p.split("/")[3]
            if which == "personal" and aid == "pacc-btc":
                return httpx.Response(404, json={"errors": [{"message": "not found"}]})
            return httpx.Response(200, json={"pagination": {"next_uri": None}, "data": [
                {"id": f"tx-{aid}", "type": "buy" if "btc" in aid else "fiat_deposit", "status": "completed",
                 "amount": {"amount": "0.01" if "btc" in aid else "10", "currency": "BTC" if "btc" in aid else "USD"},
                 "native_amount": {"amount": "1000", "currency": "USD"}, "created_at": "2026-12-07T00:00:00Z"}]})
        return httpx.Response(404)
    name = "organizations/o/apiKeys/" + which
    return CoinbaseClient(name, PRIMARY_PEM if which == "primary" else PERSONAL_PEM,
                          transport=httpx.MockTransport(h), min_interval=0)


def test_sync_per_portfolio_and_entity_views(client, fake_keychain, monkeypatch):
    from app.services import ownership as own

    monkeypatch.setattr("app.api.routes._prices.usd_of", lambda c: 50000.0 if c == "BTC" else 1.0)
    with Session(client.engine) as s:
        for r in s.exec(select(CoinbaseAccount)).all():  # start from a clean mirror
            s.delete(r)
        s.commit()
        st = run_sync(s, Settings(_env_file=None), specs=[],
                      clients={"COINBASE": _sync_client("primary"), "COINBASE_PERSONAL": _sync_client("personal")})
        assert st.status == "ok", st.message
        rows = {r.id: (r.portfolio, r.balance) for r in s.exec(select(CoinbaseAccount)).all()}
        assert rows == {"acc-usd": ("primary", "1000"), "acc-btc": ("primary", "0.1"),
                        "pacc-usd": ("personal", "400"), "pacc-btc": ("personal", "0.02")}
        assert {t.id: t.portfolio for t in s.exec(select(CoinbaseTx)).all()} == {
            "tx-acc-usd": "primary", "tx-acc-btc": "primary", "tx-pacc-usd": "personal"}
        b = own.save_business(s, "Acme LLC", 50)
        own.set_account(s, "coinbase", True, b["id"])
    fake_keychain.items["COINBASE_API_KEY_NAME"] = "organizations/o/apiKeys/primary"
    fake_keychain.items["COINBASE_API_PRIVATE_KEY"] = PRIMARY_PEM
    fake_keychain.items["COINBASE_PERSONAL_VIEW_KEY_NAME"] = "organizations/o/apiKeys/personal"
    fake_keychain.items["COINBASE_PERSONAL_VIEW_PRIVATE_KEY"] = PERSONAL_PEM

    allv = client.get("/api/portfolio").json()["coinbase"]
    assert allv["cash_usd"] == 1400 and allv["total_usd"] == 1400 + 0.12 * 50000
    ports = {p["id"]: p for p in allv["portfolios"]}
    assert ports["primary"]["business_name"] == "Acme LLC" and ports["personal"]["business_name"] is None
    assert ports["personal"]["total_usd"] == 400 + 1000
    assert ports["personal"]["coins"] == [{"code": "BTC", "amount": 0.02, "usd": 1000.0, "color": ports["personal"]["coins"][0]["color"]}]

    mine = client.get("/api/portfolio?view=mine").json()
    assert mine["coinbase"]["cash_usd"] == 500 + 400  # half of Primary's cash + all of Personal's
    btc = next(a for a in mine["assets"] if a["code"] == "BTC")
    assert btc["coinbase_amount"] == pytest.approx(0.05 + 0.02)

    me = client.get("/api/portfolio?view=ent:me").json()
    assert me["coinbase"]["cash_usd"] == 400 and [h["code"] for h in me["coinbase"]["holdings"]] == ["USD", "BTC"]
    biz = client.get(f"/api/portfolio?view=ent:{b['id']}").json()
    assert biz["coinbase"]["cash_usd"] == 1000

    names = [a["name"] for a in client.get("/api/ownership").json()["accounts"] if a["group"] == "Exchanges"]
    assert names == ["Coinbase · Primary", "Coinbase · Personal"]

    # Removing the Personal View key drops only Personal's mirror.
    fake_keychain.items.pop("COINBASE_PERSONAL_VIEW_KEY_NAME")
    with Session(client.engine) as s:
        run_sync(s, Settings(_env_file=None), specs=[], clients={"COINBASE": _sync_client("primary")})
        assert {r.portfolio for r in s.exec(select(CoinbaseAccount)).all()} == {"primary"}


def test_move_funds_between_portfolios(client, cb):
    from app.models import PortfolioMove
    from app.services import moves

    with Session(client.engine) as s:
        s.add(CoinbaseAccount(id="pacc-usd", currency="USD", balance="10", portfolio="personal"))
        s.commit()
    body = {"source": "primary", "target": "personal", "currency": "USD", "amount": "1000",
            "note": "the owner's share of the cash", "idem": "move-0001"}
    r = client.post("/api/moves", json=body, headers=H)
    assert r.status_code == 422 and "keys in Settings" in r.json()["detail"]  # Personal not set up yet
    _save(client, "personal_view", PVIEW)
    r = client.post("/api/moves", json=body, headers=H)
    assert r.status_code == 422 and "Transfer key" in r.json()["detail"]
    _save(client, "transfer", XFER)
    assert client.post("/api/moves", json={**body, "note": " "}, headers=H).status_code == 422  # note required
    assert client.post("/api/moves", json={**body, "amount": "2600"}, headers=H).status_code == 422  # > 2500
    m = client.post("/api/moves", json=body, headers=H).json()
    assert m["status"] == "completed" and m["source_name"] == "Primary"
    kid, sent = cb.moves[-1]
    assert kid == XFER[0] and sent == {"funds": {"value": "1000", "currency": "USD"},
                                       "source_portfolio_uuid": "p1", "target_portfolio_uuid": "p2"}
    assert client.post("/api/moves", json=body, headers=H).json()["id"] == m["id"]  # same click: no second move
    assert len(cb.moves) == 1
    with Session(client.engine) as s:
        assert moves.available(s, "primary", "USD") == 1500 and moves.available(s, "personal", "USD") == 1010

    # Personal -> Primary with only the Primary key: Coinbase refuses, and the error says which key to add.
    cb.refuse_moves_from_other_portfolio = True
    back = {**body, "source": "personal", "target": "primary", "amount": "5", "idem": "move-0002"}
    r = client.post("/api/moves", json=back, headers=H)
    assert r.status_code == 502 and "Personal Transfer key" in r.json()["detail"]
    assert _save(client, "personal_transfer", PXFER).status_code == 200
    r = client.post("/api/moves", json={**back, "idem": "move-0003"}, headers=H)
    assert r.status_code == 200 and cb.moves[-1][0] == PXFER[0]
    ov = client.get("/api/trading").json()
    assert [x["status"] for x in ov["moves"]] == ["completed", "failed", "completed"]
    assert {p["id"]: p["can_transfer"] for p in ov["portfolios"]} == {"primary": True, "personal": True}

    # The sync links the two legs Coinbase reports for a move.
    with Session(client.engine) as s:
        mv = s.get(PortfolioMove, m["id"])
        for tid, amt, port in (("l-out", "-1000", "primary"), ("l-in", "1000", "personal"), ("x", "1000", "primary")):
            s.add(CoinbaseTx(id=tid, account_id="a", currency="USD", portfolio=port, type="transfer", amount=amt,
                             created_at=mv.created_at))
        s.commit()
        moves.match_legs(s)
        mv = s.get(PortfolioMove, m["id"])
        assert (mv.source_tx_id, mv.target_tx_id) == ("l-out", "l-in")


def test_move_whose_answer_was_lost_is_kept_as_unconfirmed(client, cb):
    from app.models import PortfolioMove
    from app.services import moves

    with Session(client.engine) as s:
        s.add(CoinbaseAccount(id="pacc-usd", currency="USD", balance="10", portfolio="personal"))
        s.commit()
    _save(client, "personal_view", PVIEW)
    _save(client, "transfer", XFER)
    cb.lose_move_answers = 1
    body = {"source": "primary", "target": "personal", "currency": "USD", "amount": "100",
            "note": "the owner's share", "idem": "move-lost-1"}
    r = client.post("/api/moves", json=body, headers=H)
    assert r.status_code == 200 and r.json()["status"] == "unconfirmed" and "Check Coinbase" in r.json()["error"]
    assert len(cb.moves) == 1  # move_funds has no idempotency key, so a lost answer is never retried
    with Session(client.engine) as s:
        assert moves.available(s, "primary", "USD") == 2500  # not guessed: the sync brings Coinbase's numbers
        mv = s.exec(select(PortfolioMove).where(PortfolioMove.idem == "move-lost-1")).one()
        for tid, amt, port in (("u-out", "-100", "primary"), ("u-in", "100", "personal")):
            s.add(CoinbaseTx(id=tid, account_id="a", currency="USD", portfolio=port, type="transfer", amount=amt,
                             created_at=mv.created_at))
        s.commit()
        moves.match_legs(s)  # the next sync finds both legs: it happened
        mv = s.get(PortfolioMove, mv.id)
        assert mv.status == "completed" and mv.error is None

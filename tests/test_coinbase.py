"""Coinbase read-only sync against a fake Coinbase API."""
import base64
import json
from datetime import datetime, timezone

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, select
from sqlmodel.pool import StaticPool

from app import db
from app.config import Settings
from app.models import CoinbaseTx, Source, Transaction, TxType
from app.services.coinbase import CoinbaseAuthError, CoinbaseClient, build_jwt
from app.services.sync import run_sync

KEY = ec.generate_private_key(ec.SECP256R1())
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                        serialization.NoEncryption()).decode()
NAME = "organizations/org/apiKeys/key1234"


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def test_jwt_is_valid_es256():
    tok = build_jwt(NAME, PEM, "GET", "/v2/accounts", now=1_700_000_000)
    h, c, sig = tok.split(".")
    header, claims = json.loads(_unb64(h)), json.loads(_unb64(c))
    assert header["alg"] == "ES256" and header["kid"] == NAME and header["nonce"]
    assert claims == {"sub": NAME, "iss": "cdp", "nbf": 1_700_000_000, "exp": 1_700_000_120,
                      "uri": "GET api.coinbase.com/v2/accounts"}
    raw = _unb64(sig)
    KEY.public_key().verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                            f"{h}.{c}".encode(), ec.ECDSA(hashes.SHA256()))


def test_bad_key_message_never_contains_key():
    with pytest.raises(CoinbaseAuthError) as e:
        build_jwt(NAME, "-----BEGIN EC PRIVATE KEY-----\nnope\n-----END EC PRIVATE KEY-----", "GET", "/v2/accounts")
    assert "nope" not in str(e.value)


ACCOUNTS = [
    {"id": "acc-btc", "currency": {"code": "BTC"}, "name": "BTC Wallet", "type": "wallet", "balance": {"amount": "0.05000000", "currency": "BTC"}},
    {"id": "acc-usd", "currency": {"code": "USD"}, "name": "Cash (USD)", "type": "fiat", "balance": {"amount": "250.50", "currency": "USD"}},
    {"id": "acc-doge", "currency": "DOGE", "name": "DOGE Wallet", "type": "wallet", "balance": {"amount": "100", "currency": "DOGE"}},
]


def _tx(id, type, amt, cur, usd, when, **kw):
    t = {"id": id, "type": type, "status": "completed", "amount": {"amount": amt, "currency": cur},
         "native_amount": {"amount": usd, "currency": "USD"}, "created_at": when, "details": {"title": type}}
    t.update(kw)
    return t


TXS = {
    "acc-btc": [
        _tx("t3", "send", "-0.03000000", "BTC", "-2900.00", "2025-03-01T00:00:00Z",
            network={"status": "confirmed", "hash": "ab" * 32, "transaction_fee": {"amount": "0.00001", "currency": "BTC"}}),
        _tx("t2", "advanced_trade_fill", "0.05000000", "BTC", "4800.00", "2025-02-01T00:00:00Z",
            advanced_trade_fill={"fill_price": "96000", "product_id": "BTC-USD", "order_id": "o1", "commission": "2.88", "order_side": "BUY"}),
        _tx("t1", "buy", "0.03000000", "BTC", "1500.00", "2024-01-01T00:00:00Z"),
    ],
    "acc-usd": [_tx("u1", "fiat_deposit", "5000.00", "USD", "5000.00", "2023-12-31T00:00:00Z")],
    "acc-doge": [_tx("d1", "buy", "100", "DOGE", "30.00", "2024-05-01T00:00:00Z")],
}


def handler(calls):
    def h(req: httpx.Request):
        calls.append(req.url.path)
        auth = req.headers.get("authorization", "")
        assert auth.startswith("Bearer ") and PEM not in auth
        claims = json.loads(_unb64(auth.split()[1].split(".")[1]))
        assert claims["uri"] == f"GET api.coinbase.com{req.url.path}"  # no query string in the JWT
        parts = req.url.path.strip("/").split("/")
        if parts == ["v2", "accounts"]:
            return httpx.Response(200, json={"pagination": {"next_uri": None}, "data": ACCOUNTS})
        if parts[-1] == "transactions":
            data = TXS[parts[2]]
            if req.url.params.get("starting_after"):
                return httpx.Response(200, json={"pagination": {"next_uri": None}, "data": data[2:]})
            nxt = f"/v2/accounts/{parts[2]}/transactions?limit=100&starting_after=x" if len(data) > 2 else None
            return httpx.Response(200, json={"pagination": {"next_uri": nxt}, "data": data[:2]})
        return httpx.Response(404)
    return h


@pytest.fixture()
def engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    db.set_engine(eng)
    return eng


def _client(calls):
    return CoinbaseClient(NAME, PEM, transport=httpx.MockTransport(handler(calls)), min_interval=0)


def test_sync_mirrors_history_and_unifies_tracked_coins(engine):
    calls = []
    with Session(engine) as s:
        st = run_sync(s, Settings(_env_file=None), clients={"COINBASE": _client(calls)}, specs=[])
        assert st.status == "ok", st.message
        assert {c.id for c in s.exec(select(CoinbaseTx))} == {"t1", "t2", "t3", "u1", "d1"}
        rows = {t.external_id: t for t in s.exec(select(Transaction).where(Transaction.source == Source.COINBASE))}
        assert set(rows) == {"cb:t1", "cb:t2", "cb:t3"}  # only tracked coins; USD/DOGE stay in the mirror
        assert rows["cb:t2"].tx_type == TxType.BUY and rows["cb:t2"].amount_base == 5_000_000
        assert rows["cb:t2"].usd_price == 96000 and rows["cb:t2"].fee_usd == 2.88
        assert rows["cb:t3"].tx_type == TxType.TRANSFER_OUT and rows["cb:t3"].tx_hash == "ab" * 32
        assert rows["cb:t1"].usd_price == pytest.approx(50000)

        # Second sync: first page already known and unchanged -> no second page requested.
        calls.clear()
        run_sync(s, Settings(_env_file=None), clients={"COINBASE": _client(calls)}, specs=[])
        assert not any("starting_after" in c for c in calls)
        assert len(s.exec(select(CoinbaseTx)).all()) == 5

        # Removing the key purges Coinbase data.
        run_sync(s, Settings(_env_file=None), clients={}, specs=[])
        assert not s.exec(select(CoinbaseTx)).all()
        assert not s.exec(select(Transaction)).all()


def test_auth_error_is_reported(engine):
    def h(req):
        return httpx.Response(401, json={"error": "unauthorized"})

    with Session(engine) as s:
        st = run_sync(s, Settings(_env_file=None), specs=[],
                      clients={"COINBASE": CoinbaseClient(NAME, PEM, transport=httpx.MockTransport(h), min_interval=0)})
        assert st.status == "error" and "View permission" in st.message


def test_portfolio_and_purchases_api(engine, monkeypatch, fake_keychain):
    from app import main, scheduler

    with Session(engine) as s:
        run_sync(s, Settings(_env_file=None), clients={"COINBASE": _client([])}, specs=[])
    fake_keychain.items["COINBASE_API_KEY_NAME"] = NAME
    fake_keychain.items["COINBASE_API_PRIVATE_KEY"] = PEM
    monkeypatch.setattr(scheduler, "start", lambda: None)
    rates = {"BTC": 100_000.0}
    monkeypatch.setattr("app.api.routes._prices.current", lambda: rates)
    monkeypatch.setattr("app.api.routes._prices.usd_of", lambda c: {"USD": 1.0, "DOGE": 0.4, **rates}.get(c))
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        p = c.get("/api/portfolio").json()
        assert PEM not in c.get("/api/portfolio").text
        cb = p["coinbase"]
        assert cb["cash_usd"] == 250.5 and cb["other_usd"] == 40.0 and cb["total_usd"] == 5290.5
        assert [h["code"] for h in cb["holdings"]][0] == "USD"
        btc = next(a for a in p["assets"] if a["code"] == "BTC")
        assert btc["coinbase_amount"] == 0.05 and btc["usd"] == 5000.0
        assert p["total_usd"] == 5290.5
        assert {a["code"] for a in p["allocation"]} == {"BTC", "CASH"}
        pur = c.get("/api/coinbase/purchases").json()
        b = next(x for x in pur["summary"] if x["code"] == "BTC")
        assert b["bought"] == pytest.approx(0.08) and b["spent_usd"] == 6300.0 and b["fees_usd"] == 2.88
        assert {i["id"] for i in pur["items"]} == {"t1", "t2", "d1"}
        act = c.get("/api/coinbase/activity").json()
        assert act[0]["id"] == "t3" and act[0]["explorer"].endswith("ab" * 32)

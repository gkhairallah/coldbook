"""USDT and USDC on the Ledger Ethereum accounts: the reader, the sync, and how they count."""
import json
from datetime import date, datetime, timezone

import httpx
import pytest
from sqlmodel import Session, SQLModel, create_engine, select
from sqlmodel.pool import StaticPool

from app import db
from app.assets import STABLECOINS
from app.config import Settings
from app.models import CoinbaseAccount, Snapshot, TokenBalance, Transaction, TxType
from app.services import history, tax
from app.services.chains import eth
from app.services.chains.base import AddressResult, Movement
from app.services.chains.http import JsonHttp
from app.services.networth import own_key
from app.services.sync import KeySpec, account_id, run_sync, sync_errors, token_accounts
from app.services.utxo import signed_delta
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)

A, B, X = "0x" + "aa" * 20, "0x" + "bb" * 20, "0x" + "cc" * 20
SPECS = [KeySpec(A, None, "ETH"), KeySpec(B, None, "ETH")]
USDT, USDC = STABLECOINS["USDT"].contract, STABLECOINS["USDC"].contract
T0 = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
U = 10 ** 6


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)


# ---- the reader ---------------------------------------------------------------


def _node(balances: dict, seen: list | None = None) -> JsonHttp:
    def handle(r):
        call = json.loads(r.content)
        assert call["method"] == "eth_call"
        to, data = call["params"][0]["to"], call["params"][0]["data"]
        assert data == "0x70a08231" + "0" * 24 + A[2:]
        if seen is not None:
            seen.append(to)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x" + f"{balances.get(to, 0):064x}"})
    return JsonHttp(["https://node.test"], min_interval=0, transport=httpx.MockTransport(handle))


def _transfer(h, frm, to, value, contract=USDT, field="address_hash"):
    return {"transaction_hash": h, "timestamp": "2026-06-01T12:00:00.000000Z", "block_number": 7, "from": {"hash": frm},
            "to": {"hash": to}, "token": {field: contract, "symbol": "USDT"},
            "total": {"decimals": "6", "value": str(value)}, "type": "token_transfer"}


def _blockscout(pages: list[dict], asked: list | None = None) -> JsonHttp:
    def handle(r):
        assert r.url.path == f"/api/v2/addresses/{A}/token-transfers"
        if asked is not None:
            asked.append(dict(r.url.params))
        return httpx.Response(200, json=pages[int(r.url.params.get("index", 0))])
    return JsonHttp(["https://x/api/v2"], min_interval=0, transport=httpx.MockTransport(handle))


def test_only_the_real_contract_counts_and_poison_is_dropped():
    asked: list = []
    http = _blockscout([
        {"items": [_transfer("0x5", X, A, 0),  # an empty transfer from a look-alike address
                   _transfer("0x4", X, A, 900_000 * U, contract="0x" + "de" * 20),  # a fake "USDT"
                   _transfer("0x3", A, X, 20 * U)], "next_page_params": {"index": 1}},
        {"items": [_transfer("0x2", X.upper().replace("0X", "0x"), A, 5), _transfer("0x1", X, A, 50 * U, field="address")],
         "next_page_params": None}], asked)
    res = eth.EthClient(http, rpc=[_node({USDT: 30 * U + 5})]).fetch_token(A, USDT, set())
    assert res.balance == 30 * U + 5 and res.history and res.cursors == ["0x5"]
    assert {m.hash: m.delta for m in res.movements} == {"0x3": -20 * U, "0x2": 5, "0x1": 50 * U}
    assert all(m.fee_paid == 0 for m in res.movements)
    assert [m.hash for m in res.movements if m.note] == ["0x2"]  # under a cent: a warning
    assert all(p["type"] == "ERC-20" and p["token"] == USDT for p in asked) and len(asked) == 2  # on every page
    # Next time, stop at the cursor.
    assert eth.EthClient(http, rpc=[_node({})]).fetch_token(A, USDT, {"0x5"}).movements == []


def test_without_a_key_or_with_blockscout_down_the_balance_still_reads():
    res = eth.EthClient(rpc=[_node({USDT: 50 * U})]).fetch_token(A, USDT, {"0x1"})
    assert res.balance == 50 * U and not res.history and "Blockscout key" in res.history_error and res.cursors == ["0x1"]
    hits: list = []
    down = JsonHttp(["https://x/api/v2"], min_interval=0,
                    transport=httpx.MockTransport(lambda r: hits.append(1) or httpx.Response(402)))
    c = eth.EthClient(down, rpc=[_node({USDT: 50 * U, USDC: 7 * U})])
    assert "refused the API key" in c.fetch_token(A, USDT, set()).history_error
    assert c.fetch_token(A, USDC, set()).balance == 7 * U and len(hits) == 1  # it isn't asked again in the same sync


def test_a_node_that_answers_nonsense_is_an_error_not_zero():
    bad = JsonHttp(["https://node.test"], min_interval=0, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x"})))
    with pytest.raises(RuntimeError, match="No Ethereum node answered"):
        eth.EthClient(rpc=[bad]).token_balance(A, USDT)


# ---- the sync -----------------------------------------------------------------


class Chain:
    """An Ethereum client with token data: tokens[(address, contract)] = AddressResult."""

    def __init__(self, tokens, down=(), boom=()):
        self.tokens, self.down, self.boom, self.calls = tokens, set(down), set(boom), []

    def fetch(self, address, known, progress=None):
        return AddressResult(10 ** 9, [] if known else [Movement("eth" + address[2:4], T0, 10 ** 9)], ["eth" + address[2:4]])

    def fetch_token(self, address, contract, known, progress=None):
        self.calls.append((address, contract, set(known)))
        if contract in self.boom:
            raise RuntimeError("No Ethereum node answered")
        r = self.tokens.get((address, contract), AddressResult(0))
        if address in self.down:
            return AddressResult(r.balance, [], sorted(known), history=False, history_error="Blockscout is down")
        return AddressResult(r.balance, [m for m in r.movements if m.hash not in known], r.cursors)


class Prices:
    def historical_usd(self, s, asset, ts):
        assert asset not in STABLECOINS  # face value, never looked up
        return 2_000.0


def _sync(s, chain, specs=SPECS, **kw):
    return run_sync(s, Settings(_env_file=None), clients={"ETH": chain}, prices=Prices(), specs=specs, **kw)


@pytest.fixture()
def s():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    with Session(eng) as session:
        yield session


def _rows(s, asset="USDT"):
    return {t.tx_hash: t for t in s.exec(select(Transaction).where(Transaction.asset == asset))}


def _two():
    return {(A, USDT): AddressResult(30 * U, [Movement("mv", T0.replace(day=2), -20 * U), Movement("in", T0, 50 * U)], ["mv"]),
            (B, USDT): AddressResult(20 * U, [Movement("mv", T0.replace(day=2), 20 * U)], ["mv"])}


def test_sync_saves_balances_transfers_and_moves_between_own_accounts(s):
    chain = Chain(_two())
    st = _sync(s, chain)
    assert st.status == "ok", st.message
    rows = _rows(s)
    assert rows["in"].tx_type == TxType.TRANSFER_IN and rows["in"].fiat_value_usd == 50.0 and rows["in"].usd_price == 1.0
    assert rows["mv"].tx_type == TxType.SELF_TRANSFER and rows["mv"].amount_base == 20 * U and rows["mv"].fee_base == 0
    assert sum(signed_delta(t) for t in rows.values()) == 50 * U == sum(x["base"] for x in token_accounts(s))
    assert not _rows(s, "USDC") and not s.exec(select(TokenBalance).where(TokenBalance.asset == "USDC")).all()  # never held
    _sync(s, chain)
    assert (A, USDT, {"mv"}) in chain.calls and len(_rows(s)) == 2
    # Removing one account reads the rest again; removing all of them clears the tokens.
    _sync(s, Chain(_two()), specs=SPECS[:1])
    assert _rows(s)["mv"].tx_type == TxType.TRANSFER_OUT and [x["base"] for x in token_accounts(s)] == [30 * U]
    run_sync(s, Settings(_env_file=None), clients={}, prices=Prices(), specs=[])
    assert not s.exec(select(Transaction)).all() and token_accounts(s) == []


def test_half_a_move_is_never_saved(s):
    chain = Chain(_two(), down=[B])
    st = _sync(s, chain)
    assert st.status == "partial" and "Tether balance changed" in sync_errors(s)["USDT"] and "ETH" not in sync_errors(s)
    assert not _rows(s) and sum(x["base"] for x in token_accounts(s)) == 50 * U  # the balances are right already
    chain.down.clear()
    assert _sync(s, chain).status == "ok" and _rows(s)["mv"].tx_type == TxType.SELF_TRANSFER


def test_one_token_failing_stops_nothing_else(s):
    chain = Chain({(A, USDC): AddressResult(7 * U, [Movement("c", T0, 7 * U)], ["c"])}, boom=[USDT])
    st = _sync(s, chain)
    assert st.status == "partial" and list(sync_errors(s)) == ["USDT"] and "Tether" in st.message
    assert _rows(s, "USDC")["c"].amount_base == 7 * U and len(_rows(s, "ETH")) == 2


def test_no_tax_lots_or_income_from_stablecoins(s):
    _sync(s, Chain(_two()))
    assert {e.asset for e in tax.ledger_events(list(s.exec(select(Transaction)).all()))} == {"ETH"}


# ---- how they count -----------------------------------------------------------


def _wallet(fake_keychain, monkeypatch, usdt=0.999):
    monkeypatch.setattr("app.api.routes._prices.current", lambda: {"ETH": 2000.0})
    monkeypatch.setattr("app.api.routes._prices.usd_of", lambda c: {"USDT": usdt, "ETH": 2000.0}.get(c, 1.0 if c == "USD" else None))
    fake_keychain.items["LEDGER_ACCOUNTS"] = json.dumps([{"asset": "ETH", "key": A, "script_type": None, "label": "Vault"}])
    with Session(db.get_engine()) as s:
        _sync(s, Chain({(A, USDT): AddressResult(100 * U, [Movement("in", T0, 100 * U)], ["in"])}), specs=SPECS[:1])
    return "ledger:" + account_id(SPECS[0])


def test_card_net_worth_snapshot_and_owner(client, fake_keychain, monkeypatch):  # noqa: F811
    key = _wallet(fake_keychain, monkeypatch)
    p = client.get("/api/portfolio").json()
    card = next(a for a in p["assets"] if a["code"] == "USDT")
    assert card["amount"] == 100 and card["usd"] == 99.9 and card["cash"] and card["coinbase_amount"] == 0
    assert [(x["label"], x["key"], x["amount"]) for x in card["accounts"]] == [("Vault", key, 100)]
    assert p["total_usd"] == 2099.9
    assert {a["code"]: a["usd"] for a in p["allocation"]} == {"ETH": 2000.0, "CASH": 99.9}
    tx = next(t for t in client.get("/api/transactions").json() if t["asset"] == "USDT")
    assert tx["delta"] == 100 and tx["fiat_value_usd"] == 100 and tx["explorer"] == "https://etherscan.io/tx/in"
    assert "USDT" not in client.get("/api/history").json()  # a flat line at a dollar isn't worth a chart
    # The snapshot adds up to the same net worth.
    nw = client.get("/api/networth").json()["net_worth_usd"]
    assert client.post("/api/history/snapshot", headers=H).json()["net_worth_usd"] == nw == 2099.9
    with Session(db.get_engine()) as s:
        snap = s.exec(select(Snapshot).where(Snapshot.ref == f"{key}:USDT")).one()
        assert (snap.label, snap.quantity, snap.value_usd) == ("Vault USDT", 100.0, 99.9)
    # One owner for the account and what is on it.
    own = [a for a in client.get("/api/ownership").json()["accounts"] if a["key"] == key]
    assert len(own) == 1 and own[0]["usd"] == 2099.9 and own[0]["detail"] == "1 ETH · 100.00 USDT"
    biz = client.post("/api/ownership/businesses", json={"name": "Acme LLC", "pct": 50}, headers=H).json()["id"]
    client.put(f"/api/ownership/accounts/{key}", json={"include": True, "business": biz}, headers=H)
    assert client.get("/api/portfolio?view=mine").json()["total_usd"] == pytest.approx(1049.95)
    assert client.get("/api/portfolio?view=ent:me").json()["assets"] == []
    assert own_key(f"{key}:USDT") == key  # history and Performance use the same owner


def test_without_a_rate_it_counts_as_a_dollar(client, fake_keychain, monkeypatch):  # noqa: F811
    _wallet(fake_keychain, monkeypatch, usdt=None)
    assert next(a for a in client.get("/api/portfolio").json()["assets"] if a["code"] == "USDT")["usd"] == 100.0


def test_in_canada_it_is_converted(client, fake_keychain, monkeypatch):  # noqa: F811
    from app.services import region

    _wallet(fake_keychain, monkeypatch)
    monkeypatch.setattr(region, "_code", "CA")
    monkeypatch.setattr("app.api.routes._prices.usd_of", lambda c: {"CAD": 0.8, "USD": 1.0, "USDT": 1.0}.get(c))
    assert next(a for a in client.get("/api/portfolio").json()["assets"] if a["code"] == "USDT")["usd"] == 125.0


def test_coinbase_holdings_of_the_same_coin_are_not_counted_twice(client, fake_keychain, monkeypatch):  # noqa: F811
    _wallet(fake_keychain, monkeypatch, usdt=1.0)
    monkeypatch.setattr("app.api.routes._has_coinbase", lambda: True)
    with Session(db.get_engine()) as s:
        s.add(CoinbaseAccount(id="u", currency="USDT", name="Tether", balance="40"))
        s.commit()
    p = client.get("/api/portfolio").json()
    assert next(a for a in p["assets"] if a["code"] == "USDT")["usd"] == 100.0
    assert p["coinbase"]["cash_usd"] == 40.0 and p["total_usd"] == 2140.0
    assert next(a for a in p["allocation"] if a["code"] == "CASH")["usd"] == 140.0


def test_backfill_rebuilds_the_past(s):
    acct = account_id(SPECS[0])
    _sync(s, Chain({(A, USDT): AddressResult(100 * U, [Movement("in", T0, 100 * U)], ["in"])}), specs=SPECS[:1])

    class Closes:
        def daily_closes(self, session, asset, days):
            assert asset == "ETH"
            return {d: 2000.0 for d in days}

    history.backfill(s, prices=Closes(), today_=date(2026, 6, 10), tz=timezone.utc)
    rows = {(x.day, x.ref): x for x in s.exec(select(Snapshot))}
    assert rows[(date(2026, 6, 5), f"ledger:{acct}:USDT")].value_usd == 100.0
    assert rows[(date(2026, 6, 5), f"ledger:{acct}")].value_usd == 2000.0

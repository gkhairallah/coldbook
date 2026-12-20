"""Account-based chains (ETH, SOL, XRP), the cross-account merge, per-coin errors and prices."""
from datetime import datetime, timezone

import httpx
import pytest
from sqlmodel import Session, SQLModel, create_engine, select
from sqlmodel.pool import StaticPool

from app import db
from app.config import Settings
from app.models import PriceCache, SyncState, Source, Transaction, TxType
from app.services.chains import eth, sol, xrp
from app.services.chains.base import AddressResult, InvalidAddress, Movement
from app.services.chains.http import JsonHttp
from app.services.sync import KeySpec, balances, merge, run_sync, sync_errors
from app.services.utxo import signed_delta

ETH_A = "0x" + "aa" * 20
ETH_B = "0x" + "bb" * 20
XRP_A = "rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh"
T0 = datetime(2024, 3, 1, 12, tzinfo=timezone.utc)


@pytest.fixture()
def engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    db.set_engine(eng)
    return eng


class NoPrices:
    def historical_usd(self, s, asset, ts):
        return 2_000.0


# ---- validation -------------------------------------------------------------


def test_validators():
    assert eth.validate(ETH_A.upper().replace("0X", "0x")) == ETH_A
    with pytest.raises(InvalidAddress):
        eth.validate("0x123")
    assert xrp.validate(XRP_A) == XRP_A
    with pytest.raises(InvalidAddress):
        xrp.validate(XRP_A[:-1] + "a")
    assert sol.validate("So11111111111111111111111111111111111111112")
    with pytest.raises(InvalidAddress):
        sol.validate("0x00")


# ---- merge rules --------------------------------------------------------------


def _m(delta, fee=0, h="h"):
    return Movement(h, T0, delta, fee)


def test_merge_rules():
    assert merge([_m(500)]) == (TxType.TRANSFER_IN, 500, 0, None)
    assert merge([_m(-500, 21)]) == (TxType.TRANSFER_OUT, 500, 21, None)
    # Between two of our own accounts: only the fee leaves.
    t, amt, fee, _ = merge([_m(-500, 21), _m(500)])
    assert (t, amt, fee) == (TxType.SELF_TRANSFER, 500, 21)
    # Fee only (failed tx, or a token transfer we don't track yet).
    assert merge([_m(0, 21)])[:3] == (TxType.FEE, 0, 21)
    assert merge([_m(0)]) is None


# ---- adapters with fake transports ------------------------------------------


def test_eth_fetch_and_cursors():
    a = ETH_A
    pages = {
        f"/api/v2/addresses/{a}": {"coin_balance": str(15 * 10 ** 17)},
        f"/api/v2/addresses/{a}/transactions": {"items": [
            {"hash": "0x2", "timestamp": "2024-03-02T00:00:00Z", "from": {"hash": a}, "to": {"hash": ETH_B},
             "value": str(5 * 10 ** 17), "fee": {"value": str(21_000 * 10 ** 10)}, "status": "ok", "block_number": 2},
            {"hash": "0x1", "timestamp": "2024-03-01T00:00:00Z", "from": {"hash": ETH_B}, "to": {"hash": a},
             "value": str(2 * 10 ** 18), "fee": {"value": "1"}, "status": "ok", "block_number": 1},
        ], "next_page_params": None},
        f"/api/v2/addresses/{a}/internal-transactions": {"items": [], "next_page_params": None},
    }
    http = JsonHttp(["https://x/api/v2"], min_interval=0,
                    transport=httpx.MockTransport(lambda r: httpx.Response(200, json=pages[r.url.path])))
    res = eth.EthClient(http).fetch(a, set())
    assert res.balance == 15 * 10 ** 8  # gwei
    by = {m.hash: m for m in res.movements}
    assert by["0x1"].delta == 2 * 10 ** 9 and by["0x1"].fee_paid == 0
    assert by["0x2"].delta == -5 * 10 ** 8 and by["0x2"].fee_paid == 210_000
    assert res.cursors == ["0x2"]
    # Next time, stop at the cursor: nothing new.
    assert eth.EthClient(http).fetch(a, {"0x2"}).movements == []


def _rpc(balance_wei: int | None, status: int = 200, calls: list | None = None) -> JsonHttp:
    def handle(r):
        if calls is not None:
            calls.append(r.url.host)
        if status != 200:
            return httpx.Response(status)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(balance_wei)})
    return JsonHttp([f"https://node{len(calls or [])}.test"], min_interval=0, transport=httpx.MockTransport(handle))


def test_eth_without_key_reads_balance_from_public_nodes(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    calls: list = []
    down = _rpc(None, status=503, calls=calls)
    up = _rpc(3 * 10 ** 18)
    res = eth.EthClient(rpc=[down, up]).fetch(ETH_A, {"0x2"})
    assert res.balance == 3 * 10 ** 9 and res.movements == [] and not res.history
    assert res.cursors == ["0x2"]  # kept, so the missed transactions load once a key is saved
    assert "Blockscout key" in res.history_error and calls  # the first node was tried, then the next


def test_eth_key_refused_or_down_falls_back_to_balance(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    for status, words in ((401, "refused the API key"), (503, "not answering")):
        http = JsonHttp([eth.PRO_BASE], min_interval=0, transport=httpx.MockTransport(lambda r, st=status: httpx.Response(st)))
        res = eth.EthClient(http, rpc=[_rpc(10 ** 18)]).fetch(ETH_A, set())
        assert res.balance == 10 ** 9 and not res.history and words in res.history_error


def test_eth_key_is_sent_as_bearer():
    seen = []
    client = eth.EthClient(api_key="proapi_abcdefgh123", rpc=[], transport=httpx.MockTransport(
        lambda r: seen.append((r.url.host, r.headers.get("authorization"))) or httpx.Response(200, json={})))
    client.http.get("/addresses/x")
    assert seen == [("api.blockscout.com", "Bearer proapi_abcdefgh123")]


def test_xrp_movement_from_metadata():
    tx = {"hash": "H1", "Account": XRP_A, "Fee": "12", "TransactionType": "Payment", "date": 700_000_000,
          "ledger_index": 5}
    meta = {"TransactionResult": "tesSUCCESS", "AffectedNodes": [{"ModifiedNode": {
        "LedgerEntryType": "AccountRoot", "FinalFields": {"Account": XRP_A, "Balance": "8999988"},
        "PreviousFields": {"Balance": "10000000"}}}]}
    m = xrp.movement(XRP_A, tx, meta, {"validated": True})
    assert (m.delta, m.fee_paid) == (-1_000_000, 12)
    assert m.timestamp.year == 2022


def test_sol_movement():
    me = "So11111111111111111111111111111111111111112"
    tx = {"blockTime": 1_700_000_000, "slot": 9, "meta": {"fee": 5000, "err": None,
          "preBalances": [10_000_000, 0], "postBalances": [6_995_000, 3_000_000]},
          "transaction": {"message": {"accountKeys": [me, "Other111111111111111111111111111111111111111"]}}}
    m = sol.movement(me, "sig", tx)
    assert (m.delta, m.fee_paid) == (-3_000_000, 5000)
    other = sol.movement("Other111111111111111111111111111111111111111", "sig", tx)
    assert (other.delta, other.fee_paid) == (3_000_000, 0)


# ---- orchestrator -------------------------------------------------------------


class FakeChain:
    def __init__(self, data):
        self.data = data  # address -> AddressResult
        self.calls = []

    def fetch(self, address, known, progress=None):
        self.calls.append((address, set(known)))
        r = self.data[address]
        return AddressResult(r.balance, [m for m in r.movements if m.hash not in known], r.cursors)


class Boom:
    def fetch(self, *a, **k):
        raise RuntimeError("network down")


def test_two_eth_accounts_merge_and_balance(engine):
    G = 10 ** 9
    chain = FakeChain({
        ETH_A: AddressResult(int(0.5 * G) - 21_000, [
            Movement("in1", T0, 2 * G), Movement("mv", T0.replace(day=2), -1 * G, 21_000),
            Movement("out", T0.replace(day=3), -int(0.5 * G), 0)], ["out"]),
        ETH_B: AddressResult(1 * G, [Movement("mv", T0.replace(day=2), 1 * G)], ["mv"]),
    })
    specs = [KeySpec(ETH_A, None, "ETH"), KeySpec(ETH_B, None, "ETH")]
    with Session(engine) as s:
        st = run_sync(s, Settings(_env_file=None), clients={"ETH": chain}, prices=NoPrices(), specs=specs)
        assert st.status == "ok", st.message
        rows = {t.tx_hash: t for t in s.exec(select(Transaction))}
        assert rows["mv"].tx_type == TxType.SELF_TRANSFER and rows["mv"].fee_base == 21_000
        assert rows["in1"].fiat_value_usd == 4_000.0
        assert sum(signed_delta(t) for t in rows.values()) == balances(s)["ETH"]
        # Second sync passes the cursors back, so nothing is re-read.
        run_sync(s, Settings(_env_file=None), clients={"ETH": chain}, prices=NoPrices(), specs=specs)
        assert chain.calls[-1][1] == {"mv"} and len(s.exec(select(Transaction)).all()) == 3
        # Removing an account purges that coin's data when it has no accounts left.
        run_sync(s, Settings(_env_file=None), clients={}, prices=NoPrices(), specs=[])
        assert not s.exec(select(Transaction)).all() and balances(s) == {}


def test_one_coin_failing_does_not_stop_others(engine):
    chain = FakeChain({ETH_A: AddressResult(5, [Movement("x", T0, 5)], ["x"])})
    specs = [KeySpec(ETH_A, None, "ETH"), KeySpec(XRP_A, None, "XRP")]
    with Session(engine) as s:
        st = run_sync(s, Settings(_env_file=None), clients={"ETH": chain, "XRP": Boom()}, prices=NoPrices(), specs=specs)
        assert st.status == "partial" and "XRP" in st.message
        assert sync_errors(s) == {"XRP": "network down"}
        assert balances(s)["ETH"] == 5
        st = run_sync(s, Settings(_env_file=None), clients={"ETH": Boom(), "XRP": Boom()}, prices=NoPrices(), specs=specs)
        assert st.status == "error"
        assert s.get(SyncState, Source.LEDGER).status == "error"


class BalanceOnly:
    def __init__(self, balance):
        self.balance = balance

    def fetch(self, address, known, progress=None):
        return AddressResult(self.balance, [], sorted(known), history=False, history_error="no key")


def test_balance_only_sync_is_ok_until_the_balance_changes(engine):
    specs = [KeySpec(ETH_A, None, "ETH")]
    chain = FakeChain({ETH_A: AddressResult(5, [Movement("x", T0, 5)], ["x"])})
    with Session(engine) as s:
        assert run_sync(s, Settings(_env_file=None), clients={"ETH": chain}, prices=NoPrices(), specs=specs).status == "ok"
        # Same balance, no history source: nothing to report.
        st = run_sync(s, Settings(_env_file=None), clients={"ETH": BalanceOnly(5)}, prices=NoPrices(), specs=specs)
        assert st.status == "ok" and sync_errors(s) == {}
        # The balance moved: the new balance is saved, and the coin says its transactions are missing.
        st = run_sync(s, Settings(_env_file=None), clients={"ETH": BalanceOnly(9)}, prices=NoPrices(), specs=specs)
        assert balances(s)["ETH"] == 9
        assert "transactions couldn't be read" in sync_errors(s)["ETH"]
        # A history sync later reads from the old cursor, so nothing is lost.
        chain.data[ETH_A] = AddressResult(9, [Movement("y", T0.replace(day=2), 4), Movement("x", T0, 5)], ["y"])
        run_sync(s, Settings(_env_file=None), clients={"ETH": chain}, prices=NoPrices(), specs=specs)
        assert chain.calls[-1][1] == {"x"} and sync_errors(s) == {}
        assert sum(signed_delta(t) for t in s.exec(select(Transaction))) == 9


# ---- prices -------------------------------------------------------------------


def test_candles_cache_a_window(engine):
    from app.services.prices import PriceService

    hits = []

    def h(req):
        hits.append(req.url.path)
        start = int(datetime.fromisoformat(req.url.params["start"]).timestamp())
        return httpx.Response(200, json=[[start + i * 3600, 1, 1, 1, 100.0 + i, 1] for i in range(300)][::-1])

    ps = PriceService(http=httpx.Client(transport=httpx.MockTransport(h)))
    with Session(engine) as s:
        p1 = ps.historical_usd(s, "SOL", T0)
        p2 = ps.historical_usd(s, "SOL", T0.replace(hour=15))
        assert p1 == 250.0 and p2 == 253.0  # 150 hours after the window start
        assert len(hits) == 1  # the second lookup came from the cache
        s.commit()
        assert len(s.exec(select(PriceCache)).all()) == 300


def test_btc_weekly_mempool_price_is_not_used(engine):
    """For old dates mempool.space answers with its nearest weekly price (Dec 21, 2020 came back as Dec 17's).
    Only an answer for the hour asked counts; otherwise the hourly Coinbase candle is used."""
    from app.services.esplora import EsploraClient
    from app.services.prices import PriceService

    asked = datetime(2020, 12, 21, 22, tzinfo=timezone.utc)
    week_before = int(datetime(2020, 12, 17, tzinfo=timezone.utc).timestamp())

    def mempool(req):
        return httpx.Response(200, json={"prices": [{"time": week_before, "USD": 21361.7}]})

    def candles(req):
        start = int(datetime.fromisoformat(req.url.params["start"]).timestamp())
        return httpx.Response(200, json=[[start + i * 3600, 1, 1, 1, 22000.0 + i, 1] for i in range(300)])

    ps = PriceService(client=EsploraClient("https://mempool.test/api", min_interval=0,
                                           transport=httpx.MockTransport(mempool)),
                      http=httpx.Client(transport=httpx.MockTransport(candles)))
    with Session(engine) as s:
        assert ps.historical_usd(s, "BTC", asked) == 22150.0  # the candle for that hour, not 21,361.70

    def hourly(req):
        return httpx.Response(200, json={"prices": [{"time": int(req.url.params["timestamp"]), "USD": 64000}]})

    ps = PriceService(client=EsploraClient("https://mempool.test/api", min_interval=0,
                                           transport=httpx.MockTransport(hourly)),
                      http=httpx.Client(transport=httpx.MockTransport(candles)))
    with Session(engine) as s:
        assert ps.historical_usd(s, "BTC", datetime(2024, 5, 1, 13, tzinfo=timezone.utc)) == 64000.0


def test_reprice_missing_fills_ledger_values(engine):
    """Ledger rows whose USD price was cleared (0.10.3 repair) get priced again at the next sync."""
    from app.services.utxo import reprice_missing

    class Px:
        def historical_usd(self, s, asset, ts):
            return 20_000.0

    with Session(engine) as s:
        s.add(Transaction(asset="BTC", tx_hash="r1", timestamp_utc=T0, source=Source.LEDGER,
                          tx_type=TxType.TRANSFER_IN, amount_base=50_000_000, fee_base=1_000, confirmed=True))
        s.commit()
        assert reprice_missing(s, Px(), "BTC") == 1
        row = s.exec(select(Transaction)).one()
        assert row.usd_price == 20_000.0 and row.fiat_value_usd == 10_000.0 and row.fee_usd == 0.2

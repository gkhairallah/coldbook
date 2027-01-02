"""Litecoin's backup source: when it takes over, its answers in Esplora's shape, and how few lookups it is sent."""
import time
from datetime import timedelta

import httpx
import pytest
from sqlmodel import Session, select

from app.models import Transaction, TxType, WalletAddress, utcnow
from app.services import litecoin
from app.services.esplora import EsploraClient
from app.services.litecoin import BlockCypherClient, LitecoinClient, LookupFailed, to_esplora
from app.services.sync import KeySpec, balances, default_client, run_sync, sync_errors
from app.services.utxo import AccountKey, signed_delta
from tests.test_chains import NoPrices
from tests.test_sync_and_api import ZPUB, _settings, engine  # noqa: F401

ACCT = AccountKey.from_string(ZPUB, "p2wpkh", "LTC")
R0, R1, C0 = ACCT.address(0, 0), ACCT.address(0, 1), ACCT.address(1, 0)
LTC = KeySpec(ZPUB, "p2wpkh", "LTC")


def _tx(h, height, ins, outs, fees):
    return {"hash": h * 64, "block_height": height, "fees": fees, "confirmed": "2026-12-04T13:52:04Z",
            "vin_sz": len(ins), "vout_sz": len(outs),
            "inputs": [{"addresses": [a], "output_value": v} for a, v in ins],
            "outputs": [{"addresses": [a], "value": v} for a, v in outs]}


TXS = [_tx("b", 200, [(R0, 100_000_000)], [("ltc1qshop", 30_000_000), (C0, 69_990_000)], 10_000),
       _tx("a", 100, [("ltc1qother", 100_002_000)], [(R0, 100_000_000)], 2_000)]


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(litecoin.time, "sleep", lambda s: None)


def backup(seen=None, fail=None):
    def h(req):
        parts = req.url.path.split("/main/")[1].split("/")
        if seen is not None:
            seen.append(parts[1])
        if fail:
            return httpx.Response(fail)
        addr = parts[1]
        mine = [t for t in TXS if any(addr in x["addresses"] for x in t["inputs"] + t["outputs"])]
        if parts[0] == "addrs" and parts[2] == "full":
            assert req.url.params["txlimit"] == "2000"
            return httpx.Response(200, json={"txs": mine})
        got = sum(o["value"] for t in TXS for o in t["outputs"] if addr in o["addresses"])
        spent = sum(i["output_value"] for t in TXS for i in t["inputs"] if addr in i["addresses"])
        return httpx.Response(200, json={"n_tx": len(mine), "total_received": got, "total_sent": spent,
                                         "unconfirmed_balance": 0, "unconfirmed_n_tx": 0})

    return BlockCypherClient(min_interval=0, transport=httpx.MockTransport(h))


def primary(age=0, lookup=502, seen=None):
    def h(req):
        if seen is not None:
            seen.append(req.url.path)
        if req.url.path == "/api/blocks":
            return httpx.Response(200, json=[{"timestamp": int(time.time()) - age - 600}, {"timestamp": int(time.time()) - age}])
        if lookup != 200:
            return httpx.Response(lookup)
        empty = {"tx_count": 0, "funded_txo_sum": 0, "spent_txo_sum": 0}
        return httpx.Response(200, json={"chain_stats": empty, "mempool_stats": empty})

    return EsploraClient(litecoin.PRIMARY, min_interval=0, transport=httpx.MockTransport(h))


def _sync(s, client, **kw):
    return run_sync(s, _settings(), specs=[LTC], prices=NoPrices(), clients={"LTC": client}, **kw)


@pytest.mark.parametrize("broken", [{"lookup": 502}, {"lookup": 403}, {"lookup": 200, "age": 3 * 86_400}])
def test_backup_takes_over_when_the_site_is_down_or_behind(engine, broken):  # noqa: F811
    with Session(engine) as s:
        st = _sync(s, LitecoinClient(primary(**broken), backup()))
        assert st.status == "ok", st.message
        rows = {t.tx_hash[0]: t for t in s.exec(select(Transaction))}
        assert (rows["a"].tx_type, rows["a"].amount_base) == (TxType.TRANSFER_IN, 100_000_000)
        assert (rows["b"].tx_type, rows["b"].amount_base, rows["b"].fee_base) == (TxType.TRANSFER_OUT, 30_000_000, 10_000)
        assert sum(signed_delta(t) for t in rows.values()) == balances(s)["LTC"] == 69_990_000


def test_backup_is_left_alone_while_the_site_works():
    seen = []
    c = LitecoinClient(primary(lookup=200), backup(seen))
    assert c.address_stats(R0)["chain_stats"]["tx_count"] == 0 and not c.scarce and seen == []


def test_once_switched_it_stays_switched():
    asked = []
    c = LitecoinClient(primary(seen=asked), backup())
    c.address_stats(R0)
    n = len(asked)
    c.address_stats(R1)
    assert c.scarce and len(asked) == n


def test_both_down_says_so_and_keeps_the_balance(engine):  # noqa: F811
    with Session(engine) as s:
        _sync(s, LitecoinClient(primary(), backup()))
        st = _sync(s, LitecoinClient(primary(), backup(fail=429)))
        assert st.status != "ok" and balances(s)["LTC"] == 69_990_000
        assert sync_errors(s)["LTC"] == ("HTTP 502 from litecoinspace.org, and the backup failed too: "
                                         "BlockCypher's free limit is used up for now")


def test_few_lookups_on_the_backup(engine):  # noqa: F811
    with Session(engine) as s:
        seen = []
        _sync(s, LitecoinClient(primary(), backup(seen)))
        first = set(seen)
        assert {ACCT.address(0, i) for i in range(6)} <= first  # everything up to the gap (5), once
        seen.clear()
        _sync(s, LitecoinClient(primary(), backup(seen)))
        # R0 is emptied (once a day); then the next three in line, and the change address that holds coins plus three.
        assert seen == [ACCT.address(0, i) for i in (1, 2, 3)] + [ACCT.address(1, i) for i in range(4)]
        seen.clear()
        _sync(s, LitecoinClient(primary(), backup(seen)), full_scan=True)
        assert set(seen) == first
        for row in s.exec(select(WalletAddress)):
            row.last_checked = utcnow() - timedelta(hours=25)
        s.commit()
        seen.clear()
        _sync(s, LitecoinClient(primary(), backup(seen)))
        assert set(seen) == first  # a day later, all of them again
        asked = []
        _sync(s, LitecoinClient(primary(lookup=200, seen=asked), backup()))
        assert sum("/address/" in p for p in asked) >= 10  # the usual source gets the full scan every time


def test_history_over_several_pages_that_split_a_block():
    txs = [_tx(h, height, [("x", 2)], [(R0, 1)], 1) for h, height in zip("123456", (9, 8, 8, 7, 7, 5))]

    def h(req):
        before, limit = int(req.url.params.get("before", 99)), int(req.url.params["limit"])
        left = [t for t in txs if t["block_height"] < before]
        return httpx.Response(200, json={"txs": left[:limit], "hasMore": len(left) > limit})

    c = BlockCypherClient(min_interval=0, transport=httpx.MockTransport(h))
    c.PAGE = 3
    assert [t["txid"][0] for t in c.address_txs(R0)] == list("123456")
    c.PAGE = 1  # more in one block than fit on a page: an error, never a history with a hole in it
    with pytest.raises(LookupFailed):
        c.address_txs(R0)


def test_translation():
    t = to_esplora(TXS[0])
    assert t["status"] == {"confirmed": True, "block_height": 200, "block_time": 1796392324}
    assert to_esplora({**TXS[0], "block_height": -1})["status"] == {"confirmed": False}
    with pytest.raises(LookupFailed):
        to_esplora({**TXS[0], "vout_sz": 300})


def test_litecoin_uses_it(engine):  # noqa: F811
    with Session(engine) as s:
        assert isinstance(default_client(s, "LTC", _settings()), LitecoinClient)

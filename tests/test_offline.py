"""No internet connection: a sync says so calmly, blames no coin, keeps what it had, and runs again when it's back."""
import json
import threading
import time
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app import scheduler
from app.models import Source, SyncState
from app.services import online as online_mod
from app.services import sync as sync_mod
from app.services.sync import KeySpec, run_sync
from app.services.utxo import kv_get, kv_set
from tests.test_chains import NoPrices
from tests.test_sync_and_api import ZPUB, _client, _settings, engine  # noqa: F401

REAL_CHECK = online_mod.check  # before the fixture in conftest replaces it
BTC, XRP = KeySpec(ZPUB, "p2wpkh", "BTC"), KeySpec("rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh", None, "XRP")


class Down:
    """A coin's client whose connection is gone."""

    def __init__(self):
        self.calls = 0

    def fetch(self, *a, **k):
        self.calls += 1
        raise httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known")


def test_offline_sync_asks_nobody_and_blames_nobody(engine, online, monkeypatch):  # noqa: F811
    online["up"] = False
    monkeypatch.setattr(sync_mod, "default_client", lambda *a: pytest.fail("nothing should be asked"))
    before = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with Session(engine) as s:
        s.add(SyncState(source=Source.LEDGER, status="ok", last_success=before))
        kv_set(s, "sync_errors", json.dumps({"COINBASE": "refused the key"}))
        kv_set(s, sync_mod.STREAKS, json.dumps({"COINBASE": {"count": 2, "since": None, "error": "refused the key"}}))
        s.commit()
        for _ in range(4):
            st = run_sync(s, _settings(), specs=[BTC, XRP], prices=NoPrices())
        assert (st.status, st.message) == ("offline", "No internet connection")
        assert st.last_success.replace(tzinfo=timezone.utc) == before
        assert sync_mod.sync_errors(s) == {"COINBASE": "refused the key"}  # as it was: still true, not counted again
        assert json.loads(kv_get(s, sync_mod.STREAKS))["COINBASE"]["count"] == 2
        assert sync_mod.failure_alerts(s) == []


def test_offline_keeps_coinbase_data(engine, online, monkeypatch):  # noqa: F811
    from app.services import accounts

    online["up"] = False
    monkeypatch.setattr(accounts, "coinbase_credentials", lambda *a: ("name", "key"))
    monkeypatch.setattr(sync_mod, "_purge_coinbase", lambda s: pytest.fail("offline isn't a removed key"))
    with Session(engine) as s:
        assert run_sync(s, _settings(), specs=[], prices=NoPrices()).status == "offline"


def test_connection_lost_during_a_sync(engine):  # noqa: F811
    answers = iter([True, False])  # there at the start, gone when XRP fails
    down, never = Down(), Down()
    with Session(engine) as s:
        kv_set(s, "sync_errors", json.dumps({"BTC": "old", "XRP": "old"}))
        st = run_sync(s, _settings(), specs=[BTC, XRP, KeySpec("0x" + "1" * 40, None, "ETH")], prices=NoPrices(),
                      clients={"BTC": _client(), "ETH": down, "XRP": never}, is_online=lambda: next(answers))
        assert st.status == "offline" and down.calls == 1 and never.calls == 0
        assert sync_mod.balances(s)["BTC"] > 0  # what was read before is kept
        assert sync_mod.sync_errors(s) == {"XRP": "old"}


def test_one_service_down_is_still_its_own_error_in_plain_words(engine):  # noqa: F811
    with Session(engine) as s:
        st = run_sync(s, _settings(), specs=[BTC, XRP], prices=NoPrices(), clients={"BTC": _client(), "XRP": Down()},
                      is_online=lambda: True)
        assert st.status == "partial" and "Errno" not in st.message
        assert sync_mod.sync_errors(s) == {"XRP": "Couldn't connect to the server"}


def test_reasons():
    req = httpx.Request("GET", "https://mempool.space/api/x")
    assert online_mod.reason(httpx.ConnectError("[Errno 8]", request=req)) == "Couldn't connect to mempool.space"
    assert online_mod.reason(httpx.ReadTimeout("", request=req)) == "mempool.space took too long to answer"
    assert online_mod.reason(httpx.ReadError("x", request=req)) == "The connection to mempool.space was lost"
    assert online_mod.reason(ValueError("Bad key")) == "Bad key" and online_mod.reason(KeyError()) == "KeyError"


def test_check(monkeypatch):
    monkeypatch.setattr(online_mod, "_answers", lambda u: u == "b")
    assert REAL_CHECK(["a", "b"]) and not REAL_CHECK(["a", "c"])
    monkeypatch.setattr(online_mod, "WAIT", 0.2)  # a name lookup that hangs doesn't hold the sync up
    hang = threading.Event()
    monkeypatch.setattr(online_mod, "_answers", lambda u: hang.wait(5))
    t = time.monotonic()
    assert not REAL_CHECK(["a", "b"]) and time.monotonic() - t < 2
    hang.set()


def test_your_own_node_counts_as_a_connection(engine):  # noqa: F811
    with Session(engine) as s:
        kv_set(s, "pref:indexer", "custom")
        urls = sync_mod._online_urls(s, _settings(ESPLORA_BASE_URL="http://umbrel.local:3006/api"), [BTC, XRP])
    assert len(urls) == 4 and urls[:2] == list(online_mod.PUBLIC)


class FakeScheduler:
    running = True

    def __init__(self):
        self.jobs = {}

    def add_job(self, fn, trigger, id, **kw):
        self.jobs[id] = kw

    def get_job(self, id):
        return self.jobs.get(id)

    def remove_job(self, id):
        del self.jobs[id]


def test_syncs_again_when_the_connection_is_back(engine, online, monkeypatch):  # noqa: F811
    fake, runs, status = FakeScheduler(), [], ["offline"]
    monkeypatch.setattr(scheduler, "scheduler", fake)
    monkeypatch.setattr(scheduler, "run_history_snapshot", lambda: None)

    def sync(s, settings, full_scan=False):
        runs.append(1)
        return SyncState(source=Source.LEDGER, status=status[0])

    monkeypatch.setattr(sync_mod, "run_sync", sync)
    scheduler.run_ledger_sync()
    job = fake.jobs[scheduler.ONLINE_RETRY]
    assert job["args"] == [0] and job["misfire_grace_time"] is None  # a laptop that slept past it still runs it
    online["up"] = False
    scheduler.run_online_retry(0)
    assert fake.jobs[scheduler.ONLINE_RETRY]["args"] == [1] and len(runs) == 1  # only looked, didn't sync
    online["up"], status[0] = True, "ok"
    scheduler.run_online_retry(1)
    assert len(runs) == 2 and scheduler.ONLINE_RETRY not in fake.jobs


def test_status_line(engine):  # noqa: F811
    from app.main import app

    c = TestClient(app, base_url="http://localhost:8787")
    with Session(engine) as s:
        s.add(SyncState(source=Source.LEDGER, status="offline", message="No internet connection",
                        last_success=datetime(2026, 12, 1, tzinfo=timezone.utc)))
        kv_set(s, sync_mod.STREAKS, json.dumps({"BTC": {"count": 5, "since": None, "error": "x"}}))
        s.commit()
    r = c.get("/ui/sync/status")
    assert "No internet connection" in r.text and "Sync failed" not in r.text and "in a row" not in r.text
    assert "waiting=1" in r.text and r.headers["HX-Trigger"] == "synced"
    assert "HX-Trigger" not in c.get("/ui/sync/status?waiting=1").headers  # nothing new: the page stays put

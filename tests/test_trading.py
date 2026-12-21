"""Phase 3 against a fake Coinbase: write keys, buys (maker + fallback), caps, stop switch, DCA, sends."""
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, select
from sqlmodel.pool import StaticPool

from app import db
from app.models import CoinbaseAccount, DcaPlan, SendRequest, TradeOrder, WalletAddress
from app.services import accounts as acc
from app.services import trading, transfers

H = {"X-Requested-With": "coldbook"}


def _pem():
    return ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption()).decode()


TRADE = ("organizations/o/apiKeys/trade0001", _pem())
XFER = ("organizations/o/apiKeys/xfer0002", _pem())
BOTH = ("organizations/o/apiKeys/both0003", _pem())
PERMS = {TRADE[0]: (True, False), XFER[0]: (False, True), BOTH[0]: (True, True)}


class FakeCoinbase:
    def __init__(self):
        self.orders = {}  # order_id -> dict
        self.posted = []
        self.sends = []
        self.bid, self.ask = "50000.00", "50010.00"
        self.fill_on_create = False
        self.reject_post_only = 0
        self.send_error = None
        self.send_fee = None
        self.lose_answers = 0  # requests Coinbase acts on, but whose answer never arrives
        self.unreachable = 0  # requests that never reach Coinbase
        self.converts = {}  # USD -> USDC conversions, by trade id
        self.convert_fee = "0"

    def _lost(self):
        if self.lose_answers:
            self.lose_answers -= 1
            raise httpx.ReadTimeout("answer lost")

    def __call__(self, req: httpx.Request):
        import base64

        tok = req.headers["authorization"].split()[1]
        kid = json.loads(base64.urlsafe_b64decode(tok.split(".")[0] + "=="))["kid"]
        path = req.url.path
        body = json.loads(req.content) if req.content else {}
        if self.unreachable and req.method == "POST":
            self.unreachable -= 1
            raise httpx.ConnectError("no route to Coinbase")
        if path.endswith("/key_permissions"):
            t, x = PERMS[kid]
            return httpx.Response(200, json={"can_view": True, "can_trade": t, "can_transfer": x,
                                             "portfolio_uuid": "p1", "portfolio_type": "DEFAULT"})
        if path.startswith("/api/v3/brokerage/products/"):
            return httpx.Response(200, json={"product_id": path.rsplit("/", 1)[1], "base_increment": "0.00000001",
                                             "quote_increment": "0.01", "price_increment": "0.01",
                                             "quote_min_size": "1", "base_min_size": "0.00000001"})
        if path.endswith("/best_bid_ask"):
            pid = req.url.params["product_ids"]
            return httpx.Response(200, json={"pricebooks": [{"product_id": pid, "bids": [{"price": self.bid, "size": "1"}],
                                                             "asks": [{"price": self.ask, "size": "1"}]}]})
        if path.endswith("/transaction_summary"):
            return httpx.Response(200, json={"fee_tier": {"maker_fee_rate": "0.004", "taker_fee_rate": "0.006"}})
        if path.endswith("/orders/preview"):
            cfg = body["order_configuration"]
            q = cfg.get("market_market_ioc", {}).get("quote_size") or "5"
            return httpx.Response(200, json={"order_total": q, "commission_total": "0.02", "errs": [], "warning": [],
                                             "quote_size": q, "base_size": "0.0001", "best_bid": self.bid,
                                             "best_ask": self.ask, "is_max": False, "preview_id": "pv1"})
        if path.endswith("/orders") and req.method == "POST":
            assert kid == TRADE[0], "orders must use the Trade key"
            dup = next((o for o in self.orders.values() if o.get("client_order_id") == body["client_order_id"]), None)
            if dup:  # Coinbase: a repeated client_order_id returns the existing order, never a second one
                self._lost()
                return httpx.Response(200, json={"success": True, "success_response": {"order_id": dup["order_id"]}})
            self.posted.append(body)
            cfg = body["order_configuration"]
            if "limit_limit_gtd" in cfg and self.reject_post_only:
                self.reject_post_only -= 1
                return httpx.Response(200, json={"success": False, "error_response": {
                    "new_order_failure_reason": "INVALID_LIMIT_PRICE_POST_ONLY", "message": "would cross"}})
            oid = f"o{len(self.posted)}"
            o = {"order_id": oid, "client_order_id": body["client_order_id"], "status": "OPEN", "filled_size": "0",
                 "filled_value": "0", "total_fees": "0", "cfg": cfg}
            if "market_market_ioc" in cfg or self.fill_on_create:
                q = float(cfg.get("market_market_ioc", {}).get("quote_size") or 0) or \
                    float(cfg["limit_limit_gtd"]["base_size"]) * float(cfg["limit_limit_gtd"]["limit_price"])
                o.update(status="FILLED", filled_value=f"{q * 0.994:.2f}", total_fees=f"{q * 0.006:.2f}",
                         filled_size=f"{q * 0.994 / 50010:.8f}")
            self.orders[oid] = o
            self._lost()
            return httpx.Response(200, json={"success": True, "success_response": {"order_id": oid}})
        if path.endswith("/orders/historical/batch"):
            pid = req.url.params["product_ids"]
            return httpx.Response(200, json={"orders": [
                {k: v for k, v in o.items() if k != "cfg"} | {"product_id": pid} for o in self.orders.values()]})
        if "/orders/historical/" in path:
            return httpx.Response(200, json={"order": self.orders[path.rsplit("/", 1)[1]]})
        if path.endswith("/orders/batch_cancel"):
            for oid in body["order_ids"]:
                if self.orders[oid]["status"] == "OPEN":
                    self.orders[oid]["status"] = "CANCELLED"
            return httpx.Response(200, json={"results": []})
        if path.endswith("/addresses"):
            assert kid == XFER[0]
            return httpx.Response(200, json={"data": {"id": "a1", "address": "bc1qcoinbasedeposit", "network": "bitcoin"}})
        if path.endswith("/transactions") and req.method == "POST":
            assert kid == XFER[0], "sends must use the Transfer key"
            if self.send_error:
                return httpx.Response(400, json={"errors": [{"id": "validation_error", "message": self.send_error}]})
            if not any(x["idem"] == body["idem"] for x in self.sends):  # Coinbase: same idem = same send
                self.sends.append(body)
            self._lost()
            net = {"transaction_fee": {"amount": self.send_fee, "currency": "BTC"}} if self.send_fee else {}
            return httpx.Response(201, json={"data": {"id": "t1", "status": "pending", "network": net}})
        if path.endswith("/transactions") and req.method == "GET":
            return httpx.Response(200, json={"data": [
                {"id": f"t{i + 1}", "type": "send", "status": "pending", "created_at": trading.utcnow().isoformat(),
                 "amount": {"amount": "-" + x["amount"], "currency": x["currency"]}, "to": {"address": x["to"]},
                 "network": {"hash": "cd" * 32}} for i, x in enumerate(self.sends)]})
        if "/transactions/" in path:
            return httpx.Response(200, json={"data": {"id": "t1", "status": "completed", "network": {"hash": "ab" * 32}}})
        if path == "/api/v3/brokerage/accounts":
            return httpx.Response(200, json={"accounts": [{"uuid": "u-usd", "currency": "USD"},
                                                          {"uuid": "u-usdc", "currency": "USDC"}], "has_next": False})
        if path.endswith("/convert/quote"):
            assert kid == TRADE[0], "conversions must use the Trade key"
            tid = f"cv{len(self.converts) + 1}"
            amt = body["amount"]
            self.converts[tid] = {"id": tid, "status": "TRADE_STATUS_CREATED", "body": body, "commits": 0,
                                  "amount": {"value": amt, "currency": "USDC"},
                                  "total": {"value": amt, "currency": "USD"},
                                  "total_fee": {"amount": {"value": self.convert_fee, "currency": "USD"}}}
            return httpx.Response(200, json={"trade": {k: v for k, v in self.converts[tid].items() if k != "body"}})
        if "/convert/trade/" in path:
            t = self.converts[path.rsplit("/", 1)[1]]
            if req.method == "POST":
                assert body == {"from_account": t["body"]["from_account"], "to_account": t["body"]["to_account"]}
                t["commits"] += 1
                t["status"] = "TRADE_STATUS_COMPLETED"
                self._lost()
            return httpx.Response(200, json={"trade": {k: v for k, v in t.items() if k != "body"}})
        return httpx.Response(404, json={"message": f"no route {path}"})


@pytest.fixture()
def cb(monkeypatch):
    monkeypatch.setattr("app.services.coinbase.time.sleep", lambda s: None)  # retries without waiting
    fake = FakeCoinbase()
    monkeypatch.setattr(trading, "_transport", httpx.MockTransport(fake))
    trading._products.clear()
    trading._fee_rate = None
    return fake


@pytest.fixture()
def client(monkeypatch, fake_keychain, cb):
    from app import main, scheduler

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    db.set_engine(eng)
    for name in ("start", "trigger_ledger_sync_async", "trigger_trade_tick_soon"):
        monkeypatch.setattr(scheduler, name, lambda *a: None)
    monkeypatch.setattr(scheduler, "reschedule", lambda *a: None)
    monkeypatch.setattr("app.api.routes._prices.current", lambda: {"BTC": 50000.0})
    monkeypatch.setattr("app.api.routes._prices.usd_of", lambda c: 50000.0 if c == "BTC" else 1.0)
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        c.engine = eng
        with Session(eng) as s:
            s.add(CoinbaseAccount(id="acc-btc", currency="BTC", balance="0.5"))
            s.add(CoinbaseAccount(id="acc-usd", currency="USD", balance="2500"))
            for i in range(4):  # Ledger BTC account: index 0-1 used, 2-3 fresh
                s.add(WalletAddress(address=f"1Ledger{i}", asset="BTC", account="acct1", script_type="p2pkh", chain=0,
                                    index=i, tx_count=1 if i < 2 else 0, funded_sat=1000 if i < 2 else 0))
            s.commit()
        assert c.get("/api/trading").json()["limits"]["enabled"] is False  # off on a new install
        assert c.post("/api/trading/enable", json={"acknowledged": True}, headers=H).status_code == 200
        yield c


def _save(client, role, key):
    return client.put(f"/api/settings/coinbase-keys/{role}", json={"key_name": key[0], "private_key": key[1]}, headers=H)


def test_write_keys_are_separate_domains(client, fake_keychain):
    r = _save(client, "trade", BOTH)
    assert r.status_code == 422 and "Transfer" in r.json()["detail"]
    assert _save(client, "trade", XFER).status_code == 422  # no Trade permission
    r = _save(client, "trade", TRADE)
    assert r.status_code == 200 and r.json()["permissions"] == "View + Trade"
    assert _save(client, "transfer", TRADE).status_code == 422  # same key reused for another job
    assert _save(client, "transfer", BOTH).status_code == 422  # has Trade too
    assert _save(client, "transfer", XFER).status_code == 200
    body = client.get("/api/trading").text
    assert TRADE[1] not in body and XFER[1] not in body and TRADE[0] not in body  # never returned
    assert client.delete("/api/settings/coinbase-keys/transfer", headers=H).json()["configured"] is False
    assert acc.write_credentials("transfer") is None and acc.write_credentials("trade") == (TRADE[0], TRADE[1].strip())


def test_maker_buy_then_market_fallback(client, cb):
    _save(client, "trade", TRADE)
    pv = client.post("/api/trading/preview", json={"asset": "BTC", "funding": "USD", "amount_usd": 5}, headers=H).json()
    assert pv["mode"] == "maker" and pv["price"] == 50000.0 and pv["fee_rate"] == 0.004
    o = client.post("/api/trading/confirm", json={"token": pv["token"]}, headers=H).json()
    assert o["status"] == "working"
    sent = cb.posted[-1]["order_configuration"]["limit_limit_gtd"]
    assert sent["post_only"] is True and sent["limit_price"] == "50000"
    assert float(sent["base_size"]) * 50000 * 1.004 <= 5  # coins + maker fee within the amount
    # token can't be replayed
    assert client.post("/api/trading/confirm", json={"token": pv["token"]}, headers=H).status_code == 422
    with Session(client.engine) as s:
        trading.tick(s)  # still inside the window
        assert s.get(TradeOrder, o["id"]).status == "working"
        later = trading.utcnow() + timedelta(minutes=11)
        trading.tick(s, now=later)
        trading.tick(s, now=later)  # the market order for the rest has filled
        row = s.get(TradeOrder, o["id"])
    assert cb.orders["o1"]["status"] == "CANCELLED"
    assert "market_market_ioc" in cb.posted[-1]["order_configuration"]
    assert row.status == "filled" and float(row.filled_base) > 0


def test_post_only_retry_and_reprice(client, cb):
    _save(client, "trade", TRADE)
    cb.reject_post_only = 1
    with Session(client.engine) as s:
        o = trading.place(s, "BTC", "USD", 20, "maker", "reprice")
        assert o.status == "working" and len(cb.posted) == 2  # rejected once, placed on retry
        cb.bid = "50100.00"
        trading.tick(s, now=trading.utcnow() + timedelta(minutes=11))
        assert "limit_limit_gtd" in cb.posted[-1]["order_configuration"]
        assert cb.posted[-1]["order_configuration"]["limit_limit_gtd"]["limit_price"] == "50100"


def test_caps_and_stop_switch(client, cb):
    _save(client, "trade", TRADE)
    client.put("/api/settings/trading", json={"max_order_usd": 50, "max_day_usd": 60, "maker_window_min": 10,
                                              "max_send_usd": 1000, "max_send_day_usd": 2000}, headers=H)
    r = client.post("/api/trading/preview", json={"asset": "BTC", "amount_usd": 51}, headers=H)
    assert r.status_code == 422 and "per-order" in r.json()["detail"]
    with Session(client.engine) as s:
        trading.place(s, "BTC", "USD", 50, "maker")
    r = client.post("/api/trading/preview", json={"asset": "BTC", "amount_usd": 20}, headers=H)
    assert r.status_code == 422 and "daily" in r.json()["detail"]
    assert client.post("/api/trading/stop", headers=H).json()["cancelled"] == 1
    assert cb.orders["o1"]["status"] == "CANCELLED"
    r = client.post("/api/trading/preview", json={"asset": "BTC", "amount_usd": 5}, headers=H)
    assert r.status_code == 422 and "stopped" in r.json()["detail"]
    client.post("/api/trading/resume", headers=H)


def test_dca_runs_once_and_skips_missed(client, cb):
    _save(client, "trade", TRADE)
    p = client.post("/api/dca", json={"asset": "BTC", "funding": "USDC", "amount_usd": 10, "frequency": "daily",
                                      "hour": 9, "minute": 0, "mode": "market"}, headers=H).json()
    assert p["next_run"]
    with Session(client.engine) as s:
        plan = s.get(DcaPlan, p["id"])
        due = plan.next_run.replace(tzinfo=timezone.utc)
        assert trading.run_due_plans(s, now=due + timedelta(minutes=1)) == 1
        assert cb.posted[-1]["product_id"] == "BTC-USDC"
        # same scheduled run again (e.g. restarted app) never buys twice
        plan.next_run = due
        s.add(plan)
        s.commit()
        trading.run_due_plans(s, now=due + timedelta(minutes=2))
        assert len(cb.posted) == 1
        # a run missed until the next day is skipped and noted
        plan = s.get(DcaPlan, p["id"])
        plan.next_run = due
        s.add(plan)
        s.commit()
        trading.run_due_plans(s, now=due + timedelta(days=1, hours=3))
        plan = s.get(DcaPlan, p["id"])
        assert plan.last_status.startswith("Missed") and len(cb.posted) == 1
        assert plan.next_run.replace(tzinfo=timezone.utc) > due + timedelta(days=1, hours=3)


def test_schedule_math():
    p = DcaPlan(frequency="monthly", day_of_month=15, hour=9, minute=30)
    after = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    nxt = trading.first_run(p, after)
    assert nxt.astimezone().day == 15 and nxt.astimezone().month == 1
    assert trading.advance(p, nxt, nxt).astimezone().month == 2
    w = DcaPlan(frequency="biweekly", weekday=0, hour=8)
    first = trading.first_run(w, after)
    assert first.astimezone().weekday() == 0
    assert (trading.advance(w, first, first) - first) in (timedelta(days=14), timedelta(days=14, hours=1),
                                                          timedelta(days=13, hours=23))


def test_receive_and_send_to_own_ledger(client, cb):
    _save(client, "transfer", XFER)
    r = client.post("/api/transfers/receive", json={"asset": "BTC"}, headers=H).json()
    assert r["address"] == "bc1qcoinbasedeposit"
    d = client.get("/api/transfers/destinations?asset=BTC").json()["destinations"]
    assert d[0]["address"] == "1Ledger2" and d[0]["account"] == "acct1"
    q = client.post("/api/transfers/preview", json={"asset": "BTC", "amount": "0.01", "account": "acct1"}, headers=H).json()
    assert q["address"] == "1Ledger2" and q["usd_value"] == 500.0
    assert client.post("/api/transfers/confirm", json={"token": q["token"]}, headers=H).status_code == 422  # box
    r = client.post("/api/transfers/confirm", json={"token": q["token"], "address_checked": True}, headers=H).json()
    assert r["status"] == "pending" and cb.sends[-1]["to"] == "1Ledger2" and cb.sends[-1]["idem"]
    assert r["network_hash"] is None and r["explorer"] is None  # not broadcast yet: nothing to link to
    # the next send goes to a fresh address, never one already used
    d = client.get("/api/transfers/destinations?asset=BTC").json()["destinations"]
    assert d[0]["address"] == "1Ledger3"
    with Session(client.engine) as s:
        transfers.tick_sends(s)
        sent = s.exec(select(SendRequest)).first()
        assert sent.status == "completed"
        assert transfers.send_view(sent)["explorer"] == "https://mempool.space/tx/" + "ab" * 32
    # limits
    q = client.post("/api/transfers/preview", json={"asset": "BTC", "amount": "1", "account": "acct1"}, headers=H)
    assert q.status_code == 422 and "per-send" in q.json()["detail"]
    q = client.post("/api/transfers/preview", json={"asset": "BTC", "amount": "0.01", "account": "nope"}, headers=H)
    assert q.status_code == 422


def test_exchange_limit_alerts(client, monkeypatch):
    monkeypatch.setattr("app.api.routes._has_coinbase", lambda: True)
    client.put("/api/settings/exchange-limits", json={"cash_usd": 1000, "crypto_usd": 30000}, headers=H)
    cb = client.get("/api/portfolio").json()["coinbase"]
    kinds = {a["kind"]: a for a in cb["alerts"]}
    assert kinds["cash"]["over"] == 1500
    assert "cash" in kinds and "crypto" not in kinds  # 0.5 BTC = $25k, under $30k
    client.put("/api/settings/exchange-limits", json={"cash_usd": 0, "crypto_usd": 20000}, headers=H)
    cb = client.get("/api/portfolio").json()["coinbase"]
    assert [a["kind"] for a in cb["alerts"]] == ["crypto"]


def test_fills_of_one_order_are_one_row(client):
    from datetime import datetime, timezone

    from app.models import CoinbaseTx

    with Session(client.engine) as s:
        t = datetime(2026, 12, 6, 4, 29, tzinfo=timezone.utc)
        for i, (amt, fee) in enumerate([("0.00011202", 0.02), ("0.00000004", 0.0), ("0.00000021", 0.0)]):
            s.add(CoinbaseTx(id=f"f{i}", account_id="acc-btc", currency="BTC", type="advanced_trade_fill",
                             status="completed", amount=amt, native_usd=float(amt) * 44310, created_at=t,
                             side="BUY", product_id="BTC-USD", order_id="ord1", fill_price=44310.0, commission=fee))
        s.add(CoinbaseTx(id="other", account_id="acc-btc", currency="BTC", type="buy", status="completed",
                         amount="0.001", native_usd=50.0, created_at=t))
        s.commit()
    items = client.get("/api/coinbase/purchases").json()["items"]
    grouped = next(i for i in items if i["id"] == "o:ord1")
    assert len(grouped["fills"]) == 3 and abs(grouped["amount"] - 0.00011227) < 1e-12
    assert grouped["price_usd"] == pytest.approx(44310.0) and grouped["fee_usd"] == pytest.approx(0.02)
    assert any(i["id"] == "other" for i in items) and len(items) == 2


def test_order_cash_leg_does_not_replace_the_coin(client):
    """Coinbase lists an Advanced Trade buy as a +BTC fill and a −USD fill with the same order id. Activity
    must show one BTC buy, not 'Bought −2,985 USD' (the USD leg sorted first and the amounts were summed)."""
    from datetime import datetime, timezone

    from app.models import CoinbaseTx

    t = datetime(2026, 12, 14, 17, 2, 53, tzinfo=timezone.utc)
    legs = [("a-usd", "USD", "-2985.0743093671", -2985.07), ("b-btc", "BTC", "0.06381979", 2985.07),
            ("c-usd", "USD", "-10.30", -10.30), ("d-btc", "BTC", "0.00021715", 10.30)]
    with Session(client.engine) as s:
        for i, (tid, cur, amt, usd) in enumerate(legs):
            s.add(CoinbaseTx(id=tid, account_id="acc-" + cur, currency=cur, type="advanced_trade_fill",
                             status="completed", amount=amt, native_usd=usd, created_at=t, side="BUY",
                             product_id="BTC-USD", order_id="ord9" if i < 2 else "ord8", fill_price=46773.49,
                             commission=14.93 if i < 2 else 0.09, portfolio="personal" if i < 2 else "primary"))
        s.commit()
    act = client.get("/api/coinbase/activity").json()
    assert len(act) == 2
    row = next(r for r in act if r["id"] == "b-btc")
    assert row["currency"] == "BTC" and row["amount"] == pytest.approx(0.06381979) and row["side"] == "BUY"
    assert row["usd"] == pytest.approx(2985.07) and row["fee_usd"] == pytest.approx(14.93) and row["fills"] == []
    assert next(r for r in act if r["id"] == "d-btc")["currency"] == "BTC"
    buys = client.get("/api/coinbase/purchases").json()
    assert {i["id"] for i in buys["items"]} == {"b-btc", "d-btc"}


def test_stop_server_warns_then_stops(client, monkeypatch):
    import app.api.server as srv
    from app.models import TradeOrder
    killed = []
    monkeypatch.setattr(srv.threading, "Timer", lambda t, fn: type("T", (), {"start": lambda self: killed.append(t)})())
    H = {"X-Requested-With": "coldbook"}
    assert client.get("/api/server").json()["warnings"] == []
    with Session(client.engine) as s:
        s.add(TradeOrder(client_order_id="x-open", asset="BTC", funding="USD", product_id="BTC-USD", amount_usd=5, status="working"))
        s.commit()
    r = client.post("/api/server/stop", json={}, headers=H)
    assert r.status_code == 409 and r.json()["detail"]["warnings"][0]["kind"] == "order"
    assert not killed
    r = client.post("/api/server/stop", json={"force": True}, headers=H)
    assert r.status_code == 200 and killed


def test_personal_coins_already_moved_into_primary_are_ready_to_send(client, cb):
    """After a Personal -> Primary move, Send says the coins are ready instead of asking for the move again,
    and no 'I moved them' box is needed for up to that amount. A send uses them up."""
    from datetime import timedelta

    from app.models import CoinbaseAccount, PortfolioMove, utcnow

    _save(client, "transfer", XFER)
    biz = client.post("/api/ownership/businesses", json={"name": "Acme LLC", "pct": 50}, headers=H).json()["id"]
    assert client.put("/api/ownership/accounts/coinbase", json={"include": True, "business": biz}, headers=H).status_code == 200
    with Session(client.engine) as s:
        bal = s.exec(select(CoinbaseAccount).where(CoinbaseAccount.currency == "BTC",
                                                    CoinbaseAccount.portfolio == "primary")).first()
        assert bal is not None and float(bal.balance) >= 0.02
        t = utcnow() - timedelta(minutes=5)
        s.add(PortfolioMove(idem="m1", source="personal", target="primary", currency="BTC", amount="0.02",
                            note="to send to my Ledger", created_at=t))
        s.add(PortfolioMove(idem="m2", source="personal", target="primary", currency="USD", amount="100",
                            note="cash", created_at=t))
        s.commit()
    d = client.get("/api/transfers/destinations?asset=BTC").json()
    assert d["moved_in"]["me"]["amount"] == pytest.approx(0.02) and biz not in d["moved_in"]

    def preview(amount):
        return client.post("/api/transfers/preview", json={"asset": "BTC", "amount": amount, "account": "acct1",
                                                           "entity": "me"}, headers=H).json()

    q = preview("0.05")  # more than was moved: the move step still applies
    assert q["needs_move_ack"] is True and q["move_covered"] is False
    q = preview("0.015")
    assert q["move_covered"] is True and q["moved_in"] == pytest.approx(0.02)
    r = client.post("/api/transfers/confirm", json={"token": q["token"], "address_checked": True}, headers=H)
    assert r.status_code == 200 and r.json()["entity"] == "me"
    # that send used them: the next Personal send asks for a move again
    assert client.get("/api/transfers/destinations?asset=BTC").json()["moved_in"] == {}
    assert preview("0.001")["move_covered"] is False


def test_send_stays_with_one_owner(client, cb):
    _save(client, "transfer", XFER)
    with Session(client.engine) as s:
        for i in range(3):
            s.add(WalletAddress(address=f"1Biz{i}", asset="BTC", account="acct2", script_type="p2pkh", chain=0, index=i))
        s.commit()
    biz = client.post("/api/ownership/businesses", json={"name": "Acme LLC", "pct": 50}, headers=H).json()["id"]
    for key in ("coinbase", "ledger:acct2"):  # Primary portfolio + one Ledger account are the business's
        assert client.put(f"/api/ownership/accounts/{key}", json={"include": True, "business": biz}, headers=H).status_code == 200
    d = client.get("/api/transfers/destinations?asset=BTC").json()
    assert d["primary_entity"] == biz and {e["id"] for e in d["entities"]} == {"me", biz, "other"}
    assert {x["account"]: x["entity"] for x in d["destinations"]} == {"acct1": "me", "acct2": biz}

    def preview(account, entity=None):
        return client.post("/api/transfers/preview", json={"asset": "BTC", "amount": "0.01", "account": account,
                                                           "entity": entity}, headers=H)

    # Primary's (business) coins can't go to the personal Ledger account
    r = preview("acct1")
    assert r.status_code == 422 and "one owner" in r.json()["detail"]
    q = preview("acct2").json()
    assert q["entity"] == biz and q["needs_move_ack"] is False
    # Personal coins: allowed to the personal account, but only after confirming they were moved into Primary
    q = preview("acct1", "me").json()
    assert q["needs_move_ack"] is True and q["entity_name"] == "Personal" and q["primary_name"] == "Acme LLC"
    r = client.post("/api/transfers/confirm", json={"token": q["token"], "address_checked": True}, headers=H)
    assert r.status_code == 422 and "Primary portfolio first" in r.json()["detail"]
    r = client.post("/api/transfers/confirm", json={"token": q["token"], "address_checked": True, "moved_checked": True},
                    headers=H)
    assert r.status_code == 200 and r.json()["entity"] == "me"
    assert preview("acct2", "me").status_code == 422
    # ownership changed between review and send: blocked
    q = preview("acct2").json()
    client.put("/api/ownership/accounts/ledger:acct2", json={"include": True, "business": None}, headers=H)
    r = client.post("/api/transfers/confirm", json={"token": q["token"], "address_checked": True}, headers=H)
    assert r.status_code == 422 and "one owner" in r.json()["detail"]
    # a Ledger account marked Not mine takes only coins held for someone else
    client.put("/api/ownership/accounts/ledger:acct2", json={"include": False}, headers=H)
    r = preview("acct2", "me")
    assert r.status_code == 422 and "Not mine" in r.json()["detail"]
    q = preview("acct2", "other").json()
    assert q["entity_name"] == "Not mine" and q["needs_move_ack"] is True
    r = client.post("/api/transfers/confirm", json={"token": q["token"], "address_checked": True, "moved_checked": True},
                    headers=H)
    assert r.status_code == 200 and r.json()["entity"] == "other"


def test_send_max_leaves_room_for_the_network_fee(client, cb):
    from app.services import accounts

    _save(client, "transfer", XFER)
    with Session(client.engine) as s:
        accounts.set_pref(s, "send_max", 100000.0)
        accounts.set_pref(s, "send_max_day", 1000000.0)
        s.commit()
    d = client.get("/api/transfers/destinations?asset=BTC").json()
    assert d["coinbase_balance"] == 0.5 and d["network_fee"] is None and d["max_send"] is None

    def send(amount):
        q = client.post("/api/transfers/preview", json={"asset": "BTC", "amount": amount, "account": "acct1",
                                                        "entity": "me"}, headers=H).json()
        r = client.post("/api/transfers/confirm", json={"token": q["token"], "address_checked": True,
                                                        "moved_checked": True}, headers=H)
        return q, r

    # Coinbase refuses the whole balance and says how much it needs; the app learns the fee from that
    cb.send_error = ("The selected account does not have enough funds to perform this transaction. You need "
                     "25,000.44 USD (0.50000882 BTC) to send the intended amount and cover network fees.")
    _, r = send("0.5")
    assert r.status_code == 502 and "enough funds" in r.json()["detail"]
    d = client.get("/api/transfers/destinations?asset=BTC").json()
    assert d["network_fee"] == pytest.approx(0.00000882) and d["network_fee_usd"] == pytest.approx(0.44)
    assert d["max_send"] == pytest.approx(0.5 - 0.00001103)  # fee x 1.25, rounded down to the satoshi
    q, _ = send("0.5")
    assert q["fee_short"] is True and q["max_send"] == d["max_send"] and q["network_fee"] == d["network_fee"]
    # a finished send updates the fee
    cb.send_error, cb.send_fee = None, "0.00000500"
    q, r = send(str(d["max_send"]))
    assert q["fee_short"] is False and r.status_code == 200
    assert client.get("/api/transfers/destinations?asset=BTC").json()["network_fee"] == pytest.approx(0.000005)


def test_master_switch_blocks_buys_sends_and_moves(client, fake_keychain):
    assert _save(client, "trade", TRADE).status_code == 200
    assert client.post("/api/trading/enable", json={}, headers=H).status_code == 400  # warning not ticked
    r = client.post("/api/trading/disable", headers=H)
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert client.get("/api/trading").json()["limits"]["enabled"] is False
    r = client.post("/api/trading/preview", json={"asset": "BTC", "amount_usd": 10}, headers=H)
    assert r.status_code == 422 and "off" in r.json()["detail"]
    r = client.post("/api/transfers/preview", json={"asset": "BTC", "amount": "0.001", "account": "acct1"}, headers=H)
    assert r.status_code == 422 and "off" in r.json()["detail"]
    assert client.post("/api/trading/enable", json={"acknowledged": True}, headers=H).json()["enabled"] is True


def test_buy_whose_answer_was_lost_is_found_not_stuck(client, cb):
    _save(client, "trade", TRADE)
    cb.lose_answers = 5  # Coinbase places the order, but no answer ever arrives (every retry too)
    with Session(client.engine) as s:
        o = trading.place(s, "BTC", "USD", 20, "market")
        assert o.status == "working" and "Checking again" in o.error
        assert len(cb.orders) == 1  # the retries reused the client_order_id: one order on Coinbase
        trading.tick(s)  # looks it up by client_order_id and follows it from there
        row = s.get(TradeOrder, o.id)
        assert row.status == "filled" and row.error is None and float(row.filled_base) > 0
        assert len(cb.orders) == 1  # never placed again


def test_buy_that_never_reached_coinbase_fails_after_a_while(client, cb):
    _save(client, "trade", TRADE)
    cb.unreachable = 5
    with Session(client.engine) as s:
        o = trading.place(s, "BTC", "USD", 20, "maker")
        assert o.status == "working" and not cb.orders
        assert trading.spent_today(s) == 20  # still counts toward the daily cap while unknown
        trading.tick(s)
        assert s.get(TradeOrder, o.id).status == "working"  # too early to be sure
        trading.tick(s, now=trading.utcnow() + timedelta(minutes=16))
        row = s.get(TradeOrder, o.id)
        assert row.status == "failed" and "never received" in row.error and not cb.orders
        assert trading.spent_today(s) == 0  # the cap is free again


def test_stop_finds_and_cancels_an_unconfirmed_buy(client, cb):
    _save(client, "trade", TRADE)
    cb.lose_answers = 5
    with Session(client.engine) as s:
        o = trading.place(s, "BTC", "USD", 20, "maker")
        assert trading.stop_all(s) == 1  # found by client_order_id, then cancelled
        row = s.get(TradeOrder, o.id)
        assert row.status == "cancelled" and cb.orders["o1"]["status"] == "CANCELLED"


def test_send_whose_answer_was_lost_is_found_not_stuck(client, cb):
    _save(client, "transfer", XFER)
    q = client.post("/api/transfers/preview", json={"asset": "BTC", "amount": "0.01", "account": "acct1"}, headers=H).json()
    cb.lose_answers = 5
    r = client.post("/api/transfers/confirm", json={"token": q["token"], "address_checked": True}, headers=H).json()
    assert r["status"] == "pending" and len(cb.sends) == 1  # the retries reused the idem: one send
    with Session(client.engine) as s:
        transfers.tick_sends(s)
        row = s.exec(select(SendRequest)).one()
        assert row.coinbase_tx_id == "t1" and row.error is None
        transfers.tick_sends(s)  # then followed like any other send
        assert s.exec(select(SendRequest)).one().status == "completed"
    assert len(cb.sends) == 1


def test_send_that_never_reached_coinbase_fails_after_a_while(client, cb):
    _save(client, "transfer", XFER)
    q = client.post("/api/transfers/preview", json={"asset": "BTC", "amount": "0.01", "account": "acct1"}, headers=H).json()
    cb.unreachable = 5
    r = client.post("/api/transfers/confirm", json={"token": q["token"], "address_checked": True}, headers=H).json()
    assert r["status"] == "pending" and not cb.sends
    with Session(client.engine) as s:
        transfers.tick_sends(s)
        assert s.exec(select(SendRequest)).one().status == "pending"  # too early to be sure
        row = s.exec(select(SendRequest)).one()
        row.created_at = trading.utcnow() - timedelta(minutes=16)
        s.add(row)
        s.commit()
        transfers.tick_sends(s)
        row = s.exec(select(SendRequest)).one()
        assert row.status == "failed" and "never received" in row.error
    assert not cb.sends


def test_buy_offers_stablecoins_but_send_does_not(client, cb):
    _save(client, "trade", TRADE)
    d = client.get("/api/trading").json()
    buy = {a["code"]: a for a in d["buy_assets"]}
    assert list(buy)[-2:] == ["USDC", "USDT"] and buy["USDC"]["funding"] == ["USD"]
    assert buy["USDT"]["funding"] == ["USD", "USDC"]
    assert "USDT" not in {a["code"] for a in d["assets"]}  # no Ledger wallet: not offered for receive/send
    assert client.get("/api/transfers/destinations?asset=USDT").status_code == 422


def test_tether_is_bought_on_its_order_book(client, cb):
    _save(client, "trade", TRADE)
    cb.bid, cb.ask = "0.9998", "0.9999"
    pv = client.post("/api/trading/preview", json={"asset": "USDT", "funding": "USD", "amount_usd": 20}, headers=H).json()
    assert pv["product_id"] == "USDT-USD" and pv["mode"] == "maker"
    o = client.post("/api/trading/confirm", json={"token": pv["token"]}, headers=H).json()
    assert o["status"] == "working" and o["asset"] == "USDT"
    sent = cb.posted[-1]
    assert sent["product_id"] == "USDT-USD" and sent["order_configuration"]["limit_limit_gtd"]["post_only"] is True
    with Session(client.engine) as s:
        assert trading.place(s, "USDT", "USDC", 5, "market").product_id == "USDT-USDC"


def test_usdc_is_a_conversion_from_usd(client, cb):
    _save(client, "trade", TRADE)
    r = client.post("/api/trading/preview", json={"asset": "USDC", "funding": "USDC", "amount_usd": 10}, headers=H)
    assert r.status_code == 422 and "US dollars" in r.json()["detail"]
    pv = client.post("/api/trading/preview", json={"asset": "USDC", "funding": "USD", "amount_usd": 100}, headers=H).json()
    assert pv["mode"] == "convert" and pv["est_coins"] == 100 and pv["fee"] == 0 and not pv["errors"]
    assert all(t["commits"] == 0 for t in cb.converts.values())  # a preview never converts
    o = client.post("/api/trading/confirm", json={"token": pv["token"]}, headers=H).json()
    assert o["status"] == "filled" and o["mode"] == "convert" and o["filled_base"] == 100 and o["fees"] == 0
    assert not cb.posted  # no order book order
    committed = [t for t in cb.converts.values() if t["commits"]]
    assert len(committed) == 1 and committed[0]["body"] == {"from_account": "u-usd", "to_account": "u-usdc",
                                                             "amount": "100"}
    assert client.get("/api/trading").json()["spent_today"] >= 100  # counts toward the daily limit


def test_usdc_conversion_with_a_fee_is_refused(client, cb):
    _save(client, "trade", TRADE)
    cb.convert_fee = "5"
    pv = client.post("/api/trading/preview", json={"asset": "USDC", "funding": "USD", "amount_usd": 100}, headers=H).json()
    assert pv["errors"]
    with Session(client.engine) as s:
        o = trading.place(s, "USDC", "USD", 100, "maker")
    assert o.status == "failed" and "nothing was converted" in o.error
    assert all(t["commits"] == 0 for t in cb.converts.values())


def test_usdc_conversion_whose_answer_was_lost_is_found_not_redone(client, cb):
    _save(client, "trade", TRADE)
    cb.lose_answers = 5  # every retry of the commit loses its answer too
    with Session(client.engine) as s:
        o = trading.place(s, "USDC", "USD", 50, "maker")
        assert o.status == "working"
        trading.tick(s)
        row = s.get(TradeOrder, o.id)
        assert row.status == "filled" and float(row.filled_base) == 50
    assert sum(t["commits"] for t in cb.converts.values()) >= 1
    assert len([t for t in cb.converts.values() if t["commits"]]) == 1  # one quote committed, never a second


def test_recurring_usdc_and_tether(client, cb):
    _save(client, "trade", TRADE)
    with Session(client.engine) as s:
        trading.validate_plan(s, {"asset": "USDT", "funding": "USDC", "amount_usd": 10, "frequency": "weekly"})
        trading.validate_plan(s, {"asset": "USDC", "funding": "USD", "amount_usd": 10, "frequency": "weekly"})
        with pytest.raises(trading.TradingError):
            trading.validate_plan(s, {"asset": "USDC", "funding": "USDC", "amount_usd": 10, "frequency": "weekly"})


def test_tether_counts_as_cash(client, monkeypatch):
    from app.api import routes
    from app.services import tax

    assert "USDT" in routes.CASH and "USDT" in tax.CASH
    with Session(client.engine) as s:
        s.add(CoinbaseAccount(id="acc-usdt", currency="USDT", balance="40"))
        s.commit()
    monkeypatch.setattr("app.api.routes._has_coinbase", lambda: True)
    cb = client.get("/api/portfolio").json()["coinbase"]
    assert {c["code"]: c["amount"] for c in cb["cash_detail"]}["USDT"] == 40
    assert cb["cash_usd"] == 2540  # $2,500 + 40 USDT at $1, and not in the crypto total
    assert cb["crypto_usd"] == 25000

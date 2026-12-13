"""Net worth history: daily snapshots, the one-time backfill, and the series the reports read."""
import itertools
import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from sqlmodel import Session, select

from app import db
from app.models import (CoinbaseAccount, CoinbaseTx, CopilotAccount, LedgerAccount, LedgerTx, ManualAccount,
                        ManualBalance, MetalItem, PriceCache, Property, PropertyEstimate, Setting, Snapshot, Source, Transaction, TxType,
                        WalletAddress)
from app.services import history
from tests.test_assets import H, client  # noqa: F401  (shared app fixture: BTC at $50,000, gold $2,400)

UTC = timezone.utc
BTC = 10**8


def _session() -> Session:
    return Session(db.get_engine())


def _everything(fake_keychain):
    """One of each kind of item net worth counts."""
    fake_keychain.items["COINBASE_API_KEY_NAME"] = "organizations/x/apiKeys/demo"
    with _session() as s:
        s.add(WalletAddress(address="bc1biz", asset="BTC", account="acct-biz", script_type="p2wpkh", chain=0, index=0,
                            funded_sat=2 * BTC))
        s.add(WalletAddress(address="bc1me", asset="BTC", account="acct-me", script_type="p2wpkh", chain=0, index=0,
                            funded_sat=BTC // 2))
        s.add(CoinbaseAccount(id="cb-usd", currency="USD", balance="1250.55"))
        s.add(CoinbaseAccount(id="cb-btc", currency="BTC", balance="0.25"))
        s.add(CoinbaseAccount(id="cb-doge", currency="DOGE", balance="100"))
        s.add(CoinbaseAccount(id="cb-p-btc", currency="BTC", portfolio="personal", balance="0.1"))
        s.add(Setting(key="plugin:copilot_money", value="1"))
        s.add(Setting(key="copilot_enabled", value="1"))
        s.add(CopilotAccount(id="chk", name="Checking", category="cash", balance=4200.10))
        s.add(CopilotAccount(id="card", name="Card", type="credit / credit card", category="credit", balance=900.0))
        s.add(CopilotAccount(id="off", name="Old account", category="cash", balance=50.0, hidden=True))
        s.add(ManualAccount(name="Pension", category="retirement", balance=100_000.0, as_of=date.today()))
        s.add(ManualAccount(name="Family loan", category="loan", balance=5_000.0, as_of=date.today()))
        s.add(ManualAccount(name="Not counted", category="cash", balance=7.0, as_of=date.today(), counted=False))
        s.add(Property(label="Home", override_value=400_000.0))
        s.add(MetalItem(metal="gold", product="Gold bar 1 oz", form="bar", quantity=2, weight=1.0, purity=0.9999))
        s.add(MetalItem(metal="platinum", product="Platinum coin", quantity=1, weight=1.0, purity=0.9995))  # no price
        s.add(LedgerAccount(id=1, name="Credit union checking", category="cash", opening_balance=1000.0))
        s.add(LedgerTx(account_id=1, date=date.today(), amount=-250.25, payee="Grocer", type="expense"))
        s.add(LedgerAccount(id=2, name="Store card", category="credit", opening_balance=300.0))
        s.add(LedgerAccount(id=3, name="Kept out", category="cash", opening_balance=9.0, counted=False))
        s.commit()


def test_snapshot_adds_up_to_net_worth_and_updates_the_day_in_place(client, fake_keychain):  # noqa: F811
    _everything(fake_keychain)
    r = client.post("/api/history/snapshot", headers=H)
    assert r.status_code == 200 and r.json()["taken"] is True, r.text
    nw = client.get("/api/networth").json()
    assert nw["net_worth_usd"] == pytest.approx(r.json()["net_worth_usd"], abs=0.05) and nw["net_worth_usd"] > 600_000
    with _session() as s:
        rows = {x.ref: x for x in s.exec(select(Snapshot)).all()}
        assert sum(x.value_usd for x in rows.values()) == pytest.approx(nw["net_worth_usd"], abs=0.05)
        for b in nw["breakdown"]:  # every category matches too, liabilities negative
            assert sum(x.value_usd for x in rows.values() if x.category == b["id"]) == pytest.approx(b["usd"], abs=0.05)
        assert set(rows) == {"ledger:acct-biz", "ledger:acct-me", "coinbase:USD", "coinbase:BTC", "coinbase:DOGE",
                             "coinbase:personal:BTC", "copilot:chk", "copilot:card", "manual:1", "manual:2",
                             "property:1", "metals:gold", "ledger_account:1", "ledger_account:2"}
        # (platinum has no price: skipped, not written as 0; the account kept out of net worth is not written)
        assert rows["ledger_account:1"].kind == "ledger" and rows["ledger_account:1"].value_usd == 749.75
        assert rows["ledger_account:2"].value_usd == -300.0 and rows["ledger_account:2"].category == "credit"
        btc = rows["ledger:acct-biz"]
        assert (btc.kind, btc.asset, btc.quantity, btc.price, btc.value_usd) == ("crypto", "BTC", 2.0, 50000.0, 100000.0)
        assert rows["manual:2"].value_usd == -5000.0 and rows["copilot:card"].value_usd == -900.0
        assert rows["metals:gold"].quantity == pytest.approx(1.9998) and rows["metals:gold"].price == 2400.0
        assert all(x.day == date.today() and not x.backfilled for x in rows.values())

    # The same day again: rows are updated in place, and what is gone since the morning is removed.
    client.put("/api/manual-accounts/1", json={"balance": 101_000}, headers=H)
    client.delete("/api/manual-accounts/2", headers=H)
    assert client.post("/api/history/snapshot", headers=H).status_code == 200
    with _session() as s:
        again = {x.ref: x for x in s.exec(select(Snapshot)).all()}
        assert len(again) == len(rows) - 1 and "manual:2" not in again
        assert again["manual:1"].value_usd == 101_000.0 and again["manual:1"].id == rows["manual:1"].id
    assert client.get("/api/networth").json()["net_worth_usd"] == pytest.approx(
        sum(x.value_usd for x in again.values()), abs=0.05)


def test_an_item_without_a_price_is_skipped_not_zeroed(client, fake_keychain, monkeypatch):  # noqa: F811
    _everything(fake_keychain)
    client.post("/api/history/snapshot", headers=H)
    monkeypatch.setattr("app.api.routes._prices.current", lambda: {})  # prices unavailable
    out = client.post("/api/history/snapshot", headers=H).json()
    assert out["unpriced"] >= 3
    with _session() as s:
        assert s.exec(select(Snapshot).where(Snapshot.ref == "ledger:acct-biz")).one().value_usd == 100000.0  # kept
        history.take_snapshot(s, day=date.today() + timedelta(days=1))  # a new day with no prices: no crypto row
        rows = s.exec(select(Snapshot).where(Snapshot.day == date.today() + timedelta(days=1))).all()
        assert rows and not any(r.ref.startswith("ledger:") or r.value_usd == 0 for r in rows)


def test_snapshot_waits_for_a_running_sync(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr("app.services.sync.sync_in_progress", lambda: True)
    assert client.post("/api/history/snapshot", headers=H).json()["taken"] is False


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------


class Closes:
    """Daily prices: $100 on the 1st of the month, $1 more each day; nothing for the days in `missing`."""

    def __init__(self, missing=()):
        self.missing, self.calls = set(missing), []

    def daily_closes(self, session, asset, days):
        self.calls.append((asset, len(days)))
        return {d: 99.0 + d.day for d in days if d not in self.missing}


_n = itertools.count(1)


def _tx(day: date, accounts: dict) -> Transaction:
    total = sum(accounts.values())
    return Transaction(asset="BTC", tx_hash=f"h{next(_n)}", timestamp_utc=datetime(day.year, day.month, day.day, 12, tzinfo=UTC),
                       source=Source.LEDGER, tx_type=TxType.TRANSFER_IN if total >= 0 else TxType.TRANSFER_OUT,
                       amount_base=abs(total), accounts=json.dumps(accounts))


def _past(s: Session):
    """Two Ledger accounts, a Coinbase portfolio, a manual account and a property, each with a dated past."""
    s.add(WalletAddress(address="bc1a", asset="BTC", account="a", script_type="p2wpkh", chain=0, index=0, funded_sat=3 * BTC))
    s.add(WalletAddress(address="bc1b", asset="BTC", account="b", script_type="p2wpkh", chain=0, index=0, funded_sat=BTC))
    s.add(WalletAddress(address="bc1c", asset="BTC", account="c", script_type="p2wpkh", chain=0, index=0, funded_sat=9 * BTC))
    s.add(_tx(date(2026, 6, 2), {"a": 5 * BTC}))
    s.add(_tx(date(2026, 6, 10), {"a": -2 * BTC, "b": 2 * BTC}))  # a move between your own accounts
    s.add(_tx(date(2026, 6, 20), {"b": -BTC}))
    s.add(_tx(date(2026, 6, 5), {"c": BTC}))  # account c holds 9 BTC but only 1 is explained: left out
    s.add(CoinbaseAccount(id="usd", currency="USD", balance="400"))
    s.add(CoinbaseAccount(id="btc", currency="BTC", balance="0"))
    for i, (cur, day, amt) in enumerate([("USD", 3, "1000"), ("USD", 8, "-600"), ("BTC", 8, "0.5"), ("BTC", 25, "-0.5")]):
        s.add(CoinbaseTx(id=f"c{i}", account_id=cur.lower(), currency=cur, type="x", amount=amt,
                         created_at=datetime(2026, 6, day, 15, tzinfo=UTC)))
    s.add(CoinbaseTx(id="pending", account_id="usd", currency="USD", type="x", amount="50", status="pending",
                     created_at=datetime(2026, 6, 9, tzinfo=UTC)))
    acct = ManualAccount(name="Pension", category="retirement", balance=120.0, as_of=date(2026, 6, 15))
    loan = ManualAccount(name="Loan", category="loan", balance=40.0, as_of=date(2026, 6, 4))
    s.add(acct)
    s.add(loan)
    s.flush()
    s.add(ManualBalance(account_id=acct.id, balance=100.0, as_of=date(2026, 6, 6)))
    s.add(ManualBalance(account_id=acct.id, balance=120.0, as_of=date(2026, 6, 15)))
    s.add(ManualBalance(account_id=loan.id, balance=40.0, as_of=date(2026, 6, 4)))
    home = Property(label="Home", rentcast_value=900.0, rentcast_at=datetime(2026, 6, 18, tzinfo=UTC))
    s.add(home)
    s.add(Property(label="No dates", override_value=500.0))
    s.flush()
    s.add(PropertyEstimate(property_id=home.id, source="Appraisal", value=800.0, as_of=datetime(2026, 6, 12, tzinfo=UTC)))
    s.commit()


def _on(s: Session, day: date) -> dict:
    return {r.ref: r for r in s.exec(select(Snapshot).where(Snapshot.day == day)).all()}


def test_backfill_rebuilds_the_past_from_transactions_and_balance_history(client):  # noqa: F811
    with _session() as s:
        _past(s)
        prices = Closes(missing={date(2026, 6, 11)})
        out = history.backfill(s, prices=prices, today_=date(2026, 7, 1), tz=UTC)
        assert out["ran"] and out["done"] and out["skipped"] == ["ledger:c"]
        assert (out["from"], out["to"]) == ("2026-06-02", "2026-06-30")
        assert all(r.backfilled for r in s.exec(select(Snapshot)).all())

        d2 = _on(s, date(2026, 6, 2))
        assert set(d2) == {"ledger:a"} and (d2["ledger:a"].quantity, d2["ledger:a"].price, d2["ledger:a"].value_usd) == (5.0, 101.0, 505.0)
        d8 = _on(s, date(2026, 6, 8))
        assert d8["coinbase:USD"].value_usd == 400.0 and d8["coinbase:BTC"].quantity == 0.5
        assert d8["manual:1"].value_usd == 100.0 and d8["manual:2"].value_usd == -40.0  # carried forward; a loan is negative
        d10 = _on(s, date(2026, 6, 10))
        assert d10["ledger:a"].quantity == 3.0 and d10["ledger:b"].quantity == 2.0
        d11 = _on(s, date(2026, 6, 11))  # no BTC price that day: coins skipped, the rest still there
        assert not any(r.asset == "BTC" for r in d11.values()) and d11["coinbase:USD"].value_usd == 400.0
        d30 = _on(s, date(2026, 6, 30))  # the last day lines up with today's balances
        assert d30["ledger:a"].quantity == 3.0 and d30["ledger:b"].quantity == 1.0
        assert "coinbase:BTC" not in d30  # sold on the 25th: nothing held, no row
        assert d30["manual:1"].value_usd == 120.0
        # Properties: dated estimates only, the latest carried forward; nothing before the first date.
        assert "property:1" not in d11 and _on(s, date(2026, 6, 12))["property:1"].value_usd == 800.0
        assert d30["property:1"].value_usd == 900.0 and "property:2" not in d30
        assert not any(r.ref == "ledger:c" for r in s.exec(select(Snapshot)).all())

        # Once only.
        n = len(s.exec(select(Snapshot)).all())
        assert history.backfill(s, prices=prices, today_=date(2026, 7, 1), tz=UTC)["ran"] is False
        assert not history.backfill_needed(s) and len(s.exec(select(Snapshot)).all()) == n


def test_backfill_stops_before_recorded_days_and_retries_missing_prices(client):  # noqa: F811
    class NoPrices:
        def daily_closes(self, session, asset, days):
            return {}

    with _session() as s:
        _past(s)
        s.add(Snapshot(day=date(2026, 6, 20), kind="crypto", ref="ledger:a", label="A", category="crypto",
                       quantity=3.0, price=7.0, value_usd=21.0))
        s.commit()
        out = history.backfill(s, prices=NoPrices(), today_=date(2026, 7, 1), tz=UTC)
        assert out["ran"] and not out["done"] and out["no_prices"] == ["BTC"] and history.backfill_needed(s)
        assert _on(s, date(2026, 6, 8))["manual:1"].value_usd == 100.0 and "ledger:a" not in _on(s, date(2026, 6, 8))
        out = history.backfill(s, prices=Closes(), today_=date(2026, 7, 1), tz=UTC)  # prices are back: the gaps fill in
        assert out["done"] and out["to"] == "2026-06-19"
        assert _on(s, date(2026, 6, 8))["ledger:a"].quantity == 5.0
        assert _on(s, date(2026, 6, 20))["ledger:a"].value_usd == 21.0 and not _on(s, date(2026, 6, 21))


def test_backfill_with_nothing_to_rebuild_waits(client):  # noqa: F811
    with _session() as s:
        assert history.backfill(s, prices=Closes(), tz=UTC)["ran"] is False
        assert history.backfill_needed(s)  # tried again after the first sync


def test_backfill_is_daily_for_400_days_then_weekly():
    days = history._backfill_days(date(2023, 1, 1), date(2026, 6, 30))
    recent = [d for d in days if d > date(2026, 6, 30) - timedelta(days=400)]
    older = [d for d in days if d not in recent]
    assert len(recent) == 400 and recent[-1] == date(2026, 6, 30)
    assert older[0] >= date(2023, 1, 1) and {(b - a).days for a, b in zip(older, older[1:])} == {7}
    assert (recent[0] - older[-1]).days == 7


def test_daily_closes_are_fetched_once_and_cached(client):  # noqa: F811
    from app.services.prices import PriceService

    calls = []

    def candles(req):
        calls.append(dict(req.url.params))
        start = datetime.fromisoformat(req.url.params["start"])
        return httpx.Response(200, json=[[int((start + timedelta(days=i)).timestamp()), 0, 0, 0, 1000.0 + i, 0]
                                         for i in range(5) if i != 2])  # the third day has no candle

    svc = PriceService(http=httpx.Client(transport=httpx.MockTransport(candles)))
    days = [date(2026, 6, 1) + timedelta(days=i) for i in range(5)]
    with _session() as s:
        s.add(PriceCache(asset="BTC", hour_utc=datetime(2026, 6, 3, 9, tzinfo=UTC), usd=555.0))  # an hourly price that day
        s.commit()
        got = svc.daily_closes(s, "BTC", days)
        assert got == {days[0]: 1000.0, days[1]: 1001.0, days[2]: 555.0, days[3]: 1003.0, days[4]: 1004.0}
        assert len(calls) == 1 and calls[0]["granularity"] == "86400"
        s.commit()
        assert svc.daily_closes(s, "BTC", [days[0], days[1], days[3]]) == {days[0]: 1000.0, days[1]: 1001.0, days[3]: 1003.0}
        assert len(calls) == 1  # all cached (at the hour each day closed)
        assert s.get(PriceCache, ("BTC", datetime(2026, 6, 2, tzinfo=UTC))).usd == 1000.0



def test_daily_closes_skip_candles_already_stored_outside_the_days_asked(client):  # noqa: F811
    """The candle request covers up to 300 days, past the last day asked. A close already stored there (from an
    earlier, longer request) must not be added again: that failed the whole snapshot with a UNIQUE error."""
    from app.services.prices import PriceService

    def candles(req):
        start = datetime.fromisoformat(req.url.params["start"])
        return httpx.Response(200, json=[[int((start + timedelta(days=i)).timestamp()), 0, 0, 0, 2000.0 + i, 0]
                                         for i in range(10)])

    svc = PriceService(http=httpx.Client(transport=httpx.MockTransport(candles)))
    with _session() as s:
        s.add(PriceCache(asset="BTC", hour_utc=datetime(2026, 6, 8, tzinfo=UTC), usd=1.0))  # beyond the days asked
        s.commit()
        got = svc.daily_closes(s, "BTC", [date(2026, 6, 1), date(2026, 6, 2)])
        assert got == {date(2026, 6, 1): 2000.0, date(2026, 6, 2): 2001.0}
        assert s.get(PriceCache, ("BTC", datetime(2026, 6, 8, tzinfo=UTC))).usd == 1.0

# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _series(s: Session):
    """Three snapshot days: the 1st and 5th backfilled, the 10th recorded. A card and a second wallet come later."""
    def add(day, kind, ref, value, category, backfilled, qty=None, price=None):
        s.add(Snapshot(day=date(2026, 6, day), kind=kind, ref=ref, label=ref, category=category, quantity=qty,
                       price=price, value_usd=value, backfilled=backfilled))

    for day, px, old in [(1, 100.0, True), (5, 110.0, True), (10, 120.0, False)]:
        add(day, "crypto", "ledger:biz", 10 * px, "crypto", old, 10.0, px)
        add(day, "manual", "manual:1", 500.0, "retirement", old)
        if day >= 5:
            add(day, "crypto", "coinbase:personal:BTC", 2 * px, "crypto", old, 2.0, px)
        if day == 10:
            add(day, "copilot", "copilot:card", -300.0, "credit", old)
            add(day, "metals", "metals:gold", 50.0, "metals", old, 0.02, 2500.0)
    s.commit()


def test_series_on_or_before_lookups_and_first_day(client):  # noqa: F811
    with _session() as s:
        _series(s)
    t = client.get("/api/history/series").json()
    assert t["group"] == "total" and t["days"] == ["2026-06-01", "2026-06-05", "2026-06-10"]
    assert t["backfilled"] == [True, True, False]
    assert (t["first_day"], t["first_live_day"], t["last_day"]) == ("2026-06-01", "2026-06-10", "2026-06-10")
    by = {x["id"]: x["values"] for x in t["series"]}
    assert by["net_worth"] == [1500.0, 1820.0, 1690.0] and by["assets"] == [1500.0, 1820.0, 1990.0]
    assert by["liabilities"] == [0.0, 0.0, 300.0]

    c = client.get("/api/history/series?group=category").json()
    cats = {x["id"]: x for x in c["series"]}
    assert cats["crypto"]["values"] == [1000.0, 1320.0, 1440.0] and cats["crypto"]["first_day"] == "2026-06-01"
    assert cats["credit"]["values"] == [None, None, -300.0] and cats["credit"]["first_day"] == "2026-06-10"
    assert cats["credit"]["liability"] is True and "property" not in cats

    i = client.get("/api/history/series?group=item&from=2026-06-05").json()
    assert i["days"] == ["2026-06-05", "2026-06-10"] and i["first_day"] == "2026-06-01"  # history starts before the period
    items = {x["ref"]: x for x in i["series"]}
    assert items["ledger:biz"]["first_day"] == "2026-06-01" and items["ledger:biz"]["values"] == [1100.0, 1200.0]
    assert items["copilot:card"]["values"] == [None, -300.0] and items["copilot:card"]["first_day"] == "2026-06-10"
    assert client.get("/api/history/series?to=2026-06-05").json()["days"] == ["2026-06-01", "2026-06-05"]
    assert client.get("/api/history/series?group=nope").status_code == 400

    one = client.get("/api/history/item", params={"kind": "crypto", "ref": "coinbase:personal:BTC"}).json()
    assert one["first_day"] == "2026-06-05" and [p["value_usd"] for p in one["points"]] == [220.0, 240.0]
    assert one["points"][0] == {"day": "2026-06-05", "quantity": 2.0, "price": 110.0, "value_usd": 220.0,
                                "full_value_usd": 220.0, "backfilled": True}
    assert client.get("/api/history/item", params={"kind": "crypto", "ref": "nope"}).status_code == 404

    # The latest snapshot on or before the day asked for.
    at = client.get("/api/history/at?day=2026-06-08").json()
    assert at["snapshot_day"] == "2026-06-05" and at["net_worth_usd"] == 1820.0 and at["backfilled"] is True
    assert at["categories"] == {"crypto": 1320.0, "retirement": 500.0} and len(at["items"]) == 3
    assert {x["ref"]: x["first_day"] for x in at["items"]}["coinbase:personal:BTC"] == "2026-06-05"
    assert client.get("/api/history/at?day=2026-06-10").json()["liabilities_usd"] == 300.0
    assert client.get("/api/history/at?day=2027-01-01").json()["snapshot_day"] == "2026-06-10"
    early = client.get("/api/history/at?day=2026-05-31").json()  # before history starts
    assert early["snapshot_day"] is None and early["net_worth_usd"] == 0.0 and early["items"] == []
    with _session() as s:
        gold = history.value_at(s, date(2026, 6, 7), kind="metals", ref="metals:gold")
        assert gold["items"] == [] and gold["first_day"] == "2026-06-10"  # not recorded yet, rather than worth 0


def test_views_scale_history_with_current_shares(client):  # noqa: F811
    with _session() as s:
        _series(s)
    biz = client.post("/api/ownership/businesses", json={"name": "Acme LLC", "pct": 50}, headers=H).json()["id"]
    for key, body in [("ledger:biz", {"include": True, "business": biz}),
                      ("coinbase:personal", {"include": True, "business": biz}),  # one setting for the whole portfolio
                      ("manual:1", {"include": False}), ("metals", {"include": False})]:
        assert client.put(f"/api/ownership/accounts/{key}", json=body, headers=H).status_code == 200

    def net(view):
        t = client.get(f"/api/history/series?view={view}").json()
        return next(x["values"] for x in t["series"] if x["id"] == "net_worth")

    assert net("all") == [1500.0, 1820.0, 1690.0]  # stored values are full values
    assert net("mine") == [500.0, 660.0, 420.0]  # half of the business's coins, no pension or gold, the card in full
    assert net(f"ent:{biz}") == [1000.0, 1320.0, 1440.0]  # the business's accounts at 100%
    me = client.get("/api/history/series?view=ent:me").json()
    assert me["days"] == ["2026-06-10"] and me["first_day"] == "2026-06-10"  # only the card is fully yours

    mine = client.get("/api/history/series?view=mine&group=item").json()
    assert {x["ref"] for x in mine["series"]} == {"ledger:biz", "coinbase:personal:BTC", "copilot:card"}
    assert next(x for x in mine["series"] if x["ref"] == "ledger:biz")["share_pct"] == 50.0
    one = client.get("/api/history/item", params={"kind": "crypto", "ref": "ledger:biz", "view": "mine"}).json()
    assert one["points"][-1]["value_usd"] == 600.0 and one["points"][-1]["full_value_usd"] == 1200.0
    assert client.get("/api/history/item", params={"kind": "manual", "ref": "manual:1", "view": "mine"}).status_code == 404
    at = client.get("/api/history/at?day=2026-06-10&view=mine").json()
    assert at["net_worth_usd"] == 420.0 and at["assets_usd"] == 720.0


def test_history_matches_net_worth_in_every_view(client, fake_keychain):  # noqa: F811
    _everything(fake_keychain)
    biz = client.post("/api/ownership/businesses", json={"name": "Acme LLC", "pct": 40}, headers=H).json()["id"]
    for key in ("ledger:acct-biz", "coinbase", "copilot:chk", "property:1", "metals", "ledger_account:1"):
        client.put(f"/api/ownership/accounts/{key}", json={"include": True, "business": biz}, headers=H)
    client.put("/api/ownership/accounts/manual:1", json={"include": False}, headers=H)
    client.put("/api/ownership/accounts/ledger_account:2", json={"include": False}, headers=H)
    client.post("/api/history/snapshot", headers=H)
    for view in ("all", "mine", f"ent:{biz}", "ent:me"):
        nw = client.get(f"/api/networth?view={view}").json()
        at = client.get(f"/api/history/at?day={date.today().isoformat()}&view={view}").json()
        assert at["net_worth_usd"] == pytest.approx(nw["net_worth_usd"], abs=0.05), view
        assert at["assets_usd"] == pytest.approx(nw["assets_usd"], abs=0.05), view
        assert at["liabilities_usd"] == pytest.approx(nw["liabilities_usd"], abs=0.05), view


# ---------------------------------------------------------------------------
# Scheduler and demo mode
# ---------------------------------------------------------------------------


def test_a_successful_sync_records_the_day(client, fake_keychain, monkeypatch):  # noqa: F811
    from app import scheduler
    from app.models import SyncState
    from app.services import sync

    _everything(fake_keychain)
    status = ["error"]
    monkeypatch.setattr(sync, "run_sync", lambda s, settings, full_scan=False: SyncState(source=Source.LEDGER, status=status[0]))
    with _session() as s:  # nothing to rebuild the past from in this test
        s.add(Setting(key=history.BACKFILL_KEY, value='{"done": true}'))
        s.commit()
    scheduler.run_ledger_sync()
    with _session() as s:
        assert not s.exec(select(Snapshot)).all()  # a failed sync records nothing
    status[0] = "ok"
    scheduler.run_ledger_sync()
    with _session() as s:
        assert len(s.exec(select(Snapshot).where(Snapshot.day == date.today())).all()) == 14


def test_demo_mode_reads_history_but_never_records(client, monkeypatch):  # noqa: F811
    from app import demo

    with _session() as s:
        _series(s)
    monkeypatch.setattr(demo, "ACTIVE", True)
    r = client.post("/api/history/snapshot", headers=H)
    assert r.status_code == 403 and r.json()["demo"] is True
    assert demo.blocked_reason("POST", "/api/history/snapshot")
    for path in ("/api/history/series", "/api/history/item", "/api/history/at", "/api/history"):
        assert demo.blocked_reason("GET", path) is None
    assert client.get("/api/history/series?group=category").status_code == 200
    assert client.get("/api/history/at?day=2026-06-10").json()["net_worth_usd"] == 1690.0
    with _session() as s:
        assert len(s.exec(select(Snapshot)).all()) == 10


def test_the_holdings_chart_endpoint_is_unchanged(client):  # noqa: F811
    with _session() as s:
        s.add(_tx(date(2026, 6, 2), {"a": 5 * BTC}))
        s.commit()
    assert client.get("/api/history").json() == {"BTC": [{"t": "2026-06-02T12:00:00+00:00", "v": 5.0}]}

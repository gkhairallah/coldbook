"""Performance: like-for-like change against earlier snapshots (app/services/performance.py)."""
import json
from datetime import date, datetime, timezone

import pytest
from sqlmodel import Session, select

from app import db
from app.models import Setting, Snapshot, Source, Transaction, TxType, WalletAddress
from app.services import performance as perf
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)

THEN, MID, NOW = date(2026, 5, 10), date(2026, 5, 20), date(2026, 6, 10)


def _session() -> Session:
    return Session(db.get_engine())


def _snap(s, day, ref, value, *, kind=None, category="cash", qty=None, price=None, backfilled=False, label=None):
    kind = kind or ("crypto" if ref.startswith(("ledger:", "coinbase:")) else ref.split(":")[0])
    s.add(Snapshot(day=day, kind=kind, ref=ref, label=label or ref, category=category, asset="BTC" if qty else "USD",
                   quantity=qty, price=price, value_usd=value, backfilled=backfilled))


def _history(s):
    """A rebuilt day (crypto and manual accounts only), then two recorded days with everything."""
    for day, back in ((THEN, True), (MID, False)):
        _snap(s, day, "ledger:a", 100.0, category="crypto", qty=1.0, price=100.0, backfilled=back, label="Cold Storage")
        _snap(s, day, "manual:1", 1000.0, category="retirement", backfilled=back, label="Pension")
        _snap(s, day, "manual:2", -400.0, category="loan", backfilled=back, label="Family loan")
        _snap(s, day, "manual:9", 50.0, backfilled=back, label="Old account")
    _snap(s, MID, "copilot:chk", 4000.0, label="Checking")
    _snap(s, NOW, "ledger:a", 180.0, category="crypto", qty=1.5, price=120.0, label="Cold Storage")
    _snap(s, NOW, "manual:1", 1100.0, category="retirement", label="Pension")
    _snap(s, NOW, "manual:2", -300.0, category="loan", label="Family loan")
    _snap(s, NOW, "copilot:chk", 5000.0, label="Checking")  # manual:9 is gone: closed
    s.commit()


def test_period_start_dates():
    end = date(2026, 3, 31)
    assert perf.period_start("1W", end) == date(2026, 3, 24)
    assert perf.period_start("1M", end) == date(2026, 2, 28)  # no Feb 31: the month's last day
    assert perf.period_start("3M", end) == date(2025, 12, 31)
    assert perf.period_start("YTD", end) == date(2025, 12, 31)  # the close of last year
    assert perf.period_start("YTD", date(2026, 1, 1)) == date(2025, 12, 31)
    assert perf.period_start("1Y", end) == date(2025, 3, 31)
    assert perf.period_start("1Y", date(2028, 2, 29)) == date(2027, 2, 28)
    assert perf.period_start("1M", date(2026, 1, 15)) == date(2025, 12, 15)
    assert perf.period_start("ALL", end, date(2024, 5, 1)) == date(2024, 5, 1)
    with pytest.raises(ValueError):
        perf.period_start("5Y", end)


def test_like_for_like_new_closed_coverage_and_crypto_effects(client):  # noqa: F811
    with _session() as s:
        _history(s)
        out = perf.performance(s, "all", "1m")
    assert out["enough"] and out["as_of"] == "2026-06-10" and out["period"] == "1M"
    assert out["first_day"] == "2026-05-10" and out["first_live_day"] == "2026-05-20"
    assert out["net_worth_usd"] == 5980.0  # everything held today, new items included
    assert [p["id"] for p in out["periods"]] == ["1W", "1M", "3M", "YTD", "1Y", "ALL"]
    d = out["detail"]
    assert d["start"] == d["then_day"] == "2026-05-10"
    # Then: 100 + 1000 - 400 + 50 = 750. Now, same items: 180 + 1100 - 300 + 0 = 980. Checking (new) is left out.
    assert (d["then_usd"], d["compared_now_usd"], d["change_usd"], d["now_usd"]) == (750.0, 980.0, 230.0, 5980.0)
    assert d["change_pct"] == pytest.approx(30.67)
    assert (d["new_count"], d["new_usd"], d["closed_count"]) == (1, 5000.0, 1)
    assert d["coverage_pct"] == pytest.approx((180 + 1100 + 300) / (180 + 1100 + 300 + 5000) * 100, abs=0.05)
    assert d["partial"] and d["rebuilt"] and not d["clipped"]  # the period starts on a rebuilt day

    items = {i["ref"]: i for c in d["categories"] for i in c["items"]}
    new = items["copilot:chk"]
    assert (new["status"], new["first_day"], new["then_usd"], new["change_usd"], new["now_usd"]) == \
        ("new", "2026-05-20", None, None, 5000.0)
    closed = items["manual:9"]
    assert (closed["status"], closed["now_usd"], closed["then_usd"], closed["change_usd"], closed["change_pct"]) == \
        ("closed", 0.0, 50.0, -50.0, -100.0)
    assert [i["ref"] for i in d["new"]] == ["copilot:chk"] and [i["ref"] for i in d["closed"]] == ["manual:9"]
    loan = items["manual:2"]  # a debt paid down is a gain; the % is against its size
    assert (loan["change_usd"], loan["change_pct"]) == (100.0, 25.0)

    btc = items["ledger:a"]  # 1 BTC at $100 -> 1.5 BTC at $120
    assert (btc["status"], btc["change_usd"], btc["change_pct"]) == ("held", 80.0, 80.0)
    assert btc["price_effect_usd"] == 20.0  # 1 x (120 - 100)
    assert btc["quantity_effect_usd"] == 60.0  # (1.5 - 1) x 120
    assert items["manual:1"]["price_effect_usd"] is None

    cats = {c["id"]: c for c in d["categories"]}
    assert (cats["crypto"]["price_effect_usd"], cats["crypto"]["quantity_effect_usd"], cats["crypto"]["unsplit_usd"]) == \
        (20.0, 60.0, 0.0)
    cash = cats["cash"]  # Checking is new, the old account closed: only the closed one is compared
    assert (cash["now_usd"], cash["compared_now_usd"], cash["then_usd"], cash["change_usd"]) == (5000.0, 0.0, 50.0, -50.0)
    assert (cash["new_count"], cash["new_usd"], cash["closed_count"]) == (1, 5000.0, 1)
    assert "price_effect_usd" not in cash
    assert sum(c["change_usd"] for c in cats.values()) == pytest.approx(d["change_usd"])

    assert [i["ref"] for i in d["gainers"]] == ["manual:1", "manual:2", "BTC"]
    coin = d["gainers"][2]  # crypto per coin, price only: 1 BTC held at the start x (120 - 100)
    assert (coin["kind"], coin["label"], coin["change_usd"], coin["change_pct"], coin["quantity_then"]) == \
        ("coin", coin["label"], 20.0, 20.0, 1.0)
    assert [i["ref"] for i in d["losers"]] == ["manual:9"]

    se = d["series"]
    assert se["days"] == ["2026-05-10", "2026-05-20", "2026-06-10"] and se["backfilled"] == [True, False, False]
    assert se["net_worth"] == [750.0, 4750.0, 5980.0]  # jumps when Checking starts being recorded
    assert se["like_for_like"] == [750.0, 750.0, 980.0]  # the comparison doesn't
    assert {c["id"]: c["values"] for c in se["categories"]}["cash"] == [50.0, 4050.0, 5000.0]


def test_then_is_the_snapshot_on_or_before_the_start_and_short_history_is_clipped(client):  # noqa: F811
    with _session() as s:
        _history(s)
        out = perf.performance(s, "all", "1W")
        by = {p["id"]: p for p in out["periods"]}
        # A week before Jun 10 is Jun 3: the latest snapshot on or before it is May 20, a recorded day.
        assert (by["1W"]["start"], by["1W"]["then_day"]) == ("2026-06-03", "2026-05-20")
        assert not by["1W"]["partial"] and by["1W"]["coverage_pct"] == 100.0 and by["1W"]["new_count"] == 0
        assert (by["1W"]["then_usd"], by["1W"]["change_usd"]) == (4750.0, 1230.0)  # the closed account counts: -50
        # A year ago there was nothing: measured from the first snapshot instead, and flagged.
        assert (by["1Y"]["start"], by["1Y"]["then_day"]) == ("2025-06-10", "2026-05-10")
        assert by["1Y"]["clipped"] and by["1Y"]["partial"] and by["1Y"]["change_usd"] == 230.0
        assert (by["ALL"]["start"], by["ALL"]["clipped"], by["ALL"]["rebuilt"]) == ("2026-05-10", False, True)
        # YTD compares with the last snapshot of the year before.
        _snap(s, date(2025, 12, 28), "manual:1", 900.0, category="retirement", backfilled=True)
        _snap(s, date(2026, 1, 2), "manual:1", 950.0, category="retirement", backfilled=True)
        s.commit()
        ytd = {p["id"]: p for p in perf.performance(s, "all", "YTD")["periods"]}["YTD"]
        assert (ytd["start"], ytd["then_day"], ytd["then_usd"], ytd["change_usd"]) == ("2025-12-31", "2025-12-28", 900.0, 380.0)
        # 200 from the pension, +180 from Cold Storage: its rebuilt history starts in May, so it held nothing then
        assert ytd["new_count"] == 2 and ytd["partial"]  # the loan and Checking; Cold Storage is compared from zero
        with pytest.raises(ValueError):
            perf.performance(s, "all", "2Y")


def test_views_scale_and_filter_like_the_history_series(client):  # noqa: F811
    with _session() as s:
        _history(s)
        s.add(Setting(key="own:businesses", value=json.dumps([{"id": "b1", "name": "Acme LLC", "pct": 50.0}])))
        s.add(Setting(key="own:acct:ledger:a", value=json.dumps({"include": True, "business": "b1"})))
        s.add(Setting(key="own:acct:manual:1", value=json.dumps({"include": False, "business": None})))
        s.commit()
        mine = perf.performance(s, "mine", "1M")["detail"]
        items = {i["ref"]: i for c in mine["categories"] for i in c["items"]}
        assert "manual:1" not in items  # not mine
        btc = items["ledger:a"]  # half of everything
        assert (btc["share_pct"], btc["then_usd"], btc["now_usd"], btc["change_usd"]) == (50.0, 50.0, 90.0, 40.0)
        assert (btc["price_effect_usd"], btc["quantity_effect_usd"]) == (10.0, 30.0)
        assert (mine["then_usd"], mine["compared_now_usd"], mine["change_usd"]) == (-300.0, -210.0, 90.0)
        assert mine["series"]["net_worth"] == [-300.0, 3700.0, 4790.0]

        ent = perf.performance(s, "ent:b1", "1M")  # the business alone, its account in full
        assert ent["net_worth_usd"] == 180.0 and ent["detail"]["change_usd"] == 80.0
        assert [c["id"] for c in ent["detail"]["categories"]] == ["crypto"]
        assert perf.performance(s, "all", "1M")["detail"]["change_usd"] == 230.0


def test_fewer_than_two_snapshot_days_is_not_enough(client):  # noqa: F811
    with _session() as s:
        out = perf.performance(s, "all", "1M")
        assert out["enough"] is False and out["periods"] == [] and out["detail"] is None and out["as_of"] is None
        _snap(s, NOW, "manual:1", 1100.0, category="retirement")
        s.commit()
        out = perf.performance(s, "all", "1M")
        assert out["enough"] is False and out["net_worth_usd"] == 1100.0 and out["snapshot_days"] == 1


def test_api_and_page(client):  # noqa: F811
    r = client.get("/api/performance")
    assert r.status_code == 200 and r.json()["enough"] is False
    assert r.json()["entities"] == [{"id": "me", "name": "Personal"}]
    with _session() as s:
        _history(s)
    r = client.get("/api/performance", params={"period": "all", "view": "all"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["period"] == "ALL" and len(body["periods"]) == 6 and body["detail"]["id"] == "ALL"
    assert {"now_usd", "then_usd", "change_usd", "change_pct", "coverage_pct", "partial"} <= set(body["periods"][0])
    assert {"categories", "gainers", "losers", "new", "closed", "series"} <= set(body["detail"])
    assert client.get("/api/performance", params={"view": "mine"}).json()["view"] == "mine"
    assert client.get("/api/performance", params={"period": "2Y"}).status_code == 400

    page = client.get("/performance")
    assert page.status_code == 200 and "Performance · Coldbook" in page.text and "performance.js" in page.text
    assert 'href="/performance"' in client.get("/").text


def test_coins_moved_to_a_new_wallet_net_out(client):  # noqa: F811
    """A wallet rebuilt from its own transactions has a row from the first day it held coins. Coins moved from an
    old wallet (closed) to a new one mid-period: the new wallet is compared from zero, so the move nets out and
    only the price move remains. A new item without rebuilt history (Copilot) is still left out."""
    with _session() as s:
        _snap(s, THEN, "ledger:old", 1000.0, category="crypto", qty=10.0, price=100.0, backfilled=True)
        _snap(s, MID, "ledger:old", 1100.0, category="crypto", qty=10.0, price=110.0, backfilled=True)
        _snap(s, MID, "copilot:chk", 500.0)
        _snap(s, NOW, "ledger:new", 1180.0, category="crypto", qty=9.8, price=120.0 + 0.4 / 9.8, backfilled=True)
        _snap(s, NOW, "copilot:chk", 500.0)
        s.commit()
        d = perf.performance(s, "all", "1M")["detail"]
    items = {i["ref"]: i for c in d["categories"] for i in c["items"]}
    new = items["ledger:new"]
    assert (new["status"], new["from_zero"], new["then_usd"], new["change_usd"]) == ("held", True, 0.0, 1180.0)
    assert (new["price_effect_usd"], new["quantity_effect_usd"], new["change_pct"]) == (0.0, 1180.0, None)
    assert items["ledger:old"]["status"] == "closed" and items["ledger:old"]["change_usd"] == -1000.0
    assert items["copilot:chk"]["status"] == "new" and not items["copilot:chk"]["from_zero"]
    assert (d["then_usd"], d["compared_now_usd"], d["change_usd"]) == (1000.0, 1180.0, 180.0)
    assert d["series"]["like_for_like"] == [1000.0, 1100.0, 1180.0]
    assert new["moved"] and items["ledger:old"]["moved"] and not items["copilot:chk"]["moved"]
    # The move between wallets is neither a gain nor a drop: BTC shows once, the price on the 10 coins held then.
    assert d["losers"] == [] and len(d["gainers"]) == 1
    coin = d["gainers"][0]
    assert (coin["label"], coin["wallets"], coin["quantity_then"]) == ("BTC, all wallets", 2, 10.0)
    assert coin["change_usd"] == pytest.approx(10 * (0.4 / 9.8 + 20), abs=0.01)


def _wallets(s, first_coins: date):
    """An emptied account and a new one whose first row was recorded live, with the self-transfer between them."""
    coin = 100_000_000
    s.add(WalletAddress(address="old0", account="old", chain=0, index=0, tx_count=2, funded_sat=10 * coin, spent_sat=10 * coin))
    s.add(WalletAddress(address="new0", account="new", chain=0, index=0, tx_count=1, funded_sat=10 * coin - 1000))
    s.add(Transaction(tx_hash="a" * 64, asset="BTC", source=Source.LEDGER, tx_type=TxType.TRANSFER_IN, amount_base=10 * coin,
                      timestamp_utc=datetime(2026, 1, 5, 18, tzinfo=timezone.utc), accounts=json.dumps({"old": 10 * coin})))
    s.add(Transaction(tx_hash="b" * 64, asset="BTC", source=Source.LEDGER, tx_type=TxType.SELF_TRANSFER,
                      amount_base=10 * coin - 1000, fee_base=1000,
                      timestamp_utc=datetime(first_coins.year, first_coins.month, first_coins.day, 18, tzinfo=timezone.utc),
                      accounts=json.dumps({"old": -10 * coin, "new": 10 * coin - 1000})))
    _snap(s, THEN, "ledger:old", 1000.0, category="crypto", qty=10.0, price=100.0)
    _snap(s, NOW, "ledger:new", 1000.0, category="crypto", qty=9.99999, price=100.0)
    s.commit()


def test_coins_moved_to_a_wallet_added_later_are_not_a_loss(client):  # noqa: F811
    """The new wallet's first row was recorded live, so only its transactions show that it held nothing before."""
    with _session() as s:
        _wallets(s, date(2026, 6, 9))
        d = perf.performance(s, "all", "1M")["detail"]
    items = {i["ref"]: i for c in d["categories"] for i in c["items"]}
    assert items["ledger:new"]["from_zero"] and items["ledger:new"]["status"] == "held"
    assert (d["change_usd"], d["new_count"], d["closed_count"]) == (0.0, 0, 1)
    assert d["series"]["like_for_like"] == [1000.0, 1000.0] and d["losers"] == []


def test_a_new_wallet_funded_from_outside_is_still_left_out(client):  # noqa: F811
    """Coins received from someone else aren't a gain, so the wallet counts from its first day."""
    with _session() as s:
        _wallets(s, date(2026, 6, 9))
        move = s.exec(select(Transaction).where(Transaction.tx_type == TxType.SELF_TRANSFER)).one()
        move.tx_type, move.accounts = TxType.TRANSFER_IN, json.dumps({"new": 999_999_000})
        s.add(move)
        s.commit()
        d = perf.performance(s, "all", "1M")["detail"]
    assert [i["ref"] for i in d["new"]] == ["ledger:new"]


def test_a_wallet_with_coins_before_the_period_is_still_left_out(client):  # noqa: F811
    """Added to Coldbook late, but it already held coins on the "then" day: what it was worth then isn't recorded."""
    with _session() as s:
        _wallets(s, date(2026, 3, 1))
        d = perf.performance(s, "all", "1M")["detail"]
    items = {i["ref"]: i for c in d["categories"] for i in c["items"]}
    assert items["ledger:new"]["status"] == "new" and not items["ledger:new"]["from_zero"]


def test_a_tiny_starting_value_shows_no_percentage(client):  # noqa: F811
    """A change of thousands on a start of a few cents is not a meaningful percentage."""
    assert perf._pct(5_000.0, 1.0) is None
    assert perf._pct(-400.0, 1_000.0) == -40.0
    assert perf._pct(-50.0, 50.0) == -100.0  # closed: down to zero is still -100%
    assert perf._pct(5.0, 1000.0) == 0.5


def test_leave_an_account_out_and_put_it_back(client):  # noqa: F811
    with _session() as s:
        _history(s)
    r = client.put("/api/performance/left-out", json={"ref": "manual:9", "left_out": True}, headers=H)
    assert r.status_code == 200 and r.json()["left_out"] == ["manual:9"]
    out = client.get("/api/performance?period=1M", headers=H).json()
    d = out["detail"]
    assert [i["ref"] for i in out["left_out"]] == ["manual:9"] and out["left_out"][0]["last_usd"] == 50.0
    assert "manual:9" not in {i["ref"] for c in d["categories"] for i in c["items"]}
    assert (d["then_usd"], d["change_usd"], d["closed_count"]) == (700.0, 280.0, 0)  # the -50 is gone
    assert d["series"]["like_for_like"] == [700.0, 700.0, 980.0]
    assert out["net_worth_usd"] == 5980.0 and d["series"]["net_worth"] == [750.0, 4750.0, 5980.0]  # still counted
    assert client.put("/api/performance/left-out", json={"ref": "manual:9", "left_out": False}, headers=H).json() == {"left_out": []}
    assert client.get("/api/performance?period=1M", headers=H).json()["detail"]["change_usd"] == 230.0
    assert client.put("/api/performance/left-out", json={"ref": "nope"}, headers=H).status_code == 400

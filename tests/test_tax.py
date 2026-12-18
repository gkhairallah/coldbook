"""Cost basis engine, tax-year reports, CSV imports and the tax API."""
import io
import zipfile
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, select
from sqlmodel.pool import StaticPool

from app import db
from app.models import CoinbaseTx, ManualBasis, Source, TaxImport, Transaction, TxType
from app.services.tax import Election, build_engine, form_box, is_long
from app.services.tax_import import parse, save
from app.services.tax_report import export_zip, report

H = {"X-Requested-With": "coldbook"}
n = 0


def ts(y, m, d, h=18):
    return datetime(y, m, d, h, 0, tzinfo=timezone.utc)


def cb(s, cur, typ, amount, usd, when, **kw):
    global n
    n += 1
    s.add(CoinbaseTx(id=f"t{n}", account_id=f"acct-{cur}", currency=cur, type=typ, amount=str(amount), native_usd=usd,
                     created_at=when, **kw))


def ledger(s, asset, typ, base, when, h, fee=0):
    s.add(Transaction(asset=asset, tx_hash=h, timestamp_utc=when, source=Source.LEDGER, tx_type=typ, amount_base=base,
                      fee_base=fee))


@pytest.fixture()
def s():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    db.set_engine(eng)
    with Session(eng) as session:
        yield session


def test_round_trip_keeps_basis_and_dates(s):
    # Buy 1 BTC for $10k, send to Ledger (fee 0.0001 BTC), send back two years later, sell for $60k.
    cb(s, "BTC", "buy", "1", 10_000, ts(2021, 1, 5))
    cb(s, "BTC", "send", "-1", -10_000, ts(2021, 1, 6), network_hash="aa11", network_fee="0.0001", network_fee_currency="BTC")
    ledger(s, "BTC", TxType.TRANSFER_IN, 99_990_000, ts(2021, 1, 6, 19), "aa11")
    ledger(s, "BTC", TxType.TRANSFER_OUT, 50_000_000, ts(2023, 3, 1), "bb22", fee=10_000)
    cb(s, "BTC", "send", "0.5", 12_000, ts(2023, 3, 1, 19), network_hash="bb22")
    cb(s, "BTC", "sell", "-0.5", -30_000, ts(2025, 6, 1))
    cb(s, "USD", "sell", "30000", 30_000, ts(2025, 6, 1))
    s.commit()

    e = build_engine(s).run()
    assert not [i for i in e.issues if i["kind"] != "review"]
    assert len(e.pair) == 2
    [d] = e.disposals
    assert d["qty"] == Decimal("0.5") and d["proceeds"] == 30_000
    assert d["acquired"] == ts(2021, 1, 5)  # purchase date survives two transfers
    # 0.5 of the 0.9999 that arrived, plus both network fees' cost folded in: never a loss of basis
    assert 5_000 < d["cost"] < 5_011
    held = sum(l.qty for l in e.holdings())
    assert held == Decimal("0.4998")  # 1 - 0.0001 fee - 0.5 sent - 0.0001 fee - 0.5 sold... minus fees, on Ledger
    rep = report(s, 2025)
    assert rep["summary"]["long"]["rows"] == 1 and rep["summary"]["complete"]
    assert rep["disposals"][0]["box"] == "K"  # Coinbase 1099-DA, basis not reported (bought before 2026)


def test_fifo_then_hifo_standing_order_is_not_retroactive(s):
    cb(s, "ETH", "buy", "1", 1_000, ts(2024, 1, 2))
    cb(s, "ETH", "buy", "1", 3_000, ts(2024, 2, 2))
    cb(s, "ETH", "buy", "1", 2_000, ts(2024, 3, 2))
    cb(s, "ETH", "sell", "-1", -2_500, ts(2025, 1, 10))  # FIFO -> the $1,000 lot
    cb(s, "ETH", "sell", "-1", -2_500, ts(2025, 6, 10))  # HIFO recorded in April -> the $3,000 lot
    s.commit()
    e = build_engine(s)
    e.elections = [Election("HIFO", ts(2025, 4, 1), ts(2025, 4, 1))]
    e.run()
    assert [d["cost"] for d in e.disposals] == [1_000, 3_000]
    assert [d["method"] for d in e.disposals] == ["FIFO", "HIFO"]
    # An order recorded after a sale doesn't change it, even if dated earlier
    e2 = build_engine(s)
    e2.elections = [Election("HIFO", ts(2024, 12, 1), ts(2025, 7, 1))]
    e2.run()
    assert [d["method"] for d in e2.disposals] == ["FIFO", "FIFO"]


def test_untraceable_deposit_is_flagged_then_filled_by_your_entry(s):
    ledger(s, "BTC", TxType.TRANSFER_IN, 200_000_000, ts(2017, 7, 11), "cc33")  # e.g. withdrawn from GDAX
    ledger(s, "BTC", TxType.TRANSFER_OUT, 200_000_000, ts(2025, 10, 18), "dd44", fee=5_000)
    cb(s, "BTC", "send", "2", 200_000, ts(2025, 10, 18, 19), network_hash="dd44")
    cb(s, "BTC", "sell", "-2", -210_000, ts(2025, 10, 18, 20))
    s.commit()
    rep = report(s, 2025)
    assert not rep["summary"]["complete"] and rep["summary"]["long"]["missing_rows"] == 1
    assert rep["disposals"][0]["gain"] is None
    # The same sale for 2025 is already long-term even before we know the real purchase date
    assert rep["disposals"][0]["term"] == "Long"

    s.add(ManualBasis(event_key="ledger:BTC:cc33", qty="2", acquired_on=ts(2017, 7, 1, 12), cost_usd=5_200, note="GDAX"))
    s.commit()
    rep = report(s, 2025)
    assert rep["summary"]["complete"]
    d = rep["disposals"][0]
    assert d["acquired"] == "2017-07-01" and "Basis from your records" in d["flags"]
    assert d["gain"] == pytest.approx(210_000 - 5_200 - 0.0, abs=20)  # fee units' basis folded in


def test_rewards_are_income_with_basis_and_migration_carries_basis(s):
    cb(s, "ADA", "staking_reward", "2", 1.0, ts(2024, 5, 1))
    cb(s, "ADA", "interest", "1", 0.6, ts(2024, 6, 1))
    cb(s, "ADA", "staking_transfer", "-3", -1.6, ts(2024, 7, 1))
    cb(s, "MATIC", "buy", "100", 150, ts(2021, 11, 28))
    cb(s, "MATIC", "asset_migration", "-100", -30, ts(2025, 10, 17, 15))
    cb(s, "POL", "asset_migration", "100", 30, ts(2025, 10, 17, 15, ))
    s.commit()
    rep = report(s, 2024)
    assert rep["summary"]["income"] == 1.6 and len(rep["income"]) == 2
    e = build_engine(s).run()
    pol = [l for l in e.holdings() if l.asset == "POL"]
    assert len(pol) == 1 and pol[0].cost == 150 and pol[0].acquired == ts(2021, 11, 28)
    assert not e.disposals


def test_coins_sent_outside_come_back_with_their_basis(s):
    # LTC bought, sent to a wallet this app doesn't track, later returned and sold
    cb(s, "LTC", "buy", "10", 2_000, ts(2018, 1, 9))
    cb(s, "LTC", "send", "-10", -2_000, ts(2018, 1, 10), network_hash="ee55", network_fee="0.001", network_fee_currency="LTC")
    cb(s, "LTC", "send", "9.999", 900, ts(2025, 10, 17), network_hash="ff66")
    cb(s, "LTC", "sell", "-9.999", -880, ts(2025, 10, 17, 20))
    s.commit()
    rep = report(s, 2025)
    [d] = rep["disposals"]
    assert d["cost"] == pytest.approx(2_000, abs=0.5) and "Traced through a wallet outside this app" in d["flags"]
    assert d["gain"] < 0 and d["term"] == "Long"


def test_pro_history_import_and_amount_time_matching(s):
    # USD -> Pro, BTC bought on Pro, withdrawn to Ledger (Ledger sees a hash, Pro statement doesn't)
    ledger(s, "BTC", TxType.TRANSFER_IN, 99_950_000, ts(2017, 7, 11, 20), "1111")
    s.commit()
    fills = ("portfolio,trade id,product,side,created at,size,size unit,price,fee,total,price/fee/total unit\n"
             "default,501,BTC-USD,BUY,2017-07-10T15:00:00.000Z,1.0,BTC,2500.00,7.50,-2507.50,USD\n")
    acct = ("portfolio,type,time,amount,balance,amount/balance unit,transfer id,trade id,order id\n"
            "default,withdrawal,2017-07-11T19:30:00.000Z,-1.0,0,BTC,tr-9,,\n")
    kind, items, _ = parse(fills, "fills.csv", s)
    assert kind == "Coinbase Pro fills" and items[0].usd == 2507.5
    save(s, items)
    kind, items, _ = parse(acct, "account.csv", s)
    assert kind == "Coinbase Pro account statement"
    save(s, items)
    assert save(s, parse(fills, "fills.csv", s)[1]) == 0  # importing twice adds nothing
    e = build_engine(s).run()
    assert not [i for i in e.issues if i["kind"] == "basis_needed"]
    [lot] = e.holdings()
    assert lot.wallet == "Ledger" and lot.cost == pytest.approx(2507.5) and lot.acquired == ts(2017, 7, 10, 15)


def test_coinbase_history_csv_skips_rows_already_synced(s):
    cb(s, "BTC", "buy", "0.5", 10_000, ts(2024, 1, 2))
    s.commit()
    text = ("You can use this transaction report to inform your likely tax obligations.\n\n"
            "Transactions\nUser,x\n"
            "ID,Timestamp,Transaction Type,Asset,Quantity Transacted,Price Currency,Price at Transaction,Subtotal,"
            "Total (inclusive of fees and/or spread),Fees and/or Spread,Notes\n"
            "zz1,2024-01-02 18:00:30 UTC,Buy,BTC,0.5,USD,$20000.00,$9900.00,$10000.00,$100.00,\n"
            "zz2,2024-02-02 18:00:00 UTC,Advanced Trade Buy,ETH,1,USD,$2300,$2300,$2305,$5,\n"
            "zz3,2024-03-02 18:00:00 UTC,Staking Income,SOL,0.1,USD,$120,$12,$12,$0,\n")
    kind, items, skipped = parse(text, "cb.csv", s)
    assert kind == "Coinbase transaction history" and skipped == 1
    assert [(i.kind, i.asset, i.usd) for i in items] == [("BUY", "ETH", 2305.0), ("INCOME", "SOL", 12.0)]


def test_holding_period_and_boxes():
    from datetime import date
    assert not is_long(date(2024, 3, 1), date(2025, 3, 1))  # exactly one year is still short-term
    assert is_long(date(2024, 3, 1), date(2025, 3, 2))
    assert form_box("Coinbase", 2020, True, False) == "F"
    assert form_box("Coinbase", 2025, False, False) == "H"
    assert form_box("Coinbase", 2026, True, True) == "J"
    assert form_box("Ledger", 2026, False, False) == "I"


def test_export_zip_contents(s):
    cb(s, "BTC", "buy", "1", 10_000, ts(2024, 1, 2))
    cb(s, "BTC", "sell", "-0.25", -20_000, ts(2025, 2, 2))
    s.commit()
    rep = report(s, 2025)
    rep["needs_input"] = []
    z = zipfile.ZipFile(io.BytesIO(export_zip(rep, "<html></html>")))
    names = {p.split("/", 1)[1] for p in z.namelist()}
    assert {"form8949_2025.csv", "schedule_d_summary_2025.csv", "income_2025.csv", "holdings_2025-12-31.csv",
            "transfers_2025.csv", "report_2025.html", "README.txt"} <= names
    rows = z.read("crypto-tax-2025/form8949_2025.csv").decode().splitlines()
    assert rows[1].startswith("K,0.25 BTC,2024-01-02,2025-02-02,20000.00,2500.00,,,17500.00,Long")


@pytest.fixture()
def client(monkeypatch, s):
    from app import main, scheduler

    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr("app.api.routes._prices.usd_of", lambda c: {"BTC": 100_000.0}.get(c))
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        yield c


def test_tax_api(client, s):
    cb(s, "BTC", "buy", "1", 10_000, ts(2024, 1, 2))
    ledger(s, "BTC", TxType.TRANSFER_IN, 50_000_000, ts(2019, 1, 1), "9999")
    ledger(s, "BTC", TxType.TRANSFER_OUT, 50_000_000, ts(2025, 1, 1), "8888")
    cb(s, "BTC", "send", "0.5", 40_000, ts(2025, 1, 1, 19), network_hash="8888")
    cb(s, "BTC", "sell", "-1.5", -150_000, ts(2025, 3, 3))
    s.commit()
    assert client.get("/tax").status_code == 200
    r = client.get("/api/tax/report/2025").json()
    assert 2025 in r["years"] and r["summary"]["long"]["missing_rows"] == 1
    [need] = [x for x in r["needs_input"] if x["kind"] == "basis_needed"]
    assert need["key"] == "ledger:BTC:9999" and need["years"] == [2025]

    # writes need the app header (CSRF guard)
    body = {"event_key": need["key"], "qty": "0.5", "acquired_on": "2018-12-20", "cost_usd": 2000}
    assert client.post("/api/tax/basis", json=body).status_code == 403
    entry_id = client.post("/api/tax/basis", json=body, headers=H).json()["id"]
    r = client.get("/api/tax/report/2025").json()
    assert r["summary"]["complete"]
    # an entry can be edited in place
    edited = {**body, "cost_usd": 2500, "note": "Statement Dec 2018"}
    assert client.put(f"/api/tax/basis/{entry_id}", json=edited).status_code == 403
    assert client.put(f"/api/tax/basis/{entry_id}", json=edited, headers=H).status_code == 200
    [card] = [x for x in client.get("/api/tax/report/2025").json()["needs_input"] if x["key"] == need["key"]]
    assert card["kind"] == "resolved" and card["entries"][0]["cost_usd"] == 2500
    assert client.put("/api/tax/basis/9999", json=edited, headers=H).status_code == 404

    m = client.post("/api/tax/method", json={"method": "HIFO"}, headers=H).json()
    assert m["current"] == "HIFO" and len(m["history"]) == 1

    imp = client.post("/api/tax/import", headers=H, json={"file_name": "own.csv",
                      "text": "date,asset,type,quantity,usd\n2019-05-01,ETH,BUY,2,400\n"}).json()
    assert imp["added"] == 1 and client.get("/api/tax/imports").json()[0]["rows"] == 1
    assert client.get("/api/tax/imports").json()[0]["has_original"]
    dl = client.get("/api/tax/imports/download", params={"name": "own.csv"})
    assert dl.status_code == 200 and dl.text == "date,asset,type,quantity,usd\n2019-05-01,ETH,BUY,2,400\n"
    assert 'filename="own.csv"' in dl.headers["content-disposition"]
    assert client.get("/api/tax/imports/download", params={"name": "nope.csv"}).status_code == 404
    bad = client.post("/api/tax/import", headers=H, json={"file_name": "x.csv", "text": "a,b\n1,2\n"})
    assert bad.status_code == 422

    page = client.get("/tax/report/2025")
    assert page.status_code == 200 and "Form 8949" in page.text
    z = client.get("/api/tax/export/2025")
    assert z.status_code == 200 and z.headers["content-type"] == "application/zip"
    now = client.get("/api/tax/holdings").json()
    assert {a["asset"] for a in now["by_asset"]} == {"ETH"}


def test_statement_from_another_login_is_its_own_wallet_and_feeds_the_ledger(s):
    # The API login has unrelated activity; the CSV is from a second login that bought BTC and sent it to the Ledger.
    cb(s, "ETH", "buy", "1", 300, ts(2017, 5, 23))
    ledger(s, "BTC", TxType.TRANSFER_IN, 1_000_000, ts(2017, 7, 11, 8), "l1")        # 0.01 arrives (0.00066 fee)
    ledger(s, "BTC", TxType.TRANSFER_IN, 557_186_970, ts(2017, 7, 11, 21), "l2")
    s.commit()
    text = ("ID,Timestamp,Transaction Type,Asset,Quantity Transacted,Spot Price Currency,Spot Price at Transaction,Subtotal,"
            "Total (inclusive of fees and/or spread),Fees and/or Spread,Notes\n"
            "a1,2017-05-01T02:45:38Z,Buy,BTC,2.0,USD,2400,4900,5000,100,Bought 2 BTC for 5000 USD\n"
            "a2,2017-06-10T02:45:38Z,Buy,BTC,3.6,USD,2700,9700,10000,300,Bought 3.6 BTC for 10000 USD\n"
            "a3,2017-07-11T07:49:10Z,Send,BTC,0.01066083,USD,2400,,,,Sent 0.01066083 BTC to 12DWpAHQ\n"
            "a4,2017-07-11T20:19:48Z,Send,BTC,5.57253156,USD,2400,,,,Sent 5.57253156 BTC to 12DWpAHQ\n"
            "a5,2017-10-15T19:11:39Z,Send,BTC,0.01,USD,5000,,,,Sent 0.01 BTC to Jane Doe\n")
    kind, items, skipped = parse(text, "stmt2017.csv", s)
    assert skipped == 0 and {i.wallet for i in items} == {"Coinbase (2nd login)"}
    save(s, items)
    assert save(s, parse(text, "stmt2017.csv", s)[1]) == 0  # re-dropping the same file replaces it
    e = build_engine(s).run()
    led = [l for l in e.holdings() if l.wallet == "Ledger"]
    assert round(sum(l.qty for l in led), 8) == Decimal("5.58186970") and all(l.cost for l in led)
    assert not [i for i in e.issues if i["kind"] == "basis_needed"]
    [rv] = [i for i in e.issues if i["kind"] == "review"]
    assert "Jane Doe" in rv["detail"]


def test_each_extra_login_gets_its_own_wallet(s):
    cb(s, "ETH", "buy", "1", 300, ts(2017, 5, 23))
    s.commit()
    body = ("ID,Timestamp,Transaction Type,Asset,Quantity Transacted,Spot Price Currency,Spot Price at Transaction,Subtotal,"
            "Total (inclusive of fees and/or spread),Fees and/or Spread,Notes\n"
            "{i},2017-06-10T02:45:38Z,Buy,BTC,1.0,USD,2700,2650,2700,50,Bought\n")
    a = "Transactions\nUser,Alice Example,aaa111\n" + body.format(i="x1")
    b = "Transactions\nUser,Bob Example,bbb222\n" + body.format(i="y1")
    wa = {i.wallet for i in parse(a, "a2017.csv", s)[1]}
    wb = {i.wallet for i in parse(b, "b2017.csv", s)[1]}
    wa2 = {i.wallet for i in parse(a, "a2018.csv", s)[1]}
    assert wa == wa2 == {"Coinbase (2nd login)"} and wb == {"Coinbase (3rd login)"}


def test_selling_exactly_half_a_lot_keeps_the_other_half(s):
    cb(s, "LTC", "buy", "8", 800, ts(2020, 1, 1))
    cb(s, "LTC", "sell", "-4", -500, ts(2020, 2, 1))
    cb(s, "LTC", "sell", "-4", -600, ts(2020, 3, 1))
    s.commit()
    e = build_engine(s).run()
    assert [d["cost"] for d in e.disposals] == [400, 400] and not e.issues


def test_separate_books_per_owner(client, s):
    """Primary portfolio = the business, Personal portfolio = me; a sale only uses its owner's lots, coins moved
    between Ledger accounts of different owners carry their basis, and reports filter by owner."""
    import json as _json

    from app.models import WalletAddress
    from app.services import ownership as own

    biz = own.save_business(s, "Acme LLC", 50)["id"]
    own.set_account(s, "coinbase", True, biz)
    own.set_account(s, "ledger:L-biz", True, biz)  # L-me stays fully mine
    for acct in ("L-biz", "L-me"):
        s.add(WalletAddress(address=f"a-{acct}", asset="BTC", account=acct, script_type="p2wpkh", chain=0, index=0))
    cb(s, "BTC", "buy", "1", 10_000, ts(2025, 1, 2))                          # business lot, $10k
    cb(s, "BTC", "buy", "1", 50_000, ts(2025, 2, 2), portfolio="personal")    # my lot, $50k
    cb(s, "BTC", "sell", "-0.5", -40_000, ts(2026, 3, 3), portfolio="personal")
    cb(s, "ETH", "buy", "2", 4_000, ts(2021, 5, 5))                            # old history, mine by rule below
    cb(s, "ETH", "sell", "-2", -6_000, ts(2025, 10, 17))
    # the business moves 0.2 BTC from its Ledger account to mine (first it gets coins from Coinbase)
    cb(s, "BTC", "send", "-0.5", -20_000, ts(2025, 6, 1), network_hash="h1")
    s.add(Transaction(asset="BTC", tx_hash="h1", timestamp_utc=ts(2025, 6, 1, 19), source=Source.LEDGER,
                      tx_type=TxType.TRANSFER_IN, amount_base=50_000_000, accounts=_json.dumps({"L-biz": 50_000_000})))
    s.add(Transaction(asset="BTC", tx_hash="h2", timestamp_utc=ts(2025, 7, 1), source=Source.LEDGER,
                      tx_type=TxType.SELF_TRANSFER, amount_base=20_000_000, fee_base=1000,
                      accounts=_json.dumps({"L-biz": -20_001_000, "L-me": 20_000_000})))
    s.commit()

    r = client.post("/api/tax/owners/rules", json={"entity": "me", "asset": "ETH", "end": "2025-12-31"}, headers=H)
    assert r.status_code == 200 and r.json()["rules"][0]["matches"] == 2
    assert client.post("/api/tax/owners/rules", json={"entity": "nobody"}, headers=H).status_code == 400

    e = build_engine(s).run()
    assert not [i for i in e.issues if i["kind"] in ("basis_needed", "sold_untracked")]
    btc_sale = [d for d in e.disposals if d["asset"] == "BTC"]
    assert len(btc_sale) == 1 and btc_sale[0]["entity"] == "me" and btc_sale[0]["cost"] == 25_000  # my $50k lot, not biz
    [move] = e.owner_moves
    assert move["from_entity"] == biz and move["to_entity"] == "me" and move["cost"] == 2000.1  # $10k/BTC lot + the fee coins
    mine = {(l.wallet, l.entity): l for l in e.holdings() if l.asset == "BTC" and l.wallet == "Ledger"}
    assert mine[("Ledger", "me")].qty == Decimal("0.2") and "owner_move" in mine[("Ledger", "me")].flags

    me = client.get("/api/tax/report/2025?entity=me").json()
    assert me["entity_name"] == "Personal" and {d["asset"] for d in me["disposals"]} == {"ETH"}
    assert len(me["owner_moves"]) == 1 and me["owner_moves"][0]["from_owner"] == "Acme LLC"
    b = client.get(f"/api/tax/report/2025?entity={biz}").json()
    assert b["disposals"] == [] and all(h["owner"] == "Acme LLC" for h in b["holdings"])
    allr = client.get("/api/tax/report/2025").json()
    assert allr["entity"] is None and {o["name"] for o in allr["owners"]} == {"Personal", "Acme LLC"}
    z = client.get(f"/api/tax/export/2025?entity={biz}")
    assert 'crypto-tax-2025-acme-llc.zip' in z.headers["content-disposition"]
    names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    assert "crypto-tax-2025-acme-llc/owner_moves_2025.csv" in names

    # one-off change of a single row's owner
    hold = client.get("/api/tax/holdings?entity=me").json()
    assert all(l["owner"] == "Personal" for l in hold["lots"])
    assert client.put("/api/tax/owners/tags", json={"key": "cb:t" + str(n - 2), "entity": biz}, headers=H).status_code == 200


def test_portfolio_move_hands_coins_to_the_other_owner(client, s):
    from app.models import PortfolioMove
    from app.services import ownership as own

    biz = own.save_business(s, "Acme LLC", 50)["id"]
    own.set_account(s, "coinbase", True, biz)
    cb(s, "BTC", "buy", "1", 30_000, ts(2025, 1, 2))                              # Primary (business)
    cb(s, "BTC", "transfer", "-0.4", -40_000, ts(2026, 2, 1))                      # Coinbase's legs of the move
    leg_out = f"t{n}"
    cb(s, "BTC", "weird_portfolio_type", "0.4", 40_000, ts(2026, 2, 1), portfolio="personal")
    leg_in = f"t{n}"
    s.add(PortfolioMove(idem="m1", source="primary", target="personal", currency="BTC", amount="0.4", usd_value=40_000,
                        note="my share", source_tx_id=leg_out, target_tx_id=leg_in, created_at=ts(2026, 2, 1)))
    s.add(PortfolioMove(idem="m2", source="primary", target="personal", currency="USD", amount="5000", note="cash"))
    cb(s, "BTC", "sell", "-0.4", -50_000, ts(2026, 3, 1), portfolio="personal")    # my sale uses the moved lot
    s.commit()

    e = build_engine(s).run()
    assert not [i for i in e.issues if i["kind"] != "review" or "isn't recognised" in i["detail"]]
    [sale] = e.disposals
    assert sale["entity"] == "me" and sale["cost"] == 12_000 and sale["acquired"] == ts(2025, 1, 2)
    [move] = e.owner_moves
    assert move["from_entity"] == biz and move["to_entity"] == "me" and move["cost"] == 12_000


def test_rules_never_change_the_owner_you_chose_when_sending(client, s):
    from app.models import SendRequest
    from app.services import ownership as own

    biz = own.save_business(s, "Acme LLC", 50)["id"]
    own.set_account(s, "coinbase", True, biz)
    cb(s, "BTC", "advanced_trade_fill", "0.06", 3_000, ts(2026, 12, 7), side="BUY")
    cb(s, "BTC", "send", "-0.06", -3_000, ts(2026, 12, 9), network_hash="ff1")
    s.add(SendRequest(idem="x", asset="BTC", amount="0.06", address="bc1me", ledger_account="L-me",
                      coinbase_account_id="a-BTC", coinbase_tx_id=f"t{n}", entity="me"))
    s.commit()
    client.post("/api/tax/owners/rules", json={"entity": "me", "asset": "BTC", "wallet": "Coinbase",
                                               "start": "2026-12-07", "end": "2026-12-07"}, headers=H)
    client.post("/api/tax/owners/rules", json={"entity": biz, "asset": "BTC", "start": "2026-12-09"}, headers=H)
    e = build_engine(s).run()
    assert not [i for i in e.issues if i["kind"] in ("basis_needed", "sold_untracked")]
    out = next(t for t in e.transfers if t["from"] == "Coinbase")
    assert out["from_entity"] == "me" and not e.owner_moves


def test_personal_buy_in_primary_moved_to_personal_portfolio_same_day(client, s):
    from app.models import PortfolioMove
    from app.services import ownership as own

    biz = own.save_business(s, "Acme LLC", 50)["id"]
    own.set_account(s, "coinbase", True, biz)
    cb(s, "BTC", "buy", "1", 30_000, ts(2026, 1, 2))                                          # business BTC
    cb(s, "BTC", "advanced_trade_fill", "0.06", 3_000, ts(2026, 12, 7, 17), side="BUY")       # my buy, in Primary
    s.add(PortfolioMove(idem="m", source="primary", target="personal", currency="BTC", amount="0.06", note="my buy",
                        created_at=ts(2026, 12, 7, 20)))
    cb(s, "BTC", "sell", "-0.06", -3_300, ts(2026, 12, 20), portfolio="personal")
    s.commit()
    client.post("/api/tax/owners/rules", json={"entity": "me", "asset": "BTC", "wallet": "Coinbase",
                                               "start": "2026-12-07", "end": "2026-12-07"}, headers=H)
    e = build_engine(s).run()
    assert not [i for i in e.issues if i["kind"] in ("basis_needed", "sold_untracked")] and not e.owner_moves
    [sale] = e.disposals
    assert sale["entity"] == "me" and sale["cost"] == 3_000


STMT = ("ID,Timestamp,Transaction Type,Asset,Quantity Transacted,Spot Price Currency,Spot Price at Transaction,Subtotal,"
        "Total (inclusive of fees and/or spread),Fees and/or Spread,Notes\n"
        "{i},2017-06-10T02:45:38Z,Buy,BTC,1.0,USD,2700,2650,2700,50,Bought\n"
        "{i}s,2025-03-10T02:45:38Z,Sell,BTC,0.5,USD,80000,40000,40000,0,Sold\n")


def test_rename_and_merge_login_wallets(client, s):
    cb(s, "ETH", "buy", "1", 300, ts(2017, 5, 23))
    s.commit()
    a = "Transactions\nUser,Jane Doe,aaa111\n" + STMT.format(i="x1")
    b = "Transactions\nUser,Acme LLC,bbb222\n" + STMT.format(i="y1")
    first = client.post("/api/tax/import", headers=H, json={"file_name": "jane2017.csv", "text": a}).json()
    assert first["new_wallet"] == "Coinbase (2nd login)"
    again = client.post("/api/tax/import", headers=H, json={"file_name": "jane2017.csv", "text": a}).json()
    assert again["new_wallet"] is None  # the same login is not new the second time
    ws = {w["name"]: w for w in client.get("/api/tax/wallets").json()}
    assert ws["Coinbase (2nd login)"]["editable"] and not ws["Coinbase"]["editable"]
    assert "login" in ws["Coinbase (2nd login)"]["source"]

    rule = {"entity": "me", "wallet": "Coinbase (2nd login)"}
    assert client.post("/api/tax/owners/rules", headers=H, json=rule).status_code == 200
    ids_before = {r.id for r in s.exec(select(TaxImport)).all()}

    bad = client.post("/api/tax/wallets/rename", headers=H, json={"old": "Coinbase (2nd login)", "new": "ledger"})
    assert bad.status_code == 400 and "built-in" in bad.json()["detail"]
    assert client.post("/api/tax/wallets/rename", headers=H, json={"old": "Coinbase", "new": "X"}).status_code == 400
    ok = client.post("/api/tax/wallets/rename", headers=H, json={"old": "Coinbase (2nd login)", "new": "  Jane's   Coinbase "})
    assert ok.status_code == 200 and ok.json()["rows"] == 2
    s.expire_all()
    assert {r.wallet for r in s.exec(select(TaxImport)).all()} == {"Jane's Coinbase"}
    assert {r.id for r in s.exec(select(TaxImport)).all()} == ids_before  # row ids (and tags on them) survive
    w = {w["name"]: w for w in ok.json()["wallets"]}["Jane's Coinbase"]
    assert w["was"] == ["Coinbase (2nd login)"] and w["broker"]
    rules = client.get("/api/tax/owners").json()["rules"]
    assert any(r.get("wallet") == "Jane's Coinbase" for r in rules)

    # still a Coinbase account on Form 8949 (box H, not I) after the rename
    rep = client.get("/api/tax/report/2025").json()
    assert rep["disposals"] and {d["box"] for d in rep["disposals"]} <= {"H", "K"}

    # a later file from the same login lands in the renamed wallet with the same ids
    client.post("/api/tax/import", headers=H, json={"file_name": "jane2017.csv", "text": a})
    s.expire_all()
    assert {r.id for r in s.exec(select(TaxImport)).all()} == ids_before
    assert {r.wallet for r in s.exec(select(TaxImport)).all()} == {"Jane's Coinbase"}

    # a second login, then merge it into the first
    second = client.post("/api/tax/import", headers=H, json={"file_name": "acme.csv", "text": b}).json()
    assert second["new_wallet"] == "Coinbase (3rd login)"
    clash = client.post("/api/tax/wallets/rename", headers=H, json={"old": "Coinbase (3rd login)", "new": "jane's coinbase"})
    assert clash.status_code == 400 and "Merge" in clash.json()["detail"]
    m = client.post("/api/tax/wallets/rename", headers=H,
                    json={"old": "Coinbase (3rd login)", "new": "Jane's Coinbase", "merge": True})
    assert m.status_code == 200 and m.json()["rows"] == 2
    w = {w["name"]: w for w in m.json()["wallets"]}["Jane's Coinbase"]
    assert w["was"] == ["Coinbase (2nd login)", "Coinbase (3rd login)"]
    client.post("/api/tax/import", headers=H, json={"file_name": "acme.csv", "text": b})
    s.expire_all()
    assert {r.wallet for r in s.exec(select(TaxImport)).all()} == {"Jane's Coinbase"}

    # renaming the merged wallet carries both logins along
    client.post("/api/tax/wallets/rename", headers=H, json={"old": "Jane's Coinbase", "new": "Family Coinbase"})
    client.post("/api/tax/import", headers=H, json={"file_name": "acme.csv", "text": b})
    s.expire_all()
    assert {r.wallet for r in s.exec(select(TaxImport)).all()} == {"Family Coinbase"}


def test_own_file_wallet_can_be_renamed_and_stays_renamed(client, s):
    text = "date,asset,type,quantity,usd,wallet\n2019-05-01,ETH,BUY,2,400,Kraken\n"
    client.post("/api/tax/import", headers=H, json={"file_name": "own.csv", "text": text})
    r = client.post("/api/tax/wallets/rename", headers=H, json={"old": "Kraken", "new": "Kraken (Jane Doe)"})
    assert r.status_code == 200
    client.post("/api/tax/import", headers=H, json={"file_name": "own.csv", "text": text})
    s.expire_all()
    assert {x.wallet for x in s.exec(select(TaxImport)).all()} == {"Kraken (Jane Doe)"}
    w = {w["name"]: w for w in client.get("/api/tax/wallets").json()}["Kraken (Jane Doe)"]
    assert w["editable"] and not w["broker"]


def test_deposit_card_counts_entries_once_and_explains_coins_matched_from_outside(s):
    from app.services.tax import tz_of
    from app.services.tax_report import needs_input

    # 1 BTC bought and sent to a wallet outside this app, then 5 BTC arrive on the Ledger from outside
    cb(s, "BTC", "buy", "1", 7_000, ts(2020, 4, 1))
    cb(s, "BTC", "send", "-1", -7_000, ts(2020, 4, 10), network_hash="aa01")
    ledger(s, "BTC", TxType.TRANSFER_IN, 500_000_000, ts(2020, 12, 21), "bb02")
    s.commit()
    [card] = [c for c in needs_input(s, build_engine(s).run(), tz_of(s)) if c["kind"] == "basis_needed"]
    assert card["qty"] == "4" and card["received"] == "5" and card["carried"] == "1"
    assert card["carried_from"] == [{"date": "2020-04-10", "wallet": "Coinbase", "qty": "1"}]

    # filled in two parts: the card still asks for 4 in total, so "left to fill" = 4 - 1.5 - 1 = 1.5
    for q, cost in (("1.5", 3_000), ("1", 2_000)):
        s.add(ManualBasis(event_key="ledger:BTC:bb02", qty=q, acquired_on=ts(2019, 1, 1), cost_usd=cost))
    s.commit()
    eng = build_engine(s).run()
    [card] = [c for c in needs_input(s, eng, tz_of(s)) if c["key"] == "ledger:BTC:bb02"]
    assert card["kind"] == "basis_needed" and card["qty"] == "4" and len(card["entries"]) == 2
    [issue] = [i for i in eng.issues if i["key"] == "ledger:BTC:bb02"]
    assert issue["qty"] == Decimal("1.5")

    # fully covered: the card stays, with the deposit's details, so it can be found and edited
    s.add(ManualBasis(event_key="ledger:BTC:bb02", qty="1.5", acquired_on=ts(2019, 1, 1), cost_usd=3_000))
    s.commit()
    [card] = [c for c in needs_input(s, build_engine(s).run(), tz_of(s)) if c["key"] == "ledger:BTC:bb02"]
    assert card["kind"] == "resolved" and card["asset"] == "BTC" and card["hash"] == "bb02" and card["qty"] == "4"
    # ...also when the report is filtered to the deposit's owner
    [card] = [c for c in needs_input(s, build_engine(s).run(), tz_of(s), "me") if c["key"] == "ledger:BTC:bb02"]
    assert card["kind"] == "resolved"


def test_move_into_primary_to_send_keeps_the_owner(client, s):
    """Coins can only be sent from Primary. A Personal buy moved into Primary and then sent as yours stays yours:
    the move isn't a hand-over to the business, so the send uses your purchase instead of coming up short."""
    from app.models import PortfolioMove, SendRequest
    from app.services import ownership as own

    biz = own.save_business(s, "Acme LLC", 50)["id"]
    own.set_account(s, "coinbase", True, biz)
    cb(s, "BTC", "buy", "1", 30_000, ts(2026, 1, 2))                                          # business BTC in Primary
    cb(s, "BTC", "advanced_trade_fill", "0.06", 3_000, ts(2026, 12, 14, 17), side="BUY", portfolio="personal")
    s.add(PortfolioMove(idem="m", source="personal", target="primary", currency="BTC", amount="0.06",
                        note="For transfer to hardware wallet", status="completed", created_at=ts(2026, 12, 14, 20)))
    cb(s, "BTC", "send", "-0.06", -3_000, ts(2026, 12, 14, 21), network_hash="ff2")
    s.add(SendRequest(idem="y", asset="BTC", amount="0.06", address="bc1me", ledger_account="L-me",
                      coinbase_account_id="a-BTC", coinbase_tx_id=f"t{n}", entity="me", status="completed",
                      created_at=ts(2026, 12, 14, 21)))
    s.commit()
    e = build_engine(s).run()
    assert not [i for i in e.issues if i["kind"] in ("basis_needed", "sold_untracked")] and not e.owner_moves
    out = next(t for t in e.transfers if t["from"] == "Coinbase")
    assert out["from_entity"] == "me"
    assert sum(l.qty for l in e.holdings() if l.entity == biz) == 1  # the business keeps only its own coin

    # without a send of yours after it, the same move still hands the coins to the business
    s.delete(s.exec(select(SendRequest)).one())
    s.commit()
    e = build_engine(s).run()
    assert [(m["from_entity"], m["to_entity"]) for m in e.owner_moves] == [("me", biz)]

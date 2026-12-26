"""Accounts & transactions (app/services/ledger.py, /api/book/...): balances, transfers, locking, categories,
filters, and how the accounts reach net worth, history and ownership."""
import json
from datetime import date, timedelta

import pytest
from sqlalchemy import delete as sa_delete
from sqlmodel import Session, select

from app import db, demo
from app.models import (BalancePoint, Category, Holding, LedgerAccount, LedgerTx, LedgerTxTag, PayeeMemory, Setting,
                        Snapshot, Tag, TxOverlay)
from app.services import history, networth
from app.services import ledger as book
from tests.test_assets import H, client  # noqa: F401  (shared app fixture: BTC at $50,000)

TODAY = date.today()
B = "/api/book"


def _session() -> Session:
    return Session(db.get_engine())


def _acct(client, name="Checking", category="cash", balance=1000.0, **kw):  # noqa: F811
    r = client.post(f"{B}/accounts", json={"name": name, "category": category, "balance": balance, **kw}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def _tx(client, account_id, amount, payee="", **kw):  # noqa: F811
    r = client.post(f"{B}/transactions", json={"account_id": account_id, "amount": amount, "payee": payee, **kw}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def _view(client, aid):  # noqa: F811
    return client.get(f"{B}/accounts/{aid}").json()


def _days(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


# ---------------------------------------------------------------------------
# The balance rule
# ---------------------------------------------------------------------------


def test_balances_only_account_needs_just_a_name_type_and_balance(client):  # noqa: F811
    a = _acct(client, "Savings", "cash", 5200.5)
    assert (a["balance"], a["value"], a["as_of"], a["transactions"]) == (5200.5, 5200.5, TODAY.isoformat(), 0)
    assert a["counted"] and a["in_net_worth"] and a["source"] == "manual" and not a["locked"]
    # Updating the balance adds a point; a second entry for the same day replaces the first.
    v = client.post(f"{B}/accounts/{a['id']}/balances", json={"balance": 5300}, headers=H).json()
    v = client.post(f"{B}/accounts/{a['id']}/balances", json={"balance": 5350}, headers=H).json()
    assert v["balance"] == 5350 and [p["balance"] for p in v["balances"]] == [5350]
    assert client.post(f"{B}/accounts/{a['id']}/balances", json={"balance": 1, "date": _days(-1)}, headers=H).status_code == 400
    assert client.post(f"{B}/accounts", json={"name": " ", "category": "cash", "balance": 1}, headers=H).status_code == 400
    assert client.post(f"{B}/accounts", json={"name": "X", "category": "crypto", "balance": 1}, headers=H).status_code == 400


def test_opening_balance_plus_every_transaction_when_there_is_no_balance_point(client):  # noqa: F811
    a = _acct(client, balance=1000, opening_date=_days(30))
    _tx(client, a["id"], -120.25, "Grocer", date=_days(20))
    _tx(client, a["id"], 2000, "Paycheck", date=_days(40))  # dated before the opening date: still counted
    v = _view(client, a["id"])
    assert v["balance"] == 2879.75 and v["as_of"] == _days(20) and v["transactions"] == 2


def test_latest_balance_point_plus_the_transactions_after_it(client):  # noqa: F811
    a = _acct(client, balance=1000, opening_date=_days(60))
    for d, amt in ((50, -100), (10, -40), (5, 25), (3, -5)):
        _tx(client, a["id"], amt, "x", date=_days(d))
    client.post(f"{B}/accounts/{a['id']}/balances", json={"balance": 700, "date": _days(30)}, headers=H)
    client.post(f"{B}/accounts/{a['id']}/balances", json={"balance": 650, "date": _days(10)}, headers=H)
    v = _view(client, a["id"])
    # The point of 10 days ago wins; the transaction of that same day is already in it, the two later ones are added.
    assert v["balance"] == 670 and v["as_of"] == _days(3)
    assert [p["date"] for p in v["balances"]] == [_days(10), _days(30)]
    with _session() as s:
        acct = s.get(LedgerAccount, a["id"])
        assert book.balance_on(s, acct, TODAY - timedelta(days=20)) == 700  # the older point, nothing after it yet
        assert book.balance_on(s, acct, TODAY - timedelta(days=55)) == 1000  # before any point: opening balance
        assert book.balance_on(s, acct, TODAY - timedelta(days=45)) == 900
        assert book.balance_on(s, acct, TODAY - timedelta(days=61)) is None  # it didn't exist yet
    # Removing the latest point falls back to the one before it.
    v = client.delete(f"{B}/balances/{v['balances'][0]['id']}", headers=H).json()
    assert v["balance"] == 700 - 40 + 25 - 5


def test_a_future_dated_transaction_waits_for_its_day(client):  # noqa: F811
    a = _acct(client, balance=500)
    _tx(client, a["id"], -200, "Rent", date=_days(-3))
    assert _view(client, a["id"])["balance"] == 500
    with _session() as s:
        s.add(BalancePoint(account_id=a["id"], date=TODAY + timedelta(days=2), balance=9.0))  # never read early
        s.commit()
        assert book.balance_on(s, s.get(LedgerAccount, a["id"]), TODAY + timedelta(days=5)) == 9.0 - 200
    assert _view(client, a["id"])["balance"] == 500


def test_debts_are_kept_as_the_amount_owed_and_count_negative(client):  # noqa: F811
    card = _acct(client, "Card", "credit", 300)
    assert (card["balance"], card["value"], card["liability"]) == (300, -300, True)
    _tx(client, card["id"], -45.5, "Cafe")  # a purchase raises what is owed
    _tx(client, card["id"], 100, "Payment")  # a payment lowers it
    v = _view(client, card["id"])
    assert (v["balance"], v["value"]) == (245.5, -245.5)
    client.post(f"{B}/accounts/{card['id']}/balances", json={"balance": 80, "date": _days(1)}, headers=H)
    assert _view(client, card["id"])["balance"] == 80 + 45.5 - 100
    loan = _acct(client, "Car loan", "loan", 12000)
    nw = client.get("/api/networth").json()
    assert nw["liabilities_usd"] == pytest.approx(25.5 + 12000) and nw["net_worth_usd"] == pytest.approx(-12025.5)
    assert {b["id"]: b["usd"] for b in nw["breakdown"]}["loan"] == -12000 and loan["value"] == -12000
    # Overpaid: a negative amount owed is money the lender owes you.
    _tx(client, card["id"], 500, "Payment")
    v = _view(client, card["id"])
    assert (v["balance"], v["value"]) == (-474.5, 474.5)


def test_holdings_value_an_investment_account_and_unpriced_ones_are_left_out(client):  # noqa: F811
    a = _acct(client, "Brokerage", "investment", 40000)
    assert a["can_hold"] and not a["has_holdings"] and a["balance"] == 40000
    v = client.post(f"{B}/accounts/{a['id']}/holdings", json={"symbol": "vti", "name": "Total Market", "quantity": 100,
                                                              "price": 250.5, "cost_basis": 20000}, headers=H).json()
    v = client.post(f"{B}/accounts/{a['id']}/holdings", json={"symbol": "BND", "quantity": 50, "price": 72}, headers=H).json()
    v = client.post(f"{B}/accounts/{a['id']}/holdings", json={"symbol": "PRIV", "quantity": 10}, headers=H).json()
    # Holdings, and no balance point or transaction: the opening balance was the holdings themselves.
    assert v["has_holdings"] and v["holdings_value"] == 28650 and v["balance"] == 28650 and v["cash"] == 0
    assert v["unpriced"] == ["PRIV"] and v["as_of"] == TODAY.isoformat()
    vti = next(h for h in v["holdings"] if h["symbol"] == "VTI")
    assert (vti["value"], vti["gain"], vti["gain_pct"]) == (25050, 5050, 25.25) and v["holdings_cost"] == 20000
    assert next(h for h in v["holdings"] if h["symbol"] == "PRIV")["value"] is None
    # Cash counts once a balance point or a transaction backs it.
    _tx(client, a["id"], 150, "Dividend")
    v = _view(client, a["id"])
    assert v["cash"] == 40150 and v["balance"] == 28650 + 40150
    v = client.post(f"{B}/accounts/{a['id']}/balances", json={"balance": 1200, "date": _days(1)}, headers=H).json()
    assert v["cash"] == 1350 and v["balance"] == 30000
    # Edit and delete; a price change stamps its date; other account types can't hold positions.
    v = client.put(f"{B}/holdings/{vti['id']}", json={"price": 260, "price_as_of": _days(2)}, headers=H).json()
    assert next(h for h in v["holdings"] if h["symbol"] == "VTI")["price_as_of"] == _days(2) and v["balance"] == 30950
    v = client.delete(f"{B}/holdings/{vti['id']}", headers=H).json()
    assert [h["symbol"] for h in v["holdings"]] == ["BND", "PRIV"]
    cash = _acct(client, "Checking")
    assert client.post(f"{B}/accounts/{cash['id']}/holdings", json={"symbol": "VTI", "quantity": 1}, headers=H).status_code == 400
    assert client.put(f"{B}/accounts/{a['id']}", json={"category": "cash"}, headers=H).status_code == 400
    assert client.post(f"{B}/accounts/{a['id']}/holdings", json={"symbol": "X", "quantity": -1}, headers=H).status_code == 400


def test_a_non_usd_or_closed_or_uncounted_account_is_listed_but_not_totalled(client):  # noqa: F811
    usd = _acct(client, "Checking", balance=1000)
    eur = _acct(client, "Euro account", balance=800, currency="eur")
    off = _acct(client, "Kid's savings", balance=50, counted=False)
    old = _acct(client, "Old account", balance=70)
    client.put(f"{B}/accounts/{old['id']}", json={"closed": True}, headers=H)
    assert eur["currency"] == "EUR" and eur["value_usd"] is None and not eur["in_net_worth"]
    assert client.post(f"{B}/accounts", json={"name": "X", "balance": 1, "currency": "euro"}, headers=H).status_code in (400, 422)
    out = client.get(f"{B}/accounts").json()
    assert out["totals"] == {"assets_usd": 1000, "debts_usd": 0, "net_usd": 1000, "other_currency": 1, "not_counted": 1}
    assert [a["name"] for a in out["groups"][0]["accounts"]] == ["Checking", "Euro account", "Kid's savings"]
    assert out["groups"][0]["total_usd"] == 1000 and [a["name"] for a in out["closed"]] == ["Old account"]
    nw = client.get("/api/networth").json()
    assert nw["net_worth_usd"] == 1000 and {b["id"]: b["accounts"] for b in nw["breakdown"]}["cash"] == 1
    assert {a["name"]: a["in_net_worth"] for a in nw["ledger"]} == {"Checking": True, "Euro account": False,
                                                                    "Kid's savings": False}
    with _session() as s:
        assert [i["ref"] for i in networth.items(s) if i["kind"] == "ledger"] == [f"ledger_account:{usd['id']}"]
    _tx(client, eur["id"], -30, "Boulangerie")
    _tx(client, usd["id"], -10, "Bakery")
    assert client.get(f"{B}/transactions").json()["totals"] == {"in": 0, "out": -10, "net": -10, "other_currency": 1,
                                                                   "transfers_in": 0, "transfers_out": 0}
    assert off["counted"] is False


# ---------------------------------------------------------------------------
# Transactions, transfers, payees
# ---------------------------------------------------------------------------


def test_type_follows_the_category_or_the_sign(client):  # noqa: F811
    a = _acct(client)
    cats = {c["name"]: c for c in client.get(f"{B}/categories").json()["categories"]}
    shopping, salary, transfers = cats["Shopping"]["id"], cats["Income"]["children"][-1]["id"], cats["Transfers"]["id"]
    assert _tx(client, a["id"], -20, "Shop")["type"] == "expense" and _tx(client, a["id"], 20, "Gift")["type"] == "income"
    refund = _tx(client, a["id"], 15, "Shop refund", category_id=shopping)
    assert refund["type"] == "expense" and refund["category"] == "Shopping"
    assert _tx(client, a["id"], 3000, "Acme LLC", category_id=salary)["category"].startswith("Income › ")
    assert _tx(client, a["id"], -500, "To a friend", category_id=transfers)["type"] == "transfer"
    trade = _tx(client, a["id"], -900, "Bought VTI", type="trade")
    r = client.put(f"{B}/transactions/{trade['id']}", json={"memo": "10 shares", "category_id": shopping}, headers=H).json()
    assert r["type"] == "trade" and r["memo"] == "10 shares"  # a type you set by hand stays
    assert client.get(f"{B}/transactions").json()["totals"]["out"] == -20  # a trade isn't spending, nor is a transfer
    r = client.put(f"{B}/transactions/{refund['id']}", json={"category_id": None}, headers=H).json()
    assert r["type"] == "income" and r["category_id"] is None
    assert client.put(f"{B}/transactions/{trade['id']}", json={"type": None}, headers=H).json()["type"] == "expense"
    assert client.post(f"{B}/transactions", json={"account_id": a["id"], "amount": 0}, headers=H).status_code == 400
    assert client.post(f"{B}/transactions", json={"account_id": a["id"], "amount": 5, "type": "gift"}, headers=H).status_code == 400
    assert client.post(f"{B}/transactions", json={"account_id": 999, "amount": 5}, headers=H).status_code == 404
    assert client.post(f"{B}/transactions", json={"amount": 5}, headers=H).status_code == 400
    # Money in and out leave transfers out (the trade above was turned into a plain expense).
    assert client.get(f"{B}/transactions").json()["totals"] == {"in": 3035, "out": -920, "net": 2115, "other_currency": 0,
                                                                   "transfers_in": 0, "transfers_out": -500}


def test_a_transfer_writes_both_sides_and_keeps_them_in_step(client):  # noqa: F811
    chk, sav, card = _acct(client, "Checking", balance=1000), _acct(client, "Savings", balance=0), _acct(client, "Card", "credit", 400)
    t = _tx(client, chk["id"], -250, type="transfer", transfer_account_id=sav["id"], date=_days(4), tags=["Rainy day"])
    assert (t["payee"], t["type"], t["transfer_account"]) == ("Transfer to Savings", "transfer", "Savings")
    other = client.get(f"{B}/transactions/{t['transfer_pair_id']}").json()
    assert (other["account"], other["amount"], other["payee"], other["date"]) == ("Savings", 250, "Transfer from Checking", _days(4))
    assert other["transfer_pair_id"] == t["id"] and other["tags"] == ["Rainy day"] and other["type"] == "transfer"
    assert _view(client, chk["id"])["balance"] == 750 and _view(client, sav["id"])["balance"] == 250
    # Neither side is income or spending.
    assert client.get(f"{B}/transactions").json()["totals"] == {"in": 0, "out": 0, "net": 0, "other_currency": 0,
                                                                   "transfers_in": 250, "transfers_out": -250}

    # Edit the receiving side: the sending side follows (amount mirrored, same day, memo, category).
    cat = next(c for c in client.get(f"{B}/categories").json()["categories"] if c["kind"] == "transfer")["id"]
    r = client.put(f"{B}/transactions/{other['id']}", json={"amount": 300, "date": _days(2), "memo": "bonus", "category_id": cat},
                   headers=H)
    assert r.status_code == 200, r.text
    t = client.get(f"{B}/transactions/{t['id']}").json()
    assert (t["amount"], t["date"], t["memo"], t["category_id"], t["type"]) == (-300, _days(2), "bonus", cat, "transfer")
    assert _view(client, chk["id"])["balance"] == 700 and _view(client, sav["id"])["balance"] == 300
    # Point the transfer at another account: the other side moves there. Paying a card lowers what is owed.
    r = client.put(f"{B}/transactions/{t['id']}", json={"transfer_account_id": card["id"]}, headers=H).json()
    assert r["transfer_account"] == "Card" and r["payee"] == "Transfer to Card"
    assert _view(client, sav["id"])["balance"] == 0 and _view(client, card["id"])["balance"] == 100
    # One side can't quietly become something else, and an account can't transfer to itself.
    assert client.put(f"{B}/transactions/{t['id']}", json={"type": "expense"}, headers=H).status_code == 400
    assert client.put(f"{B}/transactions/{t['id']}", json={"transfer_account_id": chk["id"]}, headers=H).status_code == 400
    assert client.post(f"{B}/transactions", json={"account_id": chk["id"], "amount": -5, "type": "transfer",
                                                  "transfer_account_id": chk["id"]}, headers=H).status_code == 400
    # Deleting either side deletes both.
    r = client.delete(f"{B}/transactions/{t['transfer_pair_id']}", headers=H)
    assert r.json() == {"ok": True, "deleted": 2}
    assert client.get(f"{B}/transactions").json()["count"] == 0 and _view(client, chk["id"])["balance"] == 1000
    with _session() as s:
        assert s.exec(select(LedgerTxTag)).all() == []


def test_a_transfer_between_currencies_needs_the_amount_received(client):  # noqa: F811
    usd, eur = _acct(client, "Checking", balance=1000), _acct(client, "Euro account", balance=0, currency="EUR")
    body = {"account_id": usd["id"], "amount": -110, "type": "transfer", "transfer_account_id": eur["id"]}
    assert client.post(f"{B}/transactions", json=body, headers=H).status_code == 400
    t = client.post(f"{B}/transactions", json={**body, "to_amount": 100}, headers=H).json()
    assert client.get(f"{B}/transactions/{t['transfer_pair_id']}").json()["amount"] == 100
    client.put(f"{B}/transactions/{t['id']}", json={"memo": "holiday money", "amount": -121}, headers=H)
    assert client.get(f"{B}/transactions/{t['transfer_pair_id']}").json()["amount"] == 100  # not mirrored across currencies


def test_deleting_an_account_takes_its_rows_and_leaves_the_other_side_of_a_transfer(client):  # noqa: F811
    chk, sav = _acct(client, "Checking"), _acct(client, "Savings", balance=0)
    t = _tx(client, chk["id"], -100, type="transfer", transfer_account_id=sav["id"])
    _tx(client, sav["id"], 2, "Interest", tags=["bank"])
    client.post(f"{B}/accounts/{sav['id']}/balances", json={"balance": 102}, headers=H)
    client.put(f"/api/ownership/accounts/ledger_account:{sav['id']}", json={"include": False}, headers=H)
    r = client.delete(f"{B}/accounts/{sav['id']}", headers=H)
    assert r.status_code == 400 and "name" in r.json()["detail"]
    assert client.delete(f"{B}/accounts/{sav['id']}?confirm=Checking", headers=H).status_code == 400
    assert len(client.get(f"{B}/accounts").json()["accounts"]) == 2
    assert client.delete(f"{B}/accounts/{sav['id']}?confirm=%20savings%20", headers=H).status_code == 200
    left = client.get(f"{B}/transactions").json()["transactions"]
    assert [(x["id"], x["transfer_pair_id"], x["type"]) for x in left] == [(t["id"], None, "transfer")]
    with _session() as s:
        assert s.exec(select(BalancePoint)).all() == [] and s.exec(select(LedgerTxTag)).all() == []
        assert s.get(Setting, f"own:acct:ledger_account:{sav['id']}") is None
    assert client.get(f"{B}/accounts/{sav['id']}").status_code == 404


def test_payee_memory_suggests_the_last_category(client):  # noqa: F811
    a = _acct(client)
    cats = {c["name"]: c for c in client.get(f"{B}/categories").json()["categories"]}
    groceries = next(c for c in cats["Food"]["children"] if c["name"] == "Groceries")["id"]
    _tx(client, a["id"], -61.2, "Trader Joe's #552", category_id=groceries)
    _tx(client, a["id"], -9, "Corner Cafe")
    out = client.get(f"{B}/payees", params={"q": "TRADER JOES"}).json()
    assert out["suggestion"] == {"payee": "Trader Joe's #552", "category_id": groceries, "category": "Food › Groceries"}
    assert out["payees"][0]["category_id"] == groceries
    assert [p["payee"] for p in client.get(f"{B}/payees", params={"q": "c"}).json()["payees"]] == ["Corner Cafe"]
    assert client.get(f"{B}/payees", params={"q": "corner cafe"}).json()["suggestion"] is None
    # Filing it differently next time updates the memory; a deleted category is forgotten.
    _tx(client, a["id"], -30, "trader joes", category_id=cats["Shopping"]["id"])
    assert client.get(f"{B}/payees", params={"q": "Trader Joe's"}).json()["suggestion"]["category"] == "Shopping"
    client.delete(f"{B}/categories/{cats['Shopping']['id']}", headers=H)
    assert client.get(f"{B}/payees", params={"q": "Trader Joe's"}).json()["suggestion"] is None
    assert book.normalize_payee("  SQ *Blue  Bottle 0042 ") == "sq blue bottle"


def test_dedupe_hash_tells_identical_transactions_apart(client):  # noqa: F811
    a = _acct(client)
    one, two = _tx(client, a["id"], -4.5, "Coffee Cart"), _tx(client, a["id"], -4.5, "COFFEE CART #12")
    _tx(client, a["id"], -4.5, "Coffee Cart", date=_days(1))
    with _session() as s:
        rows = {t.id: t.dedupe_hash for t in s.exec(select(LedgerTx)).all()}
        assert len(set(rows.values())) == 3
        assert rows[one["id"]] == book.dedupe_hash(a["id"], TODAY, -4.5, "coffee cart", 0)
        assert rows[two["id"]] == book.dedupe_hash(a["id"], TODAY, -4.5, "Coffee Cart", 1)
    client.put(f"{B}/transactions/{two['id']}", json={"amount": -5}, headers=H)
    with _session() as s:
        assert s.get(LedgerTx, two["id"]).dedupe_hash == book.dedupe_hash(a["id"], TODAY, -5, "Coffee Cart", 0)


def _many(client):  # noqa: F811
    """Two accounts and twelve transactions to filter."""
    chk, card = _acct(client, "Checking", balance=5000), _acct(client, "Card", "credit", 0)
    cats = {c["name"]: c for c in client.get(f"{B}/categories").json()["categories"]}
    food = cats["Food"]["id"]
    groc, rest = (next(c for c in cats["Food"]["children"] if c["name"] == n)["id"] for n in ("Groceries", "Restaurants"))
    salary = next(c for c in cats["Income"]["children"] if c["name"] == "Salary")["id"]
    rows = [
        (chk, 3000, "Acme LLC", salary, 40, []), (chk, 3000, "Acme LLC", salary, 10, []),
        (chk, -1500, "Maple Grove Rentals", cats["Housing"]["id"], 38, []),
        (chk, -84.1, "Green Basket Market", groc, 30, ["Weekly"]), (chk, -91.4, "Green Basket Market", groc, 9, ["weekly"]),
        (card, -42, "Luna Trattoria", rest, 8, ["Date night"]), (card, -18.5, "Corner Cafe", rest, 3, []),
        (card, -60, "Something odd", None, 2, []), (chk, -12, "Farmers market", food, 1, ["Weekly"]),
        (chk, 25, "Refund from a friend", None, 1, []),
    ]
    for acct, amount, payee, cat, ago, tags in rows:
        _tx(client, acct["id"], amount, payee, category_id=cat, date=_days(ago), tags=tags, memo="note about lunch" if ago == 3 else None)
    _tx(client, chk["id"], -200, type="transfer", transfer_account_id=card["id"], date=_days(5))
    return chk, card, {"food": food, "groc": groc, "rest": rest, "salary": salary}


def test_list_filters_paging_order_and_totals(client):  # noqa: F811
    chk, card, c = _many(client)

    def get(**params):
        return client.get(f"{B}/transactions", params=params).json()

    everything = get()
    assert everything["count"] == 12 and len(everything["transactions"]) == 12 and not everything["has_more"]
    keys = [(t["date"], t["id"]) for t in everything["transactions"]]
    assert keys == sorted(keys, reverse=True)  # newest first, then the one added last
    assert everything["totals"] == {"in": 6025, "out": -1808, "net": 4217, "other_currency": 0,
                                   "transfers_in": 200, "transfers_out": -200}
    # Paging: totals are for the whole filter, not the page.
    p1, p2 = get(limit=5), get(limit=5, offset=10)
    assert len(p1["transactions"]) == 5 and p1["has_more"] and p1["totals"] == everything["totals"] and p1["count"] == 12
    assert len(p2["transactions"]) == 2 and not p2["has_more"]
    assert [t["id"] for t in get(limit=5, offset=5)["transactions"]] == [t["id"] for t in everything["transactions"][5:10]]
    # Account, dates, category with its children, tag (any capitals), type, text, uncategorized, source.
    assert get(account_id=card["id"])["count"] == 4 and get(account_id=card["id"])["totals"]["out"] == -120.5
    recent = get(start=_days(9), end=_days(2))
    assert recent["count"] == 6 and recent["totals"] == {"in": 0, "out": -211.9, "net": -211.9, "other_currency": 0,
                                                 "transfers_in": 200, "transfers_out": -200}
    assert get(category_id=c["food"])["count"] == 5 and get(category_id=c["groc"])["count"] == 2
    assert get(category_id=c["food"])["totals"]["out"] == -248
    assert get(tag="WEEKLY")["count"] == 3 and get(tag="Date night")["count"] == 1 and get(tag="nope")["count"] == 0
    assert get(type="transfer")["count"] == 2 and get(type="income")["count"] == 3
    assert get(q="green basket")["count"] == 2 and get(q="LUNCH")["count"] == 1 and get(q="100%")["count"] == 0
    assert {t["payee"] for t in get(uncategorized=True)["transactions"]} == {"Something odd", "Refund from a friend"}
    assert get(source="manual")["count"] == 12 and get(source="import")["count"] == 0
    assert get(account_id=chk["id"], category_id=c["food"], tag="weekly", start=_days(5))["count"] == 1
    assert get(period="30d")["count"] == 9 and get(period="all")["count"] == 12
    month = book.period("last_month", date(2026, 3, 15))
    assert month == (date(2026, 2, 1), date(2026, 2, 28)) and book.period("ytd", date(2026, 3, 15))[0] == date(2026, 1, 1)


def test_list_takes_several_accounts_categories_and_tags(client):  # noqa: F811
    chk, card, c = _many(client)

    def count(**params):
        return client.get(f"{B}/transactions", params=params).json()["count"]

    assert count(account_id=[chk["id"], card["id"]]) == 12
    assert count(category_id=[c["groc"], c["rest"]]) == 4
    assert count(category_id=[c["salary"], 0]) == 4  # 0 = no category (two rows), transfers aside
    assert count(category_id=[c["food"], c["groc"]]) == 5  # a parent already covers its subcategory
    assert count(tag=["weekly", "Date night"]) == 4 and count(tag=["weekly", "nope"]) == 3
    assert count(account_id=[card["id"]], category_id=[c["rest"], 0]) == 3
    assert count(category_id=[0], uncategorized=True) == 2


def test_tags_are_unique_whatever_the_capitals(client):  # noqa: F811
    _many(client)
    tags = client.get(f"{B}/tags").json()["tags"]
    assert [(t["name"], t["transactions"]) for t in tags] == [("Date night", 1), ("Weekly", 3)]
    weekly = next(t for t in tags if t["name"] == "Weekly")
    assert client.post(f"{B}/tags", json={"name": "weekly"}, headers=H).status_code == 400
    assert client.post(f"{B}/tags", json={"name": "  "}, headers=H).status_code == 400
    assert client.post(f"{B}/tags", json={"name": "Tax 2026"}, headers=H).status_code == 200
    assert client.put(f"{B}/tags/{weekly['id']}", json={"name": "date NIGHT"}, headers=H).status_code == 400
    assert client.put(f"{B}/tags/{weekly['id']}", json={"name": "Every week"}, headers=H).json()["name"] == "Every week"
    assert client.get(f"{B}/transactions", params={"tag": "every week"}).json()["count"] == 3
    assert client.delete(f"{B}/tags/{weekly['id']}", headers=H).status_code == 200
    assert client.get(f"{B}/transactions", params={"tag": "every week"}).json()["count"] == 0
    with _session() as s, pytest.raises(Exception):
        s.add(Tag(name="DATE NIGHT"))  # the database refuses it too
        s.commit()


# ---------------------------------------------------------------------------
# Categories
# ---------------------------------------------------------------------------


def test_starter_categories_are_seeded_once_and_deleted_ones_stay_deleted(client):  # noqa: F811
    cats = client.get(f"{B}/categories").json()["categories"]
    assert 12 <= len(cats) <= 15 and cats[0]["name"] == "Income" and cats[-1]["kind"] == "transfer"
    assert {c["name"] for c in cats[0]["children"]} >= {"Salary", "Interest", "Dividends"}
    food = next(c for c in cats if c["name"] == "Food")
    assert [c["name"] for c in food["children"]] == ["Groceries", "Restaurants"] and all(c["kind"] == "expense" for c in food["children"])
    with _session() as s:
        total = len(s.exec(select(Category)).all())
        assert book.ensure_seeded(s) is False
    assert client.delete(f"{B}/categories/{food['id']}", headers=H).status_code == 200
    again = client.get(f"{B}/categories").json()["categories"]
    assert "Food" not in {c["name"] for c in again} and {"Groceries", "Restaurants"} <= {c["name"] for c in again}
    with _session() as s:
        assert len(s.exec(select(Category)).all()) == total - 1
        for c in s.exec(select(Category)).all():  # delete everything: still nothing comes back
            s.delete(c)
        s.commit()
        assert book.ensure_seeded(s) is False
    assert client.get(f"{B}/categories").json()["categories"] == []


def test_seeding_leaves_categories_you_already_have_alone(client):  # noqa: F811
    with _session() as s:
        s.add(Category(name="My own", kind="expense"))
        s.commit()
    assert [c["name"] for c in client.get(f"{B}/categories").json()["categories"]] == ["My own"]


def test_unused_starter_categories_are_spare_when_every_account_is_from_copilot(client):  # noqa: F811
    def spare():
        cats = client.get(f"{B}/categories").json()["categories"]
        return {(c["name"], k["name"]) for c in cats for k in c["children"] if k.get("spare")} | \
            {(c["name"], None) for c in cats if c.get("spare")}

    assert spare() == set()  # no accounts at all: nothing is hidden
    with _session() as s:
        a = LedgerAccount(name="Jane Doe checking", source="copilot", source_ref="x1")
        s.add(a)
        s.add(Category(name="My own", kind="expense"))
        s.commit()
        aid = a.id
        groc = s.exec(select(Category).where(Category.name == "Groceries")).one().id
        s.add(LedgerTx(account_id=aid, date=date(2026, 11, 2), amount=-12.5, payee="Green Basket Market",
                       category_id=groc, type="expense", source="copilot", source_ref="t1"))
        s.commit()
    hidden = spare()
    assert ("Housing", None) in hidden and ("Housing", "Rent or mortgage") in hidden
    assert ("Food", "Restaurants") in hidden and ("Food", "Groceries") not in hidden  # in use
    assert ("Food", None) not in hidden  # it holds a category in use
    assert all(name != "My own" for name, _ in hidden)  # yours always show
    from app.services import spending
    with _session() as s:
        names = {c["name"] for c in spending.options(s)["categories"]}
    assert "Rent or mortgage" not in names and {"Groceries", "My own"} <= names
    _acct(client, "Cash jar")  # an account of your own brings them all back
    assert spare() == set()


def test_categories_rename_reparent_archive_and_two_levels_only(client):  # noqa: F811
    cats = {c["name"]: c for c in client.get(f"{B}/categories").json()["categories"]}
    food, health, income = cats["Food"], cats["Health"], cats["Income"]
    r = client.post(f"{B}/categories", json={"name": "Pharmacy", "parent_id": health["id"], "kind": "income"}, headers=H)
    pharm = r.json()["id"]
    tree = {c["name"]: c for c in r.json()["categories"]}
    assert tree["Health"]["children"][0]["name"] == "Pharmacy" and tree["Health"]["children"][0]["kind"] == "expense"
    # No third level, no parent for a category that has children, no duplicates side by side.
    assert client.post(f"{B}/categories", json={"name": "Deep", "parent_id": pharm}, headers=H).status_code == 400
    assert client.put(f"{B}/categories/{food['id']}", json={"parent_id": health["id"]}, headers=H).status_code == 400
    assert client.put(f"{B}/categories/{food['id']}", json={"parent_id": food["id"]}, headers=H).status_code == 400
    assert client.post(f"{B}/categories", json={"name": "food"}, headers=H).status_code == 400
    assert client.post(f"{B}/categories", json={"name": "groceries", "parent_id": food["id"]}, headers=H).status_code == 400
    assert client.post(f"{B}/categories", json={"name": ""}, headers=H).status_code == 400
    # Rename, move under another parent (it takes the parent's kind), move back to the top level.
    assert client.put(f"{B}/categories/{pharm}", json={"name": "Medicine"}, headers=H).status_code == 200
    tree = {c["name"]: c for c in client.put(f"{B}/categories/{pharm}", json={"parent_id": income["id"]}, headers=H).json()["categories"]}
    assert "Medicine" in {c["name"] for c in tree["Income"]["children"]} and tree["Health"]["children"] == []
    assert next(c for c in tree["Income"]["children"] if c["name"] == "Medicine")["kind"] == "income"
    tree = {c["name"]: c for c in client.put(f"{B}/categories/{pharm}", json={"parent_id": None}, headers=H).json()["categories"]}
    assert tree["Medicine"]["parent_id"] is None
    # Archived: kept on its transactions, refused for new ones.
    a = _acct(client)
    t = _tx(client, a["id"], -10, "Chemist", category_id=pharm)
    assert client.put(f"{B}/categories/{pharm}", json={"archived": True}, headers=H).status_code == 200
    assert client.post(f"{B}/transactions", json={"account_id": a["id"], "amount": -5, "category_id": pharm}, headers=H).status_code == 400
    assert client.put(f"{B}/transactions/{t['id']}", json={"memo": "still fine"}, headers=H).json()["category"] == "Medicine"
    assert client.post(f"{B}/transactions/bulk", json={"ids": [t["id"]], "action": "categorize", "category_id": pharm},
                       headers=H).status_code == 400


def test_deleting_a_category_moves_its_transactions(client):  # noqa: F811
    chk, card, c = _many(client)
    with _session() as s:  # one locked transaction in the category too
        s.add(LedgerTx(account_id=chk["id"], date=TODAY, amount=-7, payee="Synced snack", category_id=c["rest"],
                       source="copilot", source_ref="cp-1"))
        s.commit()
    assert client.delete(f"{B}/categories/{c['rest']}", params={"reassign_to": c["rest"]}, headers=H).status_code == 400
    assert client.delete(f"{B}/categories/{c['rest']}", params={"reassign_to": 9999}, headers=H).status_code == 404
    r = client.delete(f"{B}/categories/{c['rest']}", params={"reassign_to": c["groc"]}, headers=H)
    assert r.status_code == 200 and r.json()["moved"] == 3
    assert client.get(f"{B}/transactions", params={"category_id": c["groc"]}).json()["count"] == 5
    # With nowhere to go they are left without a category; subcategories of a deleted parent move to the top.
    r = client.delete(f"{B}/categories/{c['groc']}", headers=H)
    assert r.json()["moved"] == 5 and client.get(f"{B}/transactions", params={"uncategorized": True}).json()["count"] == 7
    with _session() as s:
        assert s.exec(select(LedgerTx).where(LedgerTx.category_id.in_([c["rest"], c["groc"]]))).all() == []
        assert s.exec(select(PayeeMemory).where(PayeeMemory.category_id.in_([c["rest"], c["groc"]]))).all() == []


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


def _locked_world(client):  # noqa: F811
    """A manual account and a Copilot-owned one, each with rows of both kinds, written straight to the database
    (nothing in the app creates locked rows yet)."""
    client.get(f"{B}/categories")  # the starter categories, before a synced one is written
    mine = _acct(client, "Checking", balance=1000)
    inv = _acct(client, "Brokerage", "investment", 0)
    own_tx = _tx(client, mine["id"], -20, "Bookshop", tags=["Gift"])
    with _session() as s:
        theirs = LedgerAccount(name="Synced Checking", category="cash", opening_balance=500, opening_date=TODAY,
                               source="copilot", source_ref="acct-1")
        theirs_inv = LedgerAccount(name="Workbook Brokerage", category="investment", source="workbook", source_ref="Sheet1!A2")
        s.add(theirs)
        s.add(theirs_inv)
        s.flush()
        rows = {
            "locked_tx": LedgerTx(account_id=theirs.id, date=TODAY, amount=-33, payee="Synced shop", source="copilot", source_ref="tx-1"),
            "locked_tx_in_mine": LedgerTx(account_id=mine["id"], date=TODAY, amount=-44, payee="Workbook row", source="workbook",
                                          source_ref="Tx!A9"),
            "manual_tx_in_locked": LedgerTx(account_id=theirs.id, date=TODAY, amount=-55, payee="Stray", source="manual"),
            "locked_point": BalancePoint(account_id=mine["id"], date=TODAY - timedelta(days=3), balance=900, source="workbook"),
            "point_in_locked": BalancePoint(account_id=theirs.id, date=TODAY - timedelta(days=3), balance=480),
            "locked_holding": Holding(account_id=inv["id"], symbol="VTI", quantity=5, price=250, source="workbook", source_ref="H!A2"),
            "holding_in_locked": Holding(account_id=theirs_inv.id, symbol="BND", quantity=5, price=70),
            "locked_cat": Category(name="Synced category", kind="expense", source="copilot"),
        }
        for r in rows.values():
            s.add(r)
        s.commit()
        ids = {k: r.id for k, r in rows.items()} | {"theirs": theirs.id, "theirs_inv": theirs_inv.id, "mine": mine["id"],
                                                    "inv": inv["id"], "own_tx": own_tx["id"]}
    return ids


def _dump() -> dict:
    with _session() as s:
        return {m.__name__: sorted(json.dumps(r.model_dump(), default=str, sort_keys=True) for r in s.exec(select(m)).all())
                for m in (LedgerAccount, LedgerTx, LedgerTxTag, Category, Holding, BalancePoint, TxOverlay, Tag)}


def test_every_write_to_a_locked_row_is_refused_with_423(client):  # noqa: F811
    i = _locked_world(client)
    before = _dump()
    tx = {"amount": -1, "payee": "x"}
    writes = [
        # the account itself
        ("PUT", f"/accounts/{i['theirs']}", {"name": "Renamed"}, "Copilot Money"),
        ("PUT", f"/accounts/{i['theirs']}", {"counted": False}, "Copilot Money"),
        ("PUT", f"/accounts/{i['theirs']}", {"closed": True}, "Copilot Money"),
        ("DELETE", f"/accounts/{i['theirs']}", None, "Copilot Money"),
        # nothing can be added under a locked account
        ("POST", f"/accounts/{i['theirs']}/balances", {"balance": 1}, "Copilot Money"),
        ("POST", f"/accounts/{i['theirs_inv']}/holdings", {"symbol": "X", "quantity": 1}, "Excel workbook"),
        ("POST", "/transactions", {**tx, "account_id": i["theirs"]}, "Copilot Money"),
        ("POST", "/transactions", {**tx, "account_id": i["mine"], "type": "transfer", "transfer_account_id": i["theirs"]}, "Copilot Money"),
        # rows under a locked account, even ones marked manual
        ("PUT", f"/transactions/{i['manual_tx_in_locked']}", {"memo": "x"}, "Copilot Money"),
        ("DELETE", f"/transactions/{i['manual_tx_in_locked']}", None, "Copilot Money"),
        ("DELETE", f"/balances/{i['point_in_locked']}", None, "Copilot Money"),
        ("PUT", f"/holdings/{i['holding_in_locked']}", {"price": 1}, "Excel workbook"),
        ("DELETE", f"/holdings/{i['holding_in_locked']}", None, "Excel workbook"),
        # locked rows, wherever they sit
        ("PUT", f"/transactions/{i['locked_tx']}", {"memo": "x"}, "Copilot Money"),
        ("DELETE", f"/transactions/{i['locked_tx']}", None, "Copilot Money"),
        ("PUT", f"/transactions/{i['locked_tx_in_mine']}", {"category_id": None}, "Excel workbook"),
        ("PUT", f"/transactions/{i['locked_tx_in_mine']}", {"tags": ["x"]}, "Excel workbook"),
        ("DELETE", f"/transactions/{i['locked_tx_in_mine']}", None, "Excel workbook"),
        ("POST", f"/accounts/{i['mine']}/balances", {"balance": 5, "date": _days(3)}, "Excel workbook"),
        ("DELETE", f"/balances/{i['locked_point']}", None, "Excel workbook"),
        ("PUT", f"/holdings/{i['locked_holding']}", {"quantity": 9}, "Excel workbook"),
        ("DELETE", f"/holdings/{i['locked_holding']}", None, "Excel workbook"),
        # moving your own transaction into a locked account, or turning it into a transfer there
        ("PUT", f"/transactions/{i['own_tx']}", {"account_id": i["theirs"]}, "Copilot Money"),
        ("PUT", f"/transactions/{i['own_tx']}", {"type": "transfer", "transfer_account_id": i["theirs"]}, "Copilot Money"),
        # categories
        ("PUT", f"/categories/{i['locked_cat']}", {"name": "Mine now"}, "Copilot Money"),
        ("PUT", f"/categories/{i['locked_cat']}", {"archived": True}, "Copilot Money"),
        ("DELETE", f"/categories/{i['locked_cat']}", None, "Copilot Money"),
    ]
    for method, path, body, source in writes:
        r = client.request(method, B + path, json=body, headers=H)
        assert r.status_code == 423, (method, path, r.status_code, r.text)
        detail = r.json()["detail"]
        assert source.replace("Excel workbook", "your Excel workbook") in detail and detail.endswith("Change it there."), detail
    assert client.put(f"{B}/transactions/{i['locked_tx']}", json={"memo": "x"}, headers=H).json()["detail"] == \
        "This transaction comes from Copilot Money. Change it there."
    assert _dump() == before  # nothing was changed along the way
    # A locked row is marked in what the page reads, with the name of its source.
    v = client.get(f"{B}/transactions/{i['locked_tx_in_mine']}").json()
    assert v["locked"] and v["can_annotate"] and v["source_label"] == "Excel workbook"
    assert client.get(f"{B}/transactions/{i['manual_tx_in_locked']}").json()["locked"]  # its account is
    assert client.get(f"{B}/accounts/{i['theirs']}").json()["locked"]
    # And the same rows of your own can be changed.
    assert client.put(f"{B}/transactions/{i['own_tx']}", json={"memo": "ok"}, headers=H).status_code == 200


def test_a_locked_transfer_side_protects_the_other(client):  # noqa: F811
    a, b = _acct(client, "Checking"), _acct(client, "Savings", balance=0)
    t = _tx(client, a["id"], -50, type="transfer", transfer_account_id=b["id"])
    with _session() as s:
        other = s.get(LedgerTx, t["transfer_pair_id"])
        other.source, other.source_ref = "copilot", "tx-9"
        s.add(other)
        s.commit()
    assert client.put(f"{B}/transactions/{t['id']}", json={"amount": -60}, headers=H).status_code == 423
    assert client.delete(f"{B}/transactions/{t['id']}", headers=H).status_code == 423
    r = client.post(f"{B}/transactions/bulk", json={"ids": [t["id"]], "action": "delete"}, headers=H).json()
    assert r == {"changed": 0, "skipped_locked": 1, "missing": 0}
    assert client.get(f"{B}/transactions").json()["count"] == 2


def test_a_locked_transaction_takes_your_note_and_tags_and_they_survive_a_resync(client):  # noqa: F811
    i = _locked_world(client)
    tid = i["locked_tx"]
    r = client.put(f"{B}/transactions/{tid}/note", json={"note": "  Split with Sam  ", "tags": ["Shared", "gift", "GIFT"]}, headers=H)
    assert r.status_code == 200, r.text
    v = r.json()
    assert (v["note"], v["tags"], v["locked"], v["memo"]) == ("Split with Sam", ["Shared", "Gift"], True, None)
    with _session() as s:
        o = s.get(TxOverlay, ("copilot", "tx-1"))
        assert o.note == "Split with Sam" and json.loads(o.tags) == ["Shared", "Gift"]
        row = s.get(LedgerTx, tid)
        assert (row.memo, row.payee, row.amount) == (None, "Synced shop", -33)  # the row itself is untouched
        assert s.exec(select(LedgerTxTag).where(LedgerTxTag.tx_id == tid)).all() == []
    # Your tags on locked rows work in the tag filter and the tag list.
    assert [t["id"] for t in client.get(f"{B}/transactions", params={"tag": "shared"}).json()["transactions"]] == [tid]
    assert {t["id"] for t in client.get(f"{B}/transactions", params={"tag": "gift"}).json()["transactions"]} == {tid, i["own_tx"]}
    assert {t["name"]: t["transactions"] for t in client.get(f"{B}/tags").json()["tags"]} == {"Gift": 2, "Shared": 1}
    # The source is read again: the row is dropped and written anew, with a new id. The note is still on it.
    with _session() as s:
        s.delete(s.get(LedgerTx, tid))
        s.commit()
        again = LedgerTx(account_id=i["theirs"], date=TODAY, amount=-35, payee="Synced shop (edited there)", source="copilot",
                         source_ref="tx-1")
        s.add(again)
        s.commit()
        new_id = again.id
    v = client.get(f"{B}/transactions/{new_id}").json()
    assert (v["note"], v["tags"], v["amount"]) == ("Split with Sam", ["Shared", "Gift"], -35)
    # Renaming a tag follows into the notes; clearing note and tags removes the overlay.
    gift = next(t for t in client.get(f"{B}/tags").json()["tags"] if t["name"] == "Gift")
    client.put(f"{B}/tags/{gift['id']}", json={"name": "Presents"}, headers=H)
    assert client.get(f"{B}/transactions/{new_id}").json()["tags"] == ["Shared", "Presents"]
    assert client.put(f"{B}/transactions/{new_id}/note", json={"note": "", "tags": []}, headers=H).json()["note"] is None
    with _session() as s:
        assert s.exec(select(TxOverlay)).all() == []
    # Only for locked rows that their source can name.
    assert client.put(f"{B}/transactions/{i['own_tx']}/note", json={"note": "x"}, headers=H).status_code == 400
    with _session() as s:
        s.add(LedgerTx(account_id=i["theirs"], date=TODAY, amount=-1, payee="No id", source="copilot"))
        s.commit()
        anon = s.exec(select(LedgerTx).where(LedgerTx.payee == "No id")).one().id
    assert client.put(f"{B}/transactions/{anon}/note", json={"note": "x"}, headers=H).status_code == 400
    assert client.put(f"{B}/transactions/99999/note", json={"note": "x"}, headers=H).status_code == 404


def test_bulk_changes_skip_locked_rows_and_say_how_many(client):  # noqa: F811
    i = _locked_world(client)
    a = i["mine"]
    mine = [i["own_tx"]] + [_tx(client, a, -n, f"Shop {n}")["id"] for n in (1, 2, 3)]
    locked = [i["locked_tx"], i["locked_tx_in_mine"], i["manual_tx_in_locked"]]
    ids = mine + locked + [424242]
    shopping = next(c for c in client.get(f"{B}/categories").json()["categories"] if c["name"] == "Shopping")["id"]

    def bulk(**body):
        r = client.post(f"{B}/transactions/bulk", json=body, headers=H)
        assert r.status_code == 200, r.text
        return r.json()

    assert bulk(ids=ids, action="categorize", category_id=shopping) == {"changed": 4, "skipped_locked": 3, "missing": 1}
    assert bulk(ids=ids, action="add_tag", tag="Review") == {"changed": 4, "skipped_locked": 3, "missing": 1}
    listed = {t["id"]: t for t in client.get(f"{B}/transactions").json()["transactions"]}
    assert all(listed[t]["category_id"] == shopping and "Review" in listed[t]["tags"] for t in mine)
    assert all(listed[t]["category_id"] is None and listed[t]["tags"] == [] for t in locked)
    assert client.get(f"{B}/payees", params={"q": "Shop 2"}).json()["suggestion"]["category_id"] == shopping
    assert bulk(ids=mine[:2], action="remove_tag", tag="review")["changed"] == 2
    assert "Review" not in client.get(f"{B}/transactions/{mine[0]}").json()["tags"]
    assert bulk(ids=mine, action="categorize", category_id=None)["changed"] == 4
    assert bulk(ids=ids, action="delete") == {"changed": 4, "skipped_locked": 3, "missing": 1}
    assert {t["id"] for t in client.get(f"{B}/transactions").json()["transactions"]} == set(locked)
    assert client.post(f"{B}/transactions/bulk", json={"ids": mine, "action": "explode"}, headers=H).status_code == 400
    assert client.post(f"{B}/transactions/bulk", json={"ids": mine, "action": "add_tag"}, headers=H).status_code == 400
    # Deleting both sides of a transfer in one go counts the transfer once.
    b = _acct(client, "Savings", balance=0)["id"]
    t = _tx(client, a, -10, type="transfer", transfer_account_id=b)
    assert bulk(ids=[t["id"], t["transfer_pair_id"]], action="delete")["changed"] == 1


# ---------------------------------------------------------------------------
# Net worth, history, ownership
# ---------------------------------------------------------------------------


def test_net_worth_and_items_agree_with_accounts_of_every_kind(client):  # noqa: F811
    chk = _acct(client, "Credit union checking", balance=4000, institution="Harbor Credit Union")
    _tx(client, chk["id"], -250, "Rent share")
    card = _acct(client, "Store card", "credit", 610)
    brk = _acct(client, "Brokerage", "investment", 0)
    client.post(f"{B}/accounts/{brk['id']}/holdings", json={"symbol": "VTI", "quantity": 10, "price": 250}, headers=H)
    _acct(client, "Roth", "retirement", 30000)
    _acct(client, "Euro account", balance=999, currency="EUR")
    _acct(client, "Not counted", balance=7, counted=False)
    client.post("/api/manual-accounts", json={"name": "Pension", "category": "retirement", "balance": 100000}, headers=H)

    nw = client.get("/api/networth").json()
    assert nw["net_worth_usd"] == 3750 - 610 + 2500 + 30000 + 100000
    by = {b["id"]: b for b in nw["breakdown"]}
    assert (by["cash"]["usd"], by["cash"]["accounts"]) == (3750, 1) and (by["credit"]["usd"], by["credit"]["liability"]) == (-610, True)
    assert (by["retirement"]["usd"], by["retirement"]["accounts"]) == (130000, 2) and by["investment"]["usd"] == 2500
    assert nw["assets_usd"] == 136250 and nw["liabilities_usd"] == 610
    listed = {a["name"]: a for a in nw["ledger"]}
    assert listed["Credit union checking"]["key"] == f"ledger_account:{chk['id']}" and listed["Store card"]["value"] == -610
    with _session() as s:
        items = networth.items(s)
        mine = {i["ref"]: i for i in items if i["kind"] == "ledger"}
        assert set(mine) == {f"ledger_account:{n}" for n in (chk["id"], card["id"], brk["id"], brk["id"] + 1)}
        assert not any(i["ref"].startswith("ledger:") for i in items)  # never mistaken for a Ledger wallet account
        assert sum(i["value_usd"] for i in items) == pytest.approx(nw["net_worth_usd"])
        assert networth.own_key(f"ledger_account:{chk['id']}") == f"ledger_account:{chk['id']}"
        for b in nw["breakdown"]:
            assert sum(i["value_usd"] for i in items if i["category"] == b["id"]) == pytest.approx(b["usd"])
    # A snapshot records them, and reads back to the same total in every view.
    out = client.post("/api/history/snapshot", headers=H).json()
    assert out["net_worth_usd"] == nw["net_worth_usd"]
    with _session() as s:
        row = s.exec(select(Snapshot).where(Snapshot.ref == f"ledger_account:{card['id']}")).one()
        assert (row.kind, row.category, row.value_usd, row.label) == ("ledger", "credit", -610, "Store card")
    at = client.get(f"/api/history/at?day={TODAY.isoformat()}").json()
    assert at["net_worth_usd"] == nw["net_worth_usd"] and at["liabilities_usd"] == 610


def test_mine_and_entity_views_scale_these_accounts(client):  # noqa: F811
    chk = _acct(client, "Joint checking", balance=8000)
    card = _acct(client, "Business card", "credit", 1000)
    _acct(client, "My savings", balance=500)
    eur = _acct(client, "Euro account", balance=300, currency="EUR")
    biz = client.post("/api/ownership/businesses", json={"name": "Acme LLC", "pct": 25}, headers=H).json()["id"]
    listed = {a["name"]: a for a in client.get("/api/ownership").json()["accounts"]}
    assert listed["Joint checking"]["group"] == "Your accounts" and listed["Joint checking"]["key"] == f"ledger_account:{chk['id']}"
    assert listed["Business card"]["usd"] == -1000 and "Euro account" not in listed
    for a in (chk, card):
        assert client.put(f"/api/ownership/accounts/ledger_account:{a['id']}", json={"include": True, "business": biz},
                          headers=H).status_code == 200
    assert client.get("/api/networth").json()["net_worth_usd"] == 7500
    nw = client.get("/api/networth?view=mine").json()
    assert nw["net_worth_usd"] == 8000 * .25 - 1000 * .25 + 500 and nw["ownership"]["partial"] == 2
    joint = next(a for a in nw["ledger"] if a["name"] == "Joint checking")
    assert (joint["value"], joint["full_value"], joint["share_pct"], joint["business_name"]) == (2000, 8000, 25, "Acme LLC")
    ent = client.get(f"/api/networth?view=ent:{biz}").json()
    assert ent["net_worth_usd"] == 7000 and {a["name"] for a in ent["ledger"] if a["in_net_worth"]} == {"Joint checking", "Business card"}
    assert client.get("/api/networth?view=ent:me").json()["net_worth_usd"] == 500
    # The Accounts page follows the same switch.
    page = client.get(f"{B}/accounts?view=mine").json()
    rows = {a["name"]: a for g in page["groups"] for a in g["accounts"]}
    assert (rows["Joint checking"]["balance"], rows["Joint checking"]["full_balance"]) == (2000, 8000)
    assert (rows["Business card"]["balance"], rows["Business card"]["value"]) == (250, -250)
    assert page["totals"]["net_usd"] == 2250 and rows["Euro account"]["balance"] == 300
    page = client.get(f"{B}/accounts?view=ent:me").json()
    assert {a["name"] for g in page["groups"] for a in g["accounts"]} == {"My savings", "Euro account"}
    assert [e["name"] for e in page["entities"]] == ["Personal", "Acme LLC"] and eur["id"]
    # History uses the same key.
    client.post("/api/history/snapshot", headers=H)
    at = client.get(f"/api/history/at?day={TODAY.isoformat()}&view=mine").json()
    assert at["net_worth_usd"] == nw["net_worth_usd"]


def test_backfill_rebuilds_past_balances_from_points_and_transactions(client):  # noqa: F811
    start = TODAY - timedelta(days=30)
    a = _acct(client, "Checking", balance=1000, opening_date=start.isoformat())
    _tx(client, a["id"], -100, "Shop", date=_days(20))
    client.post(f"{B}/accounts/{a['id']}/balances", json={"balance": 950, "date": _days(10)}, headers=H)
    _tx(client, a["id"], 50, "Refund", date=_days(5))
    card = _acct(client, "Card", "credit", 200, opening_date=_days(15))
    brk = _acct(client, "Brokerage", "investment", 0, opening_date=_days(15))
    client.post(f"{B}/accounts/{brk['id']}/holdings", json={"symbol": "VTI", "quantity": 1, "price": 100}, headers=H)
    with _session() as s:
        out = history.backfill(s, today_=TODAY)
        assert out["ran"] and out["done"]
        rows = {(r.ref, r.day): r for r in s.exec(select(Snapshot)).all()}
    ref = f"ledger_account:{a['id']}"

    def at(n):
        return rows[(ref, TODAY - timedelta(days=n))].value_usd

    assert (at(30), at(21), at(20), at(11), at(10), at(6), at(5), at(1)) == (1000, 1000, 900, 900, 950, 950, 1000, 1000)
    assert (ref, TODAY) not in rows and (ref, start - timedelta(days=1)) not in rows
    assert rows[(ref, start)].kind == "ledger" and rows[(ref, start)].backfilled
    assert rows[(f"ledger_account:{card['id']}", TODAY - timedelta(days=15))].value_usd == -200
    assert not any(r == f"ledger_account:{brk['id']}" for r, _ in rows)  # holdings have no past prices


def test_a_new_account_and_past_balances_are_drawn_into_history_after_the_backfill(client):  # noqa: F811
    """The one-time backfill ran long ago: an account added later, and balances dated in the past, still reach
    history (so Performance can compare), on the days history already has. Other items are left alone."""
    with _session() as s:
        for n in range(1, 41):
            s.add(Snapshot(day=TODAY - timedelta(days=n), kind="manual", ref="manual:1", label="Acme LLC savings",
                           category="cash", asset="USD", value_usd=500.0, backfilled=False))
        s.add(Setting(key=history.BACKFILL_KEY, value=json.dumps({"done": True})))
        s.commit()
    a = _acct(client, "Jane Doe savings", balance=1000, opening_date=_days(30))
    ref = f"ledger_account:{a['id']}"

    def rows():
        with _session() as s:
            return {r.day: r.value_usd for r in s.exec(select(Snapshot).where(Snapshot.ref == ref)).all()}

    def at(n):
        return rows().get(TODAY - timedelta(days=n))

    assert (at(31), at(30), at(1)) == (None, 1000, 1000) and len(rows()) == 30 and TODAY not in rows()
    client.post(f"{B}/accounts/{a['id']}/balances", json={"balance": 1200, "date": _days(10)}, headers=H)
    assert (at(11), at(10), at(1)) == (1000, 1200, 1200)
    t = _tx(client, a["id"], -50, "Corner Cafe", date=_days(20))
    assert (at(21), at(20), at(11), at(10)) == (1000, 950, 950, 1200)
    client.delete(f"{B}/transactions/{t['id']}", headers=H)
    assert at(20) == 1000
    pid = _view(client, a["id"])["balances"][0]["id"]
    client.delete(f"{B}/balances/{pid}", headers=H)
    assert at(10) == 1000
    client.put(f"{B}/accounts/{a['id']}", json={"name": "Jane Doe savings", "opening_date": _days(15)}, headers=H)
    assert at(16) is None and at(15) == 1000  # its start moved later: the earlier days are dropped
    with _session() as s:  # the other item is untouched
        other = s.exec(select(Snapshot).where(Snapshot.ref == "manual:1")).all()
        assert len(other) == 40 and all(r.value_usd == 500 for r in other)
    with _session() as s:  # the one-time redraw covers accounts from before, then never runs again
        s.exec(sa_delete(Snapshot).where(Snapshot.ref == ref))
        s.commit()
        assert history.redraw_ledger_once(s) == 15 and history.redraw_ledger_once(s) == 0


# ---------------------------------------------------------------------------
# Demo mode
# ---------------------------------------------------------------------------


def test_demo_mode_blocks_every_write_and_allows_reads(client, monkeypatch):  # noqa: F811
    a = _acct(client)
    t = _tx(client, a["id"], -5, "Kiosk")
    monkeypatch.setattr(demo, "ACTIVE", True)
    writes = [("POST", "/accounts"), ("PUT", "/accounts/1"), ("DELETE", "/accounts/1"), ("POST", "/accounts/1/balances"),
              ("DELETE", "/balances/1"), ("POST", "/accounts/1/holdings"), ("PUT", "/holdings/1"), ("DELETE", "/holdings/1"),
              ("POST", "/transactions"), ("PUT", "/transactions/1"), ("DELETE", "/transactions/1"),
              ("POST", "/transactions/bulk"), ("PUT", "/transactions/1/note"), ("PUT", "/transactions/1/split"),
              ("DELETE", "/transactions/1/split"), ("PUT", "/accounts/1/loan"), ("DELETE", "/accounts/1/loan"),
              ("POST", "/accounts/1/loan/balances"), ("DELETE", "/accounts/1/loan/balances/1"), ("POST", "/categories"),
              ("PUT", "/categories/1"), ("DELETE", "/categories/1"), ("POST", "/tags"), ("PUT", "/tags/1"), ("DELETE", "/tags/1")]
    for method, path in writes:
        assert demo.blocked_reason(method, B + path), (method, path)
        r = client.request(method, B + path, json={}, headers=H)
        assert r.status_code == 403 and r.json()["demo"] is True and "demo data" in r.json()["detail"], (method, path)
    # Every write route of the API is in that list (a new one can't be forgotten).
    from app.api.ledger import router

    routes = {(m, r.path) for r in router.routes for m in r.methods if m in ("POST", "PUT", "PATCH", "DELETE")}
    assert len(routes) == len(writes) and all(p.startswith(B + "/") for _, p in routes)
    for path in ("/accounts", f"/accounts/{a['id']}", "/transactions", f"/transactions/{t['id']}", "/categories", "/tags", "/payees"):
        assert demo.blocked_reason("GET", B + path) is None
        assert client.get(B + path).status_code == 200, path
    assert client.get("/accounts").status_code == 200  # the page itself
    assert client.get(f"{B}/transactions").json()["count"] == 1


def test_the_page_and_the_app_header(client):  # noqa: F811
    r = client.get("/accounts")
    assert r.status_code == 200 and "accounts.js" in r.text and "Ledger" not in r.text  # the wallet brand, never this page
    assert client.post(f"{B}/accounts", json={"name": "X", "balance": 1}).status_code == 403  # no app header
    assert client.get(f"{B}/accounts/999").status_code == 404 and client.delete(f"{B}/transactions/999", headers=H).status_code == 404

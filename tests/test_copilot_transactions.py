"""Copilot Money transactions (opt-in): the reader's tolerance of malformed documents, the amount sign and type
mapping, pending / split / deleted rows, categories and tags, transfer pairing, the workbook-style upsert and removal
with notes that survive, name conflicts, locking, net worth counted exactly once, Spending, the balance-history
backfill, and a failing transactions step that leaves the rest of the sync alone. Every document is made up."""
import json
import struct
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlmodel import Session, select

from app import db
from app.models import (BalancePoint, Category, CopilotAccount, LedgerAccount, LedgerTx, LedgerTxTag, Setting, Snapshot,
                        Tag, TxOverlay)
from app.plugins.copilot_money import reader as cl
from app.plugins.copilot_money import service as copilot
from app.plugins.copilot_money import transactions as cptx
from app.services import ledger as book
from app.services import spending as sp
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)
from tests.test_copilot import PREFIX, _f, _key, _v, _vi, write_table

TODAY = date.today()
D0 = TODAY - timedelta(days=45)  # transactions are dated from here on


def d(n: int) -> str:
    return (D0 + timedelta(days=n)).isoformat()


# -- documents --------------------------------------------------------------------------------------------------

def _value(x):
    if x is None:
        return _vi(11, 0)
    if isinstance(x, bool):
        return _vi(1, int(x))
    if isinstance(x, int):
        return _vi(2, x & (2 ** 64 - 1))
    if isinstance(x, float):
        return _v(3 << 3 | 1) + struct.pack("<d", x)
    if isinstance(x, datetime):
        return _f(10, _vi(1, int(x.timestamp())))
    if isinstance(x, str):
        return _f(17, x.encode())
    if isinstance(x, list):
        return _f(9, b"".join(_f(1, _value(y)) for y in x))
    if isinstance(x, dict):
        return _f(6, b"".join(_f(1, _f(1, k.encode()) + _f(2, _value(v))) for k, v in x.items()))
    raise TypeError(x)


def _doc(path, fields, updated=1_700_000_000, extra=b""):
    body = _f(1, (PREFIX + path).encode())
    for k, x in fields.items():
        body += _f(2, _f(1, k.encode()) + _f(2, _value(x)))
    body += extra + _f(4, _vi(1, updated))
    return _f(2, body)


ASOF = datetime.combine(TODAY - timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=18)
ACCTS = {
    "a1": ("i1", {"name": "Everyday Checking", "institution_name": "First Harbor Bank", "type": "depository",
                  "subtype": "checking", "current_balance": 6000.0, "latest_balance_update": ASOF}),
    "a3": ("i1", {"name": "Rewards Visa", "type": "credit", "subtype": "credit card", "current_balance": 1250.0,
                  "latest_balance_update": ASOF}),
    "a2": ("i2", {"name": "Brokerage", "type": "investment", "subtype": "brokerage", "current_balance": 100000.0}),
    "a4": ("i3", {"name": "Jane Doe", "institution_name": "Coinbase", "type": "investment", "subtype": "crypto",
                  "current_balance": 40000.0}),
    "a5": ("i4", {"name": "Mortgage", "type": "loan", "subtype": "mortgage", "current_balance": -300000.0}),
    "a7": ("i6", {"name": "Single Family", "institution_name": "Zillow", "type": "real-estate",
                  "subtype": "real estate", "current_balance": 800000.0}),
    "a10": ("i1", {"name": "Side Account", "type": "depository", "subtype": "savings", "current_balance": 500.0}),
}
CATS = {
    "c_food": {"name": "Food & Drink", "emoji": "🍔", "color": "#F59E0B", "bg_color": "#FEF3C7"},
    "c_groc": {"name": "Groceries", "parent_category_id": "c_food", "emoji": "🛒", "bg_color": "#14b8a6"},
    "c_pay": {"name": "Paychecks", "emoji": "<b>", "color": "green"},  # neither is usable: left empty
    "c_ex": {"name": "Reimbursed", "excluded": True},
    "c_exk": {"name": "Work trips", "parent_category_id": "c_ex"},
    "c_int": {"name": "Interest"},  # unused: income by its name
}
TAGS = {"t1": {"name": "Vacation", "hex_color": "#f00"}, "t2": {"name": "tax deductible"}}


def T(acct, tid, day, amount, typ="regular", **kw):
    return (acct, tid, {"transaction_id": tid, "account_id": acct, "date": day, "amount": amount, "type": typ,
                        "pending": False, "user_deleted": False, "plaid_deleted": False, **kw})


TXS = [
    T("a1", "tx1", d(1), 45.10, category_id="c_groc", name="GREEN MKT #552", name_override="Green Market",
      user_note="weekly shop", tag_ids=["t1", "t2"]),
    T("a1", "tx2", d(3), -2500.0, "income", category_id="c_pay", name="Acme LLC Payroll"),
    T("a3", "tx3", d(5), 120.0, category_id="c_food", name="Bistro"),
    T("a3", "tx4", d(7), -20.0, category_id="c_food", name="Bistro refund"),
    T("a1", "tx5", d(10), 500.0, "internal_transfer", name="Payment to card"),
    T("a3", "tx6", d(12), -500.0, "internal_transfer", name="Payment received"),
    T("a1", "tx7", d(13), 75.0, "internal_transfer", name="To somewhere else"),
    T("a1", "tx8", d(14), 60.0, category_id="c_exk", name="Conference hotel"),
    T("a1", "tx9", d(15), 99.0, name="Deleted by you", user_deleted=True),
    T("a1", "tx10", d(15), 98.0, name="Deleted at the bank", plaid_deleted=True),
    T("a1", "tx11p", d(16), 30.0, name="Coffee", pending=True),
    T("a1", "tx11", d(17), 30.0, name="Coffee", pending_transaction_id="tx11p"),
    T("a1", "tx12", d(18), 100.0, category_id="c_food", name="Big shop", children_transaction_ids=["tx12a", "tx12b"]),
    T("a1", "tx12a", d(18), 60.0, category_id="c_groc", name="Big shop", parent_transaction_id="tx12"),
    T("a1", "tx12b", d(18), 40.0, category_id="c_food", name="Big shop", parent_transaction_id="tx12"),
    T("a4", "tx13", d(19), 10.0, name="Coinbase fee"),
    T("a10", "tx14", d(19), 11.0, name="In the clashing account"),
    T("a1", "tx15", d(20), -15.0, category_id="c_pay", name="Side gig"),
    T("a1", "tx16", d(21), -12.0, name="Money back"),
    T("a1", "tx17", d(22), 8.5, name="Tea", pending=True),
]
HISTORY = {  # account -> {day: current_balance}
    "a1": {(TODAY - timedelta(days=500)).isoformat(): 4000.0, (TODAY - timedelta(days=30)).isoformat(): 5000.0},
    "a3": {(TODAY - timedelta(days=20)).isoformat(): 900.0},
    "a5": {(TODAY - timedelta(days=60)).isoformat(): -305000.0},
}


def docs(txs=None, accts=None, cats=None):
    out = []
    for aid, (item, f) in (accts or ACCTS).items():
        out.append((f"items/{item}/accounts/{aid}", f))
    for cid, f in (cats if cats is not None else CATS).items():
        out.append((f"users/u1/categories/{cid}", f))
    for tid, f in TAGS.items():
        out.append((f"users/u1/tags/{tid}", f))
    item_of = {aid: item for aid, (item, _) in ACCTS.items()}
    for acct, tid, f in (TXS if txs is None else txs):
        out.append((f"items/{item_of[acct]}/accounts/{acct}/transactions/{tid}", f))
    for acct, days in HISTORY.items():
        for day, bal in days.items():
            out.append((f"items/{item_of[acct]}/accounts/{acct}/balance_history/{day}",
                        {"current_balance": bal, "available_balance": bal, "limit": None}))
    out.append(("users/u1/budgets/b1", {"amount": 400.0, "category_id": "c_food"}))  # not read
    return out


def write_cache(root, entries, name="000010.ldb"):
    main = root / "__FIRAPP_DEFAULT" / "copilot-production-22904.copilot-production-firestore" / "main"
    main.mkdir(parents=True, exist_ok=True)
    for old in main.glob("*.ldb"):
        old.unlink()
    write_table(main / name, [(_key(p), _doc(p, f)) for p, f in entries], seq=1)
    return root


@pytest.fixture()
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("COPILOT_DATA_DIR", str(tmp_path))
    return write_cache(tmp_path, docs())


def _s() -> Session:
    return Session(db.get_engine())


def _turn_on(s, transactions=True):
    for k, v in (("plugin:copilot_money", "1"), ("copilot_enabled", "1")):
        s.merge(Setting(key=k, value=v))
    s.commit()
    if transactions:
        cptx.set_on(s, True)


def _sync(s, root):
    sync = copilot.CopilotSync(s, root)
    sync.run()
    return sync


def _tx(s, ref) -> LedgerTx | None:
    return s.exec(select(LedgerTx).where(LedgerTx.source == "copilot", LedgerTx.source_ref == ref)).first()


# -- the reader -------------------------------------------------------------------------------------------------

def test_malformed_map_entries_are_skipped_not_raised():
    # A real cache had a document whose map entry carried its key as a varint: the whole read failed with
    # AttributeError ('int' object has no attribute 'decode'). Now that entry is skipped and the rest is read.
    bad_entry = _f(2, _vi(1, 7) + _f(2, _value("lost")))  # Document.fields entry, key written as a varint
    bad_map = _f(6, _f(1, _vi(1, 9) + _f(2, _value(1.0))) + _f(1, _f(1, b"ok") + _f(2, _value(2.0))))
    nested = _f(2, _f(1, b"meta") + _f(2, bad_map))
    junk_value = _f(2, _f(1, b"odd") + _f(2, _vi(17, 5)))  # a string field written as a varint
    raw = _doc("items/i1/accounts/a1/transactions/t1", {"name": "Tea", "amount": 3.5},
               extra=bad_entry + nested + junk_value)
    got = cl.maybe_document(raw)
    assert got is not None and got.fields["name"] == "Tea" and got.fields["amount"] == 3.5
    assert got.fields["meta"] == {"ok": 2.0} and got.fields["odd"] is None
    assert cl.maybe_document(b"\x12\x05\x0a\x03abc") is None  # no document name: nothing, and no exception
    assert cl.maybe_document(_f(2, _f(1, (PREFIX + "x/y").encode()) + b"\x15\x01")) is None  # truncated


def test_one_read_for_every_collection(cache, monkeypatch):
    calls = []
    real = cl.read_db

    def counting(folder, want=None):
        calls.append(1)
        return real(folder, want)

    monkeypatch.setattr(cl, "read_db", counting)
    got = cl.read_all(cache, cl.TX_COLLECTIONS + cl.HISTORY_COLLECTIONS)
    assert len(calls) == 1
    assert {k: len(v) for k, v in got.items()} == {"accounts": len(ACCTS), "items": 0, "transactions": len(TXS),
                                                   "categories": len(CATS), "tags": 2, "securities": 0, "history": 0,
                                                   "balance_history": 4}
    assert "budgets" not in got


# -- mapping ------------------------------------------------------------------------------------------------------

def test_amount_sign_for_every_type_and_account_kind():
    # Copilot (like Plaid): money out positive, money in negative. Coldbook: from the account's side.
    assert cptx.to_amount(45.1) == -45.1  # a purchase from checking, or a charge on a card: money out
    assert cptx.to_amount(-2500) == 2500.0  # a paycheck in, or a card payment received: money in
    assert cptx.to_amount(0.0) == 0.0 and str(cptx.to_amount(-0.0)) == "0.0"
    assert cptx.to_amount(45.1, "account") == 45.1
    food = cptx.CatInfo("c", "Food", None, False, "expense")
    pay = cptx.CatInfo("p", "Paychecks", None, False, "income")
    ex = cptx.CatInfo("x", "Reimbursed", None, True, "transfer")
    assert cptx.tx_type("regular", -45.1, food) == "expense"
    assert cptx.tx_type("regular", 20.0, food) == "expense"  # a refund nets against spending
    assert cptx.tx_type("regular", 12.0, None) == "expense"  # Copilot calls it regular, not income
    assert cptx.tx_type("regular", 15.0, pay) == "income"  # money in under an income category
    assert cptx.tx_type("regular", -15.0, pay) == "expense"
    assert cptx.tx_type("income", 2500.0, pay) == "income"
    assert cptx.tx_type("income", 2500.0, None) == "income"
    assert cptx.tx_type("internal_transfer", -500.0, None) == "transfer"
    assert cptx.tx_type("internal_transfer", 500.0, food) == "transfer"
    assert cptx.tx_type("regular", -60.0, ex) == "transfer" and cptx.tx_type("income", 60.0, ex) == "transfer"


def test_sign_convention_is_checked_on_the_data():
    plaid = [{"type": "income", "amount": -2500.0}, {"type": "income", "amount": -10.0}, {"type": "regular", "amount": 5}]
    flipped = [{"type": "income", "amount": 2500.0}, {"type": "income", "amount": 10.0}]
    assert cptx.detect_convention(plaid) == "plaid" and cptx.detect_convention(flipped) == "account"
    assert cptx.detect_convention([]) == "plaid"
    assert cptx.detect_convention([{"type": "income", "amount": 9.0, "user_deleted": True}]) == "plaid"


def test_pending_split_and_deleted_rows():
    rows = cptx.tx_rows([cl.FsDoc(f"items/i/accounts/{a}/transactions/{t}", f, None) for a, t, f in TXS])
    keep, skipped = cptx.select_rows(rows)
    ids = {t["_id"] for t in keep}
    assert {"tx9", "tx10", "tx11p", "tx12"}.isdisjoint(ids)
    assert {"tx11", "tx12a", "tx12b", "tx17"} <= ids  # the posted coffee, both split parts, a pending row on its own
    assert skipped == {"deleted": 2, "pending_duplicate": 1, "split_parent": 1}
    # A split whose parts aren't in the cache keeps its parent; a pending row that names its posted version goes.
    lone = [{"_id": "p", "children_transaction_ids": ["gone"]},
            {"_id": "q", "pending": True, "posted_transaction_id": "r"}, {"_id": "r"}]
    keep, skipped = cptx.select_rows(lone)
    assert [t["_id"] for t in keep] == ["p", "r"] and skipped["pending_duplicate"] == 1


def test_categories_parents_kinds_and_excluded():
    rows = cptx.tx_rows([cl.FsDoc(f"items/i/accounts/{a}/transactions/{t}", f, None) for a, t, f in TXS])
    cats = cptx.categories([cl.FsDoc(f"users/u/categories/{k}", f, None) for k, f in CATS.items()], rows)
    assert cats["c_groc"].parent == "c_food" and cats["c_food"].parent is None
    assert cats["c_food"].kind == cats["c_groc"].kind == "expense"
    assert cats["c_pay"].kind == "income"  # used by Copilot's income transactions
    assert cats["c_int"].kind == "income"  # unused: its name says so
    assert cats["c_ex"].excluded and cats["c_exk"].excluded and cats["c_exk"].kind == "transfer"
    deep = {"a": {"name": "A"}, "b": {"name": "B", "parent_category_id": "a"}, "c": {"name": "C", "parent_category_id": "b"}}
    flat = cptx.categories([cl.FsDoc(f"users/u/categories/{k}", f, None) for k, f in deep.items()], [])
    assert flat["c"].parent == "a"  # Coldbook has two levels: a third one sits under the top


def test_a_genmoji_category_shows_no_question_mark():
    """Copilot stores a red question mark as the emoji of a category drawn with an Apple Genmoji."""
    raw = {"g": {"name": "Gym", "emoji": "\u2753", "genmoji": "ABC-123"}, "q": {"name": "Quiz", "emoji": "\u2753"},
           "s": {"name": "Shop", "emoji": "\U0001f6cd\ufe0f", "genmoji": "DEF-456"}}
    cats = cptx.categories([cl.FsDoc(f"users/u/categories/{k}", f, None) for k, f in raw.items()], [])
    assert cats["g"].emoji is None  # the pill falls back to a dot in the category's color
    assert cats["q"].emoji == "\u2753"  # a question mark someone chose on purpose stays
    assert cats["s"].emoji == "\U0001f6cd\ufe0f"


def test_categories_and_tags_bring_their_emoji_and_color(client, cache):  # noqa: F811
    rows = cptx.tx_rows([cl.FsDoc(f"items/i/accounts/{a}/transactions/{t}", f, None) for a, t, f in TXS])
    cats = cptx.categories([cl.FsDoc(f"users/u/categories/{k}", f, None) for k, f in CATS.items()], rows)
    assert (cats["c_food"].emoji, cats["c_food"].color) == ("🍔", "#f59e0b")  # `color` first
    assert (cats["c_groc"].emoji, cats["c_groc"].color) == ("🛒", "#14b8a6")  # no `color`: `bg_color`
    assert (cats["c_pay"].emoji, cats["c_pay"].color) == (None, None)  # markup and a color name are ignored
    with _s() as s:
        _turn_on(s)
        _sync(s, cache)
        food = s.exec(select(Category).where(Category.source_ref == "c_food")).one()
        assert (food.emoji, food.color) == ("🍔", "#f59e0b")
        shown = {c["name"]: c for c in book.categories(s)}
        groc = next(k for k in shown["Food & Drink"]["children"] if k["name"] == "Groceries")
        assert groc["locked"] and (groc["show_emoji"], groc["show_color"]) == ("🛒", "#14b8a6")
        pay = shown["Paychecks"]
        assert pay["emoji"] is None and pay["show_color"].startswith("#")  # one picked by the name
        tags = {t.name: t for t in s.exec(select(Tag)).all()}
        assert tags["Vacation"].color == "#ff0000"  # Copilot's hex_color ("#f00")
        assert tags["tax deductible"].color.startswith("#")  # none in Copilot: one from the palette
        # A new color in Copilot follows on the next sync for its category, which is read-only here.
        root = write_cache(cache, docs(cats={**CATS, "c_food": {**CATS["c_food"], "color": "#22c55e", "emoji": "🥗"}}))
        _sync(s, root)
        s.refresh(food)
        assert (food.emoji, food.color) == ("🥗", "#22c55e")
    r = client.put(f"/api/book/categories/{food.id}", json={"color": "#000000"}, headers=H)
    assert r.status_code == 423


def test_transfer_pairing():
    day = date(2026, 3, 10)
    rows = [("out", 1, day, -500.0), ("in", 2, day + timedelta(days=2), 500.0),
            ("far", 2, day + timedelta(days=9), 500.0), ("same", 1, day, 500.0),
            ("x", 3, day, -75.0), ("y", 1, day + timedelta(days=1), 75.0), ("z", 4, day, 75.0)]
    pairs = cptx.pair_transfers(rows)
    assert pairs["out"] == "in" and pairs["in"] == "out"
    assert "far" not in pairs and "same" not in pairs  # too far apart; the same account
    assert pairs["x"] == "z"  # the closest date wins


# -- the mirror ---------------------------------------------------------------------------------------------------

def test_sync_mirrors_accounts_transactions_categories_and_tags(client, cache):  # noqa: F811
    with _s() as s:
        s.add(LedgerAccount(name="side account", category="cash"))  # a hand-kept account with the same name
        s.add(Tag(name="Tax Deductible"))
        s.commit()
        _turn_on(s)
        _sync(s, cache)
        accts = {a.source_ref: a for a in s.exec(select(LedgerAccount).where(LedgerAccount.source == "copilot")).all()}
        # Coinbase, the property and the clashing name aren't brought in; the brokerage and mortgage are.
        assert set(accts) == {"a1", "a3", "a2", "a5"}
        assert accts["a1"].category == "cash" and accts["a3"].category == "credit" and accts["a5"].category == "loan"

        tx1 = _tx(s, "tx1")
        assert (tx1.amount, tx1.type, tx1.payee, tx1.memo) == (-45.1, "expense", "Green Market", "weekly shop")
        groc = s.get(Category, tx1.category_id)
        food = s.get(Category, groc.parent_id)
        assert (groc.name, groc.source, groc.source_ref, food.name) == ("Groceries", "copilot", "c_groc", "Food & Drink")
        names = s.exec(select(Tag.name).join(LedgerTxTag, LedgerTxTag.tag_id == Tag.id)
                       .where(LedgerTxTag.tx_id == tx1.id)).all()
        assert sorted(names) == ["Tax Deductible", "Vacation"]  # merged with the existing tag, whatever the capitals
        assert len(s.exec(select(Tag)).all()) == 2

        assert (_tx(s, "tx2").amount, _tx(s, "tx2").type) == (2500.0, "income")
        assert (_tx(s, "tx3").amount, _tx(s, "tx3").type) == (-120.0, "expense")  # a card purchase: negative
        assert (_tx(s, "tx4").amount, _tx(s, "tx4").type) == (20.0, "expense")  # a refund on the card
        pay, got = _tx(s, "tx5"), _tx(s, "tx6")
        assert (pay.amount, got.amount, pay.type, got.type) == (-500.0, 500.0, "transfer", "transfer")
        assert pay.transfer_pair_id == got.id and got.transfer_pair_id == pay.id
        one = _tx(s, "tx7")
        assert one.type == "transfer" and one.transfer_pair_id is None
        assert _tx(s, "tx8").type == "transfer"  # excluded in Copilot
        assert _tx(s, "tx15").type == "income" and _tx(s, "tx16").type == "expense"
        assert _tx(s, "tx17").pending and not _tx(s, "tx11").pending
        for gone in ("tx9", "tx10", "tx11p", "tx12", "tx13", "tx14"):
            assert _tx(s, gone) is None, gone
        assert _tx(s, "tx12a").amount == -60.0 and _tx(s, "tx12b").amount == -40.0

        rep = cptx.report(s)
        assert rep["imported"] == 14 and rep["mirrored"] == 4 and rep["convention"] == "plaid"
        assert rep["skipped"] == {"deleted": 2, "pending_duplicate": 1, "split_parent": 1, "excluded_account": 1,
                                  "name_conflict": 1, "unreadable": 0}
        assert rep["conflicts"] == ["Side Account"] and rep["earliest"] == d(1) and rep["latest"] == d(22)
        per = {a["name"]: a["count"] for a in rep["accounts"]}
        assert per == {"Everyday Checking": 11, "Rewards Visa": 3}
        assert "Import older history" in rep["note"] and rep["pairs"] == 1

        # Balances: Copilot's current balance, and its history, the way the Accounts page keeps them.
        v = book.account_view(s, accts["a1"])
        assert v["balance"] == 6000.0 and v["locked"] and v["source_label"] == "Copilot Money"
        assert v["own_key"] == "copilot:a1" and not v["in_net_worth"] and v["counted_via_copilot"]
        assert book.account_view(s, accts["a3"])["balance"] == 1250.0  # owed
        assert book.account_view(s, accts["a5"])["balance"] == 300000.0
        pts = {p.date: p.balance for p in s.exec(select(BalancePoint).where(BalancePoint.account_id == accts["a1"].id)).all()}
        assert pts[TODAY - timedelta(days=500)] == 4000.0 and len(pts) == 3
        # Before the first point the balance works back from it (the opening balance), not from zero.
        assert book.balance_on(s, accts["a1"], TODAY - timedelta(days=500)) == 4000.0


def test_resync_upserts_removes_and_notes_survive(client, cache):  # noqa: F811
    with _s() as s:
        _turn_on(s)
        _sync(s, cache)
        tx3 = _tx(s, "tx3")
        book.set_overlay(s, tx3, "split with Jane", ["Shared"])
        n = len(s.exec(select(LedgerTx)).all())

        _sync(s, cache)  # nothing changed: nothing written twice
        assert len(s.exec(select(LedgerTx)).all()) == n

        # tx3 left the cache (Copilot keeps only recent months on the Mac): it stays, as history.
        changed = [t for t in TXS if t[1] != "tx3"]
        changed[0] = T("a1", "tx1", d(2), 47.0, category_id="c_groc", name="GREEN MKT", name_override="Green Market")
        write_cache(cache, docs(changed))
        _sync(s, cache)
        s.expire_all()
        assert _tx(s, "tx3") is not None and len(s.exec(select(LedgerTx)).all()) == n
        tx1 = _tx(s, "tx1")
        assert (tx1.amount, tx1.date.isoformat(), tx1.memo) == (-47.0, d(2), None)
        rep = cptx.report(s)
        assert (rep["removed"], rep["kept"], rep["imported"], rep["in_cache"]) == (0, 1, n, n - 1)

        # Deleted in Copilot: the cache says so, and it goes; the note waits for it.
        deleted = [t for t in TXS if t[1] != "tx3"] + [T("a3", "tx3", d(5), 120.0, name="Bistro", user_deleted=True)]
        write_cache(cache, docs(deleted))
        _sync(s, cache)
        s.expire_all()
        assert _tx(s, "tx3") is None and cptx.report(s)["removed"] == 1
        assert s.get(TxOverlay, ("copilot", "tx3")).note == "split with Jane"  # kept while it's gone

        write_cache(cache, docs())
        _sync(s, cache)
        back = book.tx_view(s, _tx(s, "tx3"))
        assert back["note"] == "split with Jane" and "Shared" in back["tags"]


def test_a_pending_row_that_left_the_cache_is_removed(client, cache):  # noqa: F811
    with _s() as s:
        _turn_on(s)
        _sync(s, cache)
        assert _tx(s, "tx17").pending
        write_cache(cache, docs([t for t in TXS if t[1] != "tx17"]))  # it posted under a new id (not cached yet)
        _sync(s, cache)
        s.expire_all()
        assert _tx(s, "tx17") is None and cptx.report(s)["kept"] == 0


def test_locked_rows_refuse_edits_but_take_notes(client, cache):  # noqa: F811
    with _s() as s:
        _turn_on(s)
        _sync(s, cache)
        tid, aid = _tx(s, "tx1").id, _tx(s, "tx1").account_id
        cid = _tx(s, "tx1").category_id
    assert client.put(f"/api/book/transactions/{tid}", json={"amount": -1}, headers=H).status_code == 423
    assert client.delete(f"/api/book/transactions/{tid}", headers=H).status_code == 423
    assert client.put(f"/api/book/accounts/{aid}", json={"name": "Mine now"}, headers=H).status_code == 423
    assert client.delete(f"/api/book/accounts/{aid}", headers=H).status_code == 423
    assert client.post("/api/book/transactions", json={"account_id": aid, "amount": -5, "payee": "x"},
                       headers=H).status_code == 423
    assert client.put(f"/api/book/categories/{cid}", json={"name": "Renamed"}, headers=H).status_code == 423
    r = client.put(f"/api/book/transactions/{tid}/note", json={"note": "mine", "tags": ["Household"]}, headers=H)
    assert r.status_code == 200, r.text


def test_name_conflict_is_reported_and_not_merged(client, cache):  # noqa: F811
    with _s() as s:
        mine = LedgerAccount(name="EVERYDAY checking ", category="cash", opening_balance=10.0)
        s.add(mine)
        s.commit()
        _turn_on(s)
        _sync(s, cache)
        rep = cptx.report(s)
        assert "Everyday Checking" in rep["conflicts"] and rep["skipped"]["name_conflict"] == 11
        assert s.exec(select(LedgerTx).where(LedgerTx.account_id == mine.id)).all() == []
        assert s.exec(select(LedgerAccount).where(LedgerAccount.source_ref == "a1")).first() is None
        assert s.get(LedgerAccount, mine.id).source == "manual"


def test_switch_off_removes_rows_but_keeps_notes(client, cache):  # noqa: F811
    with _s() as s:
        s.add(Tag(name="Tax Deductible"))
        s.commit()
        _turn_on(s)
        _sync(s, cache)
        book.set_overlay(s, _tx(s, "tx2"), "bonus month", [])
        assert client.put("/api/copilot/transactions", json={"enabled": False}, headers=H).json()["transactions"] is False
        s.expire_all()
        for model in (LedgerTx, LedgerAccount):
            assert s.exec(select(model).where(model.source == "copilot")).all() == []
        assert s.exec(select(Category).where(Category.source == "copilot")).all() == []
        assert [t.name for t in s.exec(select(Tag)).all()] == ["Tax Deductible"]  # yours stays, Copilot's went
        assert s.get(TxOverlay, ("copilot", "tx2")).note == "bonus month"
        assert s.exec(select(CopilotAccount)).all()  # the balances-only behavior is untouched
        assert not cptx.is_on(s) and cptx.report(s) is None
        # On again: the note comes back with the row.
        assert client.put("/api/copilot/transactions", json={"enabled": True}, headers=H).json()["transactions"]
        _sync(s, cache)
        assert book.tx_view(s, _tx(s, "tx2"))["note"] == "bonus month"
        # Turning the whole plugin off removes the mirror too.
        client.put("/api/plugins/copilot_money", json={"enabled": False}, headers=H)
        s.expire_all()
        assert s.exec(select(LedgerTx).where(LedgerTx.source == "copilot")).all() == []


def test_switch_needs_copilot_on(client):  # noqa: F811
    assert client.put("/api/copilot/transactions", json={"enabled": True}, headers=H).status_code == 409


# -- counted once ---------------------------------------------------------------------------------------------------

def test_net_worth_is_the_same_with_the_switch_on_or_off(client, cache):  # noqa: F811
    from app.services import networth

    with _s() as s:
        _turn_on(s, transactions=False)
        s.merge(Setting(key="own:businesses", value=json.dumps([{"id": "b1", "name": "Acme LLC", "pct": 50}])))
        s.merge(Setting(key="own:acct:copilot:a1", value=json.dumps({"include": True, "business": "b1"})))
        s.commit()
        _sync(s, cache)
        off = {v: client.get(f"/api/networth?view={v}").json() for v in ("all", "mine")}
        off_items = sorted((i["kind"], i["ref"], i["value_usd"]) for i in networth.items(s))
        cptx.set_on(s, True)
        _sync(s, cache)
        assert s.exec(select(LedgerAccount).where(LedgerAccount.source == "copilot")).all()
        on = {v: client.get(f"/api/networth?view={v}").json() for v in ("all", "mine")}
        on_items = sorted((i["kind"], i["ref"], i["value_usd"]) for i in networth.items(s))
    for v in ("all", "mine"):
        for k in ("net_worth_usd", "assets_usd", "liabilities_usd", "breakdown"):
            assert on[v][k] == off[v][k], (v, k)
        assert on[v]["ledger"] == []  # the mirrors aren't listed (or counted) a second time
    assert on_items == off_items  # the same items, refs (copilot:<id>) and values: history stays one line
    assert ("copilot", "copilot:a1", 6000.0) in on_items
    assert on["all"]["net_worth_usd"] == 6000 + 100000 + 500 - 1250 - 300000 + 800000
    # The Accounts page shows the mirror with the Copilot account's share (the same ownership key).
    acc = client.get("/api/book/accounts?view=mine").json()
    chk = next(a for g in acc["groups"] for a in g["accounts"] if a["name"] == "Everyday Checking")
    assert chk["key"] == "copilot:a1" and chk["business_name"] == "Acme LLC" and chk["balance"] == 3000.0
    assert chk["locked"] and chk["source_label"] == "Copilot Money"


def test_snapshots_keep_one_item_per_copilot_account(client, cache):  # noqa: F811
    from app.services import history

    with _s() as s:
        _turn_on(s)
        _sync(s, cache)
        history.take_snapshot(s)
        refs = [(r.kind, r.ref) for r in s.exec(select(Snapshot).where(Snapshot.day == TODAY)).all()]
        assert ("copilot", "copilot:a1") in refs
        assert not [r for r in refs if r[0] == "ledger"]  # no second item for a mirrored account


# -- spending -------------------------------------------------------------------------------------------------------

def test_spending_counts_copilot_expenses_and_leaves_transfers_out(client, cache):  # noqa: F811
    with _s() as s:
        _turn_on(s)
        _sync(s, cache)
        r = sp.report(s, period="custom", start=D0, end=TODAY, compare="none", today=TODAY)
    # Expenses: 45.10 + 120 - 20 (refund) + 30 (posted coffee) + 60 + 40 (split parts) - 12 (money back) + 8.50
    # pending + 11 (the savings account, mirrored here: no name clashes with it)
    assert r["headline"]["spending"]["value"] == round(45.10 + 120 - 20 + 30 + 60 + 40 - 12 + 8.5 + 11, 2)
    assert r["headline"]["income"]["value"] == 2515.0  # the paycheck and the side gig
    rec = r["reconciliation"]
    assert rec["transfers"] == round(-500 + 500 - 75 - 60, 2)  # the card payment, a one-sided transfer, excluded
    assert {c["name"] for c in r["spending"]["categories"]} >= {"Food & Drink"}
    assert "Reimbursed" not in {c["name"] for c in r["spending"]["categories"]}
    food = next(c for c in r["spending"]["categories"] if c["name"] == "Food & Drink")
    assert food["amount"] == round(45.10 + 120 - 20 + 60 + 40, 2)
    assert r["pending_usd"]["count"] == 1


# -- history backfill -----------------------------------------------------------------------------------------------

def test_balance_history_backfill(client, cache):  # noqa: F811
    from app.services import history

    first_live = TODAY - timedelta(days=10)
    with _s() as s:
        _turn_on(s, transactions=False)
        s.add(Snapshot(day=first_live, kind="copilot", ref="copilot:a1", label="Everyday Checking", category="cash",
                       value_usd=5900.0))
        mine = Snapshot(day=TODAY - timedelta(days=40), kind="copilot", ref="copilot:a1", label="x", category="cash",
                        value_usd=1.0, backfilled=True)  # already there: never overwritten
        s.add(mine)
        s.commit()
        assert history.copilot_backfill_needed(s)
        sync = _sync(s, cache)
        assert sync.errors == {} and not history.copilot_backfill_needed(s)
        rows = {(r.ref, r.day): r for r in s.exec(select(Snapshot).where(Snapshot.backfilled == True)).all()}  # noqa: E712
        chk = {day: r.value_usd for (ref, day), r in rows.items() if ref == "copilot:a1"}
        assert max(chk) == first_live - timedelta(days=1)  # only before its first live day
        assert chk[TODAY - timedelta(days=40)] == 1.0
        assert chk[TODAY - timedelta(days=31)] == 4000.0 and chk[TODAY - timedelta(days=30)] == 5000.0  # carried
        assert chk[first_live - timedelta(days=1)] == 5000.0
        assert TODAY - timedelta(days=500) <= min(chk) < TODAY - timedelta(days=493)  # weekly back to the first point
        weekly = [x for x in chk if x < first_live - timedelta(days=history.DAILY_DAYS)]
        assert weekly and all((b - a).days == 7 for a, b in zip(weekly, weekly[1:]))
        # Debts negative, like the live rows; the card starts at its first point.
        loan = {day: r.value_usd for (ref, day), r in rows.items() if ref == "copilot:a5"}
        assert set(loan.values()) == {-305000.0} and max(loan) == TODAY - timedelta(days=1)
        card = {day: r.value_usd for (ref, day), r in rows.items() if ref == "copilot:a3"}
        assert set(card.values()) == {-900.0} and min(card) == TODAY - timedelta(days=20)
        assert not [ref for ref, _ in rows if ref in ("copilot:a4", "copilot:a7")]  # Coinbase; the property
        live = s.exec(select(Snapshot).where(Snapshot.backfilled == False)).all()  # noqa: E712
        assert [r.value_usd for r in live] == [5900.0]
        # Once: a second sync adds nothing. Turning Copilot on again runs it again.
        n = len(rows)
        _sync(s, cache)
        assert len(s.exec(select(Snapshot)).all()) == n + 1
        copilot.set_enabled(s, True)
        assert history.copilot_backfill_needed(s)


# -- a failing step ----------------------------------------------------------------------------------------------

def test_a_failing_transactions_step_leaves_the_rest_of_the_sync_alone(client, cache, monkeypatch):  # noqa: F811
    from app.models import Source, SyncState
    from app.services import sync as syncmod

    with _s() as s:
        _turn_on(s)
        _sync(s, cache)
        before = len(s.exec(select(LedgerTx).where(LedgerTx.source == "copilot")).all())

        def boom(self):
            raise RuntimeError("Jane Doe 1234.56")  # whatever it says, it isn't shown or logged

        monkeypatch.setattr(cptx.Mirror, "run", boom)
        newer = dict(ACCTS)
        newer["a1"] = ("i1", dict(ACCTS["a1"][1], current_balance=7000.0))
        write_cache(cache, docs(accts=newer))
        st = syncmod.run_sync(s, specs=[], clients={"COPILOT": cache})
        assert st.status == "partial"
        err = syncmod.sync_errors(s)["COPILOT"]
        assert "Transactions couldn't be read" in err and "1234" not in err
        s.expire_all()
        assert s.get(CopilotAccount, "a1").balance == 7000.0  # the balances were still saved
        assert len(s.exec(select(LedgerTx).where(LedgerTx.source == "copilot")).all()) == before
        assert cptx.report(s)["error"].startswith("Transactions couldn't be read")
        assert s.get(SyncState, Source.LEDGER).status == "partial"


@pytest.mark.parametrize("remembers", ["nothing", "today"])
def test_accounts_without_a_history_in_copilot_keep_past_balances(client, tmp_path, monkeypatch, remembers):  # noqa: F811
    """A loan you update by hand in Copilot has no balance history there, or only its latest entry: what earlier syncs
    saw is kept, one point per change, and typed-in statement balances and terms survive every sync."""
    from app.services import loans

    monkeypatch.setenv("COPILOT_DATA_DIR", str(tmp_path))
    monkeypatch.setitem(HISTORY, "a5", {})

    def put(balance):
        if remembers == "today":
            monkeypatch.setitem(HISTORY, "a5", {TODAY.isoformat(): balance})
        accts = {k: (item, dict(f)) for k, (item, f) in ACCTS.items()}
        accts["a5"][1]["current_balance"] = balance
        accts["a5"][1].pop("latest_balance_update", None)
        write_cache(tmp_path, docs(accts=accts))

    def points(s):
        a = s.exec(select(LedgerAccount).where(LedgerAccount.source_ref == "a5")).one()
        return a, [(p.date, p.balance) for p in s.exec(select(BalancePoint).where(
            BalancePoint.account_id == a.id).order_by(BalancePoint.date)).all()]

    with _s() as s:
        _turn_on(s)
        for back, v in ((9, -303000.0), (8, -303000.0), (3, -302000.0)):  # what the daily history recorded
            s.add(Snapshot(day=TODAY - timedelta(days=back), kind="copilot", ref="copilot:a5", label="Mortgage",
                           category="loan", asset="USD", value_usd=v))
        s.commit()
        put(302000.0)
        _sync(s, tmp_path)
        a, pts = points(s)
        assert pts == [(TODAY - timedelta(days=9), 303000.0), (TODAY - timedelta(days=3), 302000.0), (TODAY, 302000.0)]
        loans.save_terms(s, a, {"rate_pct": 6.0, "payment": 2500.0})
        loans.add_balance(s, a, TODAY - timedelta(days=60), 304000.0)
        put(301000.0)
        _sync(s, tmp_path)
        a, pts = points(s)
        assert pts[-1] == (TODAY, 301000.0) and len(pts) == 3
        x = loans.loan_view(s, a)["analysis"]
        assert [p["balance"] for p in x["points"]] == [304000.0, 303000.0, 302000.0, 301000.0]
        assert x["changed_on"] == TODAY.isoformat() and x["ahead"]["months"] > 0

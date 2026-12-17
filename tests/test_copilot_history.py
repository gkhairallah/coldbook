"""Older Copilot history from Copilot's CSV export: reading the file, matching accounts, skipping what is already
here, categories / tags / notes / transfers, a new closed account for an unmatched one, the live mirror keeping its
history and taking over exported rows, and Undo. Every row is made up."""
from datetime import date, timedelta

from sqlmodel import select

from app.models import Category, ImportBatch, LedgerAccount, LedgerTx, LedgerTxTag, Tag
from app.plugins.copilot_money import history
from app.plugins.copilot_money import transactions as cptx
from app.services import ledger as book
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)
from tests.test_copilot_transactions import (D0, T, TXS, _s, _sync, _turn_on, _tx, cache, d, docs,  # noqa: F401
                                             write_cache)

HEAD = "date,name,amount,status,category,parent category,excluded,tags,type,account,account mask,note,recurring\n"


def old(n: int) -> str:
    return (D0 - timedelta(days=400 - n)).isoformat()


def csv_text() -> str:
    rows = [
        # Older than the cache: imported.
        f"{old(1)},Corner Cafe,12.50,posted,Coffee Shops,Food & Drink,false,\"Vacation, Jane\",regular,Everyday Checking,1111,latte,\n",
        f"{old(2)},Acme LLC Payroll,-2500.00,posted,,,true,,income,Everyday Checking,1111,,\n",
        f"{old(3)},Payment to card,300.00,posted,,,true,,internal transfer,Everyday Checking,1111,,\n",
        f"{old(3)},Payment received,-300.00,posted,,,true,,internal transfer,Rewards Visa,2222,,\n",
        f"{old(4)},Bookshop,20.00,posted,Shops,,false,,regular,Rewards\u00a0Visa,2222,,\n",
        f"{old(5)},Old pending,5.00,pending,,,false,,regular,Rewards Visa,2222,,\n",
        # An account Coldbook doesn't have.
        f"{old(6)},Gift,40.00,posted,Gifts,,false,,regular,Closed Card,9999,,\n",
        # Already here from the live mirror (tx1: $45.10 at Green Market on d(1)).
        f"{d(1)},Green Market,45.10,posted,Groceries,Food & Drink,false,,regular,Everyday Checking,1111,,\n",
        # Not in the cache yet: imported now, taken over by the mirror later.
        f"{d(30)},Hardware store,26.92,posted,Home,,false,,regular,Everyday Checking,1111,cords,\n",
    ]
    return HEAD + "".join(rows)


def test_parse_reads_the_export_and_its_sign():
    p = history.parse(csv_text().encode("utf-8-sig"))
    assert len(p.rows) == 9 and p.convention == "plaid" and p.bad == 0
    first = p.rows[0]
    assert (first.tags, first.note, first.type, first.parent) == (["Vacation", "Jane"], "latte", "regular", "Food & Drink")
    assert history.to_amount(first, p.convention) == -12.5
    assert len(p.accounts) == 3  # the non-breaking space doesn't make a second Rewards Visa


def test_not_a_copilot_export():
    import pytest

    with pytest.raises(history.HistoryError, match="Copilot transactions export"):
        history.parse(b"when,what\n2024-01-01,x\n")


def test_import_older_history(client, cache):  # noqa: F811
    with _s() as s:
        _turn_on(s)
        _sync(s, cache)
        n_before = len(s.exec(select(LedgerTx)).all())

    r = client.post("/api/book/copilot-history/inspect?name=transactions.csv", content=csv_text().encode(), headers=H)
    assert r.status_code == 200, r.text
    plan = r.json()
    by = {a["name"].replace("\u00a0", " "): a for a in plan["accounts"]}
    with _s() as s:
        everyday = s.exec(select(LedgerAccount).where(LedgerAccount.name == "Everyday Checking")).one()
    assert by["Everyday Checking"]["target"] == everyday.id
    assert (by["Everyday Checking"]["new"], by["Everyday Checking"]["already"]) == (4, 1)
    assert by["Rewards Visa"]["pending"] == 1 and by["Rewards Visa"]["new"] == 2
    assert by["Closed Card"]["target"] == "skip"

    mapping = {a["key"]: a["target"] for a in plan["accounts"]}
    mapping[by["Closed Card"]["key"]] = "new"
    c = client.post("/api/book/copilot-history/counts", json={"token": plan["token"], "mapping": mapping}, headers=H)
    assert {a["key"]: a["new"] for a in c.json()["accounts"]}[by["Closed Card"]["key"]] == 1

    r = client.post("/api/book/copilot-history/run", json={"token": plan["token"], "mapping": mapping}, headers=H)
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["new"], out["already_here"], out["pending"], out["accounts"], out["pairs"]) == (7, 1, 1, 1, 1)

    with _s() as s:
        assert len(s.exec(select(LedgerTx)).all()) == n_before + 7
        cafe = s.exec(select(LedgerTx).where(LedgerTx.payee == "Corner Cafe")).one()
        assert (cafe.amount, cafe.memo, cafe.source, cafe.type) == (-12.5, "latte", "copilot", "expense")
        assert cafe.source_ref.startswith("csv:")
        cat = s.get(Category, cafe.category_id)
        assert (cat.name, s.get(Category, cat.parent_id).name) == ("Coffee Shops", "Food & Drink")
        assert s.get(Category, cat.parent_id).source == "copilot"  # the mirror's own parent, not a copy
        tags = s.exec(select(Tag.name).join(LedgerTxTag, LedgerTxTag.tag_id == Tag.id)
                      .where(LedgerTxTag.tx_id == cafe.id)).all()
        assert sorted(tags) == ["Jane", "Vacation"]
        pay = s.exec(select(LedgerTx).where(LedgerTx.payee == "Acme LLC Payroll", LedgerTx.date == date.fromisoformat(old(2)))).one()
        assert (pay.amount, pay.type) == (2500.0, "income")
        a, b = (s.exec(select(LedgerTx).where(LedgerTx.payee == p, LedgerTx.date == date.fromisoformat(old(3)))).one()
                for p in ("Payment to card", "Payment received"))
        assert a.transfer_pair_id == b.id and b.transfer_pair_id == a.id
        closed = s.exec(select(LedgerAccount).where(LedgerAccount.name == "Closed Card")).one()
        assert closed.closed and closed.category == "credit" and closed.source == "import"
        assert book.tx_view(s, cafe)["locked"]

    # The same file again: everything is already here.
    r = client.post("/api/book/copilot-history/inspect?name=transactions.csv", content=csv_text().encode(), headers=H)
    assert sum(a["new"] for a in r.json()["accounts"] if a["target"] != "skip") == 0

    # The mirror keeps the exported rows, and takes one over when Copilot's cache shows it.
    write_cache(cache, docs(TXS + [T("a1", "tx99", d(30), 26.92, name="Hardware store", user_note="cords")]))
    with _s() as s:
        _sync(s, cache)
        s.expire_all()
        hw = _tx(s, "tx99")
        assert hw is not None and hw.import_batch_id is None
        assert len(s.exec(select(LedgerTx).where(LedgerTx.payee == "Hardware store")).all()) == 1
        assert s.exec(select(LedgerTx).where(LedgerTx.payee == "Corner Cafe")).first() is not None
        rep = cptx.report(s)
        assert rep["adopted"] == 1 and rep["removed"] == 0

    # Undo removes what the import added (the row the mirror took over is the mirror's now).
    with _s() as s:
        bid = s.exec(select(ImportBatch).where(ImportBatch.kind == "copilot_csv")).one().id
    r = client.post(f"/api/book/imports/{bid}/undo", headers=H)
    assert r.status_code == 200, r.text
    with _s() as s:
        assert s.exec(select(LedgerTx).where(LedgerTx.payee == "Corner Cafe")).first() is None
        assert s.exec(select(LedgerAccount).where(LedgerAccount.name == "Closed Card")).first() is None
        assert _tx(s, "tx99") is not None


def test_history_needs_copilot_transactions_on(client):  # noqa: F811
    r = client.post("/api/book/copilot-history/inspect?name=t.csv", content=csv_text().encode(), headers=H)
    assert r.status_code == 409

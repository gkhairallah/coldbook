"""Split transactions (TxSplit; app/services/ledger.py set_split, /api/book/transactions/{id}/split): lines that
make exactly 100% of the amount, counted by Spending and budgets instead of the transaction's category."""
from datetime import date

import pytest
from sqlmodel import select

from app.models import Category, LedgerTx, TxSplit
from app.services import budgets as bd
from app.services import ledger as book
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)
from tests.test_spending import _acct, _cats, _report, _row, _session, _tx

B = "/api/book"
DAY = date(2026, 6, 10)


def test_lines_must_make_exactly_100_percent(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        tx = s.get(LedgerTx, _tx(s, _acct(s), DAY, -100, c["Food/Groceries"]))
        for bad in ([{"amount": 100}], [{"amount": 60}, {"amount": 50}], [{"amount": 60}, {"amount": 30}],
                    [{"amount": 100}, {"amount": 0}]):
            with pytest.raises(ValueError):
                book.set_split(s, tx, bad)
        rows = book.set_split(s, tx, [{"category_id": c["Food/Groceries"], "amount": 70},
                                      {"category_id": c["Shopping"], "amount": "30", "memo": "Batteries"}])
        assert [x.amount for x in rows] == [-70, -30]  # the transaction's sign
        assert s.get(LedgerTx, tx.id).amount == -100  # the row itself is unchanged


def test_spending_and_budgets_count_the_lines(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        tx = s.get(LedgerTx, _tx(s, a, DAY, -100, c["Food/Groceries"], payee="Big Store"))
        book.set_split(s, tx, [{"category_id": c["Food/Groceries"], "amount": 70},
                               {"category_id": c["Shopping"], "amount": 30}])
        r = _report(s, period="this_month", today=date(2026, 6, 20))
        assert _row(r["spending"], "Food")["amount"] == 70 and _row(r["spending"], "Shopping")["amount"] == 30
        assert r["headline"]["spending"]["value"] == 100 and r["count"] == 1
        assert r["payees"][0]["count"] == 1
        only = _report(s, period="this_month", today=date(2026, 6, 20), category=[c["Shopping"]])
        assert only["headline"]["spending"]["value"] == 30
        bd.set_budget(s, c["Shopping"], 50, start=date(2026, 6, 1))
        v = bd.month_view(s, date(2026, 6, 1), today=date(2026, 6, 20))
        assert next(x for x in v["budgets"] if x["name"] == "Shopping")["spent"] == 30


def test_stale_lines_are_set_aside(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        tx = s.get(LedgerTx, _tx(s, _acct(s), DAY, -100, c["Food/Groceries"]))
        book.set_split(s, tx, [{"category_id": c["Shopping"], "amount": 40}, {"amount": 60}])
        tx.amount = -120  # its source changed it
        s.add(tx)
        s.commit()
        view = book.tx_view(s, tx)
        assert view["split"] is None and view["split_stale"]
        r = _report(s, period="this_month", today=date(2026, 6, 20))
        assert _row(r["spending"], "Food")["amount"] == 120


def test_transfers_cant_be_split_and_deleting_removes_lines(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        tr = s.get(LedgerTx, _tx(s, a, DAY, -100, typ="transfer"))
        with pytest.raises(ValueError):
            book.set_split(s, tr, [{"amount": 50}, {"amount": 50}])
        tx = s.get(LedgerTx, _tx(s, a, DAY, -100, c["Shopping"]))
        book.set_split(s, tx, [{"category_id": c["Shopping"], "amount": 50}, {"category_id": c["Food"], "amount": 50}])
        book.delete_category(s, s.get(Category, c["Food"]), reassign_to=c["Food/Groceries"])
        assert {x.category_id for x in s.exec(select(TxSplit)).all()} == {c["Shopping"], c["Food/Groceries"]}
        book.delete_tx(s, tx)
        assert not s.exec(select(TxSplit)).all()


def test_api(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        tid = _tx(s, _acct(s), DAY, -80, c["Shopping"])
    body = {"lines": [{"category_id": c["Shopping"], "amount": 50}, {"category_id": c["Food/Groceries"], "amount": 30}]}
    r = client.put(f"{B}/transactions/{tid}/split", json=body, headers=H)
    assert r.status_code == 200 and [x["amount"] for x in r.json()["split"]] == [-50, -30]
    got = client.get(f"{B}/transactions", params={"category_id": c["Food/Groceries"]}, headers=H).json()
    assert [t["id"] for t in got["transactions"]] == [tid]  # found by a line's category
    body["lines"][1]["amount"] = 40
    assert client.put(f"{B}/transactions/{tid}/split", json=body, headers=H).status_code == 400
    assert client.delete(f"{B}/transactions/{tid}/split", headers=H).json()["split"] is None


def test_a_category_a_split_line_uses_is_kept_by_source_cleanups(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        tx = s.get(LedgerTx, _tx(s, _acct(s), DAY, -100, c["Food/Groceries"]))
        assert c["Shopping"] not in book.budgeted_category_ids(s)
        book.set_split(s, tx, [{"category_id": c["Food/Groceries"], "amount": 70},
                               {"category_id": c["Shopping"], "amount": 30}])
        assert c["Shopping"] in book.budgeted_category_ids(s)  # Copilot / workbook cleanups keep it as yours

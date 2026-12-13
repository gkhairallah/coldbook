"""The Excel workbook of the Accounts page (app/services/workbook.py, /api/book/workbook/..., /api/book/imports):
reading the format, the one-time import and its undo, the export, and the linked workbook. Every file is made
here with openpyxl; none is kept in the repository."""
import io
import json
import ntpath
import os
import posixpath
from datetime import date, datetime, timedelta

import pytest
from openpyxl import Workbook, load_workbook
from sqlmodel import Session, select

from app import db, demo
from app.config import Settings
from app.models import (BalancePoint, Category, Holding, ImportBatch, LedgerAccount, LedgerTx, LedgerTxTag, Setting,
                        Tag, TxOverlay)
from app.services import ledger as book
from app.services import sync as sync_mod
from app.services import workbook as wb
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)

B = "/api/book"
RAW = {**H, "Content-Type": "application/octet-stream"}
TODAY = date.today()
D1, D2, D3 = (TODAY - timedelta(days=n) for n in (30, 20, 10))

ACCOUNTS = ["Name", "Type", "Institution", "Currency", "Opening balance", "Opening date", "Owner", "Notes"]
TX = ["Date", "Account", "Amount", "Payee", "Category", "Tags", "Memo", "Transfer to account", "ID"]


def xlsx(**sheets) -> bytes:
    """A workbook from {sheet name: rows}; underscores in a name stand for spaces."""
    w = Workbook()
    w.remove(w.active)
    for name, rows in sheets.items():
        ws = w.create_sheet(name.replace("_", " "))
        for r in rows:
            ws.append(list(r))
    out = io.BytesIO()
    w.save(out)
    return out.getvalue()


def simple(tx_rows=(), accounts=(("Checking", "Cash"), ("Savings", "Cash")), **more) -> bytes:
    return xlsx(Accounts=[["Name", "Type", "Institution"], *accounts], Transactions=[TX, *tx_rows], **more)


def _session() -> Session:
    return Session(db.get_engine())


def _post(client, path, data, name="book.xlsx"):  # noqa: F811
    return client.post(f"{B}/workbook/{path}", content=data, params={"name": name}, headers=RAW)


def _preview(client, data, name="book.xlsx"):  # noqa: F811
    r = _post(client, "preview", data, name)
    assert r.status_code == 200, r.text
    return r.json()


def _import(client, data, name="book.xlsx"):  # noqa: F811
    r = _post(client, "import", data, name)
    assert r.status_code == 200, r.text
    return r.json()


def _counts(report, key):
    sh = next(s for s in report["sheets"] if s["key"] == key)
    return tuple(sh[k] for k in ("new", "changed", "unchanged", "removed", "skipped"))


def _problems(report, level=None):
    return [(p["sheet"], p["row"], p["column"]) for p in report["problems"] if level in (None, p["level"])]


def _txs(client, **params):  # noqa: F811
    return client.get(f"{B}/transactions", params={"limit": 200, **params}).json()["transactions"]


def _rows() -> dict:
    with _session() as s:
        return {m.__name__: len(s.exec(select(m)).all())
                for m in (LedgerAccount, LedgerTx, Category, Tag, LedgerTxTag, Holding, BalancePoint, ImportBatch, Setting)}


def _link(client, path):  # noqa: F811
    r = client.put(f"{B}/workbook/link", json={"path": str(path)}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def _write(path, data: bytes, bump: int = 0):
    path.write_bytes(data)
    if bump:  # a later save, whatever the clock's resolution
        t = path.stat().st_mtime + bump
        os.utime(path, (t, t))
    return path


# ---------------------------------------------------------------------------
# Reading the format
# ---------------------------------------------------------------------------


def test_cells_dates_and_amounts_in_the_ways_people_type_them():
    for text, want in [("2026-03-09", date(2026, 3, 9)), ("3/9/2026", date(2026, 3, 9)), ("03/09/26", date(2026, 3, 9)),
                       ("25/3/2026", date(2026, 3, 25)), ("2026/3/9", date(2026, 3, 9)), ("Mar 9, 2026", date(2026, 3, 9)),
                       ("9 March 2026", date(2026, 3, 9)), ("2026-03-09 00:00:00", date(2026, 3, 9)),
                       (datetime(2026, 3, 9, 14, 5), date(2026, 3, 9)), (date(2026, 3, 9), date(2026, 3, 9)),
                       (46090, date(2026, 3, 9)), ("", None), (None, None)]:
        assert wb.to_date(text) == want, text
    for bad in ("13/45/2026", "soon", "2026-02-30", 12, True, "1/1/1800"):
        with pytest.raises(ValueError):
            wb.to_date(bad)
    for text, want in [(12.5, 12.5), (-3, -3.0), ("$1,234.50", 1234.5), ("(45.00)", -45.0), ("-$12", -12.0), ("12-", -12.0),
                       ("1.234,56 EUR", 1234.56), ("12,5", 12.5), ("1,250", 1250.0), ("+7", 7.0), ("USD 1 000.25", 1000.25),
                       ("£3", 3.0), ("−4.10", -4.1), ("", None), ("-", None), (None, None)]:
        assert wb.to_number(text) == want, text
    for bad in ("abc", "1.2.3", True, float("nan"), "12 or so 5x.y"):
        with pytest.raises(ValueError):
            wb.to_number(bad)


def test_sheets_and_columns_are_found_by_name_whatever_the_order_case_and_punctuation(client):  # noqa: F811
    data = xlsx(
        Summary=[["My own sheet", 1], ["ignored", 2]],
        ACCOUNTS=[["Notes", " account  NAME ", "Colour", "Account-Type:", "Bank"],
                  ["main one", "Checking", "blue", "cash", "First Example Bank"], [None, "Broker", None, "Investment", None]],
        transactions=[["AMOUNT", "description", "date", "Notes", "account", "Extra"],
                      [-12.5, "Corner Grocery", D1, "weekly shop", "Checking", "x"]],
        Positions=[["Ticker", "Shares", "Account", "Last price"], ["vti", 3, "Broker", "$250.00"], ["BND", "1,5", "Broker", None]],
        Balance=[["As of", "Account", "Value"], [D2, "Checking", "1,000.00"]],
        Category=[["Type", "Category", "Group"], ["expense", "Dining", None], ["Expense", "Cafes", "Dining"]],
    )
    r = _import(client, data)
    assert r["errors"] == 0 and r["problem_count"] == 0
    assert [_counts(r, k)[0] for k in ("accounts", "transactions", "balances", "holdings", "categories")] == [2, 1, 1, 2, 2]
    accounts = {a["name"]: a for a in client.get(f"{B}/accounts").json()["accounts"]}
    chk = client.get(f"{B}/accounts/{accounts['Checking']['id']}").json()
    assert (chk["institution"], chk["notes"], chk["source"], chk["locked"]) == ("First Example Bank", "main one", "import", False)
    (t,) = _txs(client)
    assert (t["payee"], t["memo"], t["amount"], t["date"], t["account"]) == ("Corner Grocery", "weekly shop", -12.5, D1.isoformat(), "Checking")
    brk = client.get(f"{B}/accounts/{accounts['Broker']['id']}").json()
    assert [(h["symbol"], h["quantity"], h["price"]) for h in brk["holdings"]] == [("BND", 1.5, None), ("VTI", 3.0, 250.0)]
    assert chk["balances"][0]["balance"] == 1000.0
    cats = {c["name"]: c for c in client.get(f"{B}/categories").json()["categories"]}
    assert [k["name"] for k in cats["Dining"]["children"]] == ["Cafes"]


def test_the_headings_can_sit_below_a_title_within_the_first_ten_rows(client):  # noqa: F811
    data = xlsx(Accounts=[["Household accounts 2026"], [], ["kept by", "Jane Doe"], ["Name", "Type"], ["Checking", "Cash"]],
                Transactions=[[], ["Register"], [], ["Date", "Account", "Amount", "Payee"], [D1, "Checking", -5, "Kiosk"]])
    r = _preview(client, data)
    assert _counts(r, "accounts") == (1, 0, 0, 0, 0) and _counts(r, "transactions") == (1, 0, 0, 0, 0) and not r["problems"]
    # Headings further down than row 10, or a required one missing: that sheet is not read, the others are.
    late = xlsx(Accounts=[["Name", "Type"], ["Checking", "Cash"]], Transactions=[*[["x"]] * 11, ["Date", "Account", "Amount"], [D1, "Checking", 1]],
                Balances=[["Date", "Account"], [D1, "Checking"]])
    r = _preview(client, late)
    assert _counts(r, "accounts")[0] == 1 and _counts(r, "transactions") == (0, 0, 0, 0, 0)
    assert _problems(r) == [("Transactions", None, None), ("Balances", None, None)]
    assert "Date, Account, Amount" in r["problems"][0]["message"]


def test_text_dates_text_amounts_and_bad_cells_row_by_row(client):  # noqa: F811
    data = simple([
        ["3/9/2026", "Checking", "(1,250.00)", "Rent"],
        ["2026-03-10", "Checking", "$45.10", "Refund"],
        ["someday", "Checking", -1, "Bad date"],
        [D1, "Checking", "lots", "Bad amount"],
        [D1, None, -2, "No account"],
        [D1, "Checking", 0, "Zero"],
        [D1, "Checking", -3, "Fine", None, None, None, None, None],
    ])
    r = _import(client, data)
    assert _counts(r, "transactions") == (3, 0, 0, 0, 4)
    assert _problems(r) == [("Transactions", 4, "Date"), ("Transactions", 5, "Amount"), ("Transactions", 6, "Account"), ("Transactions", 7, "Amount")]
    assert '"someday" isn\'t a date' in r["problems"][0]["message"] and "isn't a number" in r["problems"][1]["message"]
    assert sorted((t["date"], t["amount"]) for t in _txs(client)) == [("2026-03-09", -1250.0), ("2026-03-10", 45.1), (D1.isoformat(), -3.0)]


def test_a_formula_with_no_stored_result_is_reported_not_read_as_empty(client):  # noqa: F811
    data = simple([[D1, "Checking", "=-10*2", "Formula"], [D1, "Checking", -5, "Plain", None, None, "=A1"], [D1, "Checking", "#REF!", "Broken"]])
    r = _import(client, data)  # openpyxl writes formulas without their results, like a file never opened in Excel
    assert _counts(r, "transactions") == (1, 0, 0, 0, 2)
    assert _problems(r, "error") == [("Transactions", 2, "Amount"), ("Transactions", 4, "Amount")]
    assert "Open and save the file in Excel" in r["problems"][0]["message"]
    assert _problems(r, "warning") == [("Transactions", 3, "Memo")]  # an optional cell: the row is still read
    assert [(t["payee"], t["memo"]) for t in _txs(client)] == [("Plain", None)]


def test_accounts_and_categories_named_on_a_row_are_made_with_a_warning(client):  # noqa: F811
    client.get(f"{B}/categories")  # the starter categories: Food > Groceries and Income > Salary are there
    data = simple([
        [D1, "Checking", -20, "Grocer", "Food > Groceries"],
        [D1, "Checking", -8, "Vet", "Pets: Vet"],
        [D1, "Checking", -9, "Toys", "pets"],
        [D2, "Checking", 900, "Acme LLC", "Consulting"],
        [D2, "Checking", 50, "Pay", "salary"],
        [D2, "Holiday fund", -30, "Tent", "Travel"],
    ], Holdings=[["Account", "Symbol", "Quantity"], ["New brokerage", "VTI", 2], ["Checking", "VTI", 1]])
    r = _import(client, data)
    warned = [(p["row"], p["column"], p["message"]) for p in r["problems"] if p["level"] == "warning"]
    assert [(row, col) for row, col, _ in warned] == [(3, "Category"), (5, "Category"), (7, "Account"), (2, "Account")]
    assert 'category "Pets > Vet"' in warned[0][2] and "expense category" in warned[0][2]
    assert 'category "Consulting"' in warned[1][2] and "income category" in warned[1][2]
    assert '"Holiday fund" isn\'t on the Accounts sheet' in warned[2][2] and "Cash account" in warned[2][2]
    assert "an Investment account" in warned[3][2]
    assert _problems(r, "error") == [("Holdings", 3, "Account")]  # holdings don't go in a cash account
    cats = {c["name"]: c for c in client.get(f"{B}/categories").json()["categories"]}
    assert [k["name"] for k in cats["Pets"]["children"]] == ["Vet"] and cats["Pets"]["kind"] == "expense" and cats["Consulting"]["kind"] == "income"
    by_payee = {t["payee"]: t for t in _txs(client)}
    assert by_payee["Grocer"]["category"] == "Food › Groceries" and by_payee["Vet"]["category"] == "Pets › Vet"
    assert by_payee["Toys"]["category"] == "Pets" and by_payee["Pay"]["category"] == "Income › Salary" and by_payee["Pay"]["type"] == "income"
    accounts = {a["name"]: a for a in client.get(f"{B}/accounts").json()["accounts"]}
    assert (accounts["Holiday fund"]["category"], accounts["New brokerage"]["category"]) == ("cash", "investment")
    assert _counts(r, "accounts") == (4, 0, 0, 0, 0)


def test_identical_rows_stay_distinct_and_importing_again_adds_nothing(client):  # noqa: F811
    rows = [[D1, "Checking", -4.5, "Coffee"], [D1, "Checking", -4.5, "Coffee"], [D1, "Checking", -4.5, "COFFEE #1042"],
            [D2, "Checking", -60, "Fuel", None, None, None, None, "A-1"], [D2, "Checking", -60, "Fuel", None, None, None, None, "A-2"]]
    r = _import(client, simple(rows))
    assert _counts(r, "transactions") == (5, 0, 0, 0, 0) and len(_txs(client)) == 5
    with _session() as s:
        refs = [t.source_ref for t in s.exec(select(LedgerTx).order_by(LedgerTx.id)).all()]
    assert len(set(refs)) == 5 and refs[3:] == ["A-1", "A-2"] and all(x.startswith("row-") for x in refs[:3])
    again = _import(client, simple(rows))
    assert again["nothing_to_do"] and again["batch_id"] is None and _counts(again, "transactions") == (0, 0, 5, 0, 0)
    assert _counts(again, "accounts") == (0, 0, 2, 0, 0) and len(_txs(client)) == 5
    assert len(client.get(f"{B}/imports").json()["imports"]) == 1
    # One more coffee in the file is one more transaction; a row with an ID follows its changes.
    rows[3][2], rows[3][3] = -61.25, "Fuel and a wash"
    more = _import(client, simple([*rows, [D1, "Checking", -4.5, "Coffee"]]))
    assert _counts(more, "transactions") == (1, 1, 4, 0, 0) and len(_txs(client)) == 6
    assert [(t["amount"], t["payee"]) for t in _txs(client, q="wash")] == [(-61.25, "Fuel and a wash")]
    # The same ID twice in one file: the second row is left out.
    dup = _preview(client, simple([[D3, "Checking", -1, "x", None, None, None, None, "Z"], [D3, "Checking", -2, "y", None, None, None, None, "Z"]]))
    assert _counts(dup, "transactions") == (1, 0, 0, 0, 1) and _problems(dup) == [("Transactions", 3, "ID")]


def test_rows_already_typed_in_by_hand_are_recognized_by_what_they_say(client):  # noqa: F811
    a = client.post(f"{B}/accounts", json={"name": "Checking", "category": "cash", "balance": 100}, headers=H).json()
    for _ in range(2):
        client.post(f"{B}/transactions", json={"account_id": a["id"], "amount": -4.5, "payee": "Coffee", "date": D1.isoformat()}, headers=H)
    r = _import(client, simple([[D1, "checking", -4.5, "COFFEE"], [D1, "Checking", -4.5, "Coffee", "Food"], [D1, "Checking", -4.5, "Coffee"]],
                               accounts=[("CHECKING", "Loan")]))
    assert _counts(r, "accounts") == (0, 0, 1, 0, 0)  # the account you have is used, and left as you keep it
    assert _counts(r, "transactions") == (1, 0, 2, 0, 0)
    assert client.get(f"{B}/accounts/{a['id']}").json()["category"] == "cash"
    assert sorted((t["source"], t["category"]) for t in _txs(client)) == [("import", None), ("manual", None), ("manual", None)]


def test_example_rows_are_never_read_and_unusable_files_are_refused(client):  # noqa: F811
    data = xlsx(Accounts=[["Name", "Type"], ["Example: Everyday checking", "Cash"], ["Real", "Cash"], ["Other", "Piggy bank"], ["real", "Cash"]],
                Transactions=[TX, [D1, "Real", -5, "example: a shop"], [D1, "Example: Everyday checking", -5, "Shop"], [D1, "Real", -6, "Shop"]])
    r = _preview(client, data)
    assert _counts(r, "accounts") == (1, 0, 0, 0, 2) and _counts(r, "transactions") == (1, 0, 0, 0, 0)
    assert _problems(r) == [("Accounts", 4, "Type"), ("Accounts", 5, "Name")]
    for data, name, words in [(b"", "a.xlsx", "empty"), (b"not a workbook", "a.xlsx", "can't be read as an Excel workbook"),
                              (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"0" * 64, "a.xlsx", "password"), (b"x", "old.xls", "Save As"),
                              (xlsx(Transactions=[TX]), "a.xlsx", 'no sheet called "Accounts"'),
                              (xlsx(Accounts=[["Account", "Balance"], ["Checking", 5]]), "a.xlsx", "Name and Type"),
                              (b"just,some,words\n1,2,3\n", "a.csv", "couldn't tell what this CSV holds")]:
        for path in ("preview", "import"):
            r = _post(client, path, data, name)
            assert r.status_code == 400 and words in r.json()["detail"], (name, r.text)
    assert client.post(f"{B}/workbook/preview", content=b"x", params={"name": "a.xlsx"}).status_code == 403  # no app header
    assert _rows()["LedgerAccount"] == 0 and _rows()["ImportBatch"] == 0


# ---------------------------------------------------------------------------
# Transfers
# ---------------------------------------------------------------------------


def test_a_transfer_is_written_on_both_sides_and_never_doubled(client):  # noqa: F811
    rows = [
        [D1, "Checking", -200, "To savings", None, "pot", "monthly", "Savings", "T1"],   # other side not listed: written
        [D2, "Checking", -300, None, None, None, None, "Savings", "T2"],                  # other side listed below
        [D2, "Savings", 300, "From checking", None, None, None, None, "T3"],
        [D3, "Checking", -50, None, None, None, None, "Savings", "T4"],                   # both rows name each other
        [D3, "Savings", 50, None, None, None, None, "Checking", "T5"],
        [D3, "Checking", -7, "Itself", None, None, None, "checking", "T6"],
    ]
    r = _import(client, simple(rows))
    assert _counts(r, "transactions") == (6, 0, 0, 0, 0) and _problems(r, "warning") == [("Transactions", 7, "Transfer to account")]
    txs = _txs(client)
    assert len(txs) == 7  # six rows and the one written other side
    by_id = {t["id"]: t for t in txs}
    pairs = [t for t in txs if t["transfer_pair_id"]]
    assert len(pairs) == 6 and all(by_id[t["transfer_pair_id"]]["transfer_pair_id"] == t["id"] for t in pairs)
    assert all(t["type"] == "transfer" and by_id[t["transfer_pair_id"]]["amount"] == -t["amount"] for t in pairs)
    made = next(t for t in txs if t["account"] == "Savings" and t["amount"] == 200)
    assert (made["payee"], made["memo"], made["tags"], made["transfer_account"]) == ("Transfer from Checking", "monthly", ["pot"], "Checking")
    accounts = {a["name"]: a["id"] for a in client.get(f"{B}/accounts").json()["accounts"]}
    assert client.get(f"{B}/accounts/{accounts['Savings']}").json()["balance"] == 550.0
    assert client.get(f"{B}/accounts/{accounts['Checking']}").json()["balance"] == -557.0
    # Read again: nothing new, and the written side is found again rather than written twice.
    again = _preview(client, simple(rows))
    assert again["nothing_to_do"] and _counts(again, "transactions") == (0, 0, 6, 0, 0)
    assert client.get(f"{B}/transactions").json()["totals"] == {"in": 0.0, "out": 0.0, "net": 0.0, "other_currency": 0,
                                                                   "transfers_in": 550, "transfers_out": -557}


def test_a_transfer_between_currencies_needs_both_rows(client):  # noqa: F811
    accounts = [["Name", "Type", "Currency"], ["Checking", "Cash", "USD"], ["Euro", "Cash", "eur"]]
    one = xlsx(Accounts=accounts, Transactions=[TX, [D1, "Checking", -110, None, None, None, None, "Euro"]])
    r = _preview(client, one)
    assert _counts(r, "transactions") == (1, 0, 0, 0, 0) and "different currencies" in r["problems"][0]["message"]
    both = xlsx(Accounts=accounts, Transactions=[TX, [D1, "Checking", -110, None, None, None, None, "Euro"], [D1, "Euro", 100, None, None, None, None, "Checking"]])
    r = _import(client, both)
    assert not r["problems"]
    a, b = sorted(_txs(client), key=lambda t: t["amount"])
    assert (a["transfer_pair_id"], b["transfer_pair_id"], a["currency"], b["currency"]) == (b["id"], a["id"], "USD", "EUR")


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def test_a_csv_is_one_sheet_recognized_by_its_headings(client):  # noqa: F811
    tx_csv = f"Date,Account,Amount,Description,Category\n{D1:%m/%d/%Y},Checking,\"-1,200.00\",Rent,Housing\n{D2.isoformat()},Checking,$12.00,Refund,\n".encode()
    r = _import(client, tx_csv, "bank export.csv")
    assert r["kind"] == "csv" and [s["key"] for s in r["sheets"] if s["present"]] == ["transactions"]
    assert _counts(r, "transactions") == (2, 0, 0, 0, 0) and _counts(r, "accounts") == (1, 0, 0, 0, 0)
    assert _problems(r, "warning") == [("Transactions", 2, "Account")] and r["errors"] == 0
    assert sorted(t["amount"] for t in _txs(client)) == [-1200.0, 12.0]
    bal = _import(client, f"\ufeffAccount;Balance;Date\r\nChecking;1.500,25;{D3.isoformat()}\r\n".encode(), "balances.csv")
    assert _counts(bal, "balances") == (1, 0, 0, 0, 0) and not bal["problems"]
    hold = _preview(client, b"Account\tTicker\tUnits\nBroker\tVTI\t2\n", "h.csv")
    assert _counts(hold, "holdings") == (1, 0, 0, 0, 0) and [s["key"] for s in hold["sheets"] if s["present"]] == ["holdings"]
    acc = _preview(client, b"Name,Type\nCard,Credit card\n", "a.csv")
    assert _counts(acc, "accounts") == (1, 0, 0, 0, 0)
    accounts = {a["name"]: a["id"] for a in client.get(f"{B}/accounts").json()["accounts"]}
    assert client.get(f"{B}/accounts/{accounts['Checking']}").json()["balance"] == 1500.25
    assert [b["kind"] for b in client.get(f"{B}/imports").json()["imports"]] == ["csv", "csv"]


# ---------------------------------------------------------------------------
# Template and export
# ---------------------------------------------------------------------------


def test_the_template_has_the_sheets_lists_formats_and_examples_that_are_not_read(client):  # noqa: F811
    r = client.get(f"{B}/workbook/template")
    assert r.status_code == 200 and "spreadsheetml" in r.headers["content-type"] and "Coldbook-template.xlsx" in r.headers["content-disposition"]
    w = load_workbook(io.BytesIO(r.content))
    assert w.sheetnames == ["Read me", "Accounts", "Transactions", "Balances", "Holdings", "Categories"]
    assert [c.value for c in w["Accounts"][1]] == ACCOUNTS and [c.value for c in w["Transactions"][1]] == TX
    assert [c.value for c in w["Balances"][1]] == ["Date", "Account", "Balance"]
    assert [c.value for c in w["Holdings"][1]] == ["Account", "Symbol", "Quantity", "Name", "Cost basis", "Price", "Price date"]
    assert [c.value for c in w["Categories"][1]] == ["Name", "Kind", "Parent"]
    for name in w.sheetnames[1:]:
        ws = w[name]
        assert ws.freeze_panes == "A2" and ws["A1"].font.bold and ws.column_dimensions["A"].width >= 12, name
        assert 2 <= ws.max_row - 1 <= 3 and all(any(str(c.value or "").startswith("Example:") for c in row) for row in ws.iter_rows(min_row=2)), name
        assert ws["A2"].font.italic  # the examples are greyed out
    lists = {name: {str(v.sqref): v.formula1 for v in w[name].data_validations.dataValidation} for name in w.sheetnames[1:]}
    assert lists["Accounts"] == {"B2:B5000": '"Cash,Investment,Retirement,Credit card,Loan,Other"'}
    assert lists["Categories"]["B2:B5000"] == '"Income,Expense,Transfer"'
    assert lists["Transactions"] == {"B2:B5000": "=Accounts!$A$2:$A$5000", "H2:H5000": "=Accounts!$A$2:$A$5000", "E2:E5000": "=Categories!$A$2:$A$5000"}
    assert lists["Balances"] == {"B2:B5000": "=Accounts!$A$2:$A$5000"} and lists["Holdings"] == {"A2:A5000": "=Accounts!$A$2:$A$5000"}
    assert w["Transactions"]["A2"].number_format == "yyyy-mm-dd" and w["Transactions"].column_dimensions["A"].number_format == "yyyy-mm-dd"
    assert "#,##0.00" in w["Transactions"].column_dimensions["C"].number_format
    text = " ".join(str(c.value) for row in w["Read me"].iter_rows() for c in row if c.value)
    for words in ("Example:", "never writes to this file", "Transfer to account", "Only the Accounts sheet is required", "Opening balance"):
        assert words in text, words
    # As it comes, the template holds nothing to import; with a row of your own, just that row.
    assert _preview(client, r.content)["totals"] == {"new": 0, "changed": 0, "unchanged": 0, "removed": 0, "skipped": 0}
    w["Accounts"].append(["Checking", "Cash"])
    out = io.BytesIO()
    w.save(out)
    filled = _preview(client, out.getvalue())
    assert filled["totals"]["new"] == 1 and not filled["problems"]


def _hand_kept_world(client) -> dict:  # noqa: F811
    """Accounts, transfers, tags, categories, holdings and balances made the ordinary way, in the app."""
    def post(path, body):
        r = client.post(f"{B}{path}", json=body, headers=H)
        assert r.status_code == 200, r.text
        return r.json()

    cats = {c["name"]: c for c in client.get(f"{B}/categories").json()["categories"]}
    groceries = next(k for k in cats["Food"]["children"] if k["name"] == "Groceries")["id"]
    chk = post("/accounts", {"name": "Everyday checking", "category": "cash", "balance": 1500, "institution": "First Example Bank",
                             "opening_date": D1.isoformat(), "notes": "Joint with Jane Doe"})
    card = post("/accounts", {"name": "Rewards card", "category": "credit", "balance": 420.5})
    brk = post("/accounts", {"name": "Brokerage", "category": "investment", "balance": 0})
    eur = post("/accounts", {"name": "Euro account", "category": "cash", "balance": 50, "currency": "EUR"})
    for _ in range(2):
        post("/transactions", {"account_id": chk["id"], "amount": -4.5, "payee": "Coffee", "date": D2.isoformat()})
    post("/transactions", {"account_id": chk["id"], "amount": -82.4, "payee": "Corner Grocery", "date": D2.isoformat(), "category_id": groceries,
                           "tags": ["household", "Jane"], "memo": "weekly shop"})
    post("/transactions", {"account_id": chk["id"], "amount": 3200, "payee": "Acme LLC", "date": D3.isoformat()})
    post("/transactions", {"account_id": chk["id"], "amount": -420.5, "type": "transfer", "transfer_account_id": card["id"], "date": D3.isoformat()})
    post("/transactions", {"account_id": chk["id"], "amount": -420.5, "type": "transfer", "transfer_account_id": card["id"], "date": D3.isoformat()})
    post("/transactions", {"account_id": chk["id"], "amount": -110, "type": "transfer", "transfer_account_id": eur["id"], "to_amount": 100, "date": D3.isoformat()})
    post("/transactions", {"account_id": brk["id"], "amount": -500, "payee": "Bought VTI", "type": "trade", "date": D3.isoformat()})
    post("/transactions", {"account_id": card["id"], "amount": -19.99, "payee": "Streaming", "date": D3.isoformat(), "pending": True})
    post(f"/accounts/{brk['id']}/holdings", {"symbol": "VTI", "quantity": 12.5, "price": 251.3, "cost_basis": 2900, "name": "Total market"})
    post(f"/accounts/{brk['id']}/holdings", {"symbol": "VTI", "quantity": 1, "price": 251.3})
    post(f"/accounts/{brk['id']}/holdings", {"symbol": "CASHX", "quantity": 40})
    post(f"/accounts/{chk['id']}/balances", {"balance": 1320.75, "date": D2.isoformat()})
    post(f"/accounts/{card['id']}/balances", {"balance": 0, "date": TODAY.isoformat()})
    post("/categories", {"name": "Side work", "kind": "income"})
    return {"chk": chk["id"], "card": card["id"], "brk": brk["id"], "eur": eur["id"]}


def _snapshot() -> dict:
    with _session() as s:
        out = {}
        for m in (LedgerAccount, LedgerTx, Category, Tag, LedgerTxTag, Holding, BalancePoint):
            out[m.__name__] = sorted(json.dumps(r.model_dump(), default=str, sort_keys=True) for r in s.exec(select(m)).all())
        return out


def test_exporting_and_importing_the_export_changes_nothing(client):  # noqa: F811
    ids = _hand_kept_world(client)
    before = _snapshot()
    balance = client.get(f"{B}/accounts/{ids['chk']}").json()["balance"]
    assert balance == 3569.75
    r = client.get(f"{B}/workbook/export")
    assert r.status_code == 200 and "Coldbook-accounts-" in r.headers["content-disposition"]
    w = load_workbook(io.BytesIO(r.content))
    assert w.sheetnames == ["Read me", "Accounts", "Transactions", "Balances", "Holdings", "Categories"]
    tx_rows = list(w["Transactions"].iter_rows(min_row=2, values_only=True))
    assert len(tx_rows) == 12 and all(row[8] for row in tx_rows) and len({row[8] for row in tx_rows}) == 12  # every row has its own ID
    grocery = next(row for row in tx_rows if row[3] == "Corner Grocery")
    assert grocery[:8] == (datetime.combine(D2, datetime.min.time()), "Everyday checking", -82.4, "Corner Grocery", "Food > Groceries", "household, Jane", "weekly shop", None)
    assert sorted(row[7] for row in tx_rows if row[7]) == ["Euro account", "Everyday checking", "Everyday checking", "Everyday checking", "Rewards card", "Rewards card"]
    assert [row[:5] for row in w["Accounts"].iter_rows(min_row=2, max_row=3, values_only=True)] == [
        ("Everyday checking", "Cash", "First Example Bank", "USD", 1500), ("Rewards card", "Credit card", None, "USD", 420.5)]
    assert w["Holdings"].max_row == 4 and w["Balances"].max_row == 3 and w["Categories"].max_row > 20
    report = _import(client, r.content, "export.xlsx")
    assert report["nothing_to_do"] and report["problem_count"] == 0 and report["batch_id"] is None
    assert report["totals"] == {"new": 0, "changed": 0, "unchanged": report["totals"]["unchanged"], "removed": 0, "skipped": 0}
    assert _counts(report, "transactions") == (0, 0, 12, 0, 0) and _counts(report, "holdings") == (0, 0, 3, 0, 0)
    assert _counts(report, "accounts") == (0, 0, 4, 0, 0) and _counts(report, "balances") == (0, 0, 2, 0, 0)
    assert _snapshot() == before and client.get(f"{B}/imports").json()["imports"] == []
    # Into an empty app, the export brings everything across, and its own export imports cleanly again.
    with _session() as s:
        for a in s.exec(select(LedgerAccount)).all():
            wb.drop_account(s, a)
        s.commit()
    moved = _import(client, r.content, "export.xlsx")
    assert moved["errors"] == 0 and _counts(moved, "transactions")[0] == 12 and _counts(moved, "accounts")[0] == 4
    accounts = {a["name"]: a["id"] for a in client.get(f"{B}/accounts").json()["accounts"]}
    view = client.get(f"{B}/accounts/{accounts['Everyday checking']}").json()
    assert (view["balance"], view["source"], view["notes"]) == (balance, "import", "Joint with Jane Doe")
    assert len([t for t in _txs(client) if t["transfer_pair_id"]]) == 6
    again = _preview(client, client.get(f"{B}/workbook/export").content)
    assert again["nothing_to_do"] and again["problem_count"] == 0


# ---------------------------------------------------------------------------
# Preview and undo
# ---------------------------------------------------------------------------


def test_a_preview_says_what_would_happen_and_writes_nothing(client):  # noqa: F811
    empty = _rows()
    assert sum(empty.values()) == empty["Setting"]  # not even the starter categories yet
    data = simple([[D1, "Checking", -20, "Grocer", "Food > Groceries", "a,b"], [D1, "Checking", -5, None, None, None, None, "Savings"], [D1, "Nowhere", "x"]],
                  Balances=[["Date", "Account", "Balance"], [D2, "Savings", 10]], Categories=[["Name", "Kind"], ["Hobbies", "Expense"]])
    r = _preview(client, data)
    assert r["ok"] and not r["nothing_to_do"] and r["file_name"] == "book.xlsx"
    assert r["totals"] == {"new": 6, "changed": 0, "unchanged": 0, "removed": 0, "skipped": 1} and (r["errors"], r["warnings"]) == (1, 0)
    assert _rows() == empty
    assert client.get(f"{B}/imports").json() == {"imports": []}
    # The preview and the import agree.
    done = _import(client, data)
    assert done["totals"] == r["totals"] and done["batch_id"] == 1
    assert _rows()["LedgerTx"] == 3 and _rows()["ImportBatch"] == 1


def test_undo_removes_what_an_import_added_and_keeps_what_you_changed(client):  # noqa: F811
    mine = client.post(f"{B}/accounts", json={"name": "Checking", "category": "cash", "balance": 100}, headers=H).json()
    own = client.post(f"{B}/transactions", json={"account_id": mine["id"], "amount": -1, "payee": "Mine"}, headers=H).json()
    data = simple([[D1, "Checking", -20, "Grocer", "Hobbies > Models", "kit"], [D1, "Checking", -30, "Edited later"], [D2, "Savings", 75, "Gift"],
                   [D2, "Checking", -40, None, None, None, None, "Savings"], [D3, "Card", -9, "Snack"]],
                  accounts=[("Checking", "Cash"), ("Savings", "Cash"), ("Card", "Credit card"), ("Broker", "Investment")],
                  Balances=[["Date", "Account", "Balance"], [D3, "Savings", 500], [D2, "Savings", 400]],
                  Holdings=[["Account", "Symbol", "Quantity", "Price"], ["Broker", "VTI", 2, 250], ["Broker", "BND", 1, 70]],
                  Categories=[["Name", "Kind", "Parent"], ["Crafts", "Expense", None], ["Yarn", "Expense", "Crafts"]])
    r = _import(client, data, "january.xlsx")
    assert r["batch_id"] == 1 and _counts(r, "accounts") == (3, 0, 1, 0, 0) and _counts(r, "transactions") == (5, 0, 0, 0, 0)
    (b,) = client.get(f"{B}/imports").json()["imports"]
    assert (b["file_name"], b["kind"], b["new"], b["undone"], b["counts"]["transactions"]["new"]) == ("january.xlsx", "workbook", 16, False, 5)
    txs = {t["payee"]: t for t in _txs(client)}
    assert all(t["source"] == "import" and not t["locked"] and t["import_batch_id"] == 1 for p, t in txs.items() if p != "Mine")
    # Imported rows are yours: change one, re-date a balance, re-price a holding, rename a category, use another.
    assert client.put(f"{B}/transactions/{txs['Edited later']['id']}", json={"amount": -31}, headers=H).status_code == 200
    accounts = {a["name"]: a["id"] for a in client.get(f"{B}/accounts").json()["accounts"]}
    assert client.post(f"{B}/accounts/{accounts['Savings']}/balances", json={"balance": 450, "date": D2.isoformat()}, headers=H).status_code == 200
    brk = client.get(f"{B}/accounts/{accounts['Broker']}").json()
    bnd = next(h for h in brk["holdings"] if h["symbol"] == "BND")
    assert client.put(f"{B}/holdings/{bnd['id']}", json={"price": 71}, headers=H).status_code == 200
    cats = {c["name"]: c for c in client.get(f"{B}/categories").json()["categories"]}
    yarn = cats["Crafts"]["children"][0]
    client.put(f"{B}/transactions/{own['id']}", json={"category_id": yarn["id"]}, headers=H)
    before_other_tables = _rows()["Tag"]
    u = client.post(f"{B}/imports/1/undo", headers=H)
    assert u.status_code == 200, u.text
    u = u.json()
    assert u["removed"] == {"accounts": 1, "transactions": 5, "balances": 1, "holdings": 1, "categories": 2}
    assert u["kept"] == {"accounts": 2, "transactions": 1, "balances": 1, "holdings": 1, "categories": 2}
    assert "Removed 10 rows" in u["message"] and "7 were kept" in u["message"] and u["batch"]["undone"]
    left = {t["payee"]: t for t in _txs(client)}
    assert sorted(left) == ["Edited later", "Mine"] and left["Edited later"]["amount"] == -31
    names = {a["name"] for a in client.get(f"{B}/accounts").json()["accounts"]}
    assert names == {"Checking", "Savings", "Broker"}  # Card is gone; Savings and Broker still hold something you changed
    cats = {c["name"]: c for c in client.get(f"{B}/categories").json()["categories"]}
    assert "Hobbies" not in cats and [k["name"] for k in cats["Crafts"]["children"]] == ["Yarn"]  # still used by your own row
    assert _rows()["Tag"] == before_other_tables and _rows()["LedgerTxTag"] == 0
    assert client.get(f"{B}/accounts/{mine['id']}").json()["transactions"] == 2
    assert client.post(f"{B}/imports/1/undo", headers=H).status_code == 400  # once
    assert client.post(f"{B}/imports/99/undo", headers=H).status_code == 404
    assert client.get(f"{B}/imports").json()["imports"][0]["undone"] is True
    # A transfer whose other side stays loses its link, not its row.
    r = _import(client, simple([[D1, "Checking", -5, None, None, None, None, "Savings", "X1"]]))
    kept = next(t for t in _txs(client) if t["account"] == "Savings")
    client.put(f"{B}/transactions/{kept['id']}", json={"memo": "keep me"}, headers=H)
    u = client.post(f"{B}/imports/{r['batch_id']}/undo", headers=H).json()
    assert (u["removed"]["transactions"], u["kept"]["transactions"]) == (0, 2)  # the two sides of a transfer change together


# ---------------------------------------------------------------------------
# The linked workbook
# ---------------------------------------------------------------------------


def _linked_file(rows, **more) -> bytes:
    return simple(rows, accounts=[("Joint checking", "Cash", ), ("Joint savings", "Cash")], **more)


LINKED = [[D1, "Joint checking", -20, "Grocer", "Food > Groceries", "home", "weekly", None, "L1"],
          [D2, "Joint checking", -45.5, "Fuel", None, None, None, None, None],
          [D2, "Joint checking", -100, None, None, None, None, "Joint savings", "L3"]]


def test_a_path_is_cleaned_and_checked_on_any_system(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    f = _write(tmp_path / "My Money 2026.xlsx", simple())
    assert wb.clean_path(f'  "{f}"  ') == str(f) and wb.clean_path(f"'{f}'") == str(f)
    assert wb.clean_path("~/My Money 2026.xlsx") == os.path.join(str(tmp_path), "My Money 2026.xlsx")
    assert wb.clean_path('"C:\\Users\\Jane Doe\\Documents\\Money.xlsx"') == "C:\\Users\\Jane Doe\\Documents\\Money.xlsx"
    assert wb.clean_path("\\\\nas\\share\\Money.xlsx") == "\\\\nas\\share\\Money.xlsx"
    assert wb.clean_path(f.as_uri()) == str(f)
    for p, ok in [("C:\\Users\\Jane Doe\\Money.xlsx", True), ("\\\\nas\\share\\Money.xlsx", True), ("C:/Users/x/Money.xlsx", True),
                  ("Money.xlsx", False), ("C:Money.xlsx", False), ("Documents\\Money.xlsx", False)]:
        assert wb.is_absolute(p, ntpath) is ok, p
    assert wb.is_absolute("/home/jane/Money.xlsx", posixpath) and not wb.is_absolute("Money.xlsx", posixpath)
    assert wb.check_path(f'"{f}"') == f and wb.check_path("~/My Money 2026.xlsx") == f
    (tmp_path / "folder.xlsx").mkdir()
    for raw, words in [("", "Paste the full path"), ("Money.xlsx", "full path"), (str(tmp_path / "nope.xlsx"), "can't find a file"),
                       (str(tmp_path / "~$My Money 2026.xlsx"), "temporary file Excel makes"), (str(tmp_path / "notes.docx"), ".xlsx"),
                       (str(tmp_path / "old.xls"), "Save it as .xlsx"), (str(tmp_path / "folder.xlsx"), "folder")]:
        with pytest.raises(wb.WorkbookError, match=words.replace(".", r"\.").replace("$", r"\$")):
            wb.check_path(raw)


def test_linking_reads_the_workbook_and_every_sync_follows_it(client, tmp_path):  # noqa: F811
    assert client.get(f"{B}/workbook/link").json() == {"linked": False}
    f = _write(tmp_path / "Family money.xlsx", _linked_file(LINKED))
    before = f.read_bytes(), f.stat().st_mtime_ns
    t = client.post(f"{B}/workbook/test", json={"path": f'"{f}"'}, headers=H)
    assert t.status_code == 200 and t.json()["path"] == str(f) and _counts(t.json()["report"], "transactions") == (3, 0, 0, 0, 0)
    assert _rows()["LedgerTx"] == 0 and client.get(f"{B}/workbook/link").json() == {"linked": False}  # a test links nothing
    out = _link(client, f)
    assert _counts(out["report"], "accounts") == (2, 0, 0, 0, 0) and _counts(out["report"], "transactions") == (3, 0, 0, 0, 0)
    st = out["status"]
    assert (st["linked"], st["found"], st["path"], st["file_name"], st["last_status"]) == (True, True, str(f), "Family money.xlsx", "ok")
    assert st["rows"] == {"accounts": 2, "transactions": 4} and st["last_read"] and st["modified"] and not st["open_in_excel"]
    txs = _txs(client)
    assert len(txs) == 4 and all(t["source"] == "workbook" and t["locked"] and t["source_label"] == "Excel workbook" for t in txs)
    grocer = next(t for t in txs if t["payee"] == "Grocer")
    assert (grocer["category"], grocer["tags"], grocer["memo"], grocer["can_annotate"]) == ("Food › Groceries", ["home"], "weekly", True)
    accounts = {a["name"]: a for a in client.get(f"{B}/accounts").json()["accounts"]}
    assert all(a["locked"] for a in accounts.values())
    with _session() as s:
        link = json.loads(s.get(Setting, wb.LINKS_KEY).value)
        assert isinstance(link, list) and len(link) == 1 and link[0]["path"] == str(f)  # a list: room for more later
        assert {t.source_ref for t in s.exec(select(LedgerTx)).all()} >= {"L1", "L3", "L3:pair"}
        # Nothing has changed in the file: the sync leaves it alone and doesn't even parse it.
        ids = sorted(t.id for t in s.exec(select(LedgerTx)).all())
        assert wb.sync_linked(s) == {"ok": True, "unchanged": True}
        os.utime(f, (f.stat().st_atime, f.stat().st_mtime + 5))  # touched, same bytes: recognized by its hash
        assert wb.sync_linked(s) == {"ok": True, "unchanged": True}
    # Changed in Excel: a row edited (it has an ID), one removed, one added, an account retyped, another added.
    rows = [[D1, "Joint checking", -22.75, "Grocer", "Food > Groceries", "home", "weekly", None, "L1"],
            [D2, "Joint checking", -100, None, None, None, None, "Joint savings", "L3"],
            [D3, "Holiday pot", 60, "Refund", None, None, None, None, None]]
    _write(f, simple(rows, accounts=[("Joint checking", "Cash", "First Example Bank"), ("Joint savings", "Cash"), ("Holiday pot", "Cash")],
                     Balances=[["Date", "Account", "Balance"], [D3, "Joint savings", 900]]), bump=10)
    with _session() as s:
        r = wb.sync_linked(s)
    assert r["ok"] and not r["unchanged"]
    assert _counts(r, "transactions") == (1, 1, 1, 1, 0) and _counts(r, "accounts") == (1, 1, 1, 0, 0) and _counts(r, "balances") == (1, 0, 0, 0, 0)
    txs = {t["payee"]: t for t in _txs(client)}
    assert sorted(txs) == ["Grocer", "Refund", "Transfer from Joint checking", "Transfer to Joint savings"] and txs["Grocer"]["amount"] == -22.75
    with _session() as s:
        assert sorted(t.id for t in s.exec(select(LedgerTx)).all())[:3] == [ids[0], ids[2], ids[3]]  # the rows that stayed are the same rows
    # Sync now reads it again whatever the file's date; an account that left the file goes with its rows.
    saved = simple([rows[0]], accounts=[("Joint checking", "Cash", "First Example Bank")])
    _write(f, saved, bump=20)
    now = client.post(f"{B}/workbook/sync", headers=H)
    assert now.status_code == 200 and _counts(now.json()["report"], "accounts") == (0, 0, 1, 2, 0)
    assert _counts(now.json()["report"], "transactions") == (0, 0, 1, 3, 0)
    assert [a["name"] for a in client.get(f"{B}/accounts").json()["accounts"]] == ["Joint checking"]
    assert now.json()["status"]["rows"] == {"accounts": 1, "transactions": 1}
    again = client.post(f"{B}/workbook/sync", headers=H).json()
    assert again["report"]["nothing_to_do"] and not again["report"]["unchanged"]
    # Coldbook never wrote to the file: it is byte for byte what was saved, and no lock file was left beside it.
    # (compared with the bytes written, not a rebuilt file: openpyxl stamps each build with the current second)
    assert f.read_bytes() == saved
    assert sorted(p.name for p in tmp_path.iterdir() if p.suffix) == ["Family money.xlsx"] and before[0] != b""
    # A second workbook is refused while one is linked.
    other = _write(tmp_path / "Other.xlsx", simple())
    assert client.put(f"{B}/workbook/link", json={"path": str(other)}, headers=H).status_code == 400
    assert client.post(f"{B}/workbook/test", json={"path": str(other)}, headers=H).status_code == 400
    assert client.put(f"{B}/workbook/link", json={"path": str(tmp_path / "missing.xlsx")}, headers=H).status_code == 400


def test_your_notes_and_tags_on_workbook_rows_survive_every_reading(client, tmp_path):  # noqa: F811
    f = _write(tmp_path / "book.xlsx", _linked_file(LINKED))
    _link(client, f)
    by = {t["payee"]: t for t in _txs(client)}
    for payee, note in (("Grocer", "Split with Jane"), ("Fuel", "Road trip")):
        r = client.put(f"{B}/transactions/{by[payee]['id']}/note", json={"note": note, "tags": ["Shared"]}, headers=H)
        assert r.status_code == 200, r.text
    assert r.json()["tags"] == ["Shared"] and r.json()["own_tags"] == ["Shared"]
    # The row with an ID changes its amount and date; the one without keeps what identifies it and gains a category.
    rows = [[D3, "Joint checking", -99, "Grocer (corrected)", None, "home", None, None, "L1"],
            [D2, "Joint checking", -45.5, "Fuel", "Transport", None, None, None, None]]
    _write(f, _linked_file(rows), bump=10)
    r = client.post(f"{B}/workbook/sync", headers=H).json()["report"]
    assert _counts(r, "transactions") == (0, 2, 0, 2, 0)
    by = {t["payee"]: t for t in _txs(client)}
    g, fuel = by["Grocer (corrected)"], by["Fuel"]
    assert (g["note"], g["tags"], g["own_tags"], g["amount"]) == ("Split with Jane", ["home", "Shared"], ["Shared"], -99)
    assert (fuel["note"], fuel["tags"], fuel["category"]) == ("Road trip", ["Shared"], "Transport")
    assert {t["id"] for t in _txs(client, tag="shared")} == {g["id"], fuel["id"]} and [t["id"] for t in _txs(client, tag="home")] == [g["id"]]
    # A row that leaves the file and comes back finds its note again.
    _write(f, _linked_file([rows[0]]), bump=20)
    client.post(f"{B}/workbook/sync", headers=H)
    assert [t["payee"] for t in _txs(client)] == ["Grocer (corrected)"]
    _write(f, _linked_file(rows), bump=30)
    client.post(f"{B}/workbook/sync", headers=H)
    assert {t["payee"]: t["note"] for t in _txs(client)} == {"Grocer (corrected)": "Split with Jane", "Fuel": "Road trip"}
    with _session() as s:
        assert len(s.exec(select(TxOverlay)).all()) == 2


def test_an_account_with_the_name_of_one_you_keep_by_hand_is_not_merged(client, tmp_path):  # noqa: F811
    mine = client.post(f"{B}/accounts", json={"name": "Joint Checking", "category": "cash", "balance": 100}, headers=H).json()
    own = client.post(f"{B}/transactions", json={"account_id": mine["id"], "amount": -1, "payee": "Mine"}, headers=H).json()
    f = _write(tmp_path / "book.xlsx", _linked_file(LINKED, Balances=[["Date", "Account", "Balance"], [D2, "Joint checking", 5], [D2, "Joint savings", 7]]))
    out = _link(client, f)
    r = out["report"]
    assert r["conflicts"] == 1 and _counts(r, "accounts") == (1, 0, 0, 0, 1) and _counts(r, "transactions") == (0, 0, 0, 0, 3)
    assert _counts(r, "balances") == (1, 0, 0, 0, 1)
    (p,) = [x for x in r["problems"] if x["level"] == "error"]
    assert (p["sheet"], p["row"], p["column"]) == ("Accounts", 2, "Name")
    assert '"Joint checking" is already an account you keep by hand' in p["message"] and "Rename" in p["message"] and "not merged" in p["message"]
    assert [(t["id"], t["source"]) for t in _txs(client)] == [(own["id"], "manual")]
    assert client.get(f"{B}/accounts/{mine['id']}").json()["source"] == "manual"
    st = client.get(f"{B}/workbook/link").json()
    assert st["conflicts"] == 1 and st["problem_count"] == 1 and st["rows"] == {"accounts": 1, "transactions": 0}
    # Rename yours: the next sync takes the workbook's account in, although the file itself hasn't changed.
    client.put(f"{B}/accounts/{mine['id']}", json={"name": "My old checking"}, headers=H)
    with _session() as s:
        r = wb.sync_linked(s)
    assert not r["unchanged"] and r["conflicts"] == 0 and _counts(r, "transactions") == (3, 0, 0, 0, 0)
    assert len(_txs(client)) == 5
    # The same goes the other way round for a one-time import onto a workbook account.
    r = _preview(client, simple([[D1, "Joint savings", -5, "x"]], accounts=[("Joint savings", "Cash")]))
    assert _counts(r, "accounts") == (0, 0, 0, 0, 1) and _counts(r, "transactions") == (0, 0, 0, 0, 1)
    assert "comes from your Excel workbook" in r["problems"][0]["message"]


def test_unlinking_keeps_the_rows_as_yours_or_removes_them(client, tmp_path):  # noqa: F811
    own = client.post(f"{B}/accounts", json={"name": "Mine", "category": "cash", "balance": 1}, headers=H).json()
    data = _linked_file(LINKED, Balances=[["Date", "Account", "Balance"], [D3, "Joint savings", 900]],
                        Categories=[["Name", "Kind"], ["Workbook only", "Expense"], ["Shared cat", "Expense"]])
    f = _write(tmp_path / "book.xlsx", data)
    assert client.delete(f"{B}/workbook/link", headers=H).status_code == 400  # nothing linked
    _link(client, f)
    assert client.delete(f"{B}/workbook/link", params={"rows": "burn"}, headers=H).status_code == 400
    grocer = next(t for t in _txs(client) if t["payee"] == "Grocer")
    client.put(f"{B}/transactions/{grocer['id']}/note", json={"note": "Split with Jane", "tags": ["Shared"]}, headers=H)
    r = client.delete(f"{B}/workbook/link", params={"rows": "keep"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "rows": "keep", "accounts": 2, "transactions": 4}
    assert client.get(f"{B}/workbook/link").json() == {"linked": False}
    txs = _txs(client)
    assert len(txs) == 4 and all(t["source"] == "manual" and not t["locked"] for t in txs)
    g = next(t for t in txs if t["payee"] == "Grocer")
    assert (g["memo"], g["tags"], g["note"]) == ("weekly · Split with Jane", ["home", "Shared"], None)
    assert client.put(f"{B}/transactions/{g['id']}", json={"amount": -21}, headers=H).status_code == 200  # yours to change now
    accounts = {a["name"]: a for a in client.get(f"{B}/accounts").json()["accounts"]}
    assert not any(a["locked"] for a in accounts.values())
    assert client.put(f"{B}/accounts/{accounts['Joint savings']['id']}", json={"name": "Our savings"}, headers=H).status_code == 200
    with _session() as s:
        assert s.exec(select(TxOverlay)).all() == [] and s.get(Setting, wb.LINKS_KEY) is None
        assert {x.source for m in (LedgerAccount, LedgerTx, Category, BalancePoint) for x in s.exec(select(m)).all()} == {"manual"}
    assert f.read_bytes() == data
    # Link again (the kept accounts now clash, so use other names), then remove.
    data2 = simple([[D1, "WB one", -5, "Shop", "Shared cat", None, None, None, "R1"], [D1, "WB one", -6, "Shop 2", "Workbook only 2"]],
                   accounts=[("WB one", "Cash")], Categories=[["Name", "Kind"], ["Workbook only 2", "Expense"], ["Borrowed", "Expense"]])
    _write(f, data2, bump=10)
    _link(client, f)
    cats = {c["name"]: c for c in client.get(f"{B}/categories").json()["categories"]}
    assert cats["Borrowed"]["locked"] and cats["Borrowed"]["source_label"] == "Excel workbook"
    client.post(f"{B}/transactions", json={"account_id": own["id"], "amount": -2, "payee": "Own", "category_id": cats["Borrowed"]["id"]}, headers=H)
    shop = next(t for t in _txs(client) if t["payee"] == "Shop")
    client.put(f"{B}/transactions/{shop['id']}/note", json={"note": "n"}, headers=H)
    r = client.delete(f"{B}/workbook/link", params={"rows": "remove"}, headers=H)
    assert r.status_code == 200 and r.json() == {"ok": True, "rows": "remove", "accounts": 1, "transactions": 2}
    assert [t["payee"] for t in _txs(client, period="all") if t["account"] == "WB one"] == []
    names = {a["name"] for a in client.get(f"{B}/accounts").json()["accounts"]}
    assert names == {"Mine", "Joint checking", "Our savings"}
    cats = {c["name"]: c for c in client.get(f"{B}/categories").json()["categories"]}
    assert "Workbook only 2" not in cats and not cats["Borrowed"]["locked"]  # one of your own rows uses it: kept, and yours
    with _session() as s:
        assert s.exec(select(TxOverlay)).all() == [] and s.get(Setting, wb.LINKS_KEY) is None
    assert f.read_bytes() == data2


def test_rows_from_the_workbook_refuse_every_change_with_423(client, tmp_path):  # noqa: F811
    f = _write(tmp_path / "book.xlsx", simple(LINKED, accounts=[("Joint checking", "Cash"), ("Joint savings", "Cash"), ("Broker", "Investment")],
                                              Balances=[["Date", "Account", "Balance"], [D3, "Joint savings", 900]],
                                              Holdings=[["Account", "Symbol", "Quantity"], ["Broker", "VTI", 2]],
                                              Categories=[["Name", "Kind"], ["From the book", "Expense"]]))
    _link(client, f)
    accounts = {a["name"]: a["id"] for a in client.get(f"{B}/accounts").json()["accounts"]}
    chk, sav, brk = accounts["Joint checking"], accounts["Joint savings"], accounts["Broker"]
    tx = next(t for t in _txs(client) if t["payee"] == "Grocer")
    hold = client.get(f"{B}/accounts/{brk}").json()["holdings"][0]
    point = client.get(f"{B}/accounts/{sav}").json()["balances"][0]
    cat = next(c for c in client.get(f"{B}/categories").json()["categories"] if c["name"] == "From the book")
    assert hold["locked"] and point["locked"] and cat["locked"]
    for method, path, body in [
        ("PUT", f"/accounts/{chk}", {"name": "Renamed"}), ("DELETE", f"/accounts/{chk}", None),
        ("POST", f"/accounts/{chk}/balances", {"balance": 5}), ("DELETE", f"/balances/{point['id']}", None),
        ("POST", f"/accounts/{brk}/holdings", {"symbol": "X", "quantity": 1}), ("PUT", f"/holdings/{hold['id']}", {"price": 1}),
        ("DELETE", f"/holdings/{hold['id']}", None), ("POST", "/transactions", {"account_id": chk, "amount": -1}),
        ("PUT", f"/transactions/{tx['id']}", {"amount": -1}), ("PUT", f"/transactions/{tx['id']}", {"tags": ["x"]}),
        ("DELETE", f"/transactions/{tx['id']}", None), ("PUT", f"/categories/{cat['id']}", {"name": "Mine now"}),
        ("DELETE", f"/categories/{cat['id']}", None),
    ]:
        r = client.request(method, B + path, json=body, headers=H)
        assert r.status_code == 423 and "Excel workbook" in r.json()["detail"], (method, path, r.text)
    bulk = client.post(f"{B}/transactions/bulk", json={"ids": [t["id"] for t in _txs(client)], "action": "delete"}, headers=H).json()
    assert bulk == {"changed": 0, "skipped_locked": 4, "missing": 0} and len(_txs(client)) == 4


def test_a_file_that_is_open_missing_or_broken_keeps_what_was_read(client, tmp_path, monkeypatch):  # noqa: F811
    f = _write(tmp_path / "book.xlsx", _linked_file(LINKED))
    _link(client, f)

    def held(*a, **k):
        raise PermissionError(13, "Permission denied")

    _write(f, _linked_file(LINKED[:1]), bump=10)
    monkeypatch.setattr(wb, "_open", held)  # Excel on Windows holding the file
    r = client.post(f"{B}/workbook/sync", headers=H)
    assert r.status_code == 409 and "close it" in r.json()["detail"] and "stays as it is" in r.json()["detail"]
    assert len(_txs(client)) == 4
    st = client.get(f"{B}/workbook/link").json()
    assert (st["linked"], st["found"], st["last_status"]) == (True, True, "error") and "open in Excel" in st["last_error"]
    assert st["rows"] == {"accounts": 2, "transactions": 4} and st["last_read"]
    assert client.post(f"{B}/workbook/test", json={"path": str(f)}, headers=H).status_code == 400
    monkeypatch.setattr(wb, "_open", open)
    # Excel's own lock file beside it is noticed, and is never taken for the workbook.
    lock = _write(tmp_path / "~$book.xlsx", b"\x04Jane")
    assert client.get(f"{B}/workbook/link").json()["open_in_excel"] is True
    assert client.post(f"{B}/workbook/test", json={"path": str(lock)}, headers=H).status_code == 400
    lock.unlink()
    # Half-saved or not a workbook any more.
    _write(f, b"PK\x03\x04 half a file", bump=20)
    r = client.post(f"{B}/workbook/sync", headers=H)
    assert r.status_code == 409 and "can't be read as an Excel workbook" in r.json()["detail"] and len(_txs(client)) == 4
    _write(f, xlsx(Notes=[["nothing here"]]), bump=30)
    assert "no sheet called" in client.post(f"{B}/workbook/sync", headers=H).json()["detail"] and len(_txs(client)) == 4
    # Moved away.
    f.unlink()
    r = client.post(f"{B}/workbook/sync", headers=H)
    assert r.status_code == 409 and "can't find the linked workbook" in r.json()["detail"]
    st = client.get(f"{B}/workbook/link").json()
    assert (st["linked"], st["found"], st["modified"], st["rows"]["transactions"]) == (True, False, None, 4)
    # Back, and readable: the next sync takes it, even though it is older than what failed.
    _write(f, _linked_file(LINKED[:1]))
    r = client.post(f"{B}/workbook/sync", headers=H)
    assert r.status_code == 200 and len(_txs(client)) == 1 and r.json()["status"]["last_status"] == "ok" and r.json()["status"]["last_error"] is None
    # A Transactions sheet whose headings got lost is not read, and its rows are not taken for removed.
    _write(f, xlsx(Accounts=[["Name", "Type"], ["Joint checking", "Cash"], ["Joint savings", "Cash"]], Transactions=[["When", "Where"], [D1, "x"]]), bump=40)
    r = client.post(f"{B}/workbook/sync", headers=H).json()["report"]
    assert _counts(r, "transactions") == (0, 0, 0, 0, 0) and len(_txs(client)) == 1 and r["problems"][0]["sheet"] == "Transactions"


def test_the_workbook_is_one_step_of_a_sync_and_its_failure_is_only_its_own(client, tmp_path, monkeypatch):  # noqa: F811
    f = _write(tmp_path / "book.xlsx", _linked_file(LINKED))
    with _session() as s:
        st = sync_mod.run_sync(s, Settings(_env_file=None), specs=[])  # nothing linked: nothing to do, nothing wrong
        assert st.status == "ok" and "WORKBOOK" not in sync_mod.sync_errors(s)
    _link(client, f)
    _write(f, _linked_file([*LINKED, [D3, "Joint checking", -3, "Snack"]]), bump=10)
    with _session() as s:
        st = sync_mod.run_sync(s, Settings(_env_file=None), specs=[])
        assert st.status == "ok" and sync_mod.sync_errors(s) == {}
    assert len(_txs(client)) == 5  # the sync read the new row

    def held(*a, **k):
        raise PermissionError(13, "Permission denied")

    _write(f, _linked_file(LINKED[:1]), bump=20)
    monkeypatch.setattr(wb, "_open", held)
    with _session() as s:
        st = sync_mod.run_sync(s, Settings(_env_file=None), specs=[])  # returns; the reason is on record
        assert "close it" in sync_mod.sync_errors(s)["WORKBOOK"] and "Excel workbook" in st.message and st.last_finished
    assert len(_txs(client)) == 5 and client.get(f"{B}/workbook/link").json()["last_status"] == "error"
    monkeypatch.setattr(wb, "_open", open)

    def boom(*a, **k):
        raise RuntimeError("unexpected")

    real = wb.sync_linked
    monkeypatch.setattr(wb, "sync_linked", boom)  # even a bug in this step doesn't take the sync down
    seen = []
    monkeypatch.setattr("app.services.properties.adopt_copilot_properties", lambda s: seen.append("properties"))
    with _session() as s:
        st = sync_mod.run_sync(s, Settings(_env_file=None), specs=[])
        assert sync_mod.sync_errors(s) == {"WORKBOOK": "The linked workbook couldn't be read"} and seen == ["properties"]
    monkeypatch.setattr(wb, "sync_linked", real)
    with _session() as s:
        st = sync_mod.run_sync(s, Settings(_env_file=None), specs=[])
        assert st.status == "ok" and sync_mod.sync_errors(s) == {}
    assert len(_txs(client)) == 1


# ---------------------------------------------------------------------------
# Demo mode, the page, old databases
# ---------------------------------------------------------------------------


def test_demo_mode_allows_the_downloads_and_the_preview_and_blocks_the_rest(client, tmp_path, monkeypatch):  # noqa: F811
    f = _write(tmp_path / "book.xlsx", simple())
    monkeypatch.setattr(demo, "ACTIVE", True)
    writes = [("POST", "/workbook/import"), ("POST", "/imports/1/undo"), ("POST", "/workbook/test"), ("PUT", "/workbook/link"),
              ("POST", "/workbook/sync"), ("DELETE", "/workbook/link")]
    for method, path in writes:
        assert demo.blocked_reason(method, B + path), (method, path)
        r = client.request(method, B + path, json={"path": str(f)}, headers=H)
        assert r.status_code == 403 and r.json()["demo"] is True, (method, path)
    # Every write route of this API is in that list, apart from the preview, which writes nothing.
    from app.api.workbook import router

    routes = {(m, r.path) for r in router.routes for m in r.methods if m in ("POST", "PUT", "PATCH", "DELETE")}
    assert {(m, p.replace("{bid}", "1")) for m, p in routes} == {(m, B + p) for m, p in writes} | {("POST", f"{B}/workbook/preview")}
    assert demo.blocked_reason("POST", f"{B}/workbook/preview") is None and demo.blocked_reason("POST", f"{B}/workbook/preview/x")
    r = _post(client, "preview", simple([[D1, "Checking", -5, "Kiosk"]]))
    assert r.status_code == 200 and r.json()["totals"]["new"] == 3 and sum(_rows().values()) == _rows()["Setting"]
    for path in ("/workbook/template", "/workbook/export", "/workbook/link", "/imports"):
        assert demo.blocked_reason("GET", B + path) is None and client.get(B + path).status_code == 200, path


def test_the_page_offers_excel_in_plain_words(client):  # noqa: F811
    page = client.get("/accounts").text
    for words in ("openExcel()", "Download the template", "Import a file once", "Link a workbook", "Export to Excel", "Undo this import",
                  "Sync now", "Keep them here", "Remove them", "/api/book/workbook/template", "/api/book/workbook/export", "Copy as path"):
        assert words in page, words
    assert page.lstrip().startswith("<!doctype html>") and "Ledger" not in page and "source_ref" not in page and "ledger" not in page.lower()
    home = client.get("/").text
    for words in ("Import a file once", "Link a workbook", "Transfer to account", "Example:", "Sync now"):
        assert words in home, words  # Help → Accounts & transactions → Excel


def test_an_older_database_gains_the_new_columns_in_place(tmp_path, monkeypatch):
    from sqlalchemy import inspect, text
    from sqlmodel import create_engine

    from app.config import get_settings

    path = tmp_path / "old.db"
    monkeypatch.setattr(get_settings(), "DATABASE_PATH", path)
    eng = create_engine(f"sqlite:///{path}")
    db.set_engine(eng)
    db.init_db()
    with eng.begin() as conn:  # the layout before imports could be undone
        conn.execute(text("INSERT INTO ledgeraccount (name, category, currency, opening_balance, counted, source, closed, created_at, updated_at) "
                          "VALUES ('Old', 'cash', 'USD', 5, 1, 'manual', 0, '2026-01-01', '2026-01-01')"))
        for t in ("ledgeraccount", "holding", "balancepoint", "category"):
            conn.execute(text(f"ALTER TABLE {t} DROP COLUMN import_batch_id"))
        conn.execute(text("DROP TABLE importbatch"))
    db.init_db()
    for t in ("ledgeraccount", "holding", "balancepoint", "category"):
        assert "import_batch_id" in {c["name"] for c in inspect(eng).get_columns(t)}, t
    assert "importbatch" in inspect(eng).get_table_names()
    with Session(eng) as s:
        (a,) = s.exec(select(LedgerAccount)).all()
        assert (a.name, a.opening_balance, a.import_batch_id) == ("Old", 5, None)
    eng.dispose()

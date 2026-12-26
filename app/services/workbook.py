"""The Coldbook workbook: an Excel file (or a CSV) for the Accounts page (/accounts, /api/book/workbook/...).

Three uses of one format:
  template   an empty workbook with the right sheets, made when asked for (`template_bytes`);
  export     the accounts, transactions, balances, holdings and categories written out in it (`export_bytes`);
  reading    a one-time import (`preview`, `import_file`, `undo`), or a workbook on disk that stays the source
             of truth and is read again on every sync (`set_link`, `sync_linked`, `unlink`).

The format. One .xlsx with a "Read me" sheet and five data sheets (SHEETS below). Sheets and columns are found
by their heading, in any order, whatever the capitals, spaces and punctuation, with a few synonyms. Only the
Accounts sheet is required (a .csv is one sheet, recognized by its headings, and needs no Accounts sheet).
A row with a cell that starts with "Example:" is ignored: that is how the template's sample rows are marked.

Reading has two halves. `parse` turns the file into typed rows and a list of problems without looking at the
database. `_Apply` writes them (flush only, never commit) and counts what is new, changed, unchanged, removed
and skipped per sheet: a preview runs it and rolls back, an import or sync runs it and commits.

Row identity of a transaction: the ID column when the row has one, otherwise `row-` + a hash of account name,
date, amount, normalized payee and how many identical rows came before it in the file. It is stored in
`LedgerTx.source_ref`. Reading the same file again therefore adds nothing, and two identical rows stay two rows.

Sources. An import writes rows with source `import` (yours to change afterwards) under an ImportBatch. The
linked workbook writes source `workbook`: locked in the app (app/services/ledger.py `ensure_editable`), replaced
on every read, and removed when they leave the file. Your own notes and tags on those rows live in TxOverlay
under (source, source_ref), so they survive. The linked file is only ever opened for reading.

An account has one source. A workbook account with the name of an account kept another way is not merged: it is
reported, and its rows are skipped.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import func
from sqlmodel import Session, select

from app.models import (LOCKED_SOURCES, BalancePoint, Category, Holding, HoldingDay, ImportBatch, LedgerAccount, LedgerTx,
                        LedgerTxTag, PayeeMemory, Setting, Tag, TxOverlay, utcnow)
from app.services import ledger as book
from app.services import region

EXAMPLE = "Example:"  # a row with a cell that starts with this is a sample row: never read
LINKS_KEY = "book:workbook_links"  # Setting: JSON list of linked workbooks (one for now)
MAX_BYTES = 30 * 1024 * 1024
MAX_PROBLEMS = 300
EXTENSIONS = (".xlsx", ".xlsm", ".csv")
_open = open  # tests swap this to act out a file that Excel holds locked

LOCKED_FILE = ("Coldbook couldn't open the file. If it's open in Excel, close it (or wait until Excel has finished "
               "saving) and try again. What Coldbook already has stays as it is.")


class WorkbookError(ValueError):
    """The file as a whole can't be used. The message is written for the person, not for a log."""


# ---------------------------------------------------------------------------
# The format
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Col:
    key: str
    title: str
    required: bool = False
    synonyms: tuple[str, ...] = ()
    kind: str = "text"  # text | date | money | number
    width: int = 16
    help: str = ""


@dataclass(frozen=True)
class Sheet:
    key: str
    title: str
    names: tuple[str, ...]  # other sheet names taken for this one
    row: str  # what one row is
    cols: tuple[Col, ...]


ACCOUNT_TYPES = {"cash": "Cash", "investment": "Investment", "retirement": "Retirement", "credit": "Credit card",
                 "loan": "Loan", "other": "Other"}
KINDS = {"income": "Income", "expense": "Expense", "transfer": "Transfer"}
_TYPE_WORDS = {"cash": "cash", "checking": "cash", "savings": "cash", "bank": "cash", "current": "cash",
               "moneymarket": "cash", "investment": "investment", "investments": "investment",
               "brokerage": "investment", "retirement": "retirement", "ira": "retirement", "rothira": "retirement",
               "401k": "retirement", "pension": "retirement", "creditcard": "credit", "credit": "credit",
               "card": "credit", "loan": "loan", "mortgage": "loan", "debt": "loan", "other": "other"}
_KIND_WORDS = {"income": "income", "expense": "expense", "expenses": "expense", "spending": "expense",
               "transfer": "transfer", "transfers": "transfer"}

SHEETS: tuple[Sheet, ...] = (
    Sheet("accounts", "Accounts", ("account",), "an account", (
        Col("name", "Name", True, ("accountname", "account"), width=28, help="What you call the account."),
        Col("type", "Type", True, ("accounttype", "kind"), width=14,
            help="Cash, Investment, Retirement, Credit card, Loan or Other."),
        Col("institution", "Institution", False, ("bank", "provider"), width=22, help="The bank or broker."),
        Col("currency", "Currency", False, ("ccy",), width=10, help="Three letters, like USD or CAD. Your own currency when empty."),
        Col("opening_balance", "Opening balance", False, ("startingbalance", "startbalance", "balance"), "money",
            help="What the account held on the opening date. For a credit card or loan: what you owed, as a "
                 "positive number."),
        Col("opening_date", "Opening date", False, ("startdate", "opened", "asof"), "date",
            help="The day the opening balance was true."),
        Col("owner", "Owner", False, ("owners",), width=18, help="Free text. Kept in the account's notes."),
        Col("notes", "Notes", False, ("note", "memo", "comment", "comments"), width=36),
    )),
    Sheet("transactions", "Transactions", ("transaction", "register"), "a transaction", (
        Col("date", "Date", True, ("transactiondate", "posted", "posteddate", "postingdate"), "date", 13),
        Col("account", "Account", True, ("accountname",), width=26,
            help="The account's name, as on the Accounts sheet."),
        Col("amount", "Amount", True, ("value",), "money", 14,
            help="Negative for money out (a purchase), positive for money in (a deposit)."),
        Col("payee", "Payee", False, ("description", "merchant", "name"), width=30, help="Who it was paid to or by."),
        Col("category", "Category", False, (), width=24,
            help='A category name. "Food > Groceries" or "Food: Groceries" picks a subcategory.'),
        Col("tags", "Tags", False, ("tag", "labels"), width=20, help="Separate several with commas."),
        Col("memo", "Memo", False, ("notes", "note", "comment", "comments"), width=30),
        Col("transfer_to", "Transfer to account", False, ("transferto", "transferaccount", "toaccount", "transfer"),
            width=24, help="For money moved between two of your accounts: the name of the other account."),
        Col("id", "ID", False, ("transactionid", "reference", "ref", "uniqueid"), width=20,
            help="Optional. Your own unique id for the row, so it is recognized when you change it later."),
    )),
    Sheet("balances", "Balances", ("balance", "balancehistory"), "an account's balance on a date", (
        Col("date", "Date", True, ("asof",), "date", 13),
        Col("account", "Account", True, ("accountname",), width=26),
        Col("balance", "Balance", True, ("amount", "value"), "money",
            help="What the account held at the end of that day (what you owed, for a credit card or loan)."),
    )),
    Sheet("holdings", "Holdings", ("holding", "positions", "investments"), "a position", (
        Col("account", "Account", True, ("accountname",), width=26, help="An Investment or Retirement account."),
        Col("symbol", "Symbol", True, ("ticker",), width=12, help="Like VTI."),
        Col("quantity", "Quantity", True, ("shares", "units", "qty"), "number", 14),
        Col("name", "Name", False, ("description", "security"), width=30),
        Col("cost_basis", "Cost basis", False, ("cost", "totalcost"), "money", help="What you paid in total."),
        Col("price", "Price", False, ("lastprice", "unitprice"), "money", 14, help="For one share or unit."),
        Col("price_date", "Price date", False, ("priceasof", "asof"), "date", 13),
    )),
    Sheet("categories", "Categories", ("category",), "a category", (
        Col("name", "Name", True, ("category",), width=26),
        Col("kind", "Kind", True, ("type",), width=12, help="Income, Expense or Transfer."),
        Col("parent", "Parent", False, ("parentcategory", "group"), width=24,
            help="Leave empty for a top-level category; otherwise the name of the category it sits under."),
    )),
)
SHEET = {sh.key: sh for sh in SHEETS}
_CSV_ORDER = ("transactions", "holdings", "balances", "accounts", "categories")
COUNT_KEYS = ("new", "changed", "unchanged", "removed", "skipped")


def _norm(x) -> str:
    """A heading as it is compared: lower case, letters and digits only ("Opening Balance:" -> "openingbalance")."""
    return re.sub(r"[^a-z0-9]", "", str(x or "").casefold())


_SHEET_NAMES = {n: sh.key for sh in SHEETS for n in (_norm(sh.title), *sh.names)}
_HEADINGS = {sh.key: {n: c.key for c in reversed(sh.cols) for n in (*c.synonyms, _norm(c.title))} for sh in SHEETS}


def _key(name) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip().casefold()


# ---------------------------------------------------------------------------
# Cells
# ---------------------------------------------------------------------------


class _NoValue:
    """A formula cell whose result isn't stored in the file."""


_NOVALUE = _NoValue()
_EXCEL_ERRORS = {"#REF!", "#N/A", "#VALUE!", "#DIV/0!", "#NAME?", "#NUM!", "#NULL!"}
_NO_CACHE = "This cell is a formula and its result isn't stored in the file. Open and save the file in Excel so the value is stored."


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "Yes" if v else "No"
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    if isinstance(v, datetime):
        return v.date().isoformat() if (v.hour, v.minute, v.second) == (0, 0, 0) else v.isoformat(sep=" ")
    if isinstance(v, date):
        return v.isoformat()
    return re.sub(r"\s+", " ", str(v)).strip()


def to_number(v) -> float | None:
    """A number from a cell: 1234.5, "$1,234.50", "(45.00)", "1.234,50 EUR", "12-". None when empty."""
    if isinstance(v, bool):
        raise ValueError
    if isinstance(v, (int, float)):
        if not math.isfinite(v):
            raise ValueError
        return float(v)
    t = str(v or "").strip()
    if t in ("", "-", "–", "—"):
        return None
    neg = t.startswith("(") and t.endswith(")")
    if neg:
        t = t[1:-1]
    t = re.sub(r"^[A-Za-z]{1,3}\b|\b[A-Za-z]{1,3}$", "", t)  # a currency code before or after: USD 12, 12 EUR
    t = re.sub(r"[$€£¥₹\s\u00a0']", "", t).replace("−", "-")
    if t.endswith("-"):
        neg, t = not neg, t[:-1]
    if t.startswith("-"):
        neg, t = not neg, t[1:]
    elif t.startswith("+"):
        t = t[1:]
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") else t.replace(",", "")
    elif "," in t:
        head, _, tail = t.rpartition(",")
        t = f"{head}.{tail}" if len(tail) in (1, 2) and "," not in head else t.replace(",", "")
    if not re.fullmatch(r"\d+(\.\d*)?|\.\d+", t):
        raise ValueError
    return -float(t) if neg else float(t)


_DATE_FORMATS = ("%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d-%b-%y")


def to_date(v) -> date | None:
    """A day from a cell: a real date, 2026-03-09, 3/9/2026, 3/9/26, Mar 9, 2026. None when empty."""
    if isinstance(v, datetime):
        d = v.date()
    elif isinstance(v, date):
        d = v
    elif isinstance(v, bool):
        raise ValueError
    elif isinstance(v, (int, float)):
        if not 20000 < v < 80000:  # an Excel day number (a date cell formatted as a number)
            raise ValueError
        d = date(1899, 12, 30) + timedelta(days=int(v))
    else:
        t = str(v or "").strip()
        if not t:
            return None
        d = None
        if m := re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T ].*)?", t):
            d = date(int(m[1]), int(m[2]), int(m[3]))
        elif m := re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})", t):
            month, day, year = int(m[1]), int(m[2]), int(m[3])
            if year < 100:
                year += 2000 if year < 70 else 1900
            if month > 12 >= day:  # 25/3/2026 can only be day first
                month, day = day, month
            d = date(year, month, day)
        else:
            for f in _DATE_FORMATS:
                try:
                    d = datetime.strptime(t, f).date()
                    break
                except ValueError:
                    continue
        if d is None:
            raise ValueError
    if not 1950 <= d.year <= 2100:
        raise ValueError
    return d


# ---------------------------------------------------------------------------
# Reading a file into rows (no database)
# ---------------------------------------------------------------------------


@dataclass
class Problem:
    sheet: str
    row: int | None
    column: str | None
    message: str
    level: str = "error"  # error: the row (or cell) was left out | warning: read, with something you should know

    def view(self) -> dict:
        return {"sheet": self.sheet, "row": self.row, "column": self.column, "message": self.message,
                "level": self.level}


@dataclass
class Table:
    key: str
    present: bool = False
    readable: bool = True  # False: the sheet is there but its headings weren't found
    rows: list[dict] = field(default_factory=list)
    skipped: int = 0


@dataclass
class Parsed:
    kind: str  # workbook | csv
    file_name: str
    file_hash: str
    tables: dict[str, Table]
    problems: list[Problem]


def _find_header(grid: list[list], sheet: Sheet) -> tuple[int, dict[str, int]] | None:
    """The first of the first 10 rows that has every required heading: (its index, column key -> position)."""
    names = _HEADINGS[sheet.key]
    need = {c.key for c in sheet.cols if c.required}
    for i, row in enumerate(grid[:10]):
        found: dict[str, int] = {}
        for j, v in enumerate(row):
            k = names.get(_norm(v)) if isinstance(v, str) else None
            if k and k not in found:
                found[k] = j
        if need <= set(found):
            return i, found
    return None


def _grids_xlsx(data: bytes) -> dict[str, list[list]]:
    """Each known sheet as rows of cell values. Values are the ones Excel last calculated; a formula with no
    stored result comes back as _NOVALUE (the workbook is read a second time, as formulas, to tell)."""
    from openpyxl import load_workbook

    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise WorkbookError("This is an older .xls file, or a workbook protected with a password. Save it as an "
                            "Excel workbook (.xlsx) without a password and try again.")
    try:
        values = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        formulas = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError, EOFError):
        raise WorkbookError("This file can't be read as an Excel workbook (.xlsx). If Excel is saving it right "
                            "now, try again in a moment.") from None
    out: dict[str, list[list]] = {}
    try:
        for ws in values.worksheets:
            key = _SHEET_NAMES.get(_norm(ws.title))
            if key is None or key in out or not hasattr(ws, "iter_rows"):
                continue
            wf = formulas[ws.title]
            for w in (ws, wf):
                try:
                    w.reset_dimensions()  # some writers store a wrong size; read what is there
                except AttributeError:
                    pass
            rows: list[list] = []
            fit = wf.iter_rows(values_only=True)
            for vals in ws.iter_rows(values_only=True):
                forms = next(fit, ())
                row = list(vals)
                for j, v in enumerate(row):
                    if v is None and j < len(forms) and isinstance(forms[j], str) and forms[j].startswith("="):
                        row[j] = _NOVALUE
                rows.append(row)
            while rows and all(_blank(v) for v in rows[-1]):
                rows.pop()
            out[key] = rows
    finally:
        values.close()
        formulas.close()
    return out


def _grid_csv(data: bytes) -> list[list]:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise WorkbookError("This file isn't readable as text. Save it as CSV (comma separated) and try again.")
    if "\x00" in text:
        raise WorkbookError("This doesn't look like a CSV file. Save it as CSV (comma separated) and try again.")
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    delim = max(",;\t", key=first.count) if first else ","
    return [list(r) for r in csv.reader(io.StringIO(text, newline=""), delimiter=delim)]


def parse(data: bytes, file_name: str) -> Parsed:
    """Typed rows and problems from the bytes of a workbook or CSV. Raises WorkbookError when the file as a
    whole can't be used."""
    if not data:
        raise WorkbookError("This file is empty.")
    if len(data) > MAX_BYTES:
        raise WorkbookError("This file is too big to read (over 30 MB).")
    name = os.path.basename(str(file_name or "").replace("\\", "/")) or "workbook.xlsx"
    ext = os.path.splitext(name)[1].lower()
    if ext == ".xls":
        raise WorkbookError("Older .xls files can't be read. In Excel, use Save As and pick Excel Workbook (.xlsx).")
    is_csv = ext == ".csv" or (ext not in EXTENSIONS and data[:2] != b"PK")
    tables = {sh.key: Table(sh.key) for sh in SHEETS}
    problems: list[Problem] = []
    if is_csv:
        grid = _grid_csv(data)
        hit = next(((k, h) for k in _CSV_ORDER if (h := _find_header(grid, SHEET[k]))), None)
        if hit is None:
            raise WorkbookError("Coldbook couldn't tell what this CSV holds. Its first row needs the column names: "
                                "Date, Account and Amount for transactions (or Date, Account, Balance; or Account, "
                                "Symbol, Quantity; or Name, Type for accounts).")
        grids, headers = {hit[0]: grid}, {hit[0]: hit[1]}
    else:
        grids = _grids_xlsx(data)
        if "accounts" not in grids:
            raise WorkbookError('This workbook has no sheet called "Accounts". Start from the Coldbook template, '
                                "or add an Accounts sheet with the columns Name and Type.")
        headers = {k: _find_header(g, SHEET[k]) for k, g in grids.items()}
        if headers["accounts"] is None:
            raise WorkbookError("The Accounts sheet needs the column headings Name and Type within its first 10 rows.")
    for key, grid in grids.items():
        t, sh = tables[key], SHEET[key]
        t.present = True
        if headers[key] is None:
            t.readable = False
            need = ", ".join(c.title for c in sh.cols if c.required)
            problems.append(Problem(sh.title, None, None, f"Coldbook couldn't find the column headings ({need}) in the "
                                    "first 10 rows, so this sheet was not read."))
            continue
        _read_rows(sh, grid, *headers[key], t, problems)
    return Parsed("csv" if is_csv else "workbook", name, hashlib.sha256(data).hexdigest(), tables, problems)


def _read_rows(sh: Sheet, grid: list[list], head: int, where: dict[str, int], t: Table, problems: list[Problem]) -> None:
    cols = {c.key: c for c in sh.cols}
    seen_ids: set[str] = set()
    seen_names: set = set()
    counts: dict[tuple, int] = {}
    for i in range(head + 1, len(grid)):
        cells, n = grid[i], i + 1
        if all(_blank(v) for v in cells):
            continue
        if any(isinstance(v, str) and v.lstrip().casefold().startswith(EXAMPLE.casefold()) for v in cells):
            continue
        bad = False
        row: dict = {"_row": n}

        def problem(key: str | None, msg: str, level: str = "error"):
            problems.append(Problem(sh.title, n, cols[key].title if key else None, msg, level))

        for key, c in cols.items():
            j = where.get(key)
            v = cells[j] if j is not None and j < len(cells) else None
            if v is _NOVALUE:
                problem(key, _NO_CACHE, "error" if c.required else "warning")
                bad, v = bad or c.required, None
            elif isinstance(v, str) and v.strip().upper() in _EXCEL_ERRORS:
                problem(key, f"This cell shows an error in Excel ({v.strip()}). Fix it there and save the file.",
                        "error" if c.required else "warning")
                bad, v = bad or c.required, None
            try:
                if c.kind == "date":
                    val = to_date(v)
                elif c.kind in ("money", "number"):
                    val = to_number(v)
                else:
                    val = _text(v) or None
            except (ValueError, OverflowError):
                what = ("a date Coldbook can read. Use a date cell, or text like 2026-03-09 or 3/9/2026"
                        if c.kind == "date" else "a number")
                problem(key, f'"{_text(v)[:40]}" isn\'t {what}.', "error" if c.required else "warning")
                bad, val = bad or c.required, None
            if val is None and c.required and not bad:
                problem(key, f"{c.title} is empty.")
                bad = True
            row[key] = val
        if not bad:
            bad = _check_row(sh.key, row, problem, seen_ids, seen_names, counts)
        if bad:
            t.skipped += 1
        else:
            t.rows.append(row)


def _check_row(sheet: str, r: dict, problem, seen_ids: set, seen_names: set, counts: dict) -> bool:
    """Checks that need no database, and the transaction's identity. True when the row has to be left out."""
    if sheet == "accounts":
        r["category"] = _TYPE_WORDS.get(_norm(r["type"]))
        if r["category"] is None:
            problem("type", f'"{r["type"][:40]}" isn\'t a type of account. Use Cash, Investment, Retirement, Credit card, Loan or Other.')
            return True
        cur = (r["currency"] or region.currency()).upper()
        if not re.fullmatch(r"[A-Z]{3}", cur):
            problem("currency", f'"{cur[:20]}" isn\'t a currency code. Use three letters, like USD or EUR.')
            return True
        r["currency"] = cur
        if _key(r["name"]) in seen_names:
            problem("name", f'There are two accounts called "{r["name"]}". Only the first one was read.')
            return True
        seen_names.add(_key(r["name"]))
    elif sheet == "transactions":
        r["amount"] = round(r["amount"], 2)
        if not r["amount"]:
            problem("amount", "The amount is zero.")
            return True
        if abs(r["amount"]) > 1e13:
            problem("amount", "The amount is too large.")
            return True
        r["tags"] = [x.strip() for x in re.split(r"[,;]", r["tags"] or "") if x.strip()]
        r["payee"] = (r["payee"] or "")[:120]
        r["memo"] = (r["memo"] or "")[:300] or None
        if r["id"]:
            ident = r["id"][:120]
            if ident in seen_ids:
                problem("id", f'The ID "{ident[:40]}" is used by an earlier row too. Give each row its own ID.')
                return True
        else:
            base = (_key(r["account"]), r["date"].isoformat(), f'{r["amount"]:.2f}', book.normalize_payee(r["payee"]))
            r["_occurrence"] = counts.get(base, 0)
            counts[base] = r["_occurrence"] + 1
            ident = "row-" + hashlib.sha1("|".join((*base, str(r["_occurrence"]))).encode()).hexdigest()[:24]
        seen_ids.add(ident)
        r["_ident"] = ident
    elif sheet == "balances":
        r["balance"] = round(r["balance"], 2)
        k = (_key(r["account"]), r["date"])
        if k in seen_names:
            problem("date", f'{r["account"]} has two balances for {r["date"].isoformat()}. Only the first one was read.')
            return True
        seen_names.add(k)
    elif sheet == "holdings":
        r["symbol"] = r["symbol"][:20].upper()
        if r["quantity"] < 0:
            problem("quantity", "The quantity can't be negative.")
            return True
        for k in ("price", "cost_basis"):
            if r[k] is not None and r[k] < 0:
                problem(k, "This can't be negative. The cell was left out.", "warning")
                r[k] = None
    elif sheet == "categories":
        r["kind"] = _KIND_WORDS.get(_norm(r["kind"]))
        if r["kind"] is None:
            problem("kind", "Use Income, Expense or Transfer.")
            return True
        k = (_key(r["parent"]), _key(r["name"]))
        if k in seen_names:
            return True  # the same category twice: nothing to say
        seen_names.add(k)
    return False


# ---------------------------------------------------------------------------
# Writing the rows (flush only; the caller commits or rolls back)
# ---------------------------------------------------------------------------


def _naive(d: datetime | None) -> datetime | None:
    return d.replace(tzinfo=None) if d is not None else None


def export_id(t: LedgerTx) -> str:
    """The ID a transaction gets in an export: its own id from where it came from, or one made from its number
    here plus a check on when it was written (so the number of another database's row is never taken for it)."""
    if t.source_ref:
        return t.source_ref
    return f"CB{t.id}-{hashlib.sha1(_naive(t.created_at).isoformat().encode()).hexdigest()[:6]}"


class _Apply:
    def __init__(self, s: Session, parsed: Parsed, source: str, batch: ImportBatch | None = None):
        self.s, self.p, self.source, self.batch = s, parsed, source, batch
        self.linked = source == "workbook"
        self.batch_id = batch.id if batch else None
        self.stamp = batch.created_at if batch else utcnow()
        self.today = book.today()
        self.problems: list[Problem] = list(parsed.problems)
        self.counts = {k: dict.fromkeys(COUNT_KEYS, 0) for k in SHEET}
        for k, t in parsed.tables.items():
            self.counts[k]["skipped"] = t.skipped
        self.undo: dict = {"balances": {}, "categories": {}}
        self.conflicts = 0
        self.all_accounts = list(s.exec(select(LedgerAccount).order_by(LedgerAccount.id.desc())).all())
        self.by_name = {_key(a.name): a for a in self.all_accounts}  # the oldest of a name wins
        self.accts: dict[str, LedgerAccount] = {}  # accounts the file's rows may be written to
        self.blocked: set[str] = set()
        self.seen_accounts: set[int] = set()
        self.seen_cats: set[int] = set()
        self.cat_rows = list(s.exec(select(Category).order_by(Category.id)).all())

    # ---- small things ---------------------------------------------------------

    def rows(self, key: str) -> list[dict]:
        return self.p.tables[key].rows

    def problem(self, sheet: str, row: int | None, column: str | None, msg: str, level: str = "error") -> None:
        # A row read by the import wizard knows the sheet of the file it came from (app/services/import_wizard.py).
        self.problems.append(Problem(getattr(row, "sheet", None) or SHEET[sheet].title, row, column, msg, level))

    def skip(self, sheet: str) -> None:
        self.counts[sheet]["skipped"] += 1

    def count(self, sheet: str, what: str) -> None:
        self.counts[sheet][what] += 1

    # ---- accounts ---------------------------------------------------------------

    def _conflict(self, key: str, name: str, sheet: str, row: int | None, column: str) -> None:
        self.blocked.add(key)
        self.conflicts += 1
        other = self.by_name[key]
        if self.linked:
            how = {"manual": "you keep by hand", "import": "you imported"}.get(other.source, "that comes from " + book.SOURCE_NAMES.get(other.source, other.source))
            msg = (f'"{name}" is already an account {how} in Coldbook. An account can come from one place only, so '
                   "it was not merged and its rows were skipped. Rename one of the two, or move it into the "
                   "workbook: export it to Excel, copy its rows into this workbook, then delete it in Coldbook.")
        else:
            msg = (f'"{name}" comes from {book.SOURCE_NAMES.get(other.source, other.source)} and can\'t be changed '
                   "here, so its rows were skipped. Use another account name in the file.")
        self.problem(sheet, row, column, msg)

    def _usable(self, a: LedgerAccount) -> bool:
        return a.source == "workbook" if self.linked else a.source not in LOCKED_SOURCES

    def _new_account(self, name: str, category: str, **fields) -> LedgerAccount:
        a = LedgerAccount(name=name[:80], category=category, source=self.source, import_batch_id=self.batch_id,
                          source_ref=_key(name)[:80] if self.linked else None, created_at=self.stamp,
                          updated_at=self.stamp, **fields)
        self.s.add(a)
        self.s.flush()
        self.all_accounts.append(a)
        self.by_name[_key(name)] = a
        self.accts[_key(name)] = a
        self.seen_accounts.add(a.id)
        self.count("accounts", "new")
        return a

    def account_rows(self) -> None:
        for r in self.rows("accounts"):
            key = _key(r["name"])
            notes = " · ".join(x for x in (r["notes"], f'Owner: {r["owner"]}' if r["owner"] else None) if x)[:500] or None
            want = {"institution": (r["institution"] or "")[:80] or None, "category": r["category"],
                    "currency": r["currency"], "opening_balance": round(r["opening_balance"] or 0.0, 2),
                    "opening_date": r["opening_date"], "notes": notes}
            a = self.by_name.get(key)
            if a is None:
                self._new_account(r["name"], **want)
            elif not self._usable(a):
                self._conflict(key, r["name"], "accounts", r["_row"], "Name")
                self.skip("accounts")
            else:
                self.accts[key] = a
                self.seen_accounts.add(a.id)
                if not self.linked:  # an account you already have is left the way you keep it
                    self.count("accounts", "unchanged")
                    continue
                want["name"] = r["name"][:80]
                if all(getattr(a, k) == v for k, v in want.items()):
                    self.count("accounts", "unchanged")
                else:
                    for k, v in want.items():
                        setattr(a, k, v)
                    a.updated_at = utcnow()
                    self.s.add(a)
                    self.count("accounts", "changed")

    def account(self, name: str, sheet: str, row: int, default: str = "cash") -> LedgerAccount | None:
        """The account a row names; None when the row has to be skipped (the reason is reported once)."""
        key = _key(name)
        if key in self.accts:
            return self.accts[key]
        if key in self.blocked:
            return None
        a = self.by_name.get(key)
        if a is not None:
            if not self._usable(a):
                self._conflict(key, name, sheet, row, "Account")
                return None
            self.accts[key] = a
            self.seen_accounts.add(a.id)
            return a
        a = self._new_account(name, default)
        self.problem(sheet, row, "Account", f'"{name}" isn\'t on the Accounts sheet or in Coldbook yet. It was added as '
                     f"{'an' if default == 'investment' else 'a'} {ACCOUNT_TYPES[default]} account.", "warning")
        return a

    # ---- categories -------------------------------------------------------------

    def _find_cat(self, name: str, parent_id: int | None) -> Category | None:
        k = _key(name)
        return next((c for c in self.cat_rows if c.parent_id == parent_id and _key(c.name) == k), None)

    def _new_cat(self, name: str, kind: str, parent_id: int | None) -> Category:
        c = Category(name=name[:60], kind=kind, parent_id=parent_id, source=self.source, import_batch_id=self.batch_id)
        self.s.add(c)
        self.s.flush()
        self.cat_rows.append(c)
        if self.batch_id:
            self.undo["categories"][str(c.id)] = [c.name, c.kind, c.parent_id]
        self.count("categories", "new")
        return c

    def category_rows(self) -> None:
        for r in self.rows("categories"):
            parent = None
            if r["parent"]:
                parent = self._find_cat(r["parent"], None) or self._new_cat(r["parent"], r["kind"], None)
                self.seen_cats.add(parent.id)
            c = self._find_cat(r["name"], parent.id if parent else None)
            kind = parent.kind if parent else r["kind"]
            if c is None:
                c = self._new_cat(r["name"], kind, parent.id if parent else None)
            elif self.linked and c.source == "workbook" and c.kind != kind:
                c.kind = kind
                self.s.add(c)
                for child in self.cat_rows:
                    if child.parent_id == c.id:
                        child.kind = kind
                        self.s.add(child)
                self.count("categories", "changed")
            else:
                self.count("categories", "unchanged")
            self.seen_cats.add(c.id)

    def category(self, text: str | None, row: int, amount: float) -> int | None:
        """The category a transaction names, made (with a warning) when it doesn't exist."""
        if not text:
            return None
        name = text.replace("›", ">")
        c = self._find_cat(name, None)
        parts = [name]
        if c is None:
            parts = [x.strip() for x in re.split(r"\s*>\s*|\s*:\s+|:", name, maxsplit=1) if x.strip()]
            if not parts:
                return None
        if c is None and len(parts) == 1:
            hits = [x for x in self.cat_rows if x.parent_id is not None and _key(x.name) == _key(parts[0])]
            c = hits[0] if len(hits) == 1 else None
        made = []
        if c is None:
            kind = "income" if amount > 0 else "expense"
            c = self._find_cat(parts[0], None)
            if c is None:
                c = self._new_cat(parts[0], kind, None)
                made.append(c.name)
            if len(parts) == 2:
                self.seen_cats.add(c.id)
                child = self._find_cat(parts[1], c.id)
                if child is None:
                    child = self._new_cat(parts[1], c.kind, c.id)
                    made.append(f"{c.name} > {child.name}")
                c = child
        if made:
            self.problem("transactions", row, "Category", f'The category "{made[-1]}" didn\'t exist yet. It was added as '
                         f"{'an' if c.kind in ('income', 'expense') else 'a'} {c.kind} category.", "warning")
        self.seen_cats.add(c.id)
        if c.parent_id:
            self.seen_cats.add(c.parent_id)
        return c.id

    # ---- transactions -----------------------------------------------------------

    def transaction_rows(self) -> None:
        s = self.s
        rows = self.rows("transactions")
        if self.linked:
            pool = s.exec(select(LedgerTx).where(LedgerTx.source == "workbook")).all()
        else:
            pool = s.exec(select(LedgerTx).where(LedgerTx.source.not_in(LOCKED_SOURCES))).all() if rows else []
        by_ref = {t.source_ref: t for t in pool if t.source_ref}
        by_id = {t.id: t for t in pool}
        by_hash = {(t.account_id, t.dedupe_hash): t for t in pool if t.dedupe_hash} if not self.linked else {}
        tag_of: dict[int, set[str]] = {}
        if pool:
            for tid, name in s.exec(select(LedgerTxTag.tx_id, Tag.name).join(Tag, Tag.id == LedgerTxTag.tag_id)).all():
                tag_of.setdefault(tid, set()).add(name.casefold())

        items: list[dict] = []
        claimed: set[int] = set()
        for r in rows:
            a = self.account(r["account"], "transactions", r["_row"])
            if a is None:
                self.skip("transactions")
                continue
            ident = r["_ident"]
            old = by_ref.get(ident)
            loose = False  # found by what it says, not by an id: yours, so left exactly as it is
            if old is None and not self.linked:
                if m := re.fullmatch(r"CB(\d+)-[0-9a-f]{6}", ident):
                    cand = by_id.get(int(m[1]))
                    old = cand if cand is not None and export_id(cand) == ident else None
                elif not r["id"]:
                    old = by_hash.get((a.id, book.dedupe_hash(a.id, r["date"], r["amount"], r["payee"], r["_occurrence"])))
                    loose = old is not None
            if old is not None and old.id in claimed:
                old, loose = None, False
            if old is not None:
                claimed.add(old.id)
            items.append({"r": r, "a": a, "ident": ident, "old": old, "loose": loose, "pair": None, "make": None,
                          "cat": self.category(r["category"], r["_row"], r["amount"]), "tags": r["tags"],
                          "transfer": bool(r["transfer_to"])})

        # Transfers: find the other side among the rows, or write it.
        by_key: dict[tuple, list[dict]] = {}
        by_day: dict[tuple, list[dict]] = {}
        for it in items:
            by_key.setdefault((it["a"].id, it["r"]["date"], it["r"]["amount"]), []).append(it)
            by_day.setdefault((it["a"].id, it["r"]["date"]), []).append(it)
        for it in items:
            r, a = it["r"], it["a"]
            if not it["transfer"] or it["pair"] is not None:
                continue
            if _key(r["transfer_to"]) == _key(a.name):
                self.problem("transactions", r["_row"], "Transfer to account", "A transfer needs two different accounts. "
                             "This row was read as one side of a transfer.", "warning")
                continue
            other = self.account(r["transfer_to"], "transactions", r["_row"])
            if other is None:
                self.problem("transactions", r["_row"], "Transfer to account", f'The other side wasn\'t written, because '
                             f'"{r["transfer_to"]}" can\'t take rows from this file.', "warning")
                continue

            def free(c, _it=it, _a=a):
                back = c["r"]["transfer_to"]
                return c["pair"] is None and c is not _it and (not back or _key(back) == _key(_a.name))

            cands = [c for c in by_key.get((other.id, r["date"], -r["amount"]), []) if free(c)]
            if not cands and a.currency != other.currency:  # two currencies: the amounts differ, the rows name each other
                cands = [c for c in by_day.get((other.id, r["date"]), [])
                         if free(c) and c["r"]["transfer_to"] and (c["r"]["amount"] > 0) != (r["amount"] > 0)]
            if cands:
                def rank(c, _it=it):
                    was = bool(_it["old"] is not None and c["old"] is not None and _it["old"].transfer_pair_id == c["old"].id)
                    return (not was, not c["r"]["transfer_to"])
                c = min(cands, key=rank)
                it["pair"], c["pair"], c["transfer"] = c, it, True
                it["payee"] = r["payee"] or book._transfer_payee(r["amount"], other)
                c["payee"] = c["r"]["payee"] or book._transfer_payee(c["r"]["amount"], a)
            elif a.currency != other.currency:
                self.problem("transactions", r["_row"], "Transfer to account", f"{a.name} and {other.name} use different "
                             "currencies. Add the other side as its own row, with the amount received.", "warning")
            else:
                it["make"] = other
                it["payee"] = r["payee"] or book._transfer_payee(r["amount"], other)

        seen: set[str] = set()
        for it in items:
            tx = self._write_tx(it, it["a"], it["r"]["amount"], it.get("payee", it["r"]["payee"]), it["ident"], it["old"], tag_of, "transactions")
            it["tx"] = tx
            seen.add(it["ident"])
        for it in items:
            want = None
            if it["pair"] is not None:
                want = it["pair"]["tx"]
            elif it["make"] is not None:
                r, other, ident = it["r"], it["make"], it["ident"] + ":pair"
                old = by_ref.get(ident)
                if old is None and it["old"] is not None and it["old"].transfer_pair_id:
                    cand = by_id.get(it["old"].transfer_pair_id)  # written by hand as a transfer: the other side is there
                    if cand is not None and cand.id not in claimed and cand.account_id == other.id:
                        old, claimed = cand, claimed | {cand.id}
                side = {**it, "loose": it["loose"] and old is not None}
                want = self._write_tx(side, other, -r["amount"], book._transfer_payee(-r["amount"], it["a"]), ident, old, tag_of, None)
                seen.add(ident)
                if want.transfer_pair_id != it["tx"].id:
                    want.transfer_pair_id = it["tx"].id
                    s.add(want)
            tx = it["tx"]
            if it["loose"] and (tx.transfer_pair_id is not None or want is None):
                continue  # found by what it says: yours, and left as it is
            if tx.transfer_pair_id != (want.id if want is not None else None):
                tx.transfer_pair_id = want.id if want is not None else None
                if want is not None:
                    tx.type = "transfer"
                if not it.get("counted_change") and not it.get("is_new"):
                    self.counts["transactions"]["unchanged"] -= 1
                    self.counts["transactions"]["changed"] += 1
                    tx.updated_at = utcnow()
                s.add(tx)
        s.flush()
        if self.linked and self.p.tables["transactions"].readable:
            gone = [t for t in pool if t.source_ref not in seen]
            if gone:
                ids = [t.id for t in gone]
                for link in s.exec(select(LedgerTxTag).where(LedgerTxTag.tx_id.in_(ids))).all():
                    s.delete(link)
                book.drop_splits(s, ids)
                s.flush()
                for t in gone:
                    s.delete(t)
                    self.count("transactions", "removed")
                s.flush()

    def _write_tx(self, it: dict, a: LedgerAccount, amount: float, payee: str, ident: str, old: LedgerTx | None,
                  tag_of: dict[int, set[str]], sheet: str | None) -> LedgerTx:
        """Add the row or bring the one already there up to date. `sheet` None: the written other side of a
        transfer, which isn't a row of the file and isn't counted."""
        s, r = self.s, it["r"]
        cat = next((c for c in self.cat_rows if c.id == it["cat"]), None)
        kind = "transfer" if it["transfer"] else book.default_type(amount, cat)
        if old is not None and not it["transfer"] and old.type in ("trade", "transfer") and old.transfer_pair_id is None:
            kind = old.type  # the file has no column for these: kept as they are
        want = {"account_id": a.id, "date": r["date"], "amount": amount, "payee": payee, "memo": r["memo"],
                "category_id": it["cat"], "type": kind}
        tags = book._tag_names(it["tags"])
        if old is None:
            tx = LedgerTx(**want, source=self.source, source_ref=ident, import_batch_id=self.batch_id,
                          created_at=self.stamp, updated_at=self.stamp)
            s.add(tx)
            s.flush()
            tx.dedupe_hash = book._next_hash(s, tx)
            if tags:
                book._set_tags(s, tx, tags)
            s.add(tx)
            if sheet:
                it["is_new"] = True
                self.count(sheet, "new")
            return tx
        same = all(getattr(old, k) == v for k, v in want.items()) and tag_of.get(old.id, set()) == {t.casefold() for t in tags}
        if same or it["loose"]:
            if sheet:
                self.count(sheet, "unchanged")
            return old
        rehash = (old.account_id, old.date, old.amount, book.normalize_payee(old.payee)) != (a.id, r["date"], amount, book.normalize_payee(payee))
        for k, v in want.items():
            setattr(old, k, v)
        old.updated_at = utcnow()
        s.add(old)
        s.flush()
        if rehash:
            old.dedupe_hash = book._next_hash(s, old)
            s.add(old)
        book._set_tags(s, old, tags)
        if sheet:
            it["counted_change"] = True
            self.count(sheet, "changed")
        return old

    # ---- balances and holdings ----------------------------------------------------

    def balance_rows(self) -> None:
        s = self.s
        seen: set[int] = set()
        for r in self.rows("balances"):
            if r["date"] > self.today:
                self.problem("balances", r["_row"], "Date", "A balance can't be dated in the future.")
                self.skip("balances")
                continue
            a = self.account(r["account"], "balances", r["_row"])
            if a is None:
                self.skip("balances")
                continue
            p = s.exec(select(BalancePoint).where(BalancePoint.account_id == a.id, BalancePoint.date == r["date"])).first()
            if p is None:
                p = BalancePoint(account_id=a.id, date=r["date"], balance=r["balance"], source=self.source,
                                 import_batch_id=self.batch_id)
                s.add(p)
                s.flush()
                if self.batch_id:
                    self.undo["balances"][str(p.id)] = p.balance
                self.count("balances", "new")
            elif abs(p.balance - r["balance"]) < 0.005:
                self.count("balances", "unchanged")
            else:
                p.balance = r["balance"]
                s.add(p)
                self.count("balances", "changed")
            seen.add(p.id)
        if self.linked and self.p.tables["balances"].readable:
            for p in self._under_workbook(BalancePoint):
                if p.id not in seen:
                    s.delete(p)
                    self.count("balances", "removed")
        s.flush()

    def _under_workbook(self, model) -> list:
        ids = [a.id for a in self.all_accounts if a.source == "workbook"]
        return list(self.s.exec(select(model).where(model.account_id.in_(ids)).order_by(model.id)).all()) if ids else []

    def holding_rows(self) -> None:
        s = self.s
        seen: set[int] = set()
        have: dict[tuple, list[Holding]] = {}
        nth: dict[tuple, int] = {}
        for r in self.rows("holdings"):
            a = self.account(r["account"], "holdings", r["_row"], "investment")
            if a is None:
                self.skip("holdings")
                continue
            if a.category not in book.HOLDING_CATEGORIES:
                self.problem("holdings", r["_row"], "Account", f"{a.name} is {'an' if a.category == 'other' else 'a'} "
                             f"{ACCOUNT_TYPES.get(a.category, a.category)} account. Holdings belong in an Investment or "
                             "Retirement account.")
                self.skip("holdings")
                continue
            if a.id not in {k[0] for k in have}:
                for h in s.exec(select(Holding).where(Holding.account_id == a.id).order_by(Holding.id)).all():
                    have.setdefault((a.id, h.symbol.upper()), []).append(h)
                have.setdefault((a.id, ""), [])
            k = (a.id, r["symbol"])
            i = nth.get(k, 0)
            nth[k] = i + 1
            olds = have.get(k, [])
            h = olds[i] if i < len(olds) else None
            want = {"symbol": r["symbol"], "name": (r["name"] or "")[:80] or None, "quantity": round(r["quantity"], 8),
                    "cost_basis": round(r["cost_basis"], 2) if r["cost_basis"] is not None else None,
                    "price": round(r["price"], 2) if r["price"] is not None else None}
            if want["price"] is None:
                want["price_as_of"] = None
            elif r["price_date"]:
                want["price_as_of"] = r["price_date"]
            else:
                want["price_as_of"] = h.price_as_of if h is not None and h.price == want["price"] and h.price_as_of else self.today
            if h is None:
                h = Holding(account_id=a.id, source=self.source, source_ref=f'{r["symbol"]}#{i}' if self.linked else None,
                            import_batch_id=self.batch_id, updated_at=self.stamp, **want)
                s.add(h)
                s.flush()
                self.count("holdings", "new")
            elif all(getattr(h, k2) == v for k2, v in want.items()):
                self.count("holdings", "unchanged")
            else:
                for k2, v in want.items():
                    setattr(h, k2, v)
                h.updated_at = utcnow()
                s.add(h)
                self.count("holdings", "changed")
            seen.add(h.id)
        if self.linked and self.p.tables["holdings"].readable:
            for h in self._under_workbook(Holding):
                if h.id not in seen:
                    s.delete(h)
                    self.count("holdings", "removed")
        s.flush()

    # ---- what left the linked file ------------------------------------------------

    def remove_gone(self) -> None:
        s = self.s
        for a in self.all_accounts:
            if a.source == "workbook" and a.id not in self.seen_accounts:
                drop_account(s, a)
                self.count("accounts", "removed")
        s.flush()
        used = set(s.exec(select(LedgerTx.category_id).where(LedgerTx.category_id.is_not(None)).distinct()).all()) | book.budgeted_category_ids(s)
        gone = [c for c in self.cat_rows if c.source == "workbook" and c.id not in self.seen_cats]
        parents = {c.parent_id for c in self.cat_rows if c not in gone and c.parent_id}
        for c in sorted(gone, key=lambda c: c.parent_id is None):  # subcategories first
            if c.id in used or c.id in parents:
                c.source = "manual"  # still in use: kept, and yours from now on
                s.add(c)
                parents.add(c.parent_id)
            else:
                for m in s.exec(select(PayeeMemory).where(PayeeMemory.category_id == c.id)).all():
                    s.delete(m)
                s.delete(c)
                self.count("categories", "removed")
        s.flush()

    # ---- the whole thing ------------------------------------------------------------

    def run(self) -> dict:
        self.account_rows()
        self.category_rows()
        self.transaction_rows()
        self.balance_rows()
        self.holding_rows()
        if self.linked:
            self.remove_gone()
        return self.report()

    def report(self) -> dict:
        sheets = [{"key": sh.key, "sheet": sh.title, "present": self.p.tables[sh.key].present, **self.counts[sh.key]}
                  for sh in SHEETS]
        totals = {k: sum(c[k] for c in self.counts.values()) for k in COUNT_KEYS}
        errors = sum(1 for p in self.problems if p.level == "error")
        order = {sh.title: i for i, sh in enumerate(SHEETS)}
        probs = sorted(self.problems, key=lambda p: (order.get(p.sheet, 9), p.row or 0))
        return {"ok": True, "kind": self.p.kind, "file_name": self.p.file_name, "sheets": sheets, "totals": totals,
                "problems": [p.view() for p in probs[:MAX_PROBLEMS]], "problem_count": len(probs), "errors": errors,
                "warnings": len(probs) - errors, "conflicts": self.conflicts,
                "nothing_to_do": not (totals["new"] or totals["changed"] or totals["removed"])}


def drop_account(s: Session, a: LedgerAccount) -> None:
    """Remove an account with everything under it, whatever its source (no commit). The other side of a transfer
    in another account stays, as a plain transfer."""
    ids = list(s.exec(select(LedgerTx.id).where(LedgerTx.account_id == a.id)).all())
    if ids:
        for other in s.exec(select(LedgerTx).where(LedgerTx.transfer_pair_id.in_(ids), LedgerTx.account_id != a.id)).all():
            other.transfer_pair_id = None
            s.add(other)
        for link in s.exec(select(LedgerTxTag).where(LedgerTxTag.tx_id.in_(ids))).all():
            s.delete(link)
        book.drop_splits(s, ids)
        s.flush()
        for t in s.exec(select(LedgerTx).where(LedgerTx.account_id == a.id)).all():
            s.delete(t)
    for model in (Holding, HoldingDay, BalancePoint):
        for r in s.exec(select(model).where(model.account_id == a.id)).all():
            s.delete(r)
    own = s.get(Setting, f"own:acct:{book.REF}{a.id}")
    if own:
        s.delete(own)
    if not book.mirrored(a):  # a Copilot mirror comes back when its transactions are switched on again
        from app.services import loans

        loans.forget(s, book.own_key(a))
    s.flush()
    s.delete(a)
    s.flush()


# ---------------------------------------------------------------------------
# One-time import
# ---------------------------------------------------------------------------


def preview(s: Session, data: bytes, file_name: str) -> dict:
    """What importing this file would do. Nothing is written: the work is done and rolled back."""
    return preview_parsed(s, parse(data, file_name))


def preview_parsed(s: Session, parsed: Parsed) -> dict:
    """The preview of rows already read (from the Coldbook workbook, or by the import wizard). Writes nothing."""
    try:
        book.seed(s)  # the starter categories count as there, as they will be when the import runs
        return _Apply(s, parsed, "import").run()
    finally:
        s.rollback()


def import_file(s: Session, data: bytes, file_name: str) -> dict:
    """Write the file's rows as `import` rows (yours to change afterwards) under a new ImportBatch."""
    return import_parsed(s, parse(data, file_name))


def import_parsed(s: Session, parsed: Parsed) -> dict:
    """Write rows already read as `import` rows under a new ImportBatch (its kind is the Parsed's kind)."""
    book.ensure_seeded(s)
    try:
        batch = ImportBatch(kind=parsed.kind, file_name=parsed.file_name[:200], file_hash=parsed.file_hash)
        s.add(batch)
        s.flush()
        run = _Apply(s, parsed, "import", batch)
        report = run.run()
        if report["nothing_to_do"]:
            s.rollback()  # nothing came of it: no entry in the list of imports
            return {**report, "batch_id": None}
        batch.counts = json.dumps({sh["key"]: {k: sh[k] for k in COUNT_KEYS} for sh in report["sheets"]})
        batch.undo = json.dumps(run.undo)
        s.add(batch)
        s.commit()
        return {**report, "batch_id": batch.id}
    except Exception:
        s.rollback()
        raise


def batch_view(b: ImportBatch) -> dict:
    try:
        counts = json.loads(b.counts or "{}")
    except ValueError:
        counts = {}
    return {"id": b.id, "kind": b.kind, "file_name": b.file_name, "counts": counts,
            "new": sum(c.get("new", 0) for c in counts.values()), "changed": sum(c.get("changed", 0) for c in counts.values()),
            "created_at": _naive(b.created_at).isoformat() + "Z", "undone": b.undone_at is not None,
            "undone_at": _naive(b.undone_at).isoformat() + "Z" if b.undone_at else None}


def batches(s: Session, limit: int = 20) -> list[dict]:
    return [batch_view(b) for b in s.exec(select(ImportBatch).order_by(ImportBatch.id.desc()).limit(limit)).all()]


def undo(s: Session, b: ImportBatch) -> dict:
    """Remove what this import added, where it hasn't been changed since. A changed row is kept and counted.
    Rows the import only updated (they were there before) are not put back."""
    if b.undone_at is not None:
        raise WorkbookError("This import was already undone.")
    stamp = _naive(b.created_at)
    try:
        snap = json.loads(b.undo or "{}")
    except ValueError:
        snap = {}
    removed = dict.fromkeys(SHEET, 0)
    kept = dict.fromkeys(SHEET, 0)

    def mine(model):
        return list(s.exec(select(model).where(model.import_batch_id == b.id)).all())

    txs = mine(LedgerTx)
    # A Copilot export's rows in a mirrored account are Copilot rows (locked) but this import's own: they can go.
    doomed = [t for t in txs if (t.source not in LOCKED_SOURCES or (t.source_ref or "").startswith("csv:"))
              and _naive(t.updated_at) == stamp]
    kept["transactions"] = len(txs) - len(doomed)
    if doomed:
        ids = [t.id for t in doomed]
        for other in s.exec(select(LedgerTx).where(LedgerTx.transfer_pair_id.in_(ids), LedgerTx.id.not_in(ids))).all():
            other.transfer_pair_id = None
            s.add(other)
        for link in s.exec(select(LedgerTxTag).where(LedgerTxTag.tx_id.in_(ids))).all():
            s.delete(link)
        book.drop_splits(s, ids)
        s.flush()
        for t in doomed:
            s.delete(t)
        removed["transactions"] = len(doomed)
    for h in mine(Holding):
        if _naive(h.updated_at) == stamp:
            s.delete(h)
            removed["holdings"] += 1
        else:
            kept["holdings"] += 1
    was = snap.get("balances", {})
    for p in mine(BalancePoint):
        if str(p.id) in was and abs(was[str(p.id)] - p.balance) < 0.005:
            s.delete(p)
            removed["balances"] += 1
        else:
            kept["balances"] += 1
    s.flush()
    for a in mine(LedgerAccount):
        has_rows = any(s.exec(select(m.id).where(m.account_id == a.id).limit(1)).first() is not None
                       for m in (LedgerTx, Holding, BalancePoint))
        if a.source in LOCKED_SOURCES or _naive(a.updated_at) != stamp or has_rows:
            kept["accounts"] += 1
        else:
            drop_account(s, a)
            removed["accounts"] += 1
    was = snap.get("categories", {})
    used = set(s.exec(select(LedgerTx.category_id).where(LedgerTx.category_id.is_not(None)).distinct()).all()) | book.budgeted_category_ids(s)
    used |= set(s.exec(select(PayeeMemory.category_id).where(PayeeMemory.category_id.is_not(None))).all())
    for c in sorted(mine(Category), key=lambda c: c.parent_id is None):  # subcategories first
        s.flush()
        children = s.exec(select(Category.id).where(Category.parent_id == c.id).limit(1)).first()
        if was.get(str(c.id)) == [c.name, c.kind, c.parent_id] and c.id not in used and children is None and not c.archived:
            s.delete(c)
            removed["categories"] += 1
        else:
            kept["categories"] += 1
    b.undone_at = utcnow()
    s.add(b)
    s.commit()
    n_removed, n_kept = sum(removed.values()), sum(kept.values())
    msg = f"Removed {n_removed} row{'' if n_removed == 1 else 's'} this import added."
    if n_kept:
        msg += f" {n_kept} {'was' if n_kept == 1 else 'were'} kept because you changed {'it' if n_kept == 1 else 'them'} since, or something else still uses {'it' if n_kept == 1 else 'them'}."
    return {"ok": True, "removed": removed, "kept": kept, "removed_total": n_removed, "kept_total": n_kept,
            "message": msg, "batch": batch_view(b)}


# ---------------------------------------------------------------------------
# The linked workbook: a file on this computer that stays the source of truth
# ---------------------------------------------------------------------------


def clean_path(raw: str) -> str:
    """A pasted path made usable: no surrounding quotes (Windows "Copy as path" adds them), `~` and %VARS%
    filled in, a file:// address turned into a path. Drive letters, \\\\server\\share and spaces are kept."""
    p = str(raw or "").strip().strip('"').strip("'").strip()
    if p.lower().startswith("file://"):
        from urllib.parse import unquote, urlparse
        from urllib.request import url2pathname

        u = urlparse(p)
        p = url2pathname(unquote(u.path))
        if u.netloc and u.netloc != "localhost":
            p = f"\\\\{u.netloc}{p}"
    return os.path.expandvars(os.path.expanduser(p)) if p else ""


def is_absolute(p: str, flavour=os.path) -> bool:
    """A full path on this system: /home/..., C:\\..., \\\\server\\share\\... (a drive letter alone, C:file, isn't)."""
    return bool(flavour.isabs(p))


def check_path(raw: str) -> Path:
    """The file a pasted path points to, or a WorkbookError that says what is wrong with it."""
    text = clean_path(raw)
    if not text:
        raise WorkbookError("Paste the full path of the workbook, like C:\\Users\\you\\Documents\\Money.xlsx.")
    p = Path(text)
    if p.name.startswith("~$"):
        raise WorkbookError("That is the temporary file Excel makes while a workbook is open. Use the workbook itself: "
                            f"{p.name[2:]}.")
    if p.suffix.lower() not in EXTENSIONS:
        raise WorkbookError("Coldbook reads Excel workbooks (.xlsx) and CSV files (.csv). "
                            + ("Save it as .xlsx in Excel first." if p.suffix.lower() == ".xls" else "Check the end of the path."))
    if not is_absolute(text):
        raise WorkbookError("Paste the full path, starting from the drive or your home folder. On Windows: hold Shift, "
                            "right-click the file and choose Copy as path.")
    try:
        if p.is_dir():
            raise WorkbookError("That is a folder. Add the file's name to the end of the path.")
        if not p.is_file():
            raise WorkbookError(f"Coldbook can't find a file at {p}. Check the path. On Windows: hold Shift, right-click "
                                "the file and choose Copy as path.")
    except OSError:
        raise WorkbookError(f"Coldbook can't reach {p}. Check the path, and that the drive or network folder is connected.") from None
    return p


def read_file(p: Path) -> bytes:
    """The file's bytes. Opened for reading only, and closed again before anything else happens."""
    try:
        with _open(p, "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except FileNotFoundError:
        raise WorkbookError(f"Coldbook can't find a file at {p}. Was it moved or renamed?") from None
    except OSError:  # PermissionError on Windows while Excel holds the file or is saving it
        raise WorkbookError(LOCKED_FILE) from None
    if len(data) > MAX_BYTES:
        raise WorkbookError("This file is too big to read (over 30 MB).")
    return data


def _open_in_excel(p: Path) -> bool:
    try:
        return (p.parent / f"~${p.name}").exists()
    except OSError:
        return False


def _links(s: Session) -> list[dict]:
    row = s.get(Setting, LINKS_KEY)
    try:
        links = json.loads(row.value) if row else []
    except ValueError:
        links = []
    return [x for x in links if isinstance(x, dict) and x.get("path")] if isinstance(links, list) else []


def _save_links(s: Session, links: list[dict]) -> None:
    row = s.get(Setting, LINKS_KEY)
    if not links:
        if row is not None:
            s.delete(row)
        return
    row = row or Setting(key=LINKS_KEY, value="[]")
    row.value = json.dumps(links)
    s.add(row)


def get_link(s: Session) -> dict | None:
    links = _links(s)
    return links[0] if links else None


def _now() -> str:
    return _naive(utcnow()).isoformat(timespec="seconds") + "Z"


def link_status(s: Session) -> dict:
    """What the page shows about the linked workbook: where it is, whether it is there, when it was last read."""
    link = get_link(s)
    if link is None:
        return {"linked": False}
    p = Path(link["path"])
    found, modified, size, open_now = False, None, None, False
    try:
        st = p.stat()
        found = p.is_file()
        modified = _naive(datetime.fromtimestamp(st.st_mtime, tz=utcnow().tzinfo)).isoformat(timespec="seconds") + "Z"
        size = st.st_size
        open_now = _open_in_excel(p)
    except OSError:
        pass
    rows = {
        "accounts": s.exec(select(func.count(LedgerAccount.id)).where(LedgerAccount.source == "workbook")).one(),
        "transactions": s.exec(select(func.count(LedgerTx.id)).where(LedgerTx.source == "workbook")).one(),
    }
    return {"linked": True, "path": link["path"], "file_name": p.name, "found": found, "modified": modified,
            "size": size, "open_in_excel": open_now, "linked_at": link.get("linked_at"),
            "last_read": link.get("last_read"), "last_checked": link.get("last_checked"),
            "last_status": link.get("last_status"), "last_error": link.get("last_error"), "rows": rows,
            "sheets": link.get("sheets") or [], "problems": link.get("problems") or [],
            "problem_count": link.get("problem_count", 0), "conflicts": link.get("conflicts", 0)}


def test_path(s: Session, raw: str) -> dict:
    """Check a path and say what linking it would do. Nothing is written or remembered."""
    current = get_link(s)
    p = check_path(raw)
    if current is not None and Path(current["path"]) != p:
        raise WorkbookError("Another workbook is linked already. Unlink it first.")
    parsed = parse(read_file(p), p.name)
    try:
        book.seed(s)
        report = _Apply(s, parsed, "workbook").run()
    finally:
        s.rollback()
    return {"ok": True, "path": str(p), "file_name": p.name, "open_in_excel": _open_in_excel(p), "report": report}


test_path.__test__ = False  # not a test, whatever pytest makes of the name


def _read_linked(s: Session, link: dict, p: Path, force: bool) -> dict:
    """Read the linked file and bring the workbook rows in step with it. Commits. Raises WorkbookError (after
    rolling back) when the file can't be used; what was read before is then left as it is."""
    try:
        st = p.stat()
    except OSError:
        raise WorkbookError(f"Coldbook can't find the linked workbook at {p}. Was it moved or renamed? What was read "
                            "before is still here.") from None
    settled = link.get("last_status") == "ok" and not link.get("conflicts")
    if not force and settled and (link.get("mtime"), link.get("size")) == (st.st_mtime_ns, st.st_size):
        return {"ok": True, "unchanged": True}
    data = read_file(p)
    digest = hashlib.sha256(data).hexdigest()
    if not force and settled and link.get("hash") == digest:
        link.update(mtime=st.st_mtime_ns, size=st.st_size, last_checked=_now())
        _save_links(s, [link])
        s.commit()
        return {"ok": True, "unchanged": True}
    parsed = parse(data, p.name)
    book.ensure_seeded(s)
    try:
        report = _Apply(s, parsed, "workbook").run()
        link.update(mtime=st.st_mtime_ns, size=st.st_size, hash=digest, last_read=_now(), last_checked=_now(),
                    last_status="ok", last_error=None, sheets=report["sheets"], problems=report["problems"][:100],
                    problem_count=report["problem_count"], conflicts=report["conflicts"])
        _save_links(s, [link])
        s.commit()
    except Exception:
        s.rollback()
        raise
    return {**report, "unchanged": False}


def _failed(s: Session, message: str) -> None:
    s.rollback()
    link = get_link(s)
    if link is not None:
        link.update(last_status="error", last_error=message, last_checked=_now())
        _save_links(s, [link])
        s.commit()


def sync_linked(s: Session, force: bool = False) -> dict | None:
    """Read the linked workbook again, if there is one. Skipped when the file hasn't changed since the last
    good read (unless `force`). Never raises for a file problem: {"ok": False, "error": ...} and the rows already
    here stay. None when no workbook is linked."""
    link = get_link(s)
    if link is None:
        return None
    try:
        return _read_linked(s, link, Path(link["path"]), force)
    except WorkbookError as e:
        _failed(s, str(e))
        return {"ok": False, "error": str(e)}


def set_link(s: Session, raw: str) -> dict:
    """Link the workbook at this path and read it. Raises WorkbookError when the path or the file is no good
    (nothing is linked then)."""
    p = check_path(raw)
    current = get_link(s)
    if current is not None and Path(current["path"]) != p:
        raise WorkbookError("Another workbook is linked already. Unlink it first.")
    link = current or {"path": str(p), "linked_at": _now()}
    report = _read_linked(s, link, p, True)
    return {"report": report, "status": link_status(s)}


def unlink(s: Session, rows: str = "keep") -> dict:
    """Stop reading the workbook. rows="keep": what came from it stays and becomes yours to change (your notes on
    those rows move into their memo, your tags become their tags). rows="remove": it is all taken out."""
    if rows not in ("keep", "remove"):
        raise WorkbookError('Say what to do with the rows: "keep" or "remove".')
    if get_link(s) is None:
        raise WorkbookError("No workbook is linked.")
    n = {"accounts": 0, "transactions": 0}
    accounts = list(s.exec(select(LedgerAccount).where(LedgerAccount.source == "workbook")).all())
    overlays = list(s.exec(select(TxOverlay).where(TxOverlay.source == "workbook")).all())
    if rows == "remove":
        n["transactions"] = s.exec(select(func.count(LedgerTx.id)).where(LedgerTx.source == "workbook")).one()
        for a in accounts:
            drop_account(s, a)
        used = set(s.exec(select(LedgerTx.category_id).where(LedgerTx.category_id.is_not(None)).distinct()).all()) | book.budgeted_category_ids(s)
        cats = list(s.exec(select(Category).where(Category.source == "workbook")).all())
        parents = {c.parent_id for c in s.exec(select(Category).where(Category.source != "workbook")).all() if c.parent_id}
        for c in sorted(cats, key=lambda c: c.parent_id is None):
            if c.id in used or c.id in parents:
                c.source = "manual"
                s.add(c)
                parents.add(c.parent_id)
            else:
                s.delete(c)
    else:
        notes = {o.source_ref: o for o in overlays}
        for t in s.exec(select(LedgerTx).where(LedgerTx.source == "workbook")).all():
            o = notes.get(t.source_ref)
            if o is not None:
                if o.note:
                    t.memo = " · ".join(x for x in (t.memo, o.note) if x)[:300]
                try:
                    mine = [str(x) for x in json.loads(o.tags or "[]")]
                except ValueError:
                    mine = []
                if mine:
                    have = list(s.exec(select(Tag.name).join(LedgerTxTag, LedgerTxTag.tag_id == Tag.id)
                                       .where(LedgerTxTag.tx_id == t.id)).all())
                    book._set_tags(s, t, have + mine)
            t.source, t.source_ref, t.updated_at = "manual", None, utcnow()
            s.add(t)
            n["transactions"] += 1
        for a in accounts:
            a.source, a.source_ref, a.updated_at = "manual", None, utcnow()
            s.add(a)
        for model in (Holding, BalancePoint, Category):
            for r in s.exec(select(model).where(model.source == "workbook")).all():
                r.source = "manual"
                s.add(r)
    n["accounts"] = len(accounts)
    for o in overlays:
        s.delete(o)
    _save_links(s, [])
    s.commit()
    return {"ok": True, "rows": rows, **n}


# ---------------------------------------------------------------------------
# Writing a workbook: the template and the export
# ---------------------------------------------------------------------------

_DATE_FMT = "yyyy-mm-dd"
_MONEY_FMT = "#,##0.00;[Red]-#,##0.00"
_QTY_FMT = "#,##0.########"
_LAST_ROW = 5000  # how far down the drop-down lists reach


def _examples() -> dict[str, list]:
    cur = region.currency()
    return {
        "accounts": [
            ["Example: Everyday checking", "Cash", "First Example Bank", cur, 2500, date(2026, 1, 1), "Jane Doe", "Delete these grey rows or leave them: rows that start with Example: are never read"],
            ["Example: Rewards card", "Credit card", "First Example Bank", cur, 430.25, date(2026, 1, 1), "Jane Doe", "For a card or loan, the balance is what you owe"],
            ["Example: Brokerage", "Investment", "Example Invest", cur, 0, date(2026, 1, 1), "Acme LLC", None],
        ],
        "transactions": [
            [date(2026, 1, 5), "Example: Everyday checking", -82.4, "Example: Corner Grocery", "Food > Groceries", "household", None, None, None],
            [date(2026, 1, 15), "Example: Everyday checking", 3200, "Example: Acme LLC payroll", "Salary", None, "January pay", None, None],
            [date(2026, 1, 20), "Example: Everyday checking", -430.25, "Example: Card payment", None, None, None, "Example: Rewards card", None],
        ],
        "balances": [
            [date(2026, 1, 31), "Example: Everyday checking", 5187.35],
            [date(2026, 1, 31), "Example: Rewards card", 0],
        ],
        "holdings": [
            ["Example: Brokerage", "VTI", 12.5, "Example: Total market fund", 2900, 251.3, date(2026, 1, 31)],
            ["Example: Brokerage", "BND", 40, "Example: Bond fund", 2950, 73.1, date(2026, 1, 31)],
        ],
        "categories": [
            ["Example: Food", "Expense", None],
            ["Example: Groceries", "Expense", "Example: Food"],
            ["Example: Salary", "Income", None],
        ],
    }


_README = [
    ("h", "Coldbook workbook"),
    ("p", "Keep your accounts, transactions, balances, holdings and categories in this file, then bring them into "
          "Coldbook on the Accounts page (the Excel button)."),
    ("h", "Two ways to use it"),
    ("p", "Import once. Coldbook copies the rows in. After that they are yours to change in Coldbook, and this file "
          "is no longer needed. Importing the same file again adds nothing twice."),
    ("p", "Link it. This file stays the source of truth: Coldbook reads it again on every sync, shows its rows as "
          "read-only, and follows what you add, change or remove here. Coldbook never writes to this file."),
    ("h", "Rules"),
    ("p", "Only the Accounts sheet is required. Leave out or delete the sheets you don't use."),
    ("p", "Keep the column headings. Their order doesn't matter, and extra columns and sheets are ignored."),
    ("p", f"The grey rows are examples. Any row with a cell that starts with {EXAMPLE} is never read. Delete them or "
          "type over them."),
    ("p", "Amounts: negative is money out (a purchase), positive is money in (a deposit). For a credit card or loan, "
          "a balance is what you owe, as a positive number."),
    ("p", "A transfer between two of your accounts: fill in Transfer to account with the other account's name. Coldbook "
          "writes the other side. If you list the other side as its own row too, it is recognized and not doubled."),
    ("p", "Formulas are fine: Coldbook reads the value Excel last calculated, so save the file in Excel after changing it."),
    ("p", "On Windows, a linked workbook that is open in Excel can sometimes not be read. Save and close it, then "
          "press Sync now in Coldbook."),
    ("p", "The ID column is optional. Give a transaction your own unique ID if you want Coldbook to follow the row when "
          "you later change its date, amount or payee. Without it, a row is recognized by account, date, amount and payee."),
    ("h", "The sheets and their columns"),
]


def _build(rows: dict[str, list[list]] | None) -> bytes:
    """The workbook as bytes. `rows` None: the template, with example rows; otherwise those rows per sheet."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="1F2937")
    need_fill = PatternFill("solid", fgColor="B45309")
    ex_font = Font(italic=True, color="8A8F98")
    ex_fill = PatternFill("solid", fgColor="F3F4F6")
    wb = Workbook()
    info = wb.active
    info.title = "Read me"
    info.sheet_properties.tabColor = "F59E0B"
    info.column_dimensions["A"].width = 22
    info.column_dimensions["B"].width = 24
    info.column_dimensions["C"].width = 12
    info.column_dimensions["D"].width = 96
    n = 1
    for kind, text in _README:
        if kind == "h" and n > 1:
            n += 1  # an empty line above a heading
        c = info.cell(row=n, column=1, value=text)
        if kind == "h":
            c.font = Font(bold=True, size=16 if n == 1 else 12)
        else:
            info.merge_cells(start_row=n, start_column=1, end_row=n, end_column=4)
            c.alignment = Alignment(wrap_text=True, vertical="top")
            info.row_dimensions[n].height = 15 * (1 + len(text) // 150)
        n += 1
    for j, title in enumerate(("Sheet", "Column", "Required", "What goes in it"), 1):
        c = info.cell(row=n, column=j, value=title)
        c.font, c.fill = head_font, head_fill
    n += 1
    for sh in SHEETS:
        for i, col in enumerate(sh.cols):
            info.cell(row=n, column=1, value=f"{sh.title} (a row is {sh.row})" if i == 0 else None).font = Font(bold=True)
            info.cell(row=n, column=2, value=col.title)
            info.cell(row=n, column=3, value="Yes" if col.required else "Optional")
            c = info.cell(row=n, column=4, value=col.help or None)
            c.alignment = Alignment(wrap_text=True, vertical="top")
            n += 1

    formats = {"date": _DATE_FMT, "money": _MONEY_FMT, "number": _QTY_FMT}
    for sh in SHEETS:
        ws = wb.create_sheet(sh.title)
        ws.freeze_panes = "A2"
        ws.row_dimensions[1].height = 20
        for j, col in enumerate(sh.cols, 1):
            letter = get_column_letter(j)
            c = ws.cell(row=1, column=j, value=col.title)
            c.font, c.fill = head_font, need_fill if col.required else head_fill
            c.alignment = Alignment(vertical="center")
            ws.column_dimensions[letter].width = col.width
            if col.kind in formats:
                ws.column_dimensions[letter].number_format = formats[col.kind]
        body = _examples()[sh.key] if rows is None else rows.get(sh.key, [])
        for i, values in enumerate(body, 2):
            for j, (col, v) in enumerate(zip(sh.cols, values), 1):
                c = ws.cell(row=i, column=j, value=v)
                if col.kind in formats:
                    c.number_format = formats[col.kind]
                if rows is None:
                    c.font, c.fill = ex_font, ex_fill
        ws.auto_filter.ref = f"A1:{get_column_letter(len(sh.cols))}{max(len(body) + 1, 2)}"

        def choose(col_key: str, formula: str, strict: bool, title: str, text: str, _ws=ws, _sh=sh):
            j = next(i for i, c in enumerate(_sh.cols, 1) if c.key == col_key)
            dv = DataValidation(type="list", formula1=formula, allow_blank=True, showErrorMessage=strict)
            dv.errorStyle = "stop" if strict else "warning"
            dv.errorTitle, dv.error = title, text
            _ws.add_data_validation(dv)
            dv.add(f"{get_column_letter(j)}2:{get_column_letter(j)}{_LAST_ROW}")

        accounts = f"=Accounts!$A$2:$A${_LAST_ROW}"
        categories = f"=Categories!$A$2:$A${_LAST_ROW}"
        if sh.key == "accounts":
            choose("type", '"' + ",".join(ACCOUNT_TYPES.values()) + '"', True, "Type of account", "Pick one from the list.")
        elif sh.key == "categories":
            choose("kind", '"' + ",".join(KINDS.values()) + '"', True, "Kind of category", "Pick Income, Expense or Transfer.")
            choose("parent", categories, False, "Parent", "")
        elif sh.key == "transactions":
            choose("account", accounts, False, "Account", "")
            choose("transfer_to", accounts, False, "Account", "")
            choose("category", categories, False, "Category", "")
        else:
            choose("account", accounts, False, "Account", "")
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def template_bytes() -> bytes:
    return _build(None)


def export_bytes(s: Session) -> bytes:
    """Everything on the Accounts page in the workbook format, every transaction with its ID, so that importing
    the file back changes nothing."""
    accounts = {a.id: a for a in s.exec(select(LedgerAccount).order_by(LedgerAccount.id)).all()}
    cats = {c.id: c for c in s.exec(select(Category).order_by(Category.id)).all()}

    def cat_name(cid):
        c = cats.get(cid)
        if c is None:
            return None
        return f"{cats[c.parent_id].name} > {c.name}" if c.parent_id in cats else c.name

    tag_of: dict[int, list[str]] = {}
    for tid, name in s.exec(select(LedgerTxTag.tx_id, Tag.name).join(Tag, Tag.id == LedgerTxTag.tag_id)
                            .order_by(func.lower(Tag.name))).all():
        tag_of.setdefault(tid, []).append(name)
    txs = list(s.exec(select(LedgerTx).order_by(LedgerTx.date, LedgerTx.id)).all())
    by_id = {t.id: t for t in txs}
    rows: dict[str, list[list]] = {k: [] for k in SHEET}
    for a in accounts.values():
        rows["accounts"].append([a.name, ACCOUNT_TYPES.get(a.category, "Other"), a.institution, a.currency,
                                 a.opening_balance, a.opening_date, None, a.notes])
    for t in txs:
        a = accounts.get(t.account_id)
        if a is None:
            continue
        other = by_id.get(t.transfer_pair_id) if t.transfer_pair_id else None
        to = accounts.get(other.account_id) if other is not None else None
        rows["transactions"].append([t.date, a.name, t.amount, t.payee or None, cat_name(t.category_id),
                                     ", ".join(tag_of.get(t.id, [])) or None, t.memo, to.name if to else None, export_id(t)])
    for p in s.exec(select(BalancePoint).order_by(BalancePoint.date, BalancePoint.id)).all():
        if p.account_id in accounts:
            rows["balances"].append([p.date, accounts[p.account_id].name, p.balance])
    for h in s.exec(select(Holding).order_by(Holding.account_id, Holding.id)).all():
        if h.account_id in accounts:
            rows["holdings"].append([accounts[h.account_id].name, h.symbol, h.quantity, h.name, h.cost_basis, h.price, h.price_as_of])
    for c in sorted(cats.values(), key=lambda c: (c.parent_id is not None, c.id)):
        rows["categories"].append([c.name, KINDS.get(c.kind, "Expense"), cats[c.parent_id].name if c.parent_id in cats else None])
    return _build(rows)

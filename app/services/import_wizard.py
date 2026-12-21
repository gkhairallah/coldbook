"""The import wizard: any spreadsheet, read through a mapping (/api/book/import/..., app/api/import_wizard.py).

A file that isn't in the Coldbook workbook layout is described by a *mapping* (called a recipe in the code): for
each sheet, what it holds, where its heading row and rows are, and which column is which field. However a mapping
was made (guessed by app/services/import_guess.py, changed by hand on the mapping screen, loaded from a saved
one, or proposed by the optional AI helper), the same three steps follow:

  validate   the mapping is checked against the file on the server: known kinds and fields, rows and columns
             that exist, required fields present. Nothing from the page or from the AI is trusted.
  execute    file + mapping -> the typed rows of app/services/workbook.py (`Parsed`), with no database access.
             Deterministic: the same file and mapping always give the same rows.
  apply      the workbook import's own writer (`workbook.preview_parsed` / `workbook.import_parsed`): rows with
             source `import` under an ImportBatch of kind `wizard`, the same undo, and the same row identity, so
             importing a file twice adds nothing.

Everything in a spreadsheet cell is data. Cell text is only ever parsed as a date, a number or a piece of text to
store; it is never run, never used as a path or a setting, and can't change what the executor does. The same goes
for what the AI helper answers: it can only be a mapping, and a mapping that doesn't pass `validate` is refused.

The mapping, as JSON:

    {"version": 1, "sheets": [{
        "sheet": "Sheet1",            the sheet's name in the file (a CSV has one sheet)
        "use": true,
        "kind": "transactions",       transactions | balances | balance_grid | holdings | accounts | ignore
        "header_row": 3,              1-based row of the column headings; 0 when there is none
        "first_row": 4,               1-based first row of data
        "last_row": null,             1-based last row, or null for "to the end"
        "stop_at_blank": false,       stop at the first two empty rows in a row (another table may follow)
        "columns": {"date": 0, "payee": 1, "debit": 2, "credit": 3},     field -> 0-based column, a letter
                                      ("A"), or {"const": "text"} for the fields in CONST_FIELDS
        "options": {...}              see OPTIONS
    }]}

Uploaded files wait in a temp folder under the data folder (never in the repository or a synced folder), named by
a random token, and are deleted on import, on cancel, and after an hour.
"""
from __future__ import annotations

import calendar
import hashlib
import io
import json
import os
import re
import secrets
import time
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from sqlmodel import Session, select

from app.config import get_settings
from app.models import ImportRecipe, LedgerAccount, utcnow
from app.services import ledger as book
from app.services import ofx, region
from app.services import workbook as wb
from app.services.workbook import WorkbookError, _blank, _key, _norm, _text

MAX_BYTES = 25 * 1024 * 1024
MAX_ROWS = 100_000  # per sheet
MAX_COLS = 120
MAX_SHEETS = 40
EXTENSIONS = (".xlsx", ".xlsm", ".csv", ".tsv", ".ofx", ".qfx", ".qbo")
KEEP_SECONDS = 3600  # an uploaded file that was never imported or cancelled is deleted after an hour
SAMPLE_ROWS, SAMPLE_COLS = 40, 30
VERSION = 1

KINDS = ("transactions", "balances", "balance_grid", "holdings", "accounts", "ignore")
KIND_NAMES = {"transactions": "Transactions", "balances": "Balances over time", "balance_grid": "Balance grid",
              "holdings": "Holdings", "accounts": "Accounts", "ignore": "Skip"}
FIELDS: dict[str, tuple[str, ...]] = {
    "transactions": ("date", "amount", "debit", "credit", "direction", "payee", "category", "tags", "memo",
                     "account", "balance", "id"),
    "balances": ("date", "account", "balance"),
    "balance_grid": ("label",),
    "holdings": ("account", "symbol", "name", "quantity", "price", "value", "cost_basis"),
    "accounts": ("name", "type", "institution", "balance", "currency"),
    "ignore": (),
}
FIELD_NAMES = {"date": "Date", "amount": "Amount", "debit": "Money out", "credit": "Money in",
               "direction": "In or out", "payee": "Payee", "category": "Category", "tags": "Tags", "memo": "Memo",
               "account": "Account", "balance": "Balance", "id": "ID", "label": "Names", "symbol": "Symbol",
               "name": "Name", "quantity": "Quantity", "price": "Price", "value": "Value",
               "cost_basis": "Cost basis", "type": "Type", "institution": "Institution", "currency": "Currency"}
CONST_FIELDS = {"account", "category", "tags", "institution", "type", "currency"}  # may be one fixed text
ACCOUNT_TYPES = tuple(wb.ACCOUNT_TYPES)
_CHOICES = {"date_order": ("auto", "mdy", "dmy"), "decimal": ("auto", "dot", "comma"),
            "amount_mode": ("signed", "debit_credit", "direction"),
            "orientation": ("accounts_in_rows", "dates_in_rows"), "balance_as": ("point", "opening")}
_FLAGS = ("skip_totals", "flip_sign", "balance_points", "guess_types")
# Which options a kind understands (anything else in a mapping is refused).
OPTIONS: dict[str, tuple[str, ...]] = {
    "transactions": ("date_order", "decimal", "skip_totals", "amount_mode", "flip_sign", "account", "balance_points"),
    "balances": ("date_order", "decimal", "skip_totals", "account"),
    "balance_grid": ("date_order", "decimal", "skip_totals", "orientation", "guess_types", "value_columns"),
    "holdings": ("decimal", "skip_totals", "account"),
    "accounts": ("decimal", "skip_totals", "balance_as"),
    "ignore": (),
}
DEFAULTS = {"date_order": "auto", "decimal": "auto", "skip_totals": True, "amount_mode": "signed",
            "flip_sign": False, "account": None, "balance_points": False, "orientation": "accounts_in_rows",
            "guess_types": True, "value_columns": None, "balance_as": "point"}

_TOTAL = re.compile(r"^(grand\s*|sub\s*|net\s*)?(totals?|sum|net\s*worth|total\s+\w+|subtotal\b.*|balance\s+(brought|carried)\s+forward|"
                    r"(total\s+)?(assets|liabilities|debts?)(\s+total)?|ending\s+balance|closing\s+balance|opening\s+balance)\s*:?$")
_OUT_WORDS = {"dr", "debit", "debits", "withdrawal", "withdraw", "out", "moneyout", "payment", "purchase", "sale",
              "expense", "charge", "fee", "spent", "paid", "d", "w", "pos", "atm", "check", "cheque", "outflow"}
_IN_WORDS = {"cr", "credit", "credits", "deposit", "dep", "in", "moneyin", "income", "refund", "received", "c",
             "interest", "dividend", "inflow", "return", "salary", "payroll"}
_TYPE_HINTS = (  # a word in an account's name -> what kind of account it probably is (first hit wins)
    ("retirement", ("401k", "401(k)", "403b", "403(b)", "ira", "roth", "pension", "retirement", "457", "sep", "tsp")),
    ("credit", ("visa", "mastercard", "amex", "american express", "discover", "credit card", "card", "credit")),
    ("loan", ("mortgage", "loan", "heloc", "student", "auto loan", "car loan", "debt")),
    ("investment", ("brokerage", "investment", "invest", "stocks", "taxable", "hsa", "529", "etf", "fund", "crypto",
                    "portfolio", "trading", "securities")),
    ("cash", ("checking", "chequing", "savings", "saving", "cash", "money market", "bank", "current account", "cd",
              "emergency", "wallet", "paypal", "venmo")),
)


class RecipeError(ValueError):
    """The mapping doesn't fit the file (or isn't a mapping at all). The message is written for the person."""


# ---------------------------------------------------------------------------
# Reading a file: every sheet as rows of cell values
# ---------------------------------------------------------------------------


@dataclass
class Sheet:
    title: str
    grid: list[list]
    cut: bool = False  # the sheet is longer or wider than Coldbook reads

    @property
    def n_rows(self) -> int:
        return len(self.grid)

    @property
    def n_cols(self) -> int:
        return max((len(r) for r in self.grid), default=0)


@dataclass
class Book:
    name: str
    kind: str  # xlsx | csv | ofx
    digest: str
    sheets: list[Sheet] = field(default_factory=list)

    def sheet(self, title: str) -> Sheet | None:
        if self.kind == "csv":  # one sheet, whatever the file was called when the mapping was made
            return self.sheets[0] if self.sheets else None
        return next((sh for sh in self.sheets if sh.title == title), None)


def clean_name(file_name: str) -> str:
    return (os.path.basename(str(file_name or "").replace("\\", "/")) or "file.xlsx")[:200]


def check_upload(data: bytes, file_name: str) -> str:
    """The file's extension, or a WorkbookError that says why this file can't be used."""
    name = clean_name(file_name)
    ext = os.path.splitext(name)[1].lower()
    if ext == ".xls" or (ext not in EXTENSIONS and data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise WorkbookError("Older .xls files can't be read. Open it in Excel, choose Save As, pick Excel Workbook "
                            "(.xlsx), and drop that file here.")
    if ext not in EXTENSIONS:
        raise WorkbookError("Coldbook reads Excel workbooks (.xlsx, .xlsm), text files (.csv, .tsv) and bank "
                            "statement downloads (.ofx, .qfx, .qbo). Save the file as one of those and try again.")
    if not data:
        raise WorkbookError("This file is empty.")
    if len(data) > MAX_BYTES:
        raise WorkbookError("This file is too big to read (over 25 MB).")
    return ext


def _trim(row: list) -> list:
    n = len(row)
    while n and _blank(row[n - 1]):
        n -= 1
    return row[:n]


def read_book(data: bytes, file_name: str) -> Book:
    """Every sheet of the file as rows of values. An .xlsm is read like an .xlsx: openpyxl never runs macros."""
    ext = check_upload(data, file_name)
    name = clean_name(file_name)
    kind = "csv" if ext in (".csv", ".tsv") else "ofx" if ext in ofx.EXTENSIONS else "xlsx"
    out = Book(name, kind, hashlib.sha256(data).hexdigest())
    if out.kind == "ofx":  # a bank statement download: its transactions and ending balances as two tables
        try:
            grids = ofx.to_grids(data)
        except ofx.OfxError as e:
            raise WorkbookError(str(e)) from None
        for title, grid in grids:
            out.sheets.append(Sheet(title, grid[:MAX_ROWS + 1], len(grid) > MAX_ROWS + 1))
        return out
    if out.kind == "csv":
        grid = [_trim(r[:MAX_COLS]) for r in wb._grid_csv(data)[:MAX_ROWS + 1]]
        cut = len(grid) > MAX_ROWS
        grid = grid[:MAX_ROWS]
        while grid and not grid[-1]:
            grid.pop()
        out.sheets.append(Sheet(os.path.splitext(name)[0][:60] or "File", grid, cut))
        return out
    from openpyxl import load_workbook

    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise WorkbookError("This is an older .xls file, or a workbook protected with a password. Save it as an "
                            "Excel workbook (.xlsx) without a password and try again.")
    try:
        book_ = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError, EOFError):
        raise WorkbookError("This file can't be read as an Excel workbook (.xlsx). If Excel is saving it right "
                            "now, try again in a moment.") from None
    try:
        for ws in book_.worksheets[:MAX_SHEETS]:
            if not hasattr(ws, "iter_rows"):
                continue
            try:
                ws.reset_dimensions()  # some writers store a wrong size; read what is there
            except AttributeError:
                pass
            rows, cut = [], False
            for i, vals in enumerate(ws.iter_rows(values_only=True)):
                if i >= MAX_ROWS:
                    cut = True
                    break
                cut = cut or len(vals) > MAX_COLS and not all(_blank(v) for v in vals[MAX_COLS:])
                rows.append(_trim(list(vals[:MAX_COLS])))
            while rows and not rows[-1]:
                rows.pop()
            out.sheets.append(Sheet(str(ws.title), rows, cut))
    finally:
        book_.close()
    if not out.sheets:
        raise WorkbookError("This workbook has no sheets Coldbook can read.")
    return out


def is_template(data: bytes, file_name: str, bk: Book) -> bool:
    """True when the file is already in the Coldbook workbook layout, so the plain import can take it."""
    if bk.kind == "ofx":
        return False
    if bk.kind == "csv" and bk.sheets and bk.sheets[0].grid:
        from app.services import import_guess

        heads = [str(v).strip().casefold() for v in bk.sheets[0].grid[0] if v is not None]
        if all(h in heads for h in import_guess._APPLE_CARD) or heads[:5] == list(import_guess._CITI_CARD):
            return False  # a bank export the wizard knows (its signs need it), even if its headings fit the workbook
    try:
        parsed = wb.parse(data, file_name)
    except WorkbookError:
        return False
    if bk.kind == "csv":
        return True
    known = set(wb._SHEET_NAMES) | {"readme"}
    used = [sh for sh in bk.sheets if sh.grid]
    return all(_norm(sh.title) in known for sh in used) and all(t.readable for t in parsed.tables.values() if t.present)


def cell_text(v) -> str:
    """A cell as the mapping screen shows it."""
    if isinstance(v, float) and not v.is_integer():
        return f"{v:.10g}"
    return _text(v)[:80]


def cell_kind(v) -> str:
    """n: a number (masked in Discreet view) · d: a date · s: text · "": empty."""
    if _blank(v):
        return ""
    if isinstance(v, bool):
        return "s"
    if isinstance(v, (int, float)):
        return "n"
    if isinstance(v, (date, datetime)):
        return "d"
    return "n" if _looks_numeric(v) else "s"


def _looks_numeric(v) -> bool:
    if not isinstance(v, str) or not re.search(r"\d", v):
        return False
    try:
        return wb.to_number(v) is not None
    except ValueError:
        return False


def sheet_view(sh: Sheet) -> dict:
    rows = [[[cell_text(v), cell_kind(v)] for v in r[:SAMPLE_COLS]] for r in sh.grid[:SAMPLE_ROWS]]
    return {"name": sh.title, "rows": sh.n_rows, "cols": sh.n_cols, "cut": sh.cut,
            "shown_cols": min(sh.n_cols, SAMPLE_COLS), "sample": rows}


# ---------------------------------------------------------------------------
# Small parsers
# ---------------------------------------------------------------------------


def parse_date(v, order: str = "auto") -> date | None:
    """A day from a cell. `order` settles 3/4/2026: "mdy" March 4, "dmy" 3 April ("auto" reads it the US way
    unless the first number can only be a day)."""
    if isinstance(v, str):
        t = re.sub(r"[ T]\d{1,2}:\d{2}(:\d{2})?(\.\d+)?\s*([AaPp][Mm])?\s*(Z|[+-]\d{2}:?\d{2})?$", "", v.strip())
        t = re.sub(r"^(mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+", "", t, flags=re.I)
        m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})", t)
        if m and order == "dmy":
            day, month, year = int(m[1]), int(m[2]), int(m[3])
            if year < 100:
                year += 2000 if year < 70 else 1900
            if month > 12 >= day:
                day, month = month, day
            d = date(year, month, day)
            if not 1950 <= d.year <= 2100:
                raise ValueError
            return d
        v = t
    return wb.to_date(v)


def parse_number(v, decimal: str = "auto") -> float | None:
    """A number from a cell. `decimal` settles 1.234: "dot" one and a bit, "comma" one thousand."""
    if isinstance(v, str) and decimal in ("comma", "dot"):
        v = v.replace(".", "").replace(",", ".") if decimal == "comma" else v.replace(",", "")
    return wb.to_number(v)


_MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m} | \
          {m.lower(): i for i, m in enumerate(calendar.month_name) if m} | {"sept": 9}


def _year(y: str) -> int:
    n = int(y)
    return n + (2000 if n < 70 else 1900) if n < 100 else n


def parse_period(v, order: str = "auto") -> tuple[date, bool] | None:
    """The day a column or row of a balance grid stands for: (day, True when only a month was named).
    Reads real dates, 1/31/2025, 2025-01, 01/2025, Jan 2025, January 2025, Jan-25, Jan '25. None when it isn't one."""
    if isinstance(v, (datetime, date)):
        try:
            return wb.to_date(v), False
        except ValueError:
            return None
    if not isinstance(v, str) or not v.strip():
        return None
    t = v.strip()
    year = month = None
    if m := re.fullmatch(r"(\d{4})[-/.](\d{1,2})", t):
        year, month = int(m[1]), int(m[2])
    elif m := re.fullmatch(r"(\d{1,2})[-/.](\d{4})", t):
        year, month = int(m[2]), int(m[1])
    elif m := re.fullmatch(r"([A-Za-z]{3,9})\.?[\s\-/,']*(\d{4}|\d{2})", t):
        year, month = _year(m[2]), _MONTHS.get(m[1].lower())
    elif m := re.fullmatch(r"(\d{4})[\s\-/,]*([A-Za-z]{3,9})\.?", t):
        year, month = int(m[1]), _MONTHS.get(m[2].lower())
    if year is not None:
        if not month or not 1 <= month <= 12 or not 1950 <= year <= 2100:
            return None
        return date(year, month, calendar.monthrange(year, month)[1]), True
    try:
        d = parse_date(t, order)
    except (ValueError, OverflowError):
        return None
    return (d, False) if d else None


def is_total(text) -> bool:
    return bool(_TOTAL.match(re.sub(r"\s+", " ", str(text or "")).strip().casefold()))


def guess_type(name: str) -> str | None:
    """What kind of account a name suggests ("Fidelity 401k" -> retirement); None when nothing does."""
    t = f" {re.sub(r'[^a-z0-9()]+', ' ', str(name or '').casefold())} "
    for kind, words in _TYPE_HINTS:
        if any(f" {w} " in t for w in words):
            return kind
    return None


def col_index(spec) -> int | None:
    """0-based column from 3 or "D"; None when it is neither."""
    if isinstance(spec, bool):
        return None
    if isinstance(spec, int):
        return spec
    if isinstance(spec, str) and re.fullmatch(r"[A-Za-z]{1,2}", spec.strip()):
        n = 0
        for ch in spec.strip().upper():
            n = n * 26 + ord(ch) - 64
        return n - 1
    return None


def col_letter(i: int) -> str:
    out = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        out = chr(65 + r) + out
    return out


# ---------------------------------------------------------------------------
# Validating a mapping against a file
# ---------------------------------------------------------------------------


def _account_option(v, where: str) -> dict | None:
    if v is None:
        return None
    if not isinstance(v, dict) or set(v) - {"name", "type"}:
        raise RecipeError(f"{where}: the account isn't valid.")
    name = re.sub(r"\s+", " ", str(v.get("name") or "")).strip()[:80]
    if not name:
        return None
    kind = v.get("type") or guess_type(name) or "cash"
    if kind not in ACCOUNT_TYPES:
        raise RecipeError(f'{where}: "{str(kind)[:30]}" isn\'t a type of account.')
    return {"name": name, "type": kind}


def validate(recipe, bk: Book) -> dict:
    """The mapping in its checked, filled-in form, or a RecipeError. Never trusts where the mapping came from."""
    if not isinstance(recipe, dict) or not isinstance(recipe.get("sheets"), list):
        raise RecipeError("This isn't a mapping Coldbook can use.")
    if set(recipe) - {"version", "sheets"} or recipe.get("version", VERSION) != VERSION:
        raise RecipeError("This mapping was made by a different version of Coldbook.")
    if len(recipe["sheets"]) > MAX_SHEETS:
        raise RecipeError("This mapping names too many sheets.")
    out, seen = [], set()
    for raw in recipe["sheets"]:
        if not isinstance(raw, dict) or not isinstance(raw.get("sheet"), str):
            raise RecipeError("This isn't a mapping Coldbook can use.")
        title = raw["sheet"]
        where = f'Sheet "{title[:40]}"'
        extra = set(raw) - {"sheet", "use", "kind", "header_row", "first_row", "last_row", "stop_at_blank", "columns", "options"}
        if extra:
            raise RecipeError(f"{where}: the mapping has something Coldbook doesn't know ({sorted(extra)[0][:30]}).")
        kind = raw.get("kind", "ignore")
        if kind not in KINDS:
            raise RecipeError(f'{where}: "{str(kind)[:30]}" isn\'t something Coldbook can read a sheet as.')
        use = raw.get("use", kind != "ignore")
        if not isinstance(use, bool):
            raise RecipeError(f"{where}: the mapping isn't valid.")
        sh = bk.sheet(title)
        if sh is None:
            if use and kind != "ignore":
                raise RecipeError(f"{where} isn't in this file.")
            continue
        if sh.title in seen:
            raise RecipeError(f"{where} is in the mapping twice.")
        seen.add(sh.title)
        if not use or kind == "ignore":
            out.append({"sheet": sh.title, "use": False, "kind": kind, "header_row": 0, "first_row": 1,
                        "last_row": None, "stop_at_blank": False, "columns": {}, "options": {}})
            continue
        rows = {}
        for k, default in (("header_row", 0), ("first_row", None), ("last_row", None)):
            v = raw.get(k, default)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
                raise RecipeError(f"{where}: {k.replace('_', ' ')} has to be a row number.")
            rows[k] = v
        head = rows["header_row"] or 0
        first = rows["first_row"] if rows["first_row"] is not None else head + 1
        last = rows["last_row"]
        if not 0 <= head <= sh.n_rows:
            raise RecipeError(f"{where}: the heading row ({head}) isn't in the sheet, which has {sh.n_rows} rows.")
        if not 1 <= first <= max(sh.n_rows, 1) or (head and first <= head):
            raise RecipeError(f"{where}: the first row ({first}) has to be below the heading row and inside the sheet.")
        if last is not None and not first <= last:
            raise RecipeError(f"{where}: the last row ({last}) has to be on or after the first row ({first}).")
        if last is not None and last > sh.n_rows:
            last = None  # a mapping saved from a longer file: read to the end
        cols_in = raw.get("columns") or {}
        if not isinstance(cols_in, dict):
            raise RecipeError(f"{where}: the columns aren't valid.")
        cols: dict = {}
        for f, spec in cols_in.items():
            if f not in FIELDS[kind]:
                raise RecipeError(f'{where}: "{str(f)[:30]}" isn\'t a field of {KIND_NAMES[kind].lower()}.')
            if spec is None:
                continue
            if isinstance(spec, dict):
                if f not in CONST_FIELDS or set(spec) != {"const"} or not isinstance(spec["const"], str):
                    raise RecipeError(f"{where}: {FIELD_NAMES[f]} can't be a fixed text.")
                if spec["const"].strip():
                    cols[f] = {"const": spec["const"].strip()[:120]}
                continue
            i = col_index(spec)
            if i is None:
                raise RecipeError(f"{where}: the column for {FIELD_NAMES[f]} isn't valid.")
            if not 0 <= i < max(sh.n_cols, 1):
                raise RecipeError(f"{where}: {FIELD_NAMES[f]} points at column {col_letter(i) if 0 <= i < 702 else i}, "
                                  f"but the sheet has {sh.n_cols} column{'' if sh.n_cols == 1 else 's'}.")
            cols[f] = i
        opts_in = raw.get("options") or {}
        if not isinstance(opts_in, dict):
            raise RecipeError(f"{where}: the options aren't valid.")
        opts: dict = {}
        for k in OPTIONS[kind]:
            opts[k] = DEFAULTS[k]
        for k, v in opts_in.items():
            if k not in OPTIONS[kind]:
                raise RecipeError(f'{where}: "{str(k)[:30]}" isn\'t an option of {KIND_NAMES[kind].lower()}.')
            if k in _CHOICES:
                if v not in _CHOICES[k]:
                    raise RecipeError(f"{where}: {k.replace('_', ' ')} can't be \"{str(v)[:30]}\".")
            elif k in _FLAGS:
                if not isinstance(v, bool):
                    raise RecipeError(f"{where}: {k.replace('_', ' ')} is on or off.")
            elif k == "account":
                v = _account_option(v, where)
            elif k == "value_columns":
                if v is not None:
                    if not isinstance(v, list) or len(v) > MAX_COLS:
                        raise RecipeError(f"{where}: the value columns aren't valid.")
                    idx = [col_index(x) for x in v]
                    if any(i is None or not 0 <= i < max(sh.n_cols, 1) for i in idx):
                        raise RecipeError(f"{where}: a value column isn't in the sheet.")
                    v = sorted(set(idx))
            opts[k] = v
        _check_required(kind, cols, opts, head, where)
        out.append({"sheet": sh.title, "use": True, "kind": kind, "header_row": head, "first_row": first,
                    "last_row": last, "stop_at_blank": bool(raw.get("stop_at_blank", False)), "columns": cols,
                    "options": opts})
    return {"version": VERSION, "sheets": out}


def _check_required(kind: str, cols: dict, opts: dict, head: int, where: str) -> None:
    def need(*fields: str, either: bool = False) -> None:
        missing = [f for f in fields if f not in cols]
        if (either and len(missing) == len(fields)) or (not either and missing):
            names = " or ".join(FIELD_NAMES[f] for f in fields) if either else FIELD_NAMES[missing[0]]
            raise RecipeError(f"{where}: pick the column for {names}.")

    account = "account" in cols or bool(opts.get("account"))
    if kind == "transactions":
        need("date")
        mode = opts["amount_mode"]
        if mode == "signed":
            need("amount")
        elif mode == "debit_credit":
            need("debit", "credit", either=True)
        else:
            need("amount")
            need("direction")
        if not account:
            raise RecipeError(f"{where}: pick the Account column, or say which one account these rows belong to.")
        if opts["balance_points"] and "balance" not in cols:
            raise RecipeError(f"{where}: pick the Balance column to keep the running balance.")
    elif kind == "balances":
        need("date")
        need("balance")
        if not account:
            raise RecipeError(f"{where}: pick the Account column, or say which one account these balances belong to.")
    elif kind == "balance_grid":
        need("label")
        if not head:
            raise RecipeError(f"{where}: a balance grid needs its heading row (the dates, or the account names).")
    elif kind == "holdings":
        need("symbol", "name", either=True)
        need("quantity", "value", either=True)
        if not account:
            raise RecipeError(f"{where}: pick the Account column, or say which one account holds these.")
    elif kind == "accounts":
        need("name")


# ---------------------------------------------------------------------------
# Executing a mapping: file + mapping -> the workbook import's typed rows (no database)
# ---------------------------------------------------------------------------


class _Row(int):
    """A row number that remembers which sheet of the file it is on, for the problems list."""

    sheet: str

    def __new__(cls, n: int, sheet: str):
        self = super().__new__(cls, n)
        self.sheet = sheet
        return self


class _Run:
    def __init__(self, bk: Book, existing: dict[str, str], today: date):
        self.bk, self.existing, self.today = bk, existing, today
        self.tables = {sh.key: wb.Table(sh.key) for sh in wb.SHEETS}
        self.problems: list[wb.Problem] = []
        self.made: dict[str, dict] = {}  # accounts this file adds, by name key
        self.seen_ids: set[str] = set()
        self.tx_counts: dict[tuple, int] = {}
        self.seen_balances: set = set()
        self.flipped: set[str] = set()

    def problem(self, sheet: str, row: int | None, column: str | None, msg: str, level: str = "error") -> None:
        if len(self.problems) < 5000:
            self.problems.append(wb.Problem(sheet, row, column, msg, level))

    # ---- accounts ---------------------------------------------------------------

    def category_of(self, name: str) -> str | None:
        k = _key(name)
        return self.existing.get(k) or (self.made[k]["category"] if k in self.made else None)

    def ensure_account(self, name: str, row: _Row, hint: str | None = None, default: str = "cash", **more) -> str:
        """Make sure the account is added with a sensible type; returns its type."""
        k = _key(name)
        if k in self.existing:
            return self.existing[k]
        if k in self.made:
            return self.made[k]["category"]
        cat = hint or guess_type(name) or default
        r = {"_row": row, "name": name[:80], "type": wb.ACCOUNT_TYPES[cat], "category": cat, "institution": None,
             "currency": region.currency(), "opening_balance": None, "opening_date": None, "owner": None, "notes": None, **more}
        self.made[k] = r
        self.tables["accounts"].rows.append(r)
        self.tables["accounts"].present = True
        return cat

    def owed(self, name: str, v: float, row: _Row) -> float:
        """A balance the way Coldbook keeps it: for a card or loan, what you owe as a positive number."""
        if v < 0 and self.category_of(name) in ("credit", "loan"):
            if _key(name) not in self.flipped:
                self.flipped.add(_key(name))
                self.problem(row.sheet, row, "Balance", f"{name} is a card or loan and its balance is negative in the "
                             "file. Coldbook keeps what you owe as a positive number, so the sign was turned around.",
                             "warning")
            return -v
        return v

    def balance(self, name: str, day: date, v: float, row: _Row, quiet: bool = False) -> None:
        k = (_key(name), day)
        if k in self.seen_balances:
            if not quiet:
                self.problem(row.sheet, row, "Date", f"{name} has two balances for {day.isoformat()}. Only the first "
                             "one was read.")
                self.tables["balances"].skipped += 1
            return
        self.seen_balances.add(k)
        self.tables["balances"].rows.append({"_row": row, "date": day, "account": name[:80],
                                             "balance": round(self.owed(name, v, row), 2)})
        self.tables["balances"].present = True

    # ---- rows of a sheet ----------------------------------------------------------

    @staticmethod
    def rows(sh: Sheet, m: dict):
        blank_run, any_data = 0, False
        for i in range(m["first_row"] - 1, min(m["last_row"] or sh.n_rows, sh.n_rows)):
            cells = sh.grid[i]
            if all(_blank(v) for v in cells):
                blank_run += 1
                if m["stop_at_blank"] and any_data and blank_run >= 2:
                    return
                continue
            blank_run, any_data = 0, True
            yield _Row(i + 1, sh.title), cells

    def reader(self, m: dict, cells: list, n: _Row, table: str):
        cols, opts = m["columns"], m["options"]
        state = {"bad": False}

        def raw(f: str):
            spec = cols.get(f)
            if spec is None:
                return None
            if isinstance(spec, dict):
                return spec["const"]
            v = cells[spec] if spec < len(cells) else None
            return None if isinstance(v, str) and not v.strip() else v

        def fail(f: str, msg: str, level: str = "error") -> None:
            self.problem(n.sheet, n, FIELD_NAMES.get(f, f), msg, level)
            if level == "error":
                state["bad"] = True

        def text(f: str) -> str | None:
            return _text(raw(f)) or None

        def number(f: str, required: bool = False) -> float | None:
            v = raw(f)
            try:
                out = parse_number(v, opts.get("decimal", "auto"))
            except (ValueError, OverflowError):
                fail(f, f'"{_text(v)[:40]}" isn\'t a number.', "error" if required else "warning")
                return None
            if out is None and required:
                fail(f, f"{FIELD_NAMES[f]} is empty.")
            return out

        def day(f: str) -> date | None:
            v = raw(f)
            try:
                out = parse_date(v, opts.get("date_order", "auto"))
            except (ValueError, OverflowError):
                fail(f, f'"{_text(v)[:40]}" isn\'t a date Coldbook can read.')
                return None
            if out is None:
                fail(f, "Date is empty.")
            return out

        return raw, text, number, day, fail, state

    def total_row(self, m: dict, cells: list, *fields: str) -> bool:
        """A Total / Subtotal line: left out without a word."""
        if not m["options"].get("skip_totals", True):
            return False
        cols = m["columns"]
        picked = [cells[cols[f]] for f in fields if isinstance(cols.get(f), int) and cols[f] < len(cells)]
        first = next((v for v in cells if not _blank(v)), None)
        return any(is_total(v) for v in (*picked, first) if isinstance(v, str))

    def fixed(self, m: dict, n: _Row, default: str) -> str | None:
        acct = m["options"].get("account")
        if not acct:
            return None
        self.ensure_account(acct["name"], n, acct["type"], default)
        return acct["name"]

    # ---- kinds --------------------------------------------------------------------

    def accounts(self, sh: Sheet, m: dict) -> None:
        t = self.tables["accounts"]
        t.present = True
        for n, cells in self.rows(sh, m):
            raw, text, number, _day, fail, state = self.reader(m, cells, n, "accounts")
            name = text("name")
            if not name or self.total_row(m, cells, "name"):
                continue
            kind_text = text("type")
            cat = wb._TYPE_WORDS.get(_norm(kind_text)) if kind_text else None
            if kind_text and cat is None:
                cat = guess_type(kind_text)
                if cat is None:
                    fail("type", f'"{kind_text[:40]}" isn\'t a type of account Coldbook knows. The account was added as Other; '
                         "change its type afterwards if that's wrong.", "warning")
            cur = (text("currency") or region.currency()).upper()
            if not re.fullmatch(r"[A-Z]{3}", cur):
                fail("currency", f'"{cur[:20]}" isn\'t a currency code. {region.currency()} was used.', "warning")
                cur = region.currency()
            bal = number("balance")
            k = _key(name)
            if k in self.made:
                fail("name", f'There are two accounts called "{name}". Only the first one was read.')
                t.skipped += 1
                continue
            if k in self.existing:  # already in Coldbook: left as it is there, and counted as "same"
                self.made[k] = {"_row": n, "name": name[:80], "type": wb.ACCOUNT_TYPES[self.existing[k]],
                                "category": self.existing[k], "institution": None, "currency": cur,
                                "opening_balance": None, "opening_date": None, "owner": None, "notes": None}
                t.rows.append(self.made[k])
                if bal is not None:
                    self.balance(name, self.today, bal, n)
                continue
            cat = self.ensure_account(name, n, cat, "other", institution=(text("institution") or "")[:80] or None, currency=cur)
            if bal is not None:
                if m["options"]["balance_as"] == "opening" and k in self.made:
                    self.made[k]["opening_balance"] = round(self.owed(name, bal, n), 2)
                    self.made[k]["opening_date"] = self.today
                else:
                    self.balance(name, self.today, bal, n)

    def holdings(self, sh: Sheet, m: dict) -> None:
        t = self.tables["holdings"]
        t.present = True
        seen: set = set()
        for n, cells in self.rows(sh, m):
            raw, text, number, _day, fail, state = self.reader(m, cells, n, "holdings")
            symbol, name = text("symbol"), text("name")
            if (not symbol and not name) or self.total_row(m, cells, "symbol", "name", "account"):
                continue
            account = text("account") or self.fixed(m, n, "investment")
            if not account:
                fail("account", "Account is empty.")
            qty, value, price = number("quantity"), number("value"), number("price")
            if qty is None and value is not None and price is None:
                qty, price = value, 1.0  # a cash line: its value, at 1 each
            elif qty is None:
                fail("quantity", "Quantity is empty.")
            elif price is None and value is not None and qty:
                price = value / qty
            row = {"_row": n, "account": (account or "")[:80], "symbol": symbol or name[:20], "quantity": qty,
                   "name": name if symbol else None, "cost_basis": number("cost_basis"), "price": price,
                   "price_date": None}

            def problem(key, msg, level="error", _n=n):
                self.problem(_n.sheet, _n, FIELD_NAMES.get(key, key), msg, level)

            if state["bad"] or wb._check_row("holdings", row, problem, seen, seen, {}):
                t.skipped += 1
                continue
            self.ensure_account(account, n, None, "investment")
            t.rows.append(row)

    def balances(self, sh: Sheet, m: dict) -> None:
        self.tables["balances"].present = True
        for n, cells in self.rows(sh, m):
            raw, text, number, day, fail, state = self.reader(m, cells, n, "balances")
            d0 = raw("date")
            if self.total_row(m, cells, "account") and (_blank(d0) or (isinstance(d0, str) and is_total(d0))):
                continue
            d = day("date")
            account = text("account") or self.fixed(m, n, "cash")
            if not account:
                fail("account", "Account is empty.")
            v = number("balance", True)
            if state["bad"]:
                self.tables["balances"].skipped += 1
                continue
            self.ensure_account(account, n)
            self.balance(account, d, v, n)

    def grid(self, sh: Sheet, m: dict) -> None:
        self.tables["balances"].present = True
        opts, label = m["options"], m["columns"]["label"]
        header = sh.grid[m["header_row"] - 1] if 0 < m["header_row"] <= sh.n_rows else []
        across = opts["orientation"] == "accounts_in_rows"
        wanted = opts["value_columns"]
        picked: dict[int, object] = {}  # column -> (day, month only) or an account name
        for j, v in enumerate(header):
            if j == label or (wanted is not None and j not in wanted) or _blank(v):
                continue
            if across:
                if p := parse_period(v, opts["date_order"]):
                    picked[j] = p
            elif not (opts["skip_totals"] and is_total(v)):
                picked[j] = _text(v)[:80]
        head = _Row(m["header_row"], sh.title)
        if not picked:
            what = "dates or months" if across else "account names"
            self.problem(sh.title, head, None, f"Coldbook found no {what} in the heading row, so this sheet was not read. "
                         "Check the heading row and which way the grid runs.")
            return
        if across:
            months = all(mo or d.day == 1 for d, mo in picked.values())  # 1 Jan, 1 Feb ... are months too
            picked = {j: self.month_end(d) if months else d for j, (d, mo) in picked.items()}
        for n, cells in self.rows(sh, m):
            v0 = cells[label] if label < len(cells) else None
            if _blank(v0) or (opts["skip_totals"] and is_total(v0)):
                continue
            if across:
                name, day = _text(v0)[:80], None
            else:
                p = parse_period(v0, opts["date_order"])
                if p is None:
                    self.problem(sh.title, n, "Date", f'"{_text(v0)[:40]}" isn\'t a date or month Coldbook can read.')
                    self.tables["balances"].skipped += 1
                    continue
                name, day = None, self.month_end(p[0]) if p[1] else p[0]
            for j, what in picked.items():
                v = cells[j] if j < len(cells) else None
                if _blank(v):
                    continue
                try:
                    num = parse_number(v, opts["decimal"])
                except (ValueError, OverflowError):
                    num = None
                    if not (isinstance(v, str) and v.strip() in ("-", "–", "—", "n/a", "N/A", "na")):
                        self.problem(sh.title, n, col_letter(j), f'"{_text(v)[:40]}" isn\'t a number.')
                        self.tables["balances"].skipped += 1
                if num is None:
                    continue
                acct, d = (name, what) if across else (what, day)
                self.ensure_account(acct, n, guess_type(acct) if opts["guess_types"] else "cash")
                self.balance(acct, d, num, n)

    def month_end(self, d: date) -> date:
        """The last day of d's month; today for the month we are in (a balance can't be dated ahead)."""
        end = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
        return self.today if end > self.today >= date(d.year, d.month, 1) else end

    def transactions(self, sh: Sheet, m: dict) -> None:
        t = self.tables["transactions"]
        t.present = True
        opts, cols = m["options"], m["columns"]
        mode = opts["amount_mode"]
        running: list[tuple[str, date, float, _Row]] = []
        for n, cells in self.rows(sh, m):
            raw, text, number, day, fail, state = self.reader(m, cells, n, "transactions")
            d0 = raw("date")
            undated = _blank(d0) or (isinstance(d0, str) and is_total(d0))
            if undated and (self.total_row(m, cells, "payee", "account", "category") or all(
                    _blank(raw(f)) for f in ("amount", "debit", "credit"))):
                continue  # a total, or a line with neither a date nor an amount (a note, a second heading)
            d = day("date")
            if mode == "debit_credit":
                out, into = number("debit"), number("credit")
                amount = abs(into or 0.0) - abs(out or 0.0)
            else:
                amount = number("amount", True)
                if amount is not None and mode == "direction":
                    word = _norm(text("direction"))
                    if word in _OUT_WORDS:
                        amount = -abs(amount)
                    elif word in _IN_WORDS:
                        amount = abs(amount)
                    else:
                        fail("direction", f'Coldbook can\'t tell whether "{(text("direction") or "")[:30]}" is money in or '
                             "out. The amount was kept as written.", "warning")
            if amount is not None and opts["flip_sign"]:
                amount = -amount
            account = text("account") or self.fixed(m, n, "cash")
            if not account:
                fail("account", "Account is empty.")
            bal = number("balance") if "balance" in cols and opts["balance_points"] else None
            if state["bad"]:
                t.skipped += 1
                continue
            row = {"_row": n, "date": d, "account": account[:80], "amount": amount, "payee": text("payee"),
                   "category": text("category"), "tags": text("tags"), "memo": text("memo"), "transfer_to": None,
                   "id": text("id")}

            def problem(key, msg, level="error", _n=n):
                self.problem(_n.sheet, _n, FIELD_NAMES.get(key, key), msg, level)

            if bal is not None:
                self.ensure_account(account, n)
                running.append((account, d, bal, n))
            if wb._check_row("transactions", row, problem, self.seen_ids, set(), self.tx_counts):
                t.skipped += 1
                continue
            self.ensure_account(account, n)
            t.rows.append(row)
        if running:
            # The balance after the last transaction of each day. A file that lists the newest first has that
            # row first, so the order of the file is read from its dates.
            newest_first = running[0][1] > running[-1][1]
            last: dict[tuple, tuple] = {}
            for account, d, bal, n in (running if not newest_first else reversed(running)):
                last[(_key(account), d)] = (account, d, bal, n)
            for account, d, bal, n in last.values():
                if d <= self.today:
                    self.balance(account, d, bal, n, quiet=True)


_ORDER = ("accounts", "holdings", "balance_grid", "balances", "transactions")


def execute(bk: Book, recipe: dict, existing: dict[str, str] | None = None, today: date | None = None) -> wb.Parsed:
    """The rows a checked mapping reads from a file, in the shape the workbook import writes. No database: the
    types of the accounts already in Coldbook are handed in (`existing`: name key -> type)."""
    run = _Run(bk, dict(existing or {}), today or book.today())
    todo = sorted((m for m in recipe["sheets"] if m["use"] and m["kind"] != "ignore"), key=lambda m: _ORDER.index(m["kind"]))
    for m in todo:
        sh = bk.sheet(m["sheet"])
        getattr(run, {"balance_grid": "grid"}.get(m["kind"], m["kind"]))(sh, m)
        if sh.cut:
            run.problem(sh.title, None, None, f"This sheet is bigger than Coldbook reads at once (the first {MAX_ROWS:,} "
                        f"rows and {MAX_COLS} columns were read).", "warning")
    return wb.Parsed("wizard", bk.name, bk.digest, run.tables, run.problems)


def existing_accounts(s: Session) -> dict[str, str]:
    out: dict[str, str] = {}
    for a in s.exec(select(LedgerAccount).order_by(LedgerAccount.id.desc())).all():
        out[_key(a.name)] = a.category
    return out


def _show(v):
    return v.isoformat() if isinstance(v, (date, datetime)) else v


def samples(parsed: wb.Parsed, limit: int = 50) -> dict[str, list[dict]]:
    """The first rows of each kind as they will be imported, for the Check step."""
    keep = {"accounts": ("name", "type", "institution", "currency", "opening_balance"),
            "transactions": ("date", "account", "amount", "payee", "category", "tags", "memo"),
            "balances": ("date", "account", "balance"),
            "holdings": ("account", "symbol", "name", "quantity", "price", "cost_basis")}
    out = {}
    for key, fields in keep.items():
        rows = parsed.tables[key].rows[:limit]
        out[key] = [{"sheet": getattr(r["_row"], "sheet", ""), "row": int(r["_row"]),
                     **{f: (", ".join(r[f]) if isinstance(r[f], list) else _show(r[f])) for f in fields}} for r in rows]
    return out


# ---------------------------------------------------------------------------
# Which account each account in the file goes to (remembered: Setting import:account_map)
# ---------------------------------------------------------------------------

ACCOUNT_MAP = "import:account_map"  # {name key in the file: LedgerAccount id}, e.g. "chase checking ··1234" -> 7


def account_map(s: Session) -> dict[str, int]:
    from app.models import Setting

    row = s.get(Setting, ACCOUNT_MAP)
    try:
        v = json.loads(row.value) if row else {}
    except ValueError:
        v = {}
    return {str(k): int(x) for k, x in v.items() if isinstance(x, int)} if isinstance(v, dict) else {}


def _save_map(s: Session, m: dict[str, int]) -> None:
    from app.models import Setting

    row = s.get(Setting, ACCOUNT_MAP) or Setting(key=ACCOUNT_MAP, value="{}")
    row.value = json.dumps(m)
    s.add(row)


def _targets(s: Session) -> dict[int, LedgerAccount]:
    """Accounts a file's rows can go into: open ones that aren't kept by another source (Copilot, the workbook)."""
    from app.models import LOCKED_SOURCES

    return {a.id: a for a in s.exec(select(LedgerAccount).where(LedgerAccount.closed == False)  # noqa: E712
                                    .order_by(LedgerAccount.name)).all() if a.source not in LOCKED_SOURCES}


def account_matches(s: Session) -> list[dict]:
    """The remembered matches, for the list under Accounts → Import (each can be forgotten)."""
    accts = {a.id: a for a in s.exec(select(LedgerAccount)).all()}
    return [{"key": k, "account_id": aid, "account": accts[aid].name if aid in accts else None}
            for k, aid in sorted(account_map(s).items())]


def forget_match(s: Session, key: str) -> list[dict]:
    m = account_map(s)
    m.pop(key, None)
    _save_map(s, m)
    s.commit()
    return account_matches(s)


def _file_accounts(parsed: wb.Parsed) -> list[str]:
    names: dict[str, str] = {}
    for key, field_ in (("accounts", "name"), ("transactions", "account"), ("balances", "account"),
                        ("holdings", "account")):
        for r in parsed.tables[key].rows:
            n = r.get(field_)
            if n:
                names.setdefault(_key(n), n)
    return list(names.values())


def match_accounts(s: Session, parsed: wb.Parsed, choices: dict | None) -> list[dict]:
    """Points the file's accounts at the accounts you chose (or remembered) and returns the list for the Check step.
    `choices`: {name key: account id | "new"}. Without a choice: a remembered match, else the account with the same
    name, else a new account. Rows are renamed in place, so the importer files them under the chosen account."""
    choices = choices or {}
    saved, targets = account_map(s), _targets(s)
    by_name = {_key(a.name): a for a in targets.values()}
    out, rename = [], {}
    for name in _file_accounts(parsed):
        k = _key(name)
        pick, how = choices.get(k), "chosen"
        if pick is None and saved.get(k) in targets:
            pick, how = saved[k], "remembered"
        if pick is None and k in by_name:
            pick, how = by_name[k].id, "same name"
        if pick in (None, "new") or (isinstance(pick, int) and pick not in targets):
            out.append({"key": k, "name": name, "account_id": None, "how": "new"})
            continue
        t = targets[int(pick)]
        out.append({"key": k, "name": name, "account_id": t.id, "account": t.name, "how": how})
        if _key(t.name) != k:
            rename[k] = t.name
    if rename:
        acc = parsed.tables["accounts"]
        acc.rows = [r for r in acc.rows if _key(r["name"]) not in rename]
        for key in ("transactions", "balances", "holdings"):
            for r in parsed.tables[key].rows:
                if r.get("account") and _key(r["account"]) in rename:
                    r["account"] = rename[_key(r["account"])]
    return out


def _remember(s: Session, matched: list[dict]) -> None:
    """Keeps every match to an account with another name; a file account sent to a new account is forgotten."""
    m = account_map(s)
    for x in matched:
        if x["account_id"] and _key(x.get("account") or "") != x["key"]:
            m[x["key"]] = x["account_id"]
        elif x["how"] == "new":
            m.pop(x["key"], None)
    _save_map(s, m)


def preview(s: Session, bk: Book, recipe: dict, accounts: dict | None = None) -> dict:
    """What importing with this mapping would do: counts, sample rows, problems. Writes nothing."""
    checked = validate(recipe, bk)
    parsed = execute(bk, checked, existing_accounts(s))
    matched = match_accounts(s, parsed, accounts)
    report = wb.preview_parsed(s, parsed)
    return {**report, "samples": samples(parsed), "recipe": checked, "file_accounts": matched,
            "targets": [{"id": a.id, "name": a.name, "category": a.category} for a in _targets(s).values()]}


def run(s: Session, bk: Book, recipe: dict, accounts: dict | None = None) -> dict:
    """Import with this mapping: the workbook import's writer, under an ImportBatch of kind `wizard`."""
    checked = validate(recipe, bk)
    parsed = execute(bk, checked, existing_accounts(s))
    matched = match_accounts(s, parsed, accounts)
    report = wb.import_parsed(s, parsed)
    if not report.get("error"):
        _remember(s, matched)
        s.commit()
    return {**report, "recipe": checked}


# ---------------------------------------------------------------------------
# Uploaded files waiting to be mapped (a temp folder under the data folder)
# ---------------------------------------------------------------------------

_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")


def tmp_dir() -> Path:
    """data/import_tmp next to the database: local, ignored by git, and never a place the app syncs or serves."""
    return Path(get_settings().DATABASE_PATH).parent / "import_tmp"


def sweep(now: float | None = None) -> int:
    """Delete uploads older than an hour. Called when the server starts and on every upload."""
    d, n = tmp_dir(), 0
    if not d.is_dir():
        return 0
    cutoff = (now if now is not None else time.time()) - KEEP_SECONDS
    for p in d.iterdir():
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                n += 1
        except OSError:
            pass
    return n


def store(data: bytes, file_name: str, extra: dict | None = None) -> str:
    d = tmp_dir()
    d.mkdir(parents=True, exist_ok=True)
    sweep()
    token = secrets.token_urlsafe(24)
    for suffix, payload in ((".bin", data), (".json", json.dumps({"name": clean_name(file_name), **(extra or {})}).encode())):
        p = d / (token + suffix)
        p.write_bytes(payload)
        try:
            p.chmod(0o600)
        except OSError:
            pass
    return token


def load(token: str) -> tuple[bytes, dict]:
    """The stored file and what was noted about it; a WorkbookError when it is gone (expired, imported, cancelled)."""
    gone = WorkbookError("That file is no longer waiting here (files are kept for an hour). Choose it again.")
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise gone
    d = tmp_dir()
    try:
        if time.time() - (d / f"{token}.bin").stat().st_mtime > KEEP_SECONDS:
            discard(token)
            raise gone
        return (d / f"{token}.bin").read_bytes(), json.loads((d / f"{token}.json").read_text())
    except (OSError, ValueError):
        raise gone from None


def discard(token: str) -> bool:
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        return False
    found = False
    for suffix in (".bin", ".json"):
        try:
            (tmp_dir() / (token + suffix)).unlink()
            found = True
        except OSError:
            pass
    return found


# ---------------------------------------------------------------------------
# Saved mappings
# ---------------------------------------------------------------------------


def recipe_view(r: ImportRecipe) -> dict:
    def iso(d):
        return d.replace(tzinfo=None).isoformat() + "Z" if d else None

    return {"id": r.id, "name": r.name, "created_at": iso(r.created_at), "last_used_at": iso(r.last_used_at)}


def recipes(s: Session) -> list[dict]:
    rows = s.exec(select(ImportRecipe).order_by(ImportRecipe.id.desc())).all()
    return [recipe_view(r) for r in rows]


def matching(s: Session, fingerprint: str, bk: Book) -> dict | None:
    """The newest saved mapping made for a file with these sheets and headings, when it still fits this file."""
    rows = s.exec(select(ImportRecipe).where(ImportRecipe.fingerprint == fingerprint).order_by(ImportRecipe.id.desc())).all()
    for r in rows:
        try:
            return {**recipe_view(r), "recipe": validate(json.loads(r.recipe), bk)}
        except (ValueError, RecipeError):
            continue
    return None


def save_recipe(s: Session, name: str, fingerprint: str, recipe: dict) -> ImportRecipe:
    """Keep a checked mapping under a name (the same name for the same kind of file replaces the older one)."""
    name = re.sub(r"\s+", " ", str(name or "")).strip()[:80]
    if not name:
        raise RecipeError("Give the mapping a name.")
    row = s.exec(select(ImportRecipe).where(ImportRecipe.fingerprint == fingerprint, ImportRecipe.name == name)).first()
    row = row or ImportRecipe(name=name, fingerprint=fingerprint)
    row.recipe = json.dumps(recipe)
    row.last_used_at = utcnow()
    s.add(row)
    return row

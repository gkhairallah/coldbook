"""Guessing a mapping for a spreadsheet Coldbook has never seen. No AI and no network: rules only.

For each sheet:
  1. find the table: the heading row is the row with the most text cells that is followed by rows of dates and
     numbers (title rows and empty rows above it are skipped);
  2. look at what each column holds (dates, numbers, text, ticker-like codes) and at its heading, which is
     matched against a list of common names for each field (English);
  3. decide what the sheet is (transactions, balances, a balance grid, holdings, accounts) and build the mapping,
     with a confidence between 0 and 1 and a one-line reason for every field, shown on the mapping screen.

A sheet it can't place is left out ("ignore") with a note. It reads the first table of a sheet only: when more
rows follow after a gap, it says so, and the heading row and row range can be set by hand to import them in a
second pass. The result always passes `import_wizard.validate`, or the sheet is left out.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime

from app.services import import_wizard as iw
from app.services import ofx
from app.services import workbook as wb
from app.services.workbook import _blank, _norm, _text

LOW = 0.7  # below this the mapping screen highlights the field
SCAN = 200  # data rows looked at per sheet

# Common headings for each field, as `_norm` leaves them (lower case, letters and digits only).
SYNONYMS: dict[str, tuple[str, ...]] = {
    "date": ("date", "transactiondate", "transdate", "txndate", "posted", "posteddate", "postingdate", "postdate",
             "bookingdate", "valuedate", "effectivedate", "tradedate", "settlementdate", "when", "asof", "asofdate",
             "day", "datum"),
    "amount": ("amount", "amt", "transactionamount", "amountusd", "netamount", "sum", "value", "usd"),
    "debit": ("debit", "debits", "debitamount", "withdrawal", "withdrawals", "withdrawalamount", "moneyout", "out",
              "paidout", "spent", "charge", "charges", "payment", "payments", "expense", "outflow", "dr"),
    "credit": ("credit", "credits", "creditamount", "deposit", "deposits", "depositamount", "moneyin", "in", "paidin",
               "received", "income", "inflow", "cr"),
    "direction": ("type", "transactiontype", "trantype", "txntype", "drcr", "crdr", "debitcredit", "creditdebit",
                  "direction", "indicator", "inout"),
    "payee": ("payee", "description", "merchant", "details", "narrative", "particulars", "transaction", "name",
              "originaldescription", "transactiondescription", "vendor", "counterparty", "paidto", "item", "to"),
    "category": ("category", "categories", "cat", "classification", "budgetcategory", "group"),
    "tags": ("tags", "tag", "labels", "label"),
    "memo": ("memo", "notes", "note", "comment", "comments", "remarks", "remark"),
    "account": ("account", "accountname", "acct", "accountnumber", "card", "cardname", "wallet"),
    "balance": ("balance", "runningbalance", "runningbal", "bal", "closingbalance", "balanceafter", "endingbalance",
                "availablebalance", "currentbalance", "accountbalance"),
    "id": ("id", "transactionid", "txnid", "reference", "ref", "referencenumber", "refno", "uniqueid", "fitid"),
    "symbol": ("symbol", "ticker", "tickersymbol", "security", "securityid", "code", "stock", "cusip", "asset"),
    "name": ("name", "securityname", "description", "holding", "investment", "fund", "securitydescription", "company"),
    "quantity": ("quantity", "qty", "shares", "units", "sharesowned", "numberofshares", "noofshares", "holdings", "position"),
    "price": ("price", "lastprice", "unitprice", "shareprice", "currentprice", "priceusd", "nav", "closingprice", "last", "quote"),
    "value": ("value", "marketvalue", "currentvalue", "totalvalue", "mktvalue", "mktval", "worth", "valueusd", "amount", "balance"),
    "cost_basis": ("costbasis", "cost", "totalcost", "basis", "bookvalue", "bookcost", "purchasecost", "amountinvested", "invested"),
    "type": ("type", "accounttype", "kind", "class", "assetclass"),
    "institution": ("institution", "bank", "provider", "broker", "custodian", "heldat", "where", "company"),
    "currency": ("currency", "ccy", "cur"),
    "acct_name": ("name", "account", "accountname", "nickname", "accounts"),
    "acct_balance": ("balance", "currentbalance", "value", "amount", "currentvalue", "total", "marketvalue", "worth"),
}
_ALL = {w for words in SYNONYMS.values() for w in words}
_MONEY_HEADS = {w for f in ("amount", "debit", "credit", "balance", "quantity", "price", "value", "cost_basis") for w in SYNONYMS[f]}
_GENERIC_SHEET = re.compile(r"^(sheet|table|tabelle|hoja|feuil|data|export|transactions?|report)\s*\d*$", re.I)
_TICKER = re.compile(r"[A-Z]{1,5}([.\-][A-Z]{1,2})?")
_PAY_BACK = re.compile(r"payment|thank you|refund|credit|autopay|reversal|cashback|cash back", re.I)


def _is_date(v) -> bool:
    if isinstance(v, (datetime, date)):
        return True
    if not isinstance(v, str) or not re.search(r"\d", v):
        return False
    try:
        return iw.parse_date(v) is not None
    except (ValueError, OverflowError):
        try:
            return iw.parse_date(v, "dmy") is not None
        except (ValueError, OverflowError):
            return False


def _is_num(v) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, (int, float)):
        return True
    return iw._looks_numeric(v) and not _is_date(v)


def _num(v, decimal: str = "auto") -> float | None:
    try:
        return iw.parse_number(v, decimal)
    except (ValueError, OverflowError):
        return None


class _Col:
    """What one column holds, from a sample of its rows."""

    def __init__(self, j: int, heading, values: list):
        self.j, self.heading = j, _text(heading)
        self.key = _norm(heading) if isinstance(heading, str) else ""
        vals = [v for v in values if not _blank(v)]
        self.n = len(vals)
        self.dates = sum(1 for v in vals if _is_date(v))
        self.nums = sum(1 for v in vals if _is_num(v))
        texts = [_text(v) for v in vals if isinstance(v, str) and not _is_num(v) and not _is_date(v)]
        self.texts = len(texts)
        self.tickers = sum(1 for t in texts if _TICKER.fullmatch(t))
        self.distinct = len(set(texts))
        self.avg_len = sum(len(t) for t in texts) / len(texts) if texts else 0.0
        self.words = {_norm(t) for t in texts}
        self.values = vals
        # Which way round are 3/4/2026-style dates, and are decimals written with a comma?
        self.day_first = self.month_first = self.slashed = 0
        self.comma_dec = self.dot_dec = self.unsure_num = 0
        for v in vals:
            if not isinstance(v, str):
                continue
            t = v.strip()
            if m := re.match(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})\b", t):
                self.slashed += 1
                a, b = int(m[1]), int(m[2])
                self.day_first += a > 12 >= b
                self.month_first += b > 12 >= a
            core = re.sub(r"[^\d.,]", "", t)
            if re.search(r"\d,\d{1,2}$", core) or re.search(r"\.\d{3},\d+$", core):
                self.comma_dec += 1
            elif re.search(r"\d\.\d{1,2}$", core) or re.search(r",\d{3}\.\d+$", core):
                self.dot_dec += 1
            elif re.fullmatch(r"\d{1,3}([.,]\d{3})+", core):
                self.unsure_num += 1

    def share(self, n: int) -> float:
        return n / self.n if self.n else 0.0

    @property
    def is_date(self) -> bool:
        return self.n > 0 and self.share(self.dates) >= 0.8

    @property
    def is_num(self) -> bool:
        return self.n > 0 and self.share(self.nums) >= 0.8

    @property
    def is_text(self) -> bool:
        return self.n > 0 and self.share(self.texts) >= 0.6


def _header_row(grid: list[list]) -> int | None:
    """Index of the heading row: mostly text, the most of it, with rows of dates and numbers under it."""
    best, best_score = None, 0.0
    for i, row in enumerate(grid[:30]):
        cells = [c for c in row if not _blank(c)]
        if len(cells) < 2:
            continue
        texts = sum(1 for c in cells if isinstance(c, str) and not _is_num(c) and not _is_date(c))
        if texts < 2 or texts < 0.6 * len(cells):
            continue
        below = [r for r in grid[i + 1:i + 13] if not all(_blank(v) for v in r)]
        if not below:
            continue
        hits = sum(1 for c in cells if isinstance(c, str) and _norm(c) in _ALL)
        typed = sum(1 for r in below if any(_is_num(v) or _is_date(v) for v in r)) / len(below)
        longest = max(len(str(c)) for c in cells)
        score = texts + 2.5 * hits + 3 * typed - 0.15 * i - (2 if longest > 40 else 0)
        if score > best_score:
            best, best_score = i, score
    return best


def _extent(grid: list[list], first: int) -> tuple[int, int | None]:
    """(index after the last row of the table that starts at `first`, index of the first row left unread or None).
    The table ends at two empty rows in a row."""
    blank_run, i = 0, first
    while i < len(grid):
        if all(_blank(v) for v in grid[i]):
            blank_run += 1
            if blank_run >= 2:
                rest = next((k for k in range(i + 1, len(grid)) if not all(_blank(v) for v in grid[k])), None)
                return i - 1, rest
        else:
            blank_run = 0
        i += 1
    return len(grid), None


def _find(cols: list[_Col], field: str, used: set[int], want=None) -> tuple[_Col, float, str] | None:
    """The column whose heading names this field: an exact name first, then a heading that contains one."""
    words = SYNONYMS[field]
    for exact in (True, False):
        for c in cols:
            if c.j in used or not c.key or (want and not want(c)):
                continue
            if (c.key in words) if exact else any(len(w) >= 4 and w in c.key for w in words):
                return c, 0.95 if exact else 0.75, f'heading says "{c.heading[:30]}"'
    return None


def _order_hints(cols: list[_Col], date_col: _Col | None, num_cols: list[_Col]) -> tuple[dict, dict, list[str]]:
    """date_order and decimal for the options, their confidences, and notes for what stays unsure."""
    opts, conf, notes = {}, {}, []
    if date_col is not None and date_col.slashed:
        if date_col.day_first and not date_col.month_first:
            opts["date_order"] = "dmy"
            conf["options.date_order"] = {"confidence": 0.95, "reason": "a date like 31/01 can only be day first"}
        elif date_col.month_first and not date_col.day_first:
            opts["date_order"] = "mdy"
            conf["options.date_order"] = {"confidence": 0.95, "reason": "a date like 01/31 can only be month first"}
        else:
            opts["date_order"] = "mdy"
            conf["options.date_order"] = {"confidence": 0.5, "reason": "dates like 3/4/2026 could be read either way"}
            notes.append("The dates could be month first (US) or day first. Coldbook read them month first: check "
                         "the date order.")
    comma = sum(c.comma_dec for c in num_cols)
    dot = sum(c.dot_dec for c in num_cols)
    unsure = sum(c.unsure_num for c in num_cols)
    if comma and not dot:
        opts["decimal"] = "comma"
        conf["options.decimal"] = {"confidence": 0.9, "reason": "numbers are written like 1.234,56"}
    elif unsure and not dot and not comma:
        conf["options.decimal"] = {"confidence": 0.5, "reason": "numbers like 1.234 could be one thousand or one point two"}
        notes.append("Numbers like 1.234 could mean one thousand or just over one. Coldbook read them the US way: "
                     "check the number format.")
    return opts, conf, notes


def _f(conf: float, reason: str) -> dict:
    return {"confidence": round(conf, 2), "reason": reason}


def _grid_across(grid: list[list]) -> dict | None:
    """Accounts down the side, dates or months across the top."""
    for i, row in enumerate(grid[:20]):
        periods = [j for j, v in enumerate(row) if iw.parse_period(v) is not None and not isinstance(v, (int, float))]
        filled = [j for j, v in enumerate(row) if not _blank(v)]
        if len(periods) < 2 or periods[0] == 0 or len(periods) < 0.6 * (len(filled) - 1):
            continue
        below = [r for r in grid[i + 1:i + 40] if not all(_blank(v) for v in r)]
        if not below:
            continue
        label = max(range(periods[0]), key=lambda j: sum(1 for r in below if j < len(r) and isinstance(r[j], str) and r[j].strip()))
        named = sum(1 for r in below if label < len(r) and isinstance(r[label], str) and r[label].strip())
        cells = [r[j] for r in below for j in periods if j < len(r) and not _blank(r[j])]
        if named < 1 or not cells or sum(1 for v in cells if _is_num(v)) < 0.8 * len(cells):
            continue
        return {"header": i, "label": label, "periods": periods}
    return None


def _sheet(sh: iw.Sheet, bk: iw.Book) -> tuple[dict, dict]:
    """(the sheet's part of the mapping, what the mapping screen says about it)."""
    grid = sh.grid
    skip = {"sheet": sh.title, "use": False, "kind": "ignore", "header_row": 0, "first_row": 1, "last_row": None,
            "stop_at_blank": False, "columns": {}, "options": {}}
    meta = {"sheet": sh.title, "kind": "ignore", "confidence": 0.9, "reason": "", "fields": {}, "notes": []}
    filled = [r for r in grid if not all(_blank(v) for v in r)]
    if len(filled) < 2 or sh.n_cols < 2:
        meta["reason"] = "This sheet is empty or nearly empty."
        return skip, meta

    def done(kind: str, conf: float, reason: str, head: int, columns: dict, options: dict, fields: dict, notes: list[str]):
        end, rest = _extent(grid, head + 1)
        if rest is not None:
            notes = [*notes, f"Rows {rest + 1} and below look like another table and were not read. To import them, run "
                             "the import again and set the heading row and the rows by hand."]
        m = {"sheet": sh.title, "use": True, "kind": kind, "header_row": head + 1, "first_row": head + 2,
             "last_row": None, "stop_at_blank": rest is not None, "columns": columns, "options": options}
        return m, {"sheet": sh.title, "kind": kind, "confidence": round(conf, 2), "reason": reason, "fields": fields,
                   "notes": notes}

    # A balance grid with dates across the top has a heading row of dates, not text: look for it first.
    if g := _grid_across(grid):
        n = len(g["periods"])
        return done("balance_grid", 0.85 if n >= 3 else 0.7, f"{n} columns are headed by dates or months, with names down the side",
                    g["header"], {"label": g["label"]}, {"orientation": "accounts_in_rows", "guess_types": True},
                    {"label": _f(0.85, "the names are in this column"),
                     "options.orientation": _f(0.85, "the dates run across the top")}, [])

    head = _header_row(grid)
    if head is None:
        meta.update(confidence=0.5, reason="Coldbook couldn't find a row of column headings here.")
        meta["notes"] = ["If this sheet has data you want, pick what it is and click its heading row."]
        return skip, meta
    end, _rest = _extent(grid, head + 1)
    data = [r for r in grid[head + 1:min(end, head + 1 + SCAN)] if not all(_blank(v) for v in r)
            and not iw.is_total(next((v for v in r if not _blank(v)), None))]  # a Total line says nothing about a column
    header = grid[head]
    width = max(len(header), max((len(r) for r in data), default=0))
    cols = [_Col(j, header[j] if j < len(header) else None, [r[j] if j < len(r) else None for r in data]) for j in range(width)]
    cols = [c for c in cols if c.n or c.key]
    if not data:
        meta["reason"] = "There are headings here but no rows under them."
        return skip, meta
    used: set[int] = set()
    columns: dict = {}
    fields: dict = {}

    def take(field: str, as_field: str | None = None, want=None) -> _Col | None:
        hit = _find(cols, field, used, want)
        if hit is None:
            return None
        c, conf, reason = hit
        used.add(c.j)
        columns[as_field or field] = c.j
        fields[as_field or field] = _f(conf, reason)
        return c

    def by_values(field: str, c: _Col, conf: float, reason: str) -> _Col:
        used.add(c.j)
        columns[field] = c.j
        fields[field] = _f(conf, reason)
        return c

    date_cols = [c for c in cols if c.is_date]
    num_cols = [c for c in cols if c.is_num]
    text_cols = [c for c in cols if c.is_text]
    keys = {c.key for c in cols}

    # ---- a balance grid with dates down the side: Date | Checking | Savings | ... ----
    first = cols[0]
    others = cols[1:]
    periodish = first.n and sum(1 for v in first.values if iw.parse_period(v) is not None and not isinstance(v, (int, float))) >= 0.8 * first.n
    if periodish and len(others) >= 2 and all(c.is_num for c in others if c.n) and not text_cols \
            and not any(c.key in _MONEY_HEADS for c in others):
        opts, conf, notes = _order_hints(cols, first, others)
        return done("balance_grid", 0.75, "one column of dates and a column of numbers for each account", head,
                    {"label": first.j}, {"orientation": "dates_in_rows", "guess_types": True, **opts},
                    {"label": _f(0.8, "values look like dates"),
                     "options.orientation": _f(0.75, "each column heading looks like an account name"), **conf}, notes)

    # ---- holdings: a symbol and how many ----
    has_symbol = any(k in SYNONYMS["symbol"][:4] for k in keys) or any(c.n >= 2 and c.share(c.tickers) >= 0.8 for c in text_cols)
    has_qty = any(k in SYNONYMS["quantity"] for k in keys)
    has_value = any(k in SYNONYMS["value"][:7] or k in SYNONYMS["price"] for k in keys)
    if (has_symbol and (has_qty or has_value)) or (has_qty and has_value and not date_cols):
        sym = take("symbol", want=lambda c: not c.is_num)
        if sym is None:
            cand = next((c for c in text_cols if c.j not in used and c.share(c.tickers) >= 0.8), None)
            if cand is not None:
                sym = by_values("symbol", cand, 0.6, "values look like ticker symbols")
        take("quantity", want=lambda c: c.is_num or not c.n)
        take("price", want=lambda c: c.is_num or not c.n)
        take("cost_basis", want=lambda c: c.is_num or not c.n)
        take("value", want=lambda c: c.is_num or not c.n)
        take("account", want=lambda c: not c.is_num)
        take("name", want=lambda c: not c.is_num)
        if "name" not in columns:
            cand = max((c for c in text_cols if c.j not in used), key=lambda c: c.avg_len, default=None)
            if cand is not None and cand.avg_len > 6:
                by_values("name", cand, 0.5, "the longest text column")
        if ("symbol" in columns or "name" in columns) and ("quantity" in columns or "value" in columns):
            opts, conf, notes = _order_hints(cols, None, num_cols)
            if "account" not in columns:
                opts["account"] = _one_account(sh, bk, "investment")
                conf["options.account"] = _f(0.4, "no account column: every row goes to one account")
                notes.append("There is no account column, so every holding goes to one account. Check its name.")
            if "price" not in columns and "value" in columns:
                notes.append("There is no price column: the price is worked out as value divided by quantity.")
            strong = "symbol" in columns and "quantity" in columns
            return done("holdings", 0.9 if strong and fields["symbol"]["confidence"] > 0.9 else 0.7,
                        "it has a symbol and a quantity column" if strong else "it looks like a list of investments",
                        head, columns, opts, {**fields, **conf}, notes)
        used.clear(), columns.clear(), fields.clear()

    # ---- rows with a date: transactions, or balances over time ----
    date_c = take("date", want=lambda c: c.is_date or not c.n)
    if date_c is None and date_cols:
        date_c = by_values("date", date_cols[0], 0.6, "values look like dates")
    if date_c is not None:
        numeric = lambda c: c.is_num or not c.n  # noqa: E731
        debit = take("debit", want=numeric)
        credit = take("credit", want=numeric)
        if (debit is None) != (credit is None):  # only one of the pair: not a money out / money in layout
            for f in ("debit", "credit"):
                if f in columns:
                    used.discard(columns.pop(f))
                    fields.pop(f)
            debit = credit = None
        balance = take("balance", want=numeric)
        amount = None if debit else take("amount", want=numeric)
        account = take("account", want=lambda c: not c.is_num and not c.is_date)
        long_balances = balance is not None and amount is None and debit is None and account is not None
        if long_balances and not any(c.j not in used and c.is_num for c in cols):
            opts, conf, notes = _order_hints(cols, date_c, [balance])
            return done("balances", 0.9, "it has a date, an account and a balance column", head, columns, opts,
                        {**fields, **conf}, notes)
        if amount is None and debit is None:
            if balance is not None and account is None and not [c for c in num_cols if c.j not in used]:
                # Date + Balance only: one account's balance over time.
                opts, conf, notes = _order_hints(cols, date_c, [balance])
                opts["account"] = _one_account(sh, bk, "cash")
                conf["options.account"] = _f(0.4, "no account column: every row goes to one account")
                return done("balances", 0.7, "it has a date and a balance column", head, columns, opts,
                            {**fields, **conf}, [*notes, "There is no account column, so every balance goes to one account. Check its name."])
            cand = [c for c in num_cols if c.j not in used]
            if cand:
                amount = by_values("amount", cand[0], 0.5, "the first column of numbers")
        if amount is not None or debit is not None:
            opts: dict = {"amount_mode": "debit_credit" if debit else "signed"}
            direction = None
            unsigned = amount is not None and all((_num(v) or 0) >= 0 for v in amount.values)
            if unsigned:  # amounts carry no sign of their own: a DR/CR or Withdrawal/Deposit column gives it
                direction = _find(cols, "direction", used, lambda c: c.is_text and c.words and c.words <= (iw._OUT_WORDS | iw._IN_WORDS))
                if direction is not None:
                    c, conf_d, reason = direction
                    used.add(c.j)
                    columns["direction"] = c.j
                    fields["direction"] = _f(conf_d, reason + ", with values like " + "/".join(sorted({_text(v) for v in c.values})[:2]))
                    opts["amount_mode"] = "direction"
            take("category", want=lambda c: not c.is_num)
            take("tags", want=lambda c: not c.is_num)
            take("payee", want=lambda c: not c.is_num and not c.is_date)
            take("memo", want=lambda c: not c.is_num)
            if "payee" not in columns:
                cand = max((c for c in text_cols if c.j not in used), key=lambda c: (c.distinct, c.avg_len), default=None)
                if cand is not None:
                    by_values("payee", cand, 0.5, "the text column with the most different values")
            o2, conf, notes = _order_hints(cols, date_c, [c for c in (amount, debit, credit, balance) if c is not None])
            opts.update(o2)
            if balance is not None:
                opts["balance_points"] = True
                conf["options.balance_points"] = _f(0.8, "the running balance is kept as the account's balance on each day")
            card = False
            if amount is not None and opts["amount_mode"] == "signed":
                nums = [x for x in (_num(v, opts.get("decimal", "auto")) for v in amount.values) if x]
                pos = sum(1 for x in nums if x > 0)
                if nums and pos >= 0.6 * len(nums):
                    payee_c = next((c for c in cols if c.j == columns.get("payee")), None)
                    pay_back = False
                    if payee_c is not None and pos < len(nums):
                        rows = [r for r in data if (_num(r[amount.j] if amount.j < len(r) else None, opts.get("decimal", "auto")) or 0) < 0]
                        pay_back = bool(rows) and all(_PAY_BACK.search(_text(r[payee_c.j] if payee_c.j < len(r) else "")) for r in rows)
                    named = bool(re.search(r"card|visa|amex|mastercard|discover|credit", f"{sh.title} {bk.name}", re.I))
                    card = pay_back or (named and pos >= 0.8 * len(nums))
                    if card:
                        opts["flip_sign"] = True
                        conf["options.flip_sign"] = _f(0.55, "spending is written as positive numbers here"
                                                       + (" and the only negative rows are payments or refunds" if pay_back else ""))
                        notes.append("Spending looks like it is written as positive numbers, so Coldbook turned the signs "
                                     "around (spending becomes money out). Check that in the preview.")
                    elif pos == len(nums) or ("category" in columns and pos >= 0.8 * len(nums)):
                        conf["options.flip_sign"] = _f(0.4, "almost every amount is positive")
                        notes.append("Almost every amount is positive. If these are spending, turn on \"Positive numbers "
                                     "are money out\".")
            if account is None:
                opts["account"] = _one_account(sh, bk, "credit" if card else "cash")
                conf["options.account"] = _f(0.4, "no account column: every row goes to one account")
                notes.append("There is no account column, so every row goes to one account. Check its name and type.")
            strong = fields["date"]["confidence"] > 0.9 and ("amount" not in fields or fields["amount"]["confidence"] > 0.7)
            reason = ("it has a date and money out / money in columns" if debit else "it has a date and an amount column")
            return done("transactions", 0.9 if strong else 0.6, reason, head, columns, opts, {**fields, **conf}, notes)
        used.clear(), columns.clear(), fields.clear()

    # ---- a list of accounts ----
    name_c = take("acct_name", "name", want=lambda c: not c.is_num and not c.is_date)
    if name_c is not None and not date_cols:
        take("type", want=lambda c: not c.is_num)
        take("institution", want=lambda c: not c.is_num)
        take("currency", want=lambda c: not c.is_num)
        bal = take("acct_balance", "balance", want=lambda c: c.is_num or not c.n)
        if "type" in columns or "institution" in columns or bal is not None:
            opts, conf, notes = _order_hints(cols, None, [bal] if bal else [])
            if "type" not in columns:
                notes.append("There is no type column: each account's type is guessed from its name (a name with "
                             "\"401k\" is Retirement, \"Visa\" is a credit card). Check them after importing.")
            return done("accounts", 0.8 if "type" in columns else 0.65, "it lists accounts by name", head, columns, opts,
                        {**fields, **conf}, notes)

    meta.update(confidence=0.5, reason="Coldbook couldn't tell what this sheet holds.")
    meta["notes"] = ["If it has data you want, pick what it is and match its columns by hand."]
    return skip, meta


def _one_account(sh: iw.Sheet, bk: iw.Book, default: str) -> dict:
    """A name for the single account a sheet without an account column belongs to: the sheet's own name when it
    says something, otherwise the file's."""
    name = sh.title if bk.kind == "xlsx" and not _GENERIC_SHEET.match(sh.title.strip()) else ""
    if not name:
        stem = re.sub(r"\.[A-Za-z]{3,4}$", "", bk.name)
        stem = re.sub(r"[_\-]+", " ", stem)
        stem = re.sub(r"\b(export|download|transactions?|history|activity|statement|\d{4,}|\d{1,2})\b", " ", stem, flags=re.I)
        name = re.sub(r"\s+", " ", stem).strip().title() or "Imported account"
    kind = iw.guess_type(name) or default
    return {"name": name[:80], "type": kind}


def fingerprint(bk: iw.Book, recipe: dict) -> str:
    """A hash of the sheet names and column headings, so the same kind of file is known the next time. Dates in
    a heading row (the months of a balance grid) are left out: next month's file has one more."""
    by_sheet = {m["sheet"]: m for m in recipe["sheets"]}
    parts = []
    for sh in bk.sheets:
        m = by_sheet.get(sh.title, {})
        head = m.get("header_row") or 0
        row = sh.grid[head - 1] if 0 < head <= sh.n_rows else next((r for r in sh.grid if r), [])
        cells = [_norm(v) for v in row if isinstance(v, str) and iw.parse_period(v) is None]
        parts.append(["" if bk.kind == "csv" else _norm(sh.title), [c for c in cells if c]])
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def guess(bk: iw.Book) -> dict:
    """{"recipe": the mapping, "sheets": per sheet what it was taken for, how sure, why, and notes}."""
    sheets, metas = [], []
    for sh in bk.sheets:
        try:
            m, meta = _sheet(sh, bk)
            iw.validate({"version": iw.VERSION, "sheets": [m]}, bk)
        except iw.RecipeError:
            m, meta = _sheet(iw.Sheet(sh.title, []), bk)
            meta.update(confidence=0.5, reason="Coldbook couldn't tell what this sheet holds.")
        sheets.append(m)
        metas.append(meta)
    _known_files(bk, sheets, metas)
    recipe = iw.validate({"version": iw.VERSION, "sheets": sheets}, bk)
    return {"recipe": recipe, "sheets": metas, "fingerprint": fingerprint(bk, recipe)}


# Bank exports whose layout is known: the guess is corrected where a generic reading gets it wrong.
_APPLE_CARD = ("transaction date", "clearing date", "description", "merchant", "category", "type", "amount (usd)")
_CITI_CARD = ("status", "date", "description", "debit", "credit")


def _heads(sh: iw.Sheet, m: dict) -> list[str]:
    h = m.get("header_row") or 0
    row = sh.grid[h - 1] if 0 < h <= sh.n_rows else []
    return [str(v).strip().casefold() if v is not None else "" for v in row]


def _known_files(bk: iw.Book, sheets: list[dict], metas: list[dict]) -> None:
    for sh, m, meta in zip(bk.sheets, sheets, metas):
        if not m.get("use"):
            continue
        heads = _heads(sh, m)
        if bk.kind == "ofx" and m["kind"] == "transactions" and heads[:7] == [h.casefold() for h in ofx.TX_HEAD]:
            m["columns"] = {"date": 0, "account": 1, "amount": 2, "payee": 3, "memo": 4, "id": 6}
            meta["reason"] = "a bank statement download (OFX): the bank's own ids keep a second import from adding rows twice"
        elif m["kind"] == "transactions" and all(h in heads for h in _APPLE_CARD):
            col = {h: heads.index(h) for h in _APPLE_CARD}
            m["columns"] = {"date": col["transaction date"], "amount": col["amount (usd)"], "payee": col["merchant"],
                            "memo": col["description"], "category": col["category"]}
            m["options"] = {**m.get("options", {}), "flip_sign": True, "amount_mode": "signed",
                            "account": {"name": "Apple Card", "type": "credit"}}
            meta["reason"] = "an Apple Card export: purchases are written as positive amounts there, so they're flipped"
            meta["notes"] = [n for n in meta.get("notes", []) if "no account column" not in n]
        elif m["kind"] == "transactions" and heads[:5] == list(_CITI_CARD):
            acct = dict(m.get("options", {}).get("account") or {})
            m["options"] = {**m.get("options", {}), "account": {**acct, "name": acct.get("name") or "Citi card", "type": "credit"}}
            meta["reason"] = "a Citi card export: money out and money in columns"

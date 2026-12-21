"""Bank statement files in OFX (and Quicken's QFX, which is OFX) for the import wizard.

Most US banks and card issuers offer "Download transactions" as OFX, QFX ("Quicken") or QBO ("QuickBooks"), all the
same format: version 1 is SGML (tags often left unclosed), version 2 is XML. Coldbook reads both with the standard
library, nothing executed, nothing fetched.

`to_grids` turns a file into two plain tables the import wizard reads like any spreadsheet:

- "Transactions": Date, Account, Amount, Payee, Memo, Type, ID. Amounts are already signed from the account's side
  (OFX writes a card purchase as a negative amount), so nothing is flipped. ID is the bank's own transaction id
  (FITID), prefixed with the account, so importing the same file, or an overlapping month, adds nothing twice.
- "Balances": Date, Account, Balance, from the statement's ending balance (LEDGERBAL).

The account is named after the bank and the last 4 digits of the account number (never the whole number), e.g.
"Chase checking ··1234": rename it, or point it at an account you already keep, in the wizard.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from app.services import region

EXTENSIONS = (".ofx", ".qfx", ".qbo")
TX_HEAD = ["Date", "Account", "Amount", "Payee", "Memo", "Type", "ID"]
BAL_HEAD = ["Date", "Account", "Balance"]


class OfxError(ValueError):
    """The file isn't an OFX statement Coldbook can read (the message is written for the person)."""


@dataclass
class Statement:
    bank: str
    kind: str  # checking | savings | credit card | money market | line of credit | brokerage | account
    last4: str
    currency: str
    txs: list[dict] = field(default_factory=list)
    balance: float | None = None
    balance_date: date | None = None

    @property
    def name(self) -> str:
        bank = self.bank or "Bank"
        return f"{bank} {self.kind}" + (f" ··{self.last4}" if self.last4 else "")


def looks_like(data: bytes) -> bool:
    head = data[:4096].lstrip().upper()
    return head.startswith(b"OFXHEADER") or b"<OFX>" in head or (head.startswith(b"<?XML") and b"<OFX" in data[:8192].upper())


def _text(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", "replace")


_ENTITIES = {"&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&apos;": "'", "&nbsp;": " "}


def _unescape(v: str) -> str:
    for k, x in _ENTITIES.items():
        v = v.replace(k, x)
    return re.sub(r"\s+", " ", v).strip()


def _blocks(body: str, tag: str) -> list[str]:
    """The text inside every <tag>…</tag> (aggregates are always closed, in SGML and XML alike)."""
    return re.findall(rf"<{tag}>(.*?)</{tag}>", body, flags=re.S | re.I)


def _val(block: str, tag: str) -> str:
    """A leaf element's value: `<TAG>value` up to the next tag (SGML leaves leaves unclosed; XML closes them)."""
    m = re.search(rf"<{tag}>([^<]*)", block, flags=re.I)
    return _unescape(m.group(1)) if m else ""


def _date(v: str) -> date | None:
    m = re.match(r"(\d{4})(\d{2})(\d{2})", v.strip())
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _amount(v: str) -> float | None:
    v = v.strip().replace(",", ".") if v.count(",") == 1 and "." not in v else v.strip().replace(",", "")
    try:
        return round(float(v), 2)
    except ValueError:
        return None


_KINDS = {"CHECKING": "checking", "SAVINGS": "savings", "MONEYMRKT": "money market", "CREDITLINE": "line of credit",
          "CD": "CD"}


def parse(data: bytes) -> list[Statement]:
    body = _text(data)
    if "<OFX" not in body.upper():
        raise OfxError("This doesn't look like an OFX, QFX or QBO file from a bank.")
    org = ""
    m = re.search(r"<FI>(.*?)</FI>", body, flags=re.S | re.I)
    if m:
        org = _val(m.group(1), "ORG")
    out: list[Statement] = []
    for wrap, acct_tag in (("STMTRS", "BANKACCTFROM"), ("CCSTMTRS", "CCACCTFROM"), ("INVSTMTRS", "INVACCTFROM")):
        for st in _blocks(body, wrap):
            acct = (_blocks(st, acct_tag) or [""])[0]
            number = re.sub(r"\D", "", _val(acct, "ACCTID")) or _val(acct, "ACCTID")
            if wrap == "STMTRS":
                kind = _KINDS.get(_val(acct, "ACCTTYPE").upper(), "account")
            else:
                kind = "credit card" if wrap == "CCSTMTRS" else "brokerage"
            s = Statement(bank=org[:40], kind=kind, last4=number[-4:], currency=_val(st, "CURDEF") or region.currency())
            for t in _blocks(st, "STMTTRN"):
                day = _date(_val(t, "DTPOSTED")) or _date(_val(t, "DTUSER"))
                amt = _amount(_val(t, "TRNAMT"))
                if day is None or amt is None:
                    continue
                name = _val(t, "NAME") or _val(t, "PAYEE") or _val(t, "MEMO")
                memo = _val(t, "MEMO")
                check = _val(t, "CHECKNUM")
                if check and not name:
                    name = f"Check {check}"
                s.txs.append({"date": day, "amount": amt, "payee": name[:120], "memo": "" if memo == name else memo[:300],
                              "type": _val(t, "TRNTYPE").lower()[:20], "fitid": _val(t, "FITID")[:80]})
            bal = (_blocks(st, "LEDGERBAL") or [""])[0]
            if bal:
                s.balance, s.balance_date = _amount(_val(bal, "BALAMT")), _date(_val(bal, "DTASOF"))
            out.append(s)
    if not out:
        raise OfxError("This OFX file has no bank or card statement in it.")
    if not any(s.txs for s in out):
        raise OfxError("This OFX file has no transactions in it. Download a date range that has some.")
    return out


def to_grids(data: bytes) -> list[tuple[str, list[list]]]:
    """[("Transactions", rows), ("Balances", rows)], the heading row first."""
    stmts = parse(data)
    names: dict[str, int] = {}
    txs, bals = [TX_HEAD], [BAL_HEAD]
    for s in stmts:
        name = s.name
        if name in names:  # two accounts of the same kind ending in the same digits
            names[name] += 1
            name = f"{name} ({names[name]})"
        else:
            names[name] = 1
        seen: dict[str, int] = {}
        for t in s.txs:
            ident = t["fitid"] or f"{t['date'].isoformat()}|{t['amount']:.2f}|{t['payee']}"
            n = seen.get(ident, 0)
            seen[ident] = n + 1
            ident = f"{s.kind}{s.last4}:{ident}" + (f"#{n}" if n else "")
            txs.append([t["date"], name, t["amount"], t["payee"], t["memo"], t["type"], ident])
        if s.balance is not None:
            # OFX writes what you owe on a card as a negative balance; the Accounts page keeps the amount owed.
            owed = s.kind in ("credit card", "line of credit")
            bal = -s.balance + 0.0 if owed else s.balance
            bals.append([s.balance_date or max(t["date"] for t in s.txs), name, bal])
    out = [("Transactions", txs)]
    if len(bals) > 1:
        out.append(("Balances", bals))
    return out

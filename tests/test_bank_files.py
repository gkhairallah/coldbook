"""Bank statement downloads (OFX / QFX / QBO) and known bank CSV exports through the import wizard: reading the
file, the guessed mapping, signs, balances, no second copy on a second import, and the Apple Card preset. Every file
is made up here."""
from datetime import date

import pytest
from sqlmodel import select

from app.models import BalancePoint, LedgerAccount, LedgerTx
from app.services import import_guess as ig
from app.services import import_wizard as iw
from app.services import ofx
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)
from tests.test_import_wizard import _import, _s, tmp_uploads  # noqa: F401

SGML = b"""OFXHEADER:100
DATA:OFXSGML
VERSION:102
SECURITY:NONE
ENCODING:USASCII
CHARSET:1252
COMPRESSION:NONE
OLDFILEUID:NONE
NEWFILEUID:NONE

<OFX>
<SIGNONMSGSRSV1><SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS><DTSERVER>20261201120000<LANGUAGE>ENG<FI><ORG>First Harbor Bank<FID>1234</FI></SONRS></SIGNONMSGSRSV1>
<BANKMSGSRSV1><STMTTRNRS><TRNUID>1<STATUS><CODE>0<SEVERITY>INFO</STATUS>
<STMTRS><CURDEF>USD<BANKACCTFROM><BANKID>000000000<ACCTID>000012345678<ACCTTYPE>CHECKING</BANKACCTFROM>
<BANKTRANLIST><DTSTART>20261101<DTEND>20261130
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261103120000[-8:PST]<TRNAMT>-54.10<FITID>202611030001<NAME>TRADER JOE&amp;S #552<MEMO>POS PURCHASE</STMTTRN>
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261115<TRNAMT>2500.00<FITID>202611150001<NAME>ACME LLC PAYROLL</STMTTRN>
<STMTTRN><TRNTYPE>CHECK<DTPOSTED>20261120<TRNAMT>-120.00<FITID>202611200001<CHECKNUM>1042</STMTTRN>
</BANKTRANLIST><LEDGERBAL><BALAMT>3325.90<DTASOF>20261130</LEDGERBAL></STMTRS></STMTTRNRS></BANKMSGSRSV1>
<CREDITCARDMSGSRSV1><CCSTMTTRNRS><TRNUID>2<STATUS><CODE>0<SEVERITY>INFO</STATUS>
<CCSTMTRS><CURDEF>USD<CCACCTFROM><ACCTID>4111111111119999</CCACCTFROM>
<BANKTRANLIST><DTSTART>20261101<DTEND>20261130
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261105<TRNAMT>-42.10<FITID>cc1<NAME>BOOKSHOP</STMTTRN>
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261125<TRNAMT>300.00<FITID>cc2<NAME>PAYMENT THANK YOU</STMTTRN>
</BANKTRANLIST><LEDGERBAL><BALAMT>-210.50<DTASOF>20261130</LEDGERBAL></CCSTMTRS></CCSTMTTRNRS></CREDITCARDMSGSRSV1>
</OFX>
"""

XML = b"""<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<?OFX OFXHEADER="200" VERSION="220" SECURITY="NONE" OLDFILEUID="NONE" NEWFILEUID="NONE"?>
<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><CURDEF>USD</CURDEF>
<BANKACCTFROM><BANKID>1</BANKID><ACCTID>9876543210</ACCTID><ACCTTYPE>SAVINGS</ACCTTYPE></BANKACCTFROM>
<BANKTRANLIST><STMTTRN><TRNTYPE>INT</TRNTYPE><DTPOSTED>20261130</DTPOSTED><TRNAMT>4.12</TRNAMT><FITID>s1</FITID>
<NAME>Interest Paid</NAME></STMTTRN></BANKTRANLIST>
<LEDGERBAL><BALAMT>10004.12</BALAMT><DTASOF>20261130</DTASOF></LEDGERBAL></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>
"""

APPLE = (b"Transaction Date,Clearing Date,Description,Merchant,Category,Type,Amount (USD),Purchased By\n"
         b"11/28/2026,11/29/2026,\"BLUE BOTTLE COFFEE OAKLAND CA\",Blue Bottle Coffee,Restaurants,Purchase,6.50,Jane Doe\n"
         b"11/25/2026,11/25/2026,ACH DEPOSIT INTERNET TRANSFER,Ach Deposit Internet Transfer,Payment,Payment,-250.00,Jane Doe\n")


def test_parse_sgml_and_xml():
    a, b = ofx.parse(SGML)
    assert (a.name, a.balance, len(a.txs)) == ("First Harbor Bank checking ··5678", 3325.9, 3)
    assert a.txs[0]["payee"] == "TRADER JOE&S #552" and a.txs[0]["memo"] == "POS PURCHASE"
    assert a.txs[0]["date"] == date(2026, 11, 3) and a.txs[2]["payee"] == "Check 1042"
    assert (b.kind, b.last4, b.txs[0]["amount"]) == ("credit card", "9999", -42.1)
    (x,) = ofx.parse(XML)
    assert (x.kind, x.last4, x.txs[0]["amount"], x.balance) == ("savings", "3210", 4.12, 10004.12)
    assert "12345678" not in repr(ofx.to_grids(SGML))  # only the last 4 digits of an account number


def test_not_ofx():
    with pytest.raises(ofx.OfxError):
        ofx.parse(b"<html>hello</html>")
    with pytest.raises(iw.WorkbookError):
        iw.read_book(b"hello", "x.ofx")


def test_ofx_import_once_with_balances(client):  # noqa: F811
    d, r = _import(client, SGML, "statement.qfx")
    assert d["kind"] == "ofx" and [s["name"] for s in d["sheets"]] == ["Transactions", "Balances"]
    accts = {a.name: a for a in _s().exec(select(LedgerAccount)).all()}
    chk, card = accts["First Harbor Bank checking ··5678"], accts["First Harbor Bank credit card ··9999"]
    assert (chk.category, card.category) == ("cash", "credit")
    with _s() as s:
        rows = {t.payee: t for t in s.exec(select(LedgerTx)).all()}
        assert rows["TRADER JOE&S #552"].amount == -54.1 and rows["BOOKSHOP"].amount == -42.1
        assert rows["PAYMENT THANK YOU"].amount == 300.0 and rows["ACME LLC PAYROLL"].amount == 2500.0
        pts = {p.account_id: p.balance for p in s.exec(select(BalancePoint)).all()}
        assert pts[chk.id] == 3325.9 and pts[card.id] == 210.5  # what you owe on the card
        n = len(s.exec(select(LedgerTx)).all())
    _import(client, SGML, "statement-again.qfx")  # the same month again: nothing twice
    with _s() as s:
        assert len(s.exec(select(LedgerTx)).all()) == n


def test_apple_card_preset():
    bk = iw.read_book(APPLE, "Apple Card Transactions - November 2026.csv")
    g = ig.guess(bk)
    m = g["recipe"]["sheets"][0]
    assert m["options"]["flip_sign"] is True and m["options"]["account"] == {"name": "Apple Card", "type": "credit"}
    assert m["columns"]["payee"] == 3 and "Apple Card" in g["sheets"][0]["reason"]


def test_apple_card_import(client):  # noqa: F811
    _import(client, APPLE, "Apple Card Transactions - November 2026.csv")
    with _s() as s:
        rows = {t.payee: t.amount for t in s.exec(select(LedgerTx)).all()}
    assert rows["Blue Bottle Coffee"] == -6.5 and rows["Ach Deposit Internet Transfer"] == 250.0


def test_file_account_goes_to_an_account_you_pick_and_is_remembered(client):  # noqa: F811
    from tests.test_import_wizard import B, _inspect

    r = client.post("/api/book/accounts", json={"name": "My savings", "category": "cash", "balance": 0,
                                                "opening_date": "2026-01-01"}, headers=H)
    mine = r.json()["id"]
    d = _inspect(client, XML, "savings.ofx")
    body = {"token": d["token"], "recipe": d["guess"]["recipe"]}
    p = client.post(f"{B}/preview", json=body, headers=H).json()
    fa = p["file_accounts"]
    assert len(fa) == 1 and fa[0]["how"] == "new" and fa[0]["name"].endswith("··3210")
    assert mine in [t["id"] for t in p["targets"]]
    key = fa[0]["key"]
    p = client.post(f"{B}/preview", json={**body, "accounts": {key: mine}}, headers=H).json()
    cnt = lambda rep, key: next(x for x in rep["sheets"] if x["key"] == key)["new"]  # noqa: E731
    assert p["file_accounts"][0]["account_id"] == mine and cnt(p, "accounts") == 0
    r = client.post(f"{B}/run", json={**body, "accounts": {key: mine}}, headers=H)
    assert r.status_code == 200, r.text
    with _s() as s:
        assert not s.exec(select(LedgerAccount).where(LedgerAccount.name.endswith("3210"))).all()
        rows = s.exec(select(LedgerTx).where(LedgerTx.account_id == mine)).all()
        assert [t.amount for t in rows] == [4.12]
        assert s.exec(select(BalancePoint).where(BalancePoint.account_id == mine)).one().balance == 10004.12
    m = client.get(f"{B}/account-matches", headers=H).json()["matches"]
    assert m == [{"key": key, "account_id": mine, "account": "My savings"}]
    # The next download of the same account goes there by itself, and nothing is added twice.
    d2 = _inspect(client, XML, "savings.ofx")
    p2 = client.post(f"{B}/preview", json={"token": d2["token"], "recipe": d2["guess"]["recipe"]}, headers=H).json()
    assert p2["file_accounts"][0]["how"] == "remembered" and p2["file_accounts"][0]["account_id"] == mine
    assert cnt(p2, "transactions") == 0 and p2["nothing_to_do"]
    # Reset: it asks again.
    assert client.delete(f"{B}/account-matches", params={"key": key}, headers=H).json()["matches"] == []
    p3 = client.post(f"{B}/preview", json={"token": d2["token"], "recipe": d2["guess"]["recipe"]}, headers=H).json()
    assert p3["file_accounts"][0]["how"] == "new"

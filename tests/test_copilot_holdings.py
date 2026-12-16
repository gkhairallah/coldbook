"""Copilot Money holdings: positions mirrored under the brokerage account (locked, the balance still Copilot's),
their daily history, removal when Copilot no longer lists them, and Performance's funds and stocks. Every document
is made up."""
from datetime import date, datetime, timedelta, timezone

from sqlmodel import select

from app.models import Holding, HoldingDay, LedgerAccount, Snapshot
from app.plugins.copilot_money import holdings as cph
from app.plugins.copilot_money import transactions as cptx
from app.plugins.copilot_money.reader import FsDoc
from app.services import ledger as book
from app.services import performance as perf
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)
from tests.test_copilot_transactions import ACCTS, _s, _sync, _turn_on, docs, write_cache

TODAY = date.today()


def _ms(d: date) -> str:
    return str(int(datetime(d.year, d.month, d.day, 5, tzinfo=timezone.utc).timestamp() * 1000))


def _hist(start_price: float, end_price: float, qty: float, days: int = 40) -> dict:
    out = {}
    for k in range(days, -2, -1):  # one day in the future too: never written
        d = TODAY - timedelta(days=k)
        p = start_price + (end_price - start_price) * (days - k) / days
        out.setdefault(d.strftime("%Y-%m"), {})[_ms(d)] = {"price": round(p, 4), "quantity": qty}
    return out


SECS = {"s-vti": {"security_id": "s-vti", "ticker_symbol": "VTI", "name": "Total Stock Market ETF", "type": "etf",
                  "current_price": 300.0, "is_cash_equivalent": False},
        "s-bnd": {"security_id": "s-bnd", "ticker_symbol": "BND", "name": "Total Bond ETF", "type": "etf",
                  "current_price": 70.0, "is_cash_equivalent": False},
        "s-cash": {"security_id": "s-cash", "ticker_symbol": None, "name": "Cash", "type": "cash",
                   "current_price": 1.0, "is_cash_equivalent": True}}
HOLD = [{"security_id": "s-vti", "quantity": 200.0, "institution_price": 300.0, "institution_value": 60000.0,
         "cost_basis": 45000.0, "institution_price_as_of": TODAY.isoformat()},
        {"security_id": "s-bnd", "quantity": 400.0, "institution_price": 70.0, "institution_value": 28000.0,
         "cost_basis": None},
        {"security_id": "s-cash", "quantity": 9000.0, "institution_price": 1.0, "institution_value": 9000.0}]


def entries(hold=HOLD, with_history=True):
    accts = {**ACCTS, "a2": (ACCTS["a2"][0], {**ACCTS["a2"][1], "holdings": hold})}
    out = docs(accts=accts)
    out += [(f"securities/{sid}", f) for sid, f in SECS.items()]
    if with_history:
        for sid, (p0, p1, q) in (("s-vti", (270.0, 300.0, 200.0)), ("s-bnd", (72.0, 70.0, 400.0))):
            for month, h in _hist(p0, p1, q).items():
                out.append((f"items/i2/accounts/a2/holdings_history/{sid}/history/{month}", {"history": h, "id": "x"}))
    return out


def _mirror(s) -> LedgerAccount:
    return s.exec(select(LedgerAccount).where(LedgerAccount.source == "copilot", LedgerAccount.source_ref == "a2")).one()


def test_positions_are_mirrored_locked_and_the_balance_stays_copilots(client, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("COPILOT_DATA_DIR", str(tmp_path))
    root = write_cache(tmp_path, entries())
    with _s() as s:
        _turn_on(s)
        _sync(s, root)
        a = _mirror(s)
        hs = {h.symbol: h for h in s.exec(select(Holding).where(Holding.account_id == a.id)).all()}
        assert set(hs) == {"VTI", "BND", "Cash"}
        assert hs["VTI"].quantity == 200 and hs["VTI"].price == 300 and hs["VTI"].cost_basis == 45000
        assert hs["BND"].cost_basis is None and all(book.is_locked(h) for h in hs.values())
        v = book.account_view(s, a, detail=True)
        assert v["value"] == 100000.0  # Copilot's balance, not holdings + cash on top
        assert v["holdings_value"] == 97000.0 and v["cash"] == 3000.0
        assert book.balance_on(s, a, TODAY) == 100000.0
        days = s.exec(select(HoldingDay).where(HoldingDay.account_id == a.id)).all()
        assert {d.source_ref for d in days} == {"s-vti", "s-bnd"}
        assert max(d.day for d in days) <= TODAY  # a future day is never written
        rep = cptx.report(s)
        assert rep["holdings"] == 3 and rep["holding_accounts"] == 1
    r = client.delete(f"/api/book/holdings/{hs['VTI'].id}", headers=H)
    assert r.status_code == 423  # locked: never deleted by hand


def test_a_sold_holding_goes_with_its_history(client, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("COPILOT_DATA_DIR", str(tmp_path))
    root = write_cache(tmp_path, entries())
    with _s() as s:
        _turn_on(s)
        _sync(s, root)
        write_cache(tmp_path, entries(hold=[HOLD[0]]))
        _sync(s, root)
        a = _mirror(s)
        assert [h.symbol for h in s.exec(select(Holding).where(Holding.account_id == a.id)).all()] == ["VTI"]
        assert {d.source_ref for d in s.exec(select(HoldingDay).where(HoldingDay.account_id == a.id)).all()} == {"s-vti"}
        cptx.set_on(s, False)
        s.commit()
        assert not s.exec(select(Holding)).all() and not s.exec(select(HoldingDay)).all()


def test_positions_add_up_a_security_listed_twice():
    secs = cph.securities([FsDoc(f"securities/{k}", v, None) for k, v in SECS.items()])
    rows = cph.positions({"holdings": [HOLD[0], {**HOLD[0], "quantity": 10.0, "cost_basis": 2000.0}, {"bad": 1}]}, secs)
    assert len(rows) == 1 and rows[0]["quantity"] == 210 and rows[0]["cost_basis"] == 47000


def test_performance_lists_each_fund_by_its_price_move(client, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("COPILOT_DATA_DIR", str(tmp_path))
    root = write_cache(tmp_path, entries())
    with _s() as s:
        _turn_on(s)
        _sync(s, root)
        for k in (40, 0):  # two snapshot days so Performance has a period to compare
            s.add(Snapshot(day=TODAY - timedelta(days=k), kind="copilot", ref="copilot:a2", label="Brokerage",
                           category="investment", value_usd=100000.0))
        s.commit()
        out = perf.performance(s, "all", "1M")
        funds = {f["symbol"]: f for f in out["detail"]["funds"]}
        assert set(funds) == {"VTI", "BND"}
        vti, bnd = funds["VTI"], funds["BND"]
        assert vti["status"] == "held" and vti["change_usd"] > 0 and bnd["change_usd"] < 0
        assert abs(vti["change_usd"] - 200 * (300 - vti["price_then"])) < 0.01
        assert out["detail"]["funds"][0]["symbol"] == "VTI"  # biggest gain first
        perf.set_left_out(s, "copilot:a2", True)
        s.commit()
        assert perf.performance(s, "all", "1M")["detail"]["funds"] == []

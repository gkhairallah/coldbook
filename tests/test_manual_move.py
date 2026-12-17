"""Accounts kept in Settings → Net worth → Manual accounts move to the Accounts page (0.10.1): balances and their
history, loans, the reminder, the counted switch, ownership, Performance history and a "left out" there. Net worth
must not change. Every name and number is made up."""
import json
from datetime import date, timedelta

from sqlmodel import select

from app.models import BalancePoint, LedgerAccount, ManualAccount, ManualBalance, Setting, Snapshot
from app.services import ledger as book
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)
from tests.test_import_wizard import _s

TODAY = date.today()


def _seed():
    with _s() as s:
        p = ManualAccount(name="State Pension (estimated value)", category="retirement", balance=187_400.0,
                          as_of=TODAY - timedelta(days=41), remind_days=90, notes="From the annual statement")
        loan = ManualAccount(name="Family loan to Jane Doe", category="loan", balance=12_000.0,
                             as_of=TODAY - timedelta(days=10), remind_days=0, counted=True)
        s.add(p)
        s.add(loan)
        s.flush()
        for k, v in ((3, 180_000.0), (2, 183_500.0), (1, 187_400.0)):
            s.add(ManualBalance(account_id=p.id, balance=v, as_of=TODAY - timedelta(days=41 + 91 * (k - 1))))
        s.add(ManualBalance(account_id=loan.id, balance=12_000.0, as_of=loan.as_of))
        s.add(Snapshot(day=TODAY - timedelta(days=50), kind="manual", ref=f"manual:{p.id}", label=p.name,
                       category="retirement", asset="USD", value_usd=183_500.0))
        s.add(Setting(key=f"own:acct:manual:{p.id}", value=json.dumps({"include": True, "business": None})))
        s.add(Setting(key="perf:left_out", value=json.dumps([f"manual:{loan.id}", "property:9"])))
        s.commit()
        return p.id, loan.id


def test_manual_accounts_move_with_history_and_same_net_worth(client):  # noqa: F811
    pid, lid = _seed()
    before = client.get("/api/networth", headers=H).json()["net_worth_usd"]
    with _s() as s:
        assert book.move_manual_accounts(s) == 2
        assert book.move_manual_accounts(s) == 0  # nothing left to move
        assert not s.exec(select(ManualAccount)).all() and not s.exec(select(ManualBalance)).all()
        pen = s.exec(select(LedgerAccount).where(LedgerAccount.name == "State Pension (estimated value)")).one()
        loan = s.exec(select(LedgerAccount).where(LedgerAccount.name == "Family loan to Jane Doe")).one()
        assert (pen.category, pen.remind_days, pen.notes, pen.source) == ("retirement", 90, "From the annual statement", "manual")
        pts = s.exec(select(BalancePoint).where(BalancePoint.account_id == pen.id).order_by(BalancePoint.date)).all()
        assert [p.balance for p in pts] == [180_000.0, 183_500.0, 187_400.0]
        assert pen.opening_date == pts[0].date
        v = book.account_view(s, pen)
        assert v["balance"] == 187_400.0 and v["in_net_worth"] and not v["update_due"]
        lv = book.account_view(s, loan)
        assert lv["balance"] == 12_000.0 and lv["value"] == -12_000.0
        snap = s.exec(select(Snapshot).where(Snapshot.day == TODAY - timedelta(days=50))).one()
        assert (snap.kind, snap.ref) == ("ledger", f"{book.REF}{pen.id}")
        assert s.get(Setting, f"own:acct:manual:{pid}") is None
        assert s.get(Setting, f"own:acct:{book.REF}{pen.id}") is not None
        assert json.loads(s.get(Setting, "perf:left_out").value) == [f"{book.REF}{loan.id}", "property:9"]
    after = client.get("/api/networth", headers=H).json()
    assert after["net_worth_usd"] == before
    assert after["manual"] == []


def test_balance_reminder_on_the_accounts_page(client):  # noqa: F811
    r = client.post("/api/book/accounts", json={"name": "Health Savings Account", "category": "cash", "balance": 9860,
                                                "opening_date": (TODAY - timedelta(days=100)).isoformat(),
                                                "remind_days": 90}, headers=H)
    assert r.status_code in (200, 201), r.text
    a = r.json()
    assert a["remind_days"] == 90 and a["update_due"]
    nw = client.get("/api/networth", headers=H).json()
    assert [x["name"] for x in nw["due_update"]] == ["Health Savings Account"]
    r = client.post(f"/api/book/accounts/{a['id']}/balances", json={"balance": 10100}, headers=H)
    assert r.status_code in (200, 201), r.text
    assert not client.get(f"/api/book/accounts/{a['id']}", headers=H).json()["update_due"]
    assert client.get("/api/networth", headers=H).json()["due_update"] == []
    r = client.put(f"/api/book/accounts/{a['id']}", json={"remind_days": 0}, headers=H)
    assert r.json()["remind_days"] == 0
    assert client.put(f"/api/book/accounts/{a['id']}", json={"remind_days": -3}, headers=H).status_code == 422

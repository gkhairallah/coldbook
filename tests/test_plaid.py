"""Plaid plugin: keys stay write-only, Hosted Link (new login and repair), accounts and balances, transactions
(sign, categories, pending → posted, changes keep your edits, removals), the Trial counter, unlinking. Plaid itself
is a fake here; every name and number is made up."""
import json
from datetime import date, timedelta

import httpx
import pytest
from sqlmodel import select

from app.models import BalancePoint, Category, LedgerAccount, LedgerTx
from app.plugins.plaid import service as plaid
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)
from tests.test_import_wizard import _s

CID, SECRET = "a1b2c3d4e5f6a7b8c9d0e1f2", "0123456789abcdef0123456789abcd"
TODAY = date.today()
D = lambda n: (TODAY - timedelta(days=n)).isoformat()  # noqa: E731


class FakePlaid:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.finished = False
        self.balances = {"chk": 1500.0, "cc": 220.0, "k": 50000.0}
        self.pages: list[dict] = [{
            "added": [
                {"transaction_id": "t1", "account_id": "chk", "amount": 54.10, "date": D(10), "name": "TRADER JOES",
                 "merchant_name": "Trader Joe's", "pending": False,
                 "personal_finance_category": {"primary": "FOOD_AND_DRINK", "detailed": "FOOD_AND_DRINK_GROCERIES"}},
                {"transaction_id": "t2", "account_id": "chk", "amount": -2500.0, "date": D(8), "name": "ACME LLC PAYROLL",
                 "pending": False, "personal_finance_category": {"primary": "INCOME", "detailed": "INCOME_WAGES"}},
                {"transaction_id": "p3", "account_id": "cc", "amount": 30.0, "date": D(1), "name": "BOOKSHOP",
                 "pending": True, "personal_finance_category": {"primary": "GENERAL_MERCHANDISE"}},
            ],
            "modified": [], "removed": [], "next_cursor": "c1", "has_more": False}]
        self.error: dict | None = None

    def __call__(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert body["client_id"] == CID and body["secret"] == SECRET
        path = req.url.path
        self.calls.append((path, body))
        if self.error and path in ("/accounts/get", "/transactions/sync"):
            return httpx.Response(400, json=self.error)
        if path == "/link/token/create":
            return httpx.Response(200, json={"link_token": "link-sandbox-x", "hosted_link_url": "https://hosted.plaid.com/l/x"})
        if path == "/link/token/get":
            sess = {"link_session_id": "s", "started_at": "2026-12-17T10:00:00Z"}
            if self.finished:
                sess["finished_at"] = "2026-12-17T10:01:00Z"
                sess["results"] = {"item_add_results": [{"public_token": "public-sandbox-1",
                                                         "institution": {"name": "First Harbor Bank", "institution_id": "ins_1"}}]}
            return httpx.Response(200, json={"link_sessions": [sess]})
        if path == "/item/public_token/exchange":
            return httpx.Response(200, json={"access_token": "access-sandbox-secret-token", "item_id": "itemA1"})
        if path == "/accounts/get":
            accts = [
                {"account_id": "chk", "name": "Everyday Checking", "mask": "1234", "type": "depository", "subtype": "checking",
                 "balances": {"current": self.balances["chk"], "iso_currency_code": "USD"}},
                {"account_id": "cc", "name": "Rewards Card", "mask": "9999", "type": "credit", "subtype": "credit card",
                 "balances": {"current": self.balances["cc"], "iso_currency_code": "USD"}},
                {"account_id": "k", "name": "Acme LLC 401(k)", "mask": "0001", "type": "investment", "subtype": "401k",
                 "balances": {"current": self.balances["k"], "iso_currency_code": "USD"}},
            ]
            return httpx.Response(200, json={"accounts": accts, "item": {"item_id": "itemA1", "institution_name": "First Harbor Bank"}})
        if path == "/transactions/sync":
            page = self.pages.pop(0) if self.pages else {"added": [], "modified": [], "removed": [],
                                                          "next_cursor": body.get("cursor"), "has_more": False}
            return httpx.Response(200, json=page)
        if path in ("/item/remove", "/transactions/refresh"):
            return httpx.Response(200, json={"request_id": "r"})
        return httpx.Response(404, json={"error_code": "NOT_FOUND"})


@pytest.fixture()
def fake(monkeypatch):
    f = FakePlaid()
    monkeypatch.setattr(plaid, "_transport", httpx.MockTransport(f))
    return f


def _on(client):  # noqa: F811
    r = client.put("/api/plugins/plaid", json={"enabled": True, "acknowledged": True}, headers=H)
    assert r.status_code == 200, r.text
    r = client.put("/api/settings/plaid", json={"client_id": CID, "secret": SECRET, "env": "sandbox"}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def _link(client, fake):  # noqa: F811
    r = client.post("/api/plaid/link", json={}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["url"].startswith("https://hosted.plaid.com/")
    assert client.post("/api/plaid/link/check", headers=H).json()["state"] == "waiting"
    fake.finished = True
    r = client.post("/api/plaid/link/check", headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def test_off_until_turned_on_and_keys_are_write_only(client, fake, fake_keychain):  # noqa: F811
    assert client.post("/api/plaid/link", json={}, headers=H).status_code == 409
    st = _on(client)
    assert st["keys_saved"] and st["env"] == "sandbox"
    assert CID not in json.dumps(st) and SECRET not in json.dumps(st)
    assert fake_keychain.items[plaid.CLIENT_ITEM] == CID
    bad = client.put("/api/settings/plaid", json={"secret": "not a secret"}, headers=H)
    assert bad.status_code == 422
    assert client.put("/api/settings/plaid", json={"env": "elsewhere"}, headers=H).status_code == 422


def test_link_brings_accounts_balances_and_transactions(client, fake, fake_keychain):  # noqa: F811
    _on(client)
    out = _link(client, fake)
    assert out["state"] == "done" and out["items"][0]["institution"] == "First Harbor Bank"
    create = next(b for p, b in fake.calls if p == "/link/token/create")
    assert create["products"] == ["transactions"] and create["transactions"]["days_requested"] == 730
    assert "hosted_link" in create and "access_token" not in create
    assert fake_keychain.items[plaid.ACCESS_PREFIX + "itemA1"] == "access-sandbox-secret-token"
    st = client.get("/api/plaid", headers=H).json()
    assert "access-sandbox" not in json.dumps(st)
    assert st["created"] == {"production": 0, "sandbox": 1}
    with _s() as s:
        accts = {a.source_ref: a for a in s.exec(select(LedgerAccount).where(LedgerAccount.source == "plaid")).all()}
        assert {k: a.category for k, a in accts.items()} == {"chk": "cash", "cc": "credit", "k": "retirement"}
        assert accts["chk"].name == "Everyday Checking ··1234" and accts["chk"].institution == "First Harbor Bank"
        rows = {t.source_ref: t for t in s.exec(select(LedgerTx).where(LedgerTx.source == "plaid")).all()}
        assert rows["t1"].amount == -54.10 and rows["t1"].payee == "Trader Joe's"
        assert s.get(Category, rows["t1"].category_id).name == "Groceries"
        assert rows["t2"].amount == 2500.0 and s.get(Category, rows["t2"].category_id).name == "Salary"
        assert rows["t2"].type == "income"
        assert rows["p3"].pending and rows["p3"].amount == -30.0
        bp = s.exec(select(BalancePoint).where(BalancePoint.account_id == accts["chk"].id)).one()
        assert (bp.date, bp.balance, bp.source) == (TODAY, 1500.0, "plaid")
        # The starting balance makes the transactions add up to the bank's balance.
        assert accts["chk"].opening_balance == pytest.approx(1500.0 - (2500.0 - 54.10))
        assert accts["chk"].opening_date == TODAY - timedelta(days=10)
        assert accts["cc"].opening_balance == pytest.approx(220.0 - 30.0)  # owed before the purchase
    # They are hand-editable, not locked.
    view = client.get("/api/book/accounts", headers=H).json()
    plaid_rows = [a for g in view["groups"] for a in g["accounts"] if a["source"] == "plaid"]
    assert len(plaid_rows) == 3 and all(a["in_net_worth"] for a in plaid_rows)
    assert plaid_rows and not any(a["locked"] for a in plaid_rows)
    assert {a["source_label"] for a in plaid_rows} == {"Plaid"}


def test_resync_keeps_edits_moves_pending_and_removes(client, fake):  # noqa: F811
    _on(client)
    _link(client, fake)
    with _s() as s:
        other = s.exec(select(Category).where(Category.name == "Shopping")).one().id
        for ref in ("t1", "p3"):
            t = s.exec(select(LedgerTx).where(LedgerTx.source_ref == ref)).one()
            t.category_id, t.payee, t.memo = other, "My own name", "mine"
            s.add(t)
        s.commit()
    fake.pages = [{"added": [{"transaction_id": "t3", "pending_transaction_id": "p3", "account_id": "cc", "amount": 31.5,
                              "date": D(0), "name": "BOOKSHOP", "pending": False}],
                   "modified": [{"transaction_id": "t1", "account_id": "chk", "amount": 55.0, "date": D(9),
                                 "name": "TRADER JOES", "pending": False}],
                   "removed": [{"transaction_id": "t2", "account_id": "chk"}, {"transaction_id": "p3", "account_id": "cc"}],
                   "next_cursor": "c2", "has_more": False}]
    fake.balances["cc"] = 251.5
    r = client.post("/api/plaid/sync", headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["result"] == {"items": 1, "new": 0, "changed": 2, "removed": 1, "errors": {}}
    assert next(b for p, b in reversed(fake.calls) if p == "/transactions/sync")["cursor"] == "c1"
    with _s() as s:
        rows = {t.source_ref: t for t in s.exec(select(LedgerTx).where(LedgerTx.source == "plaid")).all()}
        assert set(rows) == {"t1", "t3"}
        assert (rows["t1"].amount, rows["t1"].date, rows["t1"].payee, rows["t1"].memo) == \
            (-55.0, TODAY - timedelta(days=9), "My own name", "mine")
        assert rows["t1"].category_id == other
        assert (rows["t3"].pending, rows["t3"].amount, rows["t3"].category_id) == (False, -31.5, other)


def test_deleted_account_stays_deleted(client, fake):  # noqa: F811
    _on(client)
    _link(client, fake)
    with _s() as s:
        aid = s.exec(select(LedgerAccount).where(LedgerAccount.source_ref == "k")).one().id
    r = client.delete(f"/api/book/accounts/{aid}", params={"confirm": "Acme LLC 401(k) ··0001"}, headers=H)
    assert r.status_code in (200, 204), r.text
    client.post("/api/plaid/sync", headers=H)
    with _s() as s:
        assert s.exec(select(LedgerAccount).where(LedgerAccount.source_ref == "k")).first() is None


def test_sign_in_again_is_a_repair_not_a_new_login(client, fake):  # noqa: F811
    _on(client)
    _link(client, fake)
    fake.error = {"error_type": "ITEM_ERROR", "error_code": "ITEM_LOGIN_REQUIRED", "error_message": "login required"}
    r = client.post("/api/plaid/sync", headers=H).json()
    assert "First Harbor Bank" in r["result"]["errors"]
    item = r["status"]["items"][0]
    assert item["status"] == "login_required" and "Reconnect" in item["error"]
    fake.error, fake.finished = None, False
    r = client.post("/api/plaid/link", json={"item_id": "itemA1"}, headers=H)
    assert r.status_code == 200 and r.json()["repair"]
    create = [b for p, b in fake.calls if p == "/link/token/create"][-1]
    assert create["access_token"] == "access-sandbox-secret-token" and "products" not in create
    fake.finished = True
    out = client.post("/api/plaid/link/check", headers=H).json()
    assert out["state"] == "done" and out["repair"]
    assert out["status"]["items"][0]["status"] == "ok"
    assert out["status"]["created"]["sandbox"] == 1  # no new slot
    assert sum(1 for p, _ in fake.calls if p == "/item/public_token/exchange") == 1


def test_unlink_keeps_accounts_by_hand_and_forgets_the_token(client, fake, fake_keychain):  # noqa: F811
    _on(client)
    _link(client, fake)
    r = client.delete("/api/plaid/items/itemA1", params={"keep": "true"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["status"]["items"] == [] and r.json()["status"]["created"]["sandbox"] == 1
    assert plaid.ACCESS_PREFIX + "itemA1" not in fake_keychain.items
    assert any(p == "/item/remove" for p, _ in fake.calls)
    with _s() as s:
        assert not s.exec(select(LedgerAccount).where(LedgerAccount.source == "plaid")).all()
        assert len(s.exec(select(LedgerAccount).where(LedgerAccount.source == "manual")).all()) == 3
        assert not s.exec(select(LedgerTx).where(LedgerTx.source == "plaid")).all()


def test_automatic_sync_waits_between_calls(client, fake):  # noqa: F811
    _on(client)
    _link(client, fake)
    with _s() as s:
        assert plaid.sync_all(s) is not None  # first automatic run
        assert plaid.sync_all(s) is None  # too soon
        assert plaid.sync_all(s, force=True) is not None  # Sync now


def test_reset_knows_every_plaid_key_and_demo_blocks_it(client, fake):  # noqa: F811
    from app import demo
    from app.api.data import keychain_items

    _on(client)
    _link(client, fake)
    names = keychain_items()
    assert {plaid.CLIENT_ITEM, plaid.SECRET_ITEM, plaid.ACCESS_PREFIX + "itemA1"} <= set(names)
    assert any(rx.match("/api/plaid/link") and (m is None or "POST" in m) for m, rx, _ in demo.BLOCKED)

"""Budgets (app/services/budgets.py, /api/budgets, /api/book/budgets): budgets valid from a month on, what counts
against them, roll-ups to the top-level category, rollover, pace and the API's rules."""
from datetime import date

from sqlmodel import select

from app.models import Budget, Category
from app.services import budgets as bd
from app.services import ledger as book
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)
from tests.test_spending import _acct, _cats, _session, _tx

TODAY = date(2026, 6, 15)  # half of June gone (15 of 30 days)
JUNE, MAY = date(2026, 6, 1), date(2026, 5, 1)


def _line(view, name):
    for r in view["budgets"]:
        if r["name"] == name:
            return r
        for k in r["children"]:
            if k["name"] == name:
                return k
    raise KeyError(name)


def test_budget_spent_left_and_pace(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        bd.set_budget(s, c["Food"], 600, start=MAY)
        _tx(s, a, date(2026, 6, 2), -250, c["Food/Groceries"])
        _tx(s, a, date(2026, 6, 10), -150, c["Food"])
        _tx(s, a, date(2026, 6, 11), 20, c["Food/Groceries"])  # a refund nets against it
        _tx(s, a, date(2026, 6, 12), -1000, c["Transfers"]) if "Transfers" in c else None
        _tx(s, a, date(2026, 5, 20), -500, c["Food/Groceries"])
        v = bd.month_view(s, JUNE, today=TODAY)
        food = _line(v, "Food")
        assert food["budget"] == 600 and food["spent"] == 380 and food["left"] == 220
        assert food["pace"] == "ahead"  # 380 > 600 * 15/30
        assert food["history"][-1] == {"month": "2026-05", "spent": 500.0, "budget": 600.0}
        assert v["totals"]["budget"] == 600 and v["totals"]["spent"] == 380
        assert v["current"] and v["days_left"] == 15
        may = bd.month_view(s, MAY, today=TODAY)
        assert _line(may, "Food")["pace"] == "ok" and _line(may, "Food")["left"] == 100


def test_change_from_a_month_keeps_the_months_before(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        _acct(s)
        bd.set_budget(s, c["Food"], 500, start=date(2026, 3, 1))
        bd.set_budget(s, c["Food"], 700, start=JUNE)
        assert bd.month_view(s, MAY, today=TODAY)["budgets"][0]["budget"] == 500
        assert bd.month_view(s, JUNE, today=TODAY)["budgets"][0]["budget"] == 700
        bd.set_budget(s, c["Food"], 700, start=date(2026, 8, 1))  # same as before: no new row
        assert len(s.exec(select(Budget).where(Budget.category_id == c["Food"])).all()) == 2
        bd.set_budget(s, c["Food"], 0, start=date(2026, 7, 1))  # ends it from July
        assert not bd.month_view(s, date(2026, 7, 1), today=TODAY)["budgets"]
        assert bd.month_view(s, JUNE, today=TODAY)["budgets"][0]["budget"] == 700


def test_top_level_budget_from_subcategories_and_unbudgeted(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        bd.set_budget(s, c["Food/Groceries"], 400, start=JUNE)
        _tx(s, a, date(2026, 6, 3), -100, c["Food/Groceries"])
        _tx(s, a, date(2026, 6, 4), -40, c["Food"])
        _tx(s, a, date(2026, 6, 5), -75, c["Shopping"])
        _tx(s, a, date(2026, 6, 6), -9)  # no category
        v = bd.month_view(s, JUNE, today=TODAY)
        food = _line(v, "Food")
        assert food["budget"] == 400 and food["from_subcategories"] and food["spent"] == 140
        g = _line(v, "Groceries")
        assert g["budget"] == 400 and g["spent"] == 100 and g["parent_id"] == c["Food"]
        names = [r["name"] for r in v["unbudgeted"]]
        assert names == ["Shopping", "No category"]
        assert v["totals"]["unbudgeted"] == 84 and v["totals"]["all_spending"] == 224


def test_rollover_carries_what_was_left(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        bd.set_budget(s, c["Shopping"], 100, rollover=True, start=date(2026, 4, 1))
        _tx(s, a, date(2026, 4, 9), -60, c["Shopping"])  # 40 left
        _tx(s, a, date(2026, 5, 9), -130, c["Shopping"])  # 30 over
        _tx(s, a, date(2026, 6, 1), -20, c["Shopping"])
        v = _line(bd.month_view(s, JUNE, today=TODAY), "Shopping")
        assert v["carried"] == 10 and v["available"] == 110 and v["left"] == 90


def test_average_counts_only_months_with_data(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        bd.set_budget(s, c["Shopping"], 100, start=JUNE)
        _tx(s, a, date(2026, 4, 2), -90, c["Shopping"])
        _tx(s, a, date(2026, 5, 2), -30, c["Shopping"])
        assert _line(bd.month_view(s, JUNE, today=TODAY), "Shopping")["average"] == 60


def test_rules(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        for bad in (-5, "x", 1e9):
            try:
                bd.set_budget(s, c["Food"], bad, start=JUNE)
                raise AssertionError(bad)
            except ValueError:
                pass
        try:
            bd.set_budget(s, c["Income/Salary"], 100, start=JUNE)
            raise AssertionError("income")
        except ValueError:
            pass


def test_deleting_a_category_removes_its_budgets(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        bd.set_budget(s, c["Shopping"], 100, start=JUNE)
        book.delete_category(s, s.get(Category, c["Shopping"]))
        assert not s.exec(select(Budget)).all()


def test_api(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        _tx(s, a, book.today(), -12, c["Shopping"])
    r = client.put(f"/api/book/budgets/{c['Shopping']}", json={"amount": 250, "rollover": True}, headers=H)
    assert r.status_code == 200 and r.json()["rollover"] is True
    v = client.get("/api/budgets", headers=H).json()
    row = _line(v, "Shopping")
    assert row["budget"] == 250 and row["spent"] == 12 and row["rollover"]
    assert any(x["id"] == c["Shopping"] for x in v["categories"])
    assert client.get("/api/budgets", params={"month": "June"}, headers=H).status_code == 400
    assert client.put(f"/api/book/budgets/{c['Shopping']}", json={"amount": -1}, headers=H).status_code == 400
    assert client.put("/api/book/budgets/99999", json={"amount": 1}, headers=H).status_code == 404
    assert client.delete(f"/api/book/budgets/{c['Shopping']}", headers=H).json()["removed"] == 1
    assert not client.get("/api/budgets", headers=H).json()["has_budgets"]


# ---- Copilot Money: copying its budgets ---------------------------------------------------------------------------

def _doc(cid, amount, amounts=None, bid="b1"):
    from app.plugins.copilot_money.reader import FsDoc
    return FsDoc(path=f"users/u1/budgets/{bid}", fields={"id": bid, "category_id": cid, "amount": amount,
                                                          "amounts": amounts or {}}, update_time=None)


def test_copilot_rows_turn_one_month_amounts_into_from_rows():
    from app.plugins.copilot_money.budgets import rows_for
    rows = rows_for({"amount": 420.0, "amounts": {"2025-04": 0.0, "2026-04": 0.0, "2026-06": 7000.0}}, TODAY)
    assert rows == [(date(2025, 6, 1), 420.0), (date(2026, 4, 1), 0.0), (date(2026, 5, 1), 420.0),
                    (date(2026, 6, 1), 7000.0), (date(2026, 7, 1), 420.0)]
    assert rows_for({"amount": 0.02}, TODAY) == []  # a parent's rounding leftover is no budget
    assert rows_for({"amount": 0, "amounts": {"2026-05": 500}}, TODAY) == [(MAY, 500.0), (JUNE, 0.0)]


def test_copy_copilot_budgets(client):  # noqa: F811
    from app.plugins.copilot_money.budgets import copy_budgets
    with _session() as s:
        food = Category(name="Food & Drink", source="copilot", source_ref="c_food")
        work = Category(name="Work", source="copilot", source_ref="c_work", kind="transfer")
        gym = Category(name="Gym", source="copilot", source_ref="c_gym")
        for c in (food, work, gym):
            s.add(c)
        s.commit()
        bd.set_budget(s, gym.id, 99, start=JUNE)  # yours: kept
        docs = [_doc("c_food", 500, bid="b1"), _doc("c_work", 400, bid="b2"), _doc("c_gym", 300, bid="b3"),
                _doc("c_gone", 50, bid="b4")]
        out = copy_budgets(s, today=TODAY, docs=docs)
        assert out["copied"] == 1 and out["skipped"] == {"no_category": 1, "not_spending": 1, "yours": 1, "zero": 0}
        v = bd.month_view(s, JUNE, today=TODAY)
        assert _line(v, "Food & Drink")["budget"] == 500 and _line(v, "Gym")["budget"] == 99
        assert _line(bd.month_view(s, date(2025, 8, 1), today=TODAY), "Food & Drink")["budget"] == 500
        out = copy_budgets(s, today=TODAY, docs=[_doc("c_food", 650)])  # again: replaces the copies
        assert out["copied"] == 1
        assert _line(bd.month_view(s, JUNE, today=TODAY), "Food & Drink")["budget"] == 650
        assert len(s.exec(select(Budget).where(Budget.category_id == food.id)).all()) == 1


def test_copy_needs_the_plugin(client):  # noqa: F811
    r = client.post("/api/book/budgets/from-copilot", headers=H)
    assert r.status_code in (400, 404)
    assert client.get("/api/budgets", headers=H).json()["copilot"] is False


def test_demo_mode_shows_budgets_and_blocks_changes(monkeypatch):
    from app import demo
    monkeypatch.setattr(demo, "ACTIVE", True)
    assert demo.blocked_reason("GET", "/api/budgets") is None
    assert demo.blocked_reason("PUT", "/api/book/budgets/3")
    assert demo.blocked_reason("POST", "/api/book/budgets/from-copilot")


def test_rollover_from_a_chosen_month(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
        a = _acct(s)
        bd.set_budget(s, c["Shopping"], 100, rollover=True, start=date(2026, 3, 1))
        _tx(s, a, date(2026, 3, 9), -300, c["Shopping"])  # 200 over, before the chosen start
        _tx(s, a, date(2026, 4, 9), -60, c["Shopping"])  # 40 left
        _tx(s, a, date(2026, 5, 9), -70, c["Shopping"])  # 30 left
        assert _line(bd.month_view(s, JUNE, today=TODAY), "Shopping")["carried"] == -130
        bd.set_budget(s, c["Shopping"], 100, rollover=True, start=JUNE, rollover_from=date(2026, 4, 1))
        v = _line(bd.month_view(s, JUNE, today=TODAY), "Shopping")
        assert v["carried"] == 70 and v["rollover_from"] == "2026-04"
        # one start for the category: the earlier row carries it too, and a same-amount row is merged away
        assert len(s.exec(select(Budget).where(Budget.category_id == c["Shopping"])).all()) == 1
        bd.set_budget(s, c["Shopping"], 150, start=JUNE)  # left out: kept
        assert _line(bd.month_view(s, JUNE, today=TODAY), "Shopping")["rollover_from"] == "2026-04"
        try:
            bd.set_budget(s, c["Shopping"], 150, rollover=True, start=MAY, rollover_from=JUNE)
            raise AssertionError("after start")
        except ValueError:
            pass


def test_api_rollover_from(client):  # noqa: F811
    with _session() as s:
        c = _cats(s)
    r = client.put(f"/api/book/budgets/{c['Shopping']}", json={"amount": 100, "rollover": True, "start": "2026-03"}, headers=H)
    assert r.status_code == 200
    r = client.put(f"/api/book/budgets/{c['Shopping']}", json={"amount": 100, "rollover": True, "start": "2026-05", "rollover_from": "2026-04"}, headers=H)
    assert r.json()["rollover_from"] == "2026-04"
    r = client.put(f"/api/book/budgets/{c['Shopping']}", json={"amount": 100, "rollover": True, "start": "2026-05", "rollover_from": ""}, headers=H)
    assert r.json()["rollover_from"] is None

"""Categories and tags on the Accounts page: emoji and colors (create, change, clear, validation), the starter
categories' looks and the one-time backfill that never overwrites your choice, read-only categories from a source,
tag colors, delete with reassignment, and the columns added in place to an existing database."""
from sqlalchemy import create_engine, inspect, text
from sqlmodel import Session, select

from app import db
from app.models import Category, LedgerTxTag, Setting, Tag
from app.services import ledger as book
from app.services import looks
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)

B = "/api/book"


def _s() -> Session:
    return Session(db.get_engine())


def _cats(client):  # noqa: F811
    out = {}
    for c in client.get(f"{B}/categories").json()["categories"]:
        out[c["name"]] = c
        for k in c["children"]:
            out[c["name"] + "/" + k["name"]] = k
    return out


def _acct(client):  # noqa: F811
    r = client.post(f"{B}/accounts", json={"name": "Checking", "category": "cash", "balance": 100}, headers=H)
    return r.json()["id"]


def test_starter_categories_have_emoji_and_colors(client):  # noqa: F811
    c = _cats(client)
    assert (c["Food"]["emoji"], c["Food"]["color"]) == ("🍽️", "#eab308")
    groc = c["Food/Groceries"]
    assert groc["emoji"] == "🛒" and groc["color"] is None  # its own emoji, the parent's color
    assert (groc["show_emoji"], groc["show_color"]) == ("🛒", "#eab308")
    assert all(x["show_color"].startswith("#") for x in c.values())
    pal = client.get(f"{B}/categories").json()["palette"]
    assert pal == list(looks.PALETTE) and len(pal) == 16


def test_create_edit_and_clear_a_category_look(client):  # noqa: F811
    r = client.post(f"{B}/categories", json={"name": "Pets", "kind": "expense", "emoji": "🐾", "color": "#14B8A6"}, headers=H)
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    c = _cats(client)["Pets"]
    assert (c["emoji"], c["color"], c["show_emoji"], c["show_color"]) == ("🐾", "#14b8a6", "🐾", "#14b8a6")
    # A subcategory with nothing set shows its parent's emoji and color.
    kid = client.post(f"{B}/categories", json={"name": "Vet", "parent_id": pid}, headers=H).json()["id"]
    k = _cats(client)["Pets/Vet"]
    assert k["id"] == kid and (k["emoji"], k["color"], k["show_emoji"], k["show_color"]) == (None, None, "🐾", "#14b8a6")
    # Change only the color: the name and the emoji stay.
    assert client.put(f"{B}/categories/{pid}", json={"color": "#abc"}, headers=H).status_code == 200
    c = _cats(client)["Pets"]
    assert (c["name"], c["emoji"], c["color"]) == ("Pets", "🐾", "#aabbcc")
    # Empty clears: the emoji goes (a dot is shown), the color is picked by the name.
    assert client.put(f"{B}/categories/{pid}", json={"emoji": "", "color": None}, headers=H).status_code == 200
    c = _cats(client)["Pets"]
    assert (c["emoji"], c["color"], c["show_emoji"], c["show_color"]) == (None, None, None, looks.name_color("Pets"))
    # Rename, archive and bring back still work alongside.
    assert client.put(f"{B}/categories/{pid}", json={"name": "Pet care", "archived": True}, headers=H).status_code == 200
    assert _cats(client)["Pet care"]["archived"]


def test_category_look_is_validated(client):  # noqa: F811
    pid = client.post(f"{B}/categories", json={"name": "Hobbies", "kind": "expense"}, headers=H).json()["id"]
    for body in ({"color": "red"}, {"color": "#12345"}, {"color": "javascript:1"}, {"emoji": "<img src=x onerror=1>"},
                 {"emoji": "Food"}, {"emoji": "🎨" * 17}, {"emoji": "🎨 & co"}):
        r = client.put(f"{B}/categories/{pid}", json=body, headers=H)
        assert r.status_code in (400, 422), (body, r.status_code)
    assert client.post(f"{B}/categories", json={"name": "X", "emoji": "<b>"}, headers=H).status_code == 400
    assert "X" not in _cats(client)
    c = _cats(client)["Hobbies"]
    assert c["emoji"] is None and c["color"] is None  # nothing half-saved


def test_locked_categories_are_read_only(client):  # noqa: F811
    with _s() as s:
        book.ensure_seeded(s)
        for src in ("workbook", "copilot"):
            s.add(Category(name=f"From {src}", kind="expense", source=src, source_ref=f"{src}-1", emoji="📦"))
        s.commit()
    c = _cats(client)
    for src in ("workbook", "copilot"):
        cat = c[f"From {src}"]
        assert cat["locked"] and cat["show_emoji"] == "📦"
        for body in ({"name": "Mine now"}, {"emoji": "🎉"}, {"color": "#22c55e"}, {"archived": True}):
            assert client.put(f"{B}/categories/{cat['id']}", json=body, headers=H).status_code == 423, (src, body)
        assert client.delete(f"{B}/categories/{cat['id']}", headers=H).status_code == 423
    assert _cats(client)["From copilot"]["emoji"] == "📦"


def test_backfill_gives_old_starter_categories_their_look_once_and_keeps_yours(client):  # noqa: F811
    with _s() as s:
        # A database from before categories had looks: seeded long ago, some of it changed by hand.
        s.add(Setting(key=book.SEEDED_KEY, value="1"))
        food = Category(name="Food", kind="expense")
        house = Category(name="housing", kind="expense", color="#000000")  # your color, other capitals
        travel = Category(name="Travel", kind="expense", emoji="🚀")  # your emoji
        wb = Category(name="Health", kind="expense", source="workbook", source_ref="Categories!A5")
        mine = Category(name="Hobbies", kind="expense")  # not a starter name
        for c in (food, house, travel, wb, mine):
            s.add(c)
        s.flush()
        s.add(Category(name="Groceries", kind="expense", parent_id=food.id))
        s.add(Category(name="Groceries", kind="expense", parent_id=mine.id))  # a starter name under another parent
        s.commit()
    c = _cats(client)
    assert (c["Food"]["emoji"], c["Food"]["color"]) == ("🍽️", "#eab308")
    assert c["Food/Groceries"]["emoji"] == "🛒"
    assert (c["housing"]["emoji"], c["housing"]["color"]) == ("🏠", "#000000")  # yours kept, the gap filled
    assert (c["Travel"]["emoji"], c["Travel"]["color"]) == ("🚀", "#14b8a6")
    assert c["Health"]["emoji"] is None and c["Health"]["color"] is None  # the workbook's: left as it is
    assert c["Hobbies"]["emoji"] is None and c["Hobbies/Groceries"]["emoji"] is None
    # It runs once: an emoji you clear afterwards stays cleared.
    assert client.put(f"{B}/categories/{c['Food']['id']}", json={"emoji": None}, headers=H).status_code == 200
    assert _cats(client)["Food"]["emoji"] is None
    with _s() as s:
        assert s.get(Setting, book.STYLED_KEY) is not None


def test_create_category_from_the_picker_then_use_it(client):  # noqa: F811
    aid = _acct(client)
    r = client.post(f"{B}/categories", json={"name": "Coffee", "parent_id": _cats(client)["Food"]["id"], "emoji": "☕",
                                             "color": None}, headers=H)
    cid = r.json()["id"]
    assert any(k["id"] == cid for c in r.json()["categories"] for k in c["children"])  # the new list comes back
    t = client.post(f"{B}/transactions", json={"account_id": aid, "amount": -4.5, "payee": "Cafe", "category_id": cid},
                    headers=H).json()
    assert t["category"] == "Food › Coffee" and t["type"] == "expense"


def test_delete_with_reassign_still_moves_the_transactions(client):  # noqa: F811
    aid = _acct(client)
    c = _cats(client)
    rest, groc = c["Food/Restaurants"]["id"], c["Food/Groceries"]["id"]
    for _ in range(2):
        client.post(f"{B}/transactions", json={"account_id": aid, "amount": -10, "payee": "Diner", "category_id": rest}, headers=H)
    r = client.delete(f"{B}/categories/{rest}", params={"reassign_to": groc}, headers=H).json()
    assert r["moved"] == 2 and "Food/Restaurants" not in _cats(client)
    assert _cats(client)["Food/Groceries"]["transactions"] == 2


def test_tags_get_a_color_and_can_be_renamed_recolored_and_removed(client):  # noqa: F811
    aid = _acct(client)
    t = client.post(f"{B}/transactions", json={"account_id": aid, "amount": -9, "payee": "Shop", "tags": ["Gifts", "Work"]},
                    headers=H).json()
    tags = {x["name"]: x for x in client.get(f"{B}/tags").json()["tags"]}
    assert tags["Gifts"]["color"] == looks.name_color("Gifts") == tags["Gifts"]["show_color"]  # from the palette
    gid = tags["Gifts"]["id"]
    # Recolor only: the name stays.
    r = client.put(f"{B}/tags/{gid}", json={"color": "#EC4899"}, headers=H)
    assert r.status_code == 200 and (r.json()["name"], r.json()["color"]) == ("Gifts", "#ec4899")
    # Rename only: the color stays.
    r = client.put(f"{B}/tags/{gid}", json={"name": "Presents"}, headers=H)
    assert (r.json()["name"], r.json()["color"]) == ("Presents", "#ec4899")
    assert client.get(f"{B}/transactions/{t['id']}").json()["tags"] == ["Presents", "Work"]
    # Back to the palette's color; bad colors and names are refused.
    assert client.put(f"{B}/tags/{gid}", json={"color": ""}, headers=H).json()["color"] == looks.name_color("Presents")
    for body in ({"color": "pink"}, {"color": "<b>"}, {"name": ""}, {"name": "Work"}):
        assert client.put(f"{B}/tags/{gid}", json=body, headers=H).status_code in (400, 422), body
    assert client.post(f"{B}/tags", json={"color": "#ffffff"}, headers=H).status_code == 400  # a new one needs a name
    made = client.post(f"{B}/tags", json={"name": "Trips", "color": "#0ea5e9"}, headers=H).json()
    assert made["color"] == "#0ea5e9"
    # Removing a tag takes it off every transaction.
    assert client.delete(f"{B}/tags/{gid}", headers=H).status_code == 200
    assert client.get(f"{B}/transactions/{t['id']}").json()["tags"] == ["Work"]
    with _s() as s:
        assert not s.exec(select(LedgerTxTag).where(LedgerTxTag.tag_id == gid)).all()


def test_tags_from_before_colors_show_one_from_the_palette(client):  # noqa: F811
    with _s() as s:
        s.add(Tag(name="Old tag"))
        s.commit()
    t = next(x for x in client.get(f"{B}/tags").json()["tags"] if x["name"] == "Old tag")
    assert t["color"] is None and t["show_color"] == looks.name_color("Old tag")


def test_init_db_adds_the_look_columns_in_place(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE setting (key VARCHAR PRIMARY KEY, value VARCHAR)"))
        conn.execute(text("INSERT INTO setting VALUES ('schema_version', :v)"), {"v": str(db.SCHEMA_VERSION)})
        conn.execute(text("CREATE TABLE category (id INTEGER PRIMARY KEY, name VARCHAR, parent_id INTEGER, kind VARCHAR, "
                          "source VARCHAR, source_ref VARCHAR, archived BOOLEAN, import_batch_id INTEGER)"))
        conn.execute(text("INSERT INTO category VALUES (1, 'Food', NULL, 'expense', 'manual', NULL, 0, NULL)"))
        conn.execute(text("CREATE TABLE tag (id INTEGER PRIMARY KEY, name VARCHAR)"))
        conn.execute(text("INSERT INTO tag VALUES (1, 'Vacation')"))
    old = db._engine
    db.set_engine(eng)
    try:
        db.init_db()
        cols = {t: {c["name"] for c in inspect(eng).get_columns(t)} for t in ("category", "tag")}
        assert {"emoji", "color"} <= cols["category"] and "color" in cols["tag"]
        with Session(eng) as s:  # your rows are kept
            assert s.get(Category, 1).name == "Food" and s.get(Tag, 1).name == "Vacation" and s.get(Tag, 1).color is None
        db.init_db()  # and running it again changes nothing
    finally:
        db.set_engine(old)
        eng.dispose()

"""Emergency packet plugin: the encrypted working copy, the packet that any two of three codes open, what is refused
(recovery words, phones, demo writes), reminders, and the forgiving answer check. Everything here is made up."""
import itertools
import json
import re
import shutil
import subprocess
import time
from datetime import date, timedelta
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from app import demo
from app.plugins.emergency import packet, service, vault
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)

ROOT = Path(__file__).resolve().parent.parent
PW = "tulip anchor window seven"
WORDS = "abandon " * 11 + "about"  # the BIP39 test vector
E = "/api/emergency"


@pytest.fixture(autouse=True)
def own_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(vault, "path", lambda: tmp_path / "emergency" / "vault.json")
    monkeypatch.setattr(vault, "KDF", {**vault.KDF, "t": 1, "m": 8 * 1024})  # quick in tests
    vault.close()
    vault._fails.update(count=0, until=0.0)
    yield
    vault.close()


@pytest.fixture()
def on(client):  # noqa: F811
    assert client.put("/api/plugins/emergency", json={"enabled": True, "acknowledged": True}, headers=H).status_code == 200
    return client


@pytest.fixture()
def ready(on):
    assert on.post(E + "/setup", json={"password": PW}, headers=H).status_code == 200
    return on


def _save(c, **change):
    d = c.get(E + "/doc").json()
    d["doc"].update(change)
    return c.put(E + "/doc", json={"doc": d["doc"], "rev": d["rev"]}, headers=H)


KEY = {"name": "Password manager", "username": "jane@example.com", "secret": "made-up-secret", "notes": ""}


# ---------------------------------------------------------------- the packet file

def _sealed(html: str) -> dict:
    return json.loads(re.search(r'<script[^>]*type="application/json"[^>]*>(.*?)</script>', html, re.S).group(1))


def test_any_two_codes_open_it_and_one_never_does():
    codes, other = packet.new_codes(), packet.new_codes()
    sealed = packet.seal({"owner": "Jane"}, codes)
    for pair in ("AB", "AC", "BC"):
        assert packet.unseal(sealed, pair, {k: codes[k] for k in pair}) == {"owner": "Jane"}
        for wrong in pair:  # one right code with a wrong one
            with pytest.raises(InvalidTag):
                packet.unseal(sealed, pair, {**codes, wrong: other[wrong]})
    assert len({*codes.values(), *other.values()}) == 6


def test_the_file_is_self_contained_and_shows_nothing_without_codes():
    codes = packet.new_codes()
    html = packet.html(packet.seal(service.packet_content(service.demo_doc()), codes))
    for secret in ("First Harbor", "correct-horse", "Alex Example", "first trip", *codes.values()):
        assert secret not in html
    assert not re.search(r'(src|href)="?https?://', html) and "fetch(" not in html
    assert "default-src 'none'" in html and "/*DATA*/" not in html and "/*SCRIPT*/" not in html


def test_text_that_looks_like_html_cannot_break_out():
    sealed = packet.seal({"owner": "</script><script>alert(1)</script>"}, packet.new_codes())
    assert "alert(1)" not in packet.html(sealed)


def test_a_changed_file_does_not_open():
    codes = packet.new_codes()
    sealed = packet.seal({"owner": "Jane"}, codes)
    with pytest.raises(InvalidTag):
        packet.unseal({**sealed, "made": "2020-01-01"}, "AB", codes)


# ---------------------------------------------------------------- the working copy

def test_setup_save_close_and_open_again(ready):
    assert _save(ready, keys=[KEY]).status_code == 200
    raw = vault.path().read_text()
    assert "made-up-secret" not in raw and "jane@example.com" not in raw and PW not in raw
    assert vault.path().stat().st_mode & 0o077 == 0
    ready.post(E + "/close", headers=H)
    assert ready.get(E + "/doc").status_code == 423
    assert ready.post(E + "/open", json={"password": "not the password"}, headers=H).status_code in (400, 401, 403)
    assert ready.post(E + "/open", json={"password": PW}, headers=H).status_code == 200
    assert ready.get(E + "/doc").json()["doc"]["keys"][0]["secret"] == "made-up-secret"


def test_short_password_second_setup_and_too_many_tries(on):
    assert on.post(E + "/setup", json={"password": "short"}, headers=H).status_code == 400
    assert on.post(E + "/setup", json={"password": PW}, headers=H).status_code == 200
    assert on.post(E + "/setup", json={"password": PW + "x"}, headers=H).status_code == 409
    on.post(E + "/close", headers=H)
    for _ in range(vault.FREE_ATTEMPTS):
        on.post(E + "/open", json={"password": "wrong wrong wrong"}, headers=H)
    assert on.post(E + "/open", json={"password": PW}, headers=H).status_code == 429


def test_it_closes_by_itself_and_belongs_to_one_session(ready, monkeypatch):
    assert not vault.is_open("someone else")
    later = time.time() + vault.OPEN_SECONDS + 5
    monkeypatch.setattr(vault.time, "time", lambda: later)
    assert ready.get(E + "/doc").status_code == 423


def test_two_windows_do_not_overwrite_each_other(ready):
    d = ready.get(E + "/doc").json()
    d["doc"]["owner"] = "Jane"
    assert ready.put(E + "/doc", json={"doc": d["doc"], "rev": d["rev"]}, headers=H).status_code == 200
    d["doc"]["owner"] = "Old window"
    assert ready.put(E + "/doc", json={"doc": d["doc"], "rev": d["rev"]}, headers=H).status_code == 409


def test_change_password_and_erase(ready):
    _save(ready, owner="Jane")
    new = "another long password"
    assert ready.put(E + "/password", json={"current": "wrong", "new": new}, headers=H).status_code != 200
    assert ready.put(E + "/password", json={"current": PW, "new": new}, headers=H).status_code == 200
    ready.post(E + "/close", headers=H)
    assert ready.post(E + "/open", json={"password": new}, headers=H).status_code == 200
    assert ready.get(E + "/doc").json()["doc"]["owner"] == "Jane"
    assert ready.delete(E, headers=H).json()["exists"] is False
    assert list(vault.path().parent.glob("vault*")) == []


@pytest.mark.parametrize("change, refused", [
    ({"places": [{"name": "Recovery words", "where": WORDS, "notes": ""}]}, ["places.0.where"]),
    ({"places": [{"name": w, "where": "", "notes": ""} for w in WORDS.split()]}, [f"places.{i}.name" for i in range(12)]),  # one word per box
    ({"keys": [{**KEY, "secret": "-".join(WORDS.split())}]}, ["keys.0.secret"]),
    ({"accounts": [{"name": "Wallet", "notes": "0x" + "1f" * 32}]}, ["accounts.0.notes"]),
    ({"questions": [{"q": "Words?", "answers": ["no", WORDS], "hint": ""}]}, ["questions.0.answers.1"]),
    ({"packet_at": WORDS}, ["packet_at"]),
])
def test_recovery_words_are_never_saved_but_the_rest_is(ready, change, refused):
    r = _save(ready, owner="Jane", **change)
    assert r.status_code == 200 and sorted(r.json()["refused"]) == sorted(refused) and "abandon" not in r.text
    doc = ready.get(E + "/doc").json()["doc"]
    assert doc["owner"] == "Jane" and "abandon" not in json.dumps(doc) and "1f1f" not in json.dumps(doc)
    assert _save(ready).json()["refused"] == []


def test_an_account_id_from_coldbook_is_not_taken_for_a_key(ready):
    """Copilot Money's account ids are 64 hex characters, like a private key."""
    ref = "copilot:" + "3f" * 32
    assert _save(ready, accounts=[{"ref": ref, "name": "Everyday Checking"}]).json()["refused"] == []
    assert ready.get(E + "/doc").json()["doc"]["accounts"][0]["ref"] == ref


def test_a_phrase_in_numbered_rows_is_found(ready):
    r = _save(ready, keys=[{**KEY, "name": f"Word {i}", "username": "", "secret": w} for i, w in enumerate(WORDS.split())])
    assert {f"keys.{i}.secret" for i in range(12)} <= set(r.json()["refused"])


def test_short_everyday_entries_are_not_taken_for_a_phrase(ready):
    """All of these words are on the recovery word list, next to each other in different boxes."""
    rows = [("Safe key", "Office desk"), ("Paper", "Top left"), ("Phone code", "Front door"), ("Laptop", "Kitchen"), ("Device box", "Garage room")]
    r = _save(ready, places=[{"name": n, "where": w, "notes": ""} for n, w in rows])
    assert r.json()["refused"] == []


def test_ordinary_letters_are_not_taken_for_recovery_words():
    for text in service.demo_doc()["letter"].values():
        assert not service.has_recovery_words(text)


# ---------------------------------------------------------------- making it, and when it's due

def test_make_packet_then_new_codes(ready):
    assert ready.post(E + "/packet", json={}, headers=H).status_code == 400  # nothing in it yet
    _save(ready, owner="Jane", keys=[KEY], questions=[{"q": "Color?", "answers": ["green", " "], "hint": ""},
                                                      {"q": "No answer yet", "answers": [""], "hint": ""}])
    codes = ready.get(E + "/doc").json()["codes"]
    r = ready.post(E + "/packet", json={}, headers=H).json()
    opened = packet.unseal(_sealed(r["html"]), "AC", codes)
    assert opened["keys"][0]["secret"] == "made-up-secret" and opened["need"] == 1
    assert [q["answers"] for q in opened["questions"]] == [["green"]]
    assert not any(c in json.dumps(opened) for c in codes.values())
    assert r["filename"].endswith(".html") and r["status"]["due"] is False

    new = ready.post(E + "/codes", json={}, headers=H).json()
    assert not set(new["codes"].values()) & set(codes.values()) and new["status"]["changed"]
    again = ready.post(E + "/packet", json={}, headers=H).json()
    with pytest.raises(InvalidTag):
        packet.unseal(_sealed(again["html"]), "AB", codes)


def test_reminders(ready):
    st = lambda: ready.get(E + "/status").json()  # noqa: E731
    assert "No emergency packet" in st()["reason"]
    _save(ready, keys=[KEY])
    ready.post(E + "/packet", json={}, headers=H)
    assert not st()["due"]
    ready.post("/api/book/accounts", json={"name": "New Savings", "category": "cash", "institution": "Test Bank", "balance": 100}, headers=H)
    ready.post(E + "/close", headers=H)  # works without the password
    s = st()
    assert s["new_accounts"] == 1 and "1 account has been added" in s["reason"]
    ready.post(E + "/open", json={"password": PW}, headers=H)
    row = next(a for a in ready.get(E + "/doc").json()["known"] if a["name"] == "New Savings")
    assert row["institution"] == "Test Bank" and not {"balance", "amount", "value"} & set(row)
    ready.post(E + "/packet", json={}, headers=H)
    _save(ready, owner="Jane")
    assert "changed something" in st()["reason"]


def test_an_old_packet_is_due(ready):
    _save(ready, keys=[KEY])
    ready.post(E + "/packet", json={}, headers=H)
    d = json.loads(vault.path().read_text())
    d["meta"]["packet_made"] = (date.today() - timedelta(days=service.REFRESH_DAYS)).isoformat()
    vault.path().write_text(json.dumps(d))
    assert "days old" in ready.get(E + "/status").json()["reason"]


# ---------------------------------------------------------------- where it's allowed

def test_off_by_default(client):  # noqa: F811
    assert client.get(E + "/status").status_code == 409
    assert client.get("/emergency", follow_redirects=False).status_code == 303
    assert "Make a new emergency packet" not in client.get("/").text


def test_page_and_home_reminder_when_on(on):
    page = on.get("/emergency").text
    assert 'x-data="emergency"' in page and "<script>" not in page
    assert "Make a new emergency packet" in on.get("/").text


def test_refused_from_a_phone(ready, monkeypatch, no_tailscale):
    from app.services import auth, remote_access

    name = "my-mac.tail1234.ts.net"
    no_tailscale.names = [name]
    remote_access._detected["at"] = 0.0
    auth.set_remote(enabled=True)
    phone = TestClient(ready.app, base_url=f"https://{name}", client=("127.0.0.1", 50000))
    assert phone.get(E + "/status", headers=H).status_code == 403
    assert phone.get(E + "/doc", headers=H).status_code == 403
    assert phone.get("/emergency", follow_redirects=False).status_code == 303
    home = phone.get("/").text
    assert "Make a new emergency packet" not in home
    assert "Only on your" in home and 'href="/emergency"' not in home  # says why instead of a button that goes nowhere
    assert "Only on your" not in ready.get("/").text and 'href="/emergency"' in ready.get("/").text


def test_demo_shows_made_up_content_and_changes_nothing(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(demo, "ACTIVE", True)
    d = client.get(E + "/doc").json()
    assert d["doc"]["owner"] == "Jane"
    for method, path in (("PUT", "/doc"), ("POST", "/setup"), ("POST", "/packet"), ("POST", "/codes"), ("PUT", "/password"), ("DELETE", "")):
        r = client.request(method, E + path, json={}, headers=H)
        assert r.status_code == 403 and r.headers["X-Demo"] == "blocked", path
    r = client.post(E + "/practice", json={}, headers=H).json()
    assert packet.unseal(_sealed(r["html"]), "AB", r["codes"])["owner"] == "Jane"
    assert not vault.exists()


def test_step_up_is_asked_for():
    from app.api.auth import require_recent_auth
    from app.plugins.emergency.api import router

    guarded = {(m, r.path) for r in router.routes for m in r.methods if any(d.call is require_recent_auth for d in r.dependant.dependencies)}
    assert guarded == {("POST", E + "/setup"), ("POST", E + "/codes"), ("PUT", E + "/password"), ("DELETE", E)}


# ---------------------------------------------------------------- answers

@pytest.mark.skipif(not shutil.which("node"), reason="needs Node to run the page's own script")
def test_answers_forgive_spelling_but_not_meaning():
    yes = [("lisbonn", "Lisbon"), ("LISBON!", "Lisbon"), ("the  green-house", "The Greenhouse"), ("7abibi", "habibi"), ("حبيبي", "habibi"),
           ("3omar", "Omar"), ("mo7ammad", "Mohamed"), ("café noir", "cafe noir"), ("١٩٩٩", "1999"), ("June 1999", "june, 1999")]
    no = [("Madrid", "Lisbon"), ("", "Lisbon"), ("1998", "1999"), ("June 1998", "June 1999"), ("cat", "dog"), ("7", "habibi")]
    src = (ROOT / "app/static/js/emergency-match.js").read_text(encoding="utf-8")
    js = src + ";console.log(JSON.stringify(%s.map(([a,b])=>EmergencyMatch.any(a,[b]))))" % json.dumps(yes + no)
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    wrong = [p for p, got, want in zip(yes + no, out, itertools.chain([True] * len(yes), [False] * len(no))) if got != want]
    assert not wrong

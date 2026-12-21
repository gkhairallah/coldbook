"""Unlock with this Mac: macOS's own prompt (Touch ID, Apple Watch or the Mac's password) as a way in."""
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlmodel import create_engine

from app import db
from app.services import mac_unlock

H = {"X-Requested-With": "coldbook"}
PW = "correct horse battery staple"


@pytest.fixture()
def auth(auth_store, monkeypatch):
    monkeypatch.setattr(auth_store, "BYPASS", False)
    monkeypatch.setattr(auth_store, "_ph", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
    return auth_store


@pytest.fixture()
def mac(monkeypatch):
    """A Mac that can show the prompt; `answer` is what the person does with it."""
    state = {"answer": True, "asked": []}

    def ask(reason):
        state["asked"].append(reason)
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"]

    monkeypatch.setattr(mac_unlock, "IS_MAC", True)
    monkeypatch.setattr(mac_unlock, "available", lambda: True)
    monkeypatch.setattr(mac_unlock, "ask", ask)
    return state


@pytest.fixture()
def client(auth, monkeypatch, tmp_path):
    from app import main, scheduler
    from app.config import get_settings

    dbfile = tmp_path / "crypto.db"
    monkeypatch.setattr(get_settings(), "DATABASE_PATH", dbfile)
    db.set_engine(create_engine(f"sqlite:///{dbfile}", connect_args={"check_same_thread": False}))
    db.init_db()
    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(scheduler, "reschedule", lambda *a: None)
    with TestClient(main.app, base_url="http://localhost:8787") as c:
        yield c


def _setup(c):
    assert c.post("/api/auth/setup", json={"password": PW}, headers=H).status_code == 200


def _turn_on(c):
    assert c.post("/api/auth/reauth", json={"password": PW}, headers=H).status_code == 200
    r = c.put("/api/auth/settings", json={"mac_unlock": True}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["prefs"]["mac_unlock"] is True


def test_off_by_default(client, mac):
    _setup(client)
    s = client.get("/api/auth/settings", headers=H).json()
    assert s["prefs"]["mac_unlock"] is False
    assert s["mac"] == {"offered": True, "available": True, "here": True}
    client.cookies.clear()
    assert client.get("/api/auth/status", headers=H).json()["mac_unlock"] is False
    r = client.post("/api/auth/mac", json={"purpose": "login"}, headers=H)
    assert r.status_code == 400 and "off" in r.json()["detail"]
    assert mac["asked"] == []


def test_turning_on_needs_a_fresh_confirmation(client, mac, auth, monkeypatch):
    _setup(client)
    monkeypatch.setattr(auth, "recently_confirmed", lambda tok: False)
    r = client.put("/api/auth/settings", json={"mac_unlock": True}, headers=H)
    assert r.status_code == 401 and r.headers.get("x-auth") == "step-up"
    # turning it off never needs one
    assert not auth.weakens({"mac_unlock": False})


def test_turning_on_refused_when_the_mac_cant_ask(client, mac, monkeypatch):
    _setup(client)
    monkeypatch.setattr(mac_unlock, "available", lambda: False)
    assert client.post("/api/auth/reauth", json={"password": PW}, headers=H).status_code == 200
    r = client.put("/api/auth/settings", json={"mac_unlock": True}, headers=H)
    assert r.status_code == 400 and "installer" in r.json()["detail"]


def test_unlock_with_this_mac(client, mac):
    _setup(client)
    _turn_on(client)
    client.post("/api/auth/lock", headers=H)
    client.cookies.clear()
    st = client.get("/api/auth/status", headers=H).json()
    assert st["signed_in"] is False and st["mac_unlock"] is True
    r = client.post("/api/auth/mac", json={"purpose": "login"}, headers=H)
    assert r.status_code == 200, r.text
    assert mac["asked"] == ["unlock Coldbook"]
    assert client.get("/api/auth/status", headers=H).json()["signed_in"] is True


def test_cancelled_prompt_keeps_it_locked(client, mac):
    _setup(client)
    _turn_on(client)
    client.cookies.clear()
    mac["answer"] = False
    r = client.post("/api/auth/mac", json={"purpose": "login"}, headers=H)
    assert r.status_code == 400 and "didn't approve" in r.json()["detail"]
    assert "set-cookie" not in r.headers
    assert client.get("/api/auth/status", headers=H).json()["signed_in"] is False


def test_one_prompt_at_a_time(client, mac):
    _setup(client)
    _turn_on(client)
    client.cookies.clear()
    mac["answer"] = mac_unlock.Busy("The Mac is already asking")
    assert client.post("/api/auth/mac", json={"purpose": "login"}, headers=H).status_code == 409


def test_step_up_with_this_mac(client, mac, auth, monkeypatch):
    _setup(client)
    _turn_on(client)
    auth.forget_confirmations()
    tok = client.cookies.get(auth.COOKIE)
    assert not auth.recently_confirmed(tok)
    r = client.post("/api/auth/mac", json={"purpose": "reauth"}, headers=H)
    assert r.status_code == 200, r.text
    assert mac["asked"][-1].startswith("confirm")
    assert auth.recently_confirmed(tok)


def test_step_up_needs_a_session(client, mac):
    _setup(client)
    _turn_on(client)
    client.cookies.clear()
    r = client.post("/api/auth/mac", json={"purpose": "reauth"}, headers=H)
    assert r.status_code == 401 and r.headers.get("x-auth") == "locked"
    assert mac["asked"] == []


def test_never_over_phone_access(client, mac):
    """tailscale serve forwards the phone's requests from 127.0.0.1: the prompt would show on the Mac, not the phone."""
    _setup(client)
    _turn_on(client)
    client.cookies.clear()
    for extra in ({"X-Forwarded-For": "100.64.0.2"}, {"Tailscale-User-Login": "jane@example.com"}):
        r = client.post("/api/auth/mac", json={"purpose": "login"}, headers={**H, **extra})
        assert r.status_code == 400 and "Mac itself" in r.json()["detail"]
        assert client.get("/api/auth/status", headers={**H, **extra}).json()["mac_unlock"] is False
    assert mac["asked"] == []


def test_waits_out_too_many_wrong_passwords(client, mac, auth):
    _setup(client)
    _turn_on(client)
    client.post("/api/auth/lock", headers=H)
    client.cookies.clear()
    for _ in range(auth.FREE_ATTEMPTS):
        client.post("/api/auth/login", json={"password": "wrong password here"}, headers=H)
    r = client.post("/api/auth/mac", json={"purpose": "login"}, headers=H)
    assert r.status_code == 429
    assert mac["asked"] == []


def test_not_a_mac():
    if mac_unlock.IS_MAC:
        pytest.skip("runs on a Mac")
    assert mac_unlock.available() is False
    with pytest.raises(mac_unlock.Unavailable):
        mac_unlock.ask("unlock Coldbook")

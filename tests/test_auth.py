"""Login lock: every route locked, password + recovery, rate limit, auto-lock, step-up, launcher token."""
import time

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlmodel import create_engine

from app import db

H = {"X-Requested-With": "coldbook"}
PW = "correct horse battery staple"


@pytest.fixture()
def auth(auth_store, monkeypatch):
    monkeypatch.setattr(auth_store, "BYPASS", False)
    monkeypatch.setattr(auth_store, "_ph", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
    auth_store._challenges.clear()
    return auth_store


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
    r = c.post("/api/auth/setup", json={"password": PW}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["recovery_code"]


def _flat(routes, prefix=""):
    for r in routes:
        inner = getattr(r, "original_router", None)  # FastAPI wraps included routers
        if inner is not None:
            yield from _flat(inner.routes, prefix + r.include_context.prefix)
        elif getattr(r, "path", None) is not None:
            yield prefix + r.path, r


def _routes():
    from app.main import app

    for path, r in _flat(app.routes):
        for m in sorted(getattr(r, "methods", None) or []):
            if m in ("HEAD", "OPTIONS") or path.startswith("/static"):
                continue
            yield m, path


def test_every_route_is_locked(client):
    from app.api.auth import PUBLIC_PATHS

    _setup(client)
    client.cookies.clear()
    checked = 0
    for method, path in _routes():
        if path in PUBLIC_PATHS:
            continue
        url = path.replace("{year}", "2025")
        import re
        url = re.sub(r"\{[^}]+\}", "1", url)
        r = client.request(method, url, headers=H, json={}, follow_redirects=False)
        if method == "GET" and not path.startswith(("/api/", "/ui/")):
            assert r.status_code == 303 and r.headers["location"].startswith("/login"), (method, path, r.status_code)
        else:
            assert r.status_code == 401 and r.headers.get("x-auth") == "locked", (method, path, r.status_code)
        checked += 1
    assert checked > 80  # the whole API, not just a few pages


def test_first_run_then_unlock_and_lock(client):
    assert client.get("/api/auth/status").json()["setup"] is False
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    code = _setup(client)
    assert len(code) == 29 and code.count("-") == 5
    assert client.get("/api/portfolio").status_code == 200
    # a second setup can't replace the password
    assert client.post("/api/auth/setup", json={"password": "another long password"}, headers=H).status_code == 400
    r = client.post("/api/auth/lock", headers=H)
    assert r.json()["locked"] and "cd_session" not in client.cookies
    assert client.get("/api/portfolio").status_code == 401
    assert client.post("/api/auth/login", json={"password": "wrong password!"}, headers=H).status_code == 401
    assert client.post("/api/auth/login", json={"password": PW}, headers=H).status_code == 200
    assert client.get("/api/portfolio").status_code == 200


def test_short_password_refused(client):
    r = client.post("/api/auth/setup", json={"password": "short"}, headers=H)
    assert r.status_code == 400 and "12" in r.json()["detail"]


def test_login_needs_app_header(client):
    _setup(client)
    client.cookies.clear()
    r = client.post("/api/auth/login", json={"password": PW}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


def test_rate_limit_persists(client, auth, monkeypatch):
    _setup(client)
    client.cookies.clear()
    for _ in range(auth.FREE_ATTEMPTS):
        client.post("/api/auth/login", json={"password": "nope nope nope"}, headers=H)
    r = client.post("/api/auth/login", json={"password": PW}, headers=H)
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    # survives a restart (the file is re-read)
    monkeypatch.setattr(auth, "_cache", None)
    assert auth.retry_after() > 0
    # after the wait, the right password works and the counter resets
    d = auth._load()
    d["failures"]["until"] = time.time() - 1
    auth._save(d)
    assert client.post("/api/auth/login", json={"password": PW}, headers=H).status_code == 200
    assert auth.attempts_left() == auth.FREE_ATTEMPTS


def test_idle_lock_and_autolock_off(client, auth):
    _setup(client)
    d = auth._load()
    for s in d["sessions"].values():
        s["active"] = time.time() - 16 * 60 - auth.IDLE_GRACE
    auth._save(d)
    assert client.get("/api/portfolio").status_code == 401
    client.post("/api/auth/login", json={"password": PW}, headers=H)
    auth.set_prefs(autolock=False)
    d = auth._load()
    for s in d["sessions"].values():
        s["active"] = time.time() - 5 * 3600
        s["created"] = time.time() - 13 * 3600
    auth._save(d)
    assert client.get("/api/portfolio").status_code == 200


def test_polling_does_not_keep_session_alive(client, auth):
    _setup(client)
    d = auth._load()
    for s in d["sessions"].values():
        s["active"] = time.time() - 120
    auth._save(d)
    before = next(iter(auth._load()["sessions"].values()))["active"]
    client.get("/api/sync/status")
    assert next(iter(auth._load()["sessions"].values()))["active"] == before
    client.post("/api/auth/ping", headers=H)
    assert next(iter(auth._load()["sessions"].values()))["active"] > before


def _age_auth(auth, seconds=600):
    d = auth._load()
    for s in d["sessions"].values():
        s["auth"] = time.time() - seconds
    auth._save(d)


def test_step_up_before_buys_and_sends(client, auth):
    _setup(client)
    _age_auth(auth)
    for path in ("/api/trading/confirm", "/api/transfers/confirm", "/api/data/reset", "/api/auth/password"):
        r = client.post(path, json={}, headers=H)
        assert r.status_code == 401 and r.headers.get("x-auth") == "step-up", path
    assert client.post("/api/auth/reauth", json={"password": "bad password!"}, headers=H).status_code == 400
    assert client.post("/api/auth/reauth", json={"password": PW}, headers=H).status_code == 200
    r = client.post("/api/trading/confirm", json={}, headers=H)
    assert r.headers.get("x-auth") != "step-up"  # now it reaches the handler (which rejects the empty body)


def test_wallet_accounts_need_step_up(client, auth):
    """Wallet accounts are the only places sends may go, so changing the list asks for the password again."""
    _setup(client)
    _age_auth(auth)
    r = client.post("/api/settings/ledger", json={"key": "x"}, headers=H)
    assert r.status_code == 401 and r.headers.get("x-auth") == "step-up"
    r = client.delete("/api/settings/ledger/abc", headers=H)
    assert r.status_code == 401 and r.headers.get("x-auth") == "step-up"
    r = client.patch("/api/settings/ledger/abc", json={"label": "Vault"}, headers=H)
    assert r.headers.get("x-auth") != "step-up"  # renaming only changes the label
    assert client.post("/api/auth/reauth", json={"password": PW}, headers=H).status_code == 200
    assert client.post("/api/settings/ledger", json={"key": "x"}, headers=H).headers.get("x-auth") != "step-up"


def test_weakening_auto_lock_needs_step_up(client, auth):
    _setup(client)
    _age_auth(auth)
    assert client.put("/api/auth/settings", json={"idle_minutes": 5}, headers=H).status_code == 200  # stricter: fine
    r = client.put("/api/auth/settings", json={"autolock": False}, headers=H)
    assert r.headers.get("x-auth") == "step-up"
    client.post("/api/auth/reauth", json={"password": PW}, headers=H)
    r = client.put("/api/auth/settings", json={"autolock": False, "idle_minutes": 60}, headers=H)
    assert r.status_code == 200 and r.json()["prefs"] == {"autolock": False, "idle_minutes": 60, "lock_on_sleep": True,
                                                     "mac_unlock": False}
    assert client.put("/api/auth/settings", json={"idle_minutes": 7}, headers=H).status_code == 400


def test_recovery_code_resets_password_once(client, auth):
    code = _setup(client)
    other = TestClient(client.app, base_url="http://localhost:8787")
    other.post("/api/auth/login", json={"password": PW}, headers=H)
    client.cookies.clear()
    r = client.post("/api/auth/recover", json={"code": code.lower().replace("-", " "), "password": "a brand new passphrase"}, headers=H)
    assert r.status_code == 200
    new_code = r.json()["recovery_code"]
    assert new_code != code
    assert other.get("/api/portfolio").status_code == 401  # every other session signed out
    client.cookies.clear()
    assert client.post("/api/auth/login", json={"password": PW}, headers=H).status_code == 401
    assert client.post("/api/auth/login", json={"password": "a brand new passphrase"}, headers=H).status_code == 200
    client.cookies.clear()
    r = client.post("/api/auth/recover", json={"code": code, "password": "yet another passphrase"}, headers=H)
    assert r.status_code == 400  # the old code is used up


def test_change_password_signs_out_other_windows(client, auth):
    _setup(client)
    other = TestClient(client.app, base_url="http://localhost:8787")
    other.post("/api/auth/login", json={"password": PW}, headers=H)
    assert client.post("/api/auth/password", json={"password": "my new long password"}, headers=H).status_code == 200
    assert client.get("/api/portfolio").status_code == 200
    assert other.get("/api/portfolio").status_code == 401


def test_reset_login_and_full_wipe(client, auth, monkeypatch, tmp_path):
    _setup(client)
    auth.set_prefs(idle_minutes=5)
    auth.reset_login()
    assert client.get("/api/portfolio").status_code == 401
    st = client.get("/api/auth/status").json()
    assert st["setup"] is False and auth.prefs()["idle_minutes"] == 5
    _setup(client)
    # Reset Database keeps the login...
    from app.api import data as data_mod

    monkeypatch.setattr(data_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(data_mod, "BACKUP_DIR", tmp_path / "backups")
    assert client.post("/api/data/reset", json={"confirm": "RESET"}, headers=H).status_code == 200
    assert client.get("/api/portfolio").status_code == 200
    # ...and "also remove keys" clears it too
    assert client.post("/api/data/reset", json={"confirm": "RESET", "remove_keys": True}, headers=H).status_code == 200
    assert client.get("/api/auth/status").json()["setup"] is False


def test_launcher_token_only_opens_server_routes(client, auth):
    _setup(client)
    client.cookies.clear()
    auth.ensure_launcher_token()
    tok = auth.launcher_token_path().read_text()
    assert oct(auth.launcher_token_path().stat().st_mode & 0o777) == "0o600"
    hdr = {**H, "X-Launcher-Token": tok}
    assert client.get("/api/server", headers=hdr).status_code == 200
    assert client.get("/api/portfolio", headers=hdr).status_code == 401
    assert client.get("/api/server", headers={**H, "X-Launcher-Token": "guess"}).status_code == 401


def test_loopback_ip_redirects_to_localhost(client):
    r = client.get("http://127.0.0.1:8787/tax?x=1", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "http://localhost:8787/tax?x=1"


def test_launcher_health_checks_answer_at_the_loopback_ip_without_a_redirect(client):
    # Windows launchers check 127.0.0.1; a redirect to localhost tries ::1 first and times out there.
    for path in ("/api/auth/status", "/manifest.json"):
        r = client.get(f"http://127.0.0.1:8787{path}", follow_redirects=False)
        assert r.status_code == 200, path


def test_auth_file_is_private_and_has_no_secrets(client, auth):
    code = _setup(client)
    p = auth.auth_path()
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    text = p.read_text()
    assert PW not in text and code.replace("-", "") not in text
    assert client.cookies.get("cd_session") not in text


def test_pages_are_not_cached(client):
    _setup(client)
    assert client.get("/").headers["cache-control"] == "no-store"


def test_passkey_options_need_localhost(client, auth):
    _setup(client)
    r = client.post("http://127.0.0.1:8787/api/auth/passkey/register/options", headers=H)
    assert r.status_code in (400, 401)  # no cookie on 127.0.0.1, and passkeys need a domain anyway
    r = client.post("/api/auth/passkey/register/options", headers=H)
    assert r.status_code == 200
    o = r.json()
    assert o["rp"]["id"] == "localhost" and o["authenticatorSelection"]["userVerification"] == "required"
    assert client.post("/api/auth/passkey/options", json={"purpose": "login"}, headers=H).status_code == 400  # none added
    bogus = {"id": "AAAA", "rawId": "AAAA", "type": "public-key", "response": {"clientDataJSON": "e30", "authenticatorData": "", "signature": ""}}
    assert client.post("/api/auth/passkey/verify", json={"credential": bogus}, headers=H).status_code == 400


def test_sleep_locks_everything(client, auth):
    _setup(client)
    assert auth.end_all() == 1
    assert client.get("/api/portfolio").status_code == 401

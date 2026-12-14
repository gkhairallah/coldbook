"""Phone access through Tailscale: host allow-list, Funnel refusal, origin check, cookies, passkey address."""
import pytest
from fastapi.testclient import TestClient
from sqlmodel import create_engine

from app import db

H = {"X-Requested-With": "coldbook"}
PW = "correct horse battery staple"
TS = "my-mac.tail1234.ts.net"
OTHER = "someone-else.tail9999.ts.net"


@pytest.fixture()
def auth(auth_store, monkeypatch):
    from argon2 import PasswordHasher

    monkeypatch.setattr(auth_store, "BYPASS", False)
    monkeypatch.setattr(auth_store, "_ph", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
    auth_store._challenges.clear()
    return auth_store


@pytest.fixture()
def app_ready(auth, monkeypatch, tmp_path):
    from app import main, scheduler
    from app.config import get_settings

    dbfile = tmp_path / "crypto.db"
    monkeypatch.setattr(get_settings(), "DATABASE_PATH", dbfile)
    db.set_engine(create_engine(f"sqlite:///{dbfile}", connect_args={"check_same_thread": False}))
    db.init_db()
    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(scheduler, "reschedule", lambda *a: None)
    auth.set_remote(enabled=True)  # the Phone access plugin is on for these tests
    return main.app


def _ts(fake, names):
    from app.services import remote_access

    fake.names = names
    remote_access._detected["at"] = 0.0  # forget the name read at startup


def _client(app, host, ip="127.0.0.1"):
    return TestClient(app, base_url=f"https://{host}", client=(ip, 50000))


@pytest.fixture()
def local(app_ready):
    with TestClient(app_ready, base_url="http://localhost:8787", client=("127.0.0.1", 50000)) as c:
        yield c


def test_unknown_host_is_refused(local, app_ready, no_tailscale):
    with _client(app_ready, "evil.example.com") as c:
        r = c.get("/login")
    assert r.status_code == 400 and "Invalid host header" in r.text


def test_own_tailscale_name_is_allowed(local, app_ready, no_tailscale):
    _ts(no_tailscale, [TS])
    with _client(app_ready, TS) as c:
        assert c.get("/login").status_code == 200
        st = c.get("/api/auth/status").json()
        assert st["passkey_host"] is True  # HTTPS through tailscale serve
    with _client(app_ready, OTHER) as c:  # someone else's tailnet name: not this computer
        assert c.get("/login").status_code == 400


def test_new_tailscale_name_is_picked_up_without_restart(local, app_ready, no_tailscale):
    with _client(app_ready, TS) as c:
        assert c.get("/login").status_code == 400
        _ts(no_tailscale, [TS])  # Tailscale signed in after Coldbook started
        assert c.get("/login").status_code == 200


def test_funnel_and_non_loopback_clients_are_refused(local, app_ready, no_tailscale):
    _ts(no_tailscale, [TS])
    with _client(app_ready, TS) as c:
        assert c.get("/login", headers={"Tailscale-Funnel-Request": "?1"}).status_code == 400
    with _client(app_ready, TS, ip="100.64.0.5") as c:  # not through tailscale serve on this computer
        assert c.get("/login").status_code == 400


def test_plugin_off_turns_away_every_remote_name(local, app_ready, no_tailscale, auth):
    _ts(no_tailscale, [TS])
    auth.set_remote(hosts=["coldbook.example.internal"])
    with _client(app_ready, "coldbook.example.internal") as c:
        assert c.get("/login").status_code == 200
    auth.set_remote(enabled=False)
    with _client(app_ready, TS) as c:
        assert c.get("/login").status_code == 400
    with _client(app_ready, "coldbook.example.internal") as c:
        assert c.get("/login").status_code == 400


def test_phone_access_is_off_by_default(auth_store):
    from app.services import remote_access

    assert remote_access.settings()["enabled"] is False


def test_sign_in_from_phone_sets_secure_cookie_and_checks_https_origin(local, app_ready, no_tailscale):
    _ts(no_tailscale, [TS])
    assert local.post("/api/auth/setup", json={"password": PW}, headers=H).status_code == 200
    with _client(app_ready, TS) as c:
        r = c.post("/api/auth/login", json={"password": PW}, headers={**H, "Origin": f"https://{TS}"})
        assert r.status_code == 200, r.text
        assert "secure" in r.headers["set-cookie"].lower()
        assert c.get("/api/auth/settings").status_code == 200
        bad = c.post("/api/auth/lock", headers={**H, "Origin": "https://evil.example.com"})
        assert bad.status_code == 403
        # pages redirect within https (no bounce to plain http)
        r = c.get("/accounts/", follow_redirects=False)
        if r.status_code in (301, 302, 307, 308):
            assert r.headers["location"].startswith(("/", f"https://{TS}"))
    # localhost keeps a plain-HTTP cookie
    r = local.post("/api/auth/login", json={"password": PW}, headers=H)
    assert "secure" not in r.headers["set-cookie"].lower()


def test_passkeys_are_per_address(local, app_ready, no_tailscale, auth):
    _ts(no_tailscale, [TS])
    local.post("/api/auth/setup", json={"password": PW}, headers=H)
    # a passkey added on localhost
    with auth._lock:
        d = auth._load()
        d["passkeys"].append({"id": "abc", "public_key": "x", "sign_count": 0, "name": "Touch ID", "created": 1.0,
                              "last_used": None})
        auth._save(d)
    assert local.post("/api/auth/passkey/options", json={"purpose": "login"}, headers=H).status_code == 200
    with _client(app_ready, TS) as c:
        assert c.get("/api/auth/status").json()["passkeys"] == 0
        r = c.post("/api/auth/passkey/options", json={"purpose": "login"}, headers=H)
        assert r.status_code == 400 and "this address" in r.json()["detail"]


def test_settings_allow_and_remove_a_name(local, app_ready, no_tailscale, auth, monkeypatch):
    local.post("/api/auth/setup", json={"password": PW}, headers=H)
    with _client(app_ready, OTHER) as c:
        assert c.get("/login").status_code == 400  # remembered as turned away
    st = local.get("/api/auth/settings").json()["remote"]
    assert st["blocked"]["host"] == OTHER and st["tailscale"] == []
    assert local.put("/api/auth/remote", json={"add_host": "not a host!"}, headers=H).status_code == 400
    r = local.put("/api/auth/remote", json={"add_host": f"https://{OTHER}/"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["remote"]["hosts"] == [OTHER] and r.json()["remote"]["blocked"] is None
    with _client(app_ready, OTHER) as c:
        assert c.get("/login").status_code == 200
    local.put("/api/auth/remote", json={"remove_host": OTHER}, headers=H)
    with _client(app_ready, OTHER) as c:
        assert c.get("/login").status_code == 400


def test_allowing_a_name_needs_a_recent_confirmation(local, app_ready, auth, monkeypatch):
    local.post("/api/auth/setup", json={"password": PW}, headers=H)
    monkeypatch.setattr(auth, "recently_confirmed", lambda tok: False)
    r = local.put("/api/auth/remote", json={"add_host": TS}, headers=H)
    assert r.status_code == 401 and r.headers.get("x-auth") == "step-up"
    assert local.put("/api/auth/remote", json={"enabled": False}, headers=H).status_code == 200  # turning off is fine


def test_split_host():
    from app.services.remote_access import split_host, valid_hostname

    assert split_host("localhost:8787") == "localhost"
    assert split_host("[::1]:8787") == "::1"
    assert split_host("My-Mac.tail1.ts.net.") == "my-mac.tail1.ts.net"
    assert valid_hostname(TS) and not valid_hostname("10.0.0.5") and not valid_hostname("localhost")


# ---------------------------------------------------------------- Phone access plugin (Settings → Plugins)

@pytest.fixture()
def fake_ts(monkeypatch):
    from app.services import tailscale

    state = {"installed": True, "running": True, "serving": False, "calls": []}
    monkeypatch.setattr(tailscale, "summary", lambda: {
        "installed": state["installed"], "running": state["running"], "state": "Running" if state["running"] else "NeedsLogin",
        "needs_login": not state["running"], "name": TS if state["running"] else "", "magicdns": True, "https": True,
        "user": "", "error": ""})
    monkeypatch.setattr(tailscale, "serving", lambda port: state["serving"])

    def on(port):
        state["calls"].append(("on", port)); state["serving"] = True
        return {"ok": True}

    def off(port):
        state["calls"].append(("off", port)); state["serving"] = False
        return {"ok": True}

    monkeypatch.setattr(tailscale, "serve_on", on)
    monkeypatch.setattr(tailscale, "serve_off", off)
    return state


def test_plugin_toggle_drives_phone_access(local, app_ready, auth, fake_ts):
    local.post("/api/auth/setup", json={"password": PW}, headers=H)
    auth.set_remote(enabled=False)
    pl = {p["id"]: p for p in local.get("/api/plugins").json()["plugins"]}
    assert pl["phone_access"]["enabled"] is False
    r = local.put("/api/plugins/phone_access", json={"enabled": True, "acknowledged": True}, headers=H)
    assert r.status_code == 200, r.text
    assert auth.remote_prefs()["enabled"] is True
    local.post("/api/phone/serve", json={"on": True}, headers=H)
    local.put("/api/plugins/phone_access", json={"enabled": False}, headers=H)
    assert auth.remote_prefs()["enabled"] is False
    assert fake_ts["calls"][-1][0] == "off"  # turning the plugin off also stops sharing


def test_phone_status_and_serve(local, app_ready, fake_ts, no_tailscale):
    local.post("/api/auth/setup", json={"password": PW}, headers=H)
    st = local.get("/api/phone").json()
    assert st["enabled"] and st["tailscale"]["running"] and not st["serving"] and st["url"] == f"https://{TS}/"
    r = local.post("/api/phone/serve", json={"on": True}, headers=H)
    assert r.status_code == 200 and r.json()["serving"] is True
    assert fake_ts["calls"] == [("on", 8787)]


def test_sharing_and_plugin_cannot_be_changed_from_the_phone(local, app_ready, fake_ts, no_tailscale):
    _ts(no_tailscale, [TS])
    local.post("/api/auth/setup", json={"password": PW}, headers=H)
    with _client(app_ready, TS) as c:
        c.post("/api/auth/login", json={"password": PW}, headers={**H, "Origin": f"https://{TS}"})
        hdr = {**H, "Origin": f"https://{TS}"}
        assert c.get("/api/phone").json()["local"] is False
        assert c.post("/api/phone/serve", json={"on": False}, headers=hdr).status_code == 403
        assert c.post("/api/phone/open-tailscale", headers=hdr).status_code == 403
        r = c.put("/api/plugins/phone_access", json={"enabled": True, "acknowledged": True}, headers=hdr)
        assert r.status_code == 403
    assert fake_ts["calls"] == []


def test_turning_sharing_on_needs_a_recent_confirmation(local, app_ready, auth, fake_ts, monkeypatch):
    local.post("/api/auth/setup", json={"password": PW}, headers=H)
    monkeypatch.setattr(auth, "recently_confirmed", lambda tok: False)
    r = local.post("/api/phone/serve", json={"on": True}, headers=H)
    assert r.status_code == 401 and r.headers.get("x-auth") == "step-up"
    r = local.put("/api/plugins/phone_access", json={"enabled": True, "acknowledged": True}, headers=H)
    assert r.status_code == 401
    assert fake_ts["calls"] == []


def test_serve_status_parsing(monkeypatch):
    import json as _j

    from app.services import tailscale

    cfg = {"TCP": {"443": {"HTTPS": True}}, "Web": {f"{TS}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8787"}}}}}
    monkeypatch.setattr(tailscale, "run", lambda args, timeout=6: (0, _j.dumps(cfg), ""))
    assert tailscale.serving(8787) is True
    assert tailscale.serving(8788) is False
    monkeypatch.setattr(tailscale, "run", lambda args, timeout=6: (0, "{}", ""))
    assert tailscale.serving(8787) is False


def test_serve_on_returns_the_enable_link(monkeypatch):
    import io

    from app.services import tailscale

    class P:
        def __init__(self, *a, **k):
            self.stdout = io.StringIO("Serve is not enabled on your tailnet.\nTo enable, visit:\n\n  https://login.tailscale.com/f/serve?node=abc123\n")
            self.returncode = None
        def poll(self):
            return None
        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(tailscale, "cli", lambda: "/usr/bin/tailscale")
    monkeypatch.setattr(tailscale.subprocess, "Popen", P)
    monkeypatch.setitem(tailscale._pending, "proc", None)
    r = tailscale.serve_on(8787)
    assert r == {"ok": False, "url": "https://login.tailscale.com/f/serve?node=abc123", "waiting": True}
    assert tailscale.pending()["url"].endswith("abc123")
    tailscale._pending["proc"].kill(); tailscale._pending.update(proc=None, url="")

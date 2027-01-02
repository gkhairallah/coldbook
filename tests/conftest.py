import pytest


class FakeKeychain:
    def __init__(self):
        self.items = {}

    def get(self, name):
        return self.items.get(name)

    def set(self, name, value):
        self.items[name] = value

    def delete(self, name):
        self.items.pop(name, None)

    def get_legacy(self, name):  # keys under the pre-Coldbook service name
        return None


@pytest.fixture(autouse=True)
def fake_keychain(monkeypatch):
    """Never touch the real macOS Keychain from tests."""
    from app.services import accounts

    kc = FakeKeychain()
    monkeypatch.setattr(accounts, "keychain", kc)
    return kc


@pytest.fixture(autouse=True)
def auth_store(monkeypatch, tmp_path):
    """Keep the login file in a temp folder, and let older tests skip signing in.
    tests/test_auth.py turns the lock back on."""
    from app.services import auth

    monkeypatch.setattr(auth, "auth_path", lambda: tmp_path / "auth.json")
    monkeypatch.setattr(auth, "launcher_token_path", lambda: tmp_path / ".launcher_token")
    monkeypatch.setattr(auth, "_cache", None)
    monkeypatch.setattr(auth, "_cache_mtime", -1.0)
    monkeypatch.setattr(auth, "start_sleep_watch", lambda: None)
    monkeypatch.setattr(auth, "BYPASS", True)
    return auth


@pytest.fixture(autouse=True)
def terms_accepted(monkeypatch, tmp_path):
    """The first-run disclaimer counts as accepted in tests; tests/test_terms.py checks the gate."""
    from app.services import terms

    monkeypatch.setattr(terms, "terms_path", lambda: tmp_path / "terms.json")
    monkeypatch.setattr(terms, "_cache", {"version": __import__("app.legal", fromlist=["x"]).TERMS_VERSION})
    return terms


@pytest.fixture(autouse=True)
def no_tailscale(monkeypatch):
    """Never run the real Tailscale CLI from tests; tests that need a name set fake_tailscale.names."""
    from app.services import remote_access

    class Fake:
        names: list[str] = []
        calls = 0

    def read():
        Fake.calls += 1
        return list(Fake.names), bool(Fake.names), "" if Fake.names else "Tailscale isn't installed on this computer"

    monkeypatch.setattr(remote_access, "_read_tailscale", read)
    from app.services import tailscale

    monkeypatch.setattr(tailscale, "cli", lambda: None)
    monkeypatch.setitem(remote_access._detected, "names", [])
    monkeypatch.setitem(remote_access._detected, "at", 0.0)
    monkeypatch.setitem(remote_access._blocked, "host", "")
    return Fake


@pytest.fixture(autouse=True)
def no_copilot_launch(monkeypatch):
    """Never look for or open the real Copilot app; tests/test_copilot_launch.py puts a fake in its place."""
    from app.plugins.copilot_money import launch

    monkeypatch.setattr(launch, "IS_MAC", False)


@pytest.fixture(autouse=True)
def us_region():
    """Tests run as the United States unless they switch; a test that did never leaks into the next one."""
    from app.services import region

    region._code = region.DEFAULT
    yield
    region._code = region.DEFAULT


@pytest.fixture(autouse=True)
def online(monkeypatch):
    """Tests never look for a real connection: they're online unless they set this to False."""
    from app.services import online as mod

    state = {"up": True}
    monkeypatch.setattr(mod, "check", lambda *a, **k: state["up"])
    return state

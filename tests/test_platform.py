"""Windows support: OS wording, sleep detection, local dates, Copilot availability."""
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import create_engine

from app import db, platform_info
from app.plugins.copilot_money import service as copilot
from app.services import auth, trading

WIN = {"os": "windows", **platform_info._WORDS["windows"]}


def test_every_os_has_the_same_words():
    keys = [set(w) for w in platform_info._WORDS.values()]
    assert all(k == keys[0] for k in keys)


def test_sleep_mac_monotonic_paused():
    # macOS: wall clock ran 10 min ahead of a paused monotonic clock
    assert auth.slept_seconds(610, 10) == pytest.approx(600)


def test_sleep_windows_monotonic_keeps_counting():
    # Windows: both clocks advanced 10 min, but a 10 s tick took 10 min
    assert auth.slept_seconds(610, 610) == pytest.approx(600)


def test_no_sleep_on_normal_tick():
    assert auth.slept_seconds(10.2, 10.1) < 30


def test_day_has_no_platform_specific_strftime():
    d = datetime(2026, 12, 8, 18, 0, tzinfo=timezone.utc)
    out = trading._day(d)
    assert out.split()[0] in {"Dec"} and out.split()[1].isdigit() and not out.split()[1].startswith("0")


def test_copilot_hidden_on_windows(monkeypatch, tmp_path):
    monkeypatch.delenv("COPILOT_DATA_DIR", raising=False)
    monkeypatch.setattr(copilot, "P", WIN)
    monkeypatch.setattr(copilot.copilot_local, "DEFAULT_ROOT", tmp_path)  # even if a folder existed
    assert copilot.available() is False
    monkeypatch.setenv("COPILOT_DATA_DIR", str(tmp_path))
    assert copilot.available() is True


@pytest.fixture()
def win_client(monkeypatch, tmp_path):
    from app import main, scheduler
    from app.api import auth as auth_api, routes
    from app.config import get_settings

    dbfile = tmp_path / "crypto.db"
    monkeypatch.setattr(get_settings(), "DATABASE_PATH", dbfile)
    db.set_engine(create_engine(f"sqlite:///{dbfile}", connect_args={"check_same_thread": False}))
    db.init_db()
    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(scheduler, "reschedule", lambda *a: None)
    monkeypatch.setitem(routes.templates.env.globals, "P", WIN)
    monkeypatch.setitem(auth_api.templates.env.globals, "P", WIN)
    with TestClient(main.app, base_url="http://localhost:8787") as c:
        yield c


@pytest.mark.parametrize("path", ["/", "/login", "/tax"])
def test_pages_say_windows_things_on_windows(win_client, path):
    r = win_client.get(path, follow_redirects=False)
    assert r.status_code == 200, (path, r.status_code)
    html = r.text
    for mac_word in ("Keychain", "Touch ID", "this Mac", "the Mac", "Dock", "macOS", "reset_login.sh", "Terminal"):
        assert mac_word not in html, (path, mac_word)
    assert "{{" not in html

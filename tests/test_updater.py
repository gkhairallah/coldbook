"""Update now: what is refused before anything changes, and the helper's swap and undo on a small stand-in app.
tests/update_trial.py runs the whole thing on real copies."""
import json
import sqlite3
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import create_engine
from sqlmodel.pool import StaticPool

from app import db, demo, main, scheduler
from app.api import auth as auth_api
from app.services import trading, update_helper, updater

H = {"X-Requested-With": "coldbook"}
GOOD = {"Coldbook/app/main.py": "x", "Coldbook/app/services/update_helper.py": "x", "Coldbook/uv.lock": "x",
        "Coldbook/pyproject.toml": 'version = "2.0.0"\n', "Coldbook/data/.gitkeep": ""}


@pytest.fixture
def root(tmp_path, monkeypatch):
    (tmp_path / "app").mkdir()
    monkeypatch.setattr(updater, "ROOT", tmp_path)
    monkeypatch.setattr(updater, "DIR", tmp_path / "data" / "updates")
    monkeypatch.setattr(updater, "_job", {"state": "idle", "step": "", "error": None, "to": None})
    updater.DIR.mkdir(parents=True)
    return tmp_path


@pytest.fixture
def client(root, monkeypatch):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    db.set_engine(eng)
    db.init_db()
    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(updater.threading, "Thread", lambda **k: type("T", (), {"start": lambda self: None})())
    with TestClient(main.app, base_url="http://127.0.0.1:8787", headers=H) as c:
        yield c


def _zip(path, files, link=None):
    with zipfile.ZipFile(path, "w") as z:
        for n, t in files.items():
            z.writestr(n, t)
        if link:
            i = zipfile.ZipInfo(link)
            i.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(i, "/etc/passwd")
    return path


def test_unpack_takes_a_release(tmp_path):
    updater.unpack(_zip(tmp_path / "a.zip", GOOD), tmp_path / "out", "2.0.0")
    assert (tmp_path / "out/app/main.py").exists()


@pytest.mark.parametrize("extra,link", [
    ({"Coldbook/../evil.py": "x"}, None), ({"/etc/evil": "x"}, None), ({"Coldbook/data/crypto.db": "x"}, None),
    ({"Coldbook/.env": "x"}, None), ({"Coldbook/other.txt": "x"}, None), ({"Second/app/main.py": "x"}, None),
    ({"Coldbook/app\\..\\..\\evil.py": "x"}, None), ({}, "Coldbook/app/link")])
def test_unpack_refuses_anything_odd(tmp_path, extra, link):
    z = _zip(tmp_path / "a.zip", GOOD | extra, link)
    with pytest.raises(updater.CannotUpdate):
        updater.unpack(z, tmp_path / "out", "2.0.0")
    assert not (tmp_path / "out").exists()


def test_unpack_refuses_another_version(tmp_path):
    with pytest.raises(updater.CannotUpdate):
        updater.unpack(_zip(tmp_path / "a.zip", GOOD), tmp_path / "out", "2.0.1")


def test_own_version_in_the_lock_file_is_not_a_library_change(root):
    stage = root / "stage"
    stage.mkdir()
    lock = '[[package]]\nname = "coldbook"\nversion = "{}"\n[[package]]\nname = "httpx"\nversion = "{}"\n'
    (root / "uv.lock").write_text(lock.format("1.0.0", "1"))
    (stage / "uv.lock").write_text(lock.format("2.0.0", "1"))
    assert not updater.libs_changed(stage)
    (stage / "uv.lock").write_text(lock.format("2.0.0", "2"))
    assert updater.libs_changed(stage)


def test_who_can_update(client, root, monkeypatch):
    assert client.post("/api/updates/install").json()["state"] == "running"
    assert client.get("/api/about").json()["update"]["cant_install"] is None
    phone = client.post("/api/updates/install", headers={"X-Forwarded-For": "100.64.0.2"})
    assert phone.status_code == 403
    (root / ".git").mkdir()
    assert client.post("/api/updates/install").status_code == 409
    assert "git pull" in client.get("/api/about").json()["update"]["cant_install"]
    monkeypatch.setattr(demo, "ACTIVE", True)
    assert demo.blocked_reason("POST", "/api/updates/install")


def test_update_needs_step_up(client, monkeypatch):
    monkeypatch.setattr(auth_api.auth, "BYPASS", False)
    monkeypatch.setattr(main, "_gate", lambda request: None)
    r = client.post("/api/updates/install")
    assert r.status_code == 401 and r.headers["X-Auth"] == "step-up"


def test_no_buys_until_the_new_version_is_confirmed(root, monkeypatch):
    asked = []
    monkeypatch.setattr(trading, "trade_portfolios", lambda: asked.append(1) or [])
    p = updater.DIR / "pending.json"
    p.write_text(json.dumps({"phase": "probation", "at": time.time()}))
    scheduler.run_trade_tick()
    assert not asked
    p.write_text(json.dumps({"phase": "probation", "at": time.time() - 700}))  # the helper died: don't hold forever
    scheduler.run_trade_tick()
    assert asked
    updater.sweep()
    assert updater.last_result()["state"] == "broken" and not p.exists()


@pytest.mark.parametrize("phase,age,starts", [("swapping", 0, False), ("swapping", 700, True), ("probation", 0, True)])
def test_no_start_on_half_swapped_files(tmp_path, phase, age, starts):
    (tmp_path / "app").mkdir()
    (tmp_path / "app/__init__.py").write_text(Path(main.__file__).with_name("__init__.py").read_text())
    (tmp_path / "data/updates").mkdir(parents=True)
    (tmp_path / "data/updates/pending.json").write_text(json.dumps({"phase": phase, "at": time.time() - age}))
    r = subprocess.run([sys.executable, "-c", "import app; print('up')"], cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0 and ("up" in r.stdout) is starts


@pytest.fixture
def swap(tmp_path, monkeypatch):
    """An installed copy (app/a.py, a database, a .venv) and a staged version that changes a.py and adds b.py."""
    root, stage = tmp_path / "inst", tmp_path / "stage"
    for f, t in {"app/a.py": "old", "app/same.py": "same", ".env": "mine", ".venv/marker": "old libs"}.items():
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        (root / f).write_text(t)
    for f, t in {"app/a.py": "new", "app/same.py": "same", "app/b.py": "added", ".env": "theirs", "data/x": "theirs"}.items():
        (stage / f).parent.mkdir(parents=True, exist_ok=True)
        (stage / f).write_text(t)
    (root / "data/updates").mkdir(parents=True)
    with sqlite3.connect(root / "data/crypto.db") as c:
        c.execute("create table mine(x)")
    u = update_helper.Update({"root": str(root), "stage": str(stage), "from": "1", "to": "2", "pid": 0, "port": 1,
                              "db": str(root / "data/crypto.db"), "backup": str(root / "data/backups/crypto-before-2-x.db"),
                              "sync_libs": True, "uv": "uv", "argv": [], "launchd": None})
    monkeypatch.setattr(u, "wait_stopped", lambda: None)
    monkeypatch.setattr(u, "kill_new", lambda: None)
    monkeypatch.setattr(update_helper.time, "sleep", lambda s: None)
    monkeypatch.setattr(update_helper.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))

    def new_start():
        if not u.started:  # the new version changes the database as it starts
            with sqlite3.connect(root / "data/crypto.db") as c:
                c.execute("create table theirs(x)")
        u.started = True
    monkeypatch.setattr(u, "start", new_start)
    return u, root


def _tables(p):
    with sqlite3.connect(p) as c:
        return {r[0] for r in c.execute("select name from sqlite_master")}


def test_swap(swap, monkeypatch):
    u, root = swap
    monkeypatch.setattr(u, "wait_up", lambda v: None)
    assert u.run()
    assert (root / "app/a.py").read_text() == "new" and (root / "app/b.py").exists()
    assert (root / ".env").read_text() == "mine" and not (root / "data/x").exists()  # yours stay yours
    assert (root / "data/updates/previous/app/a.py").read_text() == "old"
    assert _tables(u.backup) == {"mine"}
    assert not (root / "data/updates/pending.json").exists() and not (root / ".venv.previous").exists()


def test_undo_puts_everything_back(swap, monkeypatch):
    u, root = swap

    def wait_up(v):
        if v:
            raise update_helper.Failed("The new version didn't start in time.")
    monkeypatch.setattr(u, "wait_up", wait_up)
    assert not u.run()
    assert (root / "app/a.py").read_text() == "old" and not (root / "app/b.py").exists()
    assert (root / ".venv/marker").read_text() == "old libs"
    assert _tables(root / "data/crypto.db") == {"mine"}
    assert _tables(root / "data/backups/crypto-failed-update-2-x.db") == {"mine", "theirs"}
    assert json.loads((root / "data/updates/result.json").read_text())["state"] == "undone"
    assert not (root / "data/updates/pending.json").exists()


def test_every_packaged_file_is_accepted():
    """A top-level name package.sh ships but updater.TOP lacks would make installed copies refuse the release."""
    text = (Path(main.__file__).parent.parent / "scripts/package.sh").read_text().replace("$APP_NAME", "Coldbook")
    lists = text.split("INCLUDE=(")[1].split(")")[0] + " " + text.split("for p in LICENSE")[1].split(";")[0] + " LICENSE"
    import shlex
    names = set(shlex.split(lists))
    assert len(names) > 12 and names <= updater.TOP

"""Housekeeping: weekly automatic backups (keep the newest 8, never touch other backups), and the alert when a
source keeps failing to sync."""
import sqlite3
from datetime import datetime, timedelta

from sqlmodel import Session, SQLModel, create_engine
from sqlmodel.pool import StaticPool

from app.config import get_settings
from app.services import backups
from app.services import sync as sync_mod


def _db(tmp_path, monkeypatch):
    f = tmp_path / "crypto.db"
    con = sqlite3.connect(f)
    con.execute("create table t (x)")
    con.execute("insert into t values (42)")
    con.commit()
    con.close()
    monkeypatch.setattr(get_settings(), "DATABASE_PATH", f)


def test_weekly_backup_keeps_the_newest_eight(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    folder = tmp_path / "backups"
    folder.mkdir()
    (folder / "crypto-2026-01-01-120000.db").write_bytes(b"reset backup")  # Reset's: never removed
    t0 = datetime(2026, 9, 1, 3, 0)
    made = backups.run_auto(folder, now=t0)
    assert made and sqlite3.connect(made).execute("select x from t").fetchone() == (42,)
    assert backups.run_auto(folder, now=t0 + timedelta(days=6)) is None  # not a week yet
    for k in range(1, 12):
        assert backups.run_auto(folder, now=t0 + timedelta(days=7 * k)) is not None
    names = [p.name for p in backups.autos(folder)]
    assert len(names) == backups.AUTO_KEEP and names[0] == "crypto-auto-2026-11-17-030000.db"
    assert (folder / "crypto-2026-01-01-120000.db").exists()
    st = backups.status(folder, True)
    assert st["count"] == 8 and st["latest"].startswith("2026-11-17") and st["next"].startswith("2026-11-24")


def test_auto_backup_switch(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app import db, main, scheduler
    from app.api import data as data_mod

    _db(tmp_path, monkeypatch)
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    db.set_engine(eng)
    db.init_db()
    monkeypatch.setattr(data_mod, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(scheduler, "start", lambda: None)
    with TestClient(main.app, base_url="http://127.0.0.1:8787", headers={"X-Requested-With": "coldbook"}) as c:
        assert c.get("/api/data/auto-backup").json()["on"] is True
        r = c.put("/api/data/auto-backup", json={"on": False}).json()
        assert r["on"] is False and r["count"] == 0
        scheduler.run_auto_backup()
        assert not backups.autos(tmp_path / "backups")  # off: nothing made
        r = c.put("/api/data/auto-backup", json={"on": True}).json()
        assert r["on"] is True and r["count"] == 1  # turning it on makes the first one


def _session():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    return Session(eng)


def test_alert_after_three_failed_syncs_in_a_row():
    with _session() as s:
        for _ in range(2):
            sync_mod._record_streaks(s, {"COINBASE": "401 Unauthorized", "BTC": "timeout"}, None)
        assert sync_mod.failure_alerts(s) == []
        sync_mod._record_streaks(s, {"COINBASE": "401 Unauthorized"}, None)  # BTC worked this time
        alerts = sync_mod.failure_alerts(s)
        assert [(a["name"], a["count"], a["error"]) for a in alerts] == [("Coinbase", 3, "401 Unauthorized")]
        sync_mod._record_streaks(s, {"COINBASE": "401"}, None)
        sync_mod._record_streaks(s, {}, "Keychain locked")  # the whole sync failed: Coinbase wasn't tried
        assert sync_mod.failure_alerts(s) == []
        for _ in range(3):
            sync_mod._record_streaks(s, {}, "Keychain locked")
        assert [a["name"] for a in sync_mod.failure_alerts(s)] == ["Sync"]
        sync_mod._record_streaks(s, {}, None)  # a clean sync clears everything
        assert sync_mod.failure_alerts(s) == []

"""Backups of the local database.

Three kinds, all in data/backups/, all a consistent copy of data/crypto.db (SQLite's backup API, so anything still
in the WAL is included), readable by you only (0600):

  crypto-<stamp>.db       saved by Reset before it erases anything (app/api/data.py), kept until you delete it;
  crypto-auto-<stamp>.db  automatic, once a week (scheduler.run_auto_backup), the newest AUTO_KEEP kept;
  a download              made on request and never kept on disk (it needs a fresh password or passkey).

Automatic backups are on unless the setting `backup:auto` is "0" (Settings → Sync and data). They never run in demo
mode (the demo database is a copy of the shipped sample). Keys are never in a backup: they live in the keychain.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from app.config import ROOT, get_settings

log = logging.getLogger(__name__)

BACKUP_DIR = ROOT / "data" / "backups"
AUTO_PREFIX = "crypto-auto-"
AUTO_KEEP = 8  # about two months of weekly copies
AUTO_EVERY = timedelta(days=7)
SETTING = "backup:auto"  # "0" = off; anything else (or no row) = on


def copy_database(dest: Path) -> Path:
    """Consistent copy of the live database (includes anything still in the WAL)."""
    src_path = get_settings().DATABASE_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(src_path)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    dest.chmod(0o600)
    return dest


def stamp(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d-%H%M%S")


def autos(folder: Path) -> list[Path]:
    """The automatic backups, newest first (the stamp in the name sorts by date)."""
    return sorted(folder.glob(AUTO_PREFIX + "*.db"), reverse=True) if folder.exists() else []


def _made(p: Path) -> datetime | None:
    try:
        return datetime.strptime(p.name[len(AUTO_PREFIX):-3], "%Y-%m-%d-%H%M%S")
    except ValueError:
        return None


def latest_auto(folder: Path) -> datetime | None:
    return next((d for d in map(_made, autos(folder)) if d), None)


def auto_due(folder: Path, now: datetime | None = None) -> bool:
    last = latest_auto(folder)
    return last is None or (now or datetime.now()) - last >= AUTO_EVERY


def run_auto(folder: Path, now: datetime | None = None, force: bool = False) -> Path | None:
    """Make this week's automatic backup if it's due, then keep only the newest AUTO_KEEP. Returns the new file,
    or None when none was due. Other backups (Reset's, ones you copied there) are never touched."""
    now = now or datetime.now()
    if not force and not auto_due(folder, now):
        return None
    dest = copy_database(folder / f"{AUTO_PREFIX}{stamp(now)}.db")
    for old in autos(folder)[AUTO_KEEP:]:
        try:
            old.unlink()
        except OSError:
            log.warning("Couldn't remove an old automatic backup: %s", old.name)
    log.info("Automatic backup saved: %s", dest.name)
    return dest


def status(folder: Path, on: bool) -> dict:
    last = latest_auto(folder)
    return {"on": on, "every_days": AUTO_EVERY.days, "keep": AUTO_KEEP, "count": len(autos(folder)),
            "latest": last.isoformat(timespec="minutes") if last else None,
            "next": (last + AUTO_EVERY).isoformat(timespec="minutes") if on and last else None}

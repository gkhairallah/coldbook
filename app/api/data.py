"""Back up and reset the local database (Settings → Sync and data → Danger zone).

Reset always saves a backup to data/backups/ first. It wipes every table (blockchain and Coinbase history,
your manual accounts, properties, metals, tax imports, the net worth history, the accounts, transactions,
categories and tags of the Accounts page, preferences) and clears the logs.
The net worth history (the `snapshot` table) is your own record of past days: a backup holds it, only Reset
clears it, and rebuilding synced data (app/db.py init_db) never touches it. The same goes for the Accounts page
tables (app/services/ledger.py), the list of Excel imports (`importbatch`), the saved mappings of the import
wizard (`importrecipe`) and the linked workbook (a `setting`
row; the workbook file itself is never touched). Keychain keys are
removed only when asked. To restore a backup: stop the server, copy the backup over data/crypto.db, delete
data/crypto.db-wal and data/crypto.db-shm if present, and start the app again.
"""
from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from app.api.auth import require_recent_auth
from fastapi import APIRouter, Depends, BackgroundTasks, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import inspect, text
from sqlmodel import Session, select

from app.config import ROOT
from app.db import get_engine, init_db
from app.models import SendRequest, Setting, TradeOrder
from app.services import accounts as acc
from app.services import backups, region
from app.services import sync as sync_mod

log = logging.getLogger(__name__)
STEP_UP = Depends(require_recent_auth)  # confirm with password or passkey within 5 minutes
router = APIRouter(prefix="/api/data")

DATA_DIR = ROOT / "data"
BACKUP_DIR = DATA_DIR / "backups"
LOG_FILES = ("app.log", "app.log.1", "app.log.2", "launcher.log")
CONFIRM_WORD = "RESET"


def keychain_items() -> list[str]:
    """Every Keychain item this app writes (service "coldbook")."""
    from app.services.properties import RENTCAST_ITEM

    from app.plugins.ai_import.service import KEY_ITEM as AI_ITEM

    from app.plugins.plaid.service import keychain_names as plaid_items

    items = [acc.LEDGER_ITEM, acc.LEGACY_ITEM, acc.CB_NAME_ITEM, acc.CB_KEY_ITEM, acc.BLOCKSCOUT_ITEM,
             RENTCAST_ITEM, AI_ITEM]
    items += plaid_items()
    from app.services.metals_pcgs import TOKEN_ITEM as PCGS_ITEM

    items.append(PCGS_ITEM)
    for name_item, key_item, *_ in acc.WRITE_ROLES.values():
        items += [name_item, key_item]
    return items


def _backup_to(dest: Path) -> Path:
    return backups.copy_database(dest)


def _stamp() -> str:
    return backups.stamp()


def _auto_on(s: Session) -> bool:
    row = s.get(Setting, backups.SETTING)
    return not (row and row.value == "0")


@router.get("/backups")
def list_backups():
    files = sorted(BACKUP_DIR.glob("crypto-*.db"), reverse=True) if BACKUP_DIR.exists() else []
    return {"folder": "data/backups", "backups": [{"name": f.name, "bytes": f.stat().st_size} for f in files[:10]]}


@router.post("/backup/confirm", dependencies=[STEP_UP])
def confirm_backup():
    """Asks for your password or passkey (step-up) before a download: a backup holds everything you've stored.
    The page calls this first, then downloads, within the 5 minutes a confirmation lasts."""
    return {"ok": True}


@router.get("/backup", dependencies=[STEP_UP])
def download_backup(background: BackgroundTasks):
    """A fresh backup as a download. Not kept on disk; use it to keep a copy somewhere safe. Needs a fresh
    password or passkey (step-up): the file holds everything you've stored, so a session left open on this
    computer isn't enough to carry it away."""
    tmp = Path(tempfile.mkdtemp()) / f"crypto-backup-{_stamp()}.db"
    _backup_to(tmp)
    background.add_task(lambda: (tmp.unlink(missing_ok=True), tmp.parent.rmdir()))
    return FileResponse(tmp, media_type="application/x-sqlite3", filename=tmp.name)


@router.get("/auto-backup")
def auto_backup_status():
    with Session(get_engine()) as s:
        return backups.status(BACKUP_DIR, _auto_on(s))


class AutoBackupBody(BaseModel):
    on: bool


@router.put("/auto-backup")
def set_auto_backup(body: AutoBackupBody):
    """Weekly automatic backups on or off. Turning them on makes the first one right away when none is recent."""
    with Session(get_engine()) as s:
        row = s.get(Setting, backups.SETTING) or Setting(key=backups.SETTING, value="1")
        row.value = "1" if body.on else "0"
        s.add(row)
        s.commit()
    if body.on:
        backups.run_auto(BACKUP_DIR)
    return backups.status(BACKUP_DIR, body.on)


class ResetBody(BaseModel):
    confirm: str
    remove_keys: bool = False


def _blockers(s: Session) -> list[str]:
    out = []
    if s.exec(select(TradeOrder).where(TradeOrder.status == "working")).first():
        out.append("a buy order is still open")
    if s.exec(select(SendRequest).where(SendRequest.status == "pending")).first():
        out.append("a send is still being confirmed by Coinbase")
    return out


@router.post("/reset", dependencies=[STEP_UP])
def reset_database(body: ResetBody):
    if body.confirm.strip() != CONFIRM_WORD:
        raise HTTPException(400, f"Type {CONFIRM_WORD} to confirm.")
    engine = get_engine()
    with Session(engine) as s:
        blockers = _blockers(s)
    if blockers:
        raise HTTPException(409, "Not reset: " + " and ".join(blockers) + ". Wait for it to finish or cancel it first.")
    # Hold the sync lock so no sync writes while the tables are dropped.
    if not sync_mod._sync_lock.acquire(blocking=False):
        raise HTTPException(409, "A sync is running. Try again when it finishes.")
    try:
        with Session(engine) as s:  # read before the tables go: which keychain items hold location names
            from app.services import metal_locations

            location_items = metal_locations.keychain_names(s)
            country = region.chosen(s)
        backup = _backup_to(BACKUP_DIR / f"crypto-{_stamp()}.db")
        with engine.begin() as conn:
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            for t in inspect(conn).get_table_names():
                conn.execute(text(f'DROP TABLE IF EXISTS "{t}"'))
            conn.execute(text("PRAGMA foreign_keys=ON"))
        try:  # so the old rows don't linger in free pages of the file
            with engine.connect() as conn:
                conn.exec_driver_sql("VACUUM")
                conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            log.warning("VACUUM after reset failed; old rows may remain in free pages until the next VACUUM")
        init_db()
        if country:  # where you live isn't data to wipe: the welcome page only asks once
            with Session(engine) as s:
                region.save(s, country)
    finally:
        sync_mod._sync_lock.release()

    removed = 0
    if body.remove_keys:
        for item in keychain_items() + location_items:
            try:
                if acc.keychain.get(item) is not None:
                    acc.keychain.delete(item)
                    removed += 1
            except acc.KeychainUnavailable:
                pass
        # A full wipe (for handing the app to someone else) also clears the login: the next
        # visit asks to create a password. A plain reset keeps you signed in.
        from app.services import auth

        auth.reset_login()

    for name in LOG_FILES:
        p = DATA_DIR / name
        if p.exists():
            p.write_text("", encoding="utf-8")
    log.info("Database reset from Settings (backup saved, %d Keychain item(s) removed)", removed)
    return {"reset": True, "backup": f"data/backups/{backup.name}", "keys_removed": removed}

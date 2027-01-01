"""Background jobs (APScheduler, in-process): sync, property estimates, the trading tick, and history snapshots."""
from __future__ import annotations

import logging
import threading

from apscheduler.schedulers.background import BackgroundScheduler
from datetime import datetime, timedelta, timezone

from sqlmodel import Session, select

from app.config import get_settings
from app.db import get_engine
from app.models import SendRequest, TradeOrder

log = logging.getLogger(__name__)
scheduler = BackgroundScheduler(timezone="UTC")


def run_ledger_sync(full_scan: bool = False) -> None:
    """Sync every configured account (all coins). Errors end up in SyncState, never raised."""
    from app.services.sync import run_sync

    settings = get_settings()
    with Session(get_engine()) as s:
        st = run_sync(s, settings, full_scan=full_scan)
        ok, offline = st.status == "ok", st.status == "offline"
    if offline:
        _retry_when_online()
    elif scheduler.get_job(ONLINE_RETRY):
        scheduler.remove_job(ONLINE_RETRY)
    if ok:
        run_history_snapshot()  # today's values, fresh from the sync


ONLINE_RETRY = "online_retry"


def _retry_when_online(tries: int = 0) -> None:
    """Look for the connection again in 1, 2, then every 5 minutes. No limit on how late it may run: a laptop that
    slept in between still syncs when it wakes."""
    if scheduler.running:
        scheduler.add_job(run_online_retry, "date", args=[tries], id=ONLINE_RETRY, replace_existing=True,
                          misfire_grace_time=None,
                          run_date=datetime.now(timezone.utc) + timedelta(minutes=(1, 2, 5)[min(tries, 2)]))


def run_online_retry(tries: int = 0) -> None:
    """After a sync without a connection: sync as soon as it's back."""
    from app.services import online
    from app.services.sync import sync_in_progress

    if sync_in_progress():
        return  # that one plans the next try itself if it finds no connection
    if online.check():
        run_ledger_sync()
    else:
        _retry_when_online(tries + 1)


def _was_offline() -> bool:
    from app.models import Source, SyncState

    with Session(get_engine()) as s:
        st = s.get(SyncState, Source.LEDGER)
        return st is not None and st.status == "offline"


def trigger_ledger_sync_async() -> None:
    threading.Thread(target=run_ledger_sync, name="ledger-sync", daemon=True).start()


def run_history_snapshot() -> None:
    """Record today's net worth items (app/services/history.py); the first time, rebuild the past too.
    Runs after every successful sync and a few times a day, so a day is never missed while the app runs."""
    from app.services import fx, history
    from app.services.sync import sync_in_progress

    try:
        if sync_in_progress():
            return  # balances are being rewritten; the sync takes the snapshot when it finishes
        with Session(get_engine()) as s:
            fx.refresh(s)  # Canada: the daily exchange rates history needs (nothing in the US)
            if history.backfill_needed(s):
                history.backfill(s)
            else:
                history.redraw_ledger_once(s)  # accounts added after the backfill ran (once, 0.8.10)
            history.take_snapshot(s)
    except Exception:
        log.exception("History snapshot failed")


def run_property_refresh() -> None:
    """RentCast estimates, separate from the full sync: each property at most every 30 days, and never
    beyond the monthly call budget (see app/services/properties.py)."""
    from app.services import home_costs
    from app.services.properties import refresh_all_hpi, refresh_due

    try:
        with Session(get_engine()) as s:
            refresh_all_hpi(s)  # FHFA index: free, cached for a week
            n, taxes = refresh_due(s), home_costs.refresh_due(s)
        if n or taxes:
            log.info("RentCast: %d property estimate(s) and %d tax record(s) refreshed", n, taxes)
    except Exception:
        log.exception("Property refresh failed")


def run_auto_backup() -> None:
    """Once a day: the weekly automatic backup when it's due (app/services/backups.py). Never in demo mode."""
    from app import demo
    from app.api import data as data_api
    from app.services import backups

    if demo.ACTIVE:
        return
    try:
        with Session(get_engine()) as s:
            on = data_api._auto_on(s)
        if on:
            backups.run_auto(data_api.BACKUP_DIR)
    except Exception:
        log.exception("Automatic backup failed")


def run_update_check() -> None:
    """Ask GitHub for the latest version, at most about once a day and only while the check is on
    (app/services/updates.py). A failure stays quiet: the next run tries again."""
    from app.services import updates

    try:
        with Session(get_engine()) as s:
            if updates.due(s):
                updates.check(s)
    except updates.UpdateError as exc:
        log.info("Update check failed: %s", exc)
    except Exception:
        log.exception("Update check failed")


def trigger_property_refresh_async() -> None:
    threading.Thread(target=run_property_refresh, name="property-refresh", daemon=True).start()


def run_trade_tick() -> None:
    """Every minute: follow open buys and sends, and run DCA plans that are due. Uses only the
    Trade / Transfer keys; does nothing when neither is saved."""
    from app.services import accounts as acc
    from app.services import region, trading, transfers, updater

    if not region.has("coinbase"):  # switched off in your country: recurring buys wait until you switch back
        return
    if updater.on_probation():  # just updated, not confirmed yet: the next tick follows in a minute
        return
    try:
        can_trade = bool(trading.trade_portfolios())
        if not (can_trade or acc.write_credentials("transfer")):
            return
        with Session(get_engine()) as s:
            before = {o.id for o in s.exec(select(TradeOrder).where(TradeOrder.status == "working")).all()}
            if can_trade:
                trading.run_due_plans(s)
                trading.tick(s)
            pend = {r.id for r in s.exec(select(SendRequest).where(SendRequest.status == "pending")).all()}
            if acc.write_credentials("transfer"):
                transfers.tick_sends(s)
            sent = [r for r in s.exec(select(SendRequest).where(SendRequest.id.in_(pend))).all()
                    if r.status == "completed"] if pend else []
            done = [o for o in s.exec(select(TradeOrder).where(TradeOrder.id.in_(before))).all()
                    if o.status != "working" and o.filled_base not in ("0", "")] if before else []
        if done or sent:
            trigger_ledger_sync_async()  # bring the new coins into balances and cost basis
        if sent:
            # Coinbase marks a send done once it's broadcast; the Ledger sees it on-chain a bit later.
            for minutes in (15, 45):
                scheduler.add_job(run_ledger_sync, "date", run_date=datetime.now(timezone.utc) + timedelta(minutes=minutes),
                                  id=f"after_send_{minutes}", replace_existing=True)
    except Exception:
        log.exception("Trading tick failed")


def trigger_trade_tick_soon() -> None:
    if scheduler.running:
        scheduler.add_job(run_trade_tick, "date", id="trade_tick_soon", replace_existing=True,
                          run_date=datetime.now(timezone.utc) + timedelta(seconds=20))


def sync_interval_minutes() -> int:
    from app.services.accounts import pref

    with Session(get_engine()) as s:
        return pref(s, "sync_interval", get_settings().SYNC_INTERVAL_MINUTES)


def _next_sync(minutes: int) -> datetime:
    """`minutes` after the last sync, not after this start: restarting often must not keep putting it off."""
    from app.models import Source, SyncState

    now = datetime.now(timezone.utc)
    with Session(get_engine()) as s:
        st = s.get(SyncState, Source.LEDGER)
        last = st.last_started if st else None
    if last is None:
        return now + timedelta(minutes=minutes)
    last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
    return min(max(last + timedelta(minutes=minutes), now + timedelta(minutes=1)), now + timedelta(minutes=minutes))


def reschedule(minutes: int | None = None) -> None:
    minutes = sync_interval_minutes() if minutes is None else minutes
    if scheduler.get_job("ledger_sync"):
        scheduler.remove_job("ledger_sync")
    if minutes > 0:
        scheduler.add_job(run_ledger_sync, "interval", minutes=minutes, id="ledger_sync",
                          max_instances=1, coalesce=True, replace_existing=True, next_run_time=_next_sync(minutes))


def start() -> None:
    if not scheduler.running:
        scheduler.start()
    reschedule()
    if _was_offline():
        _retry_when_online()
    # Soon after start, then daily; only a value not checked in 30 days or a tax record in 90 uses a RentCast call.
    scheduler.add_job(run_property_refresh, "interval", hours=24, id="property_refresh", max_instances=1,
                      coalesce=True, replace_existing=True,
                      next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2))
    scheduler.add_job(run_trade_tick, "interval", seconds=60, id="trade_tick", max_instances=1, coalesce=True,
                      replace_existing=True)
    # Weekly backup: checked a few minutes after start, then daily; it only copies when a week has passed.
    scheduler.add_job(run_auto_backup, "interval", hours=24, id="auto_backup", max_instances=1, coalesce=True,
                      replace_existing=True, next_run_time=datetime.now(timezone.utc) + timedelta(minutes=3))
    # New version? Looked at a minute after start, then every 6 hours; it only asks when a day has passed.
    scheduler.add_job(run_update_check, "interval", hours=6, id="update_check", max_instances=1, coalesce=True,
                      replace_existing=True, next_run_time=datetime.now(timezone.utc) + timedelta(minutes=1))
    # History: shortly after start (also rebuilds the past once), then every few hours; each run updates the
    # day's rows in place, so the last one before midnight is what the day keeps.
    scheduler.add_job(run_history_snapshot, "interval", hours=3, id="history_snapshot", max_instances=1,
                      coalesce=True, replace_existing=True,
                      next_run_time=datetime.now(timezone.utc) + timedelta(seconds=45))


def stop() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)

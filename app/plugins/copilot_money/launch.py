"""Opens the Copilot Money Mac app, hidden, before a sync reads its data.

Coldbook reads the copy of the data that the Copilot app keeps on this Mac, and only that app brings the copy up to
date. While it is closed, a change made on a phone stays invisible here however often Coldbook syncs. A running
Copilot keeps its copy current by itself, also while its lock screen waits for Touch ID, so there is nothing to do
then. When it isn't running, `refresh` starts it in the background (`open -g -j`: no window in front, nothing is
clicked, unlocked or read from the screen) and waits until the copy has caught up, at most WAIT seconds. It stays
open afterwards. Whatever goes wrong here, the sync goes on and reads the copy as it is.
"""
from __future__ import annotations

import logging
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from app.platform_info import IS_MAC
from app.plugins.copilot_money import reader

log = logging.getLogger(__name__)

BUNDLE = "com.copilot.production"
WAIT = 20.0  # seconds a sync waits for a Copilot it just opened
QUIET = 2.0  # the copy counts as caught up once nothing was written for this long after the first news
POLL = 0.5
SKEW = timedelta(minutes=1)  # Copilot's server and this Mac may disagree about the time


def _run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=10, check=False)


def running() -> bool:
    return bool(_run(["/usr/bin/lsappinfo", "find", f"bundleid={BUNDLE}"]).stdout.strip())


def _size(folder: Path) -> int:
    return sum(p.stat().st_size for p in folder.glob("*.log"))


def refresh(root: Path, progress: Callable[[str], None] = lambda msg: None) -> str:
    """"running" (was open already), "opened" (opened, and its copy caught up), "timeout" (opened, no news in time),
    "failed" (couldn't be opened) or "unsupported" (not a Mac). Never raises."""
    if not IS_MAC:
        return "unsupported"
    try:
        if running():
            return "running"
        folder = reader.find_db(root)
        before = reader.log_refreshed_at(folder)
        started = datetime.now(timezone.utc)
        progress("opening the Copilot app for the latest data")
        if _run(["/usr/bin/open", "-g", "-j", "-b", BUNDLE]).returncode != 0:
            log.warning("Copilot couldn't be opened; reading its data as it is")
            return "failed"
        # Opening writes the old time once more before anything new arrives, so only a later one is news.
        news = max(started - SKEW, before) if before else started - SKEW
        out = _wait(folder, news)
        log.info("Copilot was opened in the background: %s", "up to date" if out == "opened" else "no news in time")
        return out
    except Exception as exc:  # no permission, no database yet, a command that hangs: the read itself reports it
        log.warning("Copilot couldn't be refreshed first: %s", type(exc).__name__)
        return "failed"


def _wait(folder: Path, news: datetime) -> str:
    end = time.monotonic() + WAIT
    size, since = -1, time.monotonic()
    while time.monotonic() < end:
        time.sleep(POLL)
        try:
            now, at = _size(folder), reader.log_refreshed_at(folder)
        except OSError:
            continue  # Copilot is replacing its files right now
        if now != size:
            size, since = now, time.monotonic()
        elif at and at > news and time.monotonic() - since >= QUIET:
            return "opened"
    return "timeout"

"""Is there a newer Coldbook? Asks GitHub for the latest published release about once a day.

The request is a plain GET of the public releases page of the project: no account, no identifier, not even the
version you run (the comparison happens here). It can be turned off in Settings → Sync and data (`update:check` =
"0"). Checking downloads and installs nothing; that takes Update now (app/services/updater.py). Links are built here or
checked against the project's own address, so an odd answer can't send you elsewhere. Demo mode never checks.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone

import httpx
from sqlmodel import Session

from app import demo, release_notes
from app.models import Setting

log = logging.getLogger(__name__)

REPO = "gkhairallah/coldbook"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"  # drafts and pre-releases are never "latest"
SITE = f"https://github.com/{REPO}/releases"
SETTING = "update:check"  # "0" = off; anything else (or no row) = on
CACHE = "update:latest"  # the last answer, as JSON
EVERY = timedelta(hours=23)


class UpdateError(Exception):
    pass


def parse(v: str | None) -> tuple[int, int, int] | None:
    m = re.fullmatch(r"v?(\d{1,6})\.(\d{1,6})\.(\d{1,6})", (v or "").strip(), re.ASCII)
    return tuple(int(x) for x in m.groups()) if m else None


def _put(s: Session, key: str, value: str) -> None:
    row = s.get(Setting, key) or Setting(key=key, value=value)
    row.value = value
    s.add(row)
    s.commit()


def is_on(s: Session) -> bool:
    row = s.get(Setting, SETTING)
    return not (row and row.value == "0")


def set_on(s: Session, on: bool) -> None:
    _put(s, SETTING, "1" if on else "0")


def _cached(s: Session) -> dict:
    row = s.get(Setting, CACHE)
    try:
        d = json.loads(row.value) if row else {}
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def fetch(transport: httpx.BaseTransport | None = None) -> dict:
    """The latest release: {version, published, download, sha256}. The last two are the zip's, when there is one."""
    try:
        with httpx.Client(timeout=httpx.Timeout(15.0, connect=8.0), transport=transport, follow_redirects=True,
                          headers={"Accept": "application/vnd.github+json", "User-Agent": "Coldbook"}) as c:
            r = c.get(API_URL)
        if r.status_code in (403, 429):
            raise UpdateError("GitHub is limiting requests right now. Try again in an hour.")
        if r.status_code != 200:
            raise UpdateError(f"GitHub answered with an error ({r.status_code}). Try again later.")
        d = r.json()
        num = parse(d.get("tag_name"))
        assets = d.get("assets") or []
        zips = [(a["browser_download_url"], str(a.get("digest") or "")) for a in assets
                if str(a.get("browser_download_url", "")).startswith(f"{SITE}/download/") and a["browser_download_url"].endswith(".zip")]
        published = str(d.get("published_at") or "")[:10]
    except httpx.HTTPError as exc:
        raise UpdateError("Couldn't reach GitHub. Check your internet connection and try again.") from exc
    except (ValueError, AttributeError, TypeError, KeyError) as exc:
        raise UpdateError("GitHub's answer couldn't be read. Try again later.") from exc
    if num is None:
        raise UpdateError("GitHub's answer couldn't be read. Try again later.")
    return {"version": ".".join(map(str, num)), "download": zips[0][0] if zips else None,
            "sha256": zips[0][1][7:] if zips and re.fullmatch(r"sha256:[0-9a-f]{64}", zips[0][1]) else None,
            "published": published if re.fullmatch(r"\d{4}-\d\d-\d\d", published, re.ASCII) else None}


def check(s: Session, transport: httpx.BaseTransport | None = None) -> dict:
    """Ask GitHub now and remember the answer. Raises UpdateError; the last good answer then stays."""
    latest = fetch(transport)
    _put(s, CACHE, json.dumps({**latest, "checked": datetime.now(timezone.utc).isoformat(timespec="seconds")}))
    return status(s)


def due(s: Session, now: datetime | None = None) -> bool:
    if demo.ACTIVE or not is_on(s):
        return False
    try:
        last = datetime.fromisoformat(_cached(s)["checked"])
        # A time in the future (the clock was changed) counts as due.
        return not timedelta(0) <= (now or datetime.now(timezone.utc)) - last < EVERY
    except (KeyError, ValueError, TypeError):
        return True


def status(s: Session) -> dict:
    """For the pages. Reads only what's saved, never the network. `available` is false while checks are off."""
    on = is_on(s) and not demo.ACTIVE
    c = _cached(s)
    current, latest = parse(release_notes.version()), parse(c.get("version"))
    newer = bool(on and current and latest and latest > current)
    return {"on": on, "demo": demo.ACTIVE, "current": release_notes.version(), "available": newer,
            "latest": c.get("version"), "published": c.get("published"), "checked": c.get("checked"),
            "notes_url": f"{SITE}/tag/v{c['version']}" if latest else SITE,
            "download_url": c.get("download") or f"{SITE}/latest"}

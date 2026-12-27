"""Demo mode: the app runs on made-up sample data (data/demo.db) instead of your own.

Turned on from Settings → Demo data (saved in data/mode.json, the server restarts into it) or for one run with
COLDBOOK_DEMO=1 (scripts/demo.sh, for screenshots). One running server only ever opens one database, so your
own data (data/crypto.db) is never read while demo mode is on, and switching back leaves it exactly as it was.

While demo mode is on, these are blocked in the server itself, not just hidden in the page:
  - the Keychain: a stand-in holds the demo's made-up Ledger keys and placeholder Coinbase keys,
    and nothing can be saved to it;
  - the network: every outgoing connection is refused (loopback only), so nothing syncs, no prices are fetched
    and no Coinbase call can be made;
  - the Copilot reader and the background scheduler (syncs, recurring buys, order follow-up, history snapshots:
    the sample comes with its history, see app/demo_data.py);
  - buying, recurring buys, sends, moves, key and login changes, backups and Reset Database, and changes to the
    accounts and transactions on the Accounts page (see BLOCKED).
"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
from pathlib import Path

from app.config import ROOT

log = logging.getLogger(__name__)

DATA = ROOT / "data"
MODE_FILE = DATA / "mode.json"
DEMO_DB = DATA / "demo.db"
NEXT_DB = DATA / "demo.next.db"  # a rebuilt sample, swapped in at the next start
# The sample that ships with the app (built by `scripts/make_demo_db.py --ship`). Turning demo mode on copies it
# to data/demo.db, so your copy can be clicked around and edited while the shipped one stays as it was.
SHIPPED_DB = ROOT / "app" / "sample" / "demo.db"
ENV = "COLDBOOK_DEMO"
ENV_OPEN = "COLDBOOK_DEMO_OPEN"  # with COLDBOOK_DEMO=1: no sign-in (screenshot runs; demo data only)
ENV_REGION = "COLDBOOK_DEMO_REGION"  # US or CA for a screenshot run; otherwise the sample follows your own country
_TRUE, _FALSE = {"1", "true", "yes", "on"}, {"0", "false", "no", "off"}


def _decide() -> tuple[bool, bool]:
    """(active, forced by the environment)."""
    env = os.environ.get(ENV, "").strip().lower()
    if env in _TRUE:
        return True, True
    if env in _FALSE:
        return False, True
    try:
        return json.loads(MODE_FILE.read_text()).get("mode") == "demo", False
    except (OSError, ValueError, AttributeError):
        return False, False


ACTIVE, FORCED = _decide()
OPEN = ACTIVE and FORCED and os.environ.get(ENV_OPEN, "").strip().lower() in _TRUE
_activated = False
blocked_connections = 0


def region_wanted() -> str:
    """The country the sample should show: the one chosen for a screenshot run, else the one your own data had when
    demo mode was turned on (the demo process never opens your database to ask)."""
    env = os.environ.get(ENV_REGION, "").strip().upper()
    if not ACTIVE:
        from app.services import region

        code = region.code()
    elif env or FORCED:
        code = env
    else:
        try:
            code = json.loads(MODE_FILE.read_text()).get("region")
        except (OSError, ValueError, AttributeError):
            code = None
    return "CA" if code == "CA" else "US"


def save_mode(mode: str) -> None:
    region = region_wanted()
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = MODE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"mode": mode, "region": region}) + "\n")
    tmp.replace(MODE_FILE)


# ---------------------------------------------------------------------------
# Network guard: loopback only
# ---------------------------------------------------------------------------

_LOOPBACK = {"127.0.0.1", "::1", "localhost", "0:0:0:0:0:0:0:1"}


class DemoNetworkBlocked(OSError):
    pass


def _is_loopback(host) -> bool:
    if host is None:
        return True
    h = host.decode() if isinstance(host, bytes) else str(host)
    h = h.strip("[]").lower()
    return h in _LOOPBACK or h.startswith("127.")


def _refuse(host) -> None:
    global blocked_connections
    blocked_connections += 1
    log.warning("Demo mode: blocked a network connection to %s", host)
    raise DemoNetworkBlocked(f"Demo mode makes no network connections (blocked {host})")


def install_network_guard() -> None:
    """Refuse every connection that isn't to this computer, at the socket level (covers httpx, urllib, ...)."""
    if getattr(socket, "_coldbook_demo_guard", False):
        return
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
    real_getaddrinfo, real_create = socket.getaddrinfo, socket.create_connection

    def _check(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not _is_loopback(address[0]):
            _refuse(address[0])

    def connect(self, address):
        _check(self, address)
        return real_connect(self, address)

    def connect_ex(self, address):
        _check(self, address)
        return real_connect_ex(self, address)

    def getaddrinfo(host, *a, **k):
        if not _is_loopback(host):
            _refuse(host)
        return real_getaddrinfo(host, *a, **k)

    def create_connection(address, *a, **k):
        if not _is_loopback(address[0]):
            _refuse(address[0])
        return real_create(address, *a, **k)

    socket.socket.connect, socket.socket.connect_ex = connect, connect_ex
    socket.getaddrinfo, socket.create_connection = getaddrinfo, create_connection
    socket._coldbook_demo_guard = True


# ---------------------------------------------------------------------------
# Stand-in Keychain
# ---------------------------------------------------------------------------


class DemoKeychain:
    """Read-only. Ledger accounts come from the demo database; Coinbase keys are placeholders made for this run
    (a fresh, throwaway P-256 key that has never been registered anywhere), so the screens show Coinbase as
    connected. Nothing can call Coinbase anyway: the network guard refuses the connection."""

    def __init__(self) -> None:
        self._items: dict[str, str] | None = None
        self._lock = threading.Lock()

    def _load(self) -> dict[str, str]:
        with self._lock:
            if self._items is None:
                self._items = {}
                try:
                    from sqlmodel import Session

                    from app.db import get_engine
                    from app.models import Setting

                    with Session(get_engine()) as s:
                        old = s.get(Setting, "demo:keychain")  # samples made before keys were derived on the fly
                        info = s.get(Setting, "demo:info")
                    if old:
                        data = json.loads(old.value)
                    else:
                        from app import demo_data

                        data = demo_data.demo_keychain(int(json.loads(info.value)["seed"]) if info else demo_data.DEFAULT_SEED)
                    for k, v in data.items():
                        self._items[k] = v if isinstance(v, str) else json.dumps(v)
                except Exception:
                    log.exception("Demo mode: couldn't read the demo accounts")
                from app.services import accounts as acc

                pem = _placeholder_pem()
                # The sample has no Coinbase Business account, so its keys stay unset.
                names = [(acc.CB_NAME_ITEM, acc.CB_KEY_ITEM, "view")] + [
                    (n, k, role) for role, (n, k, *_) in acc.WRITE_ROLES.items()
                    if acc.PORTFOLIOS[acc.ROLE_PORTFOLIO[role]]["login"] == "main"]
                for name_item, key_item, role in names:
                    self._items[name_item] = f"organizations/demo/apiKeys/demo-{role}"
                    self._items[key_item] = pem
            return self._items

    def get(self, name: str) -> str | None:
        return self._load().get(name)

    def set(self, name: str, value: str) -> None:
        from app.services.accounts import KeychainUnavailable

        raise KeychainUnavailable("Keys can't be changed in demo mode")

    def delete(self, name: str) -> None:
        return None

    def get_legacy(self, name: str) -> str | None:
        return None


def _placeholder_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                             serialization.NoEncryption()).decode()


# ---------------------------------------------------------------------------
# Frozen prices
# ---------------------------------------------------------------------------


def _demo_prices() -> dict[str, float]:
    from sqlmodel import Session

    from app.db import get_engine
    from app.models import Setting

    with Session(get_engine()) as s:
        row = s.get(Setting, "demo:prices")
    try:
        return {k: float(v) for k, v in json.loads(row.value).items()} if row else {}
    except ValueError:
        return {}


def _patch_prices() -> None:
    from datetime import timezone

    from sqlmodel import select

    from app.models import PriceCache
    from app.services import prices as p

    cache: dict[str, float] = {}

    def current(self, max_age: float = 60.0):
        if not cache:
            cache.update(_demo_prices())
        return dict(cache)

    def usd_of(self, code: str):
        code = code.upper()
        if code in ("USD", "USDC", "USDT", "DAI"):
            return 1.0
        if code == "CAD":
            return CAD_USD
        return current(self).get(code)

    def current_usd(self, asset: str = "BTC", max_age: float = 60.0):
        return current(self).get(asset)

    def historical_usd(self, session, asset: str, ts):
        ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        row = session.exec(select(PriceCache).where(PriceCache.asset == asset, PriceCache.hour_utc <= ts)
                           .order_by(PriceCache.hour_utc.desc())).first()
        return row.usd if row else None

    def daily_closes(self, session, asset: str, days):
        from datetime import datetime, timedelta

        closes = {d: historical_usd(self, session, asset, datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
                                    + timedelta(days=1)) for d in days}
        return {d: usd for d, usd in closes.items() if usd}

    def _init(self, client=None, http=None):
        self.client, self.http = None, None

    p.PriceService.__init__ = _init
    p.PriceService.current = current
    p.PriceService.usd_of = usd_of
    p.PriceService.current_usd = current_usd
    p.PriceService.historical_usd = historical_usd
    p.PriceService.daily_closes = daily_closes
    p.PriceService._refresh = lambda self: None


# ---------------------------------------------------------------------------
# Turning it on
# ---------------------------------------------------------------------------


def activate() -> None:
    """Called once at startup (app/main.py) when demo mode is on, before anything else runs."""
    global _activated
    if not ACTIVE or _activated:
        return
    _activated = True
    install_network_guard()
    ensure_db()

    from app import scheduler
    from app.plugins.copilot_money import service as copilot
    from app.services import accounts, manual_assets

    accounts.keychain = DemoKeychain()
    _patch_prices()
    manual_assets.fetch_spot = lambda prices=None: {}
    scheduler.start = lambda: log.info("Demo mode: background jobs are off")

    def _no_copilot(self):
        raise copilot.CopilotError("Demo mode doesn't read the Copilot app")

    copilot.CopilotSync.run = _no_copilot
    log.info("Demo mode is on: using %s (sample data). No keys, no network, no trading.", DEMO_DB.name)


def ensure_db(rebuild: bool = False) -> None:
    if ACTIVE and NEXT_DB.exists() and not _db_open():
        for suffix in ("-wal", "-shm"):  # an old write-ahead log must never be applied to the new file
            DEMO_DB.with_name(DEMO_DB.name + suffix).unlink(missing_ok=True)
        NEXT_DB.replace(DEMO_DB)
    if DEMO_DB.exists() and not rebuild and schema_of(DEMO_DB) >= _schema() and _has_history(DEMO_DB) \
            and _has_rows(DEMO_DB, "ledgeraccount") and region_of(DEMO_DB) == region_wanted():
        return
    for suffix in ("-wal", "-shm"):
        DEMO_DB.with_name(DEMO_DB.name + suffix).unlink(missing_ok=True)
    fresh_copy(DEMO_DB)


def _schema() -> int:
    from app.db import SCHEMA_VERSION

    return SCHEMA_VERSION


def schema_of(path: Path) -> int:
    """The database layout version stored in a demo file (0 if unreadable)."""
    import sqlite3

    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT value FROM setting WHERE key = 'schema_version'").fetchone()
        finally:
            con.close()
        return int(row[0]) if row else 0
    except Exception:
        return 0


def _has_history(path: Path) -> bool:
    """A sample made before the net worth history existed has no snapshots, and nothing records them in demo
    mode, so it is replaced like an out-of-date one."""
    import sqlite3

    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return con.execute("SELECT 1 FROM snapshot LIMIT 1").fetchone() is not None
        except sqlite3.Error:
            return False
        finally:
            con.close()
    except Exception:
        return True  # unreadable for another reason: leave it to the schema check


def _has_rows(path: Path, table: str) -> bool:
    """A sample made before the Accounts page existed has no accounts in it, and they can't be added in demo
    mode (writes there are blocked), so it is replaced like an out-of-date one."""
    import sqlite3

    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return con.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone() is not None
        except sqlite3.Error:
            return False
        finally:
            con.close()
    except Exception:
        return True


def fresh_copy(dest: Path) -> str:
    """Put a fresh sample at `dest`: a copy of the shipped one when it matches this version of the app,
    otherwise one built on the spot (a few seconds). Returns "shipped" or "built"."""
    import shutil

    dest.parent.mkdir(parents=True, exist_ok=True)
    if SHIPPED_DB.exists() and schema_of(SHIPPED_DB) == _schema():
        tmp = dest.with_name(dest.name + ".copying")
        shutil.copyfile(SHIPPED_DB, tmp)
        tmp.replace(dest)
        localize(dest, region_wanted())
        log.info("Demo data: copied the shipped sample to %s", dest.name)
        return "shipped"
    from app import demo_data

    log.info("Demo data: building the sample (%s)", dest.name)
    demo_data.build(dest)
    localize(dest, region_wanted())
    return "built"


CAD_USD = 0.72  # the frozen exchange rate of the Canadian sample, in US dollars per Canadian dollar
_CA_NAMES = {"Acme 401(k)": "Acme Group RRSP", "Roth IRA": "TFSA", "Health Savings Account": "Home Savings (FHSA)",
             "Share Draft Checking": "Share Draft Chequing", "Everyday Checking": "Everyday Chequing",
             "Rollover Brokerage": "RRSP Brokerage"}


def region_of(path: Path) -> str:
    import sqlite3

    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT value FROM setting WHERE key = 'region'").fetchone()
        finally:
            con.close()
        return row[0] if row else "US"
    except Exception:
        return "US"


def localize(path: Path, code: str) -> None:
    """Turn a copy of the sample (made for the US) into the Canadian one: the made-up accounts are in Canadian
    dollars, the ones that came from Copilot Money come from Plaid, and there is a frozen exchange rate for coins
    and metals. Nothing else changes; what Canada doesn't have is hidden by the app itself (services/region.py)."""
    if code != "CA":
        return
    import sqlite3

    con = sqlite3.connect(path)
    try:
        if "currency" not in {r[1] for r in con.execute("PRAGMA table_info(snapshot)")}:
            con.execute("ALTER TABLE snapshot ADD COLUMN currency VARCHAR NOT NULL DEFAULT 'USD'")
        for aid, ref in con.execute("SELECT id, source_ref FROM ledgeraccount WHERE source = 'copilot'").fetchall():
            con.execute("UPDATE snapshot SET kind = 'ledger', ref = ? WHERE kind = 'copilot' AND ref = ?",
                        (f"ledger_account:{aid}", f"copilot:{ref}"))
            con.execute("UPDATE setting SET key = ? WHERE key = ?",
                        (f"own:acct:ledger_account:{aid}", f"own:acct:copilot:{ref}"))
        # A Copilot balance includes its positions, a Plaid account's holdings would count on top: keep the balance.
        con.execute("DELETE FROM holding WHERE source = 'copilot'")
        for table in ("ledgeraccount", "ledgertx", "holding", "balancepoint", "category"):
            con.execute(f"UPDATE {table} SET source = 'plaid' WHERE source = 'copilot'")
        con.execute("UPDATE ledgeraccount SET currency = 'CAD'")
        con.execute("UPDATE metalitem SET cost_usd = round(cost_usd / ?, 2), market_usd = round(market_usd / ?, 2)",
                    (CAD_USD, CAD_USD))
        con.execute("UPDATE snapshot SET currency = 'CAD', asset = 'CAD' WHERE kind IN ('ledger', 'manual', 'property')")
        for old, new in _CA_NAMES.items():
            con.execute("UPDATE ledgeraccount SET name = ? WHERE name = ?", (new, old))
            con.execute("UPDATE snapshot SET label = ? WHERE label = ?", (new, old))
            con.execute("UPDATE ledgertx SET payee = replace(payee, ?, ?)", (old, new))
        first, last = con.execute("SELECT min(day), max(day) FROM snapshot").fetchone()
        if first:
            from datetime import date, timedelta

            day, end = date.fromisoformat(first) - timedelta(days=7), date.fromisoformat(last)
            while day <= end + timedelta(days=7):
                con.execute("INSERT OR REPLACE INTO pricecache (asset, hour_utc, usd) VALUES ('CAD', ?, ?)",
                            (f"{day.isoformat()} 00:00:00.000000", CAD_USD))
                day += timedelta(days=7)
        con.execute("INSERT OR REPLACE INTO setting (key, value) VALUES ('region', 'CA')")
        con.commit()
    finally:
        con.close()


def _db_open() -> bool:
    from app import db

    return db._engine is not None


def info() -> dict:
    out = {"active": ACTIVE, "forced": FORCED, "open": OPEN, "exists": DEMO_DB.exists(), "as_of": None,
           "owner": None, "blocked_connections": blocked_connections if ACTIVE else 0}
    if ACTIVE:
        try:
            from sqlmodel import Session

            from app.db import get_engine
            from app.models import Setting

            with Session(get_engine()) as s:
                row = s.get(Setting, "demo:info")
            d = json.loads(row.value) if row else {}
            out.update(as_of=d.get("as_of"), owner=d.get("owner"))
        except Exception:
            pass
    return out


# ---------------------------------------------------------------------------
# Requests refused in demo mode (checked in app/main.py, after the login gate)
# ---------------------------------------------------------------------------

_WRITE = {"POST", "PUT", "PATCH", "DELETE"}
BLOCKED: list[tuple[set[str] | None, re.Pattern, str]] = [
    (_WRITE, re.compile(r"^/api/(trading|dca|transfers|moves)(/|$)"), "Buying, recurring buys, sends and moves"),
    (None, re.compile(r"^/api/data/"), "Backups and Reset Database"),
    (_WRITE, re.compile(r"^/(api|ui)/sync$"), "Syncing"),
    (_WRITE, re.compile(r"^/api/history/snapshot$"), "Recording history"),
    (_WRITE, re.compile(r"^/api/settings/"), "Changing keys and connections"),
    (_WRITE, re.compile(r"^/api/updates(/|$)"), "Checking for new versions"),
    (_WRITE, re.compile(r"^/api/region$"), "Changing your country"),
    (_WRITE, re.compile(r"^/api/plugins/"), "Turning plugins on or off"),
    (_WRITE, re.compile(r"^/api/assistant/ant-(install|login)$"), "Installing ant and signing in to Anthropic"),
    (_WRITE, re.compile(r"^/api/copilot/transactions$"), "Turning Copilot transactions on or off"),
    (_WRITE, re.compile(r"^/api/copilot/auto-open$"), "Opening Copilot before a sync"),
    (_WRITE, re.compile(r"^/api/plaid(/|$)"), "Linking banks through Plaid"),
    (_WRITE, re.compile(r"^/api/emergency(?!/practice$)(/|$)"), "Changing the emergency packet"),
    (_WRITE, re.compile(r"^/api/properties/\d+/(rentcast|taxes/check)$"), "Fetching property estimates"),
    (_WRITE, re.compile(r"^/api/metals/refresh$"), "Fetching metal prices"),
    (_WRITE, re.compile(r"^/api/metals/locations(?!/reveal$)"), "Changing metals locations"),
    (_WRITE, re.compile(r"^/api/metals/docs(/|$)"), "Attaching or removing invoice documents"),
    (_WRITE, re.compile(r"^/api/metals/(pcgs(/|$)|items/\d+/pcgs$)"), "PCGS price-guide lookups"),
    (_WRITE, re.compile(r"^/api/auth/(password|recovery|passkey/register.*|settings)$"), "Changing your login"),
    ({"DELETE"}, re.compile(r"^/api/auth/passkey/"), "Changing your login"),
    (_WRITE, re.compile(r"^/api/terms/accept$"), "Accepting the terms"),
    # The preview of an Excel import writes nothing, so it stays on. So do the import wizard's first steps: reading
    # a file you drop in (kept for an hour in data/import_tmp, nothing else), previewing a mapping, and cancelling.
    # Importing, saved mappings and the AI helper are blocked with everything else under /api/book/.
    (_WRITE, re.compile(r"^/api/book/(?!workbook/preview$|import/inspect$|import/preview$|import/[A-Za-z0-9_-]{32}$)"),
     "Changing accounts and transactions"),
]


def blocked_reason(method: str, path: str) -> str | None:
    if not ACTIVE:
        return None
    for methods, pattern, what in BLOCKED:
        if (methods is None or method in methods) and pattern.match(path):
            return what
    return None


def gate(request):
    what = blocked_reason(request.method, request.url.path)
    if what is None:
        return None
    from fastapi.responses import JSONResponse

    return JSONResponse({"detail": f"{what} is turned off while you're looking at demo data. "
                                   "Switch back to your data in Settings → Demo data.", "demo": True},
                        status_code=403, headers={"X-Demo": "blocked"})


def restart_into(mode: str) -> None:
    """Save the mode and restart this server process in place (same PID, so launchd and the launcher keep
    tracking it). Called a moment after the reply has been sent."""
    import sys

    save_mode(mode)
    log.info("Restarting into %s mode", mode)
    try:
        from app import scheduler

        scheduler.stop()
    except Exception:
        pass
    try:
        from app.db import get_engine

        get_engine().dispose()
    except Exception:
        pass
    for h in logging.getLogger().handlers:
        try:
            h.flush()
        except Exception:
            pass
    argv = [sys.executable, *sys.orig_argv[1:]]
    if sys.platform == "win32":
        import subprocess

        subprocess.Popen(argv, cwd=os.getcwd(), creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        os._exit(0)
    os.execv(sys.executable, argv)

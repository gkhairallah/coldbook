"""Phone access through Tailscale: which host names, besides localhost, may open Coldbook.

The server still listens only on 127.0.0.1. `tailscale serve` on this computer accepts HTTPS from your
own tailnet and forwards it to 127.0.0.1, keeping the browser's Host header (e.g. my-mac.tail1234.ts.net).
A host allow-list blocks DNS rebinding, so only these names get through:

- localhost / 127.0.0.1 / ::1, always;
- this computer's own Tailscale name, read from the Tailscale app on this computer (nothing is hard-coded,
  so it works for anyone's tailnet), while "Phone access" is on;
- names you add yourself in Settings → Security → Phone access.

Remote requests must also arrive from 127.0.0.1 (that's how `tailscale serve` connects) and are refused when
Tailscale marks them as Funnel traffic (Funnel would put the app on the public internet).
The switch and extra names live in data/auth.json (owner-only), next to the login.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time

from app.config import get_settings

log = logging.getLogger(__name__)

LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1", "testserver"}  # testserver: FastAPI's TestClient
FUNNEL_HEADER = "tailscale-funnel-request"
MAX_EXTRA = 10
_HOSTNAME = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")

_CANDIDATES = [
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",  # Mac app (App Store and standalone)
    "/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale", "/usr/bin/tailscale",
    r"C:\Program Files\Tailscale\tailscale.exe",
]
DETECT_TTL = 300.0  # re-read the Tailscale name every 5 minutes
MISS_RETRY = 20.0  # an unknown *.ts.net name triggers a fresh read at most this often

_lock = threading.Lock()
_detected: dict = {"names": [], "at": 0.0, "found_cli": False, "error": ""}
_blocked: dict = {"host": "", "at": 0.0}


# ---------------------------------------------------------------- host names

def split_host(host_header: str) -> str:
    """'name:8787' -> 'name', '[::1]:8787' -> '::1'. Lowercase, no trailing dot."""
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        h = h[1:].split("]", 1)[0]
    elif h.count(":") == 1:
        h = h.rsplit(":", 1)[0]
    return h.rstrip(".")


def valid_hostname(name: str) -> bool:
    name = (name or "").strip().lower().rstrip(".")
    if not _HOSTNAME.match(name) or name in LOOPBACK_NAMES:
        return False
    try:
        ipaddress.ip_address(name)
        return False  # a bare IP can't hold an HTTPS certificate or a passkey
    except ValueError:
        return True


def is_loopback_name(name: str) -> bool:
    return name in LOOPBACK_NAMES


def is_loopback_client(ip: str | None) -> bool:
    if not ip:
        return False
    try:
        return ipaddress.ip_address(ip.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


# ---------------------------------------------------------------- Tailscale detection

def _cli() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    return next((p for p in _CANDIDATES if os.path.isfile(p) and os.access(p, os.X_OK)), None)


def _read_tailscale() -> tuple[list[str], bool, str]:
    exe = _cli()
    if not exe:
        return [], False, "Tailscale isn't installed on this computer"
    try:
        # The Mac app's binary opens its window unless it thinks it runs in a terminal; this makes it act as the CLI.
        env = {**os.environ, "TAILSCALE_BE_CLI": "1"}
        out = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=4,
                             stdin=subprocess.DEVNULL, check=False, env=env)
    except (OSError, subprocess.SubprocessError) as e:
        return [], True, f"Couldn't run Tailscale at {exe} ({type(e).__name__}: {e})"[:300]
    try:
        data = json.loads(out.stdout or "{}")
    except ValueError:
        said = " ".join((out.stderr or out.stdout or "").split())[:200]
        return [], True, f"Tailscale at {exe} didn't answer (exit {out.returncode}: {said or 'no output'})"
    me = data.get("Self") or {}
    names = []
    dns = str(me.get("DNSName") or "").strip().lower().rstrip(".")
    if dns and valid_hostname(dns):
        names.append(dns)
    if not names:
        state = data.get("BackendState") or "not signed in"
        return [], True, f"Tailscale is {state.lower() if isinstance(state, str) else 'not running'}"
    return names, True, ""


def detect(force: bool = False) -> dict:
    """This computer's Tailscale name(s), cached for a few minutes."""
    with _lock:
        fresh = time.time() - _detected["at"] < DETECT_TTL
        if fresh and not force:
            return dict(_detected)
    names, found, err = _read_tailscale()
    with _lock:
        if names != _detected["names"] or err != _detected["error"]:
            log.info("Tailscale name for phone access: %s%s", ", ".join(names) or "none", f" ({err})" if err else "")
        _detected.update(names=names, at=time.time(), found_cli=found, error=err)
        return dict(_detected)


def _maybe_refresh_for(name: str) -> None:
    """A *.ts.net name we don't know yet: the computer may have just joined a tailnet, so look again (rate-limited)."""
    if not name.endswith(".ts.net"):
        return
    with _lock:
        if time.time() - _detected["at"] < MISS_RETRY:
            return
    detect(force=True)


# ---------------------------------------------------------------- settings (kept in auth.json)

def settings() -> dict:
    from app.services import auth

    r = auth.remote_prefs()
    return {"enabled": bool(r.get("enabled", True)), "hosts": list(r.get("hosts") or [])}


def allowed_names() -> set[str]:
    s = settings()
    names = set(s["hosts"])
    if s["enabled"]:
        names |= set(detect()["names"])
    return names


# ---------------------------------------------------------------- the check

def check(host_header: str, client_ip: str | None, headers) -> tuple[bool, bool, str]:
    """(allowed, remote, host). remote = reached through Tailscale (or another name you added), not localhost."""
    name = split_host(host_header)
    if is_loopback_name(name):
        return True, False, name
    if not name or headers.get(FUNNEL_HEADER) or not is_loopback_client(client_ip):
        return False, True, name
    ok = name in allowed_names()
    if not ok and settings()["enabled"]:
        _maybe_refresh_for(name)
        ok = name in allowed_names()
    if not ok and valid_hostname(name):
        with _lock:
            _blocked.update(host=name, at=time.time())
    return ok, True, name


def last_blocked() -> dict | None:
    with _lock:
        b = dict(_blocked)
    if b["host"] and time.time() - b["at"] < 24 * 3600 and b["host"] not in allowed_names():
        return b
    return None


def clear_blocked(name: str) -> None:
    with _lock:
        if _blocked["host"] == name:
            _blocked.update(host="", at=0.0)


def status() -> dict:
    d = detect()
    s = settings()
    return {"enabled": s["enabled"], "hosts": s["hosts"], "tailscale": d["names"], "tailscale_found": d["found_cli"],
            "tailscale_error": d["error"], "blocked": last_blocked(), "max_hosts": MAX_EXTRA,
            "port": get_settings().PORT}

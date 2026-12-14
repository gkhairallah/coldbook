"""Talks to the Tailscale app on this computer (its command-line tool), for phone access.

Coldbook never installs Tailscale or signs in for you: it reads Tailscale's status, and with your OK turns
`tailscale serve` on or off for Coldbook's port, which forwards HTTPS from your own tailnet to 127.0.0.1.
Funnel (public internet) is never used.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time

log = logging.getLogger(__name__)

CANDIDATES = [
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",  # Mac app (App Store and standalone)
    "/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale", "/usr/bin/tailscale",
    r"C:\Program Files\Tailscale\tailscale.exe",
]
DOWNLOADS = {
    "mac": "https://tailscale.com/download/mac",
    "windows": "https://tailscale.com/download/windows",
    "linux": "https://tailscale.com/download/linux",
    "ios": "https://tailscale.com/download/ios",
    "android": "https://tailscale.com/download/android",
}
_URL = re.compile(r"https://login\.tailscale\.com/\S+")

_serve_lock = threading.Lock()
_pending: dict = {"proc": None, "url": "", "port": 0, "started": 0.0, "error": ""}


def platform() -> str:
    return "mac" if sys.platform == "darwin" else "windows" if os.name == "nt" else "linux"


def cli() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    return next((p for p in CANDIDATES if os.path.isfile(p) and os.access(p, os.X_OK)), None)


def _env() -> dict:
    # The Mac app's binary opens its window unless it thinks it runs in a terminal; this makes it act as the CLI.
    return {**os.environ, "TAILSCALE_BE_CLI": "1"}


def run(args: list[str], timeout: float = 6) -> tuple[int, str, str]:
    exe = cli()
    if not exe:
        raise FileNotFoundError("Tailscale isn't installed on this computer")
    out = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                         check=False, env=_env(), **_no_window())
    return out.returncode, out.stdout or "", out.stderr or ""


def _no_window() -> dict:
    return {"creationflags": 0x08000000} if os.name == "nt" else {}  # CREATE_NO_WINDOW


def status_json() -> tuple[dict | None, str]:
    """(`tailscale status --json`, error text)."""
    exe = cli()
    if not exe:
        return None, "Tailscale isn't installed on this computer"
    try:
        code, out, err = run(["status", "--json"], timeout=4)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"Couldn't run Tailscale at {exe} ({type(e).__name__}: {e})"[:300]
    try:
        return json.loads(out or "{}"), ""
    except ValueError:
        said = " ".join((err or out).split())[:200]
        return None, f"Tailscale at {exe} didn't answer (exit {code}: {said or 'no output'})"


def summary() -> dict:
    """What the phone-access steps need to know, in plain fields."""
    exe = cli()
    data, err = status_json() if exe else (None, "")
    data = data or {}
    me = data.get("Self") or {}
    state = data.get("BackendState") or ("" if exe else "NoCLI")
    tailnet = data.get("CurrentTailnet") or {}
    dns = str(me.get("DNSName") or "").strip().lower().rstrip(".")
    return {
        "installed": bool(exe),
        "running": state == "Running",
        "state": state,
        "needs_login": state in ("NeedsLogin", "NeedsMachineAuth"),
        "name": dns,
        "magicdns": bool(tailnet.get("MagicDNSEnabled", bool(dns))),
        "https": bool(data.get("CertDomains")),
        "user": "",  # never sent: the account name stays in Tailscale
        "error": err,
    }


# ---------------------------------------------------------------- tailscale serve

def serving(port: int) -> bool | None:
    """True when `tailscale serve` forwards HTTPS to this port; None when that can't be read."""
    try:
        code, out, _ = run(["serve", "status", "--json"], timeout=4)
        cfg = json.loads(out or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    for site in (cfg.get("Web") or {}).values():
        for h in ((site or {}).get("Handlers") or {}).values():
            proxy = str((h or {}).get("Proxy") or "")
            if re.search(rf"(127\.0\.0\.1|localhost|\[::1\]):{port}/?$", proxy) or proxy.rstrip("/") == str(port):
                return True
    return False


def pending() -> dict:
    with _serve_lock:
        p = _pending["proc"]
        if p is not None and p.poll() is not None:
            _pending["proc"] = None
        if p is not None and time.time() - _pending["started"] > 15 * 60:  # gave up waiting for the enable page
            p.kill()
            _pending.update(proc=None, url="")
        return {"waiting": _pending["proc"] is not None, "url": _pending["url"] if _pending["proc"] else "",
                "error": _pending["error"]}


def serve_on(port: int) -> dict:
    """Run `tailscale serve --bg <port>`. If the tailnet hasn't turned on HTTPS yet, Tailscale prints a link to
    enable it and waits: return that link and leave the command waiting (it finishes once you enable it)."""
    with _serve_lock:
        if _pending["proc"] is not None and _pending["proc"].poll() is None:
            return {"ok": False, "url": _pending["url"], "waiting": True}
        exe = cli()
        if not exe:
            raise FileNotFoundError("Tailscale isn't installed on this computer")
        _pending.update(error="", url="")
        proc = subprocess.Popen([exe, "serve", "--bg", str(port)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, text=True, env=_env(), **_no_window())
        _pending.update(proc=proc, port=port, started=time.time())
    lines: list[str] = []
    url = ""

    def reader():
        nonlocal url
        for line in proc.stdout:  # type: ignore[union-attr]
            lines.append(line)
            m = _URL.search(line)
            if m and not url:
                url = m.group(0)
                with _serve_lock:
                    _pending["url"] = url

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    deadline = time.time() + 12
    while time.time() < deadline and proc.poll() is None and not url:
        time.sleep(0.2)
    if proc.poll() is not None:
        t.join(1)
        with _serve_lock:
            _pending["proc"] = None
        if proc.returncode != 0:
            msg = " ".join("".join(lines).split())[:300] or f"exit {proc.returncode}"
            with _serve_lock:
                _pending["error"] = msg
            log.warning("tailscale serve failed: %s", msg)
            return {"ok": False, "error": msg}
        log.info("Phone access: tailscale serve is on for port %s", port)
        return {"ok": True}
    if url:
        log.info("Phone access: Tailscale asks to enable HTTPS for the tailnet first")
        return {"ok": False, "url": url, "waiting": True}
    return {"ok": False, "waiting": True}  # still working; the page checks again


def serve_off(port: int) -> dict:
    """Turn off the HTTPS forward to this port (only that one; other things you serve are left alone)."""
    with _serve_lock:
        p = _pending["proc"]
        if p is not None and p.poll() is None:
            p.kill()
        _pending.update(proc=None, url="")
    if serving(port) is False:
        return {"ok": True}
    code, out, err = run(["serve", "--https=443", "off"], timeout=8)
    if code != 0:
        msg = " ".join((err or out).split())[:300]
        return {"ok": False, "error": msg or f"exit {code}"}
    log.info("Phone access: tailscale serve is off")
    return {"ok": True}


def open_app() -> bool:
    """Bring up the Tailscale app so you can sign in (Mac and Windows)."""
    try:
        if platform() == "mac":
            subprocess.Popen(["open", "-a", "Tailscale"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            return True
        if platform() == "windows":
            exe = r"C:\Program Files\Tailscale\tailscale-ipn.exe"
            if os.path.isfile(exe):
                subprocess.Popen([exe], **_no_window())
                return True
    except OSError:
        pass
    return False


def main(argv: list[str]) -> int:
    """`python -m app.services.tailscale status <port>`: KEY=value lines for the installers' phone step."""
    port = int(argv[2]) if len(argv) > 2 else 8787
    s = summary()
    on = serving(port) if s["running"] else False
    print(f"installed={int(s['installed'])}")
    print(f"running={int(s['running'])}")
    print(f"state={s['state']}")
    print(f"name={s['name']}")
    print(f"serving={int(bool(on))}")
    print(f"cli={cli() or ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

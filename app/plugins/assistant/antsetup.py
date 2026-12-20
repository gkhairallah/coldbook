"""One-click setup of the Anthropic sign-in: install Anthropic's `ant` CLI, then sign in through the browser.

The sign-in is a Claude Console account (platform.claude.com), billed per use like an API key. It is not a
claude.ai Pro or Max plan: Anthropic doesn't let other apps use those plans.

Install. On a Mac (and Linux) Coldbook runs Anthropic's own installer, https://platform.claude.com/install/ant.sh:
it checks the download's SHA-256 against the release's checksums file and Anthropic's Apple signature, uses
Homebrew when it's there (`brew install --cask anthropics/tap/ant`), otherwise installs to ~/.local/bin. Coldbook
passes --yes and ANT_NO_MODIFY_PATH, so it never edits shell startup files. Anthropic gives no Windows installer,
so on Windows Coldbook downloads the release zip from GitHub itself, checks its SHA-256 against the release's
checksums file, and puts ant.exe in %LOCALAPPDATA%\\Programs\\ant (a place service.ant_path() already looks).

Sign-in. `ant auth login --no-browser --callback-port 0` prints the Console's authorize URL and waits for the
browser to come back to a one-time localhost port. Coldbook hands that URL to the page, which opens it in a new
tab; when the person approves, ant stores the sign-in in its own place (~/.config/anthropic) and exits. Coldbook
never sees a password, a code or a token here. Both jobs run in the background; the page polls status().
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import platform
import re
import subprocess
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

from app.plugins.assistant import service

log = logging.getLogger(__name__)

INSTALL_SH = "https://platform.claude.com/install/ant.sh"
VERSIONS = "https://platform.claude.com/docs/sdk-versions.json"
RELEASES = "https://github.com/anthropics/anthropic-cli/releases/download"
CONSOLE_HOST = "platform.claude.com"
INSTALL_TIMEOUT = 900  # Homebrew can be slow the first time
LOGIN_TIMEOUT = 300  # ant's own default
URL_WAIT = 20  # seconds to wait for ant to print the authorize URL
_transport: httpx.BaseTransport | None = None  # tests put a mock here
_ENV_DROP = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_CONSOLE_URL", "ANTHROPIC_OAUTH_CLIENT_ID")

_lock = threading.Lock()
_install: dict = {"state": "idle", "error": None}  # idle | running | done | failed
_login: dict = {"state": "idle", "error": None, "url": None, "proc": None}


class SetupError(Exception):
    """Something to tell the person. Never holds a token or account details."""


def _env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _ENV_DROP}
    if sys.platform != "win32":  # the login agent's PATH is short: let the installer find brew, curl, codesign
        extra = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
        have = env.get("PATH", "").split(os.pathsep)
        env["PATH"] = os.pathsep.join([p for p in have if p] + [p for p in extra if p not in have])
    return env


# ---- install ------------------------------------------------------------------------------------------------


def _install_unix() -> None:
    with httpx.Client(timeout=30, follow_redirects=False, transport=_transport) as c:
        r = c.get(INSTALL_SH)
    if r.status_code != 200 or not r.text.startswith("#!"):
        raise SetupError("Couldn't download Anthropic's installer. Check the internet connection and try again.")
    with tempfile.TemporaryDirectory(prefix="coldbook-ant-") as d:
        script = Path(d) / "ant.sh"
        script.write_text(r.text)
        env = {**_env(), "ANT_INSTALL_YES": "1", "ANT_NO_MODIFY_PATH": "1"}
        try:
            p = subprocess.run(["/bin/sh", str(script), "--yes"], capture_output=True, text=True, env=env,
                               stdin=subprocess.DEVNULL, timeout=INSTALL_TIMEOUT, cwd=d)
        except subprocess.TimeoutExpired:
            raise SetupError("The install took too long. Try again.") from None
    if p.returncode != 0:
        # The installer's own words say what went wrong (a conflicting ant, a failed checksum). Last lines only.
        tail = [ln.strip() for ln in (p.stderr or p.stdout or "").splitlines() if ln.strip()][-3:]
        log.warning("ant installer failed (exit %s)", p.returncode)
        raise SetupError("The installer stopped: " + (" ".join(tail)[:400] or f"exit {p.returncode}"))


def _windows_arch() -> str:
    m = platform.machine().lower()
    return "arm64" if m in ("arm64", "aarch64") else "386" if m in ("x86", "i386", "i686") else "amd64"


def _install_windows() -> None:
    with httpx.Client(timeout=60, follow_redirects=True, transport=_transport) as c:
        version = str(c.get(VERSIONS).json().get("cli") or "")
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise SetupError("Couldn't find the current version of ant. Try again later.")
        name = f"ant_{version}_windows_{_windows_arch()}.zip"
        sums = c.get(f"{RELEASES}/v{version}/ant_{version}_checksums.txt")
        sums.raise_for_status()
        expected = next((ln.split()[0].lower() for ln in sums.text.splitlines()
                         if len(ln.split()) == 2 and ln.split()[1].lstrip("*") == name), None)
        if not expected:
            raise SetupError(f"There's no Windows download of ant {version} for this computer.")
        z = c.get(f"{RELEASES}/v{version}/{name}")
        z.raise_for_status()
    if hashlib.sha256(z.content).hexdigest() != expected:
        raise SetupError("The download didn't match Anthropic's checksum, so nothing was installed.")
    dest = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "Programs" / "ant"
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(z.content)) as zf:
        member = next((n for n in zf.namelist() if n.rsplit("/", 1)[-1].lower() == "ant.exe"), None)
        if not member:
            raise SetupError("The download had no ant.exe in it, so nothing was installed.")
        tmp = dest / "ant.exe.new"
        tmp.write_bytes(zf.read(member))
        os.replace(tmp, dest / "ant.exe")


def _run_install() -> None:
    try:
        if sys.platform == "win32":
            _install_windows()
        else:
            _install_unix()
        if not service.ant_path():
            raise SetupError("The installer finished, but Coldbook still can't find ant. Restart Coldbook and "
                             "try again.")
        _install.update(state="done", error=None)
        log.info("ant installed")
    except SetupError as e:
        _install.update(state="failed", error=str(e))
    except (httpx.HTTPError, OSError, ValueError, zipfile.BadZipFile) as e:
        log.warning("ant install failed: %s", type(e).__name__)
        _install.update(state="failed", error="The download failed. Check the internet connection and try again.")


def start_install() -> dict:
    with _lock:
        if _install["state"] != "running":
            _install.update(state="running", error=None)
            threading.Thread(target=_run_install, name="ant-install", daemon=True).start()
    return status()


# ---- sign in ------------------------------------------------------------------------------------------------


def _safe_url(url: str) -> bool:
    """Only the Console's own authorize page, coming back to this computer."""
    u = urlparse(url)
    if u.scheme != "https" or u.hostname != CONSOLE_HOST or u.path != "/oauth/authorize":
        return False
    back = urlparse((parse_qs(u.query).get("redirect_uri") or [""])[0])
    return back.scheme == "http" and back.hostname in ("localhost", "127.0.0.1")


def _stop_login() -> None:
    p = _login.get("proc")
    if p and p.poll() is None:
        p.kill()
    _login.update(proc=None)


def _watch(p: subprocess.Popen, got_url: threading.Event) -> None:
    for line in p.stdout:  # ant prints the URL to stderr, which is merged into stdout here
        m = re.search(r"https://\S+", line)
        if m and not got_url.is_set() and _safe_url(m.group(0)):
            _login.update(url=m.group(0))
            got_url.set()
    code = p.wait()
    if _login.get("proc") is not p:  # replaced by a newer sign-in
        return
    service.forget_ant_token()
    if code == 0:
        _login.update(state="done", error=None, url=None, proc=None)
        log.info("ant sign-in finished")
    else:
        _login.update(state="failed", url=None, proc=None,
                      error="The sign-in didn't finish (it waits 5 minutes for you to approve). Try again.")
    got_url.set()


def start_login() -> dict:
    exe, apache = service._find_ant()
    if not exe:
        raise SetupError(service.APACHE_ANT if apache else "Install ant first.")
    with _lock:
        _stop_login()
        got_url = threading.Event()
        try:
            p = subprocess.Popen([exe, "auth", "login", "--no-browser", "--callback-port", "0",
                                  "--timeout", f"{LOGIN_TIMEOUT}s"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, env=_env())
        except OSError:
            raise SetupError("Coldbook couldn't run ant. Try installing it again.") from None
        _login.update(state="running", error=None, url=None, proc=p)
        threading.Thread(target=_watch, args=(p, got_url), name="ant-login", daemon=True).start()
    got_url.wait(URL_WAIT)
    with _lock:
        if _login.get("proc") is p and not _login.get("url"):
            if _login["state"] == "running":
                _stop_login()
                _login.update(state="failed", error="ant didn't show a sign-in page. Try again.")
    return status()


def status() -> dict:
    exe, apache = service._find_ant()
    return {"ant_found": exe is not None, "apache_ant": apache,
            "install": {"state": _install["state"], "error": _install["error"]},
            "login": {"state": _login["state"], "error": _login["error"], "url": _login["url"]}}


def reset() -> None:
    """Tests: forget both jobs."""
    with _lock:
        _stop_login()
        _install.update(state="idle", error=None)
        _login.update(state="idle", error=None, url=None, proc=None)


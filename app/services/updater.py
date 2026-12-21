"""Update now: download the latest release, check it, try it, then hand over to update_helper.py for the swap.

Everything that can fail does so while the app is still running and before anything of yours is touched:
  - the zip comes from this project's GitHub releases only and must match the SHA-256 GitHub lists for it;
  - it's unpacked into data/updates/ from an allow-list of names (no links, nothing outside the folder);
  - changed libraries are downloaded (uv, with the hashes in uv.lock) and the new version is loaded once with
    sample data, away from your copy.
Then the helper stops being optional: it backs up the database, swaps, restarts, and puts everything back if the new
version doesn't answer. Never in demo mode, from a phone, or in a git checkout (use git pull there).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import httpx

from app import demo, release_notes
from app.config import ROOT, get_settings
from app.services import updates

log = logging.getLogger(__name__)

DIR = ROOT / "data" / "updates"
MAX_ZIP, MAX_FILES, MAX_UNPACKED = 80_000_000, 5000, 400_000_000
TOP = {"app", "scripts", "deploy", "data", "pyproject.toml", "uv.lock", ".python-version", "README.md",
       "GETTING_STARTED.md", ".env.example", ".gitignore", "LICENSE", "DISCLAIMER.md", "SECURITY.md",
       "CONTRIBUTING.md", "Install Coldbook.command", "Install Coldbook.cmd"}
NEEDED = ("app/main.py", "app/services/update_helper.py", "pyproject.toml", "uv.lock")
# The app icon, shortcut and login item are built from these by the installer; it's re-run only when they change.
INSTALLER_FILES = ("scripts/make_app.sh", "scripts/install_launchd.sh", "deploy/launchd.plist", "scripts/app.conf",
                   "scripts/make_shortcut.ps1", "scripts/install_autostart.ps1", "app/static/icons/AppIcon.icns")
_transport: httpx.BaseTransport | None = None  # tests put a mock here
_lock = threading.Lock()
_job: dict = {"state": "idle", "step": "", "error": None, "to": None}  # idle | running | restarting | failed


class CannotUpdate(Exception):
    """Something to tell the person; nothing was changed."""


def blocked() -> str | None:
    """Why this copy can't update itself, or None."""
    if demo.ACTIVE:
        return "Updating is turned off while you're looking at demo data."
    if (ROOT / ".git").exists():
        return "This copy is a git checkout. Update it with git pull."
    if not os.access(ROOT / "app", os.W_OK) or not os.access(ROOT, os.W_OK):
        return "Coldbook can't write to its own folder. Use the installer instead."
    return None


def job() -> dict:
    return {k: _job[k] for k in ("state", "step", "error", "to")}


def last_result() -> dict | None:
    try:
        d = json.loads((DIR / "result.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and d.get("state") in ("ok", "undone", "failed", "broken") else None
    except (OSError, ValueError):
        return None


def on_probation() -> bool:
    """A new version has just started and isn't confirmed yet: hold buys and sends, because the database goes
    back to its copy if the update is undone. Ends by itself after 10 minutes."""
    try:
        return time.time() - json.loads((DIR / "pending.json").read_text(encoding="utf-8"))["at"] < 600
    except (OSError, ValueError, KeyError, TypeError):
        return False


def find_uv() -> str | None:
    home = Path.home()
    extra = [str(home / ".local/bin"), str(home / ".cargo/bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    return shutil.which("uv", path=os.pathsep.join([os.environ.get("PATH", ""), *extra]))


def _download(rel: dict, dest: Path) -> None:
    h, size = hashlib.sha256(), 0
    with httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0), transport=_transport, follow_redirects=True,
                      headers={"User-Agent": "Coldbook"}) as c, c.stream("GET", rel["download"]) as r, dest.open("wb") as f:
        if r.status_code != 200:
            raise CannotUpdate(f"GitHub answered with an error ({r.status_code}). Try again later.")
        for chunk in r.iter_bytes():
            size += len(chunk)
            if size > MAX_ZIP:
                raise CannotUpdate("The download is much larger than expected, so it was dropped.")
            h.update(chunk)
            f.write(chunk)
    if h.hexdigest() != rel["sha256"]:
        raise CannotUpdate("The download doesn't match the checksum GitHub lists for it, so it was dropped. Try again.")


def unpack(zip_path: Path, dest: Path, version: str) -> None:
    """The app's own files from a release zip ("<name>/..."), checked before anything is written."""
    with zipfile.ZipFile(zip_path) as z:
        infos = z.infolist()
        if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_UNPACKED:
            raise CannotUpdate("The download isn't a Coldbook release.")
        todo, tops = [], set()
        for i in infos:
            p = PurePosixPath(i.filename)
            mode = i.external_attr >> 16
            if (p.is_absolute() or ".." in p.parts or "\\" in i.filename or ":" in i.filename
                    or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR))):
                raise CannotUpdate("The download has unexpected files in it, so it was dropped.")
            tops.add(p.parts[0])
            if i.is_dir():
                continue
            rel = PurePosixPath(*p.parts[1:])
            if not rel.parts or rel.parts[0] not in TOP or (rel.parts[0] == "data" and rel.name != ".gitkeep"):
                raise CannotUpdate("The download has unexpected files in it, so it was dropped.")
            todo.append((i, rel, mode))
        if len(tops) != 1:
            raise CannotUpdate("The download isn't a Coldbook release.")
        for i, rel, mode in todo:
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(z.read(i))
            out.chmod(0o755 if mode & 0o100 else 0o644)
    if any(not (dest / n).is_file() for n in NEEDED):
        raise CannotUpdate("The download is missing parts of the app, so it was dropped.")
    m = re.search(r'^version\s*=\s*"([^"]+)"', (dest / "pyproject.toml").read_text(encoding="utf-8"), re.M)
    if not m or m.group(1) != version:
        raise CannotUpdate("The download isn't the version it says it is, so it was dropped.")


def _differs(stage: Path, name: str) -> bool:
    a, b = stage / name, ROOT / name
    return a.exists() and (not b.exists() or a.read_bytes() != b.read_bytes())


def _run(cmd: list[str], cwd: Path, timeout: int, **env: str) -> subprocess.CompletedProcess:
    drop = {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "DATABASE_PATH"}
    flags = {"creationflags": 0x08000000} if sys.platform == "win32" else {}  # no console window
    return subprocess.run(cmd, cwd=cwd, env={k: v for k, v in os.environ.items() if k not in drop} | env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, **flags)


def _lock_without_own_version(p: Path) -> str:
    """uv.lock with the app's own version left out: that line changes in every release, the libraries rarely do."""
    return re.sub(r'(name = "coldbook"\r?\nversion = )"[^"]*"', r"\1", p.read_text(encoding="utf-8"))


def libs_changed(stage: Path) -> bool:
    return (_differs(stage, ".python-version") or not (ROOT / "uv.lock").exists()
            or _lock_without_own_version(stage / "uv.lock") != _lock_without_own_version(ROOT / "uv.lock"))


def try_out(stage: Path, sync_libs: bool, uv: str | None) -> None:
    """Load the new version once, in its own folder and with sample data, before anything is replaced."""
    py = sys.executable
    if sync_libs:
        _job["step"] = "Downloading the new libraries"
        r = _run([uv, "sync", "--frozen", "--quiet", "--project", str(stage)], stage, 900, UV_PYTHON_PREFERENCE="only-managed")
        if r.returncode != 0:
            log.warning("uv sync for the update failed: %s", r.stderr[-500:])
            raise CannotUpdate("The new version's libraries couldn't be downloaded. Check the internet connection and try again.")
        py = str(stage / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))
    _job["step"] = "Trying the new version"
    r = _run([py, "-c", "import app.main"], stage, 180, COLDBOOK_DEMO="1", PYTHONDONTWRITEBYTECODE="1")
    if r.returncode != 0:
        log.warning("The new version didn't load: %s", r.stderr[-1500:])
        raise CannotUpdate("The new version doesn't run on this computer, so nothing was changed. Details are in data/app.log.")


def _port() -> int:
    a = sys.orig_argv
    try:
        return int(a[a.index("--port") + 1])
    except (ValueError, IndexError):
        return get_settings().PORT


def _hand_over(stage: Path, version: str, sync_libs: bool, uv: str | None) -> None:
    """Start the helper, wait until it says it's there, then stop this server."""
    from app.api import server

    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    launchd = os.environ.get("XPC_SERVICE_NAME") if server._managed_by_launchd() else None
    plan = {
        "root": str(ROOT), "stage": str(stage), "from": release_notes.version(), "to": version, "pid": os.getpid(),
        "port": _port(), "db": str(get_settings().DATABASE_PATH),
        "backup": str(ROOT / "data" / "backups" / f"crypto-before-{version}-{stamp}.db"),
        "sync_libs": sync_libs, "uv": uv, "argv": [sys.executable, *sys.orig_argv[1:]],
        "launchd": f"gui/{os.getuid()}/{launchd}" if launchd else None,
        "installer": any(_differs(stage, n) for n in INSTALLER_FILES),
    }
    pending = DIR / "pending.json"
    pending.unlink(missing_ok=True)
    (DIR / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    helper = DIR / "update_helper.py"
    shutil.copyfile(Path(__file__).with_name("update_helper.py"), helper)
    base = getattr(sys, "_base_executable", None) or sys.executable
    kw = {"creationflags": 0x00000200 | 0x08000000} if sys.platform == "win32" else {"start_new_session": True}
    # Its own session: launchd ends what's left of a job's process group when the job ends.
    p = subprocess.Popen([base, "-I", str(helper), str(DIR / "plan.json")], cwd=DIR, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
    for _ in range(80):
        if pending.exists():
            break
        time.sleep(0.25)
    else:
        p.kill()
        raise CannotUpdate("The update couldn't be started, so nothing was changed.")
    log.info("Updating to %s: stopping for the swap", version)
    server._shutdown()


def _wait_for_sync() -> None:
    from app.services.sync import sync_in_progress

    for _ in range(90):
        if not sync_in_progress():
            return
        _job["step"] = "Waiting for the sync to finish"
        time.sleep(2)
    raise CannotUpdate("A sync has been running for a while. Try again when it's done.")


def _work() -> None:
    stage = DIR / "stage"
    try:
        _job["step"] = "Downloading"
        rel = updates.fetch(_transport)
        new, cur = updates.parse(rel["version"]), updates.parse(release_notes.version())
        if not cur or new <= cur:
            raise CannotUpdate("You already have the latest version.")
        if not rel["download"] or not rel["sha256"]:
            raise CannotUpdate("This release has no download the app can check. Use the installer instead.")
        _job["to"] = rel["version"]
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True)
        os.chmod(DIR, 0o700)
        z = DIR / "download.zip"
        try:
            _download(rel, z)
            _job["step"] = "Checking the download"
            unpack(z, stage, rel["version"])
        finally:
            z.unlink(missing_ok=True)
        sync_libs = libs_changed(stage)
        uv = find_uv() if sync_libs else None
        if sync_libs and not uv:
            raise CannotUpdate("This version needs new libraries, and uv, the tool that installs them, wasn't found. Use the installer instead.")
        try_out(stage, sync_libs, uv)
        shutil.rmtree(stage / ".venv", ignore_errors=True)
        shutil.rmtree(stage / "data", ignore_errors=True)
        _wait_for_sync()
        _job.update(state="restarting", step="Restarting")
        _hand_over(stage, rel["version"], sync_libs, uv)
        return
    except (CannotUpdate, updates.UpdateError) as e:
        msg = str(e)
    except httpx.HTTPError:
        msg = "The download failed. Check the internet connection and try again."
    except (OSError, ValueError, zipfile.BadZipFile, subprocess.TimeoutExpired) as e:
        log.warning("Update failed: %s: %s", type(e).__name__, e)
        msg = "The update couldn't be prepared, so nothing was changed. Details are in data/app.log."
    except Exception:
        log.exception("Update failed")
        msg = "The update couldn't be prepared, so nothing was changed. Details are in data/app.log."
    shutil.rmtree(stage, ignore_errors=True)
    _job.update(state="failed", step="", error=msg)


def start() -> dict:
    if why := blocked():
        raise CannotUpdate(why)
    with _lock:
        if _job["state"] not in ("running", "restarting"):
            _job.update(state="running", step="Downloading", error=None, to=None)
            threading.Thread(target=_work, name="update", daemon=True).start()
    return job()


def sweep() -> None:
    """At start: an update whose helper died (a power cut, say) left its marker behind. Say so once it's old."""
    p = DIR / "pending.json"
    if p.exists() and not on_probation():
        try:
            to = json.loads(p.read_text(encoding="utf-8")).get("to")
        except (OSError, ValueError, AttributeError):
            to = None
        (DIR / "result.json").write_text(json.dumps({
            "state": "broken", "from": release_notes.version(), "to": to, "message": "The update was interrupted.",
            "installer": True, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}), encoding="utf-8")
        p.unlink(missing_ok=True)

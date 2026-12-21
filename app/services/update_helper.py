"""Swaps in a downloaded version while the server is stopped, and undoes it if the new version doesn't start.

Run by app/services/updater.py as a separate process, from a copy in data/updates/, with the Python that .venv was
made from (so .venv itself can be replaced): python -I update_helper.py plan.json. Standard library only: nothing it
needs may be among the files or libraries it replaces.

  1. says it's there (pending.json, phase "swapping"; app/__init__.py keeps the server from starting meanwhile);
  2. waits for the server to stop, then copies the database to data/backups/;
  3. copies the new files over the old ones, keeping each old one in data/updates/previous/;
  4. when the libraries changed, sets .venv aside and builds a new one;
  5. starts the server (phase "probation": no buys or sends run yet) and waits until it answers as the new version;
  6. on any failure puts files, libraries and database back and starts the old version again.
The outcome goes to result.json, which the app shows.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

WIN = sys.platform == "win32"
STOP_WAIT, START_WAIT, UV_WAIT = 90, 180, 300
SKIP_TOP = {"data", ".venv", ".env"}


class Failed(Exception):
    pass


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


class Update:
    def __init__(self, plan: dict):
        self.p = plan
        self.root, self.stage = Path(plan["root"]), Path(plan["stage"])
        self.dir = self.root / "data" / "updates"
        self.prev = self.dir / "previous"
        self.venv, self.venv_prev = self.root / ".venv", self.root / ".venv.previous"
        self.db, self.backup = Path(plan["db"]), Path(plan["backup"])
        self.changed: list[str] = []
        self.added: list[str] = []
        self.venv_moved = self.backed_up = self.started = False
        self.proc: subprocess.Popen | None = None

    def log(self, msg: str) -> None:
        with (self.dir / "update.log").open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")

    def phase(self, name: str) -> None:
        write_json(self.dir / "pending.json", {"phase": name, "at": time.time(), "to": self.p["to"]})
        self.log(name)

    # ---- the server ----

    def _port_open(self) -> bool:
        with socket.socket() as s:
            s.settimeout(1)
            return s.connect_ex(("127.0.0.1", self.p["port"])) == 0

    def _pid_alive(self) -> bool:
        pid = self.p["pid"]
        if WIN:  # os.kill(pid, 0) would end the process there
            import ctypes

            k = ctypes.windll.kernel32
            k.OpenProcess.restype = ctypes.c_void_p
            h = k.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if not h:
                return False
            alive = k.WaitForSingleObject(ctypes.c_void_p(h), 0) == 0x102  # WAIT_TIMEOUT
            k.CloseHandle(ctypes.c_void_p(h))
            return alive
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def wait_stopped(self) -> None:
        end, closed = time.time() + STOP_WAIT, None
        while True:
            if self._port_open():
                closed = None
            else:
                closed = closed or time.time()
                # The process may linger in the process table after it ended; it closes everything before the port.
                if not self._pid_alive() or time.time() - closed > 20:
                    return
            if time.time() > end:
                raise Failed("The running app didn't stop.")
            time.sleep(0.25)

    def start(self) -> None:
        self.started = True
        if self.p.get("launchd"):
            subprocess.run(["launchctl", "kickstart", self.p["launchd"]], capture_output=True, timeout=30)
            return
        kw = ({"creationflags": 0x00000200 | 0x08000000} if WIN  # new process group, no window
              else {"start_new_session": True})
        with (self.root / "data" / "server.log").open("ab") as out:
            self.proc = subprocess.Popen(self.p["argv"], cwd=self.root, stdin=subprocess.DEVNULL, stdout=out,
                                         stderr=subprocess.STDOUT, **kw)

    def wait_up(self, version: str | None) -> None:
        """Until the server answers, as `version` when given (older versions don't report theirs)."""
        end, kick = time.time() + self.p.get("start_wait", START_WAIT), time.time() + 15
        while time.time() < end:
            time.sleep(0.5)
            try:
                token = (self.root / "data" / ".launcher_token").read_text(encoding="utf-8").strip()
                req = urllib.request.Request(f"http://127.0.0.1:{self.p['port']}/api/server",
                                             headers={"X-Launcher-Token": token})
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=3) as r:
                    d = json.load(r)
                if version is None or d.get("version") == version:
                    return
            except (OSError, ValueError):
                pass
            if self.proc and self.proc.poll() is not None:
                raise Failed("The new version stopped while starting.")
            if self.p.get("launchd") and time.time() > kick:  # asked too soon, or launchd is pausing between starts
                subprocess.run(["launchctl", "kickstart", self.p["launchd"]], capture_output=True, timeout=30)
                kick = time.time() + 15
        raise Failed("The new version didn't start in time.")

    def kill_new(self) -> None:
        if self.p.get("launchd"):  # pending.json says "swapping" again, so a restarted one exits at once
            subprocess.run(["launchctl", "kill", "SIGKILL", self.p["launchd"]], capture_output=True, timeout=30)
        elif self.proc and self.proc.poll() is None:
            if WIN:  # .venv's python.exe starts the real one as a child
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True, timeout=30)
            else:
                self.proc.kill()
            self.proc.wait(30)
        end = time.time() + 30
        while self._port_open() and time.time() < end:
            time.sleep(0.25)
        self.proc = None

    # ---- files, libraries, database ----

    def copy_db(self, src: Path, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        a, b = sqlite3.connect(src), sqlite3.connect(dest)
        try:
            a.backup(b)
        finally:
            b.close()
            a.close()
        dest.chmod(0o600)

    def swap_files(self) -> None:
        shutil.rmtree(self.prev, ignore_errors=True)
        for src in sorted(p for p in self.stage.rglob("*") if p.is_file()):
            rel = src.relative_to(self.stage)
            if rel.parts[0] in SKIP_TOP or "__pycache__" in rel.parts:
                continue
            dest, name = self.root / rel, rel.as_posix()
            if dest.exists():
                if dest.read_bytes() == src.read_bytes():
                    continue
                keep = self.prev / rel
                keep.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, keep)
                self.changed.append(name)
            else:
                self.added.append(name)
            self._place(src, dest)

    def _place(self, src: Path, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".update-tmp")
        shutil.copyfile(src, tmp)  # a fresh date, so launchers and browsers see it as new
        shutil.copymode(src, tmp)
        _retry(lambda: os.replace(tmp, dest))

    def sync_libs(self) -> None:
        shutil.rmtree(self.venv_prev, ignore_errors=True)
        _retry(lambda: os.rename(self.venv, self.venv_prev))
        self.venv_moved = True
        env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"} | {"UV_PYTHON_PREFERENCE": "only-managed"}
        # The libraries were downloaded while the app was still running, so this normally needs no network.
        for extra in (["--offline"], []):
            r = subprocess.run([self.p["uv"], "sync", "--frozen", "--quiet", "--project", str(self.root), *extra],
                               env=env, capture_output=True, text=True, timeout=UV_WAIT, cwd=self.root)
            if r.returncode == 0:
                return
            self.log("uv sync: " + r.stderr[-500:])
            self.phase("swapping")
        raise Failed("The new libraries couldn't be installed.")

    def restore(self) -> None:
        for name in self.changed:
            self._place(self.prev / name, self.root / name)
        for name in self.added:
            (self.root / name).unlink(missing_ok=True)
        if self.venv_moved:
            _retry(lambda: shutil.rmtree(self.venv) if self.venv.exists() else None)
            _retry(lambda: os.rename(self.venv_prev, self.venv))
        if self.started and self.backed_up:
            # The new version may have changed the database's layout. Nothing of yours can be in it since the
            # copy: buys, sends and recurring buys wait until the update is confirmed. It's kept all the same.
            self.copy_db(self.db, self.backup.with_name(self.backup.name.replace("crypto-before-", "crypto-failed-update-")))
            for ext in ("-wal", "-shm"):
                _retry(lambda: Path(str(self.db) + ext).unlink(missing_ok=True))
            tmp = self.db.with_name(self.db.name + ".update-tmp")
            shutil.copyfile(self.backup, tmp)
            tmp.chmod(0o600)
            _retry(lambda: os.replace(tmp, self.db))

    # ---- the whole thing ----

    def result(self, state: str, message: str = "") -> None:
        write_json(self.dir / "result.json", {
            "state": state, "from": self.p["from"], "to": self.p["to"], "message": message,
            "installer": bool(self.p.get("installer")), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        self.log(f"{state} {message}")

    def done(self) -> None:
        (self.dir / "pending.json").unlink(missing_ok=True)

    def run(self) -> bool:
        self.phase("swapping")
        try:
            self.wait_stopped()
        except Failed as e:  # still the old version, untouched
            self.result("failed", str(e))
            self.done()
            return False
        try:
            if self.db.exists():
                self.copy_db(self.db, self.backup)
                self.backed_up = True
            self.swap_files()
            if self.p["sync_libs"]:
                self.sync_libs()
            py = self.venv / ("Scripts/python.exe" if WIN else "bin/python")
            subprocess.run([str(py), "-m", "compileall", "-q", "-j", "0", str(self.root / "app")], capture_output=True)
            self.phase("probation")
            self.start()
            self.wait_up(self.p["to"])
        except Exception as e:  # noqa: BLE001  whatever went wrong, the old version must come back
            self.log(f"failed: {type(e).__name__}: {e}")
            return self._undo(str(e) if isinstance(e, Failed) else "The new files couldn't be put in place.")
        self.result("ok")
        self.done()
        shutil.rmtree(self.venv_prev, ignore_errors=True)
        shutil.rmtree(self.stage, ignore_errors=True)
        return True

    def _undo(self, why: str) -> bool:
        try:
            self.phase("swapping")
            if self.started:
                self.kill_new()
            self.restore()
        except Exception as e:  # noqa: BLE001
            self.log(f"undo failed: {type(e).__name__}: {e}")
            self.result("broken", why)
            self.done()
            return False
        self.result("undone", why)
        self.done()
        try:
            self.start()
            self.wait_up(None)
        except Exception as e:  # noqa: BLE001
            self.log(f"old version start: {e}")
        return False


def _retry(fn, tries: int = 20) -> None:
    """Windows holds on to files for a moment after a program ends."""
    for i in range(tries):
        try:
            return fn()
        except OSError:
            if i == tries - 1:
                raise
            time.sleep(0.5)


if __name__ == "__main__":
    sys.exit(0 if Update(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))).run() else 1)

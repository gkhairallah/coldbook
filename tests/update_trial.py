"""Tries Update now for real, on throwaway copies: python3 tests/update_trial.py [--launchd] [scenario ...]

Builds this checkout as the installed version and a pretend newer one, serves the "release" from this computer, runs
the installed copy (empty database, no keychain, its own port) and presses Update now. With --launchd (Mac) the copy
runs as a login agent under a trial label. Nothing outside a temporary folder is touched, and it's removed at the end.
Not part of the test suite: it needs uv and takes about a minute. Run it after changing updater.py or update_helper.py.
"""
import hashlib
import http.server
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MAC = "--launchd" in sys.argv
LABEL = "com.local.coldbook.trial"
SCENARIOS = {  # name: (how the job or result must end, version afterwards)
    "ok": ("ok", "new"), "libs": ("ok", "new"), "crash": ("undone", "old"),
    "badimport": ("failed", "old"), "badsum": ("failed", "old")}
ENV = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PORT")} | {
    "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring", "NO_PROXY": "127.0.0.1,localhost",
    "UV_PYTHON_PREFERENCE": "only-managed"}
PY = "Scripts/python.exe" if sys.platform == "win32" else "bin/python"


def edit(path: Path, *pairs):
    t = path.read_text(encoding="utf-8")
    for a, b in pairs:
        t, n = re.subn(a, lambda m: b, t, count=1, flags=re.M)
        assert n == 1, f"{path.name}: {a}"
    path.write_text(t, encoding="utf-8")


def get(port, path, method="GET", token=""):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                 headers={"X-Requested-With": "coldbook", "X-Launcher-Token": token})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=3) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"http": e.code, **json.load(e)}
    except (OSError, ValueError):
        return None


def package(src: Path, out: Path) -> Path:
    subprocess.run(["bash", "scripts/package.sh", str(out)], cwd=src, check=True, capture_output=True)
    return next(out.glob("*.zip"))


def trial(name: str, port: int) -> bool:
    work = Path(tempfile.mkdtemp(prefix="coldbook-trial-")).resolve()
    www = http.server.ThreadingHTTPServer(("127.0.0.1", 0), type("Q", (http.server.SimpleHTTPRequestHandler,), {
        "log_message": lambda *a: None, "__init__":
        lambda self, *a, **k: http.server.SimpleHTTPRequestHandler.__init__(self, *a, directory=str(work / "www"), **k)}))
    threading.Thread(target=www.serve_forever, daemon=True).start()
    site, proc, agent = f"http://127.0.0.1:{www.server_port}", None, f"gui/{os.getuid()}/{LABEL}" if MAC else None
    try:
        src = work / "src"
        shutil.copytree(REPO, src, ignore=shutil.ignore_patterns(".git", ".venv", "data", "dist", "__pycache__", "tests", "site"))
        old_v = re.search(r'^version = "(.*)"', (src / "pyproject.toml").read_text(), re.M)[1]
        old_zip = package(src, work / "old")
        new_v = "99.0.0"
        edit(src / "pyproject.toml", (r'^version = ".*"', f'version = "{new_v}"'))
        edit(src / "uv.lock", (r'^name = "coldbook"\nversion = ".*"', f'name = "coldbook"\nversion = "{new_v}"'))
        edit(src / "app/release_notes.py", (r"^RELEASES: list\[dict\] = \[\n", f'RELEASES: list[dict] = [\n    {{\n        "version": "{new_v}",\n        "build": 999,\n'
             '        "date": "2099-01-01", "title": "Trial", "highlights": [], "fixes": [],\n    },\n'))
        (src / "app/brand_new.py").write_text("# new\n")
        if name == "libs":
            subprocess.run(["uv", "add", "-q", "--no-sync", "sortedcontainers>=2"], cwd=src, check=True, env=ENV)
        if name == "crash":  # changes the database, then dies: only outside demo mode, so the try-out passes
            edit(src / "app/main.py", (r"^    init_db\(\)\n", "    init_db()\n    if not demo.ACTIVE:\n        import sqlite3\n"
                 '        c = sqlite3.connect(get_settings().DATABASE_PATH)\n        c.execute("create table damage(x)")\n'
                 '        c.commit()\n        raise RuntimeError("boom")\n'))
        if name == "badimport":
            with (src / "app/scheduler.py").open("a") as f:
                f.write("import nope_nope\n")
        (work / "www").mkdir()
        shutil.copy(package(src, work / "new"), work / "www/r.zip")
        digest = "0" * 64 if name == "badsum" else hashlib.sha256((work / "www/r.zip").read_bytes()).hexdigest()
        (work / "www/latest.json").write_text(json.dumps({"tag_name": f"v{new_v}", "published_at": "2099-01-01T00:00:00Z",
            "assets": [{"browser_download_url": f"{site}/r.zip", "digest": f"sha256:{digest}"}]}))

        subprocess.run(["unzip", "-q", str(old_zip), "-d", str(work)], check=True)
        app = work / "Cold book"  # a space, like many real folders
        (work / "Coldbook").rename(app)
        edit(app / "app/services/updates.py", (r"^API_URL = .*", f'API_URL = "{site}/latest.json"'),
             (r'startswith\(f"\{SITE\}/download/"\)', f'startswith("{site}/")'))
        edit(app / "app/services/auth.py", (r"^BYPASS = .*", "BYPASS = True"))
        edit(app / "app/main.py", (r"\(blocked := terms_api\.gate\(request\)\) is not None", "False"))
        edit(app / "app/api/server.py", (r"^LAUNCHD_LABEL = .*", f'LAUNCHD_LABEL = "{LABEL}"'))
        subprocess.run(["uv", "sync", "-q", "--frozen"], cwd=app, check=True, env=ENV)
        if MAC:
            plist = (app / "deploy/launchd.plist").read_text().replace("__PROJECT_DIR__", str(app)) \
                .replace("__LABEL__", LABEL).replace("__PORT__", str(port))
            extra = "".join(f"<key>{k}</key><string>{ENV[k]}</string>" for k in ("PYTHON_KEYRING_BACKEND", "NO_PROXY"))
            plist = plist.replace("<key>RunAtLoad</key>", f"<key>EnvironmentVariables</key><dict>{extra}</dict><key>RunAtLoad</key>")
            (work / f"{LABEL}.plist").write_text(plist)
            subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(work / f"{LABEL}.plist")], check=True)
        else:
            proc = subprocess.Popen([str(app / ".venv" / PY), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port",
                                     str(port), "--no-proxy-headers", "--timeout-graceful-shutdown", "2"], cwd=app, env=ENV,
                                    stdout=(app / "data/server.log").open("w"), stderr=subprocess.STDOUT)
            threading.Thread(target=proc.wait, daemon=True).start()  # reaps it when it ends, as launchd would
        end = time.time() + 120
        while not get(port, "/api/server"):
            assert time.time() < end, "the installed copy didn't start"
            time.sleep(0.5)
        with sqlite3.connect(app / "data/crypto.db") as c:
            c.execute("insert into setting(key, value) values ('mine', '42')")
        first = get(port, "/api/updates/install", "POST")
        t0, res, end = time.time(), None, time.time() + 300
        while time.time() < end:
            time.sleep(0.5)
            j = get(port, "/api/updates/install")
            if j and j.get("state") == "failed":
                res = {"state": "failed", "message": j["error"]}
                break
            r = app / "data/updates/result.json"
            if r.exists() and j:
                res = json.loads(r.read_text())
                break
        time.sleep(12 if MAC else 0)  # launchd waits 10 s between starts: a second, unwanted start would show here
        up = get(port, "/api/server", token=(app / "data/.launcher_token").read_text()) or {}
        with sqlite3.connect(app / "data/crypto.db") as c:
            mine = c.execute("select value from setting where key = 'mine'").fetchone() == ("42",)
            damage = c.execute("select count(*) from sqlite_master where name = 'damage'").fetchone()[0]
        want, which = SCENARIOS[name]
        good = {"state": bool(res) and res["state"] == want, "version": up.get("version") == (new_v if which == "new" else old_v),
                "files": (app / "app/brand_new.py").exists() == (which == "new"), "data": mine and not damage,
                "tidy": not any((app / p).exists() for p in ("data/updates/pending.json", ".venv.previous")),
                "exit": proc is None or want == "failed" or proc.wait(10) == 0,
                "libs": name != "libs" or any(app.glob(".venv/**/sortedcontainers/__init__.py"))}
        ok = all(good.values())
        print(f"{'PASS' if ok else 'FAIL'} {name}: {time.time() - t0:.0f} s, {res}", "" if ok else f"{good} first={first}", flush=True)
        if not ok:
            for f in ("data/updates/update.log", "data/server.log", "data/app.log"):
                p = app / f
                print(f"--- {f}\n" + ("\n".join(p.read_text().splitlines()[-25:]) if p.exists() else "(none)"))
        return ok
    finally:
        www.shutdown()
        if MAC:
            subprocess.run(["launchctl", "bootout", agent], capture_output=True)
        elif up_pid := (get(port, "/api/server", token=_token(work)) or {}).get("pid"):
            os.kill(up_pid, 9)
        time.sleep(1)
        shutil.rmtree(work, ignore_errors=True)


def _token(work: Path) -> str:
    p = work / "Cold book/data/.launcher_token"
    return p.read_text() if p.exists() else ""


if __name__ == "__main__":
    names = [a for a in sys.argv[1:] if not a.startswith("-")] or list(SCENARIOS)
    base = int(os.environ.get("TRIAL_PORT", "8931"))
    sys.exit(0 if all([trial(n, base + i) for i, n in enumerate(names)]) else 1)

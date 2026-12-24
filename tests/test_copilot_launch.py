"""Opening the Copilot app before a sync, how fresh its copy is, and reading while it reorganizes its files."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.plugins.copilot_money import launch, reader as cl, service as copilot
from tests.test_copilot import H, _f, _vi, cache, session, write_log  # noqa: F401 (fixtures)

GLOBAL = b"\x85target_global\x00\x01\x80"
OLD = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)


def _seen(at):
    return GLOBAL, _f(3, _vi(1, int(at.timestamp())))


def _main(root):
    return cl.find_db(root)


@pytest.fixture()
def mac(monkeypatch, cache):  # noqa: F811
    """A Mac with Copilot closed. `mac.on_open` runs when it is opened; time passes only through sleep()."""
    clock = SimpleNamespace(t=0.0)
    m = SimpleNamespace(root=cache, calls=[], open=False, rc=0, on_open=lambda: None, clock=clock)

    def run(args):
        m.calls.append(args)
        if args[0].endswith("lsappinfo"):
            return SimpleNamespace(stdout='ASN:0x0-0x1-"Copilot":\n' if m.open else "\n", returncode=0)
        if m.rc == 0:
            m.open = True
            m.on_open()
        return SimpleNamespace(stdout="", returncode=m.rc)

    def sleep(sec):
        clock.t += sec

    monkeypatch.setattr(launch, "IS_MAC", True)
    monkeypatch.setattr(launch, "_run", run)
    monkeypatch.setattr(launch, "time", SimpleNamespace(monotonic=lambda: clock.t, sleep=sleep))
    write_log(_main(cache) / "000022.log", 3000, [_seen(OLD)])
    return m


def test_closed_copilot_is_opened_in_the_background_and_waited_for(mac):
    mac.on_open = lambda: write_log(_main(mac.root) / "000022.log", 3000,
                                    [_seen(OLD), _seen(datetime.now(timezone.utc) + timedelta(seconds=2))])
    said = []
    assert launch.refresh(mac.root, said.append) == "opened"
    assert mac.calls[-1] == ["/usr/bin/open", "-g", "-j", "-b", "com.copilot.production"]
    assert launch.QUIET <= mac.clock.t < launch.WAIT and said


def test_a_running_copilot_is_left_alone(mac):
    mac.open = True
    assert launch.refresh(mac.root) == "running"
    assert len(mac.calls) == 1 and mac.clock.t == 0


def test_the_old_time_written_again_is_not_news(mac):
    mac.on_open = lambda: write_log(_main(mac.root) / "000022.log", 3000, [_seen(OLD), _seen(OLD)])
    assert launch.refresh(mac.root) == "timeout"
    assert mac.clock.t >= launch.WAIT


def test_failing_to_open_never_stops_the_sync(mac, session, monkeypatch):  # noqa: F811
    mac.rc = 1
    assert launch.refresh(mac.root) == "failed"

    def boom(args):
        raise TimeoutError

    monkeypatch.setattr(launch, "_run", boom)
    monkeypatch.delenv("COPILOT_DATA_DIR", raising=False)
    monkeypatch.setattr(cl, "DEFAULT_ROOT", mac.root)
    assert copilot.CopilotSync(session).run() == 8


def test_sync_opens_copilot_unless_switched_off_and_saves_the_age(mac, session, monkeypatch):  # noqa: F811
    monkeypatch.delenv("COPILOT_DATA_DIR", raising=False)
    monkeypatch.setattr(cl, "DEFAULT_ROOT", mac.root)
    copilot.set_auto_open(session, False)
    copilot.CopilotSync(session).run()
    assert mac.calls == []
    assert copilot._kv_get(session, "copilot_refreshed_at") == OLD.isoformat()
    copilot.set_auto_open(session, True)
    copilot.CopilotSync(session, mac.root).run()  # a folder of its own: not the app's data
    assert mac.calls == []
    copilot.CopilotSync(session).run()
    assert mac.open


def test_switch_and_age_in_the_api(cache, session, monkeypatch):  # noqa: F811
    from app import main, scheduler

    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(scheduler, "reschedule", lambda *a: None)
    monkeypatch.setattr(scheduler, "trigger_ledger_sync_async", lambda: None)
    monkeypatch.setattr("app.api.routes._prices.current", lambda: {})
    monkeypatch.setenv("COPILOT_DATA_DIR", str(cache))
    write_log(_main(cache) / "000022.log", 3000, [_seen(OLD)])
    with TestClient(main.app, base_url="http://127.0.0.1:8787") as c:
        c.put("/api/plugins/copilot_money", json={"enabled": True, "acknowledged": True}, headers=H)
        assert c.put("/api/settings/copilot", headers=H).json()["auto_open"] is True
        copilot.CopilotSync(session).run()
        assert c.get("/api/networth").json()["copilot"]["refreshed_at"] == OLD.isoformat()
        assert c.put("/api/copilot/auto-open", json={"enabled": False}, headers=H).json()["auto_open"] is False
        assert c.get("/api/copilot").json()["auto_open"] is False


def test_files_replaced_during_the_read_are_read_again(cache, monkeypatch):  # noqa: F811
    folder = _main(cache)
    monkeypatch.setattr(cl.time, "sleep", lambda s: None)
    real, moved = cl.read_table, []

    def read_table(path, want=None):
        if not moved:  # Copilot rewrites the table under a new name just as it is opened
            moved.append(path.rename(folder / "000030.ldb"))
        return real(path, want)

    monkeypatch.setattr(cl, "read_table", read_table)
    rows, _ = cl.read_accounts(cache)
    assert len(rows) == 9

    def always(path, want=None):
        path.rename(folder / f"{int(path.stem) + 1:06}.ldb")
        return iter(())

    monkeypatch.setattr(cl, "read_table", always)
    with pytest.raises(cl.CopilotLocalError, match="busy"):
        cl.read_accounts(cache)

"""The server started at log in answers every page, so it must not run as a throttled background job."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_launchd_agent_is_not_a_background_job():
    plist = (ROOT / "deploy" / "launchd.plist").read_text()
    # macOS throttles CPU, disk and timers of a Background job whenever the Mac is busy (pages took seconds).
    assert re.search(r"<key>ProcessType</key>\s*<string>Interactive</string>", plist)
    assert "<string>Background</string>" not in plist


def test_windows_task_runs_at_normal_priority():
    ps1 = (ROOT / "scripts" / "install_autostart.ps1").read_text()
    # Task Scheduler's default priority (7) is below normal; 4 is normal.
    assert re.search(r"New-ScheduledTaskSettingsSet[^\n]*`\s*\n[^\n]*-Priority 4", ps1)

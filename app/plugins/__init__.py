"""Optional plugins: features that are off until you turn them on in Settings → Plugins.

A plugin is something most people won't need, or that depends on another product in a way that
could break or that its maker hasn't approved. Core features never import a plugin unless it is on.

Each plugin's on/off state is a row in the `setting` table: plugin:<id> = "1" or "0".
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session

from app.db import get_session
from app.models import Setting

PLUGINS: dict[str, dict] = {
    "copilot_money": {
        "name": "Copilot Money",
        "summary": "Adds bank, investment, credit card, loan and home balances from the Copilot Money Mac app "
                   "to the Net worth view, and if you like their transactions to the Accounts page. Read-only, and "
                   "nothing leaves this computer.",
        "warning": "Experimental and unofficial. It reads the private data cache of the Copilot Money Mac app, "
                   "which Copilot doesn't document or support. A Copilot update can break it at any time, and "
                   "reading that cache may not be allowed by Copilot's terms of service. Check them before you "
                   "turn this on. This project isn't affiliated with or endorsed by Copilot Money.",
        "platforms": ["mac"],
    },
    "ai_import": {
        "name": "AI import helper",
        "summary": "When you import a spreadsheet Coldbook can't work out by itself, asks Anthropic's Claude to "
                   "suggest which column is which. You check the suggestion before anything is imported.",
        "warning": "This is the one part of Coldbook that sends some of your data to another company, and only "
                   "when you press \"Ask AI to map this\". It sends the sheet names, the column headings and up to "
                   "20 sample rows from each sheet (5 sheets at most, each cell cut to 60 characters) to "
                   "Anthropic's API, using your own API key. Amounts and names in the sample are masked unless you "
                   "switch that off, and you can see exactly what will be sent before sending it. Nothing else is "
                   "sent: not the rest of the file, not its name, not your accounts. Anthropic's terms and prices "
                   "apply to what you send (each request costs a little on your key). The rest of Coldbook stays "
                   "on this computer.",
        "platforms": ["mac", "windows", "linux"],
    },
}


def _get(s: Session, key: str) -> str | None:
    row = s.get(Setting, key)
    return row.value if row else None


def is_on(s: Session | None, pid: str) -> bool:
    if pid not in PLUGINS:
        return False
    if s is None:
        from app.db import get_engine

        with Session(get_engine()) as s2:
            return is_on(s2, pid)
    v = _get(s, f"plugin:{pid}")
    if v is None and pid == "copilot_money":
        # Installs from before plugins existed: Copilot already turned on means the plugin is on.
        return _get(s, "copilot_enabled") == "1"
    return v == "1"


def set_on(s: Session, pid: str, on: bool) -> None:
    row = s.get(Setting, f"plugin:{pid}") or Setting(key=f"plugin:{pid}", value="0")
    row.value = "1" if on else "0"
    s.add(row)
    s.commit()
    if not on and pid == "copilot_money":
        from app.plugins.copilot_money import service

        service.set_enabled(s, False)  # removes everything read from Copilot


def listing(s: Session) -> list[dict]:
    return [{"id": pid, **meta, "enabled": is_on(s, pid)} for pid, meta in PLUGINS.items()]


router = APIRouter()


class Toggle(BaseModel):
    enabled: bool
    acknowledged: bool = False  # the plugin's warning was shown and accepted


@router.get("/api/plugins")
def get_plugins(s: Session = Depends(get_session)):
    return {"plugins": listing(s)}


@router.put("/api/plugins/{pid}")
def put_plugin(pid: str, body: Toggle, s: Session = Depends(get_session)):
    if pid not in PLUGINS:
        raise HTTPException(404, "No such plugin")
    if body.enabled and not body.acknowledged:
        raise HTTPException(400, "Read and accept the plugin's warning first.")
    set_on(s, pid, body.enabled)
    return {"plugins": listing(s)}

"""Optional plugins: features that are off until you turn them on in Settings → Plugins.

A plugin is something most people won't need, or that depends on another product in a way that
could break or that its maker hasn't approved. Core features never import a plugin unless it is on.

Each plugin's on/off state is a row in the `setting` table: plugin:<id> = "1" or "0".
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import Session

from app.db import get_session
from app.models import Setting
from app.services import region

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
    "assistant": {
        "name": "Ask Coldbook",
        "summary": "A chat panel on every page that answers questions about your own data, such as how your net "
                   "worth changed and why, what you spent on what, how budgets are going, or which crypto lots turn "
                   "long term soon. Anthropic's Claude writes the answers, with your own API key or Anthropic sign-in. It only reads: it "
                   "can't change, buy or send anything.",
        "warning": "This sends some of your data to Anthropic, a separate company, using your own API key or sign-in, every time "
                   "you ask a question. What is sent: your question, the earlier questions and answers of the same "
                   "conversation, and the results of the read-only lookups Claude asks for to answer it, which can "
                   "include balances, account and payee names, transactions, holdings and tax figures. What is never "
                   "sent: your keys, wallet addresses, xpubs, transaction hashes, property street addresses and metal "
                   "locations. Each answer shows exactly what was sent. Anthropic's terms, privacy policy and prices "
                   "apply (each question costs a few cents on your key; you can set a monthly cap). Answers can be "
                   "wrong: check figures that matter on their page, and it is not tax, legal or investment advice. "
                   "Your conversations are kept on this computer only.",
        "platforms": ["mac", "windows", "linux"],
    },
    "plaid": {
        "name": "Plaid bank connections",
        "summary": "Links your own bank, card and loan logins through Plaid, with your own free Plaid developer "
                   "account, so their balances and transactions come in by themselves. Good for a few personal "
                   "logins.",
        "warning": "Your bank data goes through Plaid, a separate company you sign up with yourself, under Plaid's "
                   "terms and prices. You sign in to your bank on Plaid's own page, so Coldbook never sees your bank "
                   "password; your Plaid keys and each login's access key are kept in your system's key store. "
                   "Plaid's free Trial plan allows 10 bank logins for the life of your Plaid account: removing one "
                   "never gives its slot back, and moving to a paid plan can't be undone. This project isn't "
                   "affiliated with or endorsed by Plaid.",
        "platforms": ["mac", "windows", "linux"],
    },
    "emergency": {
        "name": "Emergency packet",
        "summary": "Prepares what someone you trust would need if you couldn't act: first steps, your accounts, how to "
                   "get in and who to call. It becomes one encrypted file that opens in any web browser with any two of "
                   "three codes, without Coldbook or this computer.",
        "warning": "What you write here can open your most important accounts. Coldbook keeps it encrypted with a "
                   "password of its own, which can't be reset: if you forget it, you start again. Anyone who holds a "
                   "copy of the file and two of the three codes can read it, and a copy you gave away can't be taken "
                   "back, only replaced. Keep the codes apart. Never put recovery words or a wallet passphrase in it. "
                   "It isn't a will or a power of attorney and gives nobody legal authority: ask a lawyer about those.",
        "platforms": ["mac", "windows", "linux"],
    },
    "phone_access": {
        "name": "Phone access",
        "summary": "Open Coldbook from your own iPhone or Android phone, wherever you are, through Tailscale: a "
                   "free private network between your own devices. Coldbook still runs only on this computer.",
        "warning": "This lets your phone reach Coldbook through Tailscale, a separate company's service you sign up "
                   "for yourself. Only devices signed in to your own Tailscale account can connect, and Coldbook "
                   "still asks for your password. Tailscale Funnel (which would put it on the public internet) is "
                   "always refused. Anyone you share your tailnet with, or who gets hold of a signed-in device, "
                   "could reach the sign-in page. Keep a strong password, and turn this off when you don't need it. "
                   "This project isn't affiliated with or endorsed by Tailscale.",
        "platforms": ["mac", "windows", "linux"],
    },
}


def _get(s: Session, key: str) -> str | None:
    row = s.get(Setting, key)
    return row.value if row else None


def available(pid: str) -> bool:
    """Copilot Money is sold in the US only. In Canada its plugin isn't offered and counts as off; its saved state
    and its data stay, so it's back when you switch to the US."""
    return pid != "copilot_money" or region.has("copilot")


def is_on(s: Session | None, pid: str) -> bool:
    if pid not in PLUGINS or not available(pid):
        return False
    if pid == "phone_access":  # kept in data/auth.json, where the host check reads it on every request
        from app.services import remote_access

        return remote_access.settings()["enabled"]
    if pid == "emergency":  # demo mode shows it with made-up content
        from app import demo

        if demo.ACTIVE:
            return True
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
    if pid == "phone_access":
        from app.services import auth, remote_access, tailscale

        auth.set_remote(enabled=on)
        if on:
            remote_access.detect(force=True)
        else:
            try:
                tailscale.serve_off(__import__("app.config", fromlist=["x"]).get_settings().PORT)
            except Exception:  # noqa: BLE001  Tailscale missing or not answering: nothing is being shared then
                pass
        return
    row = s.get(Setting, f"plugin:{pid}") or Setting(key=f"plugin:{pid}", value="0")
    row.value = "1" if on else "0"
    s.add(row)
    s.commit()
    if not on and pid == "copilot_money":
        from app.plugins.copilot_money import service

        service.set_enabled(s, False)  # removes everything read from Copilot


def listing(s: Session) -> list[dict]:
    from app.services import region

    out = [{"id": pid, **meta, "enabled": is_on(s, pid)} for pid, meta in PLUGINS.items() if available(pid)]
    if not region.has("tax"):  # its tax tools are off there too
        for p in out:
            p["summary"] = p["summary"].replace("how budgets are going, or which crypto lots turn long term soon.",
                                                "or how budgets are going.")
    return out


router = APIRouter()


class Toggle(BaseModel):
    enabled: bool
    acknowledged: bool = False  # the plugin's warning was shown and accepted


@router.get("/api/plugins")
def get_plugins(s: Session = Depends(get_session)):
    return {"plugins": listing(s)}


@router.put("/api/plugins/{pid}")
def put_plugin(pid: str, body: Toggle, request: Request, s: Session = Depends(get_session)):
    if pid not in PLUGINS or not available(pid):
        raise HTTPException(404, "No such plugin")
    if body.enabled and not body.acknowledged:
        raise HTTPException(400, "Read and accept the plugin's warning first.")
    if pid in ("phone_access", "assistant", "emergency") and body.enabled:  # opens a way in, sends data out, or keeps passwords
        from app.api.auth import require_recent_auth

        if getattr(request.state, "remote", False):
            raise HTTPException(403, f"Turn on {PLUGINS[pid]['name']} from the computer Coldbook runs on")
        require_recent_auth(request)
    set_on(s, pid, body.enabled)
    return {"plugins": listing(s)}

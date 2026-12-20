"""Settings, the API key, and what the assistant has cost.

The key is the Keychain item ANTHROPIC_API_KEY, the same one the AI import helper uses, so one key serves both.
It is written through a write-only endpoint, never returned and never logged.

Settings are rows in `setting`: assistant:model, assistant:cap_usd (monthly cap in dollars, 0 = none),
assistant:keep_days (how long conversations are kept, 0 = until you delete them), assistant:phone ("1" = may be
used from a phone through the Phone access plugin), assistant:auth ("ant" = use the person's own `ant auth login`
instead of a stored key; absent = the key). Usage per month is assistant:usage:YYYY-MM (JSON).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel import Session, delete, select

from app.models import AssistantConversation, AssistantMessage, Setting

PLUGIN = "assistant"
KEY_ITEM = "ANTHROPIC_API_KEY"  # shared with app/plugins/ai_import
DEFAULT_MODEL = "claude-opus-5-5"
MODELS = {  # the choices offered in Settings; any other Claude model name can be typed in
    "claude-opus-5-5": "Opus 5.5 (best)",
    "claude-sonnet-5-5": "Sonnet 5.5 (half the cost)",
    "claude-haiku-5-5": "Haiku 5.5 (cheapest)",
}
DEFAULT_CAP = 20.0
DEFAULT_KEEP = 90
KEEP_CHOICES = (1, 7, 30, 90, 365, 0)

# US dollars per million tokens: input, output, cache write (5 minutes), cache read. Anthropic's price list,
# December 2026. A model not listed is priced like Opus (an estimate, said so in the panel).
PRICES = {
    "claude-fable-5": (8.0, 40.0, 10.0, 0.20),
    "claude-opus-5": (4.0, 20.0, 5.0, 0.20),
    "claude-sonnet-5": (2.0, 10.0, 2.50, 0.10),
    "claude-haiku-5": (0.10, 0.50, 0.125, 0.01),  # prompts up to 100,000 tokens
}
HAIKU_LONG = (0.50, 2.50, 0.625, 0.05)  # Haiku 5.5 prompts over 100,000 tokens


def _get(s: Session, key: str) -> str | None:
    row = s.get(Setting, key)
    return row.value if row else None


def _put(s: Session, key: str, value: str | None) -> None:
    row = s.get(Setting, key)
    if value is None:
        if row is not None:
            s.delete(row)
    else:
        row = row or Setting(key=key, value=value)
        row.value = value
        s.add(row)
    s.commit()


# ---- the key ------------------------------------------------------------------------------------------------


def _keychain():
    from app.services import accounts

    return accounts.keychain


def api_key() -> str | None:
    try:
        return _keychain().get(KEY_ITEM) or None
    except Exception:
        return None


def save_key(key: str) -> None:
    key = key.strip()
    if not key.startswith("sk-ant-") or len(key) < 24 or len(key) > 400 or re.search(r"\s", key):
        raise ValueError("That doesn't look like an Anthropic API key (it starts with sk-ant-).")
    _keychain().set(KEY_ITEM, key)


def remove_key() -> None:
    _keychain().delete(KEY_ITEM)


# ---- the ant sign-in ------------------------------------------------------------------------------------------
# Instead of a pasted key, Coldbook can use the person's own `ant auth login` (Claude Console sign-in on this
# computer, billed to their Console/API account like a key; never a claude.ai Pro/Max plan). antsetup.py installs
# ant and runs the browser sign-in from Settings. Each request asks `ant` for a short-lived access token,
# which is kept in memory only, a few minutes at most, and never written anywhere.

AUTHS = ("key", "ant")
ANT_TTL = 240  # seconds a token is reused before asking ant again (ant refreshes it when needed)
_ant_cache: dict = {"token": None, "at": 0.0}
_ant_lock = threading.Lock()


SETUP_AT = "Settings → Plugins → Ask Coldbook"
APACHE_ANT = ("Apache Ant (the Java build tool) is installed under the name ant, not Anthropic's ant. Remove it with "
              f"brew uninstall ant in a terminal, then use Install ant in {SETUP_AT}.")


def _is_apache_ant(p: Path) -> bool:
    """Homebrew's `ant` formula is Apache Ant, the Java build tool: a shell script that sets ANT_HOME."""
    try:
        real = str(p.resolve())
        if "/Cellar/ant/" in real or "apache-ant" in real.lower():
            return True
        with open(p, "rb") as f:
            head = f.read(8192)
        return b"ANT_HOME" in head or b"Apache Ant" in head
    except OSError:
        return False


def _ant_candidates() -> list[Path]:
    home = Path.home()
    name = "ant.exe" if sys.platform == "win32" else "ant"
    out = [Path(d) / name for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local")
        out += [home / ".local/bin/ant.exe", local / "Programs/ant/ant.exe", local / "ant/ant.exe",
                home / ".ant/bin/ant.exe"]
    else:  # the login agent's PATH is short, so the usual install places are tried too
        out += [home / ".local/bin/ant", home / ".ant/bin/ant", home / "bin/ant", Path("/opt/homebrew/bin/ant"),
                Path("/usr/local/bin/ant")]
    return out


def _find_ant() -> tuple[str | None, bool]:
    """(path of Anthropic's ant CLI or None, whether only Apache Ant was found)."""
    apache = False
    for p in _ant_candidates():
        if p.is_file() and os.access(p, os.X_OK):
            if _is_apache_ant(p):
                apache = True
                continue
            return str(p), False
    return None, apache


def ant_path() -> str | None:
    """Where Anthropic's ant CLI is (Apache Ant, the Java build tool with the same name, is skipped)."""
    return _find_ant()[0]


class AntError(Exception):
    """Something to tell the person about the ant sign-in. Never holds a token."""


def ant_token(fresh: bool = False) -> str:
    with _ant_lock:
        if not fresh and _ant_cache["token"] and time.monotonic() - _ant_cache["at"] < ANT_TTL:
            return _ant_cache["token"]
        exe, apache = _find_ant()
        if not exe and apache:
            raise AntError(APACHE_ANT)
        if not exe:
            raise AntError("Coldbook couldn't find the ant command on this computer. Install it with one click in "
                           f"{SETUP_AT}, then sign in there.")
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        try:
            r = subprocess.run([exe, "auth", "print-credentials", "--access-token"], capture_output=True,
                               text=True, timeout=30, env=env, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise AntError("ant took too long to answer. Try again, or run: ant auth status") from None
        except OSError:
            raise AntError("Coldbook couldn't run the ant command. Run ant auth status in a terminal.") from None
        token = (r.stdout or "").strip()
        if "Buildfile:" in token or "Buildfile:" in (r.stderr or ""):
            raise AntError(APACHE_ANT)
        if r.returncode != 0 or not token or len(token) > 8000 or re.search(r"\s", token) or token.startswith("{"):
            # stderr isn't shown: it could hold account details.
            raise AntError("You're not signed in to Anthropic on this computer, or the sign-in has expired. "
                           f"Sign in again in {SETUP_AT} (or run ant auth login in a terminal).")
        _ant_cache.update(token=token, at=time.monotonic())
        return token


def forget_ant_token() -> None:
    with _ant_lock:
        _ant_cache.update(token=None, at=0.0)


def auth(s: Session) -> str:
    v = _get(s, "assistant:auth")
    return v if v in AUTHS else "key"


def set_auth(s: Session, value: str) -> None:
    if value not in AUTHS:
        raise ValueError("Choose an API key or your ant sign-in.")
    _put(s, "assistant:auth", None if value == "key" else value)
    forget_ant_token()


# ---- settings -----------------------------------------------------------------------------------------------


def model(s: Session) -> str:
    return _get(s, "assistant:model") or DEFAULT_MODEL


def set_model(s: Session, name: str | None) -> None:
    name = (name or "").strip()
    if not name or name == DEFAULT_MODEL:
        _put(s, "assistant:model", None)
        return
    if not re.fullmatch(r"claude-[a-z0-9][a-z0-9.\-]{2,70}", name):
        raise ValueError("That doesn't look like a Claude model name. An example: " + DEFAULT_MODEL)
    _put(s, "assistant:model", name)


def cap(s: Session) -> float:
    v = _get(s, "assistant:cap_usd")
    try:
        return max(0.0, float(v)) if v is not None else DEFAULT_CAP
    except ValueError:
        return DEFAULT_CAP


def set_cap(s: Session, usd: float) -> None:
    if usd < 0 or usd > 10000:
        raise ValueError("The monthly cap is between $0 (no cap) and $10,000.")
    _put(s, "assistant:cap_usd", f"{usd:.2f}")


def keep_days(s: Session) -> int:
    v = _get(s, "assistant:keep_days")
    try:
        return int(v) if v is not None else DEFAULT_KEEP
    except ValueError:
        return DEFAULT_KEEP


def set_keep_days(s: Session, days: int) -> None:
    if days not in KEEP_CHOICES:
        raise ValueError("Keep conversations for 1, 7, 30, 90 or 365 days, or until you delete them (0).")
    _put(s, "assistant:keep_days", str(days))
    sweep(s)


def phone_allowed(s: Session) -> bool:
    return _get(s, "assistant:phone") == "1"


def set_phone(s: Session, on: bool) -> None:
    _put(s, "assistant:phone", "1" if on else None)


# ---- usage and cost -----------------------------------------------------------------------------------------


def price_of(model_name: str, prompt_tokens: int = 0) -> tuple[tuple[float, float, float, float], bool]:
    """(input, output, cache write, cache read) per million tokens, and whether the model is in the list."""
    for prefix, p in PRICES.items():
        if model_name.startswith(prefix):
            if prefix == "claude-haiku-5" and prompt_tokens > 100_000:
                return HAIKU_LONG, True
            return p, True
    return PRICES["claude-opus-5"], False


def cost_of(model_name: str, usage: dict) -> float:
    """Dollars for one request's usage (input_tokens counts only the uncached part, as Anthropic reports it)."""
    i, o = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
    cw, cr = usage.get("cache_creation_input_tokens", 0), usage.get("cache_read_input_tokens", 0)
    (pi, po, pw, pr), _ = price_of(model_name, i + cw + cr)
    return (i * pi + o * po + cw * pw + cr * pr) / 1_000_000


def _month(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y-%m")


def usage(s: Session, month: str | None = None) -> dict:
    raw = _get(s, f"assistant:usage:{month or _month()}")
    try:
        u = json.loads(raw) if raw else {}
    except ValueError:
        u = {}
    return {"cost_usd": round(float(u.get("cost_usd", 0.0)), 4), "questions": int(u.get("questions", 0)),
            "input_tokens": int(u.get("input_tokens", 0)), "output_tokens": int(u.get("output_tokens", 0))}


def add_usage(s: Session, cost: float, input_tokens: int, output_tokens: int, question: bool = False) -> dict:
    u = usage(s)
    u["cost_usd"] = round(u["cost_usd"] + cost, 6)
    u["input_tokens"] += input_tokens
    u["output_tokens"] += output_tokens
    u["questions"] += 1 if question else 0
    _put(s, f"assistant:usage:{_month()}", json.dumps(u))
    return u


def over_cap(s: Session) -> bool:
    c = cap(s)
    return c > 0 and usage(s)["cost_usd"] >= c


# ---- conversations ------------------------------------------------------------------------------------------


def sweep(s: Session) -> int:
    """Delete conversations older than the "Keep conversations" setting. Returns how many."""
    days = keep_days(s)
    if days <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    old = s.exec(select(AssistantConversation.id).where(AssistantConversation.updated_at < cutoff)).all()
    for cid in old:
        delete_conversation(s, cid, commit=False)
    s.commit()
    return len(old)


def delete_conversation(s: Session, cid: int, commit: bool = True) -> bool:
    c = s.get(AssistantConversation, cid)
    s.exec(delete(AssistantMessage).where(AssistantMessage.conversation_id == cid))
    if c is not None:
        s.delete(c)
    if commit:
        s.commit()
    return c is not None


def status(s: Session, remote: bool = False) -> dict:
    from app import demo, plugins

    return {"plugin_on": plugins.is_on(s, PLUGIN), "key_saved": api_key() is not None or demo.ACTIVE,
            "auth": auth(s), "ant_found": ant_path() is not None, "apache_ant": _find_ant()[1],
            "ready": demo.ACTIVE or (api_key() is not None if auth(s) == "key" else ant_path() is not None),
            "demo": demo.ACTIVE, "model": model(s), "default_model": DEFAULT_MODEL, "models": MODELS,
            "model_priced": price_of(model(s))[1], "cap_usd": cap(s), "keep_days": keep_days(s),
            "keep_choices": list(KEEP_CHOICES), "phone": phone_allowed(s), "remote": remote,
            "usable_here": not remote or phone_allowed(s), "usage": usage(s), "over_cap": over_cap(s)}

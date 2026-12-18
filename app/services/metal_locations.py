"""Where your metals are kept, as codes.

An item only ever carries a short code ("HV1"). What the code stands for ("Home vault") is kept in the OS keychain
(service "coldbook", one item per code, `location:<CODE>`), never in the database, so the database, its backups,
the printed count sheet, CSV exports, logs and screenshots show codes only. The names come back only after you
confirm it's you (password or passkey, the same step-up as buys and sends), and only to the screen that asked.

This hides where things are from anyone who sees a screen, a printout or a copy of the database. It does not hide
them from someone who has your computer account and can sign in to Coldbook, since that is who may look.

The list of codes (no names) is a setting row, `metals:locations`.
"""
from __future__ import annotations

import json
import re

from sqlmodel import Session, func, select

from app.models import MetalItem, Setting

CODES_KEY = "metals:locations"
CODE_RE = re.compile(r"^[A-Z0-9-]{1,8}$")
NAME_MAX = 60


def item_name(code: str) -> str:
    return f"location:{code}"


def _keychain():
    from app.services import accounts

    return accounts.keychain


def norm_code(code: str | None) -> str:
    return (code or "").strip().upper()


def codes(s: Session) -> list[str]:
    row = s.get(Setting, CODES_KEY)
    try:
        out = json.loads(row.value) if row else []
    except ValueError:
        out = []
    return [c for c in out if isinstance(c, str)]


def _save_codes(s: Session, items: list[str]) -> None:
    value = json.dumps(sorted(set(items)))
    row = s.get(Setting, CODES_KEY)
    if row:
        row.value = value
    else:
        s.add(Setting(key=CODES_KEY, value=value))


def keychain_names(s: Session) -> list[str]:
    """The keychain items holding location names (for "remove keys" in Reset Database)."""
    return [item_name(c) for c in codes(s)]


def usage(s: Session) -> dict[str, dict]:
    rows = s.exec(select(MetalItem.location, func.count(MetalItem.id), func.sum(MetalItem.quantity))
                  .where(MetalItem.location.is_not(None)).group_by(MetalItem.location)).all()
    return {loc: {"items": n, "pieces": q or 0} for loc, n, q in rows if loc}


def summary(s: Session) -> dict:
    """Codes and how many items use each. No names: safe to show without unlocking."""
    from app.services.accounts import KeychainUnavailable

    known = codes(s)
    used = usage(s)
    out = []
    for c in known:
        try:
            named = _keychain().get(item_name(c)) is not None
        except KeychainUnavailable:
            named = None
        u = used.get(c, {"items": 0, "pieces": 0})
        out.append({"code": c, "items": u["items"], "pieces": u["pieces"], "named": named})
    plain = sum(u["items"] for loc, u in used.items() if loc not in known)
    return {"codes": out, "plain_items": plain}


def reveal(s: Session) -> dict[str, str | None]:
    """{code: name} straight from the keychain. Only for a step-up-confirmed request."""
    return {c: _keychain().get(item_name(c)) for c in codes(s)}


def _check_name(code: str, name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("Give the location a name")
    if len(name) > NAME_MAX:
        raise ValueError(f"Keep the name under {NAME_MAX} characters")
    squash = re.sub(r"[^A-Z0-9]", "", name.upper())
    if squash == re.sub(r"[^A-Z0-9]", "", code):
        raise ValueError("The code would give the name away. Pick a code that doesn't spell it.")
    return name


def add(s: Session, code: str, name: str) -> None:
    code = norm_code(code)
    if not CODE_RE.match(code):
        raise ValueError("A code is 1 to 8 letters, digits or dashes, e.g. HV1")
    if code in codes(s):
        raise ValueError(f"{code} is already a location")
    name = _check_name(code, name)
    _keychain().set(item_name(code), name)  # first, so a keychain failure leaves no nameless code behind
    _save_codes(s, codes(s) + [code])
    s.commit()


def update(s: Session, code: str, name: str | None = None, new_code: str | None = None) -> str:
    """Rename a location, give it a new code (its items follow), or both. Returns the code it ends up with."""
    code = norm_code(code)
    known = codes(s)
    if code not in known:
        raise LookupError("No such location")
    target = norm_code(new_code) if new_code else code
    if target != code:
        if not CODE_RE.match(target):
            raise ValueError("A code is 1 to 8 letters, digits or dashes, e.g. HV1")
        if target in known:
            raise ValueError(f"{target} is already a location")
    kc = _keychain()
    current = kc.get(item_name(code))
    final = _check_name(target, name if name is not None else (current or ""))
    kc.set(item_name(target), final)
    if target != code:
        for m in s.exec(select(MetalItem).where(MetalItem.location == code)).all():
            m.location = target
            s.add(m)
        _save_codes(s, [c for c in known if c != code] + [target])
        s.commit()
        kc.delete(item_name(code))
    return target


def delete(s: Session, code: str) -> None:
    code = norm_code(code)
    if code not in codes(s):
        raise LookupError("No such location")
    n = usage(s).get(code, {}).get("items", 0)
    if n:
        raise ValueError(f"{code} still holds {n} item{'s' if n != 1 else ''}. Move them first.")
    _save_codes(s, [c for c in codes(s) if c != code])
    s.commit()
    _keychain().delete(item_name(code))


def convert_plain(s: Session) -> dict[str, str]:
    """Items that still carry a location in plain words (from before 0.12.0) get a code each: L1, L2, ... The words
    move to the keychain. Returns {code: name} for the screen that asked (step-up confirmed)."""
    known = codes(s)
    plain = sorted({loc for loc in usage(s) if loc not in known})
    made: dict[str, str] = {}
    n = 0
    for text_ in plain:
        n += 1
        while f"L{n}" in known or f"L{n}" in made:
            n += 1
        code = f"L{n}"
        name = text_.strip()[:NAME_MAX] or code
        _keychain().set(item_name(code), name)
        made[code] = name
        for m in s.exec(select(MetalItem).where(MetalItem.location == text_)).all():
            m.location = code
            s.add(m)
    if made:
        _save_codes(s, known + list(made))
        s.commit()
    return made

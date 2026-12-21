"""Market estimates for graded coins from the PCGS price guide (PCGS Public API).

The API needs a token from a free PCGS account (https://www.pcgs.com/publicapi), kept in the OS keychain and
never shown again. It allows about 100 calls a day, so lookups are counted per day and identical coins share one
call. A coin is looked up by its PCGS certificate number when it has one, otherwise by its PCGS coin number and
grade, which also works for coins graded by NGC or others (the PCGS guide prices a grade, not a holder).

A price-guide value only replaces an estimate that came from PCGS before; an estimate you typed yourself stays
unless you look that coin up on purpose.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date

import httpx
from sqlmodel import Session, select

from app.models import MetalItem
from app.services import fx

log = logging.getLogger(__name__)

TOKEN_ITEM = "pcgs_token"
BASE = "https://api.pcgs.com/publicapi/"
SOURCE = "PCGS price guide"
DAILY_LIMIT = 100
KEEP_SPARE = 5  # leave a few calls for single lookups after a bulk update
CALLS_KEY = "metals:pcgs_calls"
GRADE_RE = re.compile(r"^\s*(?:[A-Z]{1,4}[- ]?)?(\d{1,2})\s*(\+)?", re.I)

_transport: httpx.BaseTransport | None = None  # tests


class PcgsError(RuntimeError):
    pass


def _keychain():
    from app.services import accounts

    return accounts.keychain


def has_token() -> bool:
    try:
        return bool(_keychain().get(TOKEN_ITEM))
    except Exception:
        return False


def set_token(token: str) -> None:
    token = (token or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if len(token) < 20 or any(c.isspace() for c in token):
        raise ValueError("That doesn't look like a PCGS API token. Copy the whole token from pcgs.com/publicapi.")
    _keychain().set(TOKEN_ITEM, token)


def clear_token() -> None:
    try:
        _keychain().delete(TOKEN_ITEM)
    except Exception:
        pass


def parse_grade(grade: str | None) -> tuple[int, bool] | None:
    """"MS64+" -> (64, True), "PR65" -> (65, False), "63" -> (63, False)."""
    m = GRADE_RE.match(grade or "")
    if not m:
        return None
    n = int(m.group(1))
    return (n, bool(m.group(2))) if 1 <= n <= 70 else None


def _kv(s: Session, key: str) -> str | None:
    from app.services.manual_assets import _kv as kv

    return kv(s, key)


def _kv_set(s: Session, key: str, value: str) -> None:
    from app.services.manual_assets import _kv_set as kv_set

    kv_set(s, key, value)


def calls_today(s: Session) -> int:
    try:
        d = json.loads(_kv(s, CALLS_KEY) or "{}")
    except ValueError:
        return 0
    return int(d.get("count", 0)) if d.get("date") == date.today().isoformat() else 0


def _count_call(s: Session) -> None:
    _kv_set(s, CALLS_KEY, json.dumps({"date": date.today().isoformat(), "count": calls_today(s) + 1}))
    s.commit()


def how(m: MetalItem) -> tuple[str, str] | None:
    """How this item can be looked up: ("cert", certNo) or ("grade", "pcgsNo|grade|plus"), or None."""
    if (m.grader or "").upper() == "PCGS" and (m.serial or "").strip().isdigit():
        return "cert", m.serial.strip()
    g = parse_grade(m.grade)
    if m.pcgs_no and g:
        return "grade", f"{m.pcgs_no}|{g[0]}|{str(g[1]).lower()}"
    return None


def _call(s: Session, kind: str, key: str) -> dict:
    token = _keychain().get(TOKEN_ITEM)
    if not token:
        raise PcgsError("Add your PCGS API token first (Settings → Precious metals → PCGS price guide)")
    if calls_today(s) >= DAILY_LIMIT:
        raise PcgsError(f"PCGS allows {DAILY_LIMIT} lookups a day and they are used up. Try again tomorrow.")
    if kind == "cert":
        path, params = f"coindetail/GetCoinFactsByCertNo/{key}", {}
    else:
        no, grade, plus = key.split("|")
        path, params = "coindetail/GetCoinFactsByGrade", {"PCGSNo": no, "GradeNo": grade, "PlusGrade": plus}
    _count_call(s)
    try:
        with httpx.Client(base_url=BASE, timeout=15.0, transport=_transport,
                          headers={"Authorization": f"bearer {token}", "Accept": "application/json"}) as c:
            r = c.get(path, params=params)
    except httpx.HTTPError as exc:
        raise PcgsError(f"PCGS didn't answer ({type(exc).__name__}). Try again later.") from None
    if r.status_code == 401:
        raise PcgsError("PCGS refused the token. Get a new one at pcgs.com/publicapi and save it again.")
    if r.status_code != 200:
        raise PcgsError(f"PCGS answered {r.status_code}. Try again later.")
    try:
        d = r.json()
    except ValueError:
        raise PcgsError("PCGS sent something that isn't JSON") from None
    if not d.get("IsValidRequest", True):
        raise PcgsError(f"PCGS: {d.get('ServerMessage') or 'request not valid'}")
    return d


def _value(d: dict) -> float | None:
    v = d.get("PriceGuideValue")
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _rate(s: Session) -> float:
    """The guide is in US dollars; what one is worth in your currency."""
    from app.api import routes

    rate = fx.now(routes._prices, s)
    if rate is None:
        raise PcgsError("There's no US dollar exchange rate right now. Try again later")
    return rate


def _apply(m: MetalItem, d: dict, kind: str, key: str, rate: float = 1.0) -> float | None:
    v = _value(d)
    if kind == "cert" and d.get("PCGSNo") and not m.pcgs_no:
        m.pcgs_no = str(d["PCGSNo"]).strip()[:12]
    if v is None:
        return None
    v = round(v * rate, 2)
    m.market_usd = round(v * m.quantity, 2)  # the estimate covers every piece in the row
    m.market_as_of = date.today()
    if kind == "cert":
        m.market_source = f"{SOURCE}, cert {key}"
    else:
        no, grade, plus = key.split("|")
        m.market_source = f"{SOURCE}, #{no} grade {grade}{'+' if plus == 'true' else ''}"
    return v


def lookup_one(s: Session, item_id: int) -> dict:
    m = s.get(MetalItem, item_id)
    if not m:
        raise LookupError("Item not found")
    h = how(m)
    if not h:
        raise ValueError("Needs a PCGS certificate number, or a PCGS coin number and a grade like MS63")
    rate = _rate(s)
    d = _call(s, *h)
    v = _apply(m, d, *h, rate)
    s.add(m)
    s.commit()
    if v is None:
        raise PcgsError("PCGS has no price-guide value for this coin and grade")
    return {"value": v, "source": m.market_source}


def _ours(m: MetalItem) -> bool:
    """A bulk update may replace an estimate only if there is none or PCGS set it."""
    return m.market_usd is None or (m.market_source or "").startswith(SOURCE)


def update_all(s: Session) -> dict:
    """Look up every coin that can be, one call per distinct coin and grade, within today's allowance."""
    items = [m for m in s.exec(select(MetalItem)).all() if how(m)]
    todo = [m for m in items if _ours(m)]
    kept = len(items) - len(todo)
    groups: dict[tuple[str, str], list[MetalItem]] = {}
    for m in todo:
        groups.setdefault(how(m), []).append(m)
    updated, no_price, failed, skipped = 0, 0, [], 0
    rate = _rate(s)
    for (kind, key), ms in groups.items():
        if calls_today(s) >= DAILY_LIMIT - KEEP_SPARE:
            skipped += len(ms)
            continue
        try:
            d = _call(s, kind, key)
        except PcgsError as exc:
            failed.append(str(exc))
            if "token" in str(exc) or "used up" in str(exc):
                skipped += len(ms)
                break
            continue
        for m in ms:
            if _apply(m, d, kind, key, rate) is None:
                no_price += 1
            else:
                updated += 1
            s.add(m)
        s.commit()
    without = len(s.exec(select(MetalItem.id).where(MetalItem.form == "coin")).all()) - len(items)
    return {"updated": updated, "no_price": no_price, "kept_yours": kept, "skipped": skipped,
            "not_lookupable": max(0, without), "errors": sorted(set(failed))[:3], "calls_today": calls_today(s)}


def status(s: Session) -> dict:
    items = s.exec(select(MetalItem)).all()
    return {"has_token": has_token(), "calls_today": calls_today(s), "daily_limit": DAILY_LIMIT,
            "lookupable": sum(1 for m in items if how(m)),
            "coins_without": sum(1 for m in items if m.form == "coin" and m.grade and not how(m))}

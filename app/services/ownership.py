"""Who owns what: businesses with an owner %, and per-account "Mine" settings.

Powers the Personal ("Mine") view. Each account (Ledger account, Coinbase, Copilot account, manual account,
an account from the Accounts page, property, the metals inventory) can be:
  - left as fully yours (the default: 100%),
  - assigned to a business, so it counts at that business's owner % (one % per business), or
  - excluded from your personal net worth entirely.
The "All" view ignores all of this and shows the full totals, exactly as before.

Stored in the Setting table (user data; never dropped):
  own:businesses        JSON list [{"id": "b1", "name": "Acme LLC", "pct": 50.0}]
  own:acct:<key>        JSON {"include": bool, "business": "b1" | null}
Account keys: ledger:<account id> (a Ledger hardware wallet account), coinbase (the Primary portfolio),
coinbase:personal, coinbase:business, copilot:<id>, manual:<id>, ledger_account:<id> (an account kept on the Accounts page),
property:<id>, metals.
"""
from __future__ import annotations

import json
import re

from sqlmodel import Session, select

from app.models import Setting

BUSINESSES = "own:businesses"
ACCT = "own:acct:"
VIEWS = ("all", "mine", "ent:<ids>")  # ent:me,b1 = only those entities' accounts, each at 100%
ME = "me"  # the "entity" of accounts that are fully yours


def _get(s: Session, key: str) -> str | None:
    row = s.get(Setting, key)
    return row.value if row else None


def _set(s: Session, key: str, value: str | None) -> None:
    row = s.get(Setting, key)
    if value is None:
        if row:
            s.delete(row)
        return
    row = row or Setting(key=key, value=value)
    row.value = value
    s.add(row)


# ---------------------------------------------------------------------------
# Businesses
# ---------------------------------------------------------------------------


def businesses(s: Session) -> list[dict]:
    try:
        rows = json.loads(_get(s, BUSINESSES) or "[]")
    except ValueError:
        rows = []
    return [{"id": str(b["id"]), "name": str(b.get("name") or ""), "pct": float(b.get("pct", 100))}
            for b in rows if isinstance(b, dict) and b.get("id")]


def _clean(name: str, pct) -> tuple[str, float]:
    name = (name or "").strip()
    if not name:
        raise ValueError("Give the business a name")
    if len(name) > 60:
        raise ValueError("Keep the name under 60 characters")
    try:
        pct = float(pct)
    except (TypeError, ValueError):
        raise ValueError("Enter your ownership as a percentage, e.g. 50") from None
    if not 0 <= pct <= 100:
        raise ValueError("Ownership must be between 0% and 100%")
    return name, round(pct, 4)


def save_business(s: Session, name: str, pct, bid: str | None = None) -> dict:
    name, pct = _clean(name, pct)
    rows = businesses(s)
    if any(b["name"].lower() == name.lower() and b["id"] != bid for b in rows):
        raise ValueError(f"There is already a business called {name}")
    if bid:
        b = next((b for b in rows if b["id"] == bid), None)
        if b is None:
            raise KeyError(bid)
        b.update(name=name, pct=pct)
    else:
        n = max([int(m.group(1)) for b in rows if (m := re.fullmatch(r"b(\d+)", b["id"]))] or [0]) + 1
        b = {"id": f"b{n}", "name": name, "pct": pct}
        rows.append(b)
    _set(s, BUSINESSES, json.dumps(rows))
    s.commit()
    return b


def delete_business(s: Session, bid: str) -> bool:
    rows = businesses(s)
    keep = [b for b in rows if b["id"] != bid]
    if len(keep) == len(rows):
        return False
    _set(s, BUSINESSES, json.dumps(keep))
    # Accounts that pointed at it go back to "fully mine" (still included or excluded as before).
    for key, a in assignments(s).items():
        if a["business"] == bid:
            _write(s, key, a["include"], None)
    s.commit()
    return True


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


def assignments(s: Session) -> dict[str, dict]:
    out = {}
    for row in s.exec(select(Setting).where(Setting.key.startswith(ACCT))).all():
        try:
            v = json.loads(row.value)
        except ValueError:
            continue
        out[row.key[len(ACCT):]] = {"include": bool(v.get("include", True)), "business": v.get("business") or None}
    return out


def _write(s: Session, key: str, include: bool, business: str | None) -> None:
    if include and not business:
        _set(s, ACCT + key, None)  # the default: fully mine
    else:
        _set(s, ACCT + key, json.dumps({"include": include, "business": business}))


def set_account(s: Session, key: str, include: bool, business: str | None) -> dict:
    if not key or len(key) > 300:
        raise ValueError("Unknown account")
    if business and business not in {b["id"] for b in businesses(s)}:
        raise ValueError("Unknown business")
    _write(s, key, include, business)
    s.commit()
    return {"include": include, "business": business}


class Shares:
    """Resolves each account's personal share once per request."""

    def __init__(self, s: Session, view: str = "all"):
        self.biz = {b["id"]: b for b in businesses(s)}
        self.acct = assignments(s)
        self.mine = view == "mine"
        self.entities: set[str] | None = None  # entity view: which entities to show
        if view.startswith("ent:"):
            ids = {x for x in view[4:].split(",") if x == ME or x in self.biz}
            self.entities = ids or {ME}
        self.filtering = self.mine or self.entities is not None
        self.used: dict[str, float] = {}  # key -> your share, for accounts actually shown (for the summary)

    def entity(self, key: str) -> str | None:
        """Who holds the account: "me", a business id, or None (not yours, e.g. someone else's)."""
        a = self.acct.get(key)
        if a is None:
            return ME
        if not a["include"]:
            return None
        return a["business"] if a["business"] in self.biz else ME

    def _own(self, key: str) -> float:
        e = self.entity(key)
        return 0.0 if e is None else 1.0 if e == ME else self.biz[e]["pct"] / 100

    def effective(self, key: str) -> float:
        if self.entities is not None:  # entity view: the entity's whole account, not your share of it
            return 1.0 if self.entity(key) in self.entities else 0.0
        return self._own(key) if self.mine else 1.0

    def factor(self, key: str) -> float:
        self.used[key] = self._own(key)
        return self.effective(key)

    def shown(self, key: str) -> bool:
        return not self.filtering or self.effective(key) > 0

    def info(self, key: str) -> dict:
        """What the UI shows next to an account (independent of the current view)."""
        a = self.acct.get(key) or {"include": True, "business": None}
        b = self.biz.get(a["business"]) if a["business"] else None
        share = 0.0 if not a["include"] else (b["pct"] if b else 100.0)
        return {"key": key, "include": a["include"], "business": b["id"] if b else None,
                "business_name": b["name"] if b else None, "share_pct": share, "shown": self.shown(key)}

    def summary(self) -> dict:
        hidden = sum(1 for f in self.used.values() if f == 0)
        partial = sum(1 for f in self.used.values() if 0 < f < 1)
        view = "entity" if self.entities is not None else "mine" if self.mine else "all"
        return {"view": view, "hidden": hidden, "partial": partial,
                "active": bool(hidden or partial),
                "entities": sorted(self.entities or [], key=lambda x: (x != ME, x)),
                "businesses": [{"id": b["id"], "name": b["name"], "pct": b["pct"],
                                "accounts": sum(1 for k, a in self.acct.items()
                                                if a["business"] == b["id"] and a["include"] and k in self.used)}
                               for b in self.biz.values()]}


def scale(v: float | None, f: float, nd: int = 2) -> float | None:
    return None if v is None else round(v * f, nd)

"""Where the person using Coldbook lives: the United States or Canada.

Asked once on the welcome page and changeable in Settings → Country (Setting `region`). It decides two things:

  home currency   the currency net worth, Spending, Budgets and Performance add up in (USD or CAD). Fields named
                  `*_usd` across the app hold amounts in the home currency; the name is older than Canada.
  what is shown   parts that don't work in Canada yet are switched off there: Coinbase (the account, buying,
                  recurring buys, sending), Taxes (US rules only), Copilot Money (sold in the US only) and the US
                  home-value sources. They are hidden and refused, never deleted: switching back shows them again
                  with their data.

Read-only wallet tracking stays on in Canada: it needs no exchange.

The region is kept in a module variable, loaded by init_db(), because templates, prices and every sum ask for it.
"""
from __future__ import annotations

import re

from sqlmodel import Session

KEY = "region"
DEFAULT = "US"

REGIONS: dict[str, dict] = {
    "US": {"name": "United States", "currency": "USD", "money": "US dollars", "hidden": frozenset()},
    "CA": {"name": "Canada", "currency": "CAD", "money": "Canadian dollars",
           "hidden": frozenset({"coinbase", "tax", "copilot", "us_home_values"})},
}

COINBASE_REQUEST_URL = (
    "https://github.com/gkhairallah/coldbook/issues/new?title=Coinbase%20support%20in%20Canada&body="
    "I%27d%20like%20Coldbook%20to%20work%20with%20Coinbase%20in%20Canada.%0A%0A"
    "What%20I%27d%20use%20it%20for%20(buying%2C%20history%2C%20taxes)%3A%0A%0A"
    "(This%20page%20is%20public%3A%20please%20leave%20out%20balances%2C%20addresses%20and%20personal%20details.)")

_code = DEFAULT


def code() -> str:
    return _code


def is_ca() -> bool:
    return _code == "CA"


def currency() -> str:
    """The home currency: what totals add up in."""
    return REGIONS[_code]["currency"]


def has(feature: str) -> bool:
    """Whether a part of the app (coinbase, tax, copilot, us_home_values) works in this region."""
    return feature not in REGIONS[_code]["hidden"]


def chosen(session: Session) -> str | None:
    """The saved choice, or None when it was never asked (installs from before 0.18.0 are US)."""
    from app.models import Setting

    row = session.get(Setting, KEY)
    return row.value if row and row.value in REGIONS else None


def load(session: Session) -> str:
    global _code
    _code = chosen(session) or DEFAULT
    return _code


def save(session: Session, new: str) -> str:
    from app.models import Setting

    if new not in REGIONS:
        raise ValueError("Choose the United States or Canada")
    row = session.get(Setting, KEY) or Setting(key=KEY, value=new)
    row.value = new
    session.add(row)
    session.commit()
    return load(session)


def info() -> dict:
    r = REGIONS[_code]
    return {"code": _code, "name": r["name"], "currency": r["currency"], "money": r["money"],
            "hidden": sorted(r["hidden"]),
            "choices": [{"code": c, "name": x["name"], "money": x["money"]} for c, x in REGIONS.items()]}


class _Words:
    """The Jinja global `R`: read at render time, so a switch shows on the next page load."""

    has = staticmethod(has)
    request_url = COINBASE_REQUEST_URL

    @property
    def code(self) -> str:
        return _code

    @property
    def ca(self) -> bool:
        return is_ca()

    @property
    def cur(self) -> str:
        return currency()

    @property
    def money(self) -> str:
        return REGIONS[_code]["money"]

    @property
    def name(self) -> str:
        return REGIONS[_code]["name"]


R = _Words()


# ---------------------------------------------------------------------------
# Requests refused where a part is switched off (checked in app/main.py after the terms gate)
# ---------------------------------------------------------------------------

_GATES: list[tuple[str, re.Pattern, str]] = [
    ("tax", re.compile(r"^/(tax|api/tax)(/|$)"), "The Taxes page"),
    ("coinbase", re.compile(r"^/api/(coinbase|trading|dca|transfers|moves)(/|$)"), "Coinbase"),
    ("coinbase", re.compile(r"^/api/settings/(coinbase|coinbase-keys|trading|exchange-limits)(/|$)"), "Coinbase"),
    ("copilot", re.compile(r"^/api/(copilot|settings/copilot|book/copilot-history)(/|$)"), "Copilot Money"),
    ("copilot", re.compile(r"^/api/book/budgets/from-copilot$"), "Copilot Money"),
    ("us_home_values", re.compile(r"^/api/settings/rentcast(/|$)"), "RentCast"),
    ("us_home_values", re.compile(r"^/api/properties/(\d+/(rentcast|taxes/check)|metros)$"), "US home values"),
]


def blocked_reason(path: str) -> str | None:
    if not REGIONS[_code]["hidden"]:
        return None
    for feature, pattern, what in _GATES:
        if not has(feature) and pattern.match(path):
            return what
    return None


def gate(request):
    what = blocked_reason(request.url.path)
    if what is None:
        return None
    from fastapi.responses import JSONResponse, RedirectResponse

    if request.method == "GET" and not request.url.path.startswith("/api/"):
        return RedirectResponse("/", status_code=303)
    return JSONResponse({"detail": f"{what} isn't available in Coldbook for {REGIONS[_code]['name']} yet. "
                                   "You can change your country in Settings → Country."},
                        status_code=403, headers={"X-Region": "blocked"})

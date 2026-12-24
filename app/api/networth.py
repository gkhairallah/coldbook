"""Net worth: crypto from this app plus manual accounts, the accounts kept on the Accounts page, properties,
precious metals and plugin accounts."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlmodel import Session

from app import plugins
from app.db import get_session
from app.services import region
from app.services.networth import CATEGORIES

router = APIRouter()


def _copilot(s: Session) -> dict:
    if plugins.is_on(s, "copilot_money"):
        from app.plugins.copilot_money.api import _view

        return _view(s)
    return {"plugin": False, "connected": False, "available": False, "data_as_of": None, "refreshed_at": None, "error": None,
            "accounts": []}


@router.get("/api/networth")
def networth(s: Session = Depends(get_session), view: str = "all"):
    """Crypto (from this app), your own entries, and every included Copilot account (plugin). Nothing is counted twice: Copilot's
    Coinbase account and crypto wallets are excluded because the app reads those directly.
    view=mine scales each account by your share (Settings > Ownership); view=all is the full picture."""
    from app.api.routes import portfolio
    from app.services.ownership import Shares, scale

    p = portfolio(s, view=view)
    sh = Shares(s, view)
    crypto = p.get("total_usd") or 0.0
    cv = _copilot(s)
    accounts = cv["accounts"]
    from app.services.properties import properties_view

    houses = properties_view(s)
    from app.api.routes import _prices
    from app.services import manual_assets as ma

    manual = ma.manual_accounts(s)
    from app.services import ledger as book

    # The Accounts page; ones in another currency are listed, never summed. Accounts mirrored from Copilot Money are counted
    # above as Copilot accounts, so they aren't listed here a second time.
    kept = [a for a in book.accounts(s, include_closed=False) if not a["counted_via_copilot"]]
    metals = ma.metals_view(s, _prices)
    # Your share of each account (1.0 everywhere in the All view). Shown values are scaled in place.
    for a in accounts:
        if a["included"] and not a["linked_property"]:
            f = sh.factor("copilot:" + a["id"])
            a.update(full_value=a["value"], value=scale(a["value"], f), **sh.info("copilot:" + a["id"]))
    for h in houses:
        f = sh.factor(f"property:{h['id']}")
        h.update(full_value=h["value"], value=scale(h["value"], f), **sh.info(f"property:{h['id']}"))
    for m in manual:
        if m["counted"]:
            f = sh.factor(f"manual:{m['id']}")
            m.update(full_value=m["value"], value=scale(m["value"], f), **sh.info(f"manual:{m['id']}"))
    for a in kept:
        if a["in_net_worth"]:
            key = f"{book.REF}{a['id']}"
            f = sh.factor(key)
            a.update(full_value=a["value"], value=scale(a["value"], f), **sh.info(key))
    if metals["by_metal"]:
        mf = sh.factor("metals")
        if mf != 1.0:
            metals["total_usd"] = scale(metals["total_usd"], mf)
            metals["gain_usd"] = scale(metals.get("gain_usd"), mf)
            for b in metals["by_metal"]:
                for k in ("value_usd", "melt_usd", "cost_usd", "fine_oz", "fine_g"):
                    if isinstance(b.get(k), (int, float)):
                        b[k] = scale(b[k], mf)
        metals["ownership"] = sh.info("metals")
    own = p.get("ownership") or {}
    used = dict(sh.used)
    for k in ("hidden", "partial"):  # crypto accounts were counted in portfolio(); add the rest
        own[k] = own.get(k, 0) + sum(1 for f in used.values() if (f == 0 if k == "hidden" else 0 < f < 1))
    own["active"] = bool(own.get("hidden") or own.get("partial"))
    cats: dict[str, float] = {"crypto": crypto, "property": sum(h["value"] for h in houses),
                              "metals": metals["total_usd"]}
    for m in manual:
        if m["counted"]:
            cats[m["category"]] = cats.get(m["category"], 0.0) + m["value"]
    for a in kept:
        if a["in_net_worth"]:
            cats[a["category"]] = cats.get(a["category"], 0.0) + a["value"]
    counted = [a for a in accounts if a["included"] and not a["linked_property"]]
    if sh.filtering:  # accounts outside the Mine / entity view drop out of the counts and lists
        counted = [a for a in counted if a.get("shown", True)]
        houses = [h for h in houses if h.get("shown", True)]
        manual = [m for m in manual if not m["counted"] or m.get("shown", True)]
        kept = [a for a in kept if not a["in_net_worth"] or a.get("shown", True)]
        if metals["by_metal"] and not metals["ownership"]["shown"]:
            metals["by_metal"] = []
    for a in counted:
        if a["currency"] == region.currency():
            cats[a["category"]] = cats.get(a["category"], 0.0) + a["value"]
    breakdown = []
    for cid, (label, color, liability) in CATEGORIES.items():
        v = round(cats.get(cid, 0.0), 2)
        n = (sum(1 for a in counted if a["category"] == cid) + (len(houses) if cid == "property" else 0)
             + sum(1 for m in manual if m["category"] == cid) + (len(metals["by_metal"]) if cid == "metals" else 0)
             + sum(1 for a in kept if a["category"] == cid and a["in_net_worth"]))
        if v or n or cid == "crypto":
            breakdown.append({"id": cid, "label": label, "color": color, "liability": liability, "usd": v,
                              "accounts": n, "from_app": cid == "crypto"})
    assets = round(sum(b["usd"] for b in breakdown if not b["liability"] and b["usd"] > 0), 2)
    debts = round(-sum(b["usd"] for b in breakdown if b["liability"]), 2)
    return {
        "copilot": {k: cv[k] for k in ("plugin", "connected", "available", "data_as_of", "refreshed_at", "error")}
                   | {"excluded": [a for a in accounts if not a["included"] and not a["linked_property"]]},
        "crypto_usd": round(crypto, 2),
        "assets_usd": assets,
        "liabilities_usd": debts,
        "net_worth_usd": round(sum(b["usd"] for b in breakdown), 2),
        "breakdown": breakdown,
        "accounts": [a for a in accounts if not a["linked_property"]],
        "properties": houses,
        "manual": manual,
        "ledger": kept,
        "metals": {k: metals[k] for k in ("by_metal", "total_usd", "gain_usd", "unpriced", "spot", "last_counted")},
        "stale_manual": [m["name"] for m in manual if m["stale"]],
        "due_update": book.due_for_update(s),  # Accounts-page accounts whose balance needs entering again
        "prices_complete": p.get("prices_complete", True),
        "ownership": own,
    }

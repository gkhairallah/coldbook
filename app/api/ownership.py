"""Ownership: businesses (one owner % each) and which accounts are yours, for the Personal ("Mine") view."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session

from app.db import get_session
from app.services import ownership as own

router = APIRouter()


class AcctOrderIn(BaseModel):
    asset: str = Field(min_length=1, max_length=20)
    keys: list[str] = Field(max_length=60)


@router.put("/api/ui/account-order")
def set_account_order(body: AcctOrderIn, s: Session = Depends(get_session)):
    """Saves the order of the account rows on one coin card. An empty list goes back to the default order."""
    import json

    from app.models import Setting

    if any(len(k) > 160 for k in body.keys):
        raise HTTPException(400, "Unknown account")
    row = s.get(Setting, "ui:acct_order") or Setting(key="ui:acct_order", value="{}")
    try:
        order = json.loads(row.value)
    except ValueError:
        order = {}
    if body.keys:
        order[body.asset.upper()] = list(dict.fromkeys(body.keys))
    else:
        order.pop(body.asset.upper(), None)
    row.value = json.dumps(order)
    s.add(row)
    s.commit()
    return {"ok": True, "acct_order": order}


class Business(BaseModel):
    name: str
    pct: float


class Assign(BaseModel):
    include: bool = True
    business: str | None = None


def _accounts(s: Session) -> list[dict]:
    """Every account that feeds the totals, with its full value and current ownership setting."""
    from app.api.networth import networth

    nw = networth(s, view="all")
    from app.api.routes import portfolio

    p = portfolio(s, view="all")
    sh = own.Shares(s)
    out = []
    for a in sorted(p["assets"], key=lambda a: bool(a.get("cash"))):
        for x in a["accounts"]:
            eth = next((r for r in out if r["key"] == x["key"]), None) if a.get("cash") else None
            if eth is not None:  # a stablecoin belongs to its Ethereum account: one row, one owner
                if x["full_amount"]:
                    eth["detail"] += f" · {x['full_amount']:,.2f} {a['code']}"
                    eth["usd"] = round((eth["usd"] or 0) + x["full_amount"] * (a["price_usd"] or 0), 2)
                continue
            name = x["label"] or f"{a['name']} · {x['account_type'] or 'account'}"
            usd = round(x["full_amount"] * a["price_usd"], 2) if a["price_usd"] else None
            out.append({"group": "Wallets", "name": name, "detail": f"{x['full_amount']:,.8f}".rstrip("0").rstrip(".")
                        + " " + a["code"], "code": a["code"], "color": a["color"], "usd": usd, **sh.info(x["key"])})
    if p.get("coinbase"):
        ports = p["coinbase"].get("portfolios") or []
        if len(ports) <= 1:
            out.append({"group": "Exchanges", "name": "Coinbase", "detail": "Cash and every coin held there",
                        "usd": p["coinbase"]["total_usd"], **sh.info("coinbase")})
        for pr in ports if len(ports) > 1 else []:
            out.append({"group": "Exchanges", "name": f"Coinbase · {pr['name']}",
                        "detail": "Default portfolio: deposits land here, sends leave from here"
                        if pr["id"] == "primary" else "Separate Coinbase Business account"
                        if pr["id"] == "business" else "Coinbase portfolio",
                        "usd": pr["full_total_usd"], **sh.info(pr["key"])})
    for a in nw["accounts"]:
        if a["included"]:
            out.append({"group": "Copilot accounts", "name": a["name"], "detail": a.get("institution") or a["category_label"],
                        "usd": a["value"], "color": a["color"], **sh.info("copilot:" + a["id"])})
    for h in nw["properties"]:
        out.append({"group": "Real estate", "name": h["label"], "detail": h.get("address") or h["method"],
                    "usd": h["value"], **sh.info(f"property:{h['id']}")})
    for m in nw["manual"]:
        if m["counted"]:
            out.append({"group": "Manual accounts", "name": m["name"], "detail": m["category"].capitalize(),
                        "usd": m["value"], **sh.info(f"manual:{m['id']}")})
    for a in nw["ledger"]:
        if a["in_net_worth"]:
            out.append({"group": "Your accounts", "name": a["name"], "detail": a.get("institution") or a["category_label"],
                        "usd": a["value"], "color": a["color"], **sh.info(f"ledger_account:{a['id']}")})
    if nw["metals"]["by_metal"]:
        out.append({"group": "Precious metals", "name": "Gold and silver inventory",
                    "detail": ", ".join(b["label"] for b in nw["metals"]["by_metal"]),
                    "usd": nw["metals"]["total_usd"], **sh.info("metals")})
    return out


@router.get("/api/ownership")
def ownership(s: Session = Depends(get_session)):
    return {"businesses": own.businesses(s), "accounts": _accounts(s)}


@router.post("/api/ownership/businesses")
def add_business(body: Business, s: Session = Depends(get_session)):
    try:
        return own.save_business(s, body.name, body.pct)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@router.put("/api/ownership/businesses/{bid}")
def edit_business(bid: str, body: Business, s: Session = Depends(get_session)):
    try:
        return own.save_business(s, body.name, body.pct, bid)
    except KeyError:
        raise HTTPException(404, "Business not found") from None
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@router.delete("/api/ownership/businesses/{bid}")
def remove_business(bid: str, s: Session = Depends(get_session)):
    if not own.delete_business(s, bid):
        raise HTTPException(404, "Business not found")
    return {"ok": True}


@router.put("/api/ownership/accounts/{key:path}")
def assign(key: str, body: Assign, s: Session = Depends(get_session)):
    try:
        return own.set_account(s, key, body.include, body.business)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None

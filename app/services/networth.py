"""Net worth categories shared by every source (crypto, manual accounts, the Accounts page, properties, metals,
plugins)."""
from __future__ import annotations

CATEGORIES = {  # id -> (label, color, is_liability)
    "crypto": ("Crypto", "#f7931a", False),
    "cash": ("Cash", "#34c27a", False),
    "investment": ("Investments", "#5b7cfa", False),
    "retirement": ("Retirement & pension", "#22c3d6", False),
    "metals": ("Precious metals", "#e8b931", False),
    "property": ("Real estate", "#a78bfa", False),
    "other": ("Other assets", "#94a3b8", False),
    "credit": ("Credit cards", "#f26d6d", True),
    "loan": ("Loans", "#e879b9", True),
}


def own_key(ref: str) -> str:
    """The ownership key (app/services/ownership.py) of an item ref: one key per account, so every coin of a
    Coinbase portfolio and every metal share one setting."""
    if ref.startswith("coinbase:") or (ref.startswith("ledger:") and ref.count(":") == 2):
        return ref.rsplit(":", 1)[0]  # a stablecoin on a Ledger account ("ledger:<account>:USDT") goes with the account
    return "metals" if ref.startswith("metals:") else ref


def cash_price(home, code: str) -> float | None:
    """What one dollar stablecoin is worth in your currency: its rate, or a US dollar when it has none right now."""
    px = home.of(code)
    return px if px is not None else home.of("USD")


def items(s, prices=None) -> list[dict]:
    """Every item net worth counts, one by one, at its FULL value (the All view), liabilities negative:
    {kind, ref, label, category, asset, quantity, price, value_usd}. value_usd is None when the item is held but
    has no price right now. Same sources and rules as /api/networth (app/api/networth.py), so the values add up
    to its net_worth_usd; tests/test_history.py holds the two together."""
    from decimal import Decimal

    from sqlmodel import select

    from app.api import routes
    from app.assets import ASSETS, STABLECOINS
    from app.models import ManualAccount, MetalItem, Property
    from app.services import fx, region
    from app.services import manual_assets as ma
    from app.services.accounts import PORTFOLIOS
    from app.services.coinbase import coinbase_holdings, to_base
    from app.services.sync import ledger_accounts, token_accounts

    prices = prices or routes._prices
    home = fx.HomePrices(prices, s)
    spot = home.current()
    cur = region.currency()
    out: list[dict] = []

    def add(kind, ref, label, category, value, asset=None, quantity=None, price=None):
        out.append({"kind": kind, "ref": ref, "label": label, "category": category, "asset": asset,
                    "quantity": quantity, "price": price, "value_usd": value})

    # Crypto on a Ledger: one item per account (an account holds one coin).
    labels = routes._account_labels()
    for x in ledger_accounts(s):
        a = ASSETS.get(x["asset"])
        if a is None or not x["base"]:
            continue
        px = spot.get(a.code) or None
        qty = x["base"] / a.base
        add("crypto", "ledger:" + x["account"], labels.get(x["account"]) or f"{a.name} ({x['account_type'] or 'Ledger'})",
            "crypto", qty * px if px else None, a.code, qty, px)

    for x in token_accounts(s):  # dollar stablecoins on the Ethereum accounts, cash
        if x["base"]:
            code = x["asset"]
            px, qty = cash_price(home, code), x["base"] / STABLECOINS[code].base
            add("crypto", f"ledger:{x['account']}:{code}", f"{labels.get(x['account']) or 'Ethereum'} {code}", "crypto",
                qty * px if px else None, code, qty, px)

    # Coinbase: one item per portfolio and currency. Cash (USD, USDC) counts at face value when it has no rate,
    # other coins only when Coinbase has a price for them: the same rules as the dashboard total.
    if routes._has_coinbase():
        by: dict[tuple[str, str], Decimal] = {}
        for r in coinbase_holdings(s, set(PORTFOLIOS)):
            by[(r.portfolio, r.currency)] = by.get((r.portfolio, r.currency), Decimal(0)) + Decimal(r.balance)
        for (port, code), amt in sorted(by.items()):
            name = "Coinbase" if port == "primary" else f"Coinbase {PORTFOLIOS[port]['label']}"
            if code in ASSETS:
                px = spot.get(code) or None
                qty = to_base(code, amt) * (1 if amt > 0 else -1) / ASSETS[code].base
            else:
                px = home.of(code)
                qty = float(amt)
                if px is None and code in routes.CASH:
                    px = 1.0
            add("crypto", f"{PORTFOLIOS[port]['own_key']}:{code}", f"{name} {code}", "crypto",
                qty * px if px is not None else None, code, qty, px)

    # Copilot accounts (plugin): included, in your currency, and not already counted through a property.
    from app.api.networth import _copilot

    for a in _copilot(s)["accounts"]:
        if a["included"] and not a["linked_property"] and a["currency"] == cur and a["category"] in CATEGORIES:
            add("copilot", "copilot:" + a["id"], a["name"], a["category"], a["value"], cur)

    from app.services.properties import property_view

    for p in s.exec(select(Property).order_by(Property.id)).all():
        add("property", f"property:{p.id}", p.label, "property", property_view(s, p)["value"], cur)

    for m in s.exec(select(ManualAccount).order_by(ManualAccount.id)).all():
        if m.counted:
            add("manual", f"manual:{m.id}", m.name, m.category, ma.manual_view(s, m)["value"], cur)

    # Accounts kept on the Accounts page (app/services/ledger.py): counted, open and in your currency. "ledger_account:" so
    # the ref can never be taken for a Ledger hardware wallet account ("ledger:<fingerprint>", kind crypto).
    from app.services import ledger as book

    for a in book.accounts(s, include_closed=False):
        if a["in_net_worth"]:
            add("ledger", f"{book.REF}{a['id']}", a["name"], a["category"], a["value"], cur)

    if s.exec(select(MetalItem.id).limit(1)).first() is not None:
        mv = ma.metals_view(s, prices)
        for b in mv["by_metal"]:
            px = (mv["spot"].get(b["metal"]) or {}).get("price")
            add("metals", "metals:" + b["metal"], b["label"], "metals", b["value_usd"] if b["priced"] else None,
                b["metal"], b["fine_oz"], px)
    return out

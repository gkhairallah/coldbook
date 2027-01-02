from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select

from app.config import ROOT, get_settings
from app.platform_info import P as PLATFORM_WORDS
from app.services.region import R as REGION_WORDS
from app.db import get_engine, get_session
from app.assets import ASSETS, HELD, ORDER, STABLECOINS
from app.assets import CASH as CASH_CODES
from app.models import CoinbaseAccount, CoinbaseTx, Setting, Source, SyncState, Transaction, TxType

CASH = CASH_CODES  # counted as cash: US dollars and the dollar stablecoins (USDC, USDT)
from app.scheduler import trigger_ledger_sync_async
from app.services import fx, region
from app.services.prices import PriceService
from app.services.sync import balances, failure_alerts, ledger_accounts, sync_errors, sync_in_progress, token_accounts
from app.services.utxo import signed_delta

router = APIRouter()
templates = Jinja2Templates(directory=ROOT / "app" / "templates")
templates.env.globals["P"] = PLATFORM_WORDS
templates.env.globals["LEGAL"] = __import__("app.legal", fromlist=["legal"])
templates.env.globals["DEMO"] = __import__("app.demo", fromlist=["demo"])
templates.env.globals["R"] = REGION_WORDS  # US or Canada: currency words, and what is shown


def _assistant_on(request) -> bool:
    """Show the Ask Coldbook button: the plugin is on, and this isn't a phone (unless phones are allowed)."""
    from app import plugins

    try:
        with Session(get_engine()) as s:
            if not plugins.is_on(s, "assistant"):
                return False
            if not getattr(request.state, "remote", False):
                return True
            from app.plugins.assistant import service

            return service.phone_allowed(s)
    except Exception:  # noqa: BLE001  a page must render even if this can't be read
        return False


def _emergency_on(request, s: Session) -> bool:
    """Whether Home asks if a new emergency packet is due: the plugin is on, on this computer, not in demo mode."""
    from app import demo, plugins

    return not demo.ACTIVE and not getattr(request.state, "remote", False) and plugins.is_on(s, "emergency")


templates.env.globals["ASSISTANT_ON"] = _assistant_on
_prices = PriceService()


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


def _configured_assets() -> list[str]:
    from app.services.accounts import KeychainUnavailable, stored_accounts

    try:
        have = {a.asset for a in stored_accounts()}
    except KeychainUnavailable:
        have = set()
    return [a for a in ORDER if a in have]


def _account_labels() -> dict[str, str]:
    """Account id -> the friendly name given in Settings (never the key)."""
    from app.services.accounts import KeychainUnavailable, account_id_of, stored_accounts

    try:
        return {account_id_of(a): a.label for a in stored_accounts()}
    except KeychainUnavailable:
        return {}


def _has_ledger() -> bool:
    return bool(_configured_assets())


def _has_coinbase() -> bool:
    if not region.has("coinbase"):
        return False
    from app.services.accounts import coinbase_status

    return bool(coinbase_status().get("configured"))


def _has_crypto(s: Session) -> bool:
    """Whether Home shows its crypto parts: a wallet or Coinbase is connected, or there are coins from before."""
    return _has_ledger() or _has_coinbase() or s.exec(select(Transaction.id).limit(1)).first() is not None


def _has_copilot() -> bool:
    from app.plugins.copilot_money.service import is_enabled

    return is_enabled()


def _has_plaid() -> bool:
    from app import plugins
    from app.plugins.plaid import service as plaid

    with Session(get_engine()) as s:
        return plugins.is_on(s, "plaid") and bool(plaid.items(s))


def _has_any() -> bool:
    return _has_ledger() or _has_coinbase() or _has_copilot() or _has_plaid()


def _state(s: Session, source: Source = Source.LEDGER) -> SyncState:
    st = s.get(SyncState, source) or SyncState(source=source)
    if st.status == "running" and not sync_in_progress():
        # The worker is gone (crash or restart): never leave the UI stuck on "Syncing".
        st = SyncState(source=source, status="error", message="Sync stopped unexpectedly. See data/app.log",
                       last_success=st.last_success)
    return st


def _usd(base: int, asset: str, price: float | None) -> float | None:
    return round(base / HELD[asset].base * price, 2) if price else None


@router.get("/api/portfolio")
def portfolio(s: Session = Depends(get_session), view: str = "all"):
    """view=all: full balances. view=mine: each account scaled by your share (Settings > Ownership)."""
    from decimal import Decimal

    from app.services.accounts import PORTFOLIOS, portfolio_configured
    from app.services.coinbase import coinbase_holdings, to_base
    from app.services.ownership import Shares

    sh = Shares(s, view)

    home = fx.HomePrices(_prices, s)  # in your own currency: US or Canadian dollars
    prices = home.current()
    st = _state(s)
    bal = balances(s)
    errors = sync_errors(s)
    accounts = ledger_accounts(s)
    configured = _configured_assets()
    labels = _account_labels()
    cb_on = _has_coinbase()
    cb_rows = coinbase_holdings(s, set(PORTFOLIOS)) if cb_on else []
    # Each Coinbase portfolio is its own account for ownership ("coinbase" = Primary, "coinbase:personal").
    cb_live = [p for p in PORTFOLIOS if p == "primary" or any(r.portfolio == p for r in cb_rows)
               or portfolio_configured(p)] if cb_on else []
    cb_fac = {p: sh.factor(PORTFOLIOS[p]["own_key"]) for p in cb_live}
    cb_tracked: dict[str, int] = {}
    for r in cb_rows:
        if r.currency in ASSETS:
            amt = Decimal(r.balance)
            cb_tracked[r.currency] = cb_tracked.get(r.currency, 0) \
                + round(to_base(r.currency, amt) * (1 if amt > 0 else -1) * cb_fac.get(r.portfolio, 1.0))
    codes = [a for a in ORDER if a in configured or bal.get(a) or cb_tracked.get(a)]
    assets = []
    for code in codes:
        a = ASSETS[code]
        mine = [x for x in accounts if x["asset"] == code]
        # Per-account share; any balance not tied to a listed account (should not happen) counts in full.
        ledger_base = bal.get(code, 0) - sum(x["base"] for x in mine) \
            + sum(round(x["base"] * sh.factor("ledger:" + x["account"])) for x in mine)
        cb_base = cb_tracked.get(code, 0)
        base = ledger_base + cb_base
        if sh.filtering and not base and not any(sh.shown("ledger:" + x["account"]) for x in mine):
            continue  # Mine / entity view: a coin held only in accounts outside the view
        assets.append({
            "code": code, "name": a.name, "color": a.color, "decimals": a.decimals, "unit": a.unit,
            "base": base, "amount": base / a.base, "price_usd": prices.get(code),
            "ledger_amount": ledger_base / a.base, "coinbase_amount": cb_base / a.base,
            "usd": _usd(base, code, prices.get(code)), "error": errors.get(code),
            "explorer_address": a.explorer_address,
            "accounts": [{"account_type": x["account_type"], "first_address": x["first_address"],
                          "label": labels.get(x["account"]),
                          "amount": round(x["base"] * sh.factor("ledger:" + x["account"])) / a.base,
                          "full_amount": x["base"] / a.base, **sh.info("ledger:" + x["account"])}
                         for x in mine],
        })

    # The dollar stablecoins on the Ledger Ethereum accounts: cards of their own, counted as cash. Ledger only, since
    # what Coinbase holds of them is in Coinbase's cash below.
    from app.services.networth import cash_price

    tokens = token_accounts(s)
    for code, a in STABLECOINS.items():
        mine = [x for x in tokens if x["asset"] == code]
        if not mine or (sh.filtering and not any(sh.shown("ledger:" + x["account"]) for x in mine)):
            continue
        px = cash_price(home, code)
        rows = [{"account_type": x["account_type"], "first_address": x["first_address"], "label": labels.get(x["account"]),
                 "base": round(x["base"] * sh.factor("ledger:" + x["account"])), "full_amount": x["base"] / a.base,
                 **sh.info("ledger:" + x["account"])} for x in mine]
        base = sum(r["base"] for r in rows)
        assets.append({
            "code": code, "name": a.name, "color": a.color, "decimals": a.decimals, "unit": a.unit, "cash": True,
            "base": base, "amount": base / a.base, "price_usd": px,
            "ledger_amount": base / a.base, "coinbase_amount": 0.0,
            "usd": _usd(base, code, px), "error": errors.get(code), "explorer_address": a.explorer_address,
            "accounts": [{**{k: v for k, v in r.items() if k != "base"}, "amount": r["base"] / a.base} for r in rows],
        })

    # Coinbase: USD cash, every coin held there (tracked or not), valued at Coinbase's public rates.
    # Amounts shown follow the view (each portfolio scaled by its ownership); the limit alerts use real balances.
    coinbase = None
    if cb_on:
        by_code: dict[str, dict] = {}
        real_cash = real_total = 0.0
        cash = other_usd = cb_total = 0.0
        missing = False
        ports = {p: {"id": p, "name": PORTFOLIOS[p]["label"], "cash_usd": 0.0, "total_usd": 0.0,
                     "full_total_usd": 0.0, "coins": [], **sh.info(PORTFOLIOS[p]["own_key"])} for p in cb_live}
        for r in sorted(cb_rows, key=lambda r: r.currency):
            f = cb_fac.get(r.portfolio, 1.0)
            amt = float(Decimal(r.balance))
            px = home.of(r.currency)
            usd = round(amt * px, 2) if px is not None else None
            missing |= usd is None
            val = usd if usd is not None else (amt if r.currency in CASH else 0.0)
            real_total += usd or 0
            if r.currency in CASH:
                real_cash += val
            pr = ports.get(r.portfolio)
            if pr is not None:
                pr["full_total_usd"] = round(pr["full_total_usd"] + (usd or 0), 2)
                pr["total_usd"] = round(pr["total_usd"] + (usd or 0) * f, 2)
                if r.currency in CASH:
                    pr["cash_usd"] = round(pr["cash_usd"] + val * f, 2)
                elif amt > 0:  # coin amounts per portfolio (real amounts; the USD total follows the view)
                    a = ASSETS.get(r.currency)
                    pr["coins"].append({"code": r.currency, "amount": amt, "usd": usd,
                                        "color": a.color if a else None})
            if f == 0:
                continue  # Mine / entity view: a portfolio outside the view
            if r.currency in CASH:
                cash += val * f
            elif r.currency not in ASSETS and usd is not None:  # other coins held at Coinbase
                other_usd += usd * f
            cb_total += (usd or 0) * f
            a = ASSETS.get(r.currency)
            h = by_code.setdefault(r.currency, {
                "code": r.currency, "name": a.name if a else (r.name or r.currency).replace(" Wallet", ""),
                "amount": 0.0, "usd": None, "price_usd": px, "tracked": a is not None,
                "color": a.color if a else None, "fiat": r.currency in CASH, "portfolios": []})
            h["amount"] += amt * f
            if usd is not None:
                h["usd"] = round((h["usd"] or 0) + usd * f, 2)
            h["portfolios"].append(r.portfolio)
        holdings = sorted(by_code.values(), key=lambda h: (not h["fiat"], -(h["usd"] or 0)))
        cash_detail = []
        for c in CASH:
            amt = sum(float(Decimal(r.balance)) * cb_fac.get(r.portfolio, 1.0) for r in s.exec(
                select(CoinbaseAccount).where(CoinbaseAccount.currency == c)).all() if r.portfolio in cb_fac)
            cash_detail.append({"code": c, "amount": amt})
        coinbase = {"configured": True, "error": errors.get("COINBASE"), "cash_usd": round(cash, 2),
                    "cash_detail": cash_detail,
                    "other_usd": round(other_usd, 2), "total_usd": round(cb_total, 2), "holdings": holdings,
                    "portfolios": list(ports.values()),
                    "prices_complete": not missing,
                    "has_history": s.exec(select(CoinbaseTx.id).limit(1)).first() is not None}
        # Exchange limits: warn when more than you allow sits on Coinbase (cash and crypto separately)
        from app.api.trading import exchange_limits

        lim = exchange_limits(s)
        crypto_usd = round(real_total - real_cash, 2)
        alerts = []
        if lim["cash_usd"] > 0 and real_cash > lim["cash_usd"]:
            alerts.append({"kind": "cash", "usd": round(real_cash, 2), "limit": lim["cash_usd"],
                           "over": round(real_cash - lim["cash_usd"], 2)})
        if lim["crypto_usd"] > 0 and crypto_usd > lim["crypto_usd"]:
            alerts.append({"kind": "crypto", "usd": crypto_usd, "limit": lim["crypto_usd"],
                           "over": round(crypto_usd - lim["crypto_usd"], 2)})
        coinbase.update({"crypto_usd": round(cb_total - cash, 2), "limits": lim, "alerts": alerts,
                         "ownership": sh.info("coinbase")})

    priced = [x["usd"] for x in assets if x["usd"] is not None]
    extra = (coinbase["cash_usd"] + coinbase["other_usd"]) if coinbase else 0.0
    total = round(sum(priced) + extra, 2) if priced or extra else None
    for x in assets:
        x["share"] = round(x["usd"] / total, 4) if total and x["usd"] is not None else None
    assets.sort(key=lambda x: -(x["usd"] or 0))
    allocation = [{"code": x["code"], "name": x["name"], "color": x["color"], "usd": x["usd"], "share": x["share"]}
                  for x in assets if x["share"] and not x.get("cash")]
    extra += sum(x["usd"] or 0 for x in assets if x.get("cash"))
    if total and extra > 0:
        allocation.append({"code": "CASH", "name": "Cash & other", "color": "#8b8f98", "usd": round(extra, 2),
                           "share": round(extra / total, 4)})
    return {
        "configured": {"ledger": bool(configured), "coinbase": cb_on, "copilot": _has_copilot(),
                       "plaid": _has_plaid(), "crypto": _has_crypto(s)},
        "prices": prices,
        "currency": region.currency(),
        "prices_complete": all(x["usd"] is not None for x in assets if x["base"])
                           and (coinbase is None or coinbase["prices_complete"]),
        "total_usd": total,
        "assets": assets,
        "allocation": allocation,
        "coinbase": coinbase,
        "sync": {"status": st.status, "message": st.message, "last_success": _iso(st.last_success)},
        "ownership": sh.summary(),
        "acct_order": _acct_order(s),
    }


def _acct_order(s: Session) -> dict:
    """Your own order of the account rows on each coin card (Edit on the card)."""
    import json

    row = s.get(Setting, "ui:acct_order")
    try:
        return json.loads(row.value) if row else {}
    except ValueError:
        return {}


def _hidden_source(t: Transaction) -> bool:
    return t.source == Source.COINBASE and not region.has("coinbase")


def _at(usd: float | None, rate: float | None, digits: int | None = 2) -> float | None:
    if usd is None or rate is None:
        return None
    return usd if rate == 1.0 else usd * rate if digits is None else round(usd * rate, digits)


def _moved_between(t: Transaction, labels: dict[str, str]) -> dict:
    """The accounts a self-transfer left and reached, by name. Empty when they aren't known."""
    if t.tx_type != TxType.SELF_TRANSFER or not t.accounts:
        return {}
    try:
        deltas = {a: int(d) for a, d in json.loads(t.accounts).items()}
    except (ValueError, AttributeError):
        return {}
    return {"from_accounts": [labels[a] for a, d in deltas.items() if d < 0 and a in labels],
            "to_accounts": [labels[a] for a, d in deltas.items() if d > 0 and a in labels]}


@router.get("/api/transactions")
def transactions(s: Session = Depends(get_session)):
    rows = s.exec(select(Transaction).order_by(Transaction.timestamp_utc.desc(), Transaction.id.desc())).all()
    out = []
    rates = fx.Rates(s) if region.currency() != "USD" else None
    labels = _account_labels()
    for t in rows:
        a = HELD.get(t.asset)
        if a is None or _hidden_source(t):
            continue
        d = signed_delta(t)
        # Prices are stored in US dollars; shown in your currency at that day's rate, or not at all without one.
        rate = rates.home(t.timestamp_utc.date()) if rates else 1.0
        out.append({
            "id": t.id,
            "asset": t.asset,
            "tx_hash": t.tx_hash,
            "timestamp_utc": _iso(t.timestamp_utc),
            "source": t.source.value,
            "tx_type": t.tx_type.value,
            "amount": t.amount_base / a.base,
            "fee": t.fee_base / a.base,
            "delta": d / a.base,
            "decimals": a.decimals,
            "fiat_value_usd": _at(t.fiat_value_usd, rate),
            "delta_usd": _usd(d, t.asset, _at(t.usd_price, rate, None)),
            "fee_usd": _at(t.fee_usd, rate),
            "usd_price": _at(t.usd_price, rate),
            "confirmed": t.confirmed,
            "block_height": t.block_height,
            "notes": t.notes,
            "explorer": None if t.tx_hash.startswith("cb:") else a.explorer_tx.format(hash=t.tx_hash),
            **_moved_between(t, labels),
        })
    return out


@router.get("/api/history")
def history(s: Session = Depends(get_session)):
    """Running balance per coin after each transaction, oldest first (for the holdings chart)."""
    rows = s.exec(select(Transaction).order_by(Transaction.timestamp_utc.asc(), Transaction.id.asc())).all()
    bal: dict[str, int] = {}
    out: dict[str, list] = {}
    for t in rows:
        if t.asset not in ASSETS or _hidden_source(t):
            continue
        bal[t.asset] = bal.get(t.asset, 0) + signed_delta(t)
        out.setdefault(t.asset, []).append({"t": _iso(t.timestamp_utc), "v": bal[t.asset] / ASSETS[t.asset].base})
    return out


TRADE_TYPES = {"buy", "sell", "advanced_trade_fill", "trade"}


def _cb_row(c: CoinbaseTx) -> dict:
    a = ASSETS.get(c.currency)
    amt = float(c.amount)
    side = c.side or ("BUY" if amt > 0 else "SELL")
    price = c.fill_price or (abs(c.native_usd) / abs(amt) if c.native_usd and amt else None)
    return {
        "id": c.id, "type": c.type, "status": c.status, "currency": c.currency,
        "name": a.name if a else c.currency, "color": a.color if a else None, "amount": amt,
        "usd": c.native_usd, "price_usd": price, "side": side if c.type in TRADE_TYPES else None,
        "fee_usd": c.commission, "network_fee": c.network_fee, "network_fee_currency": c.network_fee_currency,
        "network_hash": c.network_hash,
        "explorer": a.explorer_tx.format(hash=c.network_hash) if a and c.network_hash else None,
        "title": c.title, "subtitle": c.subtitle, "timestamp_utc": _iso(c.created_at), "product_id": c.product_id,
    }


def _fill_key(c: CoinbaseTx) -> str | None:
    """Advanced Trade fills of one order share a key. Older rows synced before order ids were stored
    fall back to coin + side + minute + price, which is how one order's fills look."""
    if c.type != "advanced_trade_fill":
        return None
    if c.order_id:
        return f"o:{c.order_id}"
    return f"f:{c.currency}|{c.side}|{c.created_at:%Y%m%d%H%M}|{c.fill_price}"


_CASH_SET = set(CASH_CODES)


def _order_base(fills: list[dict]) -> str | None:
    """The coin an order bought or sold: the base of its product (BTC of BTC-USD), else its one non-cash
    currency. None when the fills don't say (then they are left as they are)."""
    cur = {f["currency"] for f in fills}
    for f in fills:
        base = (f.get("product_id") or "").split("-")[0]
        if base in cur:
            return base
    coins = cur - _CASH_SET
    return coins.pop() if len(coins) == 1 else None


def _grouped(rows: list[CoinbaseTx]) -> list[dict]:
    """One row per order: amounts, value and fees summed, price volume-weighted; the fills ride along."""
    out, groups = [], {}
    for c in rows:  # newest first
        r = _cb_row(c)
        key = _fill_key(c)
        if key is None:
            out.append(r)
            continue
        g = groups.get(key)
        if g is None:
            g = groups[key] = {**r, "id": key, "fills": []}
            out.append(g)
        g["fills"].append(r)
    for g in groups.values():
        # Coinbase books an order twice: the coin leg (+BTC) and the cash leg (−USD), same order id. The row is
        # the coin leg; the cash leg is its value, not a second amount (summing them read as "Bought −2,985 USD").
        base = _order_base(g["fills"])
        if base and any(f["currency"] != base for f in g["fills"]):
            g["fills"] = [f for f in g["fills"] if f["currency"] == base]
            g.update({k: v for k, v in g["fills"][0].items() if k != "id"})
        fills = g["fills"]
        if len(fills) == 1:
            g["fills"], g["id"] = [], fills[0]["id"]
            continue
        amt = sum(f["amount"] for f in fills)
        usd_vals = [f["usd"] for f in fills if f["usd"] is not None]
        g["amount"] = amt
        g["usd"] = sum(usd_vals) if usd_vals else None
        g["fee_usd"] = round(sum(f["fee_usd"] or 0 for f in fills), 8) or None
        priced = [(abs(f["amount"]), f["price_usd"]) for f in fills if f["price_usd"]]
        w = sum(a for a, _ in priced)
        g["price_usd"] = sum(a * p for a, p in priced) / w if w else g["price_usd"]
        g["timestamp_utc"] = fills[-1]["timestamp_utc"]  # when the order started filling
        g["status"] = "completed" if all(f["status"] == "completed" for f in fills) else fills[0]["status"]
    return out


@router.get("/api/coinbase/activity")
def coinbase_activity(s: Session = Depends(get_session)):
    """Every Coinbase transaction (any currency, incl. USD deposits), newest first; an order's fills are
    one row with the fills inside."""
    rows = s.exec(select(CoinbaseTx).order_by(CoinbaseTx.created_at.desc())).all()
    return _grouped(rows)


@router.get("/api/coinbase/purchases")
def coinbase_purchases(s: Session = Depends(get_session)):
    """Buys and sells (simple, Advanced Trade, converts) with a per-coin summary."""
    rows = s.exec(select(CoinbaseTx).where(CoinbaseTx.type.in_(TRADE_TYPES), CoinbaseTx.currency != "USD")
                  .order_by(CoinbaseTx.created_at.desc())).all()
    items, summary = _grouped(rows), {}
    for c in rows:
        r = _cb_row(c)
        if c.status != "completed":
            continue
        d = summary.setdefault(c.currency, {"code": c.currency, "name": r["name"], "color": r["color"],
                                            "bought": 0.0, "spent_usd": 0.0, "sold": 0.0, "proceeds_usd": 0.0,
                                            "fees_usd": 0.0, "buys": 0, "sells": 0, "unpriced": 0})
        usd = abs(c.native_usd) if c.native_usd is not None else None
        if usd is None:
            d["unpriced"] += 1
        if r["side"] == "BUY":
            d["bought"] += abs(r["amount"]); d["spent_usd"] += usd or 0; d["buys"] += 1
        else:
            d["sold"] += abs(r["amount"]); d["proceeds_usd"] += usd or 0; d["sells"] += 1
        d["fees_usd"] += c.commission or 0
    out = []
    for d in summary.values():
        d["avg_buy_usd"] = d["spent_usd"] / d["bought"] if d["bought"] else None
        d["price_usd"] = _prices.usd_of(d["code"])
        for k in ("spent_usd", "proceeds_usd", "fees_usd"):
            d[k] = round(d[k], 2)
        out.append(d)
    out.sort(key=lambda d: -d["spent_usd"])
    return {"summary": out, "items": items}


@router.post("/api/sync")
def sync_now(s: Session = Depends(get_session)):
    if not _has_any():
        return {"started": False, "reason": "Nothing to sync yet"}
    if not sync_in_progress():
        trigger_ledger_sync_async()
    return {"started": True}


@router.get("/api/sync/status")
def sync_status(s: Session = Depends(get_session)):
    st = _state(s, Source.LEDGER)
    return {
        "status": st.status,
        "message": st.message,
        "addresses_scanned": st.addresses_scanned,
        "tx_found": st.tx_found,
        "last_success": _iso(st.last_success),
        "last_finished": _iso(st.last_finished),
    }


# -- HTMX partials -----------------------------------------------------------------


@router.post("/ui/sync", response_class=HTMLResponse)
def ui_sync(request: Request, s: Session = Depends(get_session)):
    configured = _has_any()
    if configured and not sync_in_progress():
        trigger_ledger_sync_async()
        st = SyncState(source=Source.LEDGER, status="running", message="Starting")
    else:
        st = _state(s, Source.LEDGER)
    return templates.TemplateResponse(
        request, "_sync.html", {"st": st, "configured": configured, "poll": configured, "alerts": failure_alerts(s)}
    )


@router.get("/ui/sync/status", response_class=HTMLResponse)
def ui_sync_status(request: Request, s: Session = Depends(get_session), waiting: bool = False):
    """`waiting`: the page shows "No internet connection" and looks now and then whether that changed."""
    st = _state(s, Source.LEDGER)
    running = st.status == "running"
    resp = templates.TemplateResponse(
        request, "_sync.html", {"st": st, "configured": _has_any(), "poll": running, "alerts": [] if running else failure_alerts(s)}
    )
    if not running and not (waiting and st.status == "offline"):
        resp.headers["HX-Trigger"] = "synced"
    return resp


def _asset_version() -> str:
    """Changes whenever the CSS/JS change, so a reload never mixes new HTML with old styles."""
    static = ROOT / "app" / "static"
    files = [static / f for f in ("css/app.css", "js/app.js", "js/tax.js", "js/performance.js", "js/spending.js", "js/budgets.js", "js/accounts.js", "js/loan.js", "js/real-estate.js", "js/import-wizard.js", "js/pills.js", "js/pickers.js", "js/trade.js", "js/theme.js", "js/assets.js", "js/ownership.js", "js/help.js", "js/motion.js",
                                              "js/lock.js", "js/mobile-nav.js", "js/phone.js", "js/plaid.js", "js/webauthn.js", "js/login.js", "js/security.js",
                                              "js/assistant.js", "js/emergency.js", "js/emergency-match.js", "js/setup.js", "js/tour.js", "js/demo.js", "js/welcome.js")]
    return str(max(int(f.stat().st_mtime) for f in files if f.exists()))


@router.get("/", response_class=HTMLResponse)
def index(request: Request, s: Session = Depends(get_session)):
    st = _state(s, Source.LEDGER)
    return templates.TemplateResponse(
        request, "index.html", {"st": st, "configured": _has_any(), "poll": st.status == "running", "alerts": failure_alerts(s),
                                "crypto": _has_crypto(s), "v": _asset_version(), "emergency_on": _emergency_on(request, s)}
    )

"""Phase 3: buying crypto on Coinbase Advanced Trade, by hand or from DCA plans.

Security domain: everything here uses the *Trade* key (View + Trade, no Transfer), kept in its own
Keychain items. The read-only sync key and the Transfer key are never used to trade.

How a buy works
---------------
1. Preview: Coinbase's POST /orders/preview prices the order (fee, estimated coins). Nothing is placed.
2. Confirm: the order is placed with a client_order_id, so a retry can never buy twice.
   - "maker" (default): a post-only limit order at the best bid, which pays the lower maker fee. If it
     hasn't filled when the window (default 10 min) ends, it's cancelled and either repriced at the new
     bid (up to 6 times, then the rest at market) or the rest is bought at market, as chosen.
   - "market": a market order for the amount (taker fee), fills at once.
3. A background tick (every minute) follows open orders. Fills reach the dashboard and cost basis
   through the regular Coinbase sync, like any other Coinbase buy.

Safety: per-order and per-day caps (USD), and a stop switch that blocks new orders and cancels open ones.
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal

import httpx
from sqlmodel import Session, select

from app.assets import ASSETS, ORDER, STABLECOINS
from app.models import DcaPlan, TradeOrder, utcnow
from app.services import accounts as acc
from app.services.coinbase import CoinbaseApiError, CoinbaseAuthError, CoinbaseClient, CoinbaseUnreachable

log = logging.getLogger(__name__)

BROKERAGE = "/api/v3/brokerage"
FUNDING = ("USD", "USDC")
# Coins the buy form offers: every tracked coin, then the dollar stablecoins. Tether trades on its own order book
# (USDT-USD, USDT-USDC) like any coin. USDC has no order book against USD: Coinbase converts USD to USDC 1:1
# through its Convert API (free, instant), so a USDC "buy" is a conversion (mode "convert").
BUYABLE = (*ORDER, *STABLECOINS)
CONVERT = "convert"
CONVERT_PAIR = "USD-USDC"  # TradeOrder.product_id of a conversion (not a Coinbase product)
MAX_CONVERT_FEE = Decimal("0.01")  # refuse a conversion Coinbase would charge more than 1% for
MODES = ("maker", "market")
FALLBACKS = ("market", "reprice")
MAX_REPRICES = 6
DEFAULT_FEE = Decimal("0.006")  # used only to size a maker order until the real rate is known
_lock = threading.Lock()  # one writer at a time (manual buys, DCA and the tick share the key)


class TradingError(RuntimeError):
    """A user-facing reason a buy can't go ahead. Never contains key material."""


# ---------------------------------------------------------------------------
# Settings (non-secret, SQLite prefs)
# ---------------------------------------------------------------------------

LIMIT_DEFAULTS = {"max_order_usd": 500.0, "max_day_usd": 1000.0, "maker_window_min": 10}
OFF_MESSAGE = "Trading and sending are off. Turn them on in Settings → Coinbase."


def enabled(s: Session) -> bool:
    """Master switch for buys, recurring buys, sends and portfolio moves. Off on a new install, and
    turning it on needs the warning accepted plus a password or passkey check (api/trading.py)."""
    v = acc.pref(s, "trading_enabled", None)
    if v is None:  # installs from before the switch: if you already bought or sent, it stays on
        from app.models import PortfolioMove, SendRequest

        return any(s.exec(select(m)).first() is not None for m in (TradeOrder, DcaPlan, SendRequest, PortfolioMove))
    return v == "1"


def set_enabled(s: Session, on: bool) -> int:
    """Turning it off also stops trading and cancels open orders. Returns how many were cancelled."""
    acc.set_pref(s, "trading_enabled", "1" if on else "0")
    if on:
        acc.set_pref(s, "trading_enabled_at", utcnow().isoformat(timespec="seconds"))
        acc.set_pref(s, "trading_paused", 0)
    s.commit()
    return 0 if on else stop_all(s)


def ensure_enabled(s: Session) -> None:
    if not enabled(s):
        raise TradingError(OFF_MESSAGE)


def limits(s: Session) -> dict:
    return {
        "max_order_usd": acc.pref(s, "trade_max_order", LIMIT_DEFAULTS["max_order_usd"]),
        "max_day_usd": acc.pref(s, "trade_max_day", LIMIT_DEFAULTS["max_day_usd"]),
        "maker_window_min": acc.pref(s, "trade_maker_window", LIMIT_DEFAULTS["maker_window_min"]),
        "paused": acc.pref(s, "trading_paused", 0) == 1,
        "enabled": enabled(s),
    }


def set_limits(s: Session, max_order_usd: float, max_day_usd: float, maker_window_min: int) -> None:
    acc.set_pref(s, "trade_max_order", float(max_order_usd))
    acc.set_pref(s, "trade_max_day", float(max_day_usd))
    acc.set_pref(s, "trade_maker_window", int(maker_window_min))
    s.commit()


def _local_midnight_utc(now: datetime | None = None) -> datetime:
    now = (now or utcnow()).astimezone()
    return now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def spent_today(s: Session, now: datetime | None = None) -> float:
    since = _local_midnight_utc(now)
    total = 0.0
    for o in s.exec(select(TradeOrder).where(TradeOrder.created_at >= since)).all():
        if o.status == "failed" and Decimal(o.filled_value) == 0:
            continue
        total += o.amount_usd
    return round(total, 2)


def check_caps(s: Session, amount: float) -> None:
    lim = limits(s)
    if not lim["enabled"]:
        raise TradingError(OFF_MESSAGE)
    if lim["paused"]:
        raise TradingError("Trading is stopped. Turn it back on in Settings → Coinbase trading.")
    if amount > lim["max_order_usd"]:
        raise TradingError(f"${amount:,.2f} is over your per-order limit of ${lim['max_order_usd']:,.2f}.")
    left = lim["max_day_usd"] - spent_today(s)
    if amount > left + 1e-9:
        raise TradingError(f"That would pass your daily limit of ${lim['max_day_usd']:,.2f} "
                           f"(${max(left, 0):,.2f} left today).")


# ---------------------------------------------------------------------------
# Coinbase access with the Trade key
# ---------------------------------------------------------------------------

_transport: httpx.BaseTransport | None = None  # tests inject a mock transport here


def client(role: str = "trade", creds: tuple[str, str] | None = None) -> CoinbaseClient:
    creds = creds or acc.write_credentials(role)
    what = acc.ROLE_LABEL.get(role, role)
    if not creds:
        raise TradingError(f"Add a Coinbase {what} key in Settings → Coinbase keys first.")
    c = CoinbaseClient(*creds, transport=_transport, min_interval=0.0 if _transport else 0.12)
    perm = "View" if role in acc.VIEW_ROLES else "Trade" if role in acc.TRADE_ROLES else "Transfer"
    c.auth_help = f"Coinbase refused the {what} key (HTTP %d). Check it still exists and has {perm} permission"
    return c


def trade_client(portfolio: str) -> CoinbaseClient:
    """The Trade key of a portfolio. Coinbase places every order in the key's own portfolio, so a buy can
    only ever spend that portfolio's cash."""
    try:
        role = acc.trade_role(portfolio)
    except ValueError as exc:
        raise TradingError(str(exc)) from exc
    return client(role)


def trade_portfolios() -> list[str]:
    """Portfolios with a Trade key saved."""
    return [p for p in acc.PORTFOLIOS if acc.write_credentials(acc.PORTFOLIOS[p]["trade"])]


def key_permissions(c: CoinbaseClient) -> dict:
    return c.get(f"{BROKERAGE}/key_permissions")


@dataclass
class Product:
    id: str
    base_increment: Decimal
    quote_increment: Decimal
    price_increment: Decimal
    quote_min: Decimal
    base_min: Decimal
    limit_only: bool
    blocked: str | None


_products: dict[str, tuple[float, Product]] = {}


def product(c: CoinbaseClient, pid: str) -> Product:
    hit = _products.get(pid)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    d = c.get(f"{BROKERAGE}/products/{pid}")
    blocked = None
    if d.get("trading_disabled") or d.get("is_disabled"):
        blocked = f"{pid} trading is disabled on Coinbase right now."
    elif d.get("cancel_only"):
        blocked = f"{pid} is in cancel-only mode on Coinbase right now."
    p = Product(pid, Decimal(d.get("base_increment") or "0.00000001"), Decimal(d.get("quote_increment") or "0.01"),
                Decimal(d.get("price_increment") or "0.01"), Decimal(d.get("quote_min_size") or "1"),
                Decimal(d.get("base_min_size") or "0"), bool(d.get("limit_only")), blocked)
    _products[pid] = (time.time(), p)
    return p


def best_bid_ask(c: CoinbaseClient, pid: str) -> tuple[Decimal, Decimal]:
    d = c.get(f"{BROKERAGE}/best_bid_ask?product_ids={pid}")
    for book in d.get("pricebooks") or []:
        if book.get("product_id") == pid and book.get("bids") and book.get("asks"):
            return Decimal(book["bids"][0]["price"]), Decimal(book["asks"][0]["price"])
    raise TradingError(f"Coinbase didn't return a price for {pid}. Try again in a moment.")


_fee_rate: tuple[float, Decimal, Decimal] | None = None


def fee_rates(c: CoinbaseClient) -> tuple[Decimal, Decimal]:
    """(maker, taker) from GET /transaction_summary, cached for an hour."""
    global _fee_rate
    if _fee_rate and time.time() - _fee_rate[0] < 3600:
        return _fee_rate[1], _fee_rate[2]
    try:
        tier = (c.get(f"{BROKERAGE}/transaction_summary") or {}).get("fee_tier") or {}
        maker, taker = Decimal(tier.get("maker_fee_rate") or DEFAULT_FEE), Decimal(tier.get("taker_fee_rate") or "0.012")
    except CoinbaseApiError:
        maker, taker = DEFAULT_FEE, Decimal("0.012")
    _fee_rate = (time.time(), maker, taker)
    return maker, taker


def _floor(x: Decimal, step: Decimal) -> Decimal:
    return (x / step).to_integral_value(rounding=ROUND_DOWN) * step


def _fmt(x: Decimal) -> str:
    return format(x.normalize(), "f")


def product_id(asset: str, funding: str) -> str:
    if asset not in BUYABLE:
        raise TradingError("Unsupported coin")
    if funding not in FUNDING:
        raise TradingError("Pay with USD or USDC")
    if asset == "USDC":
        if funding != "USD":
            raise TradingError("USDC is bought with US dollars.")
        return CONVERT_PAIR
    return f"{asset}-{funding}"


def is_convert(o_or_pid) -> bool:
    return (o_or_pid if isinstance(o_or_pid, str) else o_or_pid.product_id) == CONVERT_PAIR


def order_config(c: CoinbaseClient, pid: str, quote: Decimal, kind: str, window_min: int) -> tuple[dict, dict]:
    """Coinbase order_configuration for spending `quote` (fees included), plus what it assumes."""
    p = product(c, pid)
    if p.blocked:
        raise TradingError(p.blocked)
    quote = _floor(quote, p.quote_increment)
    if quote < p.quote_min:
        raise TradingError(f"The smallest {pid} order is {_fmt(p.quote_min)} {pid.split('-')[1]}.")
    bid, ask = best_bid_ask(c, pid)
    if kind == "market":
        if p.limit_only:
            raise TradingError(f"{pid} accepts limit orders only right now; use the maker option.")
        return {"market_market_ioc": {"quote_size": _fmt(quote)}}, {"price": ask, "bid": bid, "ask": ask,
                                                                    "base": quote / ask, "quote": quote}
    maker, _ = fee_rates(c)
    price = _floor(bid, p.price_increment)
    base = _floor(quote / (price * (1 + maker)), p.base_increment)  # coins + maker fee stay within `quote`
    if base <= 0 or base < p.base_min:
        raise TradingError(f"${_fmt(quote)} is below the smallest {pid} order.")
    end = (utcnow() + timedelta(minutes=window_min + 2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cfg = {"limit_limit_gtd": {"base_size": _fmt(base), "limit_price": _fmt(price), "end_time": end, "post_only": True}}
    return cfg, {"price": price, "bid": bid, "ask": ask, "base": base, "quote": base * price * (1 + maker)}


# ---------------------------------------------------------------------------
# Preview and place
# ---------------------------------------------------------------------------

_previews: dict[str, tuple[float, dict]] = {}
PREVIEW_TTL = 120  # seconds


def preview(s: Session, asset: str, funding: str, amount: float, mode: str, fallback: str = "market",
            portfolio: str = "primary") -> dict:
    if mode not in MODES or fallback not in FALLBACKS:
        raise TradingError("Unknown order type")
    if not 0 < amount < 1_000_000:
        raise TradingError("Enter an amount")
    check_caps(s, amount)
    pid = product_id(asset, funding)
    c = trade_client(portfolio)
    lim = limits(s)
    if is_convert(pid):
        return _remember(_convert_preview(c, asset, funding, amount, portfolio))
    cfg, info = order_config(c, pid, Decimal(str(amount)), mode, lim["maker_window_min"])
    pv = c.post(f"{BROKERAGE}/orders/preview", {"product_id": pid, "side": "BUY", "order_configuration": cfg})
    errs = [str(e) for e in (pv.get("errs") or []) if e and str(e) not in ("PREVIEW_INVALID_UNKNOWN",)]
    maker, taker = fee_rates(c)
    token = secrets.token_urlsafe(16)
    out = {
        "token": token, "asset": asset, "funding": funding, "portfolio": portfolio, "product_id": pid,
        "amount_usd": amount,
        "mode": mode, "fallback": fallback,
        "price": float(info["price"]), "bid": float(info["bid"]), "ask": float(info["ask"]),
        "est_coins": float(Decimal(pv.get("base_size") or info["base"])),
        "order_total": float(Decimal(pv.get("order_total") or info["quote"])),
        "fee": float(Decimal(pv.get("commission_total") or 0)),
        "fee_rate": float(maker if mode == "maker" else taker),
        "errors": errs, "warning": [str(w) for w in (pv.get("warning") or []) if w],
        "window_min": lim["maker_window_min"],
    }
    return _remember(out)


def _remember(out: dict) -> dict:
    with _lock:
        now = time.time()
        for k in [k for k, (t, _) in _previews.items() if now - t > PREVIEW_TTL]:
            _previews.pop(k, None)
        _previews[out["token"]] = (now, out)
    return out


def confirm(s: Session, token: str) -> TradeOrder:
    hit = _previews.pop(token, None)
    if not hit or time.time() - hit[0] > PREVIEW_TTL:
        raise TradingError("This quote expired. Review the buy again.")
    q = hit[1]
    if q["errors"]:
        raise TradingError("Coinbase flagged this order: " + ", ".join(q["errors"]))
    return place(s, q["asset"], q["funding"], q["amount_usd"], q["mode"], q["fallback"],
                 max_price=Decimal(str(q["ask"])) * Decimal("1.01"), portfolio=q.get("portfolio", "primary"))


# ---------------------------------------------------------------------------
# USDC: a conversion from USD, not an order (POST /convert/quote, then POST /convert/trade/{id})
# ---------------------------------------------------------------------------

def _amount(d: dict | None) -> tuple[Decimal, str]:
    d = d or {}
    v = d.get("value") if "value" in d else d.get("amount")
    try:
        return Decimal(str(v or "0")), str(d.get("currency") or "")
    except Exception:
        return Decimal(0), str(d.get("currency") or "")


def _convert_accounts(c: CoinbaseClient, src: str, dst: str) -> tuple[str, str]:
    """Account uuids of the two currencies in the key's portfolio, else the currency codes (which the
    Convert API also accepts)."""
    from app.services.coinbase import v3_accounts

    try:
        ids = {a.get("currency"): a.get("uuid") for a in v3_accounts(c) if a.get("uuid")}
    except CoinbaseApiError:
        ids = {}
    return ids.get(src) or src, ids.get(dst) or dst


def _convert_quote(c: CoinbaseClient, amount: Decimal, src: str = "USD", dst: str = "USDC") -> dict:
    """A conversion quote: nothing moves until it is committed."""
    frm, to = _convert_accounts(c, src, dst)
    try:
        d = c.post(f"{BROKERAGE}/convert/quote", {"from_account": frm, "to_account": to, "amount": _fmt(amount)})
    except CoinbaseApiError:
        if (frm, to) == (src, dst):
            raise
        frm, to = src, dst  # the API's docs name the currency codes; try them before giving up
        d = c.post(f"{BROKERAGE}/convert/quote", {"from_account": frm, "to_account": to, "amount": _fmt(amount)})
    d = (d or {}).get("trade") or {}
    if not d.get("id"):
        raise TradingError("Coinbase didn't return a USDC quote. Try again in a moment.")
    fee, _ = _amount((d.get("total_fee") or {}).get("amount"))
    got = None
    for k in ("amount", "subtotal", "total"):  # the leg in the target currency is what arrives
        v, cur = _amount(d.get(k))
        if cur == dst and v > 0:
            got = v
            break
    return {"id": d["id"], "from": frm, "to": to, "fee": fee, "get": got if got is not None else amount - fee,
            "status": d.get("status") or ""}


def _convert_preview(c: CoinbaseClient, asset: str, funding: str, amount: float, portfolio: str) -> dict:
    q = _convert_quote(c, Decimal(str(amount)))
    errs = []
    if q["fee"] > Decimal(str(amount)) * MAX_CONVERT_FEE:
        errs.append(f"Coinbase wants a ${_fmt(q['fee'])} fee to convert. Normally USD to USDC is free.")
    return {"token": secrets.token_urlsafe(16), "asset": asset, "funding": funding, "portfolio": portfolio,
            "product_id": CONVERT_PAIR, "amount_usd": amount, "mode": CONVERT, "fallback": "market",
            "price": 1.0, "bid": 1.0, "ask": 1.0, "est_coins": float(q["get"]), "order_total": amount,
            "fee": float(q["fee"]), "fee_rate": float(q["fee"] / Decimal(str(amount))) if amount else 0.0,
            "errors": errs, "warning": [], "window_min": 0}


def _convert(c: CoinbaseClient, o: TradeOrder) -> None:
    """Quote and commit at once (a quote only lives for seconds). Never commits twice: the commit names one
    quote, and a lost answer is looked up by that quote's id (see _follow_convert)."""
    amount = Decimal(str(o.amount_usd))
    q = _convert_quote(c, amount)
    if q["fee"] > amount * MAX_CONVERT_FEE:
        raise TradingError(f"Coinbase wants a ${_fmt(q['fee'])} fee to convert USD to USDC, so nothing was converted.")
    a = {"convert_id": q["id"], "from": q["from"], "to": q["to"], "kind": CONVERT, "price": 1.0,
         "status": UNCONFIRMED, "filled_size": "0", "filled_value": "0", "fees": "0", "at": utcnow().isoformat()}
    o.attempts = json.dumps([a])
    o.status = "working"
    try:
        d = (c.post(f"{BROKERAGE}/convert/trade/{q['id']}", {"from_account": q["from"], "to_account": q["to"]})
             or {}).get("trade") or {}
    except CoinbaseUnreachable:
        o.error = "Couldn't reach Coinbase to confirm this conversion. Checking again shortly."
        return
    _convert_result(o, a, d, q)


def _convert_result(o: TradeOrder, a: dict, d: dict, q: dict | None = None) -> None:
    st = (d.get("status") or "").upper()
    a["status"] = st or a["status"]
    if st == "TRADE_STATUS_COMPLETED":
        fee, _ = _amount((d.get("total_fee") or {}).get("amount"))
        if q is not None and not fee:
            fee = q["fee"]
        got = None
        for k in ("amount", "subtotal", "total"):
            v, cur = _amount(d.get(k))
            if cur == "USDC" and v > 0:
                got = v
                break
        if got is None:
            got = q["get"] if q is not None else Decimal(str(o.amount_usd)) - fee
        a.update(filled_size=_fmt(got), filled_value=_fmt(Decimal(str(o.amount_usd)) - fee), fees=_fmt(fee))
        o.attempts = json.dumps([a])
        _totals(o, [a])
        o.status, o.error, o.deadline = "filled", None, None
    elif st == "TRADE_STATUS_CANCELED":
        o.attempts = json.dumps([a])
        why = str(d.get("cancellation_reason") or "")[:200]
        o.status, o.error = "failed", why or "Coinbase cancelled the conversion. Nothing was converted."
    else:  # created or started: Coinbase is still working on it
        o.attempts = json.dumps([a])
        o.status = "working"


def _follow_convert(o: TradeOrder, c: CoinbaseClient, now: datetime) -> None:
    """Read only: looks the conversion up, never commits it again."""
    atts = _attempts(o)
    if not atts:
        o.status = "failed"
        return
    a = atts[-1]
    try:
        d = (c.get(f"{BROKERAGE}/convert/trade/{a['convert_id']}?from_account={a['from']}&to_account={a['to']}")
             or {}).get("trade") or {}
    except CoinbaseApiError:
        d = {}
    _convert_result(o, a, d)
    if o.status != "working":
        return
    at = datetime.fromisoformat(a["at"])
    at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at
    if (d.get("status") or "").upper() in ("", "TRADE_STATUS_CREATED", "TRADE_STATUS_UNSPECIFIED") \
            and now - at >= CONFIRM_GIVE_UP:
        a["status"] = NOT_PLACED
        o.attempts = json.dumps([a])
        o.status, o.error = "failed", "Coinbase never received this conversion, so nothing was converted."


def place(s: Session, asset: str, funding: str, amount: float, mode: str, fallback: str = "market",
          plan_id: int | None = None, client_order_id: str | None = None,
          max_price: Decimal | None = None, portfolio: str = "primary") -> TradeOrder:
    with _lock:
        coid = client_order_id or f"pd-{secrets.token_hex(8)}"
        existing = s.exec(select(TradeOrder).where(TradeOrder.client_order_id == coid)).first()
        if existing:
            return existing  # same DCA run or double click: never buy twice
        check_caps(s, amount)
        c = trade_client(portfolio)
        o = TradeOrder(client_order_id=coid, plan_id=plan_id, asset=asset, funding=funding, portfolio=portfolio,
                       product_id=product_id(asset, funding), amount_usd=round(float(amount), 2), mode=mode,
                       fallback=fallback)
        s.add(o)
        s.commit()
        s.refresh(o)
        try:
            if is_convert(o):
                o.mode = CONVERT
                _convert(c, o)
            else:
                _submit(s, c, o, mode, max_price=max_price)
        except (TradingError, CoinbaseApiError, CoinbaseAuthError) as exc:
            o.status, o.error = "failed", str(exc)
        except CoinbaseUnreachable as exc:  # before the order was sent (quotes, product info): nothing placed
            o.status, o.error = "failed", f"{exc}. Nothing was bought."
        o.updated_at = utcnow()
        s.add(o)
        s.commit()
        s.refresh(o)
        if o.status == "failed":
            log.warning("Buy %s failed: %s", o.id, o.error)
        return o


def _attempts(o: TradeOrder) -> list[dict]:
    return json.loads(o.attempts or "[]")


def _remaining(o: TradeOrder) -> Decimal:
    return Decimal(str(o.amount_usd)) - Decimal(o.filled_value) - Decimal(o.fees)


def _submit(s: Session, c: CoinbaseClient, o: TradeOrder, kind: str, max_price: Decimal | None = None) -> None:
    window = limits(s)["maker_window_min"]
    atts = _attempts(o)
    for retry in range(2):  # a post-only order is rejected if the bid moved up; try once more
        cfg, info = order_config(c, o.product_id, _remaining(o), kind, window)
        if max_price is not None and info["price"] > max_price:
            raise TradingError("The price moved more than 1% since your quote. Review the buy again.")
        coid = f"{o.client_order_id}-{len(atts) + 1}"
        try:
            r = c.post(f"{BROKERAGE}/orders", {"client_order_id": coid, "product_id": o.product_id, "side": "BUY",
                                               "order_configuration": cfg})
        except CoinbaseUnreachable:
            # The order may or may not exist on Coinbase. Keep following it: the tick looks it up by its
            # client_order_id (see _confirm), so it is never left stuck and never placed twice.
            atts.append({"order_id": None, "client_order_id": coid, "kind": kind, "price": float(info["price"]),
                         "status": UNCONFIRMED, "filled_size": "0", "filled_value": "0", "fees": "0",
                         "at": utcnow().isoformat()})
            o.attempts = json.dumps(atts)
            o.status = "working"
            o.error = "Couldn't reach Coinbase to confirm this order. Checking again shortly."
            o.deadline = utcnow() + timedelta(minutes=window) if kind == "maker" else None
            return
        if r.get("success"):
            oid = (r.get("success_response") or {}).get("order_id")
            atts.append({"order_id": oid, "client_order_id": coid, "kind": kind, "price": float(info["price"]),
                         "status": "OPEN", "filled_size": "0", "filled_value": "0", "fees": "0",
                         "at": utcnow().isoformat()})
            o.attempts = json.dumps(atts)
            o.status = "working"
            o.deadline = utcnow() + timedelta(minutes=window) if kind == "maker" else None
            return
        err = r.get("error_response") or {}
        reason = err.get("new_order_failure_reason") or err.get("preview_failure_reason") or err.get("error") or ""
        msg = err.get("message") or err.get("error_details") or reason or "Coinbase rejected the order"
        atts.append({"order_id": None, "client_order_id": coid, "kind": kind, "status": "REJECTED",
                     "error": str(msg)[:200], "at": utcnow().isoformat()})
        o.attempts = json.dumps(atts)
        if kind == "maker" and "POST_ONLY" in str(reason).upper() and retry == 0:
            continue
        raise TradingError(_friendly(str(reason), str(msg)))


def _friendly(reason: str, msg: str) -> str:
    r = reason.upper()
    if "INSUFFICIENT" in r:
        return "Not enough cash in that Coinbase account for this buy."
    if "POST_ONLY" in r:
        return "The price kept moving up; the maker order couldn't be placed. Try again or use market."
    return msg[:300]


# ---------------------------------------------------------------------------
# Following open orders (scheduler tick)
# ---------------------------------------------------------------------------

DONE = {"FILLED", "CANCELLED", "EXPIRED", "FAILED"}
UNCONFIRMED = "UNCONFIRMED"  # sent, but Coinbase's answer never arrived
NOT_PLACED = "NOT_PLACED"  # looked up afterwards: Coinbase has no such order
CONFIRM_GIVE_UP = timedelta(minutes=15)  # after this long with no trace on Coinbase, the order never arrived


def _confirm(c: CoinbaseClient, o: TradeOrder, a: dict, now: datetime) -> None:
    """Find an attempt whose answer was lost, by its client_order_id. Read only: never places anything."""
    at = datetime.fromisoformat(a["at"])
    at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at
    since = (at - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    d = c.get(f"{BROKERAGE}/orders/historical/batch?product_ids={o.product_id}&order_side=BUY"
              f"&start_date={since}&limit=100") or {}
    hit = next((x for x in d.get("orders") or [] if x.get("client_order_id") == a["client_order_id"]), None)
    if hit:
        a["order_id"], a["status"] = hit.get("order_id"), hit.get("status") or "OPEN"
        o.error = None
        log.info("Buy %s: found order %s on Coinbase after a lost answer", o.id, a["order_id"])
    elif now - at >= CONFIRM_GIVE_UP:
        a["status"] = NOT_PLACED
        log.warning("Buy %s: Coinbase has no order %s; it was never placed", o.id, a["client_order_id"])


def _refresh_attempt(c: CoinbaseClient, a: dict) -> dict:
    d = (c.get(f"{BROKERAGE}/orders/historical/{a['order_id']}") or {}).get("order") or {}
    a["status"] = d.get("status") or a.get("status")
    a["filled_size"] = d.get("filled_size") or "0"
    a["filled_value"] = d.get("filled_value") or "0"
    a["fees"] = d.get("total_fees") or "0"
    return a


def _totals(o: TradeOrder, atts: list[dict]) -> None:
    base = sum((Decimal(a.get("filled_size") or "0") for a in atts), Decimal(0))
    value = sum((Decimal(a.get("filled_value") or "0") for a in atts), Decimal(0))
    fees = sum((Decimal(a.get("fees") or "0") for a in atts), Decimal(0))
    o.filled_base, o.filled_value, o.fees = _fmt(base) if base else "0", _fmt(value) if value else "0", \
        _fmt(fees) if fees else "0"
    o.avg_price = float(value / base) if base else None


def _finish(o: TradeOrder, c: CoinbaseClient) -> bool:
    """True when what's left is too small to buy."""
    try:
        p = product(c, o.product_id)
        return _remaining(o) < max(p.quote_min, Decimal("1"))
    except Exception:
        return _remaining(o) < Decimal("1")


def follow(s: Session, o: TradeOrder, c: CoinbaseClient, now: datetime | None = None) -> None:
    now = now or utcnow()
    if is_convert(o):
        _follow_convert(o, c, now)
        return
    atts = _attempts(o)
    if atts and atts[-1].get("status") == UNCONFIRMED:
        _confirm(c, o, atts[-1], now)
        o.attempts = json.dumps(atts)
        if atts[-1]["status"] == UNCONFIRMED:
            return  # not found yet; look again on the next tick
        if atts[-1]["status"] == NOT_PLACED:
            o.status = "failed" if Decimal(o.filled_value) == 0 else "partial"
            o.error = "Coinbase never received this order, so nothing was bought with it."
            return
    cur = atts[-1] if atts and atts[-1].get("order_id") else None
    if cur is None:
        o.status = "failed" if Decimal(o.filled_value) == 0 else "partial"
        return
    _refresh_attempt(c, cur)
    deadline = o.deadline.replace(tzinfo=timezone.utc) if o.deadline and o.deadline.tzinfo is None else o.deadline
    paused = limits(s)["paused"]
    if cur["status"] not in DONE and (paused or (cur["kind"] == "maker" and deadline and now >= deadline)):
        try:
            c.post(f"{BROKERAGE}/orders/batch_cancel", {"order_ids": [cur["order_id"]]})
        except CoinbaseApiError as exc:
            log.warning("Cancel of order %s failed: %s", o.id, exc)
        _refresh_attempt(c, cur)
        if cur["status"] not in DONE:
            cur["status"] = "CANCELLED"  # Coinbase confirms on the next tick; nothing more fills
    _totals(o, atts)
    o.attempts = json.dumps(atts)
    if cur["status"] not in DONE:
        return
    if _finish(o, c):
        o.status = "filled"
        o.deadline = None
        return
    if cur["status"] == "FAILED":
        o.status, o.error = ("partial" if Decimal(o.filled_value) else "failed"), "Coinbase marked the order failed"
        return
    if paused:
        o.status = "partial" if Decimal(o.filled_value) else "cancelled"
        o.error = "Stopped: trading was turned off"
        return
    # Maker window ended (or a market order filled only part): next step for the remainder
    makers = sum(1 for a in atts if a.get("kind") == "maker" and a.get("order_id"))
    nxt = "maker" if o.mode == "maker" and o.fallback == "reprice" and makers < MAX_REPRICES else "market"
    if cur["kind"] == "market" and nxt == "market":
        o.status = "partial"
        o.error = "The market order filled only part of the amount"
        return
    try:
        _submit(s, c, o, nxt)
    except (TradingError, CoinbaseApiError) as exc:
        o.status = "partial" if Decimal(o.filled_value) else "failed"
        o.error = str(exc)


def tick(s: Session, now: datetime | None = None) -> int:
    """Follow every working order. Returns how many are still working."""
    working = s.exec(select(TradeOrder).where(TradeOrder.status == "working")).all()
    if not working:
        return 0
    clients: dict[str, CoinbaseClient | None] = {}
    why: dict[str, str] = {}
    left = 0
    with _lock:
        for o in working:
            if o.portfolio not in clients:
                try:
                    clients[o.portfolio] = trade_client(o.portfolio)
                except TradingError as exc:
                    clients[o.portfolio], why[o.portfolio] = None, str(exc)
            c = clients[o.portfolio]
            if c is None:
                o.error = why[o.portfolio]
                s.add(o)
                s.commit()
                left += 1
                continue
            try:
                follow(s, o, c, now)
            except (CoinbaseApiError, CoinbaseUnreachable) as exc:
                o.error = str(exc)
            except Exception:
                log.exception("Following buy %s failed", o.id)
            o.updated_at = utcnow()
            s.add(o)
            s.commit()
            left += o.status == "working"
    return left


def stop_all(s: Session) -> int:
    """Block new orders and cancel open ones. Returns how many orders were cancelled."""
    acc.set_pref(s, "trading_paused", 1)
    s.commit()
    working = s.exec(select(TradeOrder).where(TradeOrder.status == "working")).all()
    if not working:
        return 0
    clients: dict[str, CoinbaseClient | None] = {}
    n = 0
    with _lock:
        for o in working:
            if o.portfolio not in clients:
                try:
                    clients[o.portfolio] = trade_client(o.portfolio)
                except TradingError:
                    clients[o.portfolio] = None
            c = clients[o.portfolio]
            if c is None:
                continue
            if is_convert(o):
                continue  # a conversion is instant: nothing to cancel, the tick finds how it ended
            atts = _attempts(o)
            for a in atts:
                if a.get("status") == UNCONFIRMED:  # find it first, so it can be cancelled too
                    try:
                        _confirm(c, o, a, utcnow())
                    except Exception as exc:
                        log.warning("Couldn't look up buy %s on Coinbase: %s", o.id, exc)
            ids = [a["order_id"] for a in atts if a.get("order_id") and a.get("status") not in DONE]
            if ids:
                try:
                    c.post(f"{BROKERAGE}/orders/batch_cancel", {"order_ids": ids})
                    n += len(ids)
                except (CoinbaseApiError, CoinbaseUnreachable) as exc:
                    log.warning("Cancel failed: %s", exc)
            for a in atts:
                if a.get("order_id") and a.get("status") not in DONE:
                    try:
                        _refresh_attempt(c, a)
                    except Exception:
                        pass
            _totals(o, atts)
            o.attempts = json.dumps(atts)
            if any(a.get("status") == UNCONFIRMED for a in atts):
                # Still unknown whether Coinbase has it: keep following it (the tick cancels it once found).
                o.error = "Stopped. Still checking Coinbase for an order whose answer was lost."
                o.updated_at = utcnow()
                s.add(o)
                continue
            o.status = "partial" if Decimal(o.filled_value) else "cancelled"
            o.error = "Stopped: trading was turned off"
            o.updated_at = utcnow()
            s.add(o)
        s.commit()
    return n


def resume(s: Session) -> None:
    acc.set_pref(s, "trading_paused", 0)
    s.commit()


def order_view(o: TradeOrder) -> dict:
    return {
        "id": o.id, "plan_id": o.plan_id, "asset": o.asset, "funding": o.funding, "amount_usd": o.amount_usd,
        "portfolio": o.portfolio,
        "mode": o.mode, "fallback": o.fallback, "status": o.status, "filled_base": float(Decimal(o.filled_base)),
        "filled_value": float(Decimal(o.filled_value)), "fees": float(Decimal(o.fees)), "avg_price": o.avg_price,
        "error": o.error, "attempts": len([a for a in _attempts(o) if a.get("order_id")]),
        "created_at": _iso(o.created_at), "updated_at": _iso(o.updated_at),
        "deadline": _iso(o.deadline) if o.status == "working" else None,
    }


def _iso(d: datetime | None) -> str | None:
    if d is None:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).isoformat()


# ---------------------------------------------------------------------------
# DCA plans
# ---------------------------------------------------------------------------

FREQUENCIES = ("daily", "weekly", "biweekly", "monthly")


def _local(dt_date: date, plan: DcaPlan) -> datetime:
    """A local wall-clock time on that day, as an aware UTC datetime (handles daylight saving)."""
    return datetime(dt_date.year, dt_date.month, dt_date.day, plan.hour, plan.minute).astimezone().astimezone(timezone.utc)


def _add_month(d: date, day: int) -> date:
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return date(y, m, day)


def first_run(plan: DcaPlan, after: datetime) -> datetime:
    """The first scheduled time strictly after `after` (aware UTC)."""
    today = after.astimezone().date()
    if plan.frequency == "daily":
        cand = _local(today, plan)
        return cand if cand > after else _local(today + timedelta(days=1), plan)
    if plan.frequency in ("weekly", "biweekly"):
        d = today + timedelta(days=(plan.weekday - today.weekday()) % 7)
        cand = _local(d, plan)
        return cand if cand > after else _local(d + timedelta(days=7), plan)
    d = date(today.year, today.month, plan.day_of_month)
    cand = _local(d, plan)
    return cand if cand > after else _local(_add_month(d, plan.day_of_month), plan)


def advance(plan: DcaPlan, scheduled: datetime, now: datetime) -> datetime:
    """The next scheduled time after a run (or a missed run) at `scheduled`, later than `now`."""
    d = scheduled.astimezone().date()
    while True:
        if plan.frequency == "daily":
            d += timedelta(days=1)
        elif plan.frequency == "weekly":
            d += timedelta(days=7)
        elif plan.frequency == "biweekly":
            d += timedelta(days=14)
        else:
            d = _add_month(d, plan.day_of_month)
        nxt = _local(d, plan)
        if nxt > now:
            return nxt


def _aware(d: datetime | None) -> datetime | None:
    return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d


def _day(d: datetime) -> str:
    """"Dec 8" in local time. (strftime's %-d doesn't exist on Windows.)"""
    d = d.astimezone()
    return f"{d:%b} {d.day}"


def run_due_plans(s: Session, now: datetime | None = None) -> int:
    """Run every plan whose time has come. A run missed while the computer was off happens later the same
    (local) day; after that it's skipped and noted. Returns the number of buys placed."""
    now = now or utcnow()
    placed = 0
    for plan in s.exec(select(DcaPlan).where(DcaPlan.paused == False)).all():  # noqa: E712
        due = _aware(plan.next_run)
        if due is None:
            plan.next_run = first_run(plan, now)
            s.add(plan)
            continue
        if due > now:
            continue
        if due.astimezone().date() != now.astimezone().date():
            plan.last_status = f"Missed on {_day(due)} (the computer was off or asleep)"
        elif not enabled(s):
            plan.last_status = f"Skipped on {_day(due)}: trading and sending are off"
        elif limits(s)["paused"]:
            plan.last_status = f"Skipped on {_day(due)}: trading is stopped"
        else:
            coid = f"dca-{plan.id}-{due:%Y%m%dT%H%M}"
            try:
                o = place(s, plan.asset, plan.funding, plan.amount_usd, plan.mode, plan.fallback, plan_id=plan.id,
                          client_order_id=coid, portfolio=plan.portfolio)
                plan.last_status = (f"Failed: {o.error}" if o.status == "failed" else "Order placed")
                placed += o.status != "failed"
            except TradingError as exc:
                plan.last_status = f"Failed: {exc}"
            plan.last_run = now
        plan.next_run = advance(plan, due, now)
        s.add(plan)
        s.commit()
    s.commit()
    return placed


def validate_plan(s: Session, data: dict) -> dict:
    asset, funding = data.get("asset"), data.get("funding", "USD")
    product_id(asset, funding)
    amount = float(data.get("amount_usd") or 0)
    if amount <= 0:
        raise TradingError("Enter an amount")
    if amount > limits(s)["max_order_usd"]:
        raise TradingError(f"That's over your per-order limit of ${limits(s)['max_order_usd']:,.2f}.")
    if data.get("frequency") not in FREQUENCIES:
        raise TradingError("Pick how often")
    if data.get("mode", "maker") not in MODES or data.get("fallback", "market") not in FALLBACKS:
        raise TradingError("Unknown order type")
    portfolio = data.get("portfolio") or "primary"
    if portfolio not in acc.PORTFOLIOS:
        raise TradingError("Unknown Coinbase portfolio")
    if not acc.write_credentials(acc.trade_role(portfolio)):
        raise TradingError(f"Add a Coinbase {acc.ROLE_LABEL[acc.trade_role(portfolio)]} key in Settings → Coinbase keys first.")
    out = {"asset": asset, "funding": funding, "portfolio": portfolio, "amount_usd": round(amount, 2), "frequency": data["frequency"],
           "weekday": int(data.get("weekday", 0)) % 7, "day_of_month": min(max(int(data.get("day_of_month", 1)), 1), 28),
           "hour": min(max(int(data.get("hour", 9)), 0), 23), "minute": min(max(int(data.get("minute", 0)), 0), 59),
           "mode": data.get("mode", "maker"), "fallback": data.get("fallback", "market")}
    return out


def plan_view(s: Session, p: DcaPlan) -> dict:
    orders = s.exec(select(TradeOrder).where(TradeOrder.plan_id == p.id)).all()
    bought = sum(Decimal(o.filled_base) for o in orders)
    spent = sum(Decimal(o.filled_value) + Decimal(o.fees) for o in orders)
    return {"id": p.id, "asset": p.asset, "funding": p.funding, "portfolio": p.portfolio, "amount_usd": p.amount_usd,
            "frequency": p.frequency, "weekday": p.weekday, "day_of_month": p.day_of_month, "hour": p.hour,
            "minute": p.minute, "mode": p.mode, "fallback": p.fallback, "paused": p.paused,
            "next_run": _iso(p.next_run) if not p.paused else None, "last_run": _iso(p.last_run),
            "last_status": p.last_status, "runs": len(orders), "bought": float(bought), "spent_usd": float(spent)}

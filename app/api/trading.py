"""Phase 3 API: Coinbase write keys, buys, DCA plans, deposit addresses, sends to the Ledger, and
exchange balance limits. Keys go in (to the Keychain) and never come back out."""
from __future__ import annotations

import logging
from functools import wraps

import httpx
from app.api.auth import require_recent_auth
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, SecretStr
from sqlmodel import Session, select

from app.assets import ASSETS, ORDER, STABLECOINS
from app.db import get_session
from app.models import CoinbaseAccount, DcaPlan, PortfolioMove, SendRequest, TradeOrder
from app.services import accounts as acc
from app.services import moves, trading, transfers
from app.services.coinbase import CoinbaseApiError, CoinbaseAuthError, CoinbaseUnreachable

log = logging.getLogger(__name__)
STEP_UP = Depends(require_recent_auth)  # confirm with password or passkey within 5 minutes
router = APIRouter()


def guarded(fn):
    """Turn service errors into clean HTTP errors. Messages never contain key material."""

    @wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except trading.TradingError as exc:
            log.warning("%s refused: %s", fn.__name__, exc)
            raise HTTPException(422, str(exc)) from exc
        except CoinbaseAuthError as exc:
            log.warning("%s: Coinbase refused the key: %s", fn.__name__, exc)
            raise HTTPException(400, str(exc)) from exc
        except CoinbaseApiError as exc:
            log.warning("%s: Coinbase error %s: %s", fn.__name__, exc.status, exc)
            raise HTTPException(502, f"Coinbase: {exc}") from exc
        except acc.KeychainUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        except (httpx.TransportError, RuntimeError) as exc:
            if isinstance(exc, RuntimeError) and not isinstance(exc, CoinbaseUnreachable) \
                    and not str(exc).startswith("Coinbase"):
                raise
            raise HTTPException(503, "Couldn't reach Coinbase. Check the connection and try again.") from exc

    return wrapper


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------


def exchange_limits(s: Session) -> dict:
    return {"cash_usd": acc.pref(s, "exchange_limit_cash", 0.0),
            "crypto_usd": acc.pref(s, "exchange_limit_crypto", 0.0)}


def _cash(s: Session, portfolio: str = "primary") -> dict:
    out = {}
    for r in s.exec(select(CoinbaseAccount).where(CoinbaseAccount.currency.in_(trading.FUNDING),
                                                  CoinbaseAccount.portfolio == portfolio)).all():
        out[r.currency] = float(r.balance or 0)
    return out


def _portfolios(s: Session, keys: dict) -> list[dict]:
    """Coinbase portfolios the app can trade in, with their cash (for the buy form's portfolio picker)."""
    from app.services.ownership import Shares

    sh = Shares(s)
    out = []
    for pid, p in acc.PORTFOLIOS.items():
        if pid != "primary" and not any(keys.get(r or "", {}).get("configured")
                                        for r in (p["view"], p["trade"], p["transfer"])):
            continue
        info = sh.info(p["own_key"])
        bal = {r.currency: float(r.balance or 0) for r in s.exec(
            select(CoinbaseAccount).where(CoinbaseAccount.portfolio == pid)).all() if float(r.balance or 0) > 0}
        out.append({"id": pid, "name": acc.pref(s, f"cb_portfolio_name_{pid}", "") or p["label"],
                    "can_trade": bool(keys.get(p["trade"], {}).get("configured")), "cash": _cash(s, pid),
                    "can_transfer": bool(keys.get(p["transfer"], {}).get("configured")), "balances": bal,
                    "login": p["login"], "default": p["default"],
                    "entity": info["business_name"] or ("Not mine" if not info["include"] else "Personal")})
    return out


@router.get("/api/trading")
def overview(s: Session = Depends(get_session)):
    from app.api.routes import _prices

    lim = trading.limits(s)
    orders = s.exec(select(TradeOrder).order_by(TradeOrder.created_at.desc()).limit(40)).all()
    plans = s.exec(select(DcaPlan).order_by(DcaPlan.created_at)).all()
    sends = s.exec(select(SendRequest).order_by(SendRequest.created_at.desc()).limit(20)).all()
    prices = _prices.current()
    holdings: dict[str, float] = {}
    for r in s.exec(select(CoinbaseAccount).where(CoinbaseAccount.currency.in_(ORDER))).all():
        holdings[r.currency] = holdings.get(r.currency, 0.0) + float(r.balance or 0)
    try:
        keys = {"read": acc.coinbase_status(), **{role: acc.write_key_status(role) for role in acc.WRITE_ROLES}}
    except acc.KeychainUnavailable:
        keys = {"read": {"configured": False}, **{role: {"configured": False} for role in acc.WRITE_ROLES}}
    for role in acc.WRITE_ROLES:
        keys[role]["permissions"] = acc.pref(s, f"cbkey_perms_{role}", "") or None
    return {
        "keys": keys,
        "limits": lim, "spent_today": trading.spent_today(s),
        "send_limits": transfers.send_limits(s), "sent_today": transfers._sent_today_usd(s),
        "exchange_limits": exchange_limits(s),
        "cash": _cash(s),
        "portfolios": _portfolios(s, keys),
        "assets": [{"code": c, "name": ASSETS[c].name, "color": ASSETS[c].color, "kind": ASSETS[c].kind,
                    "price_usd": prices.get(c), "coinbase": holdings.get(c, 0.0)} for c in ORDER],
        # What the buy and recurring forms offer: the coins above, then the dollar stablecoins (Coinbase only:
        # they can't be sent to a Ledger from here). `funding` lists what each can be paid with.
        "buy_assets": [{"code": c, "name": ASSETS[c].name, "color": ASSETS[c].color, "stable": False,
                        "funding": list(trading.FUNDING)} for c in ORDER]
                      + [{"code": c, "name": st.name, "color": st.color, "stable": True,
                          "funding": ["USD"] if c == "USDC" else list(trading.FUNDING)}
                         for c, st in STABLECOINS.items()],
        "orders": [trading.order_view(o) for o in orders],
        "plans": [trading.plan_view(s, p) for p in plans],
        "sends": [transfers.send_view(r) for r in sends],
        "moves": [moves.move_view(m) for m in
                  s.exec(select(PortfolioMove).order_by(PortfolioMove.created_at.desc()).limit(20)).all()],
    }


# ---------------------------------------------------------------------------
# Write keys
# ---------------------------------------------------------------------------


class WriteKey(BaseModel):
    key_name: SecretStr = Field(max_length=300)
    private_key: SecretStr = Field(max_length=4000)


@router.put("/api/settings/coinbase-keys/{role}", dependencies=[STEP_UP])
@guarded
def save_write_key(role: str, body: WriteKey, s: Session = Depends(get_session)):
    if role not in acc.WRITE_ROLES:
        raise HTTPException(404, "Unknown key type")
    try:
        name, key = acc.validate_key_pair(body.key_name.get_secret_value(), body.private_key.get_secret_value())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if name in acc.other_key_names(role):
        raise HTTPException(422, "This key is already saved for another use. Each use needs its own key, so a "
                                 "leak of one can't do the others' jobs.")
    try:
        c = trading.client(role, (name, key))
        perms = trading.key_permissions(c)
    except CoinbaseAuthError as exc:
        raise HTTPException(422, "Coinbase didn't accept this key. Check you copied the whole name and private "
                                 "key, and that the key hasn't been deleted.") from exc
    problem = acc.check_write_permissions(role, perms)
    known = {p: acc.pref(s, f"cb_portfolio_uuid_{p}", "") for p in acc.PORTFOLIOS}
    others = [r for r in acc.WRITE_ROLES if r != role and acc.ROLE_PORTFOLIO[r] == acc.ROLE_PORTFOLIO[role]
              and acc.write_credentials(r)]
    if not others:  # the first key of this portfolio sets its uuid
        known[acc.ROLE_PORTFOLIO[role]] = ""
    problem = problem or acc.check_key_portfolio(role, perms, {k: v for k, v in known.items() if v})
    if problem:
        raise HTTPException(422, problem)
    acc.save_write_key(role, name, key)
    slot = acc.ROLE_PORTFOLIO[role]
    if perms.get("portfolio_uuid"):
        acc.set_pref(s, f"cb_portfolio_uuid_{slot}", perms["portfolio_uuid"])
        try:  # the portfolio's name as Coinbase shows it (display only)
            for p in (c.get(f"{trading.BROKERAGE}/portfolios") or {}).get("portfolios") or []:
                if p.get("uuid") == perms["portfolio_uuid"] and p.get("name"):
                    acc.set_pref(s, f"cb_portfolio_name_{slot}", str(p["name"])[:60])
        except Exception:  # noqa: BLE001 - the name is cosmetic
            log.info("Couldn't read the portfolio name for the %s key", role)
    granted = [p for p, ok in (("View", perms.get("can_view")), ("Trade", perms.get("can_trade")),
                               ("Transfer", perms.get("can_transfer"))) if ok]
    acc.set_pref(s, f"cbkey_perms_{role}", " + ".join(granted))
    s.commit()
    log.info("Coinbase %s key saved (permissions: %s)", role, ", ".join(granted))
    return {**acc.write_key_status(role), "permissions": " + ".join(granted)}


@router.delete("/api/settings/coinbase-keys/{role}")
@guarded
def delete_write_key(role: str, s: Session = Depends(get_session)):
    if role not in acc.WRITE_ROLES:
        raise HTTPException(404, "Unknown key type")
    if role in acc.TRADE_ROLES:
        trading.stop_all(s)  # nothing should keep running on a key that's gone
        trading.resume(s)
    acc.remove_write_key(role)
    acc.set_pref(s, f"cbkey_perms_{role}", "")
    s.commit()
    return acc.write_key_status(role)


# ---------------------------------------------------------------------------
# Limits and the stop switch
# ---------------------------------------------------------------------------


class Limits(BaseModel):
    max_order_usd: float = Field(gt=0, le=100_000)
    max_day_usd: float = Field(gt=0, le=250_000)
    maker_window_min: int = Field(ge=2, le=120)
    max_send_usd: float = Field(gt=0, le=1_000_000)
    max_send_day_usd: float = Field(gt=0, le=2_000_000)


@router.put("/api/settings/trading", dependencies=[STEP_UP])
def set_limits(body: Limits, s: Session = Depends(get_session)):
    if body.max_day_usd < body.max_order_usd:
        raise HTTPException(422, "The daily limit can't be lower than the per-order limit")
    if body.max_send_day_usd < body.max_send_usd:
        raise HTTPException(422, "The 24-hour send limit can't be lower than the per-send limit")
    trading.set_limits(s, body.max_order_usd, body.max_day_usd, body.maker_window_min)
    transfers.set_send_limits(s, body.max_send_usd, body.max_send_day_usd)
    return {"ok": True}


class ExchangeLimits(BaseModel):
    cash_usd: float = Field(ge=0, le=100_000_000)
    crypto_usd: float = Field(ge=0, le=100_000_000)


@router.put("/api/settings/exchange-limits")
def set_exchange_limits(body: ExchangeLimits, s: Session = Depends(get_session)):
    acc.set_pref(s, "exchange_limit_cash", float(body.cash_usd))
    acc.set_pref(s, "exchange_limit_crypto", float(body.crypto_usd))
    s.commit()
    return exchange_limits(s)


class EnableTrading(BaseModel):
    acknowledged: bool = False  # the warning in Settings was shown and ticked


@router.post("/api/trading/enable", dependencies=[STEP_UP])
def enable_trading(body: EnableTrading, s: Session = Depends(get_session)):
    if not body.acknowledged:
        raise HTTPException(400, "Read and tick the warning first.")
    trading.set_enabled(s, True)
    return {"enabled": True, "paused": False}


@router.post("/api/trading/disable")
@guarded
def disable_trading(s: Session = Depends(get_session)):
    """No password needed to turn things off. Open orders are cancelled, like the stop switch."""
    return {"enabled": False, "cancelled": trading.set_enabled(s, False)}


@router.post("/api/trading/stop")
@guarded
def stop(s: Session = Depends(get_session)):
    return {"cancelled": trading.stop_all(s), "paused": True}


@router.post("/api/trading/resume")
def resume(s: Session = Depends(get_session)):
    trading.resume(s)
    return {"paused": False}


# ---------------------------------------------------------------------------
# Buy
# ---------------------------------------------------------------------------


class BuyRequest(BaseModel):
    asset: str
    funding: str = "USD"
    amount_usd: float = Field(gt=0, le=1_000_000)
    mode: str = "maker"
    fallback: str = "market"
    portfolio: str = "primary"


class Token(BaseModel):
    token: str = Field(min_length=8, max_length=64)


@router.post("/api/trading/preview")
@guarded
def preview(body: BuyRequest, s: Session = Depends(get_session)):
    q = trading.preview(s, body.asset, body.funding, body.amount_usd, body.mode, body.fallback, body.portfolio)
    log.info("Buy preview: $%.2f of %s with %s (%s), price %s, errors %s", body.amount_usd, body.asset, body.funding,
             body.mode, q["price"], q["errors"] or "none")
    return q


@router.post("/api/trading/confirm", dependencies=[STEP_UP])
@guarded
def confirm(body: Token, s: Session = Depends(get_session)):
    o = trading.confirm(s, body.token)
    log.info("Buy %s placed: %s $%.2f %s, status %s%s", o.id, o.product_id, o.amount_usd, o.mode, o.status,
             f" ({o.error})" if o.error else "")
    from app import scheduler

    scheduler.trigger_trade_tick_soon()
    return trading.order_view(o)


# ---------------------------------------------------------------------------
# DCA plans
# ---------------------------------------------------------------------------


class Plan(BaseModel):
    asset: str
    funding: str = "USD"
    amount_usd: float = Field(gt=0, le=100_000)
    frequency: str
    weekday: int = 0
    day_of_month: int = 1
    hour: int = 9
    minute: int = 0
    mode: str = "maker"
    fallback: str = "market"
    portfolio: str = "primary"


class PlanPatch(BaseModel):
    paused: bool | None = None


@router.post("/api/dca", dependencies=[STEP_UP])
@guarded
def create_plan(body: Plan, s: Session = Depends(get_session)):
    data = trading.validate_plan(s, body.model_dump())
    p = DcaPlan(**data)
    p.next_run = trading.first_run(p, trading.utcnow())
    s.add(p)
    s.commit()
    s.refresh(p)
    return trading.plan_view(s, p)


@router.put("/api/dca/{pid}", dependencies=[STEP_UP])
@guarded
def update_plan(pid: int, body: Plan, s: Session = Depends(get_session)):
    p = s.get(DcaPlan, pid)
    if p is None:
        raise HTTPException(404, "Plan not found")
    for k, v in trading.validate_plan(s, body.model_dump()).items():
        setattr(p, k, v)
    p.next_run = trading.first_run(p, trading.utcnow())
    s.add(p)
    s.commit()
    return trading.plan_view(s, p)


@router.patch("/api/dca/{pid}")
def pause_plan(pid: int, body: PlanPatch, s: Session = Depends(get_session)):
    p = s.get(DcaPlan, pid)
    if p is None:
        raise HTTPException(404, "Plan not found")
    if body.paused is not None:
        p.paused = body.paused
        if not p.paused:
            p.next_run = trading.first_run(p, trading.utcnow())
    s.add(p)
    s.commit()
    return trading.plan_view(s, p)


@router.delete("/api/dca/{pid}")
def delete_plan(pid: int, s: Session = Depends(get_session)):
    p = s.get(DcaPlan, pid)
    if p is None:
        raise HTTPException(404, "Plan not found")
    s.delete(p)  # its past orders stay in the history
    s.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Receive and send
# ---------------------------------------------------------------------------


class AssetBody(BaseModel):
    asset: str
    portfolio: str = Field(default="primary", max_length=20)


class SendBody(BaseModel):
    asset: str
    amount: str = Field(max_length=40)
    account: str = Field(max_length=80)
    entity: str | None = Field(default=None, max_length=80)
    portfolio: str = Field(default="primary", max_length=20)


class SendConfirm(BaseModel):
    token: str = Field(min_length=8, max_length=64)
    address_checked: bool = False
    moved_checked: bool = False


@router.post("/api/transfers/receive")
@guarded
def receive(body: AssetBody, s: Session = Depends(get_session)):
    return transfers.receive_address(s, body.asset, body.portfolio)


@router.get("/api/transfers/destinations")
def destinations(asset: str, portfolio: str = "primary", s: Session = Depends(get_session)):
    if asset not in ASSETS:
        raise HTTPException(422, "Unsupported coin")
    if portfolio not in acc.send_portfolios():
        raise HTTPException(422, "Sends only leave from a Coinbase account's default portfolio")
    row = s.exec(select(CoinbaseAccount).where(CoinbaseAccount.currency == asset,
                                               CoinbaseAccount.portfolio == portfolio)).first()
    from decimal import Decimal

    from app.api.routes import _prices

    bal = Decimal(row.balance) if row else None
    return {"asset": asset, "destinations": transfers.destinations(s, asset),
            "coinbase_balance": float(bal) if bal is not None else None,
            **transfers.fee_info(s, asset, bal, _prices.usd_of(asset)), **transfers.owners(s, portfolio),
            "moved_in": transfers.moved_in(s, asset, bal) if portfolio == "primary" else {}}


@router.post("/api/transfers/preview")
@guarded
def preview_send(body: SendBody, s: Session = Depends(get_session)):
    from app.api.routes import _prices

    return transfers.preview_send(s, body.asset, body.amount, body.account, _prices.usd_of(body.asset),
                                  body.entity, body.portfolio)


@router.post("/api/transfers/confirm", dependencies=[STEP_UP])
@guarded
def confirm_send(body: SendConfirm, s: Session = Depends(get_session)):
    r = transfers.confirm_send(s, body.token, body.address_checked, body.moved_checked)
    if r.status == "failed":
        raise HTTPException(502, f"Coinbase didn't send it: {r.error}")
    return transfers.send_view(r)


# ---------------------------------------------------------------------------
# Move funds between Coinbase portfolios
# ---------------------------------------------------------------------------


class MoveBody(BaseModel):
    source: str = Field(max_length=20)
    target: str = Field(max_length=20)
    currency: str = Field(max_length=12)
    amount: str = Field(max_length=40)
    note: str = Field(max_length=300)
    idem: str = Field(min_length=8, max_length=64)


@router.post("/api/moves", dependencies=[STEP_UP])
@guarded
def move_funds(body: MoveBody, s: Session = Depends(get_session)):
    from app.api.routes import _prices

    m = moves.move(s, body.source, body.target, body.currency, body.amount, body.note, body.idem,
                   _prices.usd_of(body.currency.upper()))
    if m.status == "failed":
        raise HTTPException(502, f"Coinbase didn't move it: {m.error}")
    from app import scheduler

    scheduler.trigger_ledger_sync_async()  # Coinbase's own balances for both portfolios
    return moves.move_view(m)

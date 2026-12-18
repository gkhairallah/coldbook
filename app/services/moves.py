"""Move funds between Coinbase portfolios (e.g. Primary <-> Personal).

POST /api/v3/brokerage/portfolios/move_funds {funds {value, currency}, source_portfolio_uuid,
target_portfolio_uuid} needs a key with Transfer permission. Coinbase scopes every key to one portfolio, so
the move uses the source portfolio's Transfer key; if that one isn't saved, the other portfolio's Transfer key
is tried and Coinbase decides. Moves are instant, free and not taxable, but they change who holds the money,
so each one needs a note and is kept in PortfolioMove.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from sqlmodel import Session, select

from app.models import CoinbaseAccount, CoinbaseTx, PortfolioMove, utcnow
from app.services import accounts as acc
from app.services import trading
from app.services.coinbase import CoinbaseApiError, CoinbaseAuthError, CoinbaseClient, CoinbaseUnreachable
from app.services.trading import BROKERAGE, TradingError

log = logging.getLogger(__name__)
MATCH_WINDOW = timedelta(hours=2)


def _key_role(source: str, target: str) -> list[str]:
    roles = [acc.PORTFOLIOS[source]["transfer"], acc.PORTFOLIOS[target]["transfer"]]
    return [r for r in roles if acc.write_credentials(r)]


def can_move(source: str, target: str) -> bool:
    return bool(_key_role(source, target))


def portfolio_uuid(s: Session, slot: str, c: CoinbaseClient) -> str:
    """The Coinbase uuid of a portfolio slot: saved when its keys were checked, else looked up by type/name."""
    known = acc.pref(s, f"cb_portfolio_uuid_{slot}", "")
    if known:
        return known
    rows = [p for p in (c.get(f"{BROKERAGE}/portfolios") or {}).get("portfolios") or [] if not p.get("deleted")]
    if slot == "primary":
        hit = [p for p in rows if str(p.get("type")).upper() == "DEFAULT"]
    else:
        name = acc.pref(s, f"cb_portfolio_name_{slot}", "") or acc.PORTFOLIOS[slot]["label"]
        hit = [p for p in rows if str(p.get("name", "")).strip().lower() == name.lower()]
    if len(hit) != 1 or not hit[0].get("uuid"):
        raise TradingError(f"Couldn't find the {acc.PORTFOLIOS[slot]['label']} portfolio on Coinbase. "
                           "Check its name in Coinbase, or re-save its keys in Settings.")
    acc.set_pref(s, f"cb_portfolio_uuid_{slot}", hit[0]["uuid"])
    s.commit()
    return hit[0]["uuid"]


def available(s: Session, slot: str, currency: str) -> Decimal:
    row = s.exec(select(CoinbaseAccount).where(CoinbaseAccount.portfolio == slot,
                                               CoinbaseAccount.currency == currency)).first()
    return Decimal(row.balance) if row else Decimal(0)


def move(s: Session, source: str, target: str, currency: str, amount: str, note: str, idem: str,
         price_usd: float | None = None) -> PortfolioMove:
    existing = s.exec(select(PortfolioMove).where(PortfolioMove.idem == idem)).first()
    if existing:
        return existing
    trading.ensure_enabled(s)
    if source not in acc.PORTFOLIOS or target not in acc.PORTFOLIOS or source == target:
        raise TradingError("Pick two different portfolios")
    if not acc.same_login(source, target):
        raise TradingError("These portfolios are in two different Coinbase accounts. A move only works inside one "
                           "account; between accounts it's a send, made on coinbase.com.")
    for slot in (source, target):
        if not acc.portfolio_configured(slot):
            raise TradingError(f"Add the {acc.PORTFOLIOS[slot]['label']} portfolio's keys in Settings first.")
    note = (note or "").strip()
    if len(note) < 3:
        raise TradingError("Add a note saying why this money changes hands (e.g. \"my share of the December cash\").")
    currency = (currency or "").strip().upper()
    try:
        qty = Decimal(str(amount).replace(",", "").strip())
    except InvalidOperation:
        raise TradingError("Enter an amount") from None
    if not qty.is_finite() or qty <= 0:
        raise TradingError("Enter an amount")
    have = available(s, source, currency)
    if qty > have:
        raise TradingError(f"{acc.PORTFOLIOS[source]['label']} has {have.normalize():f} {currency} as of the last "
                           "sync. Sync, then try again.")
    roles = _key_role(source, target)
    if not roles:
        raise TradingError(f"Add a {acc.ROLE_LABEL[acc.PORTFOLIOS[source]['transfer']]} key in Settings → Coinbase "
                           "keys to move funds from the app.")
    c = trading.client(roles[0])
    body = {"funds": {"value": f"{qty.normalize():f}", "currency": currency},
            "source_portfolio_uuid": portfolio_uuid(s, source, c),
            "target_portfolio_uuid": portfolio_uuid(s, target, c)}
    m = PortfolioMove(idem=idem, source=source, target=target, currency=currency, amount=f"{qty.normalize():f}",
                      usd_value=round(float(qty) * price_usd, 2) if price_usd else None, note=note[:300])
    try:
        c.post(f"{BROKERAGE}/portfolios/move_funds", body, idempotent=False)  # no idempotency key
        m.status = "completed"
        # Reflect it right away; the next sync brings Coinbase's own numbers.
        _adjust(s, source, currency, -qty)
        _adjust(s, target, currency, qty)
    except (CoinbaseApiError, CoinbaseAuthError) as exc:
        m.status, m.error = "failed", str(exc)[:300]
        if roles[0] != acc.PORTFOLIOS[source]["transfer"]:
            m.error += f" (tried the {acc.ROLE_LABEL[roles[0]]} key; adding a " \
                       f"{acc.ROLE_LABEL[acc.PORTFOLIOS[source]['transfer']]} key may fix this)"
    except CoinbaseUnreachable:
        # Coinbase may have moved the money. Kept as "unconfirmed"; match_legs marks it completed if the
        # next sync finds both legs. Balances are not adjusted here, the sync brings Coinbase's own.
        m.status = "unconfirmed"
        m.error = "Couldn't reach Coinbase to confirm this move. Check Coinbase before trying again."
    s.add(m)
    s.commit()
    s.refresh(m)
    log.info("Portfolio move %s: %s %s %s -> %s (%s)", m.id, m.amount, currency, source, target, m.status)
    return m


def _adjust(s: Session, slot: str, currency: str, delta: Decimal) -> None:
    row = s.exec(select(CoinbaseAccount).where(CoinbaseAccount.portfolio == slot,
                                               CoinbaseAccount.currency == currency)).first()
    if row is not None:
        row.balance = str(Decimal(row.balance) + delta)
        s.add(row)


def match_legs(s: Session) -> int:
    """After a sync: link each move to the CoinbaseTx rows of its two legs (same currency and amount, opposite
    signs, in the source and target portfolios, within two hours). Returns how many moves were completed."""
    n = 0
    open_moves = s.exec(select(PortfolioMove).where(PortfolioMove.status.in_(("completed", "unconfirmed")))).all()
    for m in open_moves:
        if m.source_tx_id and m.target_tx_id:
            continue
        qty = Decimal(m.amount)
        lo, hi = m.created_at - MATCH_WINDOW, m.created_at + MATCH_WINDOW
        taken = {x for row in s.exec(select(PortfolioMove.source_tx_id, PortfolioMove.target_tx_id)).all()
                 for x in row if x}
        cands = s.exec(select(CoinbaseTx).where(CoinbaseTx.currency == m.currency,
                                                CoinbaseTx.created_at >= lo, CoinbaseTx.created_at <= hi)).all()
        for leg, slot, sign in (("source_tx_id", m.source, -1), ("target_tx_id", m.target, 1)):
            if getattr(m, leg):
                continue
            for t in cands:
                if t.id in taken or t.portfolio != slot:
                    continue
                try:
                    amt = Decimal(t.amount)
                except InvalidOperation:
                    continue
                if amt == sign * qty and t.type not in ("buy", "sell", "advanced_trade_fill", "send"):
                    setattr(m, leg, t.id)
                    taken.add(t.id)
                    break
        if m.source_tx_id and m.target_tx_id:
            n += 1
            if m.status == "unconfirmed":
                m.status, m.error = "completed", None
        m.updated_at = utcnow()
        s.add(m)
    s.commit()
    return n


def move_view(m: PortfolioMove) -> dict:
    label = lambda p: acc.PORTFOLIOS.get(p, {}).get("label", p)  # noqa: E731
    return {"id": m.id, "source": m.source, "target": m.target, "source_name": label(m.source),
            "target_name": label(m.target), "currency": m.currency, "amount": float(Decimal(m.amount)),
            "usd_value": m.usd_value, "note": m.note, "status": m.status, "error": m.error,
            "matched": bool(m.source_tx_id and m.target_tx_id), "created_at": trading._iso(m.created_at)}

"""Phase 3: moving coins between Coinbase and the Ledger, with the *Transfer* key only.

- Receive into Coinbase: POST /v2/accounts/{id}/addresses makes a fresh Coinbase deposit address. The
  user sends to it from Ledger Live, which signs on the device: this app never holds private keys.
- Send to the Ledger: POST /v2/accounts/{id}/transactions (type=send). The destination is never typed
  in: the server picks the next unused receive address of one of the user's own Ledger accounts
  (derived from the xpub during sync), or the account's address for ETH/SOL/XRP. Sends have their own
  per-send and per-day caps, an idempotency key, and follow the trading stop switch.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlmodel import Session, select

from app.assets import ASSETS
from app.models import CoinbaseAccount, PortfolioMove, SendRequest, WalletAddress, utcnow
from app.services import accounts as acc
from app.services import ownership as own
from app.services.coinbase import CoinbaseApiError, CoinbaseAuthError, CoinbaseUnreachable
from app.services.trading import TradingError, _iso, _lock, client, ensure_enabled, limits

log = logging.getLogger(__name__)

SEND_DEFAULTS = {"max_send_usd": 5000.0, "max_send_day_usd": 10000.0}


def send_limits(s: Session) -> dict:
    return {"max_send_usd": acc.pref(s, "send_max", SEND_DEFAULTS["max_send_usd"]),
            "max_send_day_usd": acc.pref(s, "send_max_day", SEND_DEFAULTS["max_send_day_usd"])}


def set_send_limits(s: Session, max_send_usd: float, max_send_day_usd: float) -> None:
    acc.set_pref(s, "send_max", float(max_send_usd))
    acc.set_pref(s, "send_max_day", float(max_send_day_usd))
    s.commit()


# ---- Coinbase network fee --------------------------------------------------
# The Coinbase App send API has no fee estimate and takes the network fee on top of the amount. The app learns the
# fee from Coinbase itself: the "not enough funds ... You need X USD (Y BTC)" reply, and network.transaction_fee on
# finished sends. "All" then fills in the balance minus that fee plus a small margin, since fees move.
FEE_MARGIN = Decimal("1.25")
_NEED_RE = re.compile(r"You need [\d.,]+ [A-Z]+ \(([\d.,]+) ([A-Z0-9]+)\)")


def fee_from_error(msg: str | None, asset: str, amount: str) -> Decimal | None:
    m = _NEED_RE.search(msg or "")
    if not m or m.group(2).upper() != asset.upper():
        return None
    try:
        fee = Decimal(m.group(1).replace(",", "")) - Decimal(str(amount))
    except (InvalidOperation, ValueError):
        return None
    return fee if fee > 0 else None


def remember_fee(s: Session, asset: str, fee: Decimal, source: str) -> None:
    acc.set_pref(s, f"send_fee_{asset}", json.dumps({"fee": format(fee.normalize(), "f"), "at": _iso(utcnow()),
                                                    "source": source}))


def known_fee(s: Session, asset: str) -> dict | None:
    """The last network fee Coinbase charged or asked for on a send of this coin, or None."""
    raw = acc.pref(s, f"send_fee_{asset}", None)
    if raw:
        try:
            d = json.loads(raw)
            return {"fee": Decimal(d["fee"]), "at": d.get("at"), "source": d.get("source")}
        except (ValueError, KeyError, InvalidOperation, TypeError):
            pass
    for r in s.exec(select(SendRequest).where(SendRequest.asset == asset, SendRequest.status == "failed")
                    .order_by(SendRequest.created_at.desc()).limit(5)).all():  # fees asked for before this existed
        fee = fee_from_error(r.error, asset, r.amount)
        if fee:
            return {"fee": fee, "at": _iso(r.created_at), "source": "coinbase_error"}
    return None


def fee_info(s: Session, asset: str, balance: Decimal | None, price_usd: float | None) -> dict:
    """Network fee and the most that can be sent with it, for the Send tab."""
    k = known_fee(s, asset)
    if not k:
        return {"network_fee": None, "network_fee_usd": None, "network_fee_at": None, "max_send": None}
    fee = k["fee"]
    q = Decimal(1).scaleb(-min(ASSETS[asset].decimals if asset in ASSETS else 8, 8))
    mx = None
    if balance is not None:
        mx = max(balance - fee * FEE_MARGIN, Decimal(0)).quantize(q, rounding="ROUND_DOWN")
    return {"network_fee": float(fee), "network_fee_usd": round(float(fee) * price_usd, 2) if price_usd else None,
            "network_fee_at": k["at"], "max_send": float(mx) if mx is not None else None}


def _fee_from_tx(d: dict) -> Decimal | None:
    tf = (d.get("network") or {}).get("transaction_fee") or {}
    try:
        fee = Decimal(str(tf.get("amount")))
    except (InvalidOperation, ValueError):
        return None
    return fee if fee > 0 else None


def _labels() -> dict[str, str]:
    try:
        return {acc.account_id_of(a): a.label for a in acc.stored_accounts()}
    except acc.KeychainUnavailable:
        return {}


def transfer_role(portfolio: str) -> str:
    """The Transfer key of an account that can receive and send (Primary, or a separate Business login)."""
    if portfolio not in acc.send_portfolios():
        raise TradingError("Sends and deposits only work from a Coinbase account's default portfolio.")
    return acc.PORTFOLIOS[portfolio]["transfer"]


def _balance_row(s: Session, asset: str, portfolio: str) -> CoinbaseAccount | None:
    return s.exec(select(CoinbaseAccount).where(CoinbaseAccount.currency == asset,
                                                CoinbaseAccount.portfolio == portfolio)).first()


def _coinbase_account(s: Session, asset: str, portfolio: str = "primary") -> str:
    row = _balance_row(s, asset, portfolio)
    if row:
        return row.id
    c = client(transfer_role(portfolio))
    for page in c.pages("/v2/accounts"):
        for a in page:
            cur = a.get("currency")
            cur = cur.get("code") if isinstance(cur, dict) else cur
            if str(cur or "").upper() == asset:
                return a["id"]
    raise TradingError(f"No {asset} wallet found on Coinbase.")


# ---------------------------------------------------------------------------
# Receive (Coinbase deposit address)
# ---------------------------------------------------------------------------


def qr_svg(text: str) -> str | None:
    try:
        import segno
    except ImportError:  # optional: the address is still shown and copyable
        return None
    return segno.make(text, error="m").svg_data_uri(scale=6, border=2, dark="#0a0a0c", light="#ffffff")


def receive_address(s: Session, asset: str, portfolio: str = "primary") -> dict:
    if asset not in ASSETS:
        raise TradingError("Unsupported coin")
    c = client(transfer_role(portfolio))
    acct = _coinbase_account(s, asset, portfolio)
    try:
        d = (c.post(f"/v2/accounts/{acct}/addresses", {"name": "Portfolio dashboard"}) or {}).get("data") or {}
    except CoinbaseApiError as exc:
        raise TradingError(f"Coinbase didn't create an address: {exc}") from exc
    address = d.get("address")
    if not address:
        raise TradingError("Coinbase didn't return an address. Try again.")
    info = d.get("address_info") or {}
    tag = d.get("destination_tag") or info.get("destination_tag")
    network = d.get("network") or ""
    warn = None
    if asset == "XRP":
        warn = ("Coinbase needs the destination tag for XRP. Enter it in Ledger Live, or the XRP may not be "
                "credited." if tag else "Coinbase didn't return a destination tag; check the Coinbase app before sending XRP.")
    elif asset == "ETH" and network and network.lower() not in ("ethereum", "eth"):
        warn = f"This address is on the {network} network. Only send from that network."
    return {"asset": asset, "address": address, "network": network, "destination_tag": tag, "warning": warn,
            "qr": qr_svg(address), "portfolio": portfolio}


# ---------------------------------------------------------------------------
# Send to the Ledger
# ---------------------------------------------------------------------------


OTHER = "other"  # coins you hold for someone else: Ledger accounts marked "Not mine" in Settings → Ownership


def entity_name(sh: own.Shares, e: str | None) -> str:
    if e is None or e == OTHER:
        return "Not mine"
    return "Personal" if e == own.ME else (sh.biz.get(e) or {}).get("name") or "a business"


def owners(s: Session, portfolio: str = "primary") -> dict:
    """Who the coins in the sending portfolio belong to, and the entities a send can be made for.

    From Primary any owner's coins can go (after they were moved into Primary inside Coinbase). A Business login
    has no other portfolio to move coins in from, so it only sends its own owner's coins."""
    sh = own.Shares(s)
    src = _slot_entity(sh, portfolio)
    ents = [{"id": own.ME, "name": "Personal"}] + [{"id": b["id"], "name": b["name"]} for b in sh.biz.values()] + \
        [{"id": OTHER, "name": "Not mine"}]
    if portfolio != "primary":
        ents = [e for e in ents if e["id"] == src]
    return {"primary_entity": src, "primary_name": entity_name(sh, src), "entities": ents, "portfolio": portfolio,
            "portfolio_name": acc.PORTFOLIOS[portfolio]["label"] if portfolio in acc.PORTFOLIOS else portfolio}


def _slot_entity(sh: own.Shares, slot: str) -> str:
    return sh.entity(acc.PORTFOLIOS[slot]["own_key"] if slot in acc.PORTFOLIOS else f"coinbase:{slot}") or OTHER


def moved_in(s: Session, asset: str, primary_balance: Decimal | None) -> dict[str, dict]:
    """Coins of another owner already moved into Primary and not sent yet, per owner: {entity: {amount, at}}.

    Counts moves from that owner's portfolio into Primary (minus moves back) since that owner's last send of
    the coin, capped at Primary's balance. It tells the Send tab the move step is done, so it can say "ready
    to send" instead of asking for a move again."""
    sh = own.Shares(s)
    primary = _slot_entity(sh, "primary")
    last_send: dict[str, datetime] = {}
    for r in s.exec(select(SendRequest).where(SendRequest.asset == asset)).all():
        if r.status in ("failed", "cancelled") or not r.entity:
            continue
        if r.entity not in last_send or r.created_at > last_send[r.entity]:
            last_send[r.entity] = r.created_at
    out: dict[str, dict] = {}
    moves = s.exec(select(PortfolioMove).where(PortfolioMove.currency == asset)
                   .order_by(PortfolioMove.created_at)).all()
    for m in moves:
        if m.status == "failed" or "primary" not in (m.source, m.target) or m.source == m.target:
            continue
        other = m.target if m.source == "primary" else m.source
        e = _slot_entity(sh, other)
        if e == primary or (e in last_send and m.created_at <= last_send[e]):
            continue
        try:
            amt = Decimal(m.amount)
        except (InvalidOperation, ValueError):
            continue
        cur = out.setdefault(e, {"amount": Decimal(0), "at": None})
        cur["amount"] = max(Decimal(0), cur["amount"] + (amt if m.target == "primary" else -amt))
        if m.target == "primary":
            cur["at"] = m.created_at
    res = {}
    for e, v in out.items():
        amt = min(v["amount"], primary_balance) if primary_balance is not None else v["amount"]
        if amt > 0:
            res[e] = {"amount": float(amt), "at": _iso(v["at"]) if v["at"] else None}
    return res


def _pending_destinations(s: Session) -> set[str]:
    since = utcnow() - timedelta(days=3)
    return {r.address for r in s.exec(select(SendRequest).where(SendRequest.created_at >= since)).all()
            if r.status != "failed"}


def destinations(s: Session, asset: str) -> list[dict]:
    """The user's own Ledger accounts for `asset`, each with the address a send would go to."""
    labels = _labels()
    rows = s.exec(select(WalletAddress).where(WalletAddress.asset == asset)).all()
    by_acct: dict[str, list[WalletAddress]] = {}
    for r in rows:
        by_acct.setdefault(r.account, []).append(r)
    used_recently = _pending_destinations(s)
    sh = own.Shares(s)
    out = []
    for account, addrs in by_acct.items():
        kind = ASSETS[asset].kind if asset in ASSETS else "address"
        if kind == "xpub":
            recv = sorted((a for a in addrs if a.chain == 0), key=lambda a: a.index)
            last_used = max((a.index for a in recv if a.tx_count > 0 or a.funded_sat > 0), default=-1)
            pick = next((a for a in recv if a.index > last_used and a.tx_count == 0 and a.funded_sat == 0
                         and a.address not in used_recently), None)
            if pick is None:
                continue
            out.append({"account": account, "label": labels.get(account) or "Ledger account", "address": pick.address,
                        "index": pick.index, "path_hint": f"receive address #{pick.index}", "fresh": True,
                        **_dest_owner(sh, account)})
        else:
            a = next((a for a in addrs if a.chain == 0 and a.index == 0), None)
            if a is None:
                continue
            out.append({"account": account, "label": labels.get(account) or "Ledger account", "address": a.address,
                        "index": 0, "path_hint": "account address", "fresh": False, **_dest_owner(sh, account)})
    return out


def _dest_owner(sh: own.Shares, account: str) -> dict:
    e = sh.entity(f"ledger:{account}") or OTHER
    return {"entity": e, "entity_name": entity_name(sh, e)}


def _check_owner(s: Session, account: str, label: str, entity: str | None, portfolio: str = "primary") -> dict:
    """Same-owner rule: coins may only go to a Ledger account of the entity they belong to.

    Sends leave from a login's default portfolio. From Primary, coins that belong to anyone other than Primary's
    owner must first be moved into Primary inside Coinbase; the caller then has to confirm that. Coins you hold
    for someone else ("Not mine") may go to a Ledger account marked Not mine. A Business login sends only its
    owner's coins."""
    sh = own.Shares(s)
    primary = _slot_entity(sh, portfolio)
    src = entity or primary
    if src not in (own.ME, OTHER) and src not in sh.biz:
        raise TradingError("That owner no longer exists. Pick whose coins these are again.")
    if portfolio != "primary" and src != primary:
        raise TradingError(f"The {acc.PORTFOLIOS[portfolio]['label']} account holds {entity_name(sh, primary)} coins, "
                           f"so it only sends {entity_name(sh, primary)} coins.")
    dest = sh.entity(f"ledger:{account}") or OTHER
    if dest != src:
        raise TradingError(f"These are {entity_name(sh, src)} coins, but {label} belongs to {entity_name(sh, dest)}. "
                           f"Sends must stay with one owner: pick a {entity_name(sh, src)} Ledger account, or "
                           f"change the account's owner in Settings → Ownership if it's wrong.")
    return {"entity": src, "entity_name": entity_name(sh, src), "primary_name": entity_name(sh, primary),
            "needs_move_ack": src != primary}


def _sent_today_usd(s: Session) -> float:
    since = utcnow() - timedelta(hours=24)
    return round(sum(r.usd_value or 0 for r in s.exec(select(SendRequest).where(SendRequest.created_at >= since)).all()
                     if r.status != "failed"), 2)


_quotes: dict[str, tuple[float, dict]] = {}
QUOTE_TTL = 300


def preview_send(s: Session, asset: str, amount: str, account: str, price_usd: float | None,
                 entity: str | None = None, portfolio: str = "primary") -> dict:
    ensure_enabled(s)
    transfer_role(portfolio)
    if limits(s)["paused"]:
        raise TradingError("Trading and sends are stopped. Turn them back on in Settings → Coinbase trading.")
    try:
        amt = Decimal(str(amount).strip())
    except (InvalidOperation, ValueError):
        raise TradingError("Enter an amount") from None
    if amt <= 0:
        raise TradingError("Enter an amount")
    dest = next((d for d in destinations(s, asset) if d["account"] == account), None)
    if dest is None:
        raise TradingError("That Ledger account wasn't found. Sync first so its addresses are known.")
    who = _check_owner(s, account, dest["label"], entity, portfolio)
    if not price_usd:
        raise TradingError(f"No {asset} price right now, so the send limit can't be checked. Try again shortly.")
    usd = float(amt) * price_usd
    lim = send_limits(s)
    if usd > lim["max_send_usd"]:
        raise TradingError(f"About ${usd:,.0f} is over your per-send limit of ${lim['max_send_usd']:,.0f}.")
    left = lim["max_send_day_usd"] - _sent_today_usd(s)
    if usd > left:
        raise TradingError(f"That would pass your 24-hour send limit of ${lim['max_send_day_usd']:,.0f} "
                           f"(${max(left, 0):,.0f} left).")
    cb = _balance_row(s, asset, portfolio)
    have = Decimal(cb.balance) if cb else None
    token = secrets.token_urlsafe(16)
    fi = fee_info(s, asset, have, price_usd)
    fee = Decimal(str(fi["network_fee"])) if fi["network_fee"] is not None else None
    parked = moved_in(s, asset, have).get(who["entity"], {}).get("amount", 0.0) if who["needs_move_ack"] else 0.0
    q = {"token": token, "asset": asset, "amount": format(amt.normalize(), "f"), "usd_value": round(usd, 2),
         "portfolio": portfolio, "portfolio_name": acc.PORTFOLIOS[portfolio]["label"],
         "moved_in": parked, "move_covered": bool(who["needs_move_ack"] and parked > 0 and Decimal(str(parked)) >= amt),
         "account": account, "label": dest["label"], "address": dest["address"], "path_hint": dest["path_hint"],
         "coinbase_balance": float(have) if have is not None else None,
         "over_balance": bool(have is not None and amt > have),
         "fee_short": bool(have is not None and fee is not None and amt <= have and amt + fee > have),
         **fi, **who}
    with _lock:
        now = time.time()
        for k in [k for k, (t, _) in _quotes.items() if now - t > QUOTE_TTL]:
            _quotes.pop(k, None)
        _quotes[token] = (now, q)
    return q


def confirm_send(s: Session, token: str, address_checked: bool, moved_checked: bool = False) -> SendRequest:
    if not address_checked:
        raise TradingError("Tick the box to confirm you checked the address.")
    hit = _quotes.get(token)
    if hit and hit[1].get("needs_move_ack") and not hit[1].get("move_covered") and not moved_checked:
        raise TradingError(f"Tick the box to confirm you moved these {hit[1]['entity_name']} coins into the "
                           f"Primary portfolio first.")
    hit = _quotes.pop(token, None)
    if not hit or time.time() - hit[0] > QUOTE_TTL:
        raise TradingError("This send expired. Review it again.")
    q = hit[1]
    who = _check_owner(s, q["account"], q["label"], q["entity"], q["portfolio"])  # ownership may have changed
    if who["needs_move_ack"] != q["needs_move_ack"]:
        raise TradingError("The owner of the Primary portfolio changed. Review the send again.")
    ensure_enabled(s)
    if limits(s)["paused"]:
        raise TradingError("Trading and sends are stopped.")
    dest = next((d for d in destinations(s, q["asset"]) if d["account"] == q["account"]), None)
    if dest is None or dest["address"] != q["address"]:
        raise TradingError("The Ledger address changed (a new deposit arrived). Review the send again.")
    c = client(transfer_role(q["portfolio"]))
    with _lock:
        cb_acct = _coinbase_account(s, q["asset"], q["portfolio"])
        req = SendRequest(idem=str(uuid.uuid4()), asset=q["asset"], amount=q["amount"], usd_value=q["usd_value"],
                          address=q["address"], ledger_account=q["account"], coinbase_account_id=cb_acct,
                          portfolio=q["portfolio"], entity=q["entity"])
        s.add(req)
        s.commit()
        s.refresh(req)
        try:
            d = (c.post(f"/v2/accounts/{cb_acct}/transactions",
                        {"type": "send", "to": req.address, "amount": req.amount, "currency": req.asset,
                         "idem": req.idem, "description": "To my Ledger"}) or {}).get("data") or {}
            req.coinbase_tx_id = d.get("id")
            req.status = _status(d.get("status"))
            req.network_hash = (d.get("network") or {}).get("hash")
            if fee := _fee_from_tx(d):
                remember_fee(s, req.asset, fee, "send")
        except CoinbaseApiError as exc:
            req.status, req.error = "failed", str(exc)
            if fee := fee_from_error(req.error, req.asset, req.amount):
                remember_fee(s, req.asset, fee, "coinbase_error")
        except CoinbaseAuthError as exc:
            req.status, req.error = "failed", str(exc)
        except CoinbaseUnreachable:
            # Coinbase may or may not have made the send. It stays pending (and counts toward the 24-hour
            # limit) until tick_sends finds it on Coinbase or is sure it never arrived. Never sent again.
            req.error = UNCONFIRMED_MSG
        req.updated_at = utcnow()
        s.add(req)
        s.commit()
        s.refresh(req)
    log.info("Send %s of %s %s from %s to Ledger account %s: %s", req.id, req.amount, req.asset, req.portfolio,
             req.ledger_account[:6], req.status)
    return req


def _status(st: str | None) -> str:
    st = (st or "pending").lower()
    if st == "completed":
        return "completed"
    if st in ("failed", "expired", "canceled", "cancelled"):
        return "failed" if st != "canceled" else "cancelled"
    return "pending"


UNCONFIRMED_MSG = "Couldn't reach Coinbase to confirm this send. Checking again shortly."
CONFIRM_GIVE_UP = timedelta(minutes=15)  # after this long with no trace on Coinbase, the send never arrived


def _aware(t: datetime) -> datetime:
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t


def _confirm(s: Session, c, r: SendRequest) -> None:
    """Find a send whose answer was lost, among the account's recent transactions. Read only: a send is
    never repeated. Matches the idempotency key when Coinbase returns it, else the same address and amount."""
    d = c.get(f"/v2/accounts/{r.coinbase_account_id}/transactions?limit=100") or {}
    since = _aware(r.created_at) - timedelta(minutes=2)
    want = Decimal(r.amount)

    def same(t: dict) -> bool:
        if t.get("idem"):
            return t["idem"] == r.idem
        if (t.get("type") or "") != "send" or ((t.get("to") or {}).get("address") or "") != r.address:
            return False
        try:
            amt = abs(Decimal(str((t.get("amount") or {}).get("amount"))))
            when = _aware(datetime.fromisoformat(str(t.get("created_at")).replace("Z", "+00:00")))
        except (InvalidOperation, ValueError):
            return False
        return amt == want and when >= since

    hit = next((t for t in d.get("data") or [] if same(t)), None)
    if hit:
        r.coinbase_tx_id = hit.get("id")
        r.status = _status(hit.get("status"))
        r.network_hash = (hit.get("network") or {}).get("hash")
        r.error = None
        log.info("Send %s: found it on Coinbase after a lost answer", r.id)
    elif utcnow().replace(tzinfo=timezone.utc) - _aware(r.created_at) >= CONFIRM_GIVE_UP:
        r.status = "failed"
        r.error = "Coinbase never received this send, so nothing left your account."
        log.warning("Send %s: Coinbase has no record of it; marked failed", r.id)


def tick_sends(s: Session) -> int:
    pending = s.exec(select(SendRequest).where(SendRequest.status == "pending")).all()
    if not pending:
        return 0
    clients: dict[str, object] = {}
    for r in pending:
        slot = r.portfolio or "primary"
        if slot not in clients:
            try:
                clients[slot] = client(transfer_role(slot))
            except TradingError:
                clients[slot] = None
        c = clients[slot]
        if c is None:
            continue
        if not r.coinbase_tx_id:
            try:
                _confirm(s, c, r)
            except (CoinbaseApiError, CoinbaseUnreachable) as exc:
                r.error = f"{UNCONFIRMED_MSG} ({exc})"
            r.updated_at = utcnow()
            s.add(r)
            continue
        try:
            d = (c.get(f"/v2/accounts/{r.coinbase_account_id}/transactions/{r.coinbase_tx_id}") or {}).get("data") or {}
            r.status = _status(d.get("status"))
            r.network_hash = (d.get("network") or {}).get("hash") or r.network_hash
            if fee := _fee_from_tx(d):
                remember_fee(s, r.asset, fee, "send")
        except (CoinbaseApiError, CoinbaseUnreachable) as exc:
            r.error = str(exc)
        r.updated_at = utcnow()
        s.add(r)
    s.commit()
    return sum(1 for r in pending if r.status == "pending")


def send_view(r: SendRequest) -> dict:
    return {"id": r.id, "asset": r.asset, "amount": float(Decimal(r.amount)), "usd_value": r.usd_value,
            "address": r.address, "label": _labels().get(r.ledger_account) or "Ledger account", "status": r.status,
            "entity": r.entity, "portfolio": r.portfolio or "primary",
            "network_hash": r.network_hash, "error": r.error, "created_at": _iso(r.created_at),
            "explorer": (ASSETS[r.asset].explorer_tx.format(hash=r.network_hash)
                         if r.network_hash and r.asset in ASSETS else None)}

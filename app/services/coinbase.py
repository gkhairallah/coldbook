"""Coinbase, read-only: balances (incl. USD cash) and full transaction history.

Auth: a CDP API key (key name + ECDSA P-256 private key) from the Keychain or .env, with "View"
permission only. Each request carries its own short-lived ES256 JWT, signed here in the backend;
the key never reaches the browser and is never logged.

Data comes from the Coinbase App API (v2), which covers every way coins moved in or out:
simple buys/sells, Advanced Trade fills, converts ("trade"), sends/receives, staking rewards and
USD deposits/withdrawals.
  GET /v2/accounts                          one wallet per currency, with its balance
  GET /v2/accounts/{id}/transactions        newest first, paged with pagination.next_uri

Everything is mirrored into CoinbaseTx (any currency). Completed transactions in coins the app
tracks (app/assets.py) are also written to the unified Transaction table (source=coinbase), so
holdings charts and, later, cost basis cover Coinbase and the Ledger together. Network hashes are
kept so a Coinbase withdrawal can later be matched to the Ledger deposit it became.
"""
from __future__ import annotations

import base64
import json
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Callable
from urllib.parse import urlsplit

import httpx
from sqlmodel import Session, select

from app.assets import ASSETS, CASH
from app.models import CoinbaseAccount, CoinbaseTx, Source, Transaction, TxType, utcnow

log = logging.getLogger(__name__)

HOST = "api.coinbase.com"
QUIET_RECHECK = timedelta(hours=24)  # empty wallets with no history are re-read once a day
TRACKED_EXTRA = set(CASH)


class CoinbaseAuthError(RuntimeError):
    pass


class CoinbaseUnreachable(RuntimeError):
    """Coinbase couldn't be reached, or kept answering 429/5xx after retries. For a write (an order, a send,
    a move) it is unknown whether Coinbase acted on it, so callers look it up before calling it failed."""


class CoinbaseApiError(RuntimeError):
    """Coinbase answered 4xx with a reason (e.g. insufficient funds). The message is Coinbase's own."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _error_text(r: httpx.Response) -> str:
    try:
        d = r.json()
    except ValueError:
        return f"Coinbase answered HTTP {r.status_code}"
    errs = d.get("errors") if isinstance(d, dict) else None
    if isinstance(errs, list) and errs:
        e = errs[0]
        return str(e.get("message") or e.get("id") or e)[:300]
    for k in ("message", "error_details", "error"):
        if isinstance(d, dict) and d.get(k):
            return str(d[k])[:300]
    return f"Coinbase answered HTTP {r.status_code}"


# ---------------------------------------------------------------------------
# JWT (ES256) without extra dependencies beyond `cryptography`
# ---------------------------------------------------------------------------


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def build_jwt(key_name: str, private_key_pem: str, method: str, path: str, now: float | None = None) -> str:
    """Coinbase CDP JWT: header {alg ES256, kid, nonce, typ}, claims {sub, iss "cdp", nbf, exp +120s,
    uri "<METHOD> api.coinbase.com<path>"} (path without the query string)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    try:
        key = serialization.load_pem_private_key(private_key_pem.replace("\\n", "\n").encode(), password=None)
    except Exception as exc:
        raise CoinbaseAuthError("The saved Coinbase private key can't be read. Replace it in Settings") from exc
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise CoinbaseAuthError("The saved Coinbase key isn't an ECDSA key. Replace it in Settings")
    now = int(now if now is not None else time.time())
    header = {"alg": "ES256", "kid": key_name, "nonce": secrets.token_hex(16), "typ": "JWT"}
    claims = {"sub": key_name, "iss": "cdp", "nbf": now, "exp": now + 120, "uri": f"{method} {HOST}{path}"}
    signing_input = f"{_b64url(json.dumps(header, separators=(',', ':')).encode())}." \
                    f"{_b64url(json.dumps(claims, separators=(',', ':')).encode())}"
    der = key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    return f"{signing_input}.{_b64url(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


class CoinbaseClient:
    def __init__(self, key_name: str, private_key: str, transport: httpx.BaseTransport | None = None,
                 min_interval: float = 0.12) -> None:
        self._name, self._key = key_name, private_key
        self.auth_help = "Coinbase refused the API key (HTTP %d). Check it has View permission and is an ECDSA key"
        self.min_interval = min_interval
        self._last = 0.0
        self.http = httpx.Client(base_url=f"https://{HOST}", timeout=httpx.Timeout(20.0, connect=6.0),
                                 transport=transport, headers={"User-Agent": "local-portfolio-dashboard/0.4"})

    def __repr__(self) -> str:  # never show the key
        return "CoinbaseClient(<redacted>)"

    def get(self, path_and_query: str) -> dict:
        return self.request("GET", path_and_query)

    def post(self, path: str, body: dict | None = None, idempotent: bool = True) -> dict:
        """Write calls (orders, sends, addresses). Callers pass an idempotency key in the body
        (client_order_id / idem), so retrying after a dropped connection can't double-spend. A call without
        one (portfolio moves) passes idempotent=False: it is retried only when it surely never reached
        Coinbase (no connection, or 429), and otherwise raises CoinbaseUnreachable at once."""
        return self.request("POST", path, body or {}, idempotent=idempotent)

    def request(self, method: str, path_and_query: str, body: dict | None = None,
                idempotent: bool = True) -> dict:
        path = urlsplit(path_and_query).path
        for attempt in range(5):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            token = build_jwt(self._name, self._key, method, path)
            try:
                r = self.http.request(method, path_and_query, json=body,
                                      headers={"Authorization": f"Bearer {token}"})
            except httpx.TransportError as exc:
                never_sent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
                if attempt == 4 or not (idempotent or never_sent):
                    raise CoinbaseUnreachable(f"Couldn't reach Coinbase ({type(exc).__name__})") from exc
                log.warning("Coinbase request failed (%s); retrying", type(exc).__name__)
                time.sleep(1 + attempt)
                continue
            if r.status_code in (401, 403):
                raise CoinbaseAuthError(self.auth_help % r.status_code)
            if r.status_code >= 500 and not idempotent:
                raise CoinbaseUnreachable(f"Coinbase answered HTTP {r.status_code}")
            if r.status_code == 429 or r.status_code >= 500:
                log.warning("Coinbase HTTP %d; retrying", r.status_code)
                time.sleep(min(2 ** attempt, 20))
                continue
            if r.status_code >= 400:
                raise CoinbaseApiError(_error_text(r), r.status_code)
            return r.json() if r.content else {}
        raise CoinbaseUnreachable("Coinbase kept failing; try again later")

    def pages(self, path: str):
        nxt: str | None = f"{path}{'&' if '?' in path else '?'}limit=100"
        while nxt:
            data = self.get(nxt)
            yield data.get("data") or []
            nxt = (data.get("pagination") or {}).get("next_uri")


# ---------------------------------------------------------------------------
# Parsing helpers (pure)
# ---------------------------------------------------------------------------


def _dec(v) -> Decimal:
    try:
        return Decimal(str(v))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)


def _money(d: dict | None) -> tuple[Decimal, str | None]:
    if not isinstance(d, dict):
        return Decimal(0), None
    return _dec(d.get("amount")), d.get("currency")


def _currency(acct: dict) -> str:
    c = acct.get("currency")
    if isinstance(c, dict):
        c = c.get("code")
    if not c:
        c = (acct.get("balance") or {}).get("currency")
    return str(c or "?").upper()


def _ts(s: str | None) -> datetime:
    if not s:
        return utcnow()
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def parse_tx(account_id: str, currency: str, t: dict) -> CoinbaseTx:
    amt, cur = _money(t.get("amount"))
    native, ncur = _money(t.get("native_amount"))
    net = t.get("network") or {}
    fee, fee_cur = _money(net.get("transaction_fee"))
    fill = t.get("advanced_trade_fill") or {}
    details = t.get("details") or {}
    return CoinbaseTx(
        id=t["id"], account_id=account_id, currency=(cur or currency).upper(), type=t.get("type") or "tx",
        status=t.get("status") or "completed", amount=str(amt),
        native_usd=float(native) if ncur == "USD" else None, created_at=_ts(t.get("created_at")),
        title=details.get("title") or details.get("header"), subtitle=details.get("subtitle"),
        network_hash=net.get("hash"), network_fee=str(fee) if fee else None, network_fee_currency=fee_cur,
        side=(fill.get("order_side") or "").upper() or None, product_id=fill.get("product_id"),
        order_id=fill.get("order_id") or None,
        fill_price=float(_dec(fill["fill_price"])) if fill.get("fill_price") else None,
        commission=float(_dec(fill["commission"])) if fill.get("commission") else None,
    )


def unified_type(c: CoinbaseTx) -> TxType | None:
    amt = _dec(c.amount)
    if amt == 0:
        return None
    if c.type == "buy" or (c.type == "advanced_trade_fill" and c.side == "BUY") or (c.type == "trade" and amt > 0):
        return TxType.BUY
    if c.type == "sell" or (c.type == "advanced_trade_fill" and c.side == "SELL") or (c.type == "trade" and amt < 0):
        return TxType.SELL
    return TxType.TRANSFER_IN if amt > 0 else TxType.TRANSFER_OUT


def to_base(asset: str, amount: Decimal) -> int:
    return int((abs(amount) * ASSETS[asset].base).to_integral_value(rounding=ROUND_DOWN))


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


def v3_accounts(client: CoinbaseClient) -> list[dict]:
    """Advanced Trade accounts of the key's own portfolio (CDP keys are scoped to one portfolio).
    Each has uuid, currency, available_balance {value}, hold {value}, type, retail_portfolio_id."""
    out, cursor = [], ""
    for _ in range(50):
        d = client.get(f"/api/v3/brokerage/accounts?limit=250{'&cursor=' + cursor if cursor else ''}")
        out += d.get("accounts") or []
        cursor = d.get("cursor") or ""
        if not d.get("has_next") or not cursor:
            break
    return out


def _v3_balance(a: dict) -> Decimal:
    return _dec((a.get("available_balance") or {}).get("value")) + _dec((a.get("hold") or {}).get("value"))


class CoinbaseSync:
    """Mirrors one Coinbase portfolio.

    Primary (the default portfolio) reads balances from the App API (v2), as before. Once a second portfolio
    exists, `only_ids` (the Primary key's Advanced Trade account ids) keeps wallets of other portfolios out of
    Primary in case v2 lists them. Other portfolios read balances from Advanced Trade (v3), which is
    documented as scoped to the key's portfolio, and history from v2 for those same accounts.
    """

    def __init__(self, session: Session, client: CoinbaseClient, progress: Callable[..., None] | None = None,
                 full: bool = False, portfolio: str = "primary", only_ids: set[str] | None = None) -> None:
        self.s, self.client, self.full = session, client, full
        self.portfolio, self.only_ids = portfolio, only_ids
        self.progress = progress or (lambda *a, **k: None)

    def _balances(self) -> list[tuple[str, str, str | None, str | None, Decimal]]:
        """(id, currency, name, kind, balance) for each wallet of this portfolio."""
        if self.portfolio != "primary":
            return [(a["uuid"], str(a.get("currency") or "?").upper(), a.get("name"), a.get("type"), _v3_balance(a))
                    for a in v3_accounts(self.client) if a.get("uuid")]
        out = []
        for page in self.client.pages("/v2/accounts"):
            for a in page:
                out.append((a["id"], _currency(a), a.get("name"), a.get("type"), _money(a.get("balance"))[0]))
        if self.only_ids is not None:
            keep = [x for x in out if x[0] in self.only_ids]
            if keep or not out:
                out = keep
            else:
                log.warning("Coinbase: Advanced Trade and App API account ids differ; not filtering Primary")
        return out

    def _needs_history(self, row: CoinbaseAccount, had_txs: bool) -> bool:
        if self.full or row.currency in ASSETS or row.currency in TRACKED_EXTRA or had_txs:
            return True
        if _dec(row.balance) != 0 or row.tx_checked is None:
            return True
        last = row.tx_checked if row.tx_checked.tzinfo else row.tx_checked.replace(tzinfo=timezone.utc)
        return utcnow() - last > QUIET_RECHECK

    def run(self) -> int:
        self.progress("Reading balances" if self.portfolio == "primary" else f"Reading {self.portfolio} balances")
        seen: set[str] = set()
        rows: list[CoinbaseAccount] = []
        for aid, cur, name, kind, bal in self._balances():
            row = self.s.get(CoinbaseAccount, aid) or CoinbaseAccount(id=aid, currency=cur)
            row.currency, row.portfolio = cur, self.portfolio
            row.name, row.kind = name, kind
            row.balance = str(bal)
            row.updated_at = utcnow()
            self.s.add(row)
            rows.append(row)
            seen.add(aid)
        for old in self.s.exec(select(CoinbaseAccount).where(CoinbaseAccount.portfolio == self.portfolio)).all():
            if old.id not in seen:
                self.s.delete(old)
        self.s.commit()

        with_txs = {r for r in self.s.exec(select(CoinbaseTx.account_id).distinct()).all()}
        todo = [r for r in rows if self._needs_history(r, r.id in with_txs)]
        todo.sort(key=lambda r: (r.currency not in ASSETS and r.currency not in TRACKED_EXTRA, r.currency))
        self._updated = 0
        for n, row in enumerate(todo, 1):
            self.progress(f"Reading {row.currency} history ({n} of {len(todo)})")
            try:
                self._history(row)
            except CoinbaseApiError as exc:
                if self.portfolio == "primary":
                    raise
                # v2 may not serve wallets of non-default portfolios; balances above still count.
                log.warning("Coinbase %s: no history for %s (%s)", self.portfolio, row.currency, exc.status)
            row.tx_checked = utcnow()
            self.s.commit()
        return self._updated

    def _history(self, row: CoinbaseAccount) -> None:
        for page in self.client.pages(f"/v2/accounts/{row.id}/transactions"):
            known_done = 0
            for t in page:
                if not t.get("id"):
                    continue
                new = parse_tx(row.id, row.currency, t)
                new.portfolio = self.portfolio
                old = self.s.get(CoinbaseTx, new.id)
                if old is not None and old.status == new.status and old.order_id == new.order_id \
                        and old.portfolio == new.portfolio and not self.full:
                    known_done += 1
                    continue
                if old is not None:
                    self.s.delete(old)
                    self.s.flush()
                self.s.add(new)
                self._unify(new)
                self._updated += 1
            self.s.commit()
            self.progress(None, txs=self._updated)
            if page and known_done == len(page):
                break  # everything older is already stored

    def _unify(self, c: CoinbaseTx) -> None:
        """Mirror a completed transaction in a tracked coin into the unified Transaction table."""
        if c.currency not in ASSETS:
            return
        ext = f"cb:{c.id}"
        row = self.s.exec(select(Transaction).where(Transaction.source == Source.COINBASE,
                                                    Transaction.external_id == ext)).first()
        tx_type = unified_type(c) if c.status == "completed" else None
        if tx_type is None:
            if row is not None:
                self.s.delete(row)
            return
        amount = to_base(c.currency, _dec(c.amount))
        tx_hash = c.network_hash or ext
        clash = self.s.exec(select(Transaction).where(Transaction.source == Source.COINBASE,
                                                      Transaction.asset == c.currency,
                                                      Transaction.tx_hash == tx_hash)).first()
        if clash is not None and clash is not row:
            tx_hash = ext
        if row is None:
            row = Transaction(source=Source.COINBASE, asset=c.currency, tx_hash=tx_hash, external_id=ext,
                              timestamp_utc=c.created_at, tx_type=tx_type)
            self.s.add(row)
        usd = abs(c.native_usd) if c.native_usd is not None else None
        row.tx_hash, row.tx_type, row.timestamp_utc, row.amount_base = tx_hash, tx_type, c.created_at, amount
        row.fee_base = 0  # Coinbase reports sends net of the network fee; fees are noted, not deducted twice
        row.fiat_value_usd = usd
        row.usd_price = (c.fill_price if c.fill_price else (usd / float(abs(_dec(c.amount))) if usd else None))
        row.fee_usd = c.commission
        row.confirmed = True
        row.notes = " · ".join(x for x in (c.title, c.subtitle) if x) or None
        row.updated_at = utcnow()


def coinbase_holdings(s: Session, portfolios: set[str] | None = None) -> list[CoinbaseAccount]:
    rows = s.exec(select(CoinbaseAccount)).all()
    return [a for a in rows if _dec(a.balance) != 0 and (portfolios is None or a.portfolio in portfolios)]

"""One sync for every coin: Ledger account specs, per-asset engines, status and summaries.

UTXO coins (BTC, LTC) are scanned from account xpubs by app/services/utxo.py. Account-based coins
(ETH, SOL, XRP) are read by address through app/services/chains/*. A failure in one coin never
stops the others; the overall status becomes "partial" and the error is shown on that coin's card.
Without an internet connection the status is "offline" instead: nothing is asked, nothing counts as a failure, and
the scheduler syncs when the connection is back (app/services/online.py).

Account-based merge rules (per transaction hash, summed over all of our addresses on that chain):
  fee > 0:  delta < 0 -> TRANSFER_OUT   delta == 0 -> SELF_TRANSFER (2+ of ours) or FEE   delta > 0 -> TRANSFER_IN
  fee == 0: delta > 0 -> TRANSFER_IN    delta < 0 -> TRANSFER_OUT   delta == 0 -> SELF_TRANSFER when coins moved
            between two of ours (a token: its gas is on the ETH row), else ignored

The dollar stablecoins on the Ethereum accounts (USDT, USDC) are read by TokenSync, right after ETH.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from dataclasses import dataclass
from typing import Callable

from sqlmodel import Session, select

from app.assets import ASSETS, HELD, ORDER, STABLECOINS
from app.config import Settings, get_settings
from app.models import Source, SyncState, TokenBalance, Transaction, TxType, WalletAddress, utcnow
from app.services import online, region, utxo
from app.services.chains import eth, sol, xrp
from app.services.chains.base import InvalidAddress, Movement
from app.services.utxo import SCRIPTS, AccountKey, InvalidKeyError, kv_get, kv_set, upsert_tx

log = logging.getLogger(__name__)
_sync_lock = threading.Lock()

LEDGER_CURRENCIES = {"bitcoin": "BTC", "litecoin": "LTC", "ethereum": "ETH", "solana": "SOL", "ripple": "XRP"}
LEDGER_MODES = {"": "p2pkh", "segwit": "p2sh-p2wpkh", "native_segwit": "p2wpkh", "taproot": "p2tr"}
SCRIPT_ALIASES = {**LEDGER_MODES, "legacy": "p2pkh", **{k: k for k in SCRIPTS}}
VALIDATORS = {"ETH": eth.validate, "SOL": sol.validate, "XRP": xrp.validate}


class InvalidAccount(ValueError):
    """Bad key or address. Messages never contain the key."""


def sync_in_progress() -> bool:
    return _sync_lock.locked()


# ---------------------------------------------------------------------------
# Account specs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KeySpec:
    key: str  # xpub for BTC/LTC, address for ETH/SOL/XRP
    script_type: str | None = None  # BTC/LTC only; None = auto-detect
    asset: str = "BTC"


def infer_asset(key: str) -> str | None:
    k = key.strip()
    if k.startswith("0x"):
        return "ETH"
    if k[:4] in ("Ltub", "Mtub", "Ltpv", "Mtpv"):
        return "LTC"
    if k[:4] in ("xpub", "ypub", "zpub", "tpub", "xprv", "yprv", "zprv"):
        return "BTC"  # private keys are rejected with a clear message by the key parser
    if k.startswith("r"):
        try:
            xrp.validate(k)
            return "XRP"
        except InvalidAddress:
            pass
    try:
        sol.validate(k)
        return "SOL"
    except InvalidAddress:
        return None


def parse_key_specs(raw: str, default_script: str = "auto", asset: str | None = None) -> list[KeySpec]:
    """One or more entries separated by commas, spaces or newlines. Each entry can be:
      - a bare key or address:   xpub6...  /  0xabc...  /  r...  /  (Solana address)
      - a key with a type:       xpub6...:p2pkh   (or :legacy / :segwit / :native_segwit / :taproot)
      - a Ledger Live account id js:2:bitcoin:xpub6...:native_segwit  (empty suffix = Legacy),
                                 js:2:ethereum:0x...:  js:2:solana:...  js:2:ripple:r...:
    `asset` forces the coin; otherwise it comes from the Ledger id or the key's shape."""
    specs: list[KeySpec] = []
    for item in re.split(r"[\s,]+", raw.strip()):
        if not item:
            continue
        script_type: str | None = None
        item_asset = asset
        if item.startswith("js:"):
            parts = item.split(":")
            if len(parts) < 4:
                raise InvalidAccount("Unrecognised Ledger Live account id")
            currency, key = parts[2], parts[3]
            if currency not in LEDGER_CURRENCIES:
                raise InvalidAccount(f"Ledger {currency} accounts aren't supported yet")
            id_asset = LEDGER_CURRENCIES[currency]
            if item_asset and item_asset != id_asset:
                raise InvalidAccount(f"That is a {ASSETS[id_asset].name} account, not {ASSETS[item_asset].name}")
            item_asset = id_asset
            mode = parts[4] if len(parts) > 4 else ""
            if ASSETS[item_asset].kind == "xpub":
                if mode not in LEDGER_MODES:
                    raise InvalidAccount(f"Unsupported Ledger account mode {mode!r}")
                script_type = LEDGER_MODES[mode]
        elif ":" in item and not item.startswith("0x"):
            key, suffix = item.split(":", 1)
            if suffix.lower() not in SCRIPT_ALIASES:
                raise InvalidAccount(f"Unknown account type {suffix!r}")
            script_type = SCRIPT_ALIASES[suffix.lower()]
        else:
            key = item
        item_asset = item_asset or infer_asset(key)
        if item_asset is None:
            raise InvalidAccount("Couldn't tell which coin that is. Pick the coin and try again")
        if ASSETS[item_asset].kind == "xpub":
            if script_type is None and default_script != "auto":
                script_type = default_script
        else:
            script_type = None
        specs.append(KeySpec(key, script_type, item_asset))
    return specs


def account_id(spec: KeySpec) -> str:
    """Stable, non-reversible id. For BTC it equals the id earlier versions used."""
    if ASSETS[spec.asset].kind == "xpub":
        return AccountKey.from_string(spec.key, spec.script_type or "p2wpkh", spec.asset).fingerprint
    return hashlib.sha256(f"{spec.asset}:{normalize_address(spec)}".encode()).hexdigest()[:16]


def normalize_address(spec: KeySpec) -> str:
    try:
        return VALIDATORS[spec.asset](spec.key)
    except InvalidAddress as exc:
        raise InvalidAccount(str(exc)) from exc


def validate_spec(spec: KeySpec) -> KeySpec:
    """Raise InvalidAccount for a bad key/address; returns the normalised spec."""
    if spec.asset not in ASSETS:
        raise InvalidAccount("Unsupported coin")
    if ASSETS[spec.asset].kind == "xpub":
        try:
            AccountKey.from_string(spec.key, spec.script_type or "p2wpkh", spec.asset)
        except InvalidKeyError as exc:
            raise InvalidAccount(str(exc)) from exc
        return spec
    return KeySpec(normalize_address(spec), None, spec.asset)


# ---------------------------------------------------------------------------
# Account-based chains
# ---------------------------------------------------------------------------


def merge(moves: list[Movement]) -> tuple[TxType, int, int, str | None] | None:
    """Combine one transaction's effect on each of our addresses into one row."""
    delta = sum(m.delta for m in moves)
    fee = sum(m.fee_paid for m in moves)
    note = next((m.note for m in moves if m.note), None)
    if fee > 0:
        if delta < 0:
            return TxType.TRANSFER_OUT, -delta, fee, note
        if delta > 0:
            return TxType.TRANSFER_IN, delta, fee, note
        if len(moves) > 1:
            moved = sum(m.delta for m in moves if m.delta > 0)
            return TxType.SELF_TRANSFER, moved, fee, note or "Between your own accounts"
        return TxType.FEE, 0, fee, note or "Network fee only (no coins moved)"
    if delta > 0:
        return TxType.TRANSFER_IN, delta, 0, note
    if delta < 0:
        return TxType.TRANSFER_OUT, -delta, 0, note
    moved = sum(m.delta for m in moves if m.delta > 0)
    return (TxType.SELF_TRANSFER, moved, 0, note or "Between your own accounts") if moved else None


class AddressSync:
    """Syncs all addresses of one account-based asset (ETH, SOL or XRP)."""

    def __init__(self, session: Session, asset: str, specs: list[KeySpec], client, prices,
                 progress: Callable[..., None], full_scan: bool = False) -> None:
        self.s, self.asset, self.client, self.prices, self.progress = session, asset, client, prices, progress
        self.full_scan = full_scan
        self.accounts = [(account_id(sp), normalize_address(sp)) for sp in specs]

    def _check_signature(self) -> None:
        signature = ",".join(sorted(a for a, _ in self.accounts))
        # Rows saved before the app recorded which account each one touched are re-read once (taxes by owner).
        unmatched = len(self.accounts) > 1 and self.s.exec(select(Transaction).where(
            Transaction.source == Source.LEDGER, Transaction.asset == self.asset,
            Transaction.accounts == None)).first() is not None  # noqa: E711
        if kv_get(self.s, f"accounts:{self.asset}") == signature and not self.full_scan and not unmatched:
            return
        keep = {a for a, _ in self.accounts}
        for row in self.s.exec(select(WalletAddress).where(WalletAddress.asset == self.asset)).all():
            kv_set(self.s, f"cursor:{row.account}", "[]")
            if row.account not in keep:
                self.s.delete(row)
        for t in self.s.exec(select(Transaction).where(Transaction.source == Source.LEDGER,
                                                       Transaction.asset == self.asset)).all():
            self.s.delete(t)
        kv_set(self.s, f"accounts:{self.asset}", signature)
        self.s.commit()

    def run(self) -> int:
        self._check_signature()
        name = ASSETS[self.asset].name
        by_hash: dict[str, list[Movement]] = {}
        per_acct: dict[str, dict[str, int]] = {}
        cursors: dict[str, list[str]] = {}
        gaps: list[str] = []  # balances that changed while only the balance could be read
        for n, (acct_id, address) in enumerate(self.accounts, 1):
            self.progress(f"Reading account {n} of {len(self.accounts)}")
            known = set(json.loads(kv_get(self.s, f"cursor:{acct_id}") or "[]"))
            res = self.client.fetch(address, known, progress=lambda m: self.progress(m))
            row = self.s.exec(select(WalletAddress).where(WalletAddress.account == acct_id)).first()
            if row is None:
                row = WalletAddress(address=address, asset=self.asset, account=acct_id, script_type="account",
                                    chain=0, index=0)
                self.s.add(row)
            if not res.history and (row.funded_sat - row.spent_sat != res.balance or (res.balance and not known)):
                gaps.append(res.history_error or "Only the balance could be read")
            row.funded_sat, row.spent_sat, row.last_checked = res.balance, 0, utcnow()
            row.tx_count = row.synced_tx_count = row.tx_count + len(res.movements)
            self.progress(None, addresses=1)
            for m in res.movements:
                by_hash.setdefault(m.hash, []).append(m)
                d = per_acct.setdefault(m.hash, {})
                d[acct_id] = d.get(acct_id, 0) + m.delta - m.fee_paid
            cursors[acct_id] = res.cursors or sorted(known)

        saved = 0
        for n, (h, moves) in enumerate(by_hash.items(), 1):
            merged = merge(moves)
            if merged is None:
                continue
            tx_type, amount, fee, note = merged
            first = moves[0]
            upsert_tx(self.s, self.prices, self.asset, h, first.timestamp, tx_type, amount, fee, note,
                      all(m.confirmed for m in moves), first.block, accounts=json.dumps(per_acct[h], sort_keys=True))
            saved += 1
            if n % 25 == 0:
                self.progress(f"Saving {name} transactions", txs=saved)
                self.s.commit()
        # Cursors are saved only after the transactions, so an interrupted sync re-reads them.
        for acct_id, cur in cursors.items():
            kv_set(self.s, f"cursor:{acct_id}", json.dumps(cur))
        self.s.commit()
        self.progress(None, txs=saved)
        if gaps:
            # The new balances are saved; the coin still shows as failed until its transactions load.
            raise HistoryGap(f"{ASSETS[self.asset].name} balance changed but its transactions couldn't be read: {gaps[0]}")
        return saved


class HistoryGap(RuntimeError):
    """A balance was updated without the transactions behind it."""


class TokenSync:
    """One dollar stablecoin (USDT or USDC) on all of the Ethereum accounts: balances in TokenBalance, transfers as
    Transaction rows of that token. An account that never held it gets no row, so nothing shows up for it."""

    def __init__(self, session: Session, asset: str, specs: list[KeySpec], client, prices,
                 progress: Callable[..., None], full_scan: bool = False) -> None:
        self.s, self.asset, self.client, self.prices, self.progress = session, asset, client, prices, progress
        self.full_scan = full_scan
        self.accounts = [(account_id(sp), normalize_address(sp)) for sp in specs]

    def _cursor(self, acct_id: str) -> str:
        return f"cursor:{acct_id}:{self.asset}"

    def _check_signature(self) -> None:
        """An Ethereum account was added or removed (or a full scan was asked for): read every transfer again, since
        one row covers all of your accounts. Balances stay up to date and are only dropped with their account."""
        signature = ",".join(sorted(a for a, _ in self.accounts))
        if kv_get(self.s, f"accounts:{self.asset}") == signature and not self.full_scan:
            return
        _purge_token(self.s, self.asset, keep={a for a, _ in self.accounts})
        for acct_id, _ in self.accounts:
            kv_set(self.s, self._cursor(acct_id), "[]")
        kv_set(self.s, f"accounts:{self.asset}", signature)
        self.s.commit()

    def run(self) -> int:
        self._check_signature()
        contract = STABLECOINS[self.asset].contract
        by_hash: dict[str, list[Movement]] = {}
        per_acct: dict[str, dict[str, int]] = {}
        cursors: dict[str, list[str]] = {}
        gap = incomplete = None
        for acct_id, address in self.accounts:
            known = set(json.loads(kv_get(self.s, self._cursor(acct_id)) or "[]"))
            res = self.client.fetch_token(address, contract, known, progress=lambda m: self.progress(m))
            row = self.s.exec(select(TokenBalance).where(TokenBalance.account == acct_id,
                                                         TokenBalance.asset == self.asset)).first()
            if not res.history:
                incomplete = res.history_error or "Only the balance could be read"
                if (row.balance if row else 0) != res.balance or (res.balance and not known):
                    gap = incomplete
            if row is None and (res.balance or res.movements):
                row = TokenBalance(account=acct_id, asset=self.asset)
                self.s.add(row)
            if row is not None:
                row.balance, row.last_checked = res.balance, utcnow()
            for m in res.movements:
                by_hash.setdefault(m.hash, []).append(m)
                per_acct.setdefault(m.hash, {})[acct_id] = m.delta
            cursors[acct_id] = res.cursors or sorted(known)
        saved = 0
        if incomplete is None:
            # Only with every account's transfers in hand: a transfer between two of them is one row, and half of
            # it would read as money coming in or going out.
            for h, moves in by_hash.items():
                merged = merge(moves)
                if merged is None:
                    continue
                tx_type, amount, fee, note = merged
                upsert_tx(self.s, self.prices, self.asset, h, moves[0].timestamp, tx_type, amount, fee, note,
                          True, moves[0].block, accounts=json.dumps(per_acct[h], sort_keys=True))
                saved += 1
            for acct_id, cur in cursors.items():
                kv_set(self.s, self._cursor(acct_id), json.dumps(cur))
        self.s.commit()
        if gap:
            raise HistoryGap(f"{STABLECOINS[self.asset].name} balance changed but its transactions couldn't be read: {gap}")
        return saved


def _purge_token(s: Session, asset: str, keep: set[str] = frozenset()) -> None:
    """Remove a stablecoin's Ledger transactions, and its balances except those of the accounts in `keep`."""
    for b in s.exec(select(TokenBalance).where(TokenBalance.asset == asset)).all():
        if b.account not in keep:
            s.delete(b)
    for t in s.exec(select(Transaction).where(Transaction.source == Source.LEDGER, Transaction.asset == asset)).all():
        s.delete(t)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def default_client(s: Session, asset: str, settings: Settings):
    from app.services.accounts import indexer_urls
    from app.services.esplora import EsploraClient

    if asset == "BTC":
        return EsploraClient(*indexer_urls(s, settings))
    if asset == "LTC":
        return EsploraClient(*utxo.INDEXERS["LTC"])
    if asset == "ETH":
        from app.services.accounts import blockscout_key

        return eth.EthClient(api_key=blockscout_key())
    return {"SOL": sol.SolClient, "XRP": xrp.XrpClient}[asset]()


def _purge_asset(s: Session, asset: str) -> None:
    """Remove derived data of a coin that no longer has any account."""
    if asset == "ETH":
        for code in STABLECOINS:
            if kv_get(s, f"accounts:{code}"):
                _purge_token(s, code)
                kv_set(s, f"accounts:{code}", "")
        s.commit()
    rows = s.exec(select(WalletAddress).where(WalletAddress.asset == asset)).all()
    txs = s.exec(select(Transaction).where(Transaction.source == Source.LEDGER, Transaction.asset == asset)).all()
    if not rows and not txs and kv_get(s, f"accounts:{asset}") is None:
        return
    for r in rows:
        s.delete(r)
    for t in txs:
        s.delete(t)
    kv_set(s, f"accounts:{asset}", "")
    s.commit()


def _purge_coinbase(s: Session) -> None:
    """The Coinbase key was removed: drop its mirrored data."""
    from app.models import CoinbaseAccount, CoinbaseTx

    rows = (s.exec(select(CoinbaseAccount)).all() + s.exec(select(CoinbaseTx)).all()
            + s.exec(select(Transaction).where(Transaction.source == Source.COINBASE)).all())
    for r in rows:
        s.delete(r)
    if rows:
        s.commit()


def _purge_portfolio(s: Session, portfolio: str) -> None:
    """A portfolio's View key was removed: drop that portfolio's mirrored data only."""
    from app.models import CoinbaseAccount, CoinbaseTx

    txs = s.exec(select(CoinbaseTx).where(CoinbaseTx.portfolio == portfolio)).all()
    ext = [f"cb:{t.id}" for t in txs]
    rows = (s.exec(select(CoinbaseAccount).where(CoinbaseAccount.portfolio == portfolio)).all() + txs
            + (s.exec(select(Transaction).where(Transaction.source == Source.COINBASE,
                                                Transaction.external_id.in_(ext))).all() if ext else []))
    for r in rows:
        s.delete(r)
    if rows:
        s.commit()


def _copilot_enabled(s: Session) -> bool:
    return kv_get(s, "copilot_enabled") == "1"


ALERT_AFTER = 3  # failed syncs in a row before the dashboard says so out loud
STREAKS = "sync_fail_streaks"  # JSON {code: {"count", "since", "error"}}; "SYNC" = the whole sync failed


def _record_streaks(s: Session, errors: dict[str, str], whole: str | None) -> None:
    """Count failed syncs in a row per source (a coin, COINBASE, COPILOT, WORKBOOK, or SYNC for the whole run).
    A source that syncs without an error starts again from zero."""
    try:
        old = json.loads(kv_get(s, STREAKS) or "{}")
    except ValueError:
        old = {}
    now = utcnow().isoformat()
    failed = dict(errors)
    if whole:
        failed["SYNC"] = whole
    out = {}
    for code, err in failed.items():
        prev = old.get(code) or {}
        out[code] = {"count": int(prev.get("count", 0)) + 1, "since": prev.get("since") or now,
                     "error": str(err)[:200]}
    kv_set(s, STREAKS, json.dumps(out))


def failure_alerts(s: Session) -> list[dict]:
    """Sources that failed ALERT_AFTER syncs in a row or more: {code, name, count, since, error}, worst first."""
    try:
        streaks = json.loads(kv_get(s, STREAKS) or "{}")
    except ValueError:
        return []
    names = {"COINBASE": "Coinbase", "COPILOT": "Copilot Money", "WORKBOOK": "The Excel workbook", "PLAID": "Plaid",
             "SYNC": "Sync"}
    out = []
    for code, v in streaks.items():
        if (code == "COINBASE" and not region.has("coinbase")) or (code == "COPILOT" and not region.has("copilot")):
            continue  # from before you changed your country
        if int(v.get("count", 0)) >= ALERT_AFTER:
            name = names.get(code) or (HELD[code].name if code in HELD else code)
            out.append({"code": code, "name": name, "count": int(v["count"]), "since": v.get("since"),
                        "error": v.get("error") or ""})
    return sorted(out, key=lambda a: -a["count"])


def _clear_recovered(s: Session, errors: dict[str, str], done: list[str]) -> dict[str, str]:
    """After a sync cut short by a lost connection: errors and streaks from before stay as they were, except for the
    sources that did sync. Nothing is added to a streak, since being offline is nobody's failure."""
    try:
        streaks = json.loads(kv_get(s, STREAKS) or "{}")
    except ValueError:
        streaks = {}
    kv_set(s, STREAKS, json.dumps({k: v for k, v in streaks.items() if k not in done}))
    return {**{k: v for k, v in sync_errors(s).items() if k not in done}, **errors}


def _online_urls(s: Session, settings: Settings, specs: list[KeySpec]) -> list[str]:
    """Where this sync is about to go, one address per coin, plus where the prices come from. Your own node counts,
    so it still syncs when it's the only thing that answers."""
    from app.services.accounts import indexer_urls

    urls = list(online.PUBLIC)
    first = {"LTC": utxo.INDEXERS["LTC"][0], "ETH": eth.RPC_BASES[0], "SOL": sol.RPC[0], "XRP": xrp.SERVERS[0]}
    for asset in {sp.asset for sp in specs}:
        urls.append(indexer_urls(s, settings)[0] if asset == "BTC" else first[asset])
    return urls


def sync_errors(s: Session) -> dict[str, str]:
    try:
        return json.loads(kv_get(s, "sync_errors") or "{}")
    except ValueError:
        return {}


def run_sync(s: Session, settings: Settings | None = None, *, clients: dict | None = None, prices=None,
             full_scan: bool = False, specs: list[KeySpec] | None = None,
             is_online: Callable[[], bool] | None = None) -> SyncState:
    """Sync every configured account. Never raises; the outcome is in the returned SyncState. `is_online` is for tests;
    a sync with fake clients doesn't check the connection."""
    from app.services.accounts import stored_accounts
    from app.services.prices import PriceService

    settings = settings or get_settings()
    if not _sync_lock.acquire(blocking=False):
        return s.get(SyncState, Source.LEDGER) or SyncState(source=Source.LEDGER)
    st = s.get(SyncState, Source.LEDGER) or SyncState(source=Source.LEDGER)
    s.add(st)
    errors: dict[str, str] = {}
    done: list[str] = []
    whole: str | None = None  # the whole sync failed (not one source)
    offline = False  # no connection: what's on the internet is skipped, and the sync runs again later

    def failed(code: str, why: str) -> None:
        """Note a source's error, unless the connection is gone: then it isn't the source's fault."""
        nonlocal offline
        offline = offline or not is_online()
        if not offline:
            errors[code] = why

    try:
        if specs is None:
            specs = [KeySpec(a.key, a.script_type, a.asset) for a in stored_accounts(settings)]
        prices = prices or PriceService()
        if is_online is None:
            urls = [] if clients else _online_urls(s, settings, specs)
            is_online = (lambda: True) if clients else (lambda: online.check(urls))
        clients = clients or {}
        by_asset = {a: [sp for sp in specs if sp.asset == a] for a in ORDER}
        st.status, st.message = "running", "Starting"
        st.last_started, st.addresses_scanned, st.tx_found = utcnow(), 0, 0
        s.commit()
        log.info("Sync started: %s", ", ".join(f"{a}×{len(v)}" for a, v in by_asset.items() if v) or "no accounts")
        offline = not is_online()

        for asset in ORDER:
            asset_specs = by_asset[asset]
            if not asset_specs:
                _purge_asset(s, asset)
                continue
            if offline:
                continue
            name = ASSETS[asset].name
            base_txs = st.tx_found

            def progress(msg: str | None, addresses: int = 0, txs: int | None = None, _name=name, _base=base_txs):
                if msg:
                    st.message = f"{_name}: {msg}"
                st.addresses_scanned += addresses
                if txs is not None:
                    st.tx_found = _base + txs
                s.commit()

            client = None
            try:
                client = clients.get(asset) or default_client(s, asset, settings)
                if ASSETS[asset].kind == "xpub":
                    engine = utxo.UtxoSync(s, asset, asset_specs, client, prices, progress,
                                           gap=settings.GAP_LIMIT, full_scan=full_scan)
                else:
                    engine = AddressSync(s, asset, asset_specs, client, prices, progress, full_scan=full_scan)
                n = engine.run()
                st.tx_found = base_txs + n
                done.append(asset)
                log.info("%s synced: %d transaction(s) updated", asset, n)
            except Exception as exc:
                log.exception("%s sync failed", asset)
                s.rollback()
                st = s.get(SyncState, Source.LEDGER) or st
                failed(asset, online.reason(exc))
            # The dollar stablecoins on the Ethereum accounts. Each is on its own, like a coin: one failing is
            # reported under its name and stops nothing else.
            for code in STABLECOINS if asset == "ETH" and hasattr(client, "fetch_token") else ():
                if offline:
                    break
                try:
                    n = TokenSync(s, code, asset_specs, client, prices, progress, full_scan=full_scan).run()
                    st.tx_found += n
                    if n:
                        log.info("%s synced: %d transaction(s) updated", code, n)
                except Exception as exc:
                    log.exception("%s sync failed", code)
                    s.rollback()
                    st = s.get(SyncState, Source.LEDGER) or st
                    failed(code, online.reason(exc))

        # Coinbase (read-only), when a key is saved
        from app.services.accounts import coinbase_credentials

        cb_shown = region.has("coinbase")
        creds = coinbase_credentials(settings) if cb_shown and "COINBASE" not in clients else None
        if not cb_shown:
            pass  # switched off in your country, not removed: the data already here stays for switching back
        elif offline and (creds or "COINBASE" in clients):
            pass
        elif creds or "COINBASE" in clients:
            from app.services.coinbase import CoinbaseClient, CoinbaseSync

            base_txs = st.tx_found

            def cb_progress(msg: str | None, addresses: int = 0, txs: int | None = None, _base=base_txs):
                if msg:
                    st.message = f"Coinbase: {msg}"
                if txs is not None:
                    st.tx_found = _base + txs
                s.commit()

            try:
                from app.services.accounts import PORTFOLIOS, view_credentials
                from app.services.coinbase import v3_accounts

                client = clients.get("COINBASE") or CoinbaseClient(*creds)
                # Other portfolios with a View key: Personal (same login as Primary) and a separate Business login.
                others: dict[str, CoinbaseClient] = {}
                for slot in PORTFOLIOS:
                    if slot == "primary":
                        continue
                    name = f"COINBASE_{slot.upper()}"
                    o_creds = view_credentials(slot) if name not in clients else None
                    o_client = clients.get(name) or (CoinbaseClient(*o_creds) if o_creds else None)
                    if o_client is not None:
                        others[slot] = o_client
                only_ids = None
                if any(PORTFOLIOS[p]["login"] == "main" for p in others):
                    # Keep the Personal portfolio's wallets out of Primary (Primary's key sees only its own).
                    only_ids = {a["uuid"] for a in v3_accounts(client) if a.get("uuid")}
                n = CoinbaseSync(s, client, cb_progress, full=full_scan, only_ids=only_ids).run()
                for slot in PORTFOLIOS:
                    if slot == "primary":
                        continue
                    if slot in others:
                        n += CoinbaseSync(s, others[slot], cb_progress, full=full_scan, portfolio=slot).run()
                    else:
                        _purge_portfolio(s, slot)
                if "personal" in others:
                    from app.services.moves import match_legs

                    match_legs(s)
                st.tx_found = base_txs + n
                done.append("COINBASE")
                log.info("Coinbase synced: %d transaction(s) updated", n)
            except Exception as exc:
                log.error("Coinbase sync failed: %s", type(exc).__name__)
                log.debug("Coinbase sync failure detail", exc_info=True)
                s.rollback()
                st = s.get(SyncState, Source.LEDGER) or st
                failed("COINBASE", online.reason(exc))
        else:
            _purge_coinbase(s)

        # Copilot Money plugin (read-only, from the Copilot Mac app's local data), only when the plugin
        # is on in Settings → Plugins. Its Coinbase account and crypto wallets are excluded.
        from app import plugins

        if not offline and plugins.is_on(s, "copilot_money") and ("COPILOT" in clients or _copilot_enabled(s)):
            from app.plugins.copilot_money import service as copilot

            def cp_progress(msg: str | None):
                if msg:
                    st.message = f"Copilot: {msg}"
                s.commit()

            try:
                cps = copilot.CopilotSync(s, clients.get("COPILOT"), cp_progress)
                n = cps.run()
                done.append("COPILOT")
                log.info("Copilot synced: %d account(s)", n)
                if cps.errors:  # the balances were saved; the transactions or the history backfill weren't
                    errors["COPILOT"] = "; ".join(cps.errors.values())[:200]
                    st = s.get(SyncState, Source.LEDGER) or st
            except Exception as exc:
                log.error("Copilot sync failed: %s: %s", type(exc).__name__, exc)
                s.rollback()
                st = s.get(SyncState, Source.LEDGER) or st
                errors["COPILOT"] = (str(exc) or type(exc).__name__)[:200]

        # Plaid plugin (your own Plaid keys): every linked bank login, at most every few hours unless forced from
        # its card. One login failing is reported and leaves the others alone.
        if not offline and plugins.is_on(s, "plaid"):
            from app.plugins.plaid import service as plaid

            def pl_progress(name: str):
                st.message = f"Plaid: {name}"
                s.commit()

            try:
                pr = plaid.sync_all(s, progress=pl_progress)
                if pr is not None:
                    if pr["errors"]:
                        failed("PLAID", "; ".join(f"{k}: {v}" for k, v in pr["errors"].items())[:200])
                    if pr["items"]:
                        done.append("PLAID")
                st = s.get(SyncState, Source.LEDGER) or st
            except Exception as exc:
                log.error("Plaid sync failed: %s", type(exc).__name__)
                s.rollback()
                st = s.get(SyncState, Source.LEDGER) or st
                failed("PLAID", online.reason(exc))

        # The Excel workbook linked on the Accounts page, if any: read again when the file has changed. A file
        # that can't be read (open in Excel, moved) is reported like any other source and leaves its rows alone.
        try:
            from app.services import workbook

            st.message = "Excel workbook: reading"
            s.commit()
            wb = workbook.sync_linked(s)
            if wb is not None and not wb.get("ok"):
                errors["WORKBOOK"] = (wb.get("error") or "couldn't be read")[:200]
            elif wb is not None:
                done.append("WORKBOOK")
            st = s.get(SyncState, Source.LEDGER) or st
        except Exception as exc:
            log.error("Workbook sync failed: %s", type(exc).__name__)
            log.debug("Workbook sync failure detail", exc_info=True)
            s.rollback()
            st = s.get(SyncState, Source.LEDGER) or st
            errors["WORKBOOK"] = "The linked workbook couldn't be read"

        # Properties: adopt Copilot real-estate accounts. RentCast is NOT called here: it has its own
        # monthly cap, so it runs on its own schedule (scheduler.run_property_refresh).
        from app.services import properties

        try:
            properties.adopt_copilot_properties(s)
        except Exception as exc:
            log.error("Property refresh failed: %s: %s", type(exc).__name__, exc)
            s.rollback()
            st = s.get(SyncState, Source.LEDGER) or st

        def _name(code: str) -> str:
            return {"COINBASE": "Coinbase", "COPILOT": "Copilot", "WORKBOOK": "Excel workbook",
                    "PLAID": "Plaid"}.get(code) or HELD[code].name

        if offline:
            log.info("No internet connection: the sync runs again when it's back")
            st.status, st.message = "offline", online.MESSAGE
        elif errors and not done:
            st.status = "error"
            st.message = "; ".join(f"{_name(a)}: {e}" for a, e in errors.items())[:300]
        elif errors:
            st.status = "partial"
            # Short label in the sync line; the hover shows each reason (the template's title is st.message).
            st.message = ("Couldn't sync " + "; ".join(f"{_name(a)}: {e}" for a, e in errors.items()))[:300]
            st.last_success = utcnow()
        else:
            st.status, st.message = "ok", f"Synced {st.tx_found} updated transaction(s)"
            st.last_success = utcnow()
    except Exception as exc:  # e.g. Keychain unreadable: show it, never the key
        log.exception("Sync failed")
        s.rollback()
        st = s.get(SyncState, Source.LEDGER) or SyncState(source=Source.LEDGER)
        s.add(st)
        st.status, st.message = "error", (str(exc) or type(exc).__name__)[:300]
        whole = st.message
    finally:
        try:
            if offline and not whole:
                kv_set(s, "sync_errors", json.dumps(_clear_recovered(s, errors, done)))
            else:
                kv_set(s, "sync_errors", json.dumps(errors))
                _record_streaks(s, errors, whole)
            st.last_finished = utcnow()
            s.commit()
        except Exception:
            log.exception("Could not save final sync state")
        _sync_lock.release()
    return st


# ---------------------------------------------------------------------------
# Read models for the UI (no keys)
# ---------------------------------------------------------------------------


def ledger_accounts(s: Session) -> list[dict]:
    """Per-account summary: coin, type, first receive address, balance in base units."""
    out: dict[str, dict] = {}
    for a in s.exec(select(WalletAddress)).all():
        if a.script_type == "account":
            account_type = "Address"
        else:
            account_type = SCRIPTS.get(a.script_type, (None, None, None))[2]
        d = out.setdefault(a.account, {"account": a.account, "asset": a.asset, "script_type": a.script_type,
                                       "account_type": account_type, "first_address": None, "base": 0})
        d["base"] += a.funded_sat - a.spent_sat
        if a.chain == 0 and a.index == 0:
            d["first_address"] = a.address
    return sorted(out.values(), key=lambda d: (ORDER.index(d["asset"]) if d["asset"] in ORDER else 99, -d["base"]))


def token_accounts(s: Session) -> list[dict]:
    """The dollar stablecoins on the Ledger Ethereum accounts, one entry per account and token, in the shape of
    ledger_accounts(). `account` is the Ethereum account's own id: the token shares its label and its owner."""
    addresses = {a.account: a.address for a in s.exec(select(WalletAddress).where(WalletAddress.asset == "ETH")).all()}
    rows = s.exec(select(TokenBalance)).all()
    return sorted(({"account": b.account, "asset": b.asset, "script_type": "account", "account_type": "Address",
                    "first_address": addresses.get(b.account), "base": b.balance}
                   for b in rows if b.asset in STABLECOINS), key=lambda d: (d["asset"], -d["base"]))


def balances(s: Session) -> dict[str, int]:
    """Authoritative balances per coin, in base units, from the indexers."""
    out: dict[str, int] = {}
    for a in s.exec(select(WalletAddress)).all():
        out[a.asset] = out.get(a.asset, 0) + a.funded_sat - a.spent_sat
    return out

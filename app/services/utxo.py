"""UTXO chains (Bitcoin, Litecoin) from Ledger account keys: read-only xpub scanning.

Key handling
------------
Ledger Live exports each account's *account-level* key (e.g. m/84'/0'/0') and often labels it
with the generic `xpub` version bytes whatever the account type (Litecoin keys may also show as
Ltub/Mtub). The key material is identical; only the 4-byte version prefix differs. We therefore:
  1. base58check-decode the string and accept any known public version (xpub/ypub/zpub, Ltub/Mtub),
  2. re-encode it with the plain xpub version so the BIP32 library parses it,
  3. require depth == 3 (an account-level key), and
  4. take the account type from the user, the Ledger account id, or auto-detection: the first
     receive addresses of each type are probed and the one with history wins.
Addresses are the non-hardened children <account>/{0|1}/i. Only public keys are ever involved.

Scanning
--------
Each chain (0 = receive, 1 = change) is walked until GAP_LIMIT consecutive addresses have never
been used. Address stats are cheap; full history is fetched only for addresses whose confirmed
count changed since their history was last *saved*, so syncs are incremental and an interrupted
sync never leaves an address marked done without its transactions. Used, emptied addresses are
re-checked once a day.

Classification
--------------
Every transaction is evaluated across *all* its inputs and outputs against the full set of our
addresses on that chain (all accounts), so change is netted out and moves between your own
accounts are self-transfers:
  - our_in == 0                     -> TRANSFER_IN   amount = our_out
  - all inputs ours, ext_out == 0   -> SELF_TRANSFER amount = our_out (moved), fee = tx fee
  - all inputs ours, ext_out > 0    -> TRANSFER_OUT  amount = ext_out, fee = tx fee
  - mixed inputs (coinjoin/payjoin) -> net in or out, fee not attributed, flagged in notes
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from embit import base58, bip32, script
from embit.networks import NETWORKS
from sqlmodel import Session, select

from app.assets import ASSETS
from app.models import Setting, Source, Transaction, TxType, WalletAddress, utcnow
from app.services.esplora import EsploraClient

log = logging.getLogger(__name__)

BTC_NET = NETWORKS["main"]
LTC_NET = {**BTC_NET, "name": "Litecoin", "p2pkh": b"\x30", "p2sh": b"\x32", "bech32": "ltc"}
NETS = {"BTC": BTC_NET, "LTC": LTC_NET}

# Account types: output script, BIP purpose, label
SCRIPTS = {
    "p2wpkh": (lambda pub: script.p2wpkh(pub), "84'", "Native SegWit"),
    "p2tr": (lambda pub: script.p2tr(pub), "86'", "Taproot"),
    "p2sh-p2wpkh": (lambda pub: script.p2sh(script.p2wpkh(pub)), "49'", "SegWit"),
    "p2pkh": (lambda pub: script.p2pkh(pub), "44'", "Legacy"),
}
PREFIXES = {
    "BTC": {"p2wpkh": "bc1q", "p2tr": "bc1p", "p2sh-p2wpkh": "3", "p2pkh": "1"},
    "LTC": {"p2wpkh": "ltc1q", "p2sh-p2wpkh": "M", "p2pkh": "L"},
}
DETECT_ORDER = {"BTC": ("p2wpkh", "p2tr", "p2sh-p2wpkh", "p2pkh"), "LTC": ("p2wpkh", "p2sh-p2wpkh", "p2pkh")}

_PUBLIC = {BTC_NET["xpub"], BTC_NET["ypub"], BTC_NET["zpub"],
           bytes.fromhex("019da462"), bytes.fromhex("01b26ef6")}  # Ltub, Mtub
_PRIVATE = {BTC_NET["xprv"], BTC_NET["yprv"], BTC_NET["zprv"],
            bytes.fromhex("019d9cfe"), bytes.fromhex("01b26792")}  # Ltpv, Mtpv
RECEIVE, CHANGE = 0, 1
DORMANT_RECHECK = timedelta(hours=24)
UNUSED_AHEAD = 3  # never-used addresses looked up every time, per chain, while the indexer allows few requests


class InvalidKeyError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Key parsing & derivation
# ---------------------------------------------------------------------------


def parse_account_key(key_str: str) -> bip32.HDKey:
    """Parse an account-level extended public key, normalising the version bytes."""
    try:
        raw = base58.decode_check(key_str.strip())
    except Exception as exc:
        raise InvalidKeyError("Not a valid extended public key (xpub)") from exc
    if len(raw) != 78:
        raise InvalidKeyError("Extended key has the wrong length")
    version = raw[:4]
    if version in _PRIVATE:
        raise InvalidKeyError("That is a PRIVATE key. Never use it here; export the xpub instead")
    if version not in _PUBLIC:
        raise InvalidKeyError("Unsupported key type (expected a mainnet xpub, ypub, zpub, Ltub or Mtub)")
    hd = bip32.HDKey.parse(BTC_NET["xpub"] + raw[4:])
    if hd.is_private:
        raise InvalidKeyError("Private keys are not accepted")
    if hd.depth != 3:
        raise InvalidKeyError(f"Expected an account-level key (depth 3), got depth {hd.depth}")
    return hd


@dataclass(frozen=True)
class AccountKey:
    hd: bip32.HDKey
    script_type: str = "p2wpkh"
    asset: str = "BTC"

    @classmethod
    def from_string(cls, key_str: str, script_type: str = "p2wpkh", asset: str = "BTC") -> "AccountKey":
        if script_type not in SCRIPTS or script_type not in PREFIXES[asset]:
            raise InvalidKeyError(f"Unsupported account type {script_type!r} for {asset}")
        return cls(parse_account_key(key_str), script_type, asset)

    def with_script(self, script_type: str) -> "AccountKey":
        return AccountKey(self.hd, script_type, self.asset)

    def address(self, chain: int, index: int) -> str:
        child = self.hd.derive([chain, index])
        return SCRIPTS[self.script_type][0](child.key).address(NETS[self.asset])

    @property
    def fingerprint(self) -> str:
        """Stable, non-reversible id for the key."""
        material = self.hd.serialize() if self.asset == "BTC" else self.asset.encode() + b":" + self.hd.serialize()
        return hashlib.sha256(material).hexdigest()[:16]


def detect_script(hd: bip32.HDKey, client: EsploraClient, asset: str = "BTC", probe: int = 3, on_probe=None) -> str | None:
    """Ledger Live shows every account type's key with the same prefix, so the prefix can't tell
    the types apart. Probe the first receive addresses of each type; the first with history wins.
    Wallets hand out receive addresses in order, so 3 per type is enough."""
    for st in DETECT_ORDER[asset]:
        acct = AccountKey(hd, st, asset)
        for i in range(probe):
            if on_probe:
                on_probe(SCRIPTS[st][2], i)
            stats = client.address_stats(acct.address(RECEIVE, i))
            if stats.get("chain_stats", {}).get("tx_count", 0) or stats.get("mempool_stats", {}).get("tx_count", 0):
                return st
    return None


# ---------------------------------------------------------------------------
# Classification (pure, unit-tested)
# ---------------------------------------------------------------------------


@dataclass
class Classified:
    tx_type: TxType
    amount: int
    fee: int
    notes: str | None = None


def classify(tx: dict, ours: set[str], account_of: dict[str, str] | None = None) -> Classified:
    vin, vout = tx.get("vin", []), tx.get("vout", [])
    our_in = sum((i.get("prevout") or {}).get("value", 0) for i in vin
                 if (i.get("prevout") or {}).get("scriptpubkey_address") in ours)
    all_inputs_ours = bool(vin) and all(
        (i.get("prevout") or {}).get("scriptpubkey_address") in ours for i in vin
    )
    our_out = sum(o.get("value", 0) for o in vout if o.get("scriptpubkey_address") in ours)
    ext_out = sum(o.get("value", 0) for o in vout if o.get("scriptpubkey_address") not in ours)
    fee = int(tx.get("fee", 0))

    if our_in == 0:
        return Classified(TxType.TRANSFER_IN, our_out, 0)
    if all_inputs_ours:
        if ext_out == 0:
            if account_of:
                # Moved = what reached a different account of yours; change back to the sending account isn't "moved".
                src = {account_of.get((i.get("prevout") or {}).get("scriptpubkey_address")) for i in vin}
                moved = sum(o.get("value", 0) for o in vout
                            if o.get("scriptpubkey_address") in ours and account_of.get(o.get("scriptpubkey_address")) not in src)
                if moved:
                    return Classified(TxType.SELF_TRANSFER, moved, fee, "Between your own accounts")
            return Classified(TxType.SELF_TRANSFER, our_out, fee, "Consolidation / self-transfer")
        return Classified(TxType.TRANSFER_OUT, ext_out, fee)
    net = our_out - our_in
    note = "Shared-input transaction (e.g. coinjoin/payjoin); fee not attributed"
    if net > 0:
        return Classified(TxType.TRANSFER_IN, net, 0, note)
    if net < 0:
        return Classified(TxType.TRANSFER_OUT, -net, 0, note)
    return Classified(TxType.SELF_TRANSFER, 0, 0, note)


def account_deltas(tx: dict, account_of: dict[str, str] | None) -> str | None:
    """JSON {account: signed change in base units} for each of your accounts the transaction touched."""
    if not account_of:
        return None
    out: dict[str, int] = {}
    for i in tx.get("vin", []):
        p = i.get("prevout") or {}
        a = account_of.get(p.get("scriptpubkey_address"))
        if a:
            out[a] = out.get(a, 0) - int(p.get("value", 0))
    for o in tx.get("vout", []):
        a = account_of.get(o.get("scriptpubkey_address"))
        if a:
            out[a] = out.get(a, 0) + int(o.get("value", 0))
    return json.dumps(out, sort_keys=True)


def signed_delta(t: Transaction) -> int:
    """Balance effect of a stored transaction, in the asset's base units."""
    if t.tx_type in (TxType.BUY, TxType.TRANSFER_IN):
        return t.amount_base - t.fee_base
    if t.tx_type in (TxType.SELL, TxType.TRANSFER_OUT, TxType.FEE):
        return -t.amount_base - t.fee_base
    return -t.fee_base  # SELF_TRANSFER


def _ts(tx: dict) -> tuple[datetime, bool, int | None]:
    status = tx.get("status") or {}
    if status.get("confirmed") and status.get("block_time"):
        return datetime.fromtimestamp(status["block_time"], tz=timezone.utc), True, status.get("block_height")
    return utcnow(), False, None


def kv_get(s: Session, key: str) -> str | None:
    row = s.get(Setting, key)
    return row.value if row else None


def kv_set(s: Session, key: str, value: str) -> None:
    row = s.get(Setting, key) or Setting(key=key, value=value)
    row.value = value
    s.add(row)


class UtxoSync:
    """Syncs all Ledger accounts of one UTXO asset (BTC or LTC)."""

    def __init__(self, session: Session, asset: str, specs: list, client: EsploraClient, prices,
                 progress: Callable[..., None], gap: int = 20, full_scan: bool = False) -> None:
        self.s, self.asset, self.client, self.prices = session, asset, client, prices
        self.progress = progress
        self.gap, self.full_scan = gap, full_scan
        self.specs = specs
        self.accounts = [AccountKey.from_string(sp.key, sp.script_type or "p2wpkh", asset) for sp in specs]

    # -- account types -----------------------------------------------------

    def _resolve_scripts(self) -> None:
        resolved: list[AccountKey] = []
        for spec, acct in zip(self.specs, self.accounts):
            fp = acct.fingerprint
            script_type = spec.script_type or kv_get(self.s, f"script:{fp}")
            if not script_type:
                script_type = detect_script(acct.hd, self.client, self.asset,
                                            on_probe=lambda label, i: self.progress(f"Detecting account type: trying {label}")) or "p2wpkh"
                log.info("%s account %s detected as %s", self.asset, fp[:6], script_type)
            kv_set(self.s, f"script:{fp}", script_type)
            resolved.append(acct.with_script(script_type))
        self.accounts = resolved

        signature = ",".join(sorted(f"{a.fingerprint}/{a.script_type}" for a in resolved))
        if kv_get(self.s, f"accounts:{self.asset}") != signature:
            # Accounts were added, removed or retyped. Drop addresses of accounts that are gone and
            # rebuild this asset's transactions, since "ours vs theirs" depends on the whole set.
            # Remaining accounts keep their addresses; only their history is fetched again.
            keep = {f"{a.fingerprint}/{a.script_type}" for a in resolved}
            for a in self.s.exec(select(WalletAddress).where(WalletAddress.asset == self.asset)).all():
                if f"{a.account}/{a.script_type}" in keep:
                    a.synced_tx_count = 0
                else:
                    self.s.delete(a)
            for t in self.s.exec(select(Transaction).where(Transaction.source == Source.LEDGER,
                                                           Transaction.asset == self.asset)).all():
                self.s.delete(t)
            kv_set(self.s, f"accounts:{self.asset}", signature)
        self.s.commit()

    # -- scanning ----------------------------------------------------------

    def _is_dormant(self, row: WalletAddress) -> bool:
        if (self.full_scan or row.id is None or row.tx_count == 0 or row.funded_sat != row.spent_sat
                or row.synced_tx_count != row.tx_count):
            return False
        last = row.last_checked
        if last is None:
            return False
        last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
        return utcnow() - last < DORMANT_RECHECK

    def _can_wait(self, row: WalletAddress, unused_run: int) -> bool:
        """With few requests to spend (Litecoin's backup), an address that was never used is looked up once a day,
        except the next few in line: wallets hand addresses out in order, so that's where new coins arrive."""
        if (not getattr(self.client, "scarce", False) or self.full_scan or unused_run < UNUSED_AHEAD
                or row.tx_count or row.funded_sat or row.last_checked is None):
            return False
        last = row.last_checked
        last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
        return utcnow() - last < DORMANT_RECHECK

    def _scan_chain(self, acct: AccountKey, chain: int) -> list[WalletAddress]:
        fp = acct.fingerprint
        known = {a.index: a for a in self.s.exec(select(WalletAddress).where(
            WalletAddress.account == fp, WalletAddress.chain == chain))}
        dirty: list[WalletAddress] = []
        unused_run, i, skipped = 0, 0, 0
        label = f"{SCRIPTS[acct.script_type][2]} {'change' if chain else 'receive'} addresses"
        while unused_run < self.gap:
            row = known.get(i)
            if row is None:
                row = WalletAddress(address=acct.address(chain, i), asset=self.asset, account=fp,
                                    script_type=acct.script_type, chain=chain, index=i)
                self.s.add(row)
            if self._is_dormant(row):
                unused_run, i, skipped = 0, i + 1, skipped + 1
                continue
            if self._can_wait(row, unused_run):
                unused_run, i, skipped = unused_run + 1, i + 1, skipped + 1
                continue
            stats = self.client.address_stats(row.address)
            cs, ms = stats.get("chain_stats", {}), stats.get("mempool_stats", {})
            chain_count, mempool_count = int(cs.get("tx_count", 0)), int(ms.get("tx_count", 0))
            if chain_count + mempool_count > 0 and (chain_count != row.synced_tx_count or mempool_count > 0):
                dirty.append(row)
            row.tx_count = chain_count
            row.funded_sat = int(cs.get("funded_txo_sum", 0)) + int(ms.get("funded_txo_sum", 0))
            row.spent_sat = int(cs.get("spent_txo_sum", 0)) + int(ms.get("spent_txo_sum", 0))
            row.last_checked = utcnow()
            unused_run = 0 if (chain_count + mempool_count) > 0 else unused_run + 1
            i += 1
            self.progress(f"Scanning {label}", addresses=1)
            self.s.commit()
        log.info("%s account %s chain %d: %d addresses (%d skipped), %d need history",
                 self.asset, fp[:6], chain, i, skipped, len(dirty))
        return dirty

    def run(self) -> int:
        """Returns the number of transactions updated. Raises on failure."""
        self._resolve_scripts()
        dirty: list[WalletAddress] = []
        for acct in self.accounts:
            dirty += self._scan_chain(acct, RECEIVE) + self._scan_chain(acct, CHANGE)
        self.s.commit()
        rows = self.s.exec(select(WalletAddress).where(WalletAddress.asset == self.asset)).all()
        ours = {a.address for a in rows}
        self._account_of = {a.address: a.account for a in rows}

        txs: dict[str, dict] = {}
        for n, addr in enumerate(dirty, 1):
            self.progress(f"Fetching history {n} of {len(dirty)}")
            for tx in self.client.address_txs(addr.address):
                if tx["txid"] not in txs:
                    txs[tx["txid"]] = tx
                    self._upsert(tx["txid"], tx, ours)  # save as we go so the list fills in live
            addr.synced_tx_count = addr.tx_count
            self.progress(None, txs=len(txs))
            self.s.commit()

        pending = self.s.exec(select(Transaction).where(
            Transaction.source == Source.LEDGER, Transaction.asset == self.asset, Transaction.confirmed == False  # noqa: E712
        )).all()
        for p in pending:
            if p.tx_hash not in txs:
                try:
                    txs[p.tx_hash] = self.client.get(f"/tx/{p.tx_hash}")
                    self._upsert(p.tx_hash, txs[p.tx_hash], ours)
                except Exception:
                    p.notes = (p.notes or "") + " (no longer found; may have been replaced)"
        self.s.commit()
        self._backfill_accounts(txs, ours)
        reprice_missing(self.s, self.prices, self.asset)
        return len(txs)

    BACKFILL_PER_SYNC = 300

    def _backfill_accounts(self, done: dict, ours: set[str]) -> None:
        """Rows saved before the app recorded which account each transaction touched: fetch them once more.
        Only needed when this coin has more than one Ledger account (otherwise it's obvious)."""
        if len(set(self._account_of.values())) <= 1:
            return
        rows = self.s.exec(select(Transaction).where(
            Transaction.source == Source.LEDGER, Transaction.asset == self.asset, Transaction.accounts == None  # noqa: E711
        ).order_by(Transaction.timestamp_utc).limit(self.BACKFILL_PER_SYNC)).all()
        for n, r in enumerate(rows, 1):
            if r.tx_hash in done:
                continue
            self.progress(f"Matching transactions to accounts {n} of {len(rows)}")
            try:
                self._upsert(r.tx_hash, self.client.get(f"/tx/{r.tx_hash}"), ours)
            except Exception as exc:  # retried on the next sync
                log.warning("%s: couldn't re-read %s for account matching: %s", self.asset, r.tx_hash[:10], exc)
                break
            if n % 25 == 0:
                self.s.commit()
        self.s.commit()

    def _upsert(self, txid: str, tx: dict, ours: set[str]) -> None:
        c = classify(tx, ours, getattr(self, "_account_of", None))
        ts, confirmed, height = _ts(tx)
        upsert_tx(self.s, self.prices, self.asset, txid, ts, c.tx_type, c.amount, c.fee, c.notes, confirmed, height,
                  accounts=account_deltas(tx, getattr(self, "_account_of", None)))


def upsert_tx(s: Session, prices, asset: str, tx_hash: str, ts: datetime, tx_type: TxType, amount: int, fee: int,
              notes: str | None, confirmed: bool, height: int | None, accounts: str | None = None) -> Transaction:
    from app.assets import HELD, STABLECOINS

    row = s.exec(select(Transaction).where(Transaction.source == Source.LEDGER, Transaction.asset == asset,
                                           Transaction.tx_hash == tx_hash)).first()
    if row is None:
        row = Transaction(tx_hash=tx_hash, asset=asset, source=Source.LEDGER, timestamp_utc=ts, tx_type=tx_type)
        s.add(row)
    row.tx_type, row.amount_base, row.fee_base, row.notes = tx_type, amount, fee, notes
    row.timestamp_utc, row.confirmed, row.block_height = ts, confirmed, height
    if accounts is not None:
        row.accounts = accounts
    row.updated_at = utcnow()
    if confirmed and row.usd_price is None:
        row.usd_price = 1.0 if asset in STABLECOINS else prices.historical_usd(s, asset, ts)  # cash: face value
    if row.usd_price:
        base = HELD[asset].base
        row.fiat_value_usd = round(amount / base * row.usd_price, 2)
        row.fee_usd = round(fee / base * row.usd_price, 2)
    return row


def reprice_missing(s: Session, prices, asset: str, limit: int = 200) -> int:
    """Price confirmed Ledger transactions that have no USD price yet (the lookup failed before, or a repair
    cleared a wrong one). At most `limit` per sync, so a long history is filled in over a few syncs."""
    rows = s.exec(select(Transaction).where(
        Transaction.source == Source.LEDGER, Transaction.asset == asset, Transaction.confirmed == True,  # noqa: E712
        Transaction.usd_price == None).limit(limit)).all()  # noqa: E711
    done = 0
    for row in rows:
        px = prices.historical_usd(s, asset, row.timestamp_utc)
        if not px:
            continue
        base = ASSETS[asset].base
        row.usd_price = px
        row.fiat_value_usd = round(row.amount_base / base * px, 2)
        row.fee_usd = round(row.fee_base / base * px, 2)
        done += 1
    s.commit()
    return done

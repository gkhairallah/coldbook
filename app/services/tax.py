"""Cost basis and tax reports.

Everything here is computed fresh from the synced history (Coinbase API rows, Ledger on-chain rows,
CSV imports) plus your own inputs (ManualBasis, lot-method elections). Nothing is estimated: a coin
whose purchase can't be traced is reported as "basis needed", never priced by guesswork.

Rules applied (US, checked December 2026; see METHOD_NOTES for the plain-English version):
- Basis is tracked per wallet (Rev. Proc. 2024-28): Coinbase, Coinbase Pro, Ledger, and "outside
  wallets" (addresses this app doesn't track, which you've told us are your own).
- Lots are taken first-in, first-out within the wallet, unless you recorded a "highest cost first"
  standing order before the sale (Notice 2025-7 / 2026-20 books-and-records identification).
- Moving coins between your own wallets is not a sale: lots keep their purchase date and cost. The
  network fee's coins are used up and their cost is added to the coins that arrived.
- Rewards (staking, interest, Earn) are income at their value when received, and that value is
  their basis (Rev. Rul. 2023-14).
- Held more than one year = long-term. Dates use your local time zone.
- Each owner (you, or a business from Settings → Ownership) has its own books: a sale only uses that
  owner's lots. Coins moved from one owner to another keep their dates and cost and are listed for
  the CPA (it may be a contribution, distribution or loan, not a sale).
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

from app.assets import ASSETS
from app.assets import CASH as CASH_CODES
from app.models import CoinbaseTx, ManualBasis, PortfolioMove, SendRequest, Setting, Source, TaxImport, Transaction, TxType
from app.services import ownership as own

CASH = set(CASH_CODES)
CB, PRO, LEDGER, OUTSIDE = "Coinbase", "Coinbase Pro", "Ledger", "Outside wallets"
CB2 = "Coinbase (2nd login)"  # a Coinbase statement CSV from a login the API key can't see
CBB = "Coinbase Business"  # a separate Coinbase Business login, synced with its own keys: its own wallet
BROKERS = {CB, PRO, CB2, CBB}
PORTFOLIO_WALLET = {"business": CBB}  # Primary and Personal are portfolios of one login: one wallet, "Coinbase"
DUST_USD = 1.00  # untraceable amounts worth less than this are treated as zero basis, not flagged


def _system_tz() -> str:
    """This computer's time zone name (IANA), used for tax dates (override with the TAX_TIMEZONE environment variable)."""
    import os

    name = os.environ.get("TAX_TIMEZONE") or os.environ.get("TZ", "").lstrip(":")
    if not name:
        try:
            link = os.path.realpath("/etc/localtime")  # macOS and Linux: …/zoneinfo/Area/City
            name = link.split("zoneinfo/", 1)[1] if "zoneinfo/" in link else ""
        except OSError:
            name = ""
    try:
        ZoneInfo(name)
        return name
    except Exception:
        return "UTC"


DEFAULT_TZ = _system_tz()

INCOME_TYPES = {"interest", "staking_reward", "inflation_reward", "earn_payout", "reward", "incentives_rewards_payout",
                "coinbase_earn", "learning_reward", "airdrop", "tx"}
IGNORE_TYPES = {"staking_transfer", "unstaking_transfer", "vault_withdrawal", "transfer"}
PRO_TYPES = {"exchange_deposit", "exchange_withdrawal", "pro_deposit", "pro_withdrawal"}
Q = Decimal("0.000000000000000001")
OTHER = "other"  # accounts marked "Not mine" in Settings → Ownership


def D(x) -> Decimal:
    return Decimal(str(x or 0))


def utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@dataclass
class Event:
    key: str
    ts: datetime  # UTC
    asset: str
    wallet: str
    kind: str  # BUY SELL INCOME IN OUT MIGRATE_OUT MIGRATE_IN FEE
    qty: Decimal  # IN/BUY/INCOME: coins received. OUT/SELL/FEE: coins leaving the wallet (incl. fee)
    usd: float | None = None  # BUY cost incl. fees, SELL net proceeds, INCOME value, IN/OUT value (reference)
    fee_qty: Decimal = Decimal(0)  # part of an OUT's qty that went to the network
    hash: str | None = None
    hint: str | None = None  # counterpart wallet when known (e.g. Coinbase -> Coinbase Pro)
    label: str = ""
    review: str | None = None  # why this needs a look
    entity: str = own.ME  # whose coins: "me", a business id, or OTHER
    fixed: bool = False  # owner comes from the blockchain itself (a move between your Ledger accounts)


def norm_hash(h: str | None) -> str | None:
    if not h or h.startswith("cb:"):
        return None
    h = h.strip().lower()
    return h[2:] if h.startswith("0x") else h


def coinbase_events(rows: list[CoinbaseTx]) -> tuple[list[Event], list[dict]]:
    evs, unknown = [], []
    for c in rows:
        wallet = PORTFOLIO_WALLET.get(c.portfolio or "primary", CB)
        cur = c.currency.upper()
        if c.status != "completed" or cur in CASH:
            continue
        amt = D(c.amount)
        if amt == 0:
            continue
        q, val = abs(amt), (abs(c.native_usd) if c.native_usd is not None else None)
        key, t = f"cb:{c.id}", c.type
        base = dict(key=key, ts=utc(c.created_at), asset=cur, wallet=wallet, qty=q, usd=val)
        side = (c.side or "").upper()
        if t == "buy" or (t == "advanced_trade_fill" and side == "BUY") or (t == "trade" and amt > 0):
            cost = (val or 0) + (c.commission or 0 if t == "advanced_trade_fill" else 0)
            evs.append(Event(**{**base, "usd": cost if val is not None else None}, kind="BUY",
                             label="Converted on Coinbase" if t == "trade" else "Bought on Coinbase"))
        elif t == "sell" or (t == "advanced_trade_fill" and side == "SELL") or (t == "trade" and amt < 0):
            net = (val or 0) - (c.commission or 0 if t == "advanced_trade_fill" else 0)
            evs.append(Event(**{**base, "usd": net if val is not None else None}, kind="SELL",
                             label="Converted on Coinbase" if t == "trade" else "Sold on Coinbase"))
        elif t in INCOME_TYPES and amt > 0 and not c.network_hash:
            evs.append(Event(**base, kind="INCOME", label=_income_label(t)))
        elif t in IGNORE_TYPES:
            continue
        elif t == "asset_migration":
            evs.append(Event(**base, kind="MIGRATE_IN" if amt > 0 else "MIGRATE_OUT", label="Token migration"))
        elif t in PRO_TYPES:
            evs.append(Event(**base, kind="IN" if amt > 0 else "OUT", hint=PRO,
                             label="From Coinbase Pro" if amt > 0 else "To Coinbase Pro"))
        elif t in ("send", "receive"):
            if amt > 0 and not c.network_hash:
                evs.append(Event(**base, kind="INCOME", label=INTERNAL_IN,
                                 review="Received with no blockchain transfer: usually a Coinbase reward or airdrop. "
                                        "Counted as income; tell your CPA if it was a gift or your own coins."))
            elif amt > 0:
                evs.append(Event(**base, kind="IN", hash=c.network_hash, label="Received on Coinbase"))
            else:
                fee = D(c.network_fee) if (c.network_fee_currency or cur).upper() == cur else Decimal(0)
                evs.append(Event(**base, kind="OUT", hash=c.network_hash, fee_qty=min(fee, q), label="Sent from Coinbase"))
        else:
            unknown.append({"key": key, "type": t, "asset": cur, "qty": str(amt), "ts": utc(c.created_at)})
            evs.append(Event(**base, kind="IN" if amt > 0 else "OUT", label=f"Coinbase {t.replace('_', ' ')}",
                             review=f"Coinbase type “{t}” isn't recognised; treated as a transfer."))
    link_coinbase_logins(evs)
    return evs, unknown


INTERNAL_IN = "Received inside Coinbase"


def link_coinbase_logins(evs: list[Event]) -> None:
    """A send between two of your own Coinbase logins (e.g. Primary → Coinbase Business) happens inside Coinbase,
    with no blockchain transfer. The receiving side would look like a reward ("Received inside Coinbase"), so when
    the same coin left another of your Coinbase wallets just before, in about the same amount, it is a transfer:
    the coins keep their basis and nothing is income."""
    outs = [e for e in evs if e.kind == "OUT" and not e.hash and e.wallet.startswith("Coinbase")]
    used: set[str] = set()
    for i in sorted((e for e in evs if e.kind == "INCOME" and e.label == INTERNAL_IN), key=lambda e: e.ts):
        best = None
        for o in outs:
            if o.key in used or o.asset != i.asset or o.wallet == i.wallet:
                continue
            dt = (i.ts - o.ts).total_seconds()
            gap = o.qty - i.qty
            if not (-600 <= dt <= 48 * 3600) or gap < 0 or gap > max(o.qty * Decimal("0.005"), Decimal("0.00000001")):
                continue
            if best is None or abs(dt) < abs((best.ts - i.ts).total_seconds()):
                best = o
        if best is None:
            continue
        used.add(best.key)
        best.hint = i.wallet
        best.label = f"Sent to {i.wallet}"
        i.kind, i.hint, i.review = "IN", best.wallet, None
        i.label = f"Received from {best.wallet}"


def _income_label(t: str) -> str:
    return {"interest": "Interest", "staking_reward": "Staking reward", "inflation_reward": "Staking reward",
            "learning_reward": "Coinbase Earn reward", "coinbase_earn": "Coinbase Earn reward",
            "airdrop": "Airdrop", "tx": "Reward"}.get(t, "Reward")


def ledger_events(rows: list[Transaction], owner_of=None) -> list[Event]:
    """`owner_of(asset, account or None)` gives the owner of a Ledger account (None: the account isn't known)."""
    owner_of = owner_of or (lambda asset, account: own.ME)
    evs = []
    for t in rows:
        if t.source != Source.LEDGER or t.asset not in ASSETS:
            continue
        b = ASSETS[t.asset].base
        amt, fee = Decimal(t.amount_base) / b, Decimal(t.fee_base) / b
        base = dict(key=f"ledger:{t.asset}:{t.tx_hash}", ts=utc(t.timestamp_utc), asset=t.asset, wallet=LEDGER,
                    hash=t.tx_hash, usd=abs(t.fiat_value_usd) if t.fiat_value_usd is not None else None)
        try:
            deltas = {k: int(v) for k, v in json.loads(t.accounts).items()} if t.accounts else {}
        except (ValueError, AttributeError):
            deltas = {}
        by_owner: dict[str, int] = defaultdict(int)
        for acct, dv in deltas.items():
            by_owner[owner_of(t.asset, acct)] += dv
        if not deltas:
            base["entity"] = owner_of(t.asset, None)
        elif t.tx_type == TxType.TRANSFER_IN:
            base["entity"] = max(by_owner, key=lambda e: by_owner[e])
        else:
            base["entity"] = min(by_owner, key=lambda e: by_owner[e])
        if t.tx_type in (TxType.SELF_TRANSFER, TxType.FEE) and len([v for v in by_owner.values() if v]) > 1:
            # Between Ledger accounts of different owners: the coins change hands (with their basis).
            for e, dv in sorted(by_owner.items(), key=lambda kv: kv[1]):
                if dv < 0:
                    evs.append(Event(**{**base, "key": f"{base['key']}:{e}", "entity": e, "fixed": True}, kind="OUT",
                                     qty=Decimal(-dv) / b, fee_qty=min(fee, Decimal(-dv) / b),
                                     label="Moved between your Ledger accounts"))
                elif dv > 0:
                    evs.append(Event(**{**base, "key": f"{base['key']}:{e}", "entity": e, "fixed": True}, kind="IN",
                                     qty=Decimal(dv) / b, label="Moved between your Ledger accounts"))
            continue
        if t.tx_type == TxType.TRANSFER_IN:
            if amt - fee > 0:
                evs.append(Event(**base, kind="IN", qty=amt - fee, label="Received on Ledger"))
        elif t.tx_type == TxType.TRANSFER_OUT:
            evs.append(Event(**base, kind="OUT", qty=amt + fee, fee_qty=fee, label="Sent from Ledger"))
        elif t.tx_type in (TxType.SELF_TRANSFER, TxType.FEE) and fee > 0:
            evs.append(Event(**base, kind="FEE", qty=fee, label="Network fee (Ledger)"))
    return evs


_PERSON = re.compile(r"^(?:Sent|Received) [\d.,]+ \w+ (?:to|from) (?!an external account)([A-Z][\w.'-]*(?: [A-Z][\w.'-]*)+)$")


def import_events(rows: list[TaxImport]) -> list[Event]:
    labels = {"BUY": "Bought", "SELL": "Sold", "INCOME": "Reward", "IN": "Received", "OUT": "Sent"}
    out = []
    for r in rows:
        review = None
        person = _PERSON.match((r.note or "").strip())
        if person and r.kind == "OUT":
            review = (f"Sent to {person.group(1)} (another Coinbase user). A gift isn't taxable, but paying someone in "
                      "crypto counts as a sale at its value that day. Tell your CPA which it was.")
        elif person and r.kind == "IN":
            review = (f"Received from {person.group(1)}. If it was a gift, your basis is the giver's cost; "
                      "if it was a payment to you, it's income at its value that day.")
        out.append(Event(key=f"imp:{r.id}", ts=utc(r.ts), asset=r.asset.upper(), wallet=r.wallet, kind=r.kind, qty=D(r.qty),
                         usd=r.usd, hash=r.network_hash, review=review,
                         hint=(OUTSIDE if r.kind == "OUT" else "Another person") if person else None,
                         label=f"{labels.get(r.kind, r.kind)} on {r.wallet} (imported)"))
    return out


# ---------------------------------------------------------------------------
# Lots
# ---------------------------------------------------------------------------


@dataclass
class Lot:
    asset: str
    wallet: str
    acquired: datetime  # UTC
    qty: Decimal
    cost: float | None  # total USD cost of `qty`; None = unknown
    origin: str  # label of the acquiring event
    origin_key: str
    covered: bool = False  # bought at Coinbase from 2026 and never left: Coinbase reports its basis
    entity: str = own.ME
    flags: set = field(default_factory=set)  # manual, income, via_outside, unknown, dust
    sent_out: tuple | None = None  # (when, from wallet) these coins last left for a wallet outside this app

    def unit(self) -> float | None:
        return None if self.cost is None or not self.qty else self.cost / float(self.qty)

    def split(self, take: Decimal) -> "Lot":
        """Remove `take` from this lot and return it as its own lot (cost shared pro rata)."""
        part_cost = None if self.cost is None else (self.cost * float(take / self.qty) if self.qty else 0.0)
        piece = replace(self, qty=take, cost=part_cost, flags=set(self.flags))
        self.qty -= take
        if self.cost is not None:
            self.cost -= part_cost
        return piece


@dataclass
class Election:
    method: str  # FIFO | HIFO
    effective: datetime  # UTC
    recorded: datetime  # UTC


def load_elections(s: Session) -> list[Election]:
    row = s.get(Setting, "tax:elections")
    out = []
    for e in json.loads(row.value) if row else []:
        out.append(Election(e["method"], datetime.fromisoformat(e["effective"]), datetime.fromisoformat(e["recorded"])))
    return sorted(out, key=lambda e: e.effective)


def method_at(elections: list[Election], ts: datetime) -> str:
    """The standing order in force at `ts`. An order only counts if it was recorded by then."""
    m = "FIFO"
    for e in elections:
        if e.effective <= ts and e.recorded <= ts:
            m = e.method
    return m


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class Engine:
    def __init__(self, events: list[Event], manual: dict[str, list[ManualBasis]], elections: list[Election],
                 price_hint=None) -> None:
        self.events = sorted(events, key=lambda e: (e.ts, {"BUY": 0, "INCOME": 0, "IN": 0, "MIGRATE_IN": 2}.get(e.kind, 1), e.key))
        self.manual = manual
        self.elections = elections
        self.price_hint = price_hint or (lambda asset, ev: None)  # USD/coin, used only to size "dust"
        self.brokers = set(BROKERS)  # wallets at a broker (Form 8949 boxes G/H/J/K); build_engine adds renamed logins
        self.lots: dict[tuple[str, str, str], list[Lot]] = defaultdict(list)  # (asset, wallet, owner)
        self.disposals: list[dict] = []
        self.income: list[dict] = []
        self.transfers: list[dict] = []
        self.issues: list[dict] = []
        self.owner_moves: list[dict] = []  # coins that went from one owner to another
        self.pending_migration: dict[tuple[str, str], list[Lot]] = defaultdict(list)
        # Per event with coins this app can't trace: how much needed a basis before your entries, how much
        # your entries cover, and (for coins arriving from outside) what was matched to coins sent out earlier.
        self.basis_events: dict[str, dict] = {}
        self._pairs()

    # -- transfer matching ---------------------------------------------------

    def _pairs(self) -> None:
        """Link each outgoing transfer to the incoming transfer it became, first by blockchain hash,
        then (for Coinbase <-> Coinbase Pro and other moves without a hash) by amount and time."""
        self.pair: dict[str, Event] = {}  # out key -> in event
        self.paired_in: set[str] = set()
        outs = [e for e in self.events if e.kind == "OUT"]
        ins = [e for e in self.events if e.kind == "IN"]
        by_hash = defaultdict(list)
        for e in ins:
            if norm_hash(e.hash):
                by_hash[(e.asset, norm_hash(e.hash))].append(e)
        for o in outs:
            h = norm_hash(o.hash)
            for i in by_hash.get((o.asset, h), []) if h else []:
                if i.key not in self.paired_in and (i.wallet, i.entity) != (o.wallet, o.entity):
                    self.pair[o.key] = i
                    self.paired_in.add(i.key)
                    break
        for o in outs:
            if o.key in self.pair:
                continue
            best = None
            for i in ins:
                if i.key in self.paired_in or i.asset != o.asset or (i.wallet, i.entity) == (o.wallet, o.entity):
                    continue
                if norm_hash(o.hash) and norm_hash(i.hash):
                    continue  # both on-chain with different hashes: not the same transfer
                dt = (i.ts - o.ts).total_seconds()
                if not (-600 <= dt <= 48 * 3600):
                    continue
                gap = o.qty - i.qty
                if gap < 0 or gap > max(o.qty * Decimal("0.005"), Decimal("0.001")):
                    continue
                if o.hint and o.hint != i.wallet and i.hint != o.wallet:
                    continue
                if best is None or abs(dt) < abs((best.ts - o.ts).total_seconds()):
                    best = i
            if best:
                self.pair[o.key] = best
                self.paired_in.add(best.key)

    # -- lot operations ------------------------------------------------------

    def _order(self, lots: list[Lot], method: str) -> list[Lot]:
        if method == "HIFO":
            known = sorted([l for l in lots if l.unit() is not None], key=lambda l: (-l.unit(), l.acquired))
            return known + sorted([l for l in lots if l.unit() is None], key=lambda l: l.acquired)
        return sorted(lots, key=lambda l: l.acquired)

    def _take(self, asset: str, wallet: str, qty: Decimal, ev: Event, method: str = "FIFO") -> list[Lot]:
        """Remove `qty` of the event owner's coins from a wallet. Any shortfall becomes lots from your
        manual entries for this event, or unknown-basis lots that are flagged for you."""
        pool = self.lots[(asset, wallet, ev.entity)]
        out, need = [], qty
        for lot in self._order(pool, method):
            if need <= 0:
                break
            take = min(lot.qty, need)
            if take < lot.qty:
                out.append(lot.split(take))
            else:
                out.append(lot)
                pool.remove(lot)
            need -= take
        if need > Q * 1000:
            out += self._unknown(ev, asset, wallet, need, ev.ts, shortfall=True)
        return out

    def _unknown(self, ev: Event, asset: str, wallet: str, qty: Decimal, ts: datetime, shortfall=False) -> list[Lot]:
        lots, need = [], qty
        info = self.basis_events.setdefault(ev.key, {
            "key": ev.key, "kind": "sold_untracked" if shortfall else "basis_needed", "asset": asset, "wallet": wallet,
            "ts": ev.ts, "label": ev.label, "hash": ev.hash, "entity": ev.entity, "needed": Decimal(0),
            "yours": Decimal(0), "open": Decimal(0), "value_then": None, "received": None, "carried": Decimal(0),
            "carried_from": []})
        info["needed"] += qty
        prior = info["yours"]  # entries already used by an earlier part of this same event
        left_by_entry, skip = [], prior
        for m in self.manual.get(ev.key, []):
            q = D(m.qty)
            take_skip = min(q, skip)
            skip -= take_skip
            left_by_entry.append((m, q - take_skip))
        for m, avail in left_by_entry:
            if need <= 0:
                break
            mq = min(avail, need)
            if mq <= 0:
                continue
            frac = float(mq / D(m.qty)) if D(m.qty) else 1.0
            lots.append(Lot(asset, wallet, utc(m.acquired_on), mq, m.cost_usd * frac, m.note or "Your entry", ev.key,
                            flags={"manual"}, entity=ev.entity))
            need -= mq
            info["yours"] += mq
        px = self.price_hint(asset, ev)
        if ev.usd is not None and ev.qty:
            px = ev.usd / float(ev.qty)
        if px:
            info["value_then"] = float(info["needed"]) * px
        if need > 0:
            value = float(need) * px if px else None
            dust = (value is not None and value < DUST_USD) or (value is None and need < Decimal("0.000001"))
            lots.append(Lot(asset, wallet, ts, need, 0.0 if dust else None, ev.label, ev.key,
                            flags={"dust"} if dust else {"unknown"}, entity=ev.entity))
            if not dust:
                info["open"] += need
                self.issues.append({"entity": ev.entity,
                    "kind": "sold_untracked" if shortfall else "basis_needed", "key": ev.key, "asset": asset,
                    "wallet": wallet, "qty": need, "ts": ev.ts, "label": ev.label, "value_then": value,
                    "hash": ev.hash,
                    "detail": (f"{ev.label} used more {asset} than this app can trace into {wallet}."
                               if shortfall else f"{ev.label}: no matching purchase or transfer was found."),
                })
        return lots

    def _put(self, lots: list[Lot], asset: str, wallet: str, moved: bool, entity: str) -> None:
        for l in lots:
            l.asset, l.wallet = asset, wallet
            if moved:
                l.covered = False
            if l.entity != entity:
                l.flags.add("owner_move")
            l.entity = entity
            self.lots[(asset, wallet, entity)].append(l)

    # -- run -----------------------------------------------------------------

    def run(self, until: datetime | None = None) -> "Engine":
        for e in self.events:
            if until and e.ts > until:
                break
            if e.kind == "IN" and e.key in self.paired_in:
                continue  # handled together with its outgoing side
            getattr(self, "_ev_" + e.kind.lower())(e)
        for e in self.events:
            if e.review and (not until or e.ts <= until):
                self.issues.append({"kind": "review", "key": e.key, "asset": e.asset, "wallet": e.wallet, "qty": e.qty,
                                    "ts": e.ts, "label": e.label, "value_then": e.usd, "detail": e.review,
                                    "entity": e.entity})
        return self

    def _ev_buy(self, e: Event) -> None:
        cost = e.usd
        lot = Lot(e.asset, e.wallet, e.ts, e.qty, cost, e.label, e.key,
                  covered=e.wallet in self.brokers and e.wallet != PRO and e.ts >= datetime(2026, 1, 1, tzinfo=timezone.utc), entity=e.entity)
        if cost is None:
            lot.flags.add("unknown")
            self.issues.append({"entity": e.entity, "kind": "basis_needed", "key": e.key, "asset": e.asset, "wallet": e.wallet, "qty": e.qty,
                                "ts": e.ts, "label": e.label, "value_then": None, "detail": "Purchase has no USD amount."})
        self.lots[(e.asset, e.wallet, e.entity)].append(lot)

    def _ev_income(self, e: Event) -> None:
        lot = Lot(e.asset, e.wallet, e.ts, e.qty, e.usd, e.label, e.key, flags={"income"}, entity=e.entity)
        self.lots[(e.asset, e.wallet, e.entity)].append(lot)
        self.income.append({"entity": e.entity, "key": e.key, "ts": e.ts, "asset": e.asset, "wallet": e.wallet, "qty": e.qty,
                            "usd": e.usd, "type": e.label, "review": bool(e.review)})

    def _ev_sell(self, e: Event) -> None:
        method = method_at(self.elections, e.ts)
        lots = self._take(e.asset, e.wallet, e.qty, e, method)
        proceeds = e.usd or 0.0
        left = round(proceeds, 2)
        for n, l in enumerate(lots):
            share = left if n == len(lots) - 1 else round(proceeds * float(l.qty / e.qty), 2)
            left = round(left - share, 2)
            self.disposals.append({
                "entity": e.entity, "key": e.key, "asset": e.asset, "wallet": e.wallet, "qty": l.qty, "acquired": l.acquired, "sold": e.ts,
                "proceeds": share, "cost": None if l.cost is None else round(l.cost, 2), "origin": l.origin, "origin_key": l.origin_key,
                "method": method, "covered": l.covered, "flags": sorted(l.flags), "label": e.label,
                "missing_proceeds": e.usd is None,
            })

    def _ev_fee(self, e: Event) -> None:
        self._take(e.asset, e.wallet, e.qty, e)  # coins used up; tiny, not a sale

    def _ev_in(self, e: Event) -> None:
        """Coins arriving with no matching outgoing transfer in a tracked wallet."""
        src = e.hint if e.hint else OUTSIDE
        pool = self.lots[(e.asset, src, e.entity)]
        have = sum((l.qty for l in pool), Decimal(0))
        take = min(have, e.qty)
        lots = self._take(e.asset, src, take, e) if take > 0 else []
        for l in lots:
            if src == OUTSIDE:
                l.flags.add("via_outside")
        carried = defaultdict(Decimal)
        for l in lots:
            if l.sent_out:
                carried[l.sent_out] += l.qty
        if e.qty - take > 0:
            lots += self._unknown(e, e.asset, e.wallet, e.qty - take, e.ts)
            info = self.basis_events[e.key]
            info["received"], info["carried"] = e.qty, take
            info["carried_from"] = [{"ts": ts, "wallet": w, "qty": q} for (ts, w), q in sorted(carried.items())]
        self._put(lots, e.asset, e.wallet, moved=True, entity=e.entity)
        self.transfers.append({"ts": e.ts, "asset": e.asset, "qty": e.qty, "from": src, "to": e.wallet,
                               "hash": e.hash, "matched": False, "fee": Decimal(0), "label": e.label,
                               "from_entity": e.entity, "to_entity": e.entity})

    def _ev_out(self, e: Event) -> None:
        dest_ev = self.pair.get(e.key)
        if dest_ev:
            arrived = min(dest_ev.qty, e.qty)
            dest = dest_ev.wallet
        else:
            arrived = e.qty - e.fee_qty
            dest = e.hint or OUTSIDE
        fee = e.qty - arrived
        moved = self._take(e.asset, e.wallet, arrived, e)
        if fee > 0:
            fee_lots = self._take(e.asset, e.wallet, fee, e)
            extra = sum((l.cost or 0.0) for l in fee_lots)
            known = [l for l in moved if l.cost is not None]
            if known and extra:
                known[-1].cost += extra  # fee cost rides with the coins that arrived
        dest_entity = dest_ev.entity if dest_ev else e.entity
        if dest == OUTSIDE:
            for l in moved:
                l.sent_out = (e.ts, e.wallet)
        self._put(moved, e.asset, dest, moved=True, entity=dest_entity)
        self.transfers.append({"ts": e.ts, "asset": e.asset, "qty": arrived, "from": e.wallet, "to": dest,
                               "hash": e.hash or (dest_ev.hash if dest_ev else None), "matched": bool(dest_ev),
                               "fee": fee, "label": e.label, "from_entity": e.entity, "to_entity": dest_entity})
        if dest_entity != e.entity:
            cost = sum((l.cost or 0.0) for l in moved)
            self.owner_moves.append({"ts": e.ts, "asset": e.asset, "qty": arrived, "from_entity": e.entity,
                                     "to_entity": dest_entity, "from": e.wallet, "to": dest, "key": e.key,
                                     "cost": round(cost, 2), "missing_basis": any(l.cost is None for l in moved),
                                     "value_then": e.usd, "hash": e.hash or (dest_ev.hash if dest_ev else None),
                                     "label": e.label})

    def _ev_migrate_out(self, e: Event) -> None:
        self.pending_migration[(e.wallet, e.entity)] += self._take(e.asset, e.wallet, e.qty, e)

    def _ev_migrate_in(self, e: Event) -> None:
        old = self.pending_migration.pop((e.wallet, e.entity), [])
        have = sum((l.qty for l in old), Decimal(0))
        lots = []
        for l in old:
            l.qty = l.qty * (e.qty / have) if have else l.qty
            l.flags.add("migrated")
            lots.append(l)
        if not old:
            lots = self._unknown(e, e.asset, e.wallet, e.qty, e.ts)
        self._put(lots, e.asset, e.wallet, moved=False, entity=e.entity)

    # -- results -------------------------------------------------------------

    def holdings(self) -> list[Lot]:
        return [l for lots in self.lots.values() for l in lots if l.qty >= Decimal("0.000000001")]


# ---------------------------------------------------------------------------
# Tax-year helpers
# ---------------------------------------------------------------------------


def tz_of(s: Session) -> ZoneInfo:
    row = s.get(Setting, "tax:tz")
    return ZoneInfo(row.value if row else DEFAULT_TZ)


def local_date(ts: datetime, tz: ZoneInfo) -> date:
    return utc(ts).astimezone(tz).date()


def one_year_after(d: date) -> date:
    try:
        return d.replace(year=d.year + 1)
    except ValueError:  # Feb 29
        return d.replace(year=d.year + 1, day=28)


def is_long(acq: date, sold: date) -> bool:
    """Long-term means held more than one year: sold after the one-year anniversary."""
    return sold > one_year_after(acq)


def form_box(wallet: str, sold_year: int, long: bool, covered: bool, brokers: set[str] | None = None) -> str:
    if sold_year < 2025:
        return "F" if long else "C"  # no Form 1099-B / 1099-DA was issued for these years
    if wallet in (brokers or BROKERS) or wallet.startswith("Coinbase"):
        if covered and sold_year >= 2026:
            return "J" if long else "G"
        return "K" if long else "H"
    return "L" if long else "I"


# ---------------------------------------------------------------------------
# Owners (taxes by entity)
# ---------------------------------------------------------------------------

RULES_KEY, TAGS_KEY = "tax:owner_rules", "tax:owner_tags"


def _norm(e: str | None) -> str:
    return OTHER if e is None else e


def owner_names(s: Session) -> dict[str, str]:
    return {own.ME: "Personal", **{b["id"]: b["name"] for b in own.businesses(s)}, OTHER: "Not mine"}


def default_owner(s: Session, sh: own.Shares | None = None) -> str:
    """History with no other clue belongs to whoever owns the Coinbase Primary portfolio."""
    e = (sh or own.Shares(s)).entity("coinbase")
    return own.ME if e is None else e


PRIMARY_BEFORE_KEY = "tax:primary_before"


def primary_before(s: Session) -> dict | None:
    """An earlier owner of the Coinbase Primary portfolio: {"entity", "until": "YYYY-MM-DD"} (local dates, the
    last day included). Set when Primary changes hands, e.g. a business moves to its own Coinbase Business
    account and Primary becomes yours: history up to that day stays in the business's books."""
    row = s.get(Setting, PRIMARY_BEFORE_KEY)
    try:
        v = json.loads(row.value) if row else None
    except ValueError:
        return None
    if not isinstance(v, dict) or not v.get("entity") or not v.get("until"):
        return None
    try:
        date.fromisoformat(v["until"])
    except (TypeError, ValueError):
        return None
    return {"entity": str(v["entity"]), "until": v["until"]}


def primary_owner_at(s: Session, sh: own.Shares | None = None, tz: ZoneInfo | None = None):
    """owner(ts) of the Primary portfolio, following an earlier owner up to its last day."""
    now = default_owner(s, sh)
    before = primary_before(s)
    if before is None or before["entity"] not in owner_names(s):
        return lambda ts: now
    tz = tz or tz_of(s)
    return lambda ts: before["entity"] if local_date(ts, tz).isoformat() <= before["until"] else now


def owner_rules(s: Session) -> list[dict]:
    row = s.get(Setting, RULES_KEY)
    try:
        return [r for r in json.loads(row.value) if isinstance(r, dict)] if row else []
    except ValueError:
        return []


def owner_tags(s: Session) -> dict[str, str]:
    row = s.get(Setting, TAGS_KEY)
    try:
        return dict(json.loads(row.value)) if row else {}
    except ValueError:
        return {}


def rule_matches(r: dict, e: Event, tz: ZoneInfo) -> bool:
    if r.get("asset") and r["asset"] != e.asset:
        return False
    if r.get("wallet") and r["wallet"] != e.wallet:
        return False
    d = local_date(e.ts, tz).isoformat()
    return (not r.get("start") or d >= r["start"]) and (not r.get("end") or d <= r["end"])


def apply_owner_rules(events: list[Event], rules: list[dict], tags: dict[str, str], valid: set[str], tz: ZoneInfo) -> None:
    for e in events:
        if e.fixed:
            continue
        for r in rules:  # later rules win
            if r.get("entity") in valid and rule_matches(r, e, tz):
                e.entity = r["entity"]
        if tags.get(e.key) in valid:
            e.entity = tags[e.key]


def _move_leg_keys(s: Session) -> set[str]:
    keys = set()
    for m in s.exec(select(PortfolioMove)).all():
        keys |= {f"cb:{x}" for x in (m.source_tx_id, m.target_tx_id) if x}
    return keys


def portfolio_move_events(s: Session, port_owner) -> list[Event]:
    """Coins moved between Coinbase portfolios with the app. Between portfolios of the same owner nothing changes;
    between owners the coins change hands with their basis (Coinbase's own legs of the move are left out).
    Your owner rules apply to both legs (e.g. a buy you marked Personal that sits in Primary and is moved to the
    Personal portfolio the same day); a move that ends up with the same owner on both sides is dropped.

    Coins can only be sent from Primary, so a move into Primary that the same owner later sends on (a Send marked
    as theirs, after the move) is part of that send: the coins stay theirs and the move is dropped too."""
    sends: dict[tuple[str, str], list[datetime]] = defaultdict(list)  # (owner, coin) -> when they sent
    for r in s.exec(select(SendRequest)).all():
        if r.entity and r.status not in ("failed", "cancelled"):
            sends[(_norm(r.entity), r.asset.upper())].append(utc(r.created_at))
    out = []
    for m in s.exec(select(PortfolioMove).where(PortfolioMove.status == "completed")).all():
        cur = m.currency.upper()
        when = utc(m.created_at)
        src, dst = port_owner(m.source, when), port_owner(m.target, when)
        if cur in CASH or not src or not dst or src == dst:
            continue
        if m.target == "primary" and any(t >= utc(m.created_at) for t in sends.get((src, cur), [])):
            continue  # moved into Primary to send them on: still the owner's coins
        qty = abs(D(m.amount))
        if qty <= 0:
            continue
        base = dict(ts=utc(m.created_at), asset=cur, wallet=CB, qty=qty, usd=m.usd_value, hint=CB,
                    label=f"Moved between Coinbase portfolios: {m.note}" if m.note else "Moved between Coinbase portfolios")
        out.append(Event(**base, key=f"move:{m.id}:out", kind="OUT", entity=src))
        out.append(Event(**base, key=f"move:{m.id}:in", kind="IN", entity=dst))
    return out


def own_portfolios() -> dict[str, dict]:
    from app.services.accounts import PORTFOLIOS  # local: keeps this module light for the report code

    return PORTFOLIOS


def build_engine(s: Session, prices: dict[str, float] | None = None) -> Engine:
    sh = own.Shares(s)
    default = default_owner(s, sh)
    primary_at = primary_owner_at(s, sh)
    cb_rows = list(s.exec(select(CoinbaseTx)).all())
    cb, _ = coinbase_events(cb_rows)
    fixed_owner = {p: _norm(sh.entity(v["own_key"])) for p, v in own_portfolios().items() if p != "primary"}

    def port_owner(slot: str | None, ts: datetime) -> str | None:
        return primary_at(ts) if (slot or "primary") == "primary" else fixed_owner.get(slot)

    by_port = {f"cb:{c.id}": port_owner(c.portfolio, utc(c.created_at)) or default for c in cb_rows}
    # Coins sent for someone else ("Not mine") leave the portfolio owner's books; the Not-mine Ledger account
    # receiving them makes that an owner move for the CPA.
    sent_by = {f"cb:{r.coinbase_tx_id}": r.entity for r in s.exec(select(SendRequest)).all()
               if r.coinbase_tx_id and r.entity and r.entity != OTHER}
    for e in cb:
        e.entity = sent_by.get(e.key) or by_port.get(e.key, default)
        e.fixed = e.key in sent_by  # you said whose coins they were when you sent them: rules don't change that
    cb = [e for e in cb if e.key not in _move_leg_keys(s)] + portfolio_move_events(s, port_owner)

    from app.models import WalletAddress  # local: only the account list is needed
    accts: dict[str, set[str]] = defaultdict(set)
    for asset, account in s.exec(select(WalletAddress.asset, WalletAddress.account).distinct()).all():
        accts[asset].add(account)

    def ledger_owner(asset: str, account: str | None) -> str:
        if account:
            return _norm(sh.entity(f"ledger:{account}"))
        owners = {_norm(sh.entity(f"ledger:{a}")) for a in accts.get(asset, ())}
        return owners.pop() if len(owners) == 1 else default

    led = ledger_events(list(s.exec(select(Transaction).where(Transaction.source == Source.LEDGER)).all()), ledger_owner)
    imp = import_events(list(s.exec(select(TaxImport)).all()))
    for e in imp:
        e.entity = primary_at(e.ts)
    events = cb + led + imp
    apply_owner_rules(events, owner_rules(s), owner_tags(s), set(owner_names(s)), tz_of(s))
    legs = defaultdict(dict)
    for e in events:
        if e.key.startswith("move:"):
            legs[e.key.rsplit(":", 1)[0]][e.kind] = e
    same = {k for k, v in legs.items() if v.get("OUT") and v.get("IN") and v["OUT"].entity == v["IN"].entity}
    events = [e for e in events if not (e.key.startswith("move:") and e.key.rsplit(":", 1)[0] in same)]
    manual = defaultdict(list)
    for m in s.exec(select(ManualBasis).order_by(ManualBasis.id)).all():
        manual[m.event_key].append(m)
    prices = prices or {}
    eng = Engine(events, manual, load_elections(s), price_hint=lambda asset, ev: prices.get(asset))
    from app.services.tax_import import login_wallets  # local: tax_import imports this module

    eng.brokers |= login_wallets(s)
    return eng

"""Sample data for demo mode: builds data/demo.db from scratch, with made-up people, accounts and history.

Nothing in it is real. The people ("Jane Doe", "Acme LLC") are invented. Ledger keys come from a seed made for
this demo, so their addresses have no history on any real chain. Prices follow invented paths that end at
the frozen demo prices. The same seed and date always give the same database, so screenshots repeat.

The crypto history goes through the app's own sync code (fake chain and Coinbase clients that answer from the
invented history below), so the demo database has exactly the shape a real sync produces: transfers pair up,
tax lots and owners work, and every page has something to show.

Run it with `uv run python scripts/make_demo_db.py` (see that file for options). Demo mode builds the file on
its own the first time it is turned on.
"""
from __future__ import annotations

import hashlib
import json
import random
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from math import exp, log
from pathlib import Path

from embit import base58, bip32, bip39, script
from sqlmodel import Session, SQLModel, create_engine, select

from app.assets import ASSETS
from app.services.chains.base import AddressResult, Movement

DEFAULT_SEED = 7
YEARS = 3
OWNER = "Jane Doe"
BUSINESS = {"id": "b1", "name": "Acme LLC", "pct": 50.0}

# Frozen "today" prices of the demo. Invented, roughly the right size so the screens look normal.
PRICES_NOW = {"BTC": 92_450.0, "ETH": 3_120.0, "SOL": 138.0, "XRP": 2.05, "LTC": 84.0}
METALS_NOW = {"gold": 4_050.0, "silver": 51.0}
# Shape of each made-up price path: (fraction of the period, price as a multiple of today's).
SHAPES = {
    "BTC": [(0, .20), (.12, .30), (.30, .45), (.42, .72), (.50, .66), (.62, .70), (.72, 1.05), (.80, 1.12),
            (.88, 1.22), (.95, 1.04), (1, 1.0)],
    "ETH": [(0, .40), (.12, .58), (.30, .62), (.42, 1.10), (.50, 1.00), (.60, .78), (.70, 1.15), (.80, .55),
            (.90, 1.30), (.96, 1.08), (1, 1.0)],
    "SOL": [(0, .08), (.10, .17), (.30, .45), (.42, 1.30), (.52, 1.05), (.65, 1.55), (.75, 1.65), (.82, 1.00),
            (.92, 1.30), (1, 1.0)],
    "XRP": [(0, .17), (.20, .25), (.40, .25), (.55, .27), (.65, .30), (.72, 1.10), (.80, 1.20), (.90, 1.45),
            (1, 1.0)],
    "LTC": [(0, .90), (.15, 1.10), (.30, .80), (.45, .95), (.55, .80), (.65, .78), (.75, 1.40), (.85, 1.10),
            (.93, 1.25), (1, 1.0)],
}
VOL = {"BTC": .022, "ETH": .028, "SOL": .040, "XRP": .035, "LTC": .030}
LTUB = bytes.fromhex("019da462")
XRP_ALPHABET = "rpshnaf39wBUDNEGHJKLM4PQRST7VWXYZ2bcdeCg65jkm8oFqi1tuvAxyz"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _utc(d: date, hour: int = 0, minute: int = 0) -> datetime:
    return datetime.combine(d, time(hour, minute), tzinfo=timezone.utc)


def q(x: float | Decimal, places: int = 8) -> Decimal:
    return Decimal(str(x)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_DOWN)


def places(asset: str) -> int:
    return 6 if asset == "XRP" else 8


def to_base(asset: str, amount: Decimal) -> int:
    return int((amount * ASSETS[asset].base).to_integral_value(rounding=ROUND_DOWN))


class Ids:
    """Deterministic uuids and hashes, so a given seed always gives the same file."""

    def __init__(self, seed: int) -> None:
        self.seed, self.n = seed, 0

    def _next(self, tag: str) -> bytes:
        self.n += 1
        return hashlib.sha256(f"coldbook-demo:{self.seed}:{tag}:{self.n}".encode()).digest()

    def uuid(self, tag: str = "uuid") -> str:
        return str(uuid.UUID(bytes=self._next(tag)[:16], version=4))

    def txid(self, tag: str = "tx") -> str:
        return self._next(tag).hex()

    def sol_sig(self) -> str:
        return base58.encode(self._next("sol") + self._next("sol"))

    def raw(self, tag: str) -> bytes:
        return self._next(tag)


def xrp_address(payload20: bytes) -> str:
    raw = b"\x00" + payload20
    raw += hashlib.sha256(hashlib.sha256(raw).digest()).digest()[:4]
    n, out = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = XRP_ALPHABET[r] + out
    return "r" * (len(raw) - len(raw.lstrip(b"\x00"))) + out


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------


def price_paths(start: date, end: date, rng: random.Random) -> dict[str, dict[date, float]]:
    days = (end - start).days
    out: dict[str, dict[date, float]] = {}
    for asset, shape in SHAPES.items():
        noise, path = 0.0, {}
        for i in range(days + 1):
            f = i / days
            for (f0, m0), (f1, m1) in zip(shape, shape[1:]):
                if f0 <= f <= f1:
                    w = (f - f0) / (f1 - f0) if f1 > f0 else 0
                    m = exp(log(m0) + (log(m1) - log(m0)) * w)
                    break
            noise = 0.93 * noise + rng.gauss(0, VOL[asset])
            taper = min(1.0, (days - i) / 20)  # land exactly on today's price
            path[start + timedelta(days=i)] = PRICES_NOW[asset] * m * exp(noise * taper)
        out[asset] = path
    return out


class DemoPrices:
    """Stands in for PriceService while the demo history is synced."""

    def __init__(self, paths: dict[str, dict[date, float]]) -> None:
        self.paths = paths

    def day(self, asset: str, ts: datetime) -> float:
        p = self.paths[asset]
        d = ts.astimezone(timezone.utc).date()
        return p.get(d) or p[min(max(d, min(p)), max(p))]

    def historical_usd(self, session, asset: str, ts: datetime) -> float:
        return round(self.day(asset, ts), 6 if asset == "XRP" else 2)

    def current(self, max_age: float = 60.0) -> dict[str, float]:
        return dict(PRICES_NOW)

    def current_usd(self, asset: str = "BTC", max_age: float = 60.0) -> float | None:
        return PRICES_NOW.get(asset)

    def usd_of(self, code: str) -> float | None:
        return {"USD": 1.0, "USDC": 1.0}.get(code.upper()) or PRICES_NOW.get(code.upper())

    def daily_closes(self, session, asset: str, days) -> dict[date, float]:
        p = self.paths.get(asset, {})
        return {d: round(p[d], 6 if asset == "XRP" else 2) for d in days if d in p}


# ---------------------------------------------------------------------------
# Keys and addresses
# ---------------------------------------------------------------------------


@dataclass
class Keys:
    root: bip32.HDKey

    @classmethod
    def from_seed(cls, seed: int) -> "Keys":
        entropy = hashlib.sha256(f"coldbook demo wallet {seed}".encode()).digest()[:16]
        return cls(bip32.HDKey.from_seed(bip39.mnemonic_to_seed(bip39.mnemonic_from_bytes(entropy))))

    def account(self, path: str, version: bytes) -> str:
        return self.root.derive(path).to_public().to_base58(version=version)


# ---------------------------------------------------------------------------
# Fake chains (answer the app's sync code from the invented history)
# ---------------------------------------------------------------------------


class UtxoWorld:
    """A tiny Bitcoin/Litecoin: transactions, addresses and coins, served like an Esplora indexer."""

    def __init__(self, asset: str, ids: Ids) -> None:
        from app.services.utxo import AccountKey

        self.asset, self.ids, self.AccountKey = asset, ids, AccountKey
        self.txs: dict[str, dict] = {}
        self.by_addr: dict[str, list[str]] = {}
        self.utxos: dict[str, list[tuple[str, int, str, int]]] = {}  # account -> (txid, vout, address, value)
        self.next_index: dict[tuple[str, int], int] = {}
        self.accounts: dict[str, object] = {}

    def add_account(self, name: str, key: str, script_type: str) -> None:
        self.accounts[name] = self.AccountKey.from_string(key, script_type, self.asset)
        self.utxos[name] = []

    def fresh(self, name: str, chain: int) -> str:
        i = self.next_index.get((name, chain), 0)
        self.next_index[(name, chain)] = i + 1
        return self.accounts[name].address(chain, i)

    def _height(self, ts: datetime) -> int:
        ref = datetime(2024, 1, 1, tzinfo=timezone.utc)
        per = 600 if self.asset == "BTC" else 150
        return (825_000 if self.asset == "BTC" else 2_610_000) + int((ts - ref).total_seconds() // per)

    def _save(self, ts: datetime, vin: list[dict], vout: list[dict], fee: int, txid: str | None = None) -> str:
        txid = txid or self.ids.txid(self.asset)
        tx = {"txid": txid, "fee": fee, "vin": vin, "vout": vout,
              "status": {"confirmed": True, "block_time": int(ts.timestamp()), "block_height": self._height(ts)}}
        self.txs[txid] = tx
        for a in {i["prevout"]["scriptpubkey_address"] for i in vin} | {o["scriptpubkey_address"] for o in vout}:
            self.by_addr.setdefault(a, []).append(txid)
        for n, o in enumerate(vout):
            for name in self.accounts:
                if self._is_ours(name, o["scriptpubkey_address"]):
                    self.utxos[name].append((txid, n, o["scriptpubkey_address"], o["value"]))
        return txid

    def _is_ours(self, name: str, addr: str) -> bool:
        acct = self.accounts[name]
        for chain in (0, 1):
            for i in range(self.next_index.get((name, chain), 0)):
                if acct.address(chain, i) == addr:
                    return True
        return False

    def receive(self, name: str, ts: datetime, value: int, sender: str, txid: str | None = None) -> str:
        """Coins arrive from outside (e.g. a Coinbase send) at the account's next receive address."""
        to = self.fresh(name, 0)
        fee = 1_400 + (value % 900)
        vin = [{"txid": self.ids.txid("prev"), "vout": 0,
                "prevout": {"scriptpubkey_address": sender, "value": value * 3 + fee}}]
        vout = [{"scriptpubkey_address": to, "value": value}, {"scriptpubkey_address": sender, "value": value * 2}]
        return self._save(ts, vin, vout, fee, txid)

    def spend(self, name: str, ts: datetime, value: int, to: str, fee: int) -> str:
        coins, total = [], 0
        for c in sorted(self.utxos[name], key=lambda c: c[3]):
            coins.append(c)
            total += c[3]
            if total >= value + fee:
                break
        if total < value + fee:
            raise ValueError("demo wallet would overspend")
        for c in coins:
            self.utxos[name].remove(c)
        vin = [{"txid": c[0], "vout": c[1], "prevout": {"scriptpubkey_address": c[2], "value": c[3]}} for c in coins]
        vout = [{"scriptpubkey_address": to, "value": value}]
        if total - value - fee > 0:
            vout.append({"scriptpubkey_address": self.fresh(name, 1), "value": total - value - fee})
        return self._save(ts, vin, vout, fee)

    def balance(self, name: str) -> int:
        return sum(c[3] for c in self.utxos[name])

    # -- Esplora interface used by app/services/utxo.py --

    def address_stats(self, address: str) -> dict:
        funded = spent = 0
        txids = self.by_addr.get(address, [])
        for t in txids:
            tx = self.txs[t]
            funded += sum(o["value"] for o in tx["vout"] if o["scriptpubkey_address"] == address)
            spent += sum(i["prevout"]["value"] for i in tx["vin"] if i["prevout"]["scriptpubkey_address"] == address)
        return {"chain_stats": {"tx_count": len(txids), "funded_txo_sum": funded, "spent_txo_sum": spent},
                "mempool_stats": {"tx_count": 0, "funded_txo_sum": 0, "spent_txo_sum": 0}}

    def address_txs(self, address: str) -> list[dict]:
        return [self.txs[t] for t in reversed(self.by_addr.get(address, []))]

    def get(self, path: str, attempts: int = 6):
        if path.startswith("/tx/"):
            return self.txs[path[4:]]
        raise KeyError(path)


class AccountWorld:
    """Ethereum, Solana or XRP: one address per account, movements served like the app's chain clients."""

    def __init__(self, asset: str) -> None:
        self.asset = asset
        self.moves: dict[str, list[Movement]] = {}

    def add(self, address: str, m: Movement) -> None:
        self.moves.setdefault(address, []).append(m)

    def balance(self, address: str) -> int:
        return sum(m.delta - m.fee_paid for m in self.moves.get(address, []))

    def fetch(self, address: str, known: set[str], progress=None) -> AddressResult:
        ms = sorted(self.moves.get(address, []), key=lambda m: m.timestamp, reverse=True)
        return AddressResult(balance=self.balance(address), movements=ms, cursors=[m.hash for m in ms[:1]])


class CoinbaseWorld:
    """One Coinbase portfolio, served like the Coinbase App (v2) and Advanced Trade (v3) APIs."""

    def __init__(self, ids: Ids, wallets: list[str]) -> None:
        self.ids = ids
        self.accts = {c: {"id": ids.uuid("cb-acct"), "currency": c, "txs": []} for c in wallets}

    def balance(self, cur: str) -> Decimal:
        return sum((Decimal(t["amount"]["amount"]) for t in self.accts[cur]["txs"]), Decimal(0))

    def add(self, cur: str, ts: datetime, typ: str, amount: Decimal, usd: Decimal, title: str, subtitle: str = "",
            **extra) -> str:
        tid = self.ids.uuid("cb-tx")
        t = {"id": tid, "type": typ, "status": "completed", "created_at": ts.isoformat().replace("+00:00", "Z"),
             "amount": {"amount": str(amount), "currency": cur},
             "native_amount": {"amount": str(q(usd, 2)), "currency": "USD"},
             "details": {"title": title, "subtitle": subtitle}, **extra}
        self.accts[cur]["txs"].append(t)
        return tid

    def _v2_account(self, a: dict) -> dict:
        cur = a["currency"]
        return {"id": a["id"], "currency": {"code": cur}, "name": f"{cur} Wallet" if cur != "USD" else "Cash (USD)",
                "type": "fiat" if cur == "USD" else "wallet", "balance": {"amount": str(self.balance(cur)), "currency": cur}}

    def get(self, path: str) -> dict:
        if path.startswith("/api/v3/brokerage/accounts"):
            return {"accounts": [{"uuid": a["id"], "currency": c, "name": f"{c} Wallet",
                                  "type": "ACCOUNT_TYPE_FIAT" if c == "USD" else "ACCOUNT_TYPE_CRYPTO",
                                  "available_balance": {"value": str(self.balance(c)), "currency": c},
                                  "hold": {"value": "0", "currency": c}} for c, a in self.accts.items()],
                    "has_next": False, "cursor": ""}
        raise KeyError(path)

    def pages(self, path: str):
        if path.startswith("/v2/accounts") and "/transactions" not in path:
            yield [self._v2_account(a) for a in self.accts.values()]
            return
        aid = path.split("/")[3]
        for a in self.accts.values():
            if a["id"] == aid:
                yield sorted(a["txs"], key=lambda t: t["created_at"], reverse=True)
                return
        yield []


# ---------------------------------------------------------------------------
# The invented history
# ---------------------------------------------------------------------------


@dataclass
class Demo:
    seed: int
    as_of: date
    rng: random.Random = field(init=False)
    ids: Ids = field(init=False)

    def __post_init__(self) -> None:
        self.rng = random.Random(self.seed)
        self.ids = Ids(self.seed)
        self.start = self.as_of - timedelta(days=365 * YEARS)
        self.paths = price_paths(self.start, self.as_of, self.rng)
        self.prices = DemoPrices(self.paths)
        keys = Keys.from_seed(self.seed)
        from embit.networks import NETWORKS

        zpub = NETWORKS["main"]["zpub"]
        self.keys = {
            "acme_btc": keys.account("m/84h/0h/0h", zpub),
            "jane_btc": keys.account("m/84h/0h/1h", zpub),
            "jane_ltc": keys.account("m/84h/2h/0h", LTUB),
        }
        self.eth = "0x" + self.ids.raw("eth")[:20].hex()
        self.sol = base58.encode(self.ids.raw("sol-addr"))
        self.xrp = xrp_address(self.ids.raw("xrp-addr")[:20])
        # Addresses of "other people" (Coinbase's hot wallets, a vendor, a customer): valid, from a separate key.
        other = keys.root.derive("m/84h/0h/9h").to_public()
        from embit.networks import NETWORKS as N

        ltc_net = {**N["main"], "bech32": "ltc"}
        self.ext = {"BTC": [script.p2wpkh(other.derive([0, i]).key).address(N["main"]) for i in range(6)],
                    "LTC": [script.p2wpkh(other.derive([1, i]).key).address(ltc_net) for i in range(3)]}
        self.ledger = [
            {"asset": "BTC", "key": self.keys["acme_btc"], "script_type": "p2wpkh", "label": "Acme Treasury"},
            {"asset": "BTC", "key": self.keys["jane_btc"], "script_type": "p2wpkh", "label": "Cold Storage"},
            {"asset": "ETH", "key": self.eth, "script_type": None, "label": "Ethereum"},
            {"asset": "SOL", "key": self.sol, "script_type": None, "label": "Solana"},
            {"asset": "XRP", "key": self.xrp, "script_type": None, "label": "XRP"},
            {"asset": "LTC", "key": self.keys["jane_ltc"], "script_type": "p2wpkh", "label": "Litecoin"},
        ]
        self.btc, self.ltc = UtxoWorld("BTC", self.ids), UtxoWorld("LTC", self.ids)
        self.btc.add_account("acme", self.keys["acme_btc"], "p2wpkh")
        self.btc.add_account("jane", self.keys["jane_btc"], "p2wpkh")
        self.ltc.add_account("jane", self.keys["jane_ltc"], "p2wpkh")
        self.chains = {"ETH": AccountWorld("ETH"), "SOL": AccountWorld("SOL"), "XRP": AccountWorld("XRP")}
        self.addr = {"ETH": self.eth, "SOL": self.sol, "XRP": self.xrp}
        self.primary = CoinbaseWorld(self.ids, ["USD", "BTC", "ETH", "SOL", "XRP", "LTC", "USDC"])
        self.acme = CoinbaseWorld(self.ids, ["USD", "BTC"])
        self.orders: list[dict] = []  # TradeOrder rows for buys the app placed
        self.sends: list[dict] = []  # SendRequest rows for sends made in the app
        self.manual_basis: list[dict] = []
        self.app_since = self.as_of - timedelta(days=150)  # when "Jane" started buying through the app
        # "Last synced": a little before now when the demo is dated today, otherwise midday on its date.
        self.synced_at = min(_utc(self.as_of, 13, 4), datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=7))

    # -- building blocks --

    def px(self, asset: str, ts: datetime) -> float:
        return self.prices.day(asset, ts)

    def fill(self, cb: CoinbaseWorld, asset: str, ts: datetime, usd: float, side: str = "BUY", plan: int | None = None,
             portfolio: str = "primary") -> Decimal:
        """An Advanced Trade fill (maker fee 0.4%), with its USD leg."""
        price = self.px(asset, ts) * (0.9985 if side == "BUY" else 1.0012)
        fee = round(usd * 0.004, 2)
        qty = q((usd - fee) / price if side == "BUY" else usd / price, places(asset))
        oid = self.ids.uuid("order")
        sign = 1 if side == "BUY" else -1
        fill = {"fill_price": f"{price:.2f}", "product_id": f"{asset}-USD", "order_side": side.lower(),
                "commission": f"{fee:.2f}", "order_id": oid}
        name = ASSETS[asset].name
        cb.add(asset, ts, "advanced_trade_fill", sign * qty, Decimal(str(usd)) * sign,
               f"{'Bought' if side == 'BUY' else 'Sold'} {name}", "Advanced Trade", advanced_trade_fill=fill)
        net = -Decimal(str(usd)) if side == "BUY" else q(usd - fee, 2)
        cb.add("USD", ts, "advanced_trade_fill", net, net, f"{'Bought' if side == 'BUY' else 'Sold'} {name}",
               "Advanced Trade", advanced_trade_fill=fill)
        if side == "BUY" and ts.date() >= self.app_since:
            self.orders.append({"plan": plan, "asset": asset, "portfolio": portfolio, "usd": usd, "ts": ts, "oid": oid,
                                "qty": qty, "price": price, "fee": fee})
        return qty

    def buy(self, cb: CoinbaseWorld, asset: str, ts: datetime, usd: float) -> Decimal:
        """A simple Coinbase buy (spread and fee included in the price)."""
        price = self.px(asset, ts) * 1.006
        fee = round(max(0.99, usd * 0.0149), 2)
        qty = q((usd - fee) / price, places(asset))
        cb.add(asset, ts, "buy", qty, Decimal(str(usd)), f"Bought {ASSETS[asset].name}", "Using Cash (USD)")
        cb.add("USD", ts, "buy", -Decimal(str(usd)), -Decimal(str(usd)), f"Bought {ASSETS[asset].name}")
        return qty

    def deposit(self, cb: CoinbaseWorld, ts: datetime, usd: float, frm: str) -> None:
        cb.add("USD", ts, "fiat_deposit", Decimal(str(usd)), Decimal(str(usd)), "Deposited funds", frm)

    def send_to_ledger(self, asset: str, ts: datetime, qty: Decimal, label: str, account: str | None = None,
                       in_app: bool = False) -> None:
        """Coinbase (Primary) -> a Ledger account. Same network hash on both sides, so they pair up."""
        fees = {"BTC": Decimal("0.00004"), "LTC": Decimal("0.0002"), "ETH": Decimal("0.0006"),
                "SOL": Decimal("0.00001"), "XRP": Decimal("0.0001")}
        fee = fees[asset]
        value = to_base(asset, qty)
        if asset in ("BTC", "LTC"):
            world = self.btc if asset == "BTC" else self.ltc
            txid = world.receive(account or "jane", ts + timedelta(minutes=12), value, self.ext[asset][0])
        else:
            txid = self.ids.sol_sig() if asset == "SOL" else (
                ("0x" + self.ids.txid("eth")) if asset == "ETH" else self.ids.txid("xrp").upper())
            self.chains[asset].add(self.addr[asset], Movement(txid, ts + timedelta(minutes=2), value, 0))
        usd = Decimal(str(self.px(asset, ts))) * (qty + fee)
        tid = self.primary.add(asset, ts, "send", -(qty + fee), -usd, f"Sent {ASSETS[asset].name}", f"To {label}",
                               network={"hash": txid, "transaction_fee": {"amount": str(fee), "currency": asset},
                                        "status": "confirmed"})
        if in_app:
            self.sends.append({"asset": asset, "qty": qty, "usd": float(usd), "account": account, "ts": ts,
                               "cb_tx": tid, "hash": txid, "entity": "me"})

    # -- the story --

    def build(self) -> None:
        r, start, end = self.rng, self.start, self.as_of
        # Jane: monthly deposits from her bank, weekly bitcoin, every other week some ether, monthly solana.
        d = start + timedelta(days=3)
        while d <= end:
            self.deposit(self.primary, _utc(d, 15, 5), 1_200 if d.year < end.year - 1 else 1_600,
                         "From First Harbor Checking ••4821")
            d = (d.replace(day=1) + timedelta(days=32)).replace(day=3)
        monday = start + timedelta(days=(7 - start.weekday()) % 7 + 5)
        i = 0
        while monday <= end:
            ts = _utc(monday, 17, 2 + i % 7)
            self.fill(self.primary, "BTC", ts, 100.0 if monday.year < end.year else 150.0, plan=1)
            if i % 2 == 0:
                self.fill(self.primary, "ETH", ts + timedelta(minutes=1), 75.0, plan=2)
            if i % 4 == 1:
                self.fill(self.primary, "SOL", ts + timedelta(minutes=2), 50.0, plan=3)
            monday += timedelta(days=7)
            i += 1
        # A few one-off buys.
        for frac, asset, usd in [(.03, "XRP", 1_500), (.05, "LTC", 2_000), (.18, "BTC", 2_500), (.40, "SOL", 1_000),
                                 (.55, "LTC", 800), (.62, "XRP", 600), (.71, "ETH", 1_200), (.86, "BTC", 3_000)]:
            ts = _utc(start + timedelta(days=int(365 * YEARS * frac)), 19, 41)
            self.deposit(self.primary, ts - timedelta(hours=3), usd, "From First Harbor Checking ••4821")
            self.buy(self.primary, asset, ts, usd)
        self.primary.add("USD", _utc(start + timedelta(days=int(365 * YEARS * .78)), 16), "fiat_withdrawal",
                         Decimal("-3000"), Decimal("-3000"), "Withdrew funds", "To First Harbor Checking ••4821")

        # In date order: every quarter Jane moves most of her coins to the Ledger (the recent ones through the app's
        # Send tab), and now and then she sells part of what is still on Coinbase.
        events = [(start + timedelta(days=int(365 * YEARS * f)), "sweep", n)
                  for n, f in enumerate((.08, .25, .41, .58, .74, .90, .985))]
        events += [(start + timedelta(days=int(365 * YEARS * f)), "sell", (asset, share))
                   for f, asset, share in [(.40, "ETH", Decimal("0.6")), (.73, "LTC", Decimal("0.5")),
                                           (.77, "SOL", Decimal("0.7")), (.89, "ETH", Decimal("0.5"))]]
        for d, kind, arg in sorted(events, key=lambda e: e[0]):
            if kind == "sell":
                asset, share = arg
                ts = _utc(d, 20, 15)
                qty = q(self._balance_at(self.primary, asset, ts) * share, places(asset))
                if qty > 0:
                    self.fill(self.primary, asset, ts, round(float(qty) * self.px(asset, ts) * 1.0012, 2), side="SELL")
                continue
            n, ts = arg, _utc(d, 18, 30)
            in_app = d >= self.app_since
            for asset, keep, label in [("BTC", Decimal("0.0025"), "Cold Storage"), ("ETH", Decimal("0.05"), "Ethereum"),
                                       ("SOL", Decimal("0.5"), "Solana"), ("XRP", Decimal("20"), "XRP"),
                                       ("LTC", Decimal("0.4"), "Litecoin")]:
                if asset in ("XRP", "LTC") and n not in (0, 4):
                    continue
                at = ts + timedelta(minutes=5 * n)
                amt = q((self._balance_at(self.primary, asset, at) - keep) * Decimal("0.8"), places(asset))
                if amt > 0:
                    self.send_to_ledger(asset, at, amt, label, "jane", in_app)

        # On-chain spending from the Ledger: a car repair paid in bitcoin, an ether payment, gas fees.
        t1 = _utc(start + timedelta(days=int(365 * YEARS * .60)), 21, 3)
        self.btc.spend("jane", t1, to_base("BTC", q(1_850 / self.px("BTC", t1))), self.ext["BTC"][1], 2_350)
        t2 = _utc(start + timedelta(days=int(365 * YEARS * .82)), 14, 22)
        self.chains["ETH"].add(self.eth, Movement("0x" + self.ids.txid("eth"), t2, -to_base("ETH", Decimal("0.35")),
                                                  to_base("ETH", Decimal("0.00042")), note="Paid to 0x5e1f…9a20"))

        # Acme LLC: its own Coinbase portfolio (weekly bitcoin buys, one sale) and a Ledger treasury that is paid
        # by a customer in bitcoin and pays a contractor.
        acme_start = start + timedelta(days=int(365 * YEARS * .35))
        d = acme_start
        while d <= end:
            self.acme.add("USD", _utc(d, 14), "fiat_deposit", Decimal("2500"), Decimal("2500"), "Deposited funds",
                          "From Acme Operating ••7730")
            d = (d.replace(day=1) + timedelta(days=32)).replace(day=10)
        wd = acme_start + timedelta(days=(2 - acme_start.weekday()) % 7)
        while wd <= end:
            self.fill(self.acme, "BTC", _utc(wd, 16, 30), 500.0, plan=4, portfolio="personal")
            wd += timedelta(days=7)
        self.fill(self.acme, "BTC", _utc(start + timedelta(days=int(365 * YEARS * .80)), 15, 45), 6_000, side="SELL",
                  portfolio="personal")
        pay = _utc(start + timedelta(days=int(365 * YEARS * .48)), 22, 11)
        pay_qty = q(24_000 / self.px("BTC", pay))
        txid = self.btc.receive("acme", pay, to_base("BTC", pay_qty), self.ext["BTC"][2])
        self.manual_basis.append({"event_key": f"ledger:BTC:{txid}", "qty": str(pay_qty), "acquired_on": pay,
                                  "cost_usd": 24_000.0, "note": "Customer payment for invoice #1042 (income at receipt)"})
        pay2 = _utc(start + timedelta(days=int(365 * YEARS * .91)), 18, 40)
        pay2_qty = q(31_500 / self.px("BTC", pay2))
        txid2 = self.btc.receive("acme", pay2, to_base("BTC", pay2_qty), self.ext["BTC"][3])
        self.manual_basis.append({"event_key": f"ledger:BTC:{txid2}", "qty": str(pay2_qty), "acquired_on": pay2,
                                  "cost_usd": 31_500.0, "note": "Customer payment for invoice #1187 (income at receipt)"})
        t3 = _utc(start + timedelta(days=int(365 * YEARS * .70)), 17, 5)
        self.btc.spend("acme", t3, to_base("BTC", q(4_200 / self.px("BTC", t3))), self.ext["BTC"][4], 3_100)

    def _balance_at(self, cb: CoinbaseWorld, cur: str, ts: datetime) -> Decimal:
        stamp = ts.isoformat().replace("+00:00", "Z")
        return sum((Decimal(t["amount"]["amount"]) for t in cb.accts[cur]["txs"] if t["created_at"] <= stamp),
                   Decimal(0))


# ---------------------------------------------------------------------------
# Writing the database
# ---------------------------------------------------------------------------


def demo_keychain(seed: int = DEFAULT_SEED) -> dict:
    """What demo mode's stand-in Keychain holds: the sample's Ledger accounts, derived from the seed each time, so
    no key (not even a made-up one) is stored in the sample file. Coinbase keys are placeholders made at runtime."""
    return {"LEDGER_ACCOUNTS": Demo(seed, date(2026, 1, 1)).ledger,
            "location:HS1": "Home safe", "location:BX2": "Bank deposit box"}  # metals location names


def build(path: Path, seed: int = DEFAULT_SEED, as_of: date | None = None) -> dict:
    """Write a fresh demo database to `path` (replaced if it exists). Returns a short summary."""
    from app import db
    from app.models import (CopilotAccount, DcaPlan, ManualAccount, ManualBalance, ManualBasis, MetalItem,
                            PriceCache, Property, PropertyEstimate, SendRequest, Setting, SyncState, TradeOrder)
    from app.services import ownership
    from app.services.sync import KeySpec, run_sync

    as_of = as_of or datetime.now(timezone.utc).date()
    demo = Demo(seed, as_of)
    demo.build()

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".building")
    for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        p.unlink(missing_ok=True)
    engine = create_engine(f"sqlite:///{tmp}", connect_args={"check_same_thread": False})
    old_engine = db._engine
    db.set_engine(engine)  # the sync code and init_db use the app's engine
    try:
        db.init_db()
        with Session(engine) as s:
            def kv(key: str, value) -> None:
                s.merge(Setting(key=key, value=value if isinstance(value, str) else json.dumps(value)))

            kv("demo:info", {"seed": seed, "as_of": as_of.isoformat(), "built": datetime.now(timezone.utc).isoformat(),
                             "owner": OWNER})
            kv("demo:prices", PRICES_NOW)
            for asset, path_ in demo.paths.items():
                for d, usd in path_.items():
                    s.add(PriceCache(asset=asset, hour_utc=_utc(d), usd=round(usd, 6 if asset == "XRP" else 2)))
            s.commit()

            # Ownership and Coinbase portfolios (Primary = Jane's, the second portfolio = Acme LLC's).
            kv("own:businesses", [BUSINESS])
            specs = [KeySpec(a["key"], a["script_type"], a["asset"]) for a in demo.ledger]
            from app.services.sync import account_id

            acme_ledger = account_id(specs[0])
            kv(f"own:acct:ledger:{acme_ledger}", {"include": True, "business": BUSINESS["id"]})
            kv("own:acct:coinbase:personal", {"include": True, "business": BUSINESS["id"]})
            kv("pref:cb_portfolio_name_primary", "Primary")
            kv("pref:cb_portfolio_name_personal", "Acme LLC")
            kv("pref:cb_portfolio_uuid_primary", demo.ids.uuid("portfolio"))
            kv("pref:cb_portfolio_uuid_personal", demo.ids.uuid("portfolio"))
            kv("tax:tz", "America/Chicago")
            s.commit()

            st = run_sync(s, clients={"BTC": demo.btc, "LTC": demo.ltc, **demo.chains,
                                      "COINBASE": demo.primary, "COINBASE_PERSONAL": demo.acme},
                          prices=demo.prices, specs=specs)
            if st.status != "ok":
                raise RuntimeError(f"Demo sync failed: {st.message}")
            sync_at = demo.synced_at
            st.last_started, st.last_finished, st.last_success = sync_at - timedelta(seconds=9), sync_at, sync_at
            s.add(st)

            for m in demo.manual_basis:
                s.add(ManualBasis(**m))

            # Recurring buys and the buys the app placed for them.
            nxt = _utc(as_of + timedelta(days=(7 - as_of.weekday()) % 7 or 7), 17, 0)
            plans = [
                DcaPlan(id=1, asset="BTC", amount_usd=150.0, frequency="weekly", weekday=0, hour=11, portfolio="primary"),
                DcaPlan(id=2, asset="ETH", amount_usd=75.0, frequency="biweekly", weekday=0, hour=11, portfolio="primary"),
                DcaPlan(id=3, asset="SOL", amount_usd=50.0, frequency="monthly", day_of_month=8, hour=11,
                        portfolio="primary", paused=True),
                DcaPlan(id=4, asset="BTC", amount_usd=500.0, frequency="weekly", weekday=2, hour=10, portfolio="personal"),
            ]
            for p in plans:
                p.next_run = None if p.paused else nxt + timedelta(days=p.weekday)
                p.last_status = "filled"
                p.created_at = _utc(demo.app_since)
                s.add(p)
            for n, o in enumerate(demo.orders, 1):
                s.add(TradeOrder(
                    client_order_id=f"demo-{n:04d}", plan_id=o["plan"], asset=o["asset"], portfolio=o["portfolio"],
                    product_id=f"{o['asset']}-USD", amount_usd=o["usd"], status="filled",
                    attempts=json.dumps([{"n": 1, "order_id": o["oid"], "mode": "maker", "status": "FILLED",
                                          "price": f"{o['price']:.2f}"}]),
                    filled_base=str(o["qty"]), filled_value=f"{o['usd'] - o['fee']:.2f}", fees=f"{o['fee']:.2f}",
                    avg_price=round(o["price"], 2), created_at=o["ts"], updated_at=o["ts"]))
            for n, sd in enumerate(demo.sends, 1):
                acct = account_id(specs[1]) if sd["asset"] == "BTC" else next(
                    account_id(sp) for sp in specs if sp.asset == sd["asset"])
                s.add(SendRequest(idem=f"demo-send-{n}", asset=sd["asset"], amount=str(sd["qty"]), usd_value=round(sd["usd"], 2),
                                  address="(Ledger receive address)", ledger_account=acct,
                                  coinbase_account_id=demo.primary.accts[sd["asset"]]["id"], entity="me",
                                  coinbase_tx_id=sd["cb_tx"], status="completed", network_hash=sd["hash"],
                                  created_at=sd["ts"], updated_at=sd["ts"]))
            kv("pref:trading_enabled", "1")
            s.commit()

            _other_assets(s, demo, kv)
            _book(s, demo)
            _copilot_transactions(s, demo)
            _budgets(s, demo)
            _history(s, demo)
            from app.services import ledger as book

            book.move_manual_accounts(s)  # the pension and HSA live on the Accounts page since 0.10.1
            kv("schema_version", str(db.SCHEMA_VERSION))
            s.commit()
            summary = {
                "path": str(path), "seed": seed, "as_of": as_of.isoformat(),
                "transactions": st.tx_found, "ledger_accounts": len(demo.ledger),
                "btc": {"jane": demo.btc.balance("jane") / 1e8, "acme": demo.btc.balance("acme") / 1e8},
            }
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.exec_driver_sql("PRAGMA journal_mode=DELETE")  # one self-contained file (it ships with the app)
        with engine.connect() as conn:
            conn.exec_driver_sql("VACUUM")
    finally:
        engine.dispose()
        db.set_engine(old_engine)
    tmp.replace(path)
    for p in (Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm"), Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        p.unlink(missing_ok=True)
    return summary


def _other_assets(s: Session, demo: Demo, kv) -> None:
    """Bank and card accounts (Copilot style), retirement, a pension, real estate and metals. The accounts kept
    by hand on the Accounts page are in `_book`."""
    from app.models import (CopilotAccount, LoanBalance, LoanTerms, ManualAccount, ManualBalance, MetalItem, Property,
                            PropertyEstimate, PropertyTax)

    as_of = demo.as_of
    when = demo.synced_at - timedelta(hours=1, minutes=44)
    kv("plugin:copilot_money", "1")
    kv("copilot_enabled", "1")
    kv("copilot_as_of", when.isoformat())
    copilot = [
        ("cp-chk", "Everyday Checking", "First Harbor Bank", "depository / checking", "cash", 8_412.37),
        ("cp-sav", "High-Yield Savings", "First Harbor Bank", "depository / savings", "cash", 32_150.00),
        ("cp-acme", "Acme Operating ••7730", "Lakeside Business Bank", "depository / checking", "cash", 46_980.12),
        ("cp-card", "Rewards Visa ••1187", "Summit Card Services", "credit / credit card", "credit", 2_318.45),
        ("cp-brk", "Individual Brokerage", "Brightline Investing", "investment / brokerage", "investment", 84_220.60),
        ("cp-401k", "Acme 401(k)", "Northwind Retirement", "investment / 401k", "retirement", 156_480.33),
        ("cp-ira", "Roth IRA", "Brightline Investing", "investment / roth", "retirement", 61_905.10),
        ("cp-mort", "Home Mortgage", "Harbor Home Lending", "loan / mortgage", "loan", 318_744.00),
        ("cp-auto", "Auto Loan", "Summit Credit Union", "loan / auto", "loan", 14_210.88),
        ("cp-cb", "Coinbase", "Coinbase", "investment / crypto exchange", "crypto", 0.0),
    ]
    for cid, name, inst, typ, cat, bal in copilot:
        s.add(CopilotAccount(id=cid, name=name, institution=inst, type=typ, category=cat, balance=bal,
                             excluded_reason="Tracked directly (Coinbase)" if cid == "cp-cb" else None,
                             balance_as_of=when - timedelta(hours=demo.rng.randint(1, 30)), updated_at=when))
    kv("own:acct:copilot:cp-acme", {"include": True, "business": BUSINESS["id"]})

    pension = ManualAccount(name="State Pension (estimated value)", category="retirement", balance=187_400.0,
                            as_of=as_of - timedelta(days=41), remind_days=90,
                            notes="From the annual statement; update each spring")
    hsa = ManualAccount(name="Health Savings Account", category="cash", balance=9_860.0,
                        as_of=as_of - timedelta(days=38), remind_days=90)
    s.add(pension)
    s.add(hsa)
    s.flush()
    for k in range(8):
        d = as_of - timedelta(days=41 + 91 * k)
        s.add(ManualBalance(account_id=pension.id, balance=round(187_400 - 3_150 * k - demo.rng.uniform(0, 600), 2), as_of=d))
    s.add(ManualBalance(account_id=hsa.id, balance=9_860.0, as_of=hsa.as_of))

    home = Property(label="Home", address="1420 Maple Grove Ln, Springfield", purchase_price=468_000.0,
                    purchase_date=date(2019, 6, 14), beds=4, baths=2.5, sqft=2_380,
                    rentcast_value=712_000.0, rentcast_low=668_000.0, rentcast_high=756_000.0,
                    rentcast_at=when - timedelta(days=12), copilot_account_id=None)
    rental = Property(label="Elm Street Rental", address="88 Elm St, Springfield", purchase_price=255_000.0,
                      purchase_date=date(2021, 9, 30), beds=3, baths=2, sqft=1_420,
                      rentcast_value=338_000.0, rentcast_low=315_000.0, rentcast_high=361_000.0,
                      rentcast_at=when - timedelta(days=12))
    s.add(home)
    s.add(rental)
    s.flush()
    # The mortgage's details, for its payoff analysis: a 30-year loan at 4.25%, a little extra every month, and a few
    # balances from old statements.
    first = date(2019, 8, 1)
    s.add(LoanTerms(ref="copilot:cp-mort", rate_pct=4.25, payment=1_841.82, extra=150.0, escrow=540.0, original=374_400.0,
                    first_payment=first, term_months=360, property_id=home.id, payee="Harbor Home Lending"))
    for yr, bal in ((2021, 364_830.18), (2023, 350_610.42), (2025, 334_955.76)):
        s.add(LoanBalance(ref="copilot:cp-mort", date=date(yr, 1, 15), balance=bal))
    # What the homes cost: tax bills from the public record, insurance and dues.
    home.tax_starts = rental.tax_starts = 7
    home.insurance_year, home.hoa_month, home.tax_checked_at = 1_620.0, 45.0, when - timedelta(days=12)
    rental.insurance_year, rental.tax_checked_at = 1_140.0, when - timedelta(days=12)
    for pid, bills in ((home.id, (4_180, 4_260, 4_390, 4_470, 4_610, 4_720, 4_860)), (rental.id, (2_750, 2_810, 2_880, 2_940))):
        for k, amount in enumerate(reversed(bills)):
            s.add(PropertyTax(property_id=pid, year=as_of.year - 1 - k, amount=float(amount), assessed=amount * 95.0,
                              source="record"))
    s.add(PropertyEstimate(property_id=home.id, source="Appraisal", value=705_000.0, as_of=when - timedelta(days=200)))
    s.add(PropertyEstimate(property_id=rental.id, source="Broker opinion", value=345_000.0, as_of=when - timedelta(days=60)))
    kv(f"own:acct:property:{rental.id}", {"include": True, "business": BUSINESS["id"]})

    metals = [  # gross weight per piece: a 1 oz Gold Eagle weighs 1.0909 oz at 0.9167 fine
        ("gold", "Gold Eagle 1 oz", "coin", 6, 1.0909, "ozt", 0.9167, 2019),
        ("gold", "Gold Maple Leaf 1 oz", "coin", 4, 1.0, "ozt", 0.9999, 2021),
        ("gold", "Gold bar 10 g", "bar", 3, 10.0, "g", 0.9999, 2023),
        ("silver", "Silver Eagle 1 oz", "coin", 120, 1.0, "ozt", 0.999, 2020),
        ("silver", "Silver bar 10 oz", "bar", 8, 10.0, "ozt", 0.999, 2022),
    ]
    for metal, product, form, qty, w, unit, purity, year in metals:
        oz = qty * (w / 31.1035 if unit == "g" else w) * purity
        then = {"gold": 1_850.0, "silver": 23.5}[metal] * (1 + (year - 2019) * 0.06)
        s.add(MetalItem(metal=metal, product=product, form=form, quantity=qty, weight=w, weight_unit=unit, purity=purity,
                        purchase_date=date(year, demo.rng.randint(1, 12), demo.rng.randint(1, 28)),
                        cost_usd=round(oz * then * 1.05, 2), location="HS1" if metal == "gold" else "BX2"))
    # Two graded coins, one per holder: made-up certificates, an invoice reference, one market estimate, one
    # cost nobody recorded. Location names live in the stand-in keychain (demo_keychain below), never here.
    for cert, est, cost in (("000123", 4_200.0, None), ("000124", None, 3_150.0)):
        s.add(MetalItem(metal="gold", product="$20 Liberty Head Double Eagle", form="coin", quantity=1, weight=1.075,
                        weight_unit="ozt", purity=0.900, issue="1904", grader="PCGS", grade="MS63", serial=cert,
                        cost_usd=cost, purchase_date=date(2021, 3, 15) if cost else None, market_usd=est,
                        market_as_of=when - timedelta(days=40) if est else None,
                        market_source="Price guide" if est else None, ref_invoice="Acme Coins 1001", ref_line=3,
                        ref_label="MS63", ref_price_usd=3_150.0, ref_match="aligned", location="HS1"))
    from app.models import MetalDoc

    pdf = _sample_pdf(["Acme Coins - sample invoice 1001", "Made-up demo document, not a real invoice.",
                       "Line 3: 2 x 1904 $20 Liberty, PCGS MS63"])
    s.add(MetalDoc(invoice="Acme Coins 1001", filename="Acme Coins 1001.pdf", mime="application/pdf", size=len(pdf),
                   sha256=hashlib.sha256(pdf).hexdigest(), data=pdf, added_at=when - timedelta(days=40)))
    kv("metals:locations", ["BX2", "HS1"])
    kv("metals:spot", {m: {"price": p, "as_of": when.isoformat(), "source": "Demo prices"} for m, p in METALS_NOW.items()})
    kv("metals:spot_checked", "9999999999")  # never refreshed (demo mode makes no network calls anyway)
    s.commit()


def _sample_pdf(lines: list[str]) -> bytes:
    """A one-page PDF with a few lines of Helvetica, built by hand (no PDF library needed)."""
    text = "BT /F1 14 Tf 72 720 Td 18 TL " + " ".join(
        "(" + ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") '" for ln in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            "/Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(text)} >>\nstream\n{text}\nendstream",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def _book(s: Session, demo: Demo) -> None:
    """Accounts Jane keeps by hand on the Accounts page (app/services/ledger.py): a credit union checking and
    savings account with about two years of transactions (enough for the Spending page to compare with a year
    ago), and a brokerage account with holdings. Other banks and
    names than the Copilot-style accounts above, so nothing is counted twice. Its own random stream, so the rest
    of the sample is the same as before."""
    from app.models import BalancePoint, Category, Holding, LedgerAccount, LedgerTx, LedgerTxTag, PayeeMemory, Tag
    from app.services import ledger as book

    rng = random.Random(f"coldbook-demo-book:{demo.seed}")
    as_of = demo.as_of
    start = (as_of - timedelta(days=710)).replace(day=1)
    book.ensure_seeded(s)
    cats, kinds = {}, {}
    for c in s.exec(select(Category)).all():
        parent = s.get(Category, c.parent_id) if c.parent_id else None
        cats[f"{parent.name}/{c.name}" if parent else c.name] = c.id
        kinds[c.id] = c.kind

    chk = LedgerAccount(name="Share Draft Checking", institution="Cedar Valley Credit Union", category="cash",
                        opening_balance=3_240.18, opening_date=start, notes="Household bills account, kept by hand")
    sav = LedgerAccount(name="Rainy Day Savings", institution="Cedar Valley Credit Union", category="cash",
                        opening_balance=11_800.00, opening_date=start)
    brk = LedgerAccount(name="Rollover Brokerage", institution="Pinecrest Securities", category="investment",
                        opening_balance=0.0, opening_date=start, notes="Prices typed in from the monthly statement")
    for a in (chk, sav, brk):
        s.add(a)
    s.flush()
    tags = {n: Tag(name=n, color=c) for n, c in (("Vacation", "#06b6d4"), ("Tax deductible", "#f59e0b"),
                                                  ("Reimbursable", "#8b5cf6"), ("Household", "#84cc16"))}
    for t in tags.values():
        s.add(t)
    s.flush()

    seen: dict[tuple, int] = {}
    made: list[LedgerTx] = []

    def add(acct, day: date, amount: float, payee: str, cat: str | None = None, typ: str | None = None,
            memo: str | None = None, tag: str | None = None) -> LedgerTx | None:
        if not start <= day <= as_of:
            return None
        amount = round(amount, 2)
        key = (acct.id, day, amount, book.normalize_payee(payee))
        seen[key] = seen.get(key, -1) + 1
        when = _utc(day, 12)
        tx = LedgerTx(account_id=acct.id, date=day, amount=amount, payee=payee, memo=memo, category_id=cats.get(cat),
                      # Like the app: the category decides, so money back in a spending category is a refund.
                      type=typ or kinds.get(cats.get(cat)) or ("income" if amount > 0 else "expense"),
                      pending=(as_of - day).days <= 1 and amount < 0,
                      dedupe_hash=book.dedupe_hash(acct.id, day, amount, payee, seen[key]), created_at=when, updated_at=when)
        s.add(tx)
        made.append(tx)
        if tag:
            s.flush()
            s.add(LedgerTxTag(tx_id=tx.id, tag_id=tags[tag].id))
        return tx

    def transfer(src, dst, day: date, amount: float, memo: str | None = None) -> None:
        out = add(src, day, -amount, f"Transfer to {dst.name}", "Transfers", "transfer", memo)
        if out is None:
            return
        back = add(dst, day, amount, f"Transfer from {src.name}", "Transfers", "transfer", memo)
        s.flush()
        out.transfer_pair_id, back.transfer_pair_id = back.id, out.id

    months = []
    y, m = start.year, start.month
    while (y, m) <= (as_of.year, as_of.month):
        months.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    grocers = ["Green Basket Market", "Green Basket Market", "Harvest Co-op", "Corner Pantry"]
    eats = ["Luna Trattoria", "Blue Door Cafe", "Saffron Kitchen", "Bento Corner", "The Daily Grind", "Taqueria Sol"]
    shops = ["Fieldstone Hardware", "Paper & Pine", "Northside Outfitters", "Brightside Pharmacy"]
    for n, (y, m) in enumerate(months):
        last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day

        def d(day: int) -> date:
            return date(y, m, min(day, last))

        for payday in (5, 20):
            add(chk, d(payday), 1_684.20 + (55.0 if n >= 14 else 0.0), "Brightwater Studio payroll", "Income/Salary")
        add(chk, d(1), -1_150.00, "Elmwood Property Mgmt", "Housing/Rent or mortgage", memo="Studio rent")
        add(chk, d(6), -round(rng.uniform(72, 148), 2), "Cedar Valley Power", "Utilities/Electricity & gas")
        add(chk, d(11), -64.99, "Fiberline Internet", "Utilities/Internet & phone")
        add(chk, d(18), -38.00, "Tallgrass Mobile", "Utilities/Internet & phone")
        add(chk, d(9), -121.40, "Prairie Mutual Insurance", "Insurance")
        add(chk, d(3), -15.49, "Streamline TV", "Entertainment/Subscriptions")
        add(chk, d(21), -10.99, "Wavelength Music", "Entertainment/Subscriptions")
        for week in range(4):
            add(chk, d(2 + 7 * week + rng.randint(0, 2)), -round(rng.uniform(58, 139), 2), rng.choice(grocers), "Food/Groceries",
                tag="Household" if rng.random() < 0.12 else None)
        for _ in range(rng.randint(4, 7)):
            add(chk, d(rng.randint(1, last)), -round(rng.uniform(9, 64), 2), rng.choice(eats), "Food/Restaurants")
        for _ in range(rng.randint(2, 3)):
            add(chk, d(rng.randint(1, last)), -round(rng.uniform(28, 61), 2), "Prairie Fuel", "Transport/Fuel")
        for _ in range(rng.randint(1, 3)):
            shop = rng.choice(shops)
            add(chk, d(rng.randint(1, last)), -round(rng.uniform(14, 120), 2), shop,
                "Health" if "Pharmacy" in shop else "Shopping")
        if rng.random() < 0.3:  # not filed yet: something for the "No category" filter to find
            add(chk, d(rng.randint(1, last)), -round(rng.uniform(12, 80), 2), rng.choice(["SQ *Riverside Market", "Online order 4471", "Cash machine"]))
        transfer(chk, sav, d(16), 250.0, "Monthly savings")
        if n % 3 == 2:
            add(chk, d(24), -round(rng.uniform(40, 120), 0), "Riverbend Food Bank", "Gifts & donations", tag="Tax deductible")
        if n % 6 == 4:
            add(chk, d(20), -round(rng.uniform(180, 420), 2), "Lakeshore Auto Care", "Transport", memo="Service and tires")
        if m == 7:
            add(chk, d(12), -486.30, "Skyway Air", "Travel", memo="Flights to the coast", tag="Vacation")
            add(chk, d(19), -612.00, "Driftwood Inn", "Travel", memo="4 nights", tag="Vacation")
            add(chk, d(21), -84.75, "Harbor Fish House", "Food/Restaurants", tag="Vacation")
            transfer(sav, chk, d(10), 900.0, "Vacation fund")
        if m in (3, 10):
            add(chk, d(14), -92.40, "Conference books", "Education", memo="To claim back from the studio", tag="Reimbursable")
            add(chk, d(27), 92.40, "Brightwater Studio", "Education", memo="Expense claim paid", tag="Reimbursable")
        if m == 4:
            add(chk, d(13), -318.00, "State Revenue Dept", "Taxes", memo="Balance due with the return")
        if n % 5 == 3:  # something sent back: the refund comes off Shopping
            add(chk, d(23), 42.50, "Northside Outfitters", "Shopping", memo="Returned boots, refund")
        if m == 12:
            add(chk, d(5), -148.60, "Paper & Pine", "Gifts & donations", memo="Holiday presents", tag="Household")
        add(sav, d(last), round(11_800 * 0.041 / 12 * (1 + n * 0.018), 2), "Dividend (interest)", "Income/Interest")
    s.flush()

    # Statement balances she typed in every quarter: exactly what the transactions add up to on that day.
    for a in (chk, sav):
        for (y, m) in months[2::3]:
            day = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
            if day < as_of:
                s.add(BalancePoint(account_id=a.id, date=day, balance=round(
                    a.opening_balance + sum(t.amount for t in made if t.account_id == a.id and t.date <= day), 2)))
    for tx in sorted(made, key=lambda t: t.date):
        key = book.normalize_payee(tx.payee)
        if tx.category_id and tx.type != "transfer" and key:
            s.merge(PayeeMemory(payee_key=key, payee=tx.payee, category_id=tx.category_id, updated_at=_utc(tx.date, 12)))

    priced = as_of - timedelta(days=6)
    for symbol, name, qty, price, cost in (
            ("VTI", "Total US Stock Market ETF", 62, 291.40, 12_480.00),
            ("VXUS", "Total International Stock ETF", 110, 68.15, 6_215.00),
            ("BND", "Total Bond Market ETF", 85, 73.20, 6_590.00),
            ("SCHD", "US Dividend Equity ETF", 140, 28.90, 3_410.00),
            ("QQQM", "Nasdaq 100 ETF", 20, 212.50, 2_960.00)):
        s.add(Holding(account_id=brk.id, symbol=symbol, name=name, quantity=qty, price=price, price_as_of=priced,
                      cost_basis=cost, updated_at=_utc(priced, 12)))
    s.commit()
    # A big grocery run split by hand: mostly food, some household things and a gift card.
    from app.models import TxSplit
    run = s.exec(select(LedgerTx).where(LedgerTx.account_id == chk.id, LedgerTx.category_id == cats["Food/Groceries"],
                                        LedgerTx.date <= as_of).order_by(LedgerTx.date.desc())).first()
    if run is not None:
        run.amount = -164.37
        s.add(run)
        for n, (cat, amt, memo) in enumerate((("Food/Groceries", -96.12, None), ("Shopping", -43.25, "Kitchen things"),
                                              ("Gifts & donations", -25.00, "Gift card for Jane's niece"))):
            s.add(TxSplit(tx_id=run.id, position=n, category_id=cats.get(cat), amount=amt, memo=memo))
        s.commit()


def _budgets(s: Session, demo: Demo) -> None:
    """Monthly budgets on the busiest spending categories, set eight months back and raised once, so the Budgets tab
    shows categories on pace, ahead of pace and over, a rollover and a budget made of subcategories."""
    from collections import defaultdict as _dd

    from app.models import Budget, Category
    from app.services import budgets as bd
    from app.services import spending

    as_of = demo.as_of
    since = bd.add_months(bd.month_start(as_of), -6)
    rows = spending.load(s, "all", since=since, until=bd.month_start(as_of) - timedelta(days=1)).rows
    per_top: dict[int, float] = _dd(float)
    per_sub: dict[int, float] = _dd(float)
    for r in rows:
        if r.type == "expense" and r.top:
            per_top[r.top] -= r.amount / 6
            if r.sub:
                per_sub[r.sub] -= r.amount / 6
    tops = sorted((cid for cid, v in per_top.items() if v > 20), key=lambda c: -per_top[c])[:7]
    start = bd.add_months(bd.month_start(as_of), -8)
    raised = bd.add_months(bd.month_start(as_of), -3)
    tight = (1.05, 1.05, 1.15, 1.2, 1.25, 1.1, 1.0)
    for n, cid in enumerate(tops):
        kids = [k for k in s.exec(select(Category).where(Category.parent_id == cid)).all() if per_sub.get(k.id, 0) > 20]
        if n == 1 and len(kids) >= 2:  # this one adds up its subcategories' budgets
            for j, k in enumerate(kids):
                s.add(Budget(category_id=k.id, month=start, amount=round(per_sub[k.id] * (1.1 if j else 0.7), -1)))
            continue
        amount = max(10.0, round(per_top[cid] * tight[n % len(tight)], -1))
        s.add(Budget(category_id=cid, month=start, amount=round(amount * 0.9, -1), rollover=n == 3))
        s.add(Budget(category_id=cid, month=raised, amount=amount, rollover=n == 3))
    s.commit()


def _copilot_holdings(docs: dict, as_of: date) -> None:
    """What the Copilot brokerage and 401(k) hold, Copilot's way: a `holdings` list on each account document, the
    `securities` they name, and a year of daily holdings_history (app/plugins/copilot_money/holdings.py). The
    positions add up to the account's balance, and the history ends on today's price. Its own random stream."""
    from app.plugins.copilot_money.reader import FsDoc

    rng = random.Random("coldbook-demo-copilot-holdings")
    funds = {  # account: (balance, [(security id, symbol, name, type, price now, share of the account, yearly drift)])
        "cp-brk": (84_220.60, [("sec-vti", "VTI", "Total US Stock Market ETF", "etf", 291.40, 0.46, 0.14),
                               ("sec-vxus", "VXUS", "Total International Stock ETF", "etf", 68.15, 0.18, 0.06),
                               ("sec-bnd", "BND", "Total Bond Market ETF", "etf", 73.20, 0.14, 0.01),
                               ("sec-aapl", "AAPL", "Apple Inc.", "equity", 248.30, 0.12, 0.22),
                               ("sec-cash", "", "Cash", "cash", 1.0, 0.10, 0.0)]),
        "cp-401k": (156_480.33, [("sec-tdf", "TRGTX", "Target Retirement 2045 Fund", "mutual fund", 38.62, 0.58, 0.09),
                                 ("sec-sp5", "FXAIX", "500 Index Fund", "mutual fund", 214.75, 0.32, 0.16),
                                 ("sec-stv", "SVFXX", "Stable Value Fund", "mutual fund", 1.0, 0.10, 0.0)]),
    }
    docs.setdefault("accounts", [])
    docs.setdefault("securities", [])
    docs.setdefault("history", [])
    seen: set[str] = set()
    for acct, (bal, rows) in funds.items():
        held = []
        for sid, sym, name, typ, price, share, drift in rows:
            qty = round(bal * share / price, 4 if price > 2 else 2)
            cost = round(qty * price / (1 + drift * rng.uniform(1.2, 2.4)), 2) if acct == "cp-401k" else None
            held.append({"security_id": sid, "account_id": acct, "quantity": qty, "institution_price": price,
                         "institution_value": round(qty * price, 2), "cost_basis": cost,
                         "institution_price_as_of": as_of.isoformat(), "iso_currency_code": "USD"})
            if sid not in seen:
                seen.add(sid)
                docs["securities"].append(FsDoc(f"securities/{sid}", {
                    "security_id": sid, "ticker_symbol": sym or None, "name": name, "type": typ,
                    "is_cash_equivalent": typ == "cash" or price == 1.0, "current_price": price,
                    "close_price": price, "iso_currency_code": "USD"}, None))
            if price == 1.0:
                continue  # cash and stable value: no history worth comparing
            # A year of daily prices walking back from today's, and the shares: a buy two months ago.
            days = [as_of - timedelta(days=k) for k in range(0, 380)]
            p, path = price, {}
            for d in days:
                path[d] = p
                p = max(1.0, p / (1 + drift / 365 + rng.gauss(0, 0.009)))
            bought = as_of - timedelta(days=61)
            by_month: dict[str, dict] = {}
            for d, px in path.items():
                q = qty if d >= bought or sym not in ("VTI", "TRGTX") else round(qty * 0.9, 4)
                ms = int(datetime(d.year, d.month, d.day, 5, tzinfo=timezone.utc).timestamp() * 1000)
                by_month.setdefault(d.strftime("%Y-%m"), {})[str(ms)] = {"price": round(px, 4), "quantity": q}
            for month, hist in by_month.items():
                docs["history"].append(FsDoc(
                    f"items/demo-item-1/accounts/{acct}/holdings_history/{sid}/history/{month}",
                    {"history": hist, "id": f"{acct}-{sid}"}, None))
        docs["accounts"].append(FsDoc(f"items/demo-item-1/accounts/{acct}", {"holdings": held}, None))


def _copilot_transactions(s: Session, demo: Demo) -> None:
    """The Copilot plugin's "Also bring in transactions", switched on: about four months of Copilot-style documents
    for the Copilot checking account and card, run through the plugin's own mirror
    (app/plugins/copilot_money/transactions.py), so the Accounts page shows locked Copilot rows next to the ones kept
    by hand. Amounts are written Copilot's way (money out positive). Its own random stream."""
    from app.models import Setting, TxOverlay
    from app.plugins.copilot_money import transactions as cptx
    from app.plugins.copilot_money.reader import FsDoc

    rng = random.Random(f"coldbook-demo-copilot-tx:{demo.seed}")
    as_of = demo.as_of
    start = as_of - timedelta(days=120)
    cats = {"cc-food": ("Food & Drink", None), "cc-groc": ("Groceries", "cc-food"), "cc-rest": ("Restaurants", "cc-food"),
            "cc-shop": ("Shopping", None), "cc-bills": ("Bills & Utilities", None), "cc-car": ("Car & Transport", None),
            "cc-fun": ("Entertainment", None), "cc-travel": ("Travel & Vacation", None), "cc-pay": ("Paychecks", None),
            "cc-reimb": ("Reimbursed", None)}
    docs: dict[str, list[FsDoc]] = {"categories": [], "tags": [], "transactions": [], "balance_history": []}
    # Copilot gives each category an emoji and a color (and a lighter `bg_color`), and each tag a `hex_color`.
    looks = {"cc-food": ("🍔", "#F59E0B"), "cc-groc": ("🛒", None), "cc-rest": ("🍝", None), "cc-shop": ("🛍️", "#EC4899"),
             "cc-bills": ("🧾", "#0EA5E9"), "cc-car": ("🚙", "#3B82F6"), "cc-fun": ("🍿", "#8B5CF6"),
             "cc-travel": ("🏝️", "#14B8A6"), "cc-pay": ("💸", "#22C55E"), "cc-reimb": ("↩️", "#64748B")}
    for cid, (name, parent) in cats.items():
        f = {"name": name, "excluded": cid == "cc-reimb", "emoji": looks[cid][0]}
        if looks[cid][1]:
            f["color"] = looks[cid][1]
        if parent:
            f["parent_category_id"] = parent
        docs["categories"].append(FsDoc(f"users/demo-user/categories/{cid}", f, None))
    for tid, name, color in (("ct-vac", "Vacation", "#06B6D4"), ("ct-biz", "Business", "#6366F1")):
        docs["tags"].append(FsDoc(f"users/demo-user/tags/{tid}", {"name": name, "hex_color": color, "color_name": "custom"}, None))
    n = 0

    def tx(acct: str, day: date, amount: float, name: str, cat: str | None = None, typ: str = "regular", **kw) -> str | None:
        nonlocal n
        if not start <= day <= as_of:
            return None
        n += 1
        tid = f"demo-cptx-{n:04d}"
        f = {"transaction_id": tid, "account_id": acct, "date": day.isoformat(), "amount": round(amount, 2),
             "name": name, "type": typ, "pending": (as_of - day).days <= 1 and amount > 0 and typ == "regular",
             "user_deleted": False, "plaid_deleted": False, "category_id": cat, **kw}
        docs["transactions"].append(FsDoc(f"items/demo-item-1/accounts/{acct}/transactions/{tid}", f, None))
        return tid

    grocers = ["FRESH FIELDS MKT", "Maple Street Grocer", "Harvest Co-op"]
    eats = ["Lantern Noodle Bar", "Copper Kettle Diner", "Olive & Vine", "Sunrise Bagels"]
    d0 = start.replace(day=1)
    months = sorted({(d0 + timedelta(days=k)).replace(day=1) for k in range(0, (as_of - d0).days + 1)})
    for first in months:
        last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)

        def day(k: int) -> date:
            return first.replace(day=min(k, last.day))

        tx("cp-chk", day(1), -2_310.00, "Northwind Consulting PAYROLL", "cc-pay", "income")
        tx("cp-chk", day(15), -2_310.00, "Northwind Consulting PAYROLL", "cc-pay", "income")
        tx("cp-chk", day(4), round(rng.uniform(88, 140), 2), "Harbor City Water & Power", "cc-bills")
        tx("cp-chk", day(9), 54.99, "Brightwave Wireless", "cc-bills")
        for week in range(4):
            g = rng.choice(grocers)
            tx("cp-chk", day(3 + 7 * week + rng.randint(0, 2)), round(rng.uniform(46, 128), 2), g.upper(), "cc-groc",
               name_override=g.title() if g.isupper() else None)
        for _ in range(rng.randint(2, 4)):
            tx("cp-card", day(rng.randint(1, last.day)), round(rng.uniform(12, 68), 2), rng.choice(eats), "cc-rest")
        for _ in range(rng.randint(1, 3)):
            tx("cp-card", day(rng.randint(1, last.day)), round(rng.uniform(18, 140), 2),
               rng.choice(["Northside Outfitters", "Paper & Pine", "Gadget Barn"]), "cc-shop")
        tx("cp-card", day(rng.randint(2, 26)), round(rng.uniform(34, 62), 2), "Quickfill Gas", "cc-car")
        tx("cp-card", day(12), 15.99, "Streamline TV", "cc-fun")
        # Paying the card off from checking: both sides are in Copilot's data, and are paired as one transfer.
        pay = round(rng.uniform(380, 720), 2)
        tx("cp-chk", day(22), pay, "Summit Card Services payment", typ="internal_transfer")
        tx("cp-card", day(23), -pay, "Payment, thank you", typ="internal_transfer")
    # A trip on the card, tagged; a refund; a work dinner Copilot leaves out of the budget; a split grocery run;
    # something deleted in Copilot (left out).
    trip = as_of - timedelta(days=52)
    tx("cp-card", trip, 412.80, "Skyway Air", "cc-travel", tag_ids=["ct-vac"], user_note="Flights for the coast trip")
    tx("cp-card", trip + timedelta(days=9), 286.40, "Seabreeze Hotel", "cc-travel", tag_ids=["ct-vac"])
    tx("cp-card", as_of - timedelta(days=30), -42.50, "Northside Outfitters", "cc-shop", name_override="Northside Outfitters refund")
    tx("cp-card", as_of - timedelta(days=18), 96.20, "Olive & Vine", "cc-reimb", tag_ids=["ct-biz"],
       user_note="Client dinner, claimed back")
    parent = tx("cp-chk", as_of - timedelta(days=11), 148.30, "Warehouse Club", "cc-shop",
                children_transaction_ids=["demo-cptx-split-a", "demo-cptx-split-b"])
    for tid, amt, cat in (("demo-cptx-split-a", 101.10, "cc-groc"), ("demo-cptx-split-b", 47.20, "cc-shop")):
        docs["transactions"].append(FsDoc(f"items/demo-item-1/accounts/cp-chk/transactions/{tid}", {
            "transaction_id": tid, "account_id": "cp-chk", "date": (as_of - timedelta(days=11)).isoformat(),
            "amount": amt, "name": "Warehouse Club", "type": "regular", "pending": False, "user_deleted": False,
            "plaid_deleted": False, "category_id": cat, "parent_transaction_id": parent}, None))
    tx("cp-chk", as_of - timedelta(days=6), 19.99, "Duplicate charge", "cc-shop", user_deleted=True)

    _copilot_holdings(docs, as_of)
    s.merge(Setting(key=cptx.SETTING, value="1"))
    s.flush()
    cptx.Mirror(s, docs, today=as_of).run()
    # A note of your own on one of the locked rows: kept apart, so it survives Copilot being read again.
    s.merge(TxOverlay(source="copilot", source_ref="demo-cptx-0003", note="Paid on time", tags='["Household"]',
                      updated_at=_utc(as_of, 9)))
    s.commit()


def _history(s: Session, demo: Demo) -> None:
    """The net worth history (app/services/history.py): today's snapshot, the past rebuilt by the app's own
    backfill (crypto from the invented transactions and prices, the pension from its balance history), and made-up
    paths for what has no history to rebuild from (bank and card accounts, properties, metals). Every path ends
    exactly at today's value. Its own random stream, so the rest of the sample is the same as before."""
    from app import demo as demo_mode
    from app.models import Snapshot
    from app.services import accounts, history

    from app.services import ledger as book

    as_of = demo.as_of
    keychain, book_today = accounts.keychain, book.today
    accounts.keychain = demo_mode.DemoKeychain()  # account names and Coinbase "connected", as demo mode shows them
    book.today = lambda: as_of  # the hand-kept accounts are valued on the sample's own date
    try:
        history.backfill(s, prices=demo.prices, today_=as_of, tz=timezone.utc)
        history.take_snapshot(s, day=as_of, prices=demo.prices)
    finally:
        accounts.keychain, book.today = keychain, book_today
    days = sorted({d for d in s.exec(select(Snapshot.day).where(Snapshot.backfilled == True)).all()})  # noqa: E712
    for r in s.exec(select(Snapshot).where(Snapshot.kind == "property", Snapshot.backfilled == True)).all():  # noqa: E712
        s.delete(r)  # two dated estimates would make a staircase; the sample gets a smooth path instead
    s.flush()
    if not days:
        return
    rng = random.Random(f"coldbook-demo-history:{demo.seed}")
    span = (as_of - days[0]).days

    def wander(vol: float) -> list[float]:
        """A smooth random walk indexed by days before today, 0 today."""
        n, out = 0.0, [0.0]
        for _ in range(span):
            n = 0.97 * n + rng.gauss(0, vol)
            out.append(n)
        return out

    def cycle(d: date) -> float:  # a card balance builds up over the month and is paid off
        return 0.45 + ((d.day + 10) % 30) / 30

    now = s.exec(select(Snapshot).where(Snapshot.day == as_of, Snapshot.kind.in_(("copilot", "property", "metals")))
                 .order_by(Snapshot.kind, Snapshot.ref)).all()
    for item in now:
        # (growth a year, day-to-day movement): how much smaller the value was a year earlier, and how bumpy.
        growth, vol = {"cash": (0.05, 0.012), "investment": (0.09, 0.006), "retirement": (0.12, 0.005),
                       "property": (0.045, 0.0006), "metals": (0.20, 0.007), "credit": (0.0, 0.0),
                       "loan": (0.0, 0.0)}.get(item.category, (0.0, 0.0))
        if item.ref == "copilot:cp-chk":
            growth, vol = 0.0, 0.035  # a checking account goes up and down around the same level
        noise = wander(vol)
        for d in days:
            back = (as_of - d).days
            m = exp(-growth * back / 365 + noise[back])
            if item.category == "credit":
                m = cycle(d) / cycle(as_of)
            elif item.ref == "copilot:cp-auto":
                m = min(2.4, 1 + 450 * back / 30.4 / abs(item.value_usd))  # paid down by about $450 a month
            elif item.category == "loan":
                m = 1 + 0.021 * back / 365  # a mortgage shrinks slowly
            price = round(item.price * m, 2) if item.price else None
            s.add(Snapshot(day=d, kind=item.kind, ref=item.ref, label=item.label, category=item.category,
                           asset=item.asset, quantity=item.quantity, price=price,
                           value_usd=round(item.value_usd * m, 2), backfilled=True))
    # The brokerage account kept by hand has holdings and no past prices: a made-up path like the ones above, from
    # its own random stream. (The checking and savings accounts were rebuilt from their transactions by backfill.)
    rng = random.Random(f"coldbook-demo-history-book:{demo.seed}")
    have = {r for r in s.exec(select(Snapshot.ref).where(Snapshot.kind == "ledger", Snapshot.backfilled == True)).all()}  # noqa: E712
    for item in s.exec(select(Snapshot).where(Snapshot.day == as_of, Snapshot.kind == "ledger").order_by(Snapshot.ref)).all():
        if item.ref in have:
            # Rebuilt from the day of its first transaction. Before that the account still existed, so the chart
            # carries on backwards from that first value rather than stepping up on the day the records begin.
            first = s.exec(select(Snapshot).where(Snapshot.ref == item.ref, Snapshot.backfilled == True)  # noqa: E712
                           .order_by(Snapshot.day)).first()
            noise = wander(0.012)
            base = noise[(as_of - first.day).days]
            for d in days:
                if d >= first.day:
                    continue
                back = (as_of - d).days
                s.add(Snapshot(day=d, kind=item.kind, ref=item.ref, label=item.label, category=item.category,
                               asset=item.asset, backfilled=True,
                               value_usd=round(first.value_usd * exp(-0.04 * (first.day - d).days / 365 + noise[back] - base), 2)))
            continue
        noise = wander(0.006)
        for d in days:
            back = (as_of - d).days
            s.add(Snapshot(day=d, kind=item.kind, ref=item.ref, label=item.label, category=item.category, asset=item.asset,
                           value_usd=round(item.value_usd * exp(-0.09 * back / 365 + noise[back]), 2), backfilled=True))
    s.commit()

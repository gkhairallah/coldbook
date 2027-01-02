"""Unified, multi-asset data model.

Amounts are integers in each asset's *base unit* (see app/assets.py), so balances and cost basis
never suffer floating-point drift: BTC/LTC satoshis (1e-8), ETH gwei (1e-9), SOL lamports (1e-9),
XRP drops (1e-6). The API layer converts to whole coins for display.

`amount_base` is always a positive magnitude; the direction comes from `tx_type`:
    +  BUY, TRANSFER_IN
    -  SELL, TRANSFER_OUT
    0  SELF_TRANSFER (only the fee leaves the wallet)
    -  FEE (fee-only rows, e.g. a failed or token-only transaction)
`fee_base` is charged to this wallet only when this wallet paid it.
"""
from __future__ import annotations

import datetime as _dt
from datetime import date, datetime, timezone
from enum import Enum

from sqlalchemy import Index, UniqueConstraint, text
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Source(str, Enum):
    LEDGER = "ledger"
    COINBASE = "coinbase"


class TxType(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    TRANSFER_IN = "TRANSFER_IN"
    TRANSFER_OUT = "TRANSFER_OUT"
    SELF_TRANSFER = "SELF_TRANSFER"
    FEE = "FEE"


INFLOW = {TxType.BUY, TxType.TRANSFER_IN}
OUTFLOW = {TxType.SELL, TxType.TRANSFER_OUT, TxType.FEE}


class Transaction(SQLModel, table=True):
    """One row per (source, asset, tx_hash). The same on-chain hash can legitimately appear twice:
    as a Coinbase withdrawal and as the matching Ledger deposit. Phase 2 links them via
    `linked_transaction_id` so cost basis carries over instead of being counted twice.
    For account-based chains (ETH/SOL/XRP) one row covers all of your accounts on that chain,
    so a transfer between two of your own accounts is a single SELF_TRANSFER."""

    __table_args__ = (UniqueConstraint("source", "asset", "tx_hash", name="uq_source_asset_tx_hash"),)

    id: int | None = Field(default=None, primary_key=True)
    asset: str = Field(index=True, default="BTC")
    tx_hash: str = Field(index=True)
    timestamp_utc: datetime = Field(index=True)
    source: Source = Field(index=True)
    tx_type: TxType = Field(index=True)
    amount_base: int = 0
    fiat_value_usd: float | None = None
    fee_base: int = 0
    fee_usd: float | None = None
    notes: str | None = None
    accounts: str | None = None  # Ledger rows: JSON {account fingerprint: signed change in base units, fee included}

    confirmed: bool = True
    block_height: int | None = None
    usd_price: float | None = None  # asset/USD price used for the fiat values above
    linked_transaction_id: int | None = Field(default=None, foreign_key="transaction.id")  # Phase 2
    external_id: str | None = None  # e.g. Coinbase fill/order id (Phase 2)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class WalletAddress(SQLModel, table=True):
    """Addresses of each Ledger account. For xpub assets (BTC, LTC) these are derived, with
    chain 0 = receive and 1 = change. Account-based assets (ETH, SOL, XRP) have exactly one row
    (chain 0, index 0) whose funded/spent columns hold the current balance in base units."""

    __table_args__ = (UniqueConstraint("account", "chain", "index", name="uq_account_chain_index"),)

    id: int | None = Field(default=None, primary_key=True)
    address: str = Field(index=True, unique=True)
    asset: str = Field(index=True, default="BTC")
    account: str = Field(index=True)  # non-reversible key fingerprint, never the key itself
    script_type: str = "p2wpkh"
    chain: int
    index: int
    tx_count: int = 0  # confirmed tx count, as last seen by the indexer
    synced_tx_count: int = 0  # confirmed tx count when this address's history was last saved
    funded_sat: int = 0
    spent_sat: int = 0
    last_checked: datetime | None = None


class TokenBalance(SQLModel, table=True):
    """A dollar stablecoin (USDT, USDC; app/assets.py STABLECOINS) on a Ledger Ethereum account, in the token's base
    units. A row exists once the account has held the token. Derived from the blockchain by the sync."""

    __table_args__ = (UniqueConstraint("account", "asset", name="uq_token_account_asset"),)

    id: int | None = Field(default=None, primary_key=True)
    account: str = Field(index=True)  # the Ethereum account's fingerprint, as in WalletAddress.account
    asset: str = Field(index=True)
    balance: int = 0
    last_checked: datetime | None = None


class SyncState(SQLModel, table=True):
    """One row per source. Holds the status shown in the UI."""

    source: Source = Field(primary_key=True)
    status: str = "idle"  # idle | running | ok | partial | offline | error
    message: str | None = None
    last_started: datetime | None = None
    last_finished: datetime | None = None
    last_success: datetime | None = None
    addresses_scanned: int = 0
    tx_found: int = 0


class Setting(SQLModel, table=True):
    """Small key/value store for app state (never secrets)."""

    key: str = Field(primary_key=True)
    value: str


class PriceCache(SQLModel, table=True):
    """Historical asset/USD, one row per asset per UTC hour."""

    asset: str = Field(primary_key=True)
    hour_utc: datetime = Field(primary_key=True)
    usd: float


# ---------------------------------------------------------------------------
# Cost basis scaffolding (filled once Coinbase buy prices are imported in Phase 2)
# ---------------------------------------------------------------------------


class CostBasisMethod(str, Enum):
    FIFO = "FIFO"
    HIFO = "HIFO"


class TaxLot(SQLModel, table=True):
    """A parcel of BTC acquired at a known USD cost. Self-transfers move a lot between
    locations (Coinbase -> Ledger) without disposing of it, so `location` changes but
    acquisition date and cost stay the same."""

    id: int | None = Field(default=None, primary_key=True)
    acquired_transaction_id: int = Field(foreign_key="transaction.id", index=True)
    acquired_at: datetime = Field(index=True)
    asset: str = Field(index=True, default="BTC")
    location: Source
    amount_base: int
    remaining_base: int
    cost_usd: float  # total cost incl. acquisition fees
    notes: str | None = None

    @property
    def unit_cost_usd(self) -> float:
        from app.assets import ASSETS

        units = self.amount_base / ASSETS[self.asset].base
        return self.cost_usd / units if units else 0.0


class LotDisposal(SQLModel, table=True):
    """Links part of a lot to the transaction that disposed of it (SELL, or a fee paid in BTC)."""

    id: int | None = Field(default=None, primary_key=True)
    lot_id: int = Field(foreign_key="taxlot.id", index=True)
    disposal_transaction_id: int = Field(foreign_key="transaction.id", index=True)
    amount_base: int
    proceeds_usd: float
    cost_basis_usd: float
    method: CostBasisMethod
    disposed_at: datetime


# ---------------------------------------------------------------------------
# Phase 3: buying, DCA and sends through Coinbase (separate write keys, see app/services/trading.py)
# ---------------------------------------------------------------------------


class DcaPlan(SQLModel, table=True):
    """A recurring buy. Times are local (the Mac's time zone); next_run is stored in UTC."""

    id: int | None = Field(default=None, primary_key=True)
    asset: str = "BTC"
    funding: str = "USD"  # USD | USDC
    portfolio: str = "primary"  # Coinbase portfolio it buys in (primary | personal | business)
    amount_usd: float = 0.0
    frequency: str = "weekly"  # daily | weekly | biweekly | monthly
    weekday: int = 0  # 0 = Monday (weekly, biweekly)
    day_of_month: int = 1  # 1-28 (monthly)
    hour: int = 9
    minute: int = 0
    mode: str = "maker"  # maker (post-only limit at the bid) | market
    fallback: str = "market"  # maker only: market | reprice
    paused: bool = False
    next_run: datetime | None = None
    last_run: datetime | None = None
    last_status: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class TradeOrder(SQLModel, table=True):
    """One buy the user asked for (by hand or from a DCA plan). A maker buy can take several Coinbase
    orders (reprices, then maybe a market order for the rest); each is kept in `attempts` (JSON)."""

    id: int | None = Field(default=None, primary_key=True)
    client_order_id: str = Field(unique=True)  # idempotency key; attempt n uses "<id>-<n>"
    plan_id: int | None = Field(default=None, index=True)
    asset: str
    funding: str = "USD"
    portfolio: str = "primary"  # Coinbase portfolio the order was placed in (primary | personal | business)
    product_id: str
    amount_usd: float
    mode: str = "maker"
    fallback: str = "market"
    status: str = Field(default="working", index=True)  # working | filled | partial | cancelled | failed
    attempts: str = "[]"
    filled_base: str = "0"  # decimal string, sum over attempts
    filled_value: str = "0"  # quote currency spent (excl. fees)
    fees: str = "0"
    avg_price: float | None = None
    error: str | None = None
    deadline: datetime | None = None  # when the current maker attempt is cancelled
    created_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow)


class PortfolioMove(SQLModel, table=True):
    """Funds moved between two Coinbase portfolios (e.g. Primary -> Personal): instant, free, not a sale.
    Each move changes which owner holds the funds, so it always carries a note. The CoinbaseTx ids of both
    legs are filled in by the sync once Coinbase reports them (see app/services/moves.py match_legs)."""

    id: int | None = Field(default=None, primary_key=True)
    idem: str = Field(unique=True)  # one move per click, even if the request is retried
    source: str  # portfolio slot: primary | personal
    target: str
    currency: str  # USD, USDC, BTC, ...
    amount: str  # decimal string, in `currency`
    usd_value: float | None = None
    note: str
    status: str = Field(default="completed", index=True)  # completed | failed | unconfirmed (answer lost; see moves.match_legs)
    error: str | None = None
    source_tx_id: str | None = None  # CoinbaseTx id of the outgoing leg (source portfolio)
    target_tx_id: str | None = None  # CoinbaseTx id of the incoming leg (target portfolio)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow)


class SendRequest(SQLModel, table=True):
    """A send from Coinbase to one of the user's own Ledger addresses."""

    id: int | None = Field(default=None, primary_key=True)
    idem: str = Field(unique=True)
    asset: str
    amount: str  # decimal string, in the coin
    usd_value: float | None = None
    address: str
    ledger_account: str  # account fingerprint (never the xpub)
    coinbase_account_id: str
    portfolio: str = "primary"  # Coinbase account it left from: primary | business (each login's default)
    entity: str | None = None  # whose coins: "me" or a business id (Settings → Ownership)
    coinbase_tx_id: str | None = None
    status: str = Field(default="pending", index=True)  # pending | completed | failed | cancelled
    network_hash: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# Coinbase (Phase 2): raw read-only mirror of the Coinbase App API (v2)
# ---------------------------------------------------------------------------


class CoinbaseAccount(SQLModel, table=True):
    """One Coinbase wallet (one per currency, incl. the USD cash wallet). Amounts are decimal strings."""

    id: str = Field(primary_key=True)  # Coinbase account uuid
    currency: str = Field(index=True)
    portfolio: str = Field(default="primary", index=True)  # Coinbase portfolio slot: primary | personal | business
    name: str | None = None
    kind: str | None = None  # wallet | fiat | vault
    balance: str = "0"
    tx_checked: datetime | None = None
    updated_at: datetime = Field(default_factory=utcnow)


class CoinbaseTx(SQLModel, table=True):
    """Every Coinbase transaction as Coinbase reports it, for any currency (incl. USD deposits)."""

    id: str = Field(primary_key=True)  # Coinbase transaction uuid
    account_id: str = Field(index=True)
    currency: str = Field(index=True)
    portfolio: str = Field(default="primary", index=True)  # Coinbase portfolio slot: primary | personal | business
    type: str = Field(index=True)  # buy, sell, send, receive, advanced_trade_fill, fiat_deposit, trade, ...
    status: str = "completed"
    amount: str = "0"  # signed, in `currency`
    native_usd: float | None = None  # signed USD value from Coinbase
    created_at: datetime = Field(index=True)
    title: str | None = None
    subtitle: str | None = None
    network_hash: str | None = Field(default=None, index=True)
    network_fee: str | None = None
    network_fee_currency: str | None = None
    side: str | None = None  # BUY / SELL (advanced trade fills)
    product_id: str | None = None
    order_id: str | None = Field(default=None, index=True)  # Advanced Trade order this fill belongs to
    fill_price: float | None = None
    commission: float | None = None  # in the quote currency (usually USD)


# ---------------------------------------------------------------------------
# Taxes: your own inputs. Everything else in a tax report is computed from the rows above.
# ---------------------------------------------------------------------------


class TaxImport(SQLModel, table=True):
    """A row imported from a CSV (Coinbase Pro fills or statements, Coinbase transaction history,
    or a hand-made file) for history the Coinbase API no longer returns."""

    id: str = Field(primary_key=True)  # stable hash of the source row, so re-importing is harmless
    file_name: str
    wallet: str  # "Coinbase", "Coinbase Pro", ...
    kind: str  # BUY | SELL | INCOME | IN | OUT
    asset: str = Field(index=True)
    qty: str  # positive decimal string
    usd: float | None = None  # BUY: total cost incl. fees; SELL: net proceeds; INCOME: value received
    ts: datetime = Field(index=True)
    ref: str | None = None  # trade / transfer id from the file
    network_hash: str | None = None
    note: str | None = None
    imported_at: datetime = Field(default_factory=utcnow)


class ManualBasis(SQLModel, table=True):
    """Your own record of where coins with no purchase on file came from: part (or all) of one
    incoming transfer or uncovered sale, with its original purchase date and cost."""

    id: int | None = Field(default=None, primary_key=True)
    event_key: str = Field(index=True)
    qty: str
    acquired_on: datetime
    cost_usd: float
    note: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class TaxImportFile(SQLModel, table=True):
    """The original CSV exactly as you imported it, so it can be downloaded again later."""

    file_name: str = Field(primary_key=True)
    text: str
    format: str | None = None
    imported_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# Copilot Money (read-only, from the Copilot Mac app's local data): bank, investment, credit, loans
# ---------------------------------------------------------------------------


class CopilotAccount(SQLModel, table=True):
    """One account as Copilot Money reports it. Rebuilt by every sync; your include/exclude
    choices are kept separately in `setting` (copilot_include:<id>)."""

    id: str = Field(primary_key=True)
    name: str
    institution: str | None = None
    type: str | None = None  # Copilot's own type/subtype text
    category: str = "other"  # cash | investment | credit | loan | crypto | other
    balance: float = 0.0  # as Copilot reports it (debts may be positive)
    currency: str = "USD"
    hidden: bool = False
    excluded_reason: str | None = None  # set when the dashboard already tracks it directly (Coinbase, Ledger)
    balance_as_of: datetime | None = None  # when Copilot last refreshed this balance
    updated_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# Real estate: your properties and their value estimates (your own data, never rebuilt)
# ---------------------------------------------------------------------------


class Property(SQLModel, table=True):
    """A home or other property counted in net worth. Its value is your override when set, otherwise
    the median of its estimates: Zillow (through Copilot, when linked), RentCast and any you add."""

    id: int | None = Field(default=None, primary_key=True)
    label: str
    address: str | None = None
    copilot_account_id: str | None = Field(default=None, index=True)  # a Copilot real-estate account
    override_value: float | None = None
    override_note: str | None = None
    rentcast_value: float | None = None
    rentcast_low: float | None = None
    rentcast_high: float | None = None
    rentcast_at: datetime | None = None
    rentcast_error: str | None = None
    rentcast_subject: str | None = None  # JSON: the beds/baths/sq ft RentCast valued (from public records)
    beds: float | None = None  # your corrections, sent to RentCast when set
    baths: float | None = None
    sqft: int | None = None
    purchase_price: float | None = None  # last sale, carried forward with the FHFA house price index
    purchase_date: date | None = None
    hpi_cbsa: str | None = None  # FHFA metro area id, e.g. 12420 = Austin-Round Rock-San Marcos, TX
    hpi_value: float | None = None
    hpi_detail: str | None = None  # JSON: factor, quarters, metro name
    excluded_sources: str | None = None  # JSON list of estimate keys left out of the median
    # What it costs to own (app/services/home_costs.py)
    tax_match: str | None = None  # words in the payee of its property tax payments, separated by commas
    insurance_match: str | None = None  # the same for its insurance
    tax_starts: int | None = None  # month the county's tax year starts in; None = the usual one for its state
    insurance_year: float | None = None  # typed in; otherwise taken from the payments found
    hoa_month: float | None = None
    tax_checked_at: datetime | None = None  # when its public tax record was last looked up
    tax_error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class PropertyEstimate(SQLModel, table=True):
    """An estimate you entered yourself (Redfin, Realtor.com, an appraisal, ...)."""

    id: int | None = Field(default=None, primary_key=True)
    property_id: int = Field(index=True, foreign_key="property.id")
    source: str
    value: float
    low: float | None = None
    high: float | None = None
    as_of: datetime = Field(default_factory=utcnow)


class PropertyTax(SQLModel, table=True):
    """One year's property tax bill: from the public record, or typed in (which wins). Your own data."""

    __table_args__ = (UniqueConstraint("property_id", "year", "source", name="uq_propertytax"),)

    id: int | None = Field(default=None, primary_key=True)
    property_id: int = Field(index=True, foreign_key="property.id")
    year: int
    amount: float
    assessed: float | None = None  # the assessed value it was worked out from
    source: str = "yours"  # yours | record


class ManualAccount(SQLModel, table=True):
    """A balance you enter yourself (e.g. a pension). Your own data: never rebuilt."""

    id: int | None = Field(default=None, primary_key=True)
    name: str
    category: str = "retirement"  # retirement | investment | cash | other | loan
    balance: float = 0.0
    as_of: date | None = None
    remind_days: int = 90  # flag the balance as needing an update after this many days (0 = never)
    counted: bool = True  # counted in the net worth total
    notes: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class ManualBalance(SQLModel, table=True):
    """History of a manual account's balance, one row per update."""

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(index=True)
    balance: float
    as_of: date
    created_at: datetime = Field(default_factory=utcnow)


class MetalItem(SQLModel, table=True):
    """Physical gold, silver, platinum or palladium you own. Your own data: never rebuilt; columns added later are
    nullable and added in place (app/db.py). A graded coin is one row per holder (quantity 1).
    Pure metal = quantity × gross weight (troy oz) × purity, the only way metal content is worked out.
    Value = your market estimate when you entered one (it already includes the metal), else pure oz × spot ×
    (1 + premium). Invoice fields (ref_*) are evidence only: they never set what you paid."""

    __table_args__ = (
        # The same grading-service certificate can't be in the inventory twice. Uncertified twins are fine.
        Index("uq_metalitem_cert", "grader", "serial", unique=True,
              sqlite_where=text("grader IS NOT NULL AND serial IS NOT NULL")),
    )

    id: int | None = Field(default=None, primary_key=True)
    metal: str = "gold"  # gold | silver | platinum | palladium
    product: str = ""  # e.g. "American Gold Eagle 1 oz"
    form: str = "coin"  # coin | bar | round | other
    quantity: float = 1.0
    weight: float = 1.0  # gross weight of one piece
    weight_unit: str = "ozt"  # ozt | g | kg
    purity: float = 0.999  # fineness, 0-1
    premium_pct: float = 0.0  # optional collector premium over melt value
    purchase_date: date | None = None
    cost_usd: float | None = None  # total paid for all pieces
    location: str | None = None  # a location code ("HV1"); the name it stands for is kept in the OS keychain
    notes: str | None = None
    # Coin details (0.12.0)
    issue: str | None = None  # year and mintmark as on the holder: "1883-S", "1901", "1910-?" (mark unreadable)
    grader: str | None = None  # PCGS, NGC, ...; empty = raw coin or bar
    grade: str | None = None  # exactly as written: "MS64+"
    serial: str | None = None  # certificate or bar serial, text so leading zeros survive
    tag: str | None = None  # your own short label (tray position, photo id)
    # Market estimate for all pieces in the row, metal included (replaces premium_pct when set)
    market_usd: float | None = None
    market_as_of: date | None = None
    market_source: str | None = None
    # Invoice evidence (never copied into cost_usd)
    pcgs_no: str | None = None  # PCGS coin number, for price-guide lookups by grade
    ref_invoice: str | None = None  # dealer and order, e.g. "Acme Coins 1001"
    ref_line: int | None = None
    ref_label: str | None = None  # the invoice's own wording for the line, e.g. "MS63*"
    ref_price_usd: float | None = None  # reference price per piece
    ref_match: str | None = None  # aligned | probable | printed_only | unmatched
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# History: what every counted item was worth, one row per item per day (your own data, never rebuilt)
# ---------------------------------------------------------------------------



class MetalDoc(SQLModel, table=True):
    """A source document (invoice PDF or photo) for a metals invoice, kept inside the database so it travels with
    every backup. User data: never dropped by a schema change."""

    id: int | None = Field(default=None, primary_key=True)
    invoice: str = Field(index=True)  # the items' `ref_invoice`, e.g. "Acme Coins 1001"
    filename: str
    mime: str
    size: int
    sha256: str = Field(index=True)
    data: bytes
    note: str | None = None
    added_at: datetime = Field(default_factory=utcnow)

class Snapshot(SQLModel, table=True):
    """The value of one net worth item on one local calendar day (see app/services/history.py).
    Always the FULL value (the All view); your share is applied when the history is read. Liabilities
    are negative. A later snapshot on the same day updates the row in place."""

    __table_args__ = (UniqueConstraint("day", "kind", "ref", name="uq_snapshot_day_kind_ref"),)

    id: int | None = Field(default=None, primary_key=True)
    day: date  # local calendar day (the unique index starts with it)
    kind: str  # crypto | copilot | manual | ledger | property | metals
    # ledger:<account> (a Ledger hardware wallet account, kind crypto), coinbase[:personal]:<CUR>, copilot:<id>,
    # manual:<id>, ledger_account:<id> (an account kept on the Accounts page, kind ledger), property:<id>, metals:<metal>
    ref: str
    label: str = ""
    category: str = "other"  # an id from app/services/networth.py CATEGORIES
    asset: str | None = None  # coin or currency code (crypto), metal (metals)
    quantity: float | None = None  # coins, or fine troy ounces
    price: float | None = None  # per unit, in `currency`
    value_usd: float = 0.0  # in `currency`, whatever the name says
    # The home currency when the row was written (app/services/region.py): USD, or CAD in Canada.
    currency: str = Field(default="USD", sa_column_kwargs={"server_default": "USD"})
    backfilled: bool = False  # rebuilt from history after the fact, not recorded on the day
    created_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# Accounts & transactions: the hand-kept book (your own data, never rebuilt)
#
# "Ledger" here means a book of accounts, NOT the Ledger hardware wallet (that is `Source.LEDGER`,
# `WalletAddress` and the `ledger:<fingerprint>` refs above). The page calls it "Accounts" / "Transactions".
#
# Every row carries a `source`: who keeps it. `manual` (typed in here) and `import` (a one-time file import) can
# be changed in the app. `workbook` (a linked Excel workbook) and `copilot` (the Copilot Money plugin) are
# locked: the app only reads them, and every write is refused by app/services/ledger.py `ensure_editable`.
# ---------------------------------------------------------------------------

LEDGER_SOURCES = ("manual", "import", "workbook", "copilot")
LOCKED_SOURCES = frozenset({"workbook", "copilot"})


class LedgerAccount(SQLModel, table=True):
    """A bank, card, loan, investment or other account you keep yourself.

    Signs. Transactions are always signed from the account's point of view: negative = money out (a purchase,
    a withdrawal), positive = money in (a deposit, a payment made to the card or loan).
    Balances (`opening_balance`, `BalancePoint.balance`) are stored the way you'd say them out loud:
      - cash, investment, retirement, other: what is in the account (positive).
      - credit, loan: the amount you OWE, as a positive number, like `ManualAccount` loans and Copilot debts.
        A purchase (negative) therefore raises it and a payment (positive) lowers it. Net worth counts the
        account at minus that amount. Unlike ManualAccount (which takes -abs), the sign is kept: a negative
        amount owed means the lender owes you (an overpaid card) and counts as an asset.
    `category` is an id from app/services/networth.py CATEGORIES (cash, investment, retirement, credit, loan,
    other). A non-USD account is kept in its own currency and left out of the USD totals."""

    __table_args__ = (UniqueConstraint("source", "source_ref", name="uq_ledgeraccount_source_ref"),)

    id: int | None = Field(default=None, primary_key=True)
    name: str
    institution: str | None = None
    category: str = "cash"
    currency: str = "USD"
    opening_balance: float = 0.0
    opening_date: date | None = None
    counted: bool = True  # counted in the net worth total
    notes: str | None = None
    remind_days: int = Field(default=0, sa_column_kwargs={"server_default": "0"})  # remind to update the balance after this many days (0 = never)
    source: str = Field(default="manual", index=True)
    source_ref: str | None = None  # the row's id at its source; unique per source when set
    import_batch_id: int | None = None  # the one-time import that created it (ImportBatch), for Undo
    closed: bool = False
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class LedgerTx(SQLModel, table=True):
    """One transaction in a LedgerAccount, in the account's currency (see LedgerAccount for the sign).
    A transfer between two of your accounts is two rows, each pointing at the other with `transfer_pair_id`."""

    __table_args__ = (Index("ix_ledgertx_source_ref", "source", "source_ref"),)

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="ledgeraccount.id")
    date: _dt.date = Field(index=True)
    amount: float = 0.0
    payee: str = ""
    memo: str | None = None
    category_id: int | None = Field(default=None, index=True)
    type: str = Field(default="expense", index=True)  # income | expense | transfer | trade
    transfer_pair_id: int | None = Field(default=None, index=True)
    pending: bool = False
    source: str = Field(default="manual", index=True)
    source_ref: str | None = None
    import_batch_id: int | None = Field(default=None, index=True)  # the one-time import that created it (ImportBatch)
    dedupe_hash: str = Field(default="", index=True)  # account, date, amount, normalized payee + occurrence count
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Category(SQLModel, table=True):
    """A spending or income category. Two levels at most: a category with a `parent_id` has no children."""

    id: int | None = Field(default=None, primary_key=True)
    name: str
    parent_id: int | None = Field(default=None, index=True)
    kind: str = "expense"  # income | expense | transfer
    source: str = "manual"
    source_ref: str | None = None  # the category's id at its source (Copilot), so a re-sync finds it again
    archived: bool = False  # hidden from pickers, kept on the transactions that use it
    import_batch_id: int | None = None
    emoji: str | None = None  # shown before the name; a subcategory without one shows its parent's
    color: str | None = None  # "#rrggbb"; without one: the parent's, else one picked from the name


class Tag(SQLModel, table=True):
    """A free label for transactions. Names are unique whatever the capitals."""

    __table_args__ = (Index("uq_tag_name_nocase", text("lower(name)"), unique=True),)

    id: int | None = Field(default=None, primary_key=True)
    name: str
    color: str | None = None  # "#rrggbb"; a new tag gets one from the palette, picked by its name


class LedgerTxTag(SQLModel, table=True):
    tx_id: int = Field(primary_key=True, foreign_key="ledgertx.id")
    tag_id: int = Field(primary_key=True, foreign_key="tag.id", index=True)


class TxOverlay(SQLModel, table=True):
    """Your own note and tags on a LOCKED transaction (one that comes from the workbook or Copilot). Keyed by
    where the row comes from, not by its id here, so it is still attached after the source is read again."""

    source: str = Field(primary_key=True)
    source_ref: str = Field(primary_key=True)
    note: str | None = None
    tags: str = "[]"  # JSON list of tag names
    updated_at: datetime = Field(default_factory=utcnow)


class Holding(SQLModel, table=True):
    """A position in an investment or retirement LedgerAccount. Value = quantity x price; a holding without a
    price is left out of the value and reported as unpriced."""

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="ledgeraccount.id")
    symbol: str
    name: str | None = None
    quantity: float = 0.0
    cost_basis: float | None = None  # total paid, not per unit
    price: float | None = None  # per unit, entered by you
    price_as_of: date | None = None
    source: str = "manual"
    source_ref: str | None = None
    import_batch_id: int | None = None
    updated_at: datetime = Field(default_factory=utcnow)


class HoldingDay(SQLModel, table=True):
    """One holding's shares and price on one day, from Copilot Money's per-holding history (the Copilot plugin,
    app/plugins/copilot_money/holdings.py). Rewritten by every sync. Performance uses it to show what each fund
    or stock did over a period; it never adds to net worth (the account's balance already counts the holding)."""

    __table_args__ = (UniqueConstraint("account_id", "source_ref", "day", name="uq_holdingday_acct_ref_day"),)

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(index=True)  # LedgerAccount.id
    source_ref: str  # the security's id at the source, like Holding.source_ref
    day: date
    quantity: float = 0.0
    price: float | None = None


class BalancePoint(SQLModel, table=True):
    """A known balance of a LedgerAccount at the end of one day (see LedgerAccount for the sign of debts)."""

    __table_args__ = (UniqueConstraint("account_id", "date", name="uq_balancepoint_account_date"),)

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="ledgeraccount.id")
    date: _dt.date
    balance: float
    source: str = "manual"
    import_batch_id: int | None = None


class LoanTerms(SQLModel, table=True):
    """What you know about a loan on the Accounts page (rate, payments, how it started), for its payoff analysis
    (app/services/loans.py). Your own data. Kept apart from the account and keyed by its ownership key
    (`ledger_account:<id>`, or `copilot:<id>` for one mirrored from Copilot), so a sync never touches it."""

    ref: str = Field(primary_key=True)
    rate_pct: float  # yearly interest rate, in percent
    payment: float | None = None  # the required monthly payment, principal + interest; None = worked out from the start
    extra: float = 0.0  # paid on top every month, principal only
    escrow: float = 0.0  # taxes and insurance collected with the payment
    original: float | None = None  # amount borrowed
    first_payment: date | None = None
    term_months: int | None = None
    compounding: str = "monthly"  # monthly | semiannual (Canadian mortgages)
    property_id: int | None = None  # the home it pays for (Property)
    payee: str | None = None  # text in the payee of its payments, to find them among the transactions
    updated_at: datetime = Field(default_factory=utcnow)


class LoanBalance(SQLModel, table=True):
    """An older balance of a read-only loan account that you typed in from a statement, for its payoff analysis.
    (A loan you keep by hand uses BalancePoint.)"""

    __table_args__ = (UniqueConstraint("ref", "date", name="uq_loanbalance_ref_date"),)

    id: int | None = Field(default=None, primary_key=True)
    ref: str = Field(index=True)
    date: _dt.date
    balance: float


class ImportBatch(SQLModel, table=True):
    """One one-time import of an Excel workbook or CSV file (app/services/workbook.py). The rows it created
    carry its id in `import_batch_id`, which is what Undo removes. Your own data: never rebuilt."""

    id: int | None = Field(default=None, primary_key=True)
    kind: str = "workbook"  # workbook | csv
    file_name: str = ""
    file_hash: str = ""  # sha256 of the file
    counts: str = "{}"  # JSON: per sheet {new, changed, unchanged, removed, skipped}
    undo: str = "{}"  # JSON: what the rows without a change time looked like when written (balances, categories)
    undone_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)


class ImportRecipe(SQLModel, table=True):
    """A saved mapping of the import wizard (app/services/import_wizard.py): how one kind of spreadsheet is read.
    `fingerprint` is a hash of the file's sheet names and column headings, so the same kind of file is
    recognized the next time. Your own data: a backup keeps it, only Reset clears it."""

    id: int | None = Field(default=None, primary_key=True)
    name: str
    fingerprint: str = Field(index=True)
    recipe: str = "{}"  # JSON, in the checked form `import_wizard.validate` returns
    created_at: datetime = Field(default_factory=utcnow)
    last_used_at: datetime | None = None


class PayeeMemory(SQLModel, table=True):
    """The category you last gave a payee, offered again the next time you type it (a suggestion only)."""

    payee_key: str = Field(primary_key=True)  # normalized payee (app/services/ledger.py normalize_payee)
    payee: str  # as you last typed it
    category_id: int | None = None
    updated_at: datetime = Field(default_factory=utcnow)


class Budget(SQLModel, table=True):
    """A monthly spending budget for a category, from `month` on (the first of a month) until the category's next
    row. A row with amount 0 ends the budget from that month, so past months keep the budget they had.
    `rollover`: what was left (or overspent) in earlier months is carried into the next one."""

    __table_args__ = (UniqueConstraint("category_id", "month", name="uq_budget_cat_month"),)

    id: int | None = Field(default=None, primary_key=True)
    category_id: int = Field(index=True, foreign_key="category.id")
    month: _dt.date = Field(index=True)
    amount: float = 0.0
    rollover: bool = False
    rollover_from: _dt.date | None = None  # with rollover: the first month whose leftover is carried (None: from
    #                                         the first month the category has a budget)
    source: str = "manual"  # manual | copilot (copied once from Copilot Money; editable like your own)
    source_ref: str | None = None
    updated_at: datetime = Field(default_factory=utcnow)


class TxSplit(SQLModel, table=True):
    """One line of a split transaction: part of LedgerTx `tx_id`'s amount in its own category. The lines of a
    transaction add up to its amount exactly, and each has the transaction's sign; the transaction keeps its
    own amount (and balance). Spending and budgets count the lines instead of the transaction's category.
    Your own, also on a locked transaction (like TxOverlay). Lines that no longer add up to the transaction's
    amount (its source changed it) are ignored until you fix them."""

    id: int | None = Field(default=None, primary_key=True)
    tx_id: int = Field(index=True)  # LedgerTx.id (no foreign key: deleting a transaction removes its lines)
    position: int = 0
    category_id: int | None = Field(default=None, index=True)
    amount: float = 0.0  # same sign as the transaction
    memo: str | None = None


# ---------------------------------------------------------------------------
# Ask Coldbook (the chat assistant plugin, app/plugins/assistant): your conversations, kept on this computer.
# Your own data: never dropped by a schema change, removed by Reset Database, trimmed by the plugin's
# "Keep conversations" setting.
# ---------------------------------------------------------------------------


class AssistantConversation(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    title: str = ""  # the first question, cut short
    provider: str = "anthropic"  # anthropic | replay (demo mode and tests)
    model: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow, index=True)


class AssistantMessage(SQLModel, table=True):
    """One question (role user) or one answer (role assistant) of a conversation. An answer keeps exactly what was
    sent to the provider for it (`sent`: the system prompt and every tool result, as JSON) and what it cost."""

    id: int | None = Field(default=None, primary_key=True)
    conversation_id: int = Field(index=True)  # AssistantConversation.id (deleting one removes its messages)
    role: str = "user"  # user | assistant
    text: str = ""
    view: str = "all"  # the view the question was asked in (all, mine, ent:...)
    steps: str = "[]"  # JSON: [{tool, input, summary, ms, error}] shown as chips under the answer
    sent: str | None = None  # JSON: what left this computer for this answer (system prompt, tool results)
    status: str = "done"  # done | stopped | error
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    created_at: datetime = Field(default_factory=utcnow)

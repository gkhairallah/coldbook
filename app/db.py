from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine

from app.config import get_settings

_engine = None


def get_engine():
    global _engine
    if _engine is None:
        path = get_settings().DATABASE_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        _engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})

        @event.listens_for(_engine, "connect")
        def _pragmas(dbapi_conn, _):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return _engine


def set_engine(engine) -> None:
    """Used by tests to point the app at an in-memory database."""
    global _engine
    _engine = engine


SCHEMA_VERSION = 4


def init_db() -> None:
    """Create tables. Everything except the `setting` table is derived from the blockchain (or,
    later, Coinbase) and can be rebuilt by a sync, so older layouts are dropped instead of
    migrated. Keys are not in the database at all (Keychain / .env), so nothing is lost.
    Your own data (properties, manual accounts, metals, the `snapshot` history, and everything on the Accounts
    page: ledgeraccount, ledgertx, category, tag, ledgertxtag, txoverlay, holding, balancepoint, payeememory,
    importbatch, importrecipe, budget, txsplit, holdingday, loanterms, loanbalance, propertytax, and the assistant's assistantconversation and
    assistantmessage) is
    never in the list below. New columns for those tables are added in place (ALTER TABLE), like `property`."""
    from sqlalchemy import inspect, text

    from app import models  # noqa: F401  (register tables)

    engine = get_engine()
    tables = set(inspect(engine).get_table_names())
    version = 0
    if "setting" in tables:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT value FROM setting WHERE key = 'schema_version'")).first()
            version = int(row[0]) if row else 0
    if tables - {"setting"} and version < SCHEMA_VERSION:
        # v0.x (Bitcoin only) -> v4 (multi-coin): rebuild derived data on the next sync.
        # Detected account types (`script:<id>`) and preferences are kept.
        with engine.begin() as conn:
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            for t in ("lotdisposal", "taxlot", "transaction", "walletaddress",
                      "syncstate", "pricecache"):
                if t in tables:
                    conn.execute(text(f'DROP TABLE "{t}"'))
            if "setting" in tables:
                conn.execute(text("DELETE FROM setting WHERE key = 'ledger_accounts' OR key LIKE 'accounts:%' "
                                  "OR key LIKE 'cursor:%'"))
            conn.execute(text("PRAGMA foreign_keys=ON"))
    if "property" in tables:
        # Your own data: add new columns in place, never rebuild.
        cols = {c["name"] for c in inspect(engine).get_columns("property")}
        adds = {"rentcast_subject": "VARCHAR", "beds": "FLOAT", "baths": "FLOAT", "sqft": "INTEGER",
                "purchase_price": "FLOAT", "purchase_date": "DATE", "hpi_cbsa": "VARCHAR", "hpi_value": "FLOAT",
                "hpi_detail": "VARCHAR", "excluded_sources": "VARCHAR", "tax_match": "VARCHAR",
                "insurance_match": "VARCHAR", "insurance_year": "FLOAT", "hoa_month": "FLOAT", "tax_checked_at": "DATETIME",
                "tax_error": "VARCHAR", "tax_starts": "INTEGER"}
        with engine.begin() as conn:
            for name, typ in adds.items():
                if name not in cols:
                    conn.execute(text(f'ALTER TABLE property ADD COLUMN "{name}" {typ}'))
    for t in ("ledgeraccount", "holding", "balancepoint", "category"):
        # Accounts page (your own data): which one-time import created the row, so it can be undone.
        if t in tables and "import_batch_id" not in {c["name"] for c in inspect(engine).get_columns(t)}:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {t} ADD COLUMN import_batch_id INTEGER"))
    if "category" in tables and "source_ref" not in {c["name"] for c in inspect(engine).get_columns("category")}:
        # Copilot categories (the Copilot plugin's transactions) keep their id at the source, like accounts do.
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE category ADD COLUMN source_ref VARCHAR"))
    for t, adds in (("category", ("emoji", "color")), ("tag", ("color",))):
        # Accounts page (your own data): how a category or tag looks (emoji, color). Added in place, never rebuilt.
        if t in tables:
            cols = {c["name"] for c in inspect(engine).get_columns(t)}
            with engine.begin() as conn:
                for name in adds:
                    if name not in cols:
                        conn.execute(text(f'ALTER TABLE {t} ADD COLUMN "{name}" VARCHAR'))
    if "copilotaccount" in tables:
        # Derived from the Copilot app on every sync, so an older layout is simply rebuilt.
        cols = {c["name"] for c in inspect(engine).get_columns("copilotaccount")}
        if "balance_as_of" not in cols:
            with engine.begin() as conn:
                conn.execute(text('DROP TABLE "copilotaccount"'))
    if "coinbasetx" in tables and "order_id" not in {c["name"] for c in inspect(engine).get_columns("coinbasetx")}:
        with engine.begin() as conn:
            conn.execute(text('ALTER TABLE coinbasetx ADD COLUMN order_id VARCHAR'))
    if "dcaorder" in tables or ("dcaplan" in tables and "amount_usd" not in
                                {c["name"] for c in inspect(engine).get_columns("dcaplan")}):
        # The Phase 3 placeholders were never written; replace them with the real tables.
        with engine.begin() as conn:
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(text('DROP TABLE IF EXISTS "dcaorder"'))
            conn.execute(text('DROP TABLE IF EXISTS "dcaplan"'))
            conn.execute(text("PRAGMA foreign_keys=ON"))
    # Coinbase portfolios (primary = the Coinbase default portfolio, personal = the owner's own, business = a
    # separate Coinbase Business login): existing rows all belong to the default portfolio, so the new column
    # starts at 'primary'. Sends record the account they left from (primary or business).
    tables = set(inspect(engine).get_table_names())
    for t in ("coinbaseaccount", "coinbasetx", "tradeorder", "dcaplan", "sendrequest"):
        if t in tables and "portfolio" not in {c["name"] for c in inspect(engine).get_columns(t)}:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {t} ADD COLUMN portfolio VARCHAR NOT NULL DEFAULT 'primary'"))
    if "transaction" in tables and "accounts" not in {c["name"] for c in inspect(engine).get_columns("transaction")}:
        # Which Ledger account(s) each row touched (for taxes by owner); filled in by the next sync.
        with engine.begin() as conn:
            conn.execute(text('ALTER TABLE "transaction" ADD COLUMN accounts VARCHAR'))
    if "sendrequest" in tables and "entity" not in {c["name"] for c in inspect(engine).get_columns("sendrequest")}:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE sendrequest ADD COLUMN entity VARCHAR"))
    if "ledgeraccount" in tables and "remind_days" not in {c["name"] for c in inspect(engine).get_columns("ledgeraccount")}:
        # Accounts page (your own data): "remind me to update this balance every N days" (0 = never).
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE ledgeraccount ADD COLUMN remind_days INTEGER NOT NULL DEFAULT 0"))
    if "metalitem" in tables:
        # Precious metals (your own data), 0.12.0: coin details, a market estimate and invoice evidence. All
        # nullable, so existing rows keep their values and older versions of the app ignore the new columns.
        cols = {c["name"] for c in inspect(engine).get_columns("metalitem")}
        adds = {"issue": "VARCHAR", "grader": "VARCHAR", "grade": "VARCHAR", "serial": "VARCHAR", "tag": "VARCHAR",
                "market_usd": "FLOAT", "market_as_of": "DATE", "market_source": "VARCHAR", "ref_invoice": "VARCHAR",
                "ref_line": "INTEGER", "ref_label": "VARCHAR", "ref_price_usd": "FLOAT", "ref_match": "VARCHAR", "pcgs_no": "VARCHAR"}
        with engine.begin() as conn:
            for name, typ in adds.items():
                if name not in cols:
                    conn.execute(text(f'ALTER TABLE metalitem ADD COLUMN "{name}" {typ}'))
    if "snapshot" in tables and "currency" not in {c["name"] for c in inspect(engine).get_columns("snapshot")}:
        # Net worth history (your own data), 0.18.0: which currency a day's values are in. Older rows are dollars.
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE snapshot ADD COLUMN currency VARCHAR NOT NULL DEFAULT 'USD'"))
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:  # create_all makes indexes only with a new table
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_metalitem_cert ON metalitem (grader, serial) "
                          "WHERE grader IS NOT NULL AND serial IS NOT NULL"))
    if version < SCHEMA_VERSION:
        with engine.begin() as conn:
            conn.execute(text("INSERT OR REPLACE INTO setting (key, value) VALUES ('schema_version', :v)"),
                         {"v": str(SCHEMA_VERSION)})
    # 0.10.3: mempool.space answered old BTC price lookups (before 2022) with its weekly price, days off the
    # real hour. Forget those cached hours and the Ledger prices made from them; the next sync prices them again.
    with engine.begin() as conn:
        done = conn.execute(text("SELECT 1 FROM setting WHERE key = 'fix:btc_weekly_prices'")).first()
        if not done:
            conn.execute(text("DELETE FROM pricecache WHERE asset = 'BTC' AND hour_utc < '2022-06-01'"))
            conn.execute(text('UPDATE "transaction" SET usd_price = NULL, fiat_value_usd = NULL, fee_usd = NULL '
                              "WHERE asset = 'BTC' AND source = 'LEDGER' AND timestamp_utc < '2022-06-01'"))
            conn.execute(text("INSERT INTO setting (key, value) VALUES ('fix:btc_weekly_prices', '1')"))
    from app.services import region

    with Session(engine) as s:
        region.load(s)  # United States or Canada: the home currency and what is shown
    # 0.10.1: accounts you updated by hand in Settings → Net worth (CalPERS and the like) move to the Accounts page.
    try:
        from app.services import ledger

        with Session(engine) as s:
            ledger.move_manual_accounts(s)
    except Exception:  # noqa: BLE001  never stops the app from starting; tried again at the next start
        import logging

        logging.getLogger(__name__).exception("Moving manual accounts to the Accounts page failed")


def get_session() -> Iterator[Session]:
    with Session(get_engine()) as session:
        yield session

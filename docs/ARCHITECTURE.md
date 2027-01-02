# Coldbook Architecture

This document describes the system architecture, component design, data flow, and key technical decisions. It describes what the code does today; `docs/DECISIONS.md` says why.

## System Overview

**High-Level Description:**
Coldbook is a local web app that runs on the user's own computer and shows their crypto (hardware wallets read by public key, Coinbase) together with the rest of their net worth (bank, card, loan and investment accounts, properties, manual assets, precious metals). It serves one person per install, who opens it in their own browser at `http://localhost:8787`. Nothing is uploaded: data stays in a local SQLite file, keys stay in the OS keychain.

**Technology Stack:**
- **Language(s):** Python 3.12+ (installers pin 3.13), JavaScript (no build step)
- **Framework(s):** FastAPI + Uvicorn, SQLModel/SQLAlchemy, Jinja2, Alpine.js + htmx, prebuilt Tailwind CSS, APScheduler 3
- **Database(s):** SQLite (WAL) for all app data; OS keychain (`keyring`) for secrets; small JSON files in `data/` for login, terms and mode
- **External Dependencies:** public blockchain indexers, Coinbase APIs, public price feeds, optional RentCast, FHFA, xaus.com, Anthropic API (plugin), Tailscale CLI (plugin)
- **Deployment:** installed per user by the one-step installers (macOS, Windows); started at login by launchd (ProcessType Interactive) or Task Scheduler (normal priority), never as a throttled background job. The product website is a separate static site (`site/`) on Cloudflare Workers.

**Architecture Style:**
A single-process monolith: one FastAPI server with in-process background jobs, bound to loopback only.

```
Browser (localhost, or the user's phone over Tailscale serve)
   │  HTML pages (Jinja) + JSON/htmx calls, same origin only
   ▼
FastAPI app (app/main.py)
   ├─ security middleware: host allow-list → CSRF guard → login lock → demo gate → disclaimer gate → CSP headers
   ├─ app/api/*            thin routers (pages and /api/...)
   ├─ app/services/*       business logic (sync, tax, ledger, trading, history, ...)
   ├─ app/plugins/*        optional features, off by default
   │                       (emergency: data/emergency/vault.json, encrypted, not in the database or backups)
   ├─ app/scheduler.py     APScheduler jobs in the same process
   ▼
data/crypto.db (SQLite)   OS keychain (service "coldbook")   data/*.json, data/*.log
data/backups/            Reset backups and weekly automatic backups (app/services/backups.py, last 8 kept)
```

## Component Architecture

### Frontend
**Purpose:** The whole user interface, served by the same server.
**Technology:** Server-rendered Jinja2 templates (`app/templates/`) enhanced with Alpine.js components and htmx (`app/static/js/`), styled by a committed, prebuilt Tailwind build (`app/static/css/app.css`) plus hand-written rules. Installable as a PWA (`manifest.json`, `sw.js`).
**Responsibilities:**
- Pages: dashboard (`index.html`), Accounts (`accounts.html`), Real estate (`real_estate.html`), Spending, Performance, Taxes (`tax.html`, printable `tax_report.html`), login and first-run disclaimer, in-app Help (`_help.html`)
- Dark (default) and light themes (`theme.js` sets `html.light` before paint); phone layout with a bottom tab bar (`_mnav.html`, `mobile-nav.js`)
- Never holds secrets: key fields are write-only, the page only sees fingerprints and labels

**Key Components:**
- `app.js` — dashboard, Settings, sync polling; `trade.js` — buys, recurring buys, sends, moves
- `accounts.js`, `import-wizard.js`, `pickers.js`, `pills.js` — Accounts page, import wizard, category and tag pickers
- `real-estate.js` — Real estate page: one property at a time; `loan.js` with `_loan_parts.html` — a loan's form, charts and analysis, shared with the account panel
- `spending.js`, `performance.js`, `tax.js` — report pages; `lock.js`, `login.js`, `webauthn.js`, `security.js` — login lock and passkeys
- `setup.js` (`/setup`, first-run setup guide; saves through the same routes as Settings and Accounts), `tour.js` — the guided tour, whose steps point at `data-tour` anchors in the templates
- `_asset_version()` in `app/api/routes.py` — cache-busting version for every static file

### Backend API
**Purpose:** Serve the pages and the JSON API the pages call.
**Technology:** FastAPI on Uvicorn; OpenAPI docs are switched off.
**Responsibilities:**
- Security middleware for every request (see Authentication below)
- Thin routers in `app/api/` that validate input and call services; business rules live in `app/services/`
- Errors: validation errors never echo submitted values; unexpected errors are logged to `data/app.log` and answered with a generic message

**Key Endpoints/Services:**
- `app/services/sync.py` — one sync for every coin; UTXO coins via `utxo.py` + `esplora.py` (Litecoin through `litecoin.py`, which adds the backup source), account-based coins via `chains/` (ETH, SOL, XRP; ETH balances from public JSON-RPC nodes, ETH history from the Blockscout Pro API with the user's free key; USDT and USDC on the ETH accounts the same way, by contract); Coinbase via `coinbase.py`
- `app/services/networth.py`, `history.py`, `performance.py` — net worth items, daily snapshots, period comparisons
- `app/services/ledger.py`, `workbook.py`, `import_wizard.py`, `import_guess.py`, `spending.py` — the hand-kept book of accounts and transactions (the "Accounts" page; "ledger" here never means the hardware wallet)
- `app/services/tax.py`, `tax_report.py`, `tax_import.py` — per-wallet lots, Form 8949, CPA export (US only)
- `app/services/trading.py`, `transfers.py`, `moves.py` — buys and recurring buys, sends to the user's own hardware wallet, moves between Coinbase portfolios
- `app/services/auth.py`, `terms.py` — login lock and first-run disclaimer; `ownership.py` — businesses, owner % and "Mine" views
- `app/demo.py`, `app/demo_data.py` — demo mode and its sample data

### Database Layer
**Technology:** SQLite in WAL mode with foreign keys on (`app/db.py`), file `data/crypto.db` (`data/demo.db` in demo mode).
**Purpose:** Everything the app knows, except secrets.
**Key Entities:**
- **transaction / walletaddress / taxlot / lotdisposal** — on-chain and Coinbase history in integer base units, derived by sync (rebuildable)
- **tokenbalance** — USDT and USDC held on each Ethereum account, derived by sync; their transfers are `transaction` rows of that token
- **coinbaseaccount / coinbasetx / tradeorder / dcaplan / sendrequest / portfoliomove** — Coinbase mirror and the app's own buy, send and move records
- **ledgeraccount / ledgertx / category / tag / balancepoint / holding / importbatch / importrecipe** — the Accounts page (user data)
- **holdingday** — one holding's shares and price on one day, from Copilot Money's per-holding history (the Copilot plugin rewrites it each sync); Performance's Funds and stocks list reads it, net worth never does
- **txsplit** — the lines of a split transaction (category, amount, note), adding up to its amount; Spending and budgets count them instead of its category (user data)
- **budget** — monthly budgets per spending category, each row valid from its month on (user data; `app/services/budgets.py`, Budgets tab of the Spending page)
- **propertytax** — a home's yearly tax bills, from the public record or typed in (user data; `app/services/home_costs.py`, which also finds tax and insurance payments among the transactions)
- **loanterms / loanbalance** — a loan's rate, payments, start and linked home, and balances typed in from old statements, keyed by the account's ownership key so a sync never touches them (user data; `app/services/loans.py`, the loan's panel on the Accounts page)
- **snapshot** — one row per item per day: the net worth history (user data)
- **setting** — key/value preferences, ownership, plugin switches, schema version

**Scaling Strategy:** None needed: one user, one process, one file. Long work (sync, imports) runs in threads; WAL lets pages read during a sync.

Derived tables are dropped and rebuilt by the next sync when `SCHEMA_VERSION` rises; user-data tables are never dropped and get new columns in place. Details: `app/db.py` `init_db`.

### External Services & Integrations
- **mempool.space / Blockstream / litecoinspace.org (Esplora)** — BTC and LTC address history from xpub-derived addresses; public, no key
- **BlockCypher** — LTC only, when litecoinspace.org fails or is behind; public, no key, 100 requests an hour (ADR-029)
- **Blockscout, public Solana RPC, public XRPL servers** — ETH, SOL, XRP by address; public, no key
- **Coinbase App API v2 and Advanced Trade v3** — balances and history (View key); buys (Trade key); sends and portfolio moves (Transfer key). Each key is ECDSA P-256 and signs a short-lived ES256 JWT per request in the backend
- **Coinbase public rates and Exchange candles, mempool.space prices** — current, hourly and daily prices, cached in `pricecache`
- **Bank of Canada Valet API** — daily US/Canadian dollar rate for history, only when the country is Canada; public, no key (`app/services/fx.py`, cached in `pricecache` as `CAD`). Today's rate comes from Coinbase's public rates
- **RentCast (optional key), FHFA HPI CSV** — property estimates, and property tax bills from public records; **xaus.com** — gold and silver spot (PAXG fallback)
- **Anthropic Messages API** — AI import helper plugin (only on button press) and Ask Coldbook plugin (each question; read-only tools, results scrubbed by `plugins/assistant/privacy.py`), user's own key
- **GitHub releases API** — the latest version number, about once a day, no identifiers (`app/services/updates.py`); can be turned off. The release zip is downloaded only on Update now (`app/services/updater.py`, swapped in by the stand-alone `update_helper.py`)
- **Tailscale CLI** — phone access plugin only: reads status and turns `tailscale serve` on or off

**Country (`app/services/region.py`):** United States or Canada, setting `region`. It sets the home currency that every total adds up in (fields named `*_usd` hold the home currency) and which parts exist: `region.has("coinbase" | "tax" | "copilot" | "us_home_values")`. Templates ask through the Jinja global `R`, pages carry `data-region` and `data-cur`, and `region.gate` in `app/main.py` refuses the routes of hidden parts.

**Integration Points:**
- Every outbound client has timeouts, pacing and backoff; one coin or source failing marks the sync `partial` and never stops the others
- Demo mode replaces every outbound path: a socket-level guard refuses non-loopback connections

## Data Flow

**Request Flow (Example: opening the dashboard):**
1. The user opens Coldbook (app icon, Start menu, or browser) at `localhost:8787`
2. Middleware checks the Host header, the login cookie, demo mode and disclaimer acceptance
3. `GET /` renders `index.html`; Alpine components then call `/api/portfolio`, `/api/networth`, `/api/history...`
4. Services read SQLite, apply the All / Mine / entity view (`ownership.py`) and current prices
5. JSON returns to the page; nothing with figures is cached by the browser (`Cache-Control: no-store`)

**Asynchronous Flows:**
- **Sync** (`run_ledger_sync`): every `sync_interval` minutes (default 60) or on demand; then a history snapshot
- **No connection** (`services/online.py`): a sync first checks that anything answers, and again when a source fails. If nothing does, the status is `offline`: internet sources are skipped, errors and failure streaks stay as they were, and `run_online_retry` syncs when the connection is back (looks after 1, 2, then every 5 minutes)
- **Trade tick** (every 60 s): runs due recurring buys, follows open orders and pending sends, triggers a sync after fills and again 15 and 45 minutes after a send
- **History snapshot** (45 s after start, then every 3 h): today's values; backfills the past once
- **Property refresh** (daily): FHFA index and RentCast within a monthly call budget
- **Linked workbooks and Copilot (plugin)** are read during sync; when the Copilot Mac app is closed, the sync first opens it in the background so its local copy is current (`launch.py`, ADR-024)

## Authentication & Authorization

- **Host allow-list:** `localhost`, `127.0.0.1`, `::1`; plus, while the phone access plugin is on, this computer's own Tailscale name and names the user allows. Blocks DNS rebinding.
- **CSRF guard:** non-GET requests need the app header (`X-Requested-With: coldbook` or htmx's `HX-Request`) and a same-origin `Origin` when one is sent.
- **Login lock:** Argon2id password (12+ characters) and optional passkeys (WebAuthn), stored in `data/auth.json`; session cookie `cd_session` (HttpOnly, SameSite=Strict; stored hashed); auto-lock after idle (default 15 min) or on sleep; growing waits after 5 wrong tries; one-time recovery code; `scripts/reset_login.sh` clears the login from a terminal. On a Mac, opt-in "Unlock with this Mac" asks macOS directly (LocalAuthentication: Touch ID, Apple Watch or the Mac's password, `services/mac_unlock.py`), only from a browser on the Mac.
- **Step-up:** buys, sends, moves, key changes, turning trading on and leaving demo mode need a password, passkey or (if on) the Mac's approval within 5 minutes.
- **Launcher token:** the local launcher may call `GET /api/server` and `POST /api/server/stop` with a token from `data/`.
- Single user: there are no roles. "Ownership" is a reporting view, not an access control.

## State Management

- Server state is SQLite plus `data/auth.json`, `data/terms.json`, `data/mode.json`; secrets in the OS keychain.
- Per-request state is stateless apart from the session cookie.
- Browser state: Alpine components; theme and small UI choices in `localStorage`; no figures stored by the browser.

## Logging & Observability

- `data/app.log` (rotating, 1 MB × 3): sync steps and errors, slow requests (> 0.4 s), startup time, unexpected exceptions with tracebacks. Never keys; `httpx` request lines are suppressed so addresses aren't logged.
- `data/server.log` (launchd output) and `data/launcher.log` (launcher timing).
- Sync status per source in the `syncstate` table, shown in the UI.
- No telemetry and no remote monitoring, by design.

## Key Architectural Decisions

See `docs/DECISIONS.md`. In short: local-only and loopback-bound; public keys only; keys in the OS keychain and write-only; integer base units for crypto; derived data rebuilt instead of migrated; money-moving features off by default with separate keys per permission; optional features as plugins; demo data for every screenshot.

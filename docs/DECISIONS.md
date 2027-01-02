# Coldbook Architecture Decision Log

This document records significant architectural, technical, and design decisions. It is a permanent, append-only log.

**Purpose:** Provide a historical record of why Coldbook was built the way it is. Decisions capture context, alternatives considered, and consequences of choices.

**Format:** Entries are numbered and never deleted. When a decision is superseded, mark it and link to the new one. The entries below were written down on 2026-12-14 from decisions taken while the app was built (December 2026); the date given is when each was taken.

**Contributing:** Propose a new decision in a pull request that adds an entry; the maintainer accepts or declines it in review.

---

## ADR-001: Local-only app bound to loopback

**Date:** 2026-12-05 · **Status:** Accepted · **Owner:** Maintainer

### Context
The app holds a complete picture of someone's wealth. A hosted service would mean storing that, plus exchange keys, on someone else's server.

### Alternatives Considered
- **Hosted web app:** easy access anywhere; but a central store of balances and keys, accounts, and running costs.
- **Native desktop app (Swift/.NET):** OS integration; but two codebases.
- **Local web server + browser (chosen):** one Python codebase on macOS and Windows, the browser as UI, installable as a PWA.

### Decision
A FastAPI server on the user's computer that refuses to bind anywhere but loopback (`app/config.py`), rejects foreign Host headers and cross-site requests, and sends a strict CSP with no remote scripts.

### Consequences
- No sync between devices; phone access needed a separate, opt-in design (ADR-011).
- The browser cache is told not to keep figures (`no-store`).

---

## ADR-002: Hardware wallets by public key only

**Date:** 2026-12-05 · **Status:** Accepted · **Owner:** Maintainer

### Context
Balances and history of hardware-wallet accounts can be read from public data.

### Decision
Accept extended public keys (BTC, LTC; Legacy, SegWit, Native SegWit, Taproot, auto-detected) and addresses (ETH, SOL, XRP). Private keys (`xprv`, `zprv`, ...) are rejected outright (`app/services/utxo.py`).

### Consequences
- The app can never move coins off a hardware wallet. Sends go *to* the user's own wallet only (ADR-007).
- Public indexers see which addresses are looked up; the indexer URL is configurable for users with their own node.

---

## ADR-003: Secrets in the OS keychain, write-only from the UI

**Date:** 2026-12-06 · **Status:** Accepted · **Owner:** Maintainer

### Decision
Keys (xpubs, Coinbase keys, RentCast, Anthropic) live in the macOS Keychain or Windows Credential Manager via `keyring` (service `coldbook`), or in `.env`. No endpoint returns a key; the UI sees a fingerprint and label. Secrets are `SecretStr` in settings, never logged, and validation errors never echo submitted values.

### Consequences
- Back-ups of `data/` never contain keys. Demo mode uses a read-only stand-in keychain.

---

## ADR-004: Crypto amounts as integer base units

**Date:** 2026-12-05 · **Status:** Accepted · **Owner:** Maintainer

### Decision
On-chain and Coinbase amounts are integers in each asset's base unit (sats, gwei, lamports, drops; `app/assets.py`), and Coinbase decimal strings stay strings until converted with `Decimal`. `amount_base` is a positive magnitude; direction comes from `tx_type`.

### Consequences
- Balances and lot math never drift. USD values and the Accounts-page amounts (bank-style money in two decimals) are floats; see ADR-012.

---

## ADR-005: Rebuild derived data instead of migrating it

**Date:** 2026-12-06 · **Status:** Accepted · **Owner:** Maintainer

### Decision
Tables filled by sync (blockchain and Coinbase history, lots) are dropped and rebuilt on the next sync when `SCHEMA_VERSION` rises. Tables holding the user's own data (Accounts page, properties, manual assets, metals, `snapshot` history, `setting`) are never dropped; new columns are added in place with `ALTER TABLE` (`app/db.py`).

### Consequences
- No migration framework. A schema change to a user-data table must be additive.
- The shipped demo database must be regenerated when `SCHEMA_VERSION` changes (a test enforces it).

---

## ADR-006: Server-rendered UI with Alpine.js and htmx, no build step

**Date:** 2026-12-05 · **Status:** Accepted · **Owner:** Maintainer

### Alternatives Considered
- **React/Vite SPA:** rich tooling; needs Node and a build for every change.
- **Jinja + HTMX + Alpine (chosen):** no Node in the install, no CDN, works under a strict CSP (with `'unsafe-eval'` for Alpine).

### Consequences
- Tailwind is prebuilt and committed; utilities not already compiled need a rebuild or hand-written rules added to both `input.css` and `app.css`.

---

## ADR-007: Money-moving features off by default, one key per permission

**Date:** 2026-12-07 · **Status:** Accepted · **Owner:** Maintainer

### Decision
Buys, recurring buys, sends and portfolio moves exist but are off on a new install. Turning them on needs the warning accepted and a step-up. Each permission uses its own Coinbase key (View for sync, Trade for buys, Transfer for sends and moves), each scoped to one portfolio. Per-order, per-day and per-send caps, a stop switch and a fresh confirmation before every buy or send stay in place. Sends go only to addresses derived from the user's own hardware-wallet keys and stay with one owner. Orders and sends carry idempotency keys so a retry can never act twice; when Coinbase's answer is lost, the app looks the order or send up instead of guessing or sending again. Portfolio moves have no idempotency key on Coinbase's side, so a move whose answer was lost is never retried and is shown as unconfirmed until a sync finds it.

### Consequences
- More keys to set up for users who want trading; the read-only path stays the simple default.

---

## ADR-008: Optional features as plugins

**Date:** 2026-12-08 · **Status:** Accepted · **Owner:** Maintainer

### Decision
Features most users won't need, or that depend on another product in a fragile or unapproved way, are plugins under `app/plugins/`, off by default, switched in Settings → Plugins (`setting` `plugin:<id>`). Core code never imports a plugin unless it is on. Turning one off deletes what it read. Current plugins: Copilot Money (reads that app's private Mac cache; unofficial), AI import helper (sends a masked sample to Anthropic with the user's own key, only on button press), Phone access (ADR-011).

---

## ADR-009: Open source under MIT, with a first-run disclaimer

**Date:** 2026-12-08 · **Status:** Accepted · **Owner:** Maintainer

### Decision
Publish the code under the MIT License. The app shows a disclaimer that must be accepted on first run (`app/legal.py`, `DISCLAIMER.md`, `TERMS_VERSION`): not financial, tax or legal advice; tax features follow US federal rules only. No real data anywhere in the repository; examples use "Jane Doe" and "Acme LLC".

---

## ADR-010: Demo mode on a shipped sample database

**Date:** 2026-12-08 · **Status:** Accepted · **Owner:** Maintainer

### Decision
A made-up sample database (`app/sample/demo.db`, built by `app/demo_data.py` through the real sync code with fake clients) powers a Demo/Live switch and every screenshot. In demo mode the server blocks keychain writes, network access (socket guard), trading, sending, syncing and settings writes in the server, not just in the page. Going back to live data needs a step-up.

---

## ADR-011: Phone access through Tailscale serve, never Funnel

**Date:** 2026-12-14 · **Status:** Accepted · **Owner:** Maintainer

### Alternatives Considered
- **Bind to the LAN:** breaks the loopback guarantee.
- **Public tunnel (Tailscale Funnel, Cloudflare Tunnel):** puts the sign-in page on the internet.
- **Tailscale serve (chosen):** HTTPS from the user's own tailnet forwarded to 127.0.0.1; the server still listens on loopback only.

### Decision
An opt-in plugin adds this computer's own Tailscale name (read from the Tailscale CLI, never hard-coded) and names the user allows to the host allow-list. Funnel is always refused. Turning sharing on or off needs a step-up from the computer itself. Passkeys are registered per address.

---

## ADR-012: Accounts page amounts as floats

**Date:** 2026-12-12 · **Status:** Accepted · **Owner:** Maintainer

### Context
The Accounts page (bank, card, loan, investment accounts kept by hand, imported or linked) stores money in USD-like currencies with two decimals and quantities of holdings.

### Decision
`ledgertx.amount`, `balancepoint.balance`, `ledgeraccount.opening_balance`, `holding.quantity` and similar columns are SQLite REAL (Python `float`), rounded for display and totals. Crypto stays in integer base units (ADR-004).

### Consequences
- Sums of many rows can show sub-cent float error; code rounds to cents where totals are compared or shown.

---

## ADR-013: Product website in the same repository

**Date:** 2026-12-08 · **Status:** Accepted · **Owner:** Maintainer

### Decision
The coldbook.app site lives in `site/` (static HTML/CSS/JS, no build step) and is deployed by GitHub Actions to a Cloudflare Worker on every push to `main` that touches `site/`. Screenshots come from demo mode only.

---

## ADR-014: Releases from a version tag

**Date:** 2026-12-08 · **Status:** Accepted · **Owner:** Maintainer

### Decision
A release is the version in `pyproject.toml`, the matching top entry in `app/release_notes.py` (shown in Help → What's New) and a `v<version>` tag pushed by the maintainer. `.github/workflows/release.yml` checks the three match, runs the tests, builds the zip with `scripts/package.sh` (allow-list plus privacy scan) and publishes the GitHub release. Updating an install means running the new release's installer, which copies the code into the existing folder and never touches `data/`.

---

## ADR-015: Metals location names in the OS keychain

**Date:** 2026-12-18 · **Status:** Accepted · **Owner:** Maintainer

### Context
Where physical metals are kept is sensitive. The inventory is printed, exported, backed up and shown on screen.

### Alternatives Considered
Plain text on each item (the old way); names encrypted inside the database, which backups would then carry.

### Decision
Items carry a short code (`metalitem.location`). The list of codes is the `setting` row `metals:locations`. Each name is a keychain item `location:<CODE>` (service `coldbook`, one item per code, so Windows' 2,560-byte limit never matters). Names are returned only after a password or passkey confirmation given for that purpose in the last minute (a sign-in or a confirmation already used for something else does not count; each reveal uses one up). The reveal opens a five-minute window for that session in which `/metals/print?names=1` and the location-change responses may include names; Hide names, leaving the page or the timer closes it. Pickers, filters and item rows always show codes only.

### Consequences
- The database, backups, CSV exports, the count sheet, logs and screenshots show codes only.
- Restoring a backup on another computer brings back codes but not names; they are typed again there.
- Reset Database with "remove keys" removes the names too.
- It doesn't protect against someone who can sign in to the computer and to Coldbook.

---

## Template for New Decisions

```
## ADR-XXX: Title

**Date:** YYYY-MM-DD · **Status:** Proposed / Accepted / Superseded by ADR-YYY · **Owner:** ...

### Context
### Alternatives Considered
### Decision
### Consequences
```

## Index

| ADR | Title | Status |
|---|---|---|
| 001 | Local-only app bound to loopback | Accepted |
| 002 | Hardware wallets by public key only | Accepted |
| 003 | Secrets in the OS keychain, write-only from the UI | Accepted |
| 004 | Crypto amounts as integer base units | Accepted |
| 005 | Rebuild derived data instead of migrating it | Accepted |
| 006 | Server-rendered UI with Alpine.js and htmx, no build step | Accepted |
| 007 | Money-moving features off by default, one key per permission | Accepted |
| 008 | Optional features as plugins | Accepted |
| 009 | Open source under MIT, with a first-run disclaimer | Accepted |
| 010 | Demo mode on a shipped sample database | Accepted |
| 011 | Phone access through Tailscale serve, never Funnel | Accepted |
| 012 | Accounts page amounts as floats | Accepted |
| 013 | Product website in the same repository | Accepted |
| 014 | Releases from a version tag | Accepted |
| 015 | Metals location names in the OS keychain | Accepted |
| 016 | Metals invoice documents inside the database | Accepted |
| 017 | Chat assistant through read-only tools | Accepted |
| 018 | Unlock with this Mac through LocalAuthentication | Accepted |

## ADR-016: Metals invoice documents inside the database

**Date:** 2026-12-18 · **Status:** Accepted · **Owner:** Maintainer

### Context
An invoice's PDF or photo is the evidence behind the reference prices on metal items. It must survive a restore and move with the data.

### Alternatives Considered
Files in `data/documents/` that the database points to: a smaller database, but every backup and copy would have to remember the folder, and a missed folder leaves dangling references.

### Decision
Documents are rows in the user table `metaldoc` (`invoice`, `filename`, `mime`, `size`, `sha256`, `data` BLOB), keyed by the items' `ref_invoice` so every piece on an invoice shares them. Only PDF, JPEG, PNG, WebP and HEIC are accepted, recognised by their first bytes; 20 MB per file, 20 per invoice, the same file once per invoice. Listings never include the bytes. Opening one (`GET /api/metals/docs/{id}`) needs a signed-in session; removing one needs step-up; demo mode blocks both changes.

### Consequences
- Backups (scheduled, downloaded, before updates) carry the documents; the database grows by the files' size.
- Deleting the last item of an invoice keeps its documents, listed as loose until removed. Renaming the invoice on its last item moves them along.
- Reset Database removes them with everything else (a backup is taken first).

## ADR-017: Chat assistant through read-only tools

**Date:** 2026-12-19 · **Status:** Accepted · **Owner:** Maintainer

### Context
People want to ask questions across everything Coldbook holds. A language model can answer them, but it runs at another company, so this is the second place (after the AI import helper) where data leaves the computer, and its answers must match the pages.

### Alternatives Considered
- Give the model the database (a SQL tool): flexible, but it would see every column, including ones that must never leave, and re-derive rules (ownership shares, wallet moves, lot matching) that the services already get right.
- Send a full snapshot with every question: costly, and sends far more than most questions need.

### Decision
An optional plugin (`app/plugins/assistant`), off by default, with the user's own Anthropic key (the Keychain item shared with the AI import helper), or instead the user's own `ant auth login` sign-in on the same computer: each request asks `ant auth print-credentials --access-token` for a short-lived token, kept in memory a few minutes and sent as a Bearer token, so no key is stored. Settings can install `ant` (Anthropic's own `install/ant.sh`, which checks the SHA-256 and Apple signature, run with `--yes` and `ANT_NO_MODIFY_PATH`; on Windows the release zip, checked against the release checksums) and run `ant auth login --no-browser --callback-port 0`, handing only the Console's authorize URL to the browser (`antsetup.py`); install needs step-up, both are local-only and blocked in demo mode. Both choices bill the user's Claude Console (API) organization. Signing in through a Claude subscription (Pro/Max) is not offered: Anthropic doesn't allow third-party apps to use subscription logins. The model gets a fixed set of read-only tools that call the existing services (`networth`, `portfolio`, `history`, `performance`, `spending`, `ledger.list_tx`, `budgets`, `tax_report`) and return compact JSON. Every result passes `privacy.clean`, which drops address, xpub, hash, reference and street-address fields and hides anything that looks like a key, an address or a hash, so they can't be sent even by mistake. The server runs the tool loop (at most 12 tool calls, a monthly cost cap, Stop) and streams the answer to the panel as Server-Sent Events; the browser never talks to Anthropic, and the CSP stays `connect-src 'self'`. Earlier turns are resent as text only. Each answer stores exactly what was sent, shown under "What was sent". Answers are rendered from a Markdown subset with `textContent`: no HTML, links or images. Turning it on needs step-up; it is refused from a phone unless allowed. Demo mode uses a scripted stand-in with no network.

### Consequences
- Figures in answers are the pages' figures; a question no tool covers gets "not available" rather than a guess.
- New tools must go through `privacy.clean` and the leak test in `tests/test_assistant.py`.
- Conversations are user data (`assistantconversation`, `assistantmessage`), trimmed by the retention setting and removed by Reset Database.
- Making changes later will be proposals the user applies through the existing endpoints, never direct writes; money-moving actions stay out of reach.

## ADR-018: Unlock with this Mac through LocalAuthentication

**Date:** 2026-12-21 · **Status:** Accepted · **Owner:** Maintainer

### Context
Passkeys live in iCloud Keychain, and macOS never accepts an Apple Watch for them: with the lid closed it asks for the Mac's password. Other Mac apps offer the Watch's double-click because they ask macOS directly through LocalAuthentication.

### Decision
An opt-in setting (`prefs.mac_unlock` in `data/auth.json`, off by default; turning it on needs step-up) adds "Unlock with this Mac" to the lock screen and to Confirm it's you. `POST /api/auth/mac` makes the server call `LAContext.evaluatePolicy` with `LAPolicyDeviceOwnerAuthentication` (Touch ID, Apple Watch or the Mac's password) through `pyobjc-framework-LocalAuthentication`, a Mac-only dependency (`app/services/mac_unlock.py`). Only from a browser on the Mac itself: refused over phone access and for any request carrying Tailscale serve's forwarding headers, because the prompt appears on the Mac. One prompt at a time, withdrawn after 90 seconds; the wrong-password wait still applies. A cancelled prompt is not counted as a wrong try (macOS keeps its own limits).

### Consequences
- The prompt names Python, the program the server runs in, not Coldbook.
- A release that adds the library needs the installer re-run; until then the setting explains that.
- Windows Hello has no equivalent here yet.

## ADR-019: Check for new versions, never install them

**Date:** 2026-12-21 · **Status:** Accepted · **Owner:** Maintainer

### Context
Releases are published on GitHub, but nothing in the app said that one was out.

### Alternatives Considered
- Update itself with one click: the server would download and run code, a much larger risk for an app that holds exchange keys, and the installer already updates a copy safely.
- Off by default: most people would never learn about fixes, including security fixes.

### Decision
`app/services/updates.py` reads the project's latest GitHub release about once a day (`scheduler.run_update_check`) and compares it with the running version on this computer. The request carries no identifier and not even the running version. It is on by default, with a switch in Settings → Sync and data (`update:check`). The pages read the saved answer through `GET /api/about`; the browser never contacts GitHub (the CSP stays `connect-src 'self'`). The app only links to the release: the notes link is built from the parsed version number, and the download link must be in the project's own releases. Demo mode never checks.

### Consequences
- GitHub sees the computer's internet address once a day, disclosed in Help, the README and the website.
- The notice appears only once the release is published (tag pushed), not when a change is merged.
- A copy newer than the latest release shows no notice.

## ADR-020: Update now

**Date:** 2026-12-21 · **Status:** Accepted, replaces the notify-only part of ADR-019 · **Owner:** Maintainer

### Context
Updating meant downloading, unzipping and running the installer. ADR-019 left one-click updates out because the server would run downloaded code in an app that holds exchange keys.

### Alternatives Considered
- Run the installer from the app: it asks questions in a terminal, and it has no way back when a release doesn't start.
- Update by itself in the background: a bad release would reach everyone unasked.

### Decision
Update now (`app/services/updater.py`) runs only on a click, with step-up, on the computer itself, and never in demo mode or a git checkout. The zip must come from this project's releases and match the SHA-256 that GitHub's API lists. It is unpacked from an allow-list of names, its libraries are fetched by `uv sync --frozen` (hashes in `uv.lock`), and it is loaded once with sample data, all while the old version runs. A separate standard-library process (`update_helper.py`) then waits for the server to stop, copies the database to `data/backups/`, swaps the files, sets `.venv` aside and rebuilds it when the lock file changed, starts the server and waits for it to answer as the new version. Any failure puts files, libraries and database back. `data/updates/pending.json` keeps the server from starting on half-swapped files (`app/__init__.py`) and holds the trade tick until the new version is confirmed, so undoing never loses the record of an order.

### Consequences
- The checksum proves the download is intact and is what GitHub serves. It does not protect against someone who can publish releases to the repository; that account is the trust anchor, as it is for the installer download.
- The app icon, shortcut and login item are still the installer's: when their scripts change, the app asks to run it once.
- Files the new version no longer has are left in place, as the installer does.
- The replaced files stay in `data/updates/previous/` until the next update.
- The server ends with exit code 0 when asked to stop, so launchd doesn't restart it.

## ADR-021: One app, two countries

**Date:** 2026-12-21 · **Status:** Accepted · **Owner:** Maintainer

### Context
Coldbook assumed US dollars, US taxes and US services. In Canada, Copilot Money isn't sold, the Taxes page would be wrong, and the Coinbase code reads US dollar values and buys with US dollars, while accounts, Plaid, metals and read-only wallets can work.

### Alternatives Considered
- A separate Canadian build: two copies to maintain and release.
- Full support first (Canadian taxes, buying with CAD): much larger, and the useful part would wait for it.
- Show everything and label what doesn't work: leaves broken pages and wrong tax figures in view.

### Decision
One setting, `region` (US or CA), asked on the welcome page of a new install and changeable in Settings → Country; existing installs stay on US. It decides the home currency and which parts are shown (`app/services/region.py`). Hidden parts are refused on the server as well as left out of the pages, the trade tick doesn't run, and syncs neither read nor purge their data. Prices arrive in US dollars and are converted once, where a value is made (`app/services/fx.py`); without a rate the value is missing, never shown in the wrong currency. Snapshots record their currency, so history from before a switch is converted at each day's rate when it is read.

### Consequences
- The `*_usd` names stay and now mean the home currency. Renaming them would touch the whole app for no visible gain.
- Accounts in another currency are still listed and left out of totals, as before; in Canada that includes US dollar accounts.
- Amounts the user typed (costs, estimates, property values) are not converted by a switch, and Settings says so.
- New code that adds up money must use `fx.HomePrices` and `region.currency()`, and a new part that only works in one country needs a `region` feature.

## ADR-022: Setup guide and guided tour

**Date:** 2026-12-21 · **Status:** Accepted · **Owner:** Maintainer

### Context
The app has grown to six pages, many kinds of accounts and several plugins, and a new install opened on an empty dashboard that only suggested connecting a Ledger.

### Alternatives Considered
- A tour library (Shepherd, Driver.js): one more dependency to vendor, and none of them carries a tour across pages by itself.
- One combined flow: mixes entering data with explaining pages, and can't be repeated later.
- A video or a long help page: goes out of date with every release.

### Decision
Two separate things. The setup guide (`/setup`) opens once after the disclaimer on a new install, asks what to track and shows only those steps. It calls the same routes as Settings and Accounts, so validation, step-up and key storage are the same, and never turns buying on. Its place is one `setting` row, `setup:guide`. The tour is a small script (`tour.js`) that spotlights `data-tour` anchors across pages, keeps its place in `sessionStorage` and only reads. On an empty install it offers demo mode, so there is something to see.

### Consequences
- Renaming or removing an anchor breaks a test instead of the tour.
- Steps for parts hidden in Canada are left out of both.
- New features need a tour step to be found there; nothing adds one automatically.

## ADR-023: Dollar stablecoins on Ethereum accounts

**Date:** 2026-12-24 · **Status:** Accepted · **Owner:** Maintainer

### Context
Ethereum accounts were read for ETH only, so USDT or USDC received on a hardware wallet was missing from net worth.

### Alternatives Considered
- Read every ERC-20 token an address holds: active addresses collect scam tokens with invented names and prices, and they would show up as money.
- Let the user add token contracts by hand: pasting a wrong contract is the very mistake scammers hope for.
- Make them full coins in `ASSETS`: they would get an add-account form, a send tab, price charts and tax lots they don't need.

### Decision
Read exactly two tokens, by their contract addresses in `app/assets.py` (`STABLECOINS`), on the Ethereum accounts already added. Balances are the contracts' `balanceOf` from public nodes (no key); transfers come from Blockscout with the user's key and are `transaction` rows of that token. Balances are in `tokenbalance`, keyed by the Ethereum account's fingerprint, so label and owner are the account's own. They are cash: valued at Coinbase's rate, past transfers at one dollar, no tax lots, the same as at Coinbase.

### Consequences
- Transfers of zero are dropped (address poisoning), and incoming amounts under a cent carry a warning.
- The gas of a token transfer stays on the ETH side, as a network fee row.
- When Blockscout fails for one account, no transfers are saved for that token until every account can be read, so half of a move between two of your accounts never looks like income.
- Tokens on other networks (Tron, Solana, Base) are still not seen.

## ADR-024: Open the Copilot app before a sync

**Date:** 2026-12-24 · **Status:** Accepted · **Owner:** Maintainer

### Context
Coldbook reads the copy of the data that the Copilot Mac app keeps on disk. Only that app updates the copy. With it closed, edits made in Copilot on a phone didn't arrive, and nothing said how old the data was.

### Alternatives Considered
- Only show the age: honest, but useless when syncing from a phone, away from the Mac.
- Ask Copilot's server directly: it only accepts approved apps (see the plugin's notes).
- Quit and reopen Copilot each time: it could interrupt someone using it, and its lock would ask for Touch ID at every sync.

### Decision
When Copilot isn't running, the sync opens it hidden (`open -g -j`), waits at most 20 seconds for its copy to hear from the server, and leaves it open. A running Copilot is left alone: it keeps its copy current, also while locked. On by default, with a switch on Copilot's card. The age shown is the copy's last contact with Copilot's server, not the newest balance date.

### Consequences
- With Copilot's app lock on, its Touch ID request may appear when it is opened. It can be ignored: refreshing doesn't need it.
- Opening makes Copilot reorganize its files, so a read during which files were replaced is repeated, and reported when it never settles.

## ADR-025: Loan analysis from balances, not from payments

**Date:** 2026-12-26 · **Status:** Accepted · **Owner:** Maintainer

### Context
A loan was only a balance. Its payoff date, interest and history need the terms, which no source provides reliably, and one kept by hand in Copilot has no balance history there.

### Alternatives Considered
- Split every payment found among the transactions into principal and interest: payments change with taxes and insurance, some are missing, and a payment to a lender may be for another loan.
- Store a computed month-by-month schedule: it would go stale with every new balance or rate.

### Decision
The user enters the terms (`loanterms`), kept apart from the account. Everything else is computed when the panel is opened. Between two known balances the months are filled in with the even payment that leads from one to the other at the loan's rate, so principal is exact at every known balance and interest is labelled an estimate. Payments found by payee only check the entered figures. For Copilot accounts without a balance history, each change seen by a sync or recorded in `snapshot` is kept as a balance point.

### Consequences
- One fixed rate is assumed for the whole loan; an adjustable or refinanced loan is entered as it is now.
- Canadian mortgages can use semi-annual compounding.

## ADR-026: Property tax from payments, public records and typed bills, kept apart

**Date:** 2026-12-26 · **Status:** Accepted · **Owner:** Maintainer

### Context
The full cost of a home needs its property tax. Some people pay it directly, others through the loan's escrow, and no single source has it for everyone.

### Alternatives Considered
- One yearly figure per property: no history, and a lookup would overwrite what the user typed.
- Read county websites: each one differs and most forbid it.

### Decision
Bills are rows per year and source (`propertytax`: `record` from RentCast, `yours` typed in, which wins). Payments are matched by payee when the page is opened and never stored. Today's yearly tax is the newest typed bill, else the last year of payments, else the newest record. Escrow only stands in for tax or insurance that isn't known, so nothing counts twice.

### Consequences
- One more RentCast call per property every 90 days, within the same monthly budget.
- Payments count toward the tax year they fall in, which starts in July in California and in January elsewhere unless the user picks another month.
- With several properties, payments are matched only after the user enters each one's payee.

## ADR-027: A page for real estate, separate from Accounts and Settings

**Date:** 2026-12-26 · **Status:** Accepted · **Owner:** Maintainer

### Context
A home was split over three places: its value and details in Settings, its mortgage in a narrow panel on the Accounts page, and its equity and costs at the bottom of that panel.

### Alternatives Considered
- A tab on the Accounts page, like Metals: still one level down, and Accounts already has three tabs.
- A wider loan panel: the home's costs don't belong to a loan, and a home without one had no place at all.

### Decision
`/real-estate` shows one property at a time, with a list to pick from when there are several. Its settings open beside it and left the Settings page, which keeps only the RentCast key. The account panel shows a loan on a home as a summary with a link, and every other loan in full. Both build on the same template parts and script. The routes that save changes stay as they were.

### Consequences
- The desktop bar has six pages. On phones the tab bar stays at five, so Real estate is under More, like Taxes.
- Amounts are for the whole property, not scaled by the All, Mine and Entity views.

## ADR-028: An emergency packet that opens without Coldbook

**Date:** 2026-12-27 · **Status:** Accepted · **Owner:** Maintainer

### Context
If the person who runs Coldbook can't act, someone they trust needs instructions, a list of accounts and a few passwords. That person may have no technical help, and the computer may be locked, lost or switched off. The same information is the most valuable thing a thief could find.

### Alternatives Considered
- A dead man's switch in Coldbook that emails the information: the computer has to be running and online at exactly the time nobody looks after it, and a false alarm or a break-in sends everything out. Google's Inactive Account Manager runs without the computer and only has to carry one of three codes.
- Personal questions as the lock, judged by a local language model: answers that family and friends know are too easy to guess offline, and a model could shut out the right person or let in the wrong one.
- One password for everything: whoever has it can read it at once, and losing it loses everything.
- A page inside Coldbook for the other person: needs this computer and its passwords.

### Decision
- The plugin `emergency` keeps a working copy in `data/emergency/vault.json`, encrypted with AES-256-GCM under a key from a separate emergency password (Argon2id). It's outside the database, so backups, exports and Ask Coldbook never see it.
- It makes one HTML file. The content has a random key, stored three times, each time wrapped for one pair of codes (AB, AC, BC) with a key derived from both (HKDF-SHA256). Codes carry 130 random bits, so slow password hashing isn't needed, and the browser's own WebCrypto opens the file offline.
- Codes stay the same when the packet is made again, so cards and the timed email stay valid. New codes are a separate step.
- Personal questions come after the codes, use fixed spelling rules, and give way after three rounds. They are a reminder and a sanity check, not security: they sit inside content that the codes already opened.
- Boxes with a recovery phrase or a private key are emptied before saving and marked on the page, and the rest is saved. The page asks for where the paper is instead.
- The page and its endpoints refuse phone access. Setup, new codes, a new emergency password and erasing need step-up.

### Consequences
- Anyone with a copy and two of its codes can read it for good. Replacing codes only protects later packets, and the page says so.
- A forgotten emergency password can't be recovered. An existing packet still opens with its codes.
- A wallet passphrase can be any text, so it can't be recognized and refused. The page only warns about it.
- The file format is versioned, because old copies must keep opening.

---

## ADR-029: BlockCypher as the backup for Litecoin

**Date:** 2027-01-02 · **Status:** Accepted · **Owner:** Maintainer

### Context
Litecoin was read from litecoinspace.org alone. In December 2026 it failed twice, the second time for days: address lookups gave HTTP 502 while its newest block was days old. There is no second public Esplora for Litecoin.

### Alternatives Considered
- Trezor's Blockbook server: refuses programs that aren't Trezor's own.
- Public JSON-RPC nodes: can't look up an address.
- A provider with a free key: one more account to open for something that is rarely needed.

### Decision
- `services/litecoin.py` asks litecoinspace.org first. When it fails, or its newest block is over three hours old, the rest of that sync goes to BlockCypher, which needs no key. Its answers are translated into Esplora's shape, so `utxo.py` stays the same for both.
- Only addresses are sent, never an xpub, although BlockCypher could scan one.
- BlockCypher allows 100 requests an hour. While it is in use, never-used addresses beyond the next three per chain are looked up once a day instead of on every sync.
- Incomplete answers (a transaction or a history with parts left out) are an error, never saved.

### Consequences
- A second company can see the Litecoin addresses while the backup is in use. Help and the README say so.
- Coins sent to an address more than three ahead can show up to a day late on the backup.
- Someone with many Litecoin accounts can reach the hourly limit. That sync fails with a clear message, and the next ones carry on from there.

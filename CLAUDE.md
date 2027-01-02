# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Coldbook is a private, local-only net-worth and crypto dashboard: a FastAPI + SQLite server bound to loopback, with a Jinja2 + Alpine.js + htmx UI. It runs on macOS and Windows (Linux for development). The repository is **public**: never commit real addresses, xpubs, keys, balances, people's names or screenshots of a real portfolio. Use the BIP test vectors and the made-up names "Jane Doe" and "Acme LLC".

## Commands

```bash
uv sync                                   # Python 3.12+ (installers pin 3.13 via .python-version)
uv run pytest -q                          # whole suite, uses fakes, no keys needed
uv run pytest tests/test_tax.py::test_name -q   # one test
scripts/run.sh [--reload]                 # http://localhost:8787 (Windows: scripts\run.cmd)
DEMO_AS_OF=2026-12-01 scripts/demo.sh 8788    # sample data only, no sign-in, for screenshots
scripts/build_css.sh                      # Tailwind standalone CLI (Mac binary), rebuilds app.css
scripts/package.sh dist                   # release zip from an allow-list, with privacy checks
```

There is no linter or formatter configured. Shell scripts are checked with `bash -n` / shellcheck at most.

## Architecture

- **Entry point `app/main.py`**: mounts every router (`app/api/*`, plus plugin routers), and holds the middleware that every request passes through: Host-header check (DNS rebinding; phone access adds allowed tailnet names via `services/remote_access.py`), the app header check (`X-Requested-With: coldbook` or `HX-Request`) against cross-site requests, the login lock (`services/auth.py`), the first-run disclaimer gate (`services/terms.py`, text in `app/legal.py`), the demo-mode gate and a strict CSP (no inline scripts, no remote origins; Alpine needs `'unsafe-eval'`).
- **Layers**: `app/api/` is thin HTTP routing; logic lives in `app/services/`. `app/models.py` holds all SQLModel tables; `app/config.py` is pydantic-settings (`.env`, refuses non-loopback hosts).
- **Database `app/db.py`**: SQLite in WAL mode at `data/crypto.db`. Tables derived from chains/Coinbase are dropped and rebuilt by a sync when `SCHEMA_VERSION` rises; the user's own data (Accounts page tables, properties, manual assets, `snapshot` history, `setting`) is never dropped, and new columns are added in place with `ALTER TABLE`. Preferences are rows in the key/value `setting` table.
- **Keys never touch the database or the browser**: they live in the OS keychain via `keyring` (service `coldbook`, `app/services/accounts.py`) or `.env`. Settings endpoints are write-only for keys; only fingerprints/labels come back. Private keys (`xprv`/`zprv`) are rejected.
- **Sync** (`app/services/sync.py`) orchestrates every coin: UTXO coins (BTC, LTC) are scanned from xpubs in `services/utxo.py` via Esplora (mempool.space default; LTC falls back to BlockCypher in `services/litecoin.py`); ETH/SOL/XRP are read by address in `services/chains/`. One coin failing gives status `partial`, never stops the others. Coinbase read-only sync is `services/coinbase.py`. `app/scheduler.py` (APScheduler) runs periodic sync, history snapshots, property refresh and the trade tick.
- **Money-moving code** (`services/trading.py`, `dca.py`, `transfers.py`, `moves.py`): off by default behind a Settings switch, with caps, step-up (fresh password/passkey) and a confirmation before every buy or send. Sends only go to addresses derived from the user's own hardware-wallet xpub. Changes here need tests and must keep those defaults.
- **Taxes** (`services/tax.py`, `tax_report.py`, `tax_import.py`): US federal only, per-wallet FIFO lots with optional HIFO, Form 8949; missing basis is flagged, never guessed.
- **Plugins** (`app/plugins/`): optional features registered in `PLUGINS` in `app/plugins/__init__.py`, state in `setting` as `plugin:<id>`. Core code must not import a plugin unless it is on. Current: `copilot_money` (Mac only), `ai_import`, `assistant` (Ask Coldbook chat: read-only tools over the services, every result through `privacy.clean`), `plaid`, `emergency` (encrypted packet opened by two of three codes; its content stays out of the database, logs and Ask Coldbook, and it is refused over phone access), `phone_access` (Tailscale serve, Funnel always refused).
- **Updates** (`services/updates.py` daily check, `updater.py` Update now, `update_helper.py` the stand-alone, standard-library swap with undo; ADR-019, ADR-020): after changing the last two, also run `python3 tests/update_trial.py`. A new top-level file in the release zip must be added to `updater.TOP`, or installed copies refuse the release.
- **Country** (`services/region.py`, ADR-021): US or Canada. Totals add up in `region.currency()`, and `*_usd` fields hold that currency; convert coin and metal prices with `services/fx.py`. Coinbase, Taxes, Copilot and US home values are off in Canada: check `region.has(...)` (`R.has(...)` in templates) and add new routes of those parts to `region._GATES`. `COLDBOOK_DEMO_REGION=CA` shows the sample as Canadian.
- **Demo mode** (`app/demo.py`, generator `app/demo_data.py`): `data/mode.json` or `COLDBOOK_DEMO=1` swaps the DB to `data/demo.db` (copied from the shipped `app/sample/demo.db`), installs a socket-level loopback-only network guard, a read-only fake keychain, frozen prices, and blocks writes listed in `demo.BLOCKED` (403 `X-Demo: blocked`). When `SCHEMA_VERSION` changes, regenerate the shipped sample with `scripts/make_demo_db.py --ship --as-of <date>` (a test fails otherwise). All screenshots (README, website) come from demo data only.
- **Amounts:** crypto amounts are integer base units (sats, gwei, lamports, drops; `app/assets.py`) or `Decimal` strings from Coinbase, never floats. USD values and the Accounts-page money columns (`ledgertx.amount`, balances, holdings) are floats, rounded for display (`docs/DECISIONS.md` ADR-004, ADR-012).

More depth: `docs/ARCHITECTURE.md` (components, data flow, security), `docs/DECISIONS.md` (why), `docs/DEVELOPMENT_PROTOCOL.md` (what to update when).

## UI conventions

- Pages are Jinja templates in `app/templates/` (`index.html` dashboard, `accounts.html`, `real_estate.html`, `spending.html`, `performance.html`, `tax.html`, …) with Alpine components in `app/static/js/`. No CDN scripts.
- `app/static/css/app.css` is prebuilt Tailwind and committed. A utility class not already in `app.css` will not work without a rebuild, so hand-written rules are appended to **both** `input.css` and `app.css`.
- Dark is the default theme; light overrides are `html.light` rules (`static/js/theme.js` sets the class before paint). New UI must look right in both, and on phones (bottom tab bar in `_mnav.html` / `mobile-nav.js`).
- New static JS/CSS files must be added to `_asset_version()` in `app/api/routes.py` (cache busting).
- The guided tour (`static/js/tour.js`) points at `data-tour="..."` anchors in the templates; a test checks each step's anchor exists. New pages or major features get a step there, and new kinds of accounts a step in the setup guide (`templates/setup.html`, `static/js/setup.js`, `app/api/setup.py`).
- Never truncate account labels; wrap them.
- OS-specific wording comes from `app/platform_info.py` (Jinja global `P`), not hard-coded "Keychain"/"Finder".

## Tests

- `tests/conftest.py` autouse fixtures replace the keychain, login store, terms acceptance and Tailscale CLI; tests never touch real keys or the real Keychain. `respx` fakes HTTP.
- `tests/test_auth.py::test_every_route_is_locked` walks every route: new routes are locked automatically, and any exception must be deliberate.
- `tests/test_release_notes.py` requires the top entry of `RELEASES` in `app/release_notes.py` to match `version` in `pyproject.toml`.
- `DISCLAIMER.md` must match `app/legal.py` (test); bump `TERMS_VERSION` when the disclaimer text changes.

## Install, packaging and release

- `scripts/app.conf` is the single source of the app name and system ids (`APP_NAME`, `BUNDLE_ID`, `LAUNCHD_LABEL`, old names to clean up). Installers, launchers and shortcut scripts read it; `LAUNCHD_LABEL` must match `app/api/server.py`; `deploy/launchd.plist` is a template filled from it.
- One-step installers: `Install Coldbook.command` → `scripts/install.sh` (Mac) and `Install Coldbook.cmd` → `scripts/install.ps1` (Windows). Idempotent, no admin rights, re-run = update, never touch `data/` or `.env`. The launchd agent runs `.venv/bin/python -m uvicorn` directly (no `uv sync`), so a release that adds a dependency needs the installer re-run. Mac and Windows script changes should be made in pairs.
- Server and launcher logs go to `data/` (`app.log`, `server.log`, `launcher.log`); `app.log` never contains keys.
- Release: bump `version` in `pyproject.toml` and the `coldbook` entry in `uv.lock`, add an entry at the top of `RELEASES` in `app/release_notes.py` (version, build number +1, date, highlights, fixes, written for the person using the app; also update `app/templates/_help.html` where it helps), merge to main. The maintainer then pushes the `v<version>` tag; `.github/workflows/release.yml` checks tag = pyproject = release notes, runs the tests, builds the zip with `scripts/package.sh` and publishes the GitHub release.
- `scripts/package.sh` ships only an allow-list of files and refuses to build if it finds databases, keys, xpubs, words from the local gitignored `data/privacy_words.txt` or values from the local database.

## Website (`site/`)

coldbook.app is a static site in `site/public/` (plain HTML/CSS/JS, no build step, self-hosted fonts, strict CSP in `_headers`, `/download` redirect in `_redirects`) served by a Cloudflare Worker (`site/wrangler.jsonc`). `.github/workflows/site.yml` deploys it on every push to main that touches `site/`. Preview with `python3 -m http.server 8090 -d site/public`. Site screenshots come from demo mode.

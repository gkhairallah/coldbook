# Coldbook

A private, local-only dashboard for your crypto and the rest of your net worth. It runs on your own computer, keeps its data in a local SQLite file, and never uploads anything.

> **Use at your own risk.** This is free software provided as is, without warranty. It is **not financial, investment, tax or legal advice**, and its tax features follow **US federal rules only**. Read [DISCLAIMER.md](DISCLAIMER.md) before you use it; the app asks you to accept it on first run.

![Coldbook dashboard with made-up sample data](docs/screenshots/dashboard.png)

_Screenshots use built-in sample data (Jane Doe, Acme LLC), never a real portfolio._

**Try it without your data:** Settings → Demo data switches to made-up sample data (or run `scripts/demo.sh`). Demo mode never opens your database or keys, makes no network calls, and can't buy or send. Switching back asks for your password or passkey.

## What it does

- **Hardware wallets, read-only.** Bitcoin and Litecoin from extended public keys (Legacy, SegWit, Native SegWit, Taproot, auto-detected), Ethereum, Solana and XRP by address. Public keys only: the app can see balances but can never move coins off your wallet.
- **Coinbase.** Read-only sync of balances, purchases and activity with a View key. Optional buys, recurring buys, sends to your own hardware wallet and moves between Coinbase portfolios, each with its own narrowly scoped key.
- **Accounts and transactions you keep yourself.** Bank, card, loan and investment accounts with just a balance, or with every transaction, categories, tags, holdings and transfers. Type them in, use the Excel template, import a workbook once (with undo), link a workbook that is read at every sync, or import any spreadsheet through an on-screen mapping you can save. Split a transaction over several categories; the last line fills itself in, so the lines always add up to the amount.
- **Spending and performance.** Income, spending, net and savings rate for a week, month, quarter or year against the period before or a year ago, by category, payee, tag and account, with CSV export and print. Monthly budgets per category show what is left, what is on pace and what went over, and can carry unspent money forward from a month you choose. A daily history shows how net worth and each account moved, like for like, with a line per coin and per fund or stock so buying or moving them never counts as a gain.
- **Cost basis and taxes (US only).** Per-wallet FIFO lots with optional HIFO standing orders, Form 8949 boxes, income, year-end lots and a ZIP to hand to your CPA. Missing basis is flagged, never guessed. Record keeping, not tax advice.

- **Real estate.** One page per home: value, loan and equity over time, the payoff date and what paying extra saves, and what the home costs a month with interest, property tax, insurance and HOA dues.
- **Net worth.** Properties (your own estimates, RentCast, last sale plus a regional house-price index), accounts you update by hand such as a pension (with a reminder), and a gold and silver inventory valued at spot.
- **United States and Canada.** Setup asks which one, and Settings → Country changes it. The Canadian version adds up in Canadian dollars and has accounts, Plaid with Canadian banks, spending, budgets, performance, properties, metals and read-only wallets. Coinbase, taxes and Copilot Money are US only for now.
- **Ownership.** Assign accounts to yourself, a business you own part of, or someone else, then view everything, only your share, or one entity at a time. Taxes keep separate books per owner.
- **Easy to start.** A setup guide for a new install, and a guided tour of every page that can run on made-up sample data.
- **An emergency packet.** An optional plugin prepares one encrypted file for someone you trust: first steps, your accounts, how to get in and who to call. Any two of three codes open it in a web browser, offline and without Coldbook.
- **Private by design.** Password or passkey lock, auto-lock, discreet mode, dark and light themes, and an in-app Help with release notes.
- **Backups.** Downloading a backup asks for your password or passkey; optional weekly automatic backups keep the last eight in `data/backups/`. A warning shows when a sync has failed three times in a row.

![Taxes page with sample data](docs/screenshots/taxes.png)

## Safety defaults

- **Trading and sending are off** on a new install. Turning them on in Settings → Coinbase needs the warning accepted and your password or passkey. Per-order, per-day and per-send caps, a stop switch and a fresh confirmation before every buy or send stay in place.
- Sends can only go to addresses derived from your own hardware wallet's public key, and stay with one owner.
- Keys live in the macOS Keychain or Windows Credential Manager, are write-only from the UI, and never appear in API responses or logs.

## Plugins (optional, off by default)

| Plugin | What it adds | Notes |
|---|---|---|
| AI import helper | Suggests how to map a spreadsheet Coldbook can't work out when you import it | Uses your own Anthropic API key. Sends sheet names, column headings and a few sample rows (amounts and names masked by default) only when you press the button, and shows the request first. |
| Ask Coldbook | A chat panel on every page that answers questions about your own net worth, crypto, taxes, spending and budgets | Uses your own Anthropic API key, or an Anthropic sign-in on the same computer (Settings installs `ant` and opens the sign-in for you). Both bill your Claude Console (API) account, not a Claude Pro/Max plan. Read-only. Sends your question and the results of the lookups it needs; keys, addresses, xpubs and transaction hashes never. Each answer shows exactly what was sent. Monthly cost cap. |
| Copilot Money | Bank, investment, card, loan and home balances from the Copilot Money Mac app, and optionally its transactions, fund and stock holdings and budgets | **Experimental and unofficial.** It reads the Copilot Mac app's private data cache, which Copilot doesn't document or support. An update can break it at any time, and reading that cache may not be allowed by Copilot's terms of service; check them first. Not affiliated with or endorsed by Copilot Money. Mac only. |

Turn plugins on in Settings → Plugins. Turning one off deletes everything it read.

## Install

Download the latest release zip (or clone this repository), then double-click **`Install Coldbook.command`** (Mac) or **`Install Coldbook.cmd`** (Windows). One
installer per OS does everything, needs no admin rights, and is safe to re-run. To update, press **Update now**
when Coldbook says a newer version is out (0.17.0 and later). By hand, or from an older version, unzip the new
release anywhere and run its installer: it finds your existing install and copies the new version into it,
never touching `data/`, then you can delete the unzipped folder. Along the way it clears the downloaded-file flag, installs `uv` if missing (which
installs Python), runs `uv sync`, removes leftovers from the old "Crypto Portfolio" name, builds the app icon
(Mac: `/Applications/Coldbook.app` + optional Dock; Windows: Start menu + desktop shortcut), optionally sets
up start-at-login (launchd agent / Task Scheduler), optionally sets up phone access over Tailscale, and opens the app. The only prompts are macOS
Gatekeeper or Windows SmartScreen the first time. Step by step, including what those prompts look like:
[GETTING_STARTED.md](GETTING_STARTED.md). Options: `scripts/install.sh --help`, or `-Yes -Autostart
-NoAutostart -Phone -NoPhone -NoDesktop -NoOpen -Uninstall` on Windows.

The app name and system ids (bundle id, launchd label, log name, earlier names to clean up) live in one
place: `scripts/app.conf`.

By hand (developers): `uv sync && scripts/run.sh` (Windows: `scripts\run.cmd`), then http://localhost:8787.

### App icon and start at login
The installer builds them. To redo just one piece: `scripts/make_app.sh [folder]` (Mac icon),
`scripts/install_launchd.sh` (Mac login agent, from the `deploy/launchd.plist` template).
Safari (Sonoma+) File → Add to Dock and Chrome/Edge "Install app" also work.

### Windows
Runs on Windows 10/11 with the same code. Keys go in Windows Credential Manager (via `keyring`), passkeys use Windows Hello at `http://localhost`. Installer: `Install Coldbook.cmd` (runs `scripts\install.ps1`, which uses the scripts below). Scripts: `scripts\run.cmd`, `scripts\make_shortcut.cmd` (Start menu and desktop shortcut running `scripts\launcher.ps1`, icon `app\static\icons\AppIcon.ico`), `scripts\install_autostart.cmd` (Task Scheduler task at log on, `-Remove` to undo), `scripts\reset_login.cmd`. Copilot Money is Mac-only and hidden on Windows. OS-specific wording lives in `app/platform_info.py` (Jinja global `P`). Step-by-step setup: GETTING_STARTED.md.

### Sharing a clean zip
`scripts/package.sh` builds `dist/Coldbook_<version>.build<N>.zip` from an allow-list of app files only (no `data/`, `.env`, `.venv`, logs or tests), then checks it for databases, keys, xpubs, any word listed in your local `data/privacy_words.txt`, and any value from your own database, and refuses to build if it finds one. Before a release, bump `version` in `pyproject.toml` (and the `coldbook` entry in `uv.lock`) and add an entry at the top of `app/release_notes.py`. Then push a tag (`git tag v0.5.1 && git push origin v0.5.1`): `.github/workflows/release.yml` runs the tests, builds the zip with this script and publishes the GitHub release with those notes.

## Security model

- **Loopback only.** The server refuses to bind anywhere but `localhost`, rejects foreign Host headers (DNS rebinding) and cross-site requests, and sends a strict Content Security Policy (no remote scripts).
- **Login lock.** Every page and API route needs a signed-in session (`tests/test_auth.py` checks every route). Argon2id password, optional passkeys (WebAuthn), HttpOnly SameSite=Strict cookie, auto-lock when idle or asleep, growing waits after wrong tries.
- **No secrets in the browser.** Settings is write-only for keys; the page only sees a fingerprint and label.
- **Public keys only.** Private keys (`xprv`, `zprv`) are rejected outright.
- **Privacy note.** Public block explorers (mempool.space by default; for Litecoin litecoinspace.org, or BlockCypher when that is down) see which addresses you look up and your IP. In the Canadian version the app also reads exchange rates from the Bank of Canada. For Bitcoin, point the app at your own node for full privacy. Once a day the app also asks GitHub for the latest version number (Settings → Sync and data → Updates turns that off).

Found a security problem? See [SECURITY.md](SECURITY.md).

## Development

```bash
uv run pytest     # runs offline with fakes; no keys or network needed
```

| Piece | Where |
|---|---|
| FastAPI app, middleware (lock, disclaimer gate, CSP) | `app/main.py` |
| Disclaimer text and notices | `app/legal.py`, `DISCLAIMER.md` |
| Wallet scanning (UTXO coins) and other chains | `app/services/utxo.py`, `app/services/chains/` |
| Coinbase read, trading, sends, portfolio moves | `app/services/coinbase.py`, `trading.py`, `transfers.py`, `moves.py` |
| Tax engine and CPA export | `app/services/tax.py`, `tax_report.py`, `tax_import.py` |
| Net worth, properties, manual assets, ownership | `app/api/networth.py`, `app/services/properties.py`, `manual_assets.py`, `ownership.py` |
| Plugins | `app/plugins/` |
| UI (Jinja2 + Alpine.js + htmx, prebuilt Tailwind CSS) | `app/templates/`, `app/static/` |

Crypto amounts are stored as integer base units or exact decimals, never floats; USD values and the Accounts page money columns are floats rounded for display (see [docs/DECISIONS.md](docs/DECISIONS.md)). See [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

## License

[MIT](LICENSE). Not affiliated with Ledger, Coinbase, Copilot Money or any other company named here; their names belong to their owners.

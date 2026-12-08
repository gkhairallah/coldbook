# Security policy

This app handles exchange API keys and can place orders and send crypto, so security reports are welcome and taken seriously.

## Reporting a vulnerability

Please **don't open a public issue** for a security problem. Use GitHub's private reporting instead: the repository's **Security** tab → **Report a vulnerability**. Include what you found, how to reproduce it, and what an attacker could do with it.

You should get a first reply within a week. This is a volunteer project, so there's no bug bounty and no guaranteed fix time, but confirmed issues are fixed before anything else and credited in the release notes if you'd like.

## Supported versions

Only the latest release gets security fixes.

## What's in scope

- Anything that leaks an API key, password hash, recovery code or session cookie, or lets another website or local user act on the app.
- Bypassing the login lock, the "confirm it's you" check, the trading/sending switch, the caps or the same-owner send rule.
- Ways to make the app send funds anywhere other than an address derived from the user's own hardware-wallet public key.

Out of scope: problems that need an attacker who already controls the user's computer account, and issues in third-party services the app talks to (report those to the service).

## How the app protects you (summary)

- Listens on `localhost` only, rejects other Host headers (DNS rebinding) and cross-site requests.
- Keys live in the operating system's credential store (macOS Keychain or Windows Credential Manager) and are write-only from the UI. No endpoint returns them, and logs never contain them.
- Hardware wallets are read from public keys only; private keys and seed phrases are refused.
- Password (Argon2id) or passkey login, auto-lock, and a fresh confirmation before buys, sends and key changes.
- Trading and sending are off until the user turns them on, with per-order, per-day and per-send caps and a stop switch.

Never paste a seed phrase or private key into an issue, a log or the app.

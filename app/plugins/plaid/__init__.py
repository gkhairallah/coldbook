"""Plaid plugin (optional, off by default; Settings → Plugins).

Links your own bank, card and loan logins through Plaid with YOUR OWN Plaid developer keys (a free Plaid account
on the Trial plan covers a handful of personal logins). Coldbook never sees your bank password: you sign in on
Plaid's own page (Hosted Link), so no Plaid script runs inside Coldbook and its strict CSP stays as it is.

    service.py  keys and access tokens (Keychain only), Hosted Link, /accounts/get + /transactions/sync, repairs
    api.py      /api/settings/plaid (keys, write-only) and /api/plaid/* (link, status, sync, remove)
"""

"""Emergency packet plugin (optional, off by default; Settings → Plugins, then /emergency). ADR-028.

You write down what someone you trust would need if you couldn't act: the first steps, the accounts, how to get into
the few things that open the rest, and who to call. Coldbook turns it into one encrypted file (the packet) and three
codes. Any two of the three open it, in any web browser, with no Coldbook, no internet and not on this computer.

    vault.py    your working copy: data/emergency/vault.json, encrypted with a password of its own
    packet.py   the packet file and its codes (AES-256-GCM, a key that each pair of codes can unwrap)
    service.py  accounts to fill in from Coldbook, refusal of recovery words, reminders, the made-up sample
    api.py      the page and /api/emergency/*
    packet.html, packet.js   what goes into the packet file (with static/js/emergency-match.js)

Nothing here is in the database, a backup of it, the keychain, a log line or Ask Coldbook.
"""

# Coldbook Roadmap

This document describes where Coldbook is heading. What has shipped is in `app/release_notes.py` (Help → What's New) and the GitHub releases; why things were built as they are is in `docs/DECISIONS.md`.

## Direction

Coldbook grows from a crypto dashboard into a private, local-only view of everything someone owns and spends, without giving up the rules it started with: nothing leaves the computer unless the user turns on a feature that says so, keys stay in the OS keychain, and anything that moves money is off by default.

## Next

These are the candidates for the next minor versions, in no fixed order. Each lands as its own pull request with tests and a release-notes entry.

### Budgets
Monthly amounts per category on the Spending page, with how much is left and a comparison with past months. Built on the existing transactions and categories; nothing new is fetched.

### Split transactions
One transaction spread over several categories (for example one store receipt that is part groceries, part household), counted correctly in Spending and in exports.

### Holdings from Copilot Money (plugin)
Bring investment holdings, not just balances, from the Copilot Money plugin into the Accounts page, like transactions today.

## Later / ideas

- More chains or tokens (ERC-20, SPL) for hardware-wallet accounts. Today ETH, SOL and XRP are tracked as the native coin only.
- A bank-connection plugin (for example Plaid or SimpleFIN) as an alternative to Copilot Money. Researched, not planned.
- Linux packaging (the code runs on Linux for development; there is no installer).
- Continuous integration on pull requests (today the tests run in the release workflow and locally).

## Not planned

- A hosted or multi-user version.
- Any feature that sends data to a third party without an explicit plugin switch and an on-screen explanation.
- Storing private keys or signing transactions for hardware wallets.

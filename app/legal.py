"""The disclaimer every user accepts on first run (/welcome), and the short notices shown elsewhere.

Bump TERMS_VERSION whenever the meaning of TERMS changes: everyone is asked to accept again.
DISCLAIMER.md at the top of the repository carries the same text; keep the two in step.
"""
from __future__ import annotations

TERMS_VERSION = "1"

TERMS: list[tuple[str, list[str]]] = [
    ("Use at your own risk", [
        "This is free, open-source software provided \"as is\", without warranty of any kind, express or implied, "
        "including the warranties of merchantability, fitness for a particular purpose, accuracy and "
        "non-infringement. You use it entirely at your own risk.",
        "Balances, prices, cost basis and tax figures may be wrong, late or incomplete. Always check them against "
        "your exchange, your wallet and your own records before you rely on them.",
    ]),
    ("Not financial, investment, tax or legal advice", [
        "Nothing in this app is financial, investment, tax, accounting or legal advice, or a recommendation to buy, "
        "sell or hold anything. Talk to a qualified professional before you make decisions.",
        "Tax features follow US federal rules only, as the authors understood them when they were written. They "
        "don't cover state, local or non-US rules, and the rules change. Have a CPA or tax professional review "
        "anything you file.",
    ]),
    ("Trading and sending can lose money", [
        "When you turn them on, buys, recurring buys, sends and portfolio moves act on your real Coinbase account "
        "with real money. Orders can fill at bad prices, fail, or fill only in part. Crypto sent to a wrong "
        "address, network or memo is usually gone for good, and no one can reverse it.",
        "Caps, confirmations and the stop switch reduce risk but don't remove it. Use API keys with the fewest "
        "permissions you need, keep caps low, and test with small amounts first.",
    ]),
    ("Your keys and data are your responsibility", [
        "The app runs only on your computer. You're responsible for keeping that computer, its backups, your API "
        "keys and your password secure. Never enter a seed phrase or private key into this app; it never needs one.",
        "Third-party services the app talks to (exchanges, block explorers, price and property data, optional "
        "plugins) have their own terms and may change or stop working at any time. This project isn't affiliated "
        "with or endorsed by any of them.",
    ]),
    ("Limitation of liability", [
        "To the fullest extent the law allows, the authors and contributors are not liable for any loss or damage of "
        "any kind, including lost funds, lost profits, trading losses, tax penalties or lost data, arising from "
        "using or being unable to use this software, even if told such loss was possible.",
        "If you don't agree with these terms, don't use the app.",
    ]),
]

ACCEPT_POINTS = [
    "I've read the above and use this app at my own risk.",
    "I understand it gives no financial, tax or legal advice, and that its tax features are US-only.",
]

TAX_NOTICE = ("US federal rules only. Not tax advice: figures may be incomplete or wrong. "
              "Have a CPA or tax professional review anything you file.")

TRADING_NOTICE = ("Buys, recurring buys, sends and moves use real money on your Coinbase account. Orders can fill "
                  "badly or fail, and crypto sent to a wrong address is usually lost for good. Caps and "
                  "confirmations reduce risk but don't remove it. Use at your own risk; this isn't financial advice.")

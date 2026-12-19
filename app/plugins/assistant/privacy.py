"""What may never be sent to the model provider, enforced on every tool result before it leaves this computer.

Two layers:
  1. Keys that are dropped wherever they appear: wallet addresses, xpubs, transaction hashes, explorer links,
     property street addresses, internal references and display-only fields (colors, emoji).
  2. A scan of every remaining string for things that look like keys, extended public keys, wallet addresses or
     transaction hashes (BTC/LTC legacy, SegWit and Taproot, ETH, SOL, XRP), replaced by "[hidden]". It catches
     them inside free text too, such as a payee or a note that someone pasted an address into.

Keys are never in the database to begin with (they live in the Keychain); this is the belt to that braces.
Metal location names are not read by any tool (they live in the Keychain as well).
"""
from __future__ import annotations

import math
import re

HIDDEN = "[hidden]"

DROP_KEYS = frozenset({
    # wallets and chains
    "address", "addresses", "first_address", "explorer_address", "explorer", "xpub", "zpub", "ypub", "descriptor",
    "tx_hash", "txid", "hash", "tx_hashes", "ref", "refs", "source_ref", "external_id", "fingerprint",
    # places, documents, secrets
    "street", "rentcast_subject", "hpi_cbsa", "cert", "cert_number", "serial", "location_name", "docs", "doc",
    "api_key", "key_name", "secret", "token", "password",
    # display only
    "color", "colors", "emoji", "category_emoji", "category_color", "icon", "explorer_url",
})

_B58 = "1-9A-HJ-NP-Za-km-z"
PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),  # an Anthropic key
    re.compile(r"-----BEGIN [A-Z ]+-----[\s\S]*?(-----END [A-Z ]+-----|$)"),  # a PEM private key
    re.compile(rf"\b(?:[xyzXYZtuvUV]pub|[xyzt]prv|Ltub|Mtub|Ltpv)[{_B58}]{{80,}}\b"),  # extended keys
    re.compile(r"\b(?:bc|tb|ltc|tltc)1[02-9ac-hj-np-zAC-HJ-NP-Z]{20,87}\b", re.I),  # SegWit / Taproot
    re.compile(r"\b0x[0-9a-fA-F]{40}\b"),  # ETH address
    re.compile(r"\b(?:0x)?[0-9a-fA-F]{64}\b"),  # transaction hash
    re.compile(rf"\b[{_B58}]{{32,44}}\b"),  # SOL address, Solana signature fragments, long base58 strings
    re.compile(rf"\b[13LM][{_B58}]{{25,34}}\b"),  # legacy BTC / LTC address
    re.compile(rf"\br[{_B58}]{{24,34}}\b"),  # XRP address
]


def scrub_text(text: str) -> str:
    for p in PATTERNS:
        text = p.sub(HIDDEN, text)
    return text


def clean(obj, depth: int = 0):
    """A copy of a tool result that is safe to send: dropped keys gone, secrets and addresses hidden, floats to
    8 places at most (coin amounts need them; the services already round money), NaN and infinity as None."""
    if depth > 12:
        return None
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            ks = str(k)
            if ks.lower() in DROP_KEYS:
                continue
            out[scrub_text(ks)] = clean(v, depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [clean(v, depth + 1) for v in obj]
    if isinstance(obj, bool) or obj is None or isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return round(obj, 8)
    if isinstance(obj, str):
        return scrub_text(obj)
    return scrub_text(str(obj))


def leaks(text: str) -> list[str]:
    """What in a text looks like something that must not be sent (used by tests over every tool's output)."""
    return [m.group(0) for p in PATTERNS for m in p.finditer(text)]

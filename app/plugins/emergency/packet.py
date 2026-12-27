"""The packet: one HTML file that opens offline in any web browser with any two of three codes.

Each code is 130 random bits, so guessing isn't possible and no slow hashing is needed. The content is encrypted with
AES-256-GCM under a random key made for that packet. That key is stored three times, wrapped for each pair of codes
(AB, AC, BC) with a key derived from both (HKDF-SHA256), so one code alone opens nothing. Everything is standard
primitives that a browser has built in (WebCrypto); packet.js does the same steps in the other direction.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from datetime import date
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.config import ROOT
from app.plugins.emergency.vault import b64, unb64

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
CODE_LEN, CHECK_LEN = 26, 2
PAIRS = ("AB", "AC", "BC")
HERE = Path(__file__).resolve().parent


def _check(label: str, body: str) -> str:
    """Two characters that catch a typing mistake and say which code this is. Not secret."""
    h = hashlib.sha256(f"coldbook-code/1|{label}|{body}".encode()).digest()
    return ALPHABET[h[0] % 32] + ALPHABET[h[1] % 32]


def new_code(label: str) -> str:
    body = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
    raw = body + _check(label, body)
    return f"{label}-" + "-".join(raw[i:i + 4] for i in range(0, len(raw), 4))


def new_codes() -> dict[str, str]:
    return {x: new_code(x) for x in "ABC"}


def body_of(code: str) -> str:
    """The secret part of a printed code."""
    return "".join(ch for ch in code.upper()[1:] if ch in ALPHABET)[:CODE_LEN]


def _kek(pair: str, codes: dict[str, str], pid: bytes) -> bytes:
    secret = (body_of(codes[pair[0]]) + "|" + body_of(codes[pair[1]])).encode()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=pid, info=f"coldbook-packet/1|{pair}".encode()).derive(secret)


def _aad(head: dict, what: str) -> bytes:
    return f"coldbook-packet/1|{head['id']}|{head['made']}|{int(head['practice'])}|{what}".encode()


def seal(content: dict, codes: dict[str, str], practice: bool = False, made: date | None = None) -> dict:
    pid, key = os.urandom(16), os.urandom(32)
    d = {"v": 1, "id": b64(pid), "made": (made or date.today()).isoformat(), "practice": practice, "wraps": {}}
    for pair in PAIRS:
        n = os.urandom(12)
        d["wraps"][pair] = {"n": b64(n), "c": b64(AESGCM(_kek(pair, codes, pid)).encrypt(n, key, _aad(d, pair)))}
    n = os.urandom(12)
    d["n"] = b64(n)
    d["c"] = b64(AESGCM(key).encrypt(n, json.dumps(content, ensure_ascii=False).encode(), _aad(d, "content")))
    return d


def unseal(d: dict, pair: str, codes: dict[str, str]) -> dict:
    """The way back, for tests. A person opens the packet in a browser (packet.js)."""
    w = d["wraps"][pair]
    key = AESGCM(_kek(pair, codes, unb64(d["id"]))).decrypt(unb64(w["n"]), unb64(w["c"]), _aad(d, pair))
    return json.loads(AESGCM(key).decrypt(unb64(d["n"]), unb64(d["c"]), _aad(d, "content")))


def html(sealed: dict) -> str:
    """The finished file. Everything is inside it: no links, no fonts or scripts from anywhere else."""
    page = (HERE / "packet.html").read_text(encoding="utf-8")
    script = ((ROOT / "app/static/js/emergency-match.js").read_text(encoding="utf-8")
              + "\n" + (HERE / "packet.js").read_text(encoding="utf-8"))
    data = json.dumps(sealed)  # base64, dates and booleans only: nothing in it can end the script element
    return page.replace("/*SCRIPT*/", script).replace("/*DATA*/", data)


def filename(sealed: dict) -> str:
    return f"{'PRACTICE ' if sealed['practice'] else ''}Emergency packet {sealed['made']}.html"

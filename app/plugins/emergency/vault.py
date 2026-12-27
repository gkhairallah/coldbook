"""The working copy of the emergency packet: data/emergency/vault.json, readable by you only (0600).

The content is encrypted with AES-256-GCM under a key made from the emergency password (Argon2id). The password is
separate from the sign-in password, is never stored, and can't be reset: without it the working copy is lost (a packet
already made still opens with its codes). What stays readable in the file is only what the reminder needs: dates,
and the ids of the accounts Coldbook knew when the last packet was made (no names).

While it's open, the key is kept in memory for the browser session that opened it (locking Coldbook ends that
session), and forgotten after OPEN_SECONDS without use, on "Close" and when the server stops.
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
from pathlib import Path

from argon2.low_level import Type, hash_secret_raw
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import get_settings

OPEN_SECONDS = 15 * 60
MIN_PASSWORD = 12
FREE_ATTEMPTS = 5
KDF = {"name": "argon2id", "t": 4, "m": 128 * 1024, "p": 4}
_AAD = b"coldbook-emergency-vault/1"

_lock = threading.RLock()
_open: dict[str, tuple[bytes, float]] = {}  # session -> (key, last used)
_fails = {"count": 0, "until": 0.0}


class VaultError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def path() -> Path:
    return get_settings().DATABASE_PATH.parent / "emergency" / "vault.json"


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def unb64(s: str) -> bytes:
    return base64.b64decode(s)


def exists() -> bool:
    return path().exists()


def _sweep() -> None:
    """Forget keys nobody used for OPEN_SECONDS, even when nothing asks for them again."""
    with _lock:
        for k in [k for k, (_, used) in _open.items() if time.time() - used > OPEN_SECONDS]:
            del _open[k]
        if _open:
            _later()


def _later() -> None:
    t = threading.Timer(OPEN_SECONDS + 1, _sweep)
    t.daemon = True
    t.start()


def _remember(session: str, key: bytes) -> None:
    if not _open:
        _later()
    _open[session] = (key, time.time())


def _read() -> dict:
    try:
        return json.loads(path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise VaultError("Set up the emergency packet first", 404) from None
    except (OSError, ValueError):
        raise VaultError("data/emergency/vault.json can't be read. The copy before it is vault.prev.json", 500) from None


def _write(d: dict) -> None:
    """Whole file at once, keeping the one before it as vault.prev.json."""
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(p.parent, 0o700)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(d, f)
        f.flush()
        os.fsync(f.fileno())
    if p.exists():
        os.replace(p, p.with_name("vault.prev.json"))
    os.replace(tmp, p)


def _derive(password: str, salt: bytes, kdf: dict) -> bytes:
    return hash_secret_raw(password.encode(), salt, time_cost=kdf["t"], memory_cost=kdf["m"], parallelism=kdf["p"],
                           hash_len=32, type=Type.ID)


def _seal(d: dict, key: bytes, content: dict) -> None:
    nonce = os.urandom(12)
    d["n"] = b64(nonce)
    d["c"] = b64(AESGCM(key).encrypt(nonce, json.dumps(content, ensure_ascii=False).encode(), _AAD))


def _unseal(d: dict, key: bytes) -> dict:
    return json.loads(AESGCM(key).decrypt(unb64(d["n"]), unb64(d["c"]), _AAD))


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise VaultError(f"Use at least {MIN_PASSWORD} characters")


def create(session: str, password: str, content: dict) -> None:
    check_password(password)
    with _lock:
        if exists():
            raise VaultError("The emergency packet is already set up", 409)
        salt = os.urandom(16)
        key = _derive(password, salt, KDF)
        d = {"v": 1, "kdf": KDF, "salt": b64(salt), "meta": {}}
        _seal(d, key, content)
        _write(d)
        _open.clear()
        _remember(session, key)


def unlock(session: str, password: str) -> None:
    with _lock:
        wait = _fails["until"] - time.time()
        if wait > 0:
            raise VaultError(f"Too many attempts. Try again in {int(wait) + 1} s", 429)
        d = _read()
        key = _derive(password, unb64(d["salt"]), d["kdf"])
        try:
            _unseal(d, key)
        except InvalidTag:
            _fails["count"] += 1
            if _fails["count"] >= FREE_ATTEMPTS:
                _fails["until"] = time.time() + min(900, 30 * 2 ** (_fails["count"] - FREE_ATTEMPTS))
            raise VaultError("That isn't the emergency password", 403) from None
        _fails.update(count=0, until=0.0)
        _remember(session, key)


def close(session: str | None = None) -> None:
    with _lock:
        _open.clear() if session is None else _open.pop(session, None)


def is_open(session: str) -> bool:
    with _lock:
        k = _open.get(session)
        if k and time.time() - k[1] > OPEN_SECONDS:
            _open.pop(session, None)
            k = None
        return k is not None


def _key(session: str) -> bytes:
    if not is_open(session):
        raise VaultError("Enter the emergency password to continue", 423)
    key = _open[session][0]
    _open[session] = (key, time.time())
    return key


def load(session: str) -> dict:
    with _lock:
        return _unseal(_read(), _key(session))


def save(session: str, content: dict, meta: dict | None = None) -> None:
    with _lock:
        key, d = _key(session), _read()
        try:
            _unseal(d, key)  # the file was replaced under us: never write over a vault this key can't open
        except InvalidTag:
            _open.pop(session, None)
            raise VaultError("Enter the emergency password to continue", 423) from None
        _seal(d, key, content)
        d["meta"] = {**d.get("meta", {}), **(meta or {})}
        _write(d)


def change_password(session: str, old: str, new: str) -> None:
    check_password(new)
    with _lock:
        unlock(session, old)
        content, d = load(session), _read()
        salt = os.urandom(16)
        key = _derive(new, salt, KDF)
        d.update(kdf=KDF, salt=b64(salt))
        _seal(d, key, content)
        _write(d)
        path().with_name("vault.prev.json").unlink(missing_ok=True)  # it still opens with the old password
        _open.clear()
        _remember(session, key)


def meta() -> dict:
    return _read().get("meta", {}) if exists() else {}


def erase() -> None:
    with _lock:
        close()
        for name in ("vault.json", "vault.prev.json", "vault.tmp"):
            path().with_name(name).unlink(missing_ok=True)

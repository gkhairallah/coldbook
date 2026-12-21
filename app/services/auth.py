"""Login lock: password (Argon2id), passkeys (WebAuthn), sessions, auto-lock and recovery.

Everything lives in data/auth.json (owner-only file), kept apart from crypto.db so Reset Database
doesn't sign you out. Nothing secret is stored in clear: the password and the recovery code are
Argon2id hashes, session cookies are stored as SHA-256 hashes, and passkeys are public keys.

Run `python -m app.services.auth reset-login` (scripts/reset_login.sh) to clear the login from
Terminal when both the password and the recovery code are lost. It keeps all data and keys.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.config import get_settings
from app.platform_info import P

log = logging.getLogger(__name__)

# Set by the test suite only (tests/conftest.py) so older tests don't need to sign in.
BYPASS = False

COOKIE = "cd_session"
LAUNCHER_HEADER = "x-launcher-token"
IDLE_CHOICES = (1, 5, 15, 30, 60)
DEFAULT_PREFS = {"autolock": True, "idle_minutes": 15, "lock_on_sleep": True, "mac_unlock": False}
STEP_UP_SECONDS = 5 * 60          # buys, sends, key changes: confirm again after 5 minutes
MAX_SESSION_LOCKING = 12 * 3600   # with auto-lock on: sign in again at least every 12 hours
MAX_SESSION_NO_LOCK = 30 * 86400  # with auto-lock off
IDLE_GRACE = 60                   # the page pings about once a minute while you're active
FREE_ATTEMPTS = 5
MAX_WAIT = 15 * 60
MIN_PASSWORD = 12
RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
CHALLENGE_TTL = 120

_ph = PasswordHasher()  # Argon2id, 64 MiB, t=3
_lock = threading.RLock()
_cache: dict | None = None
_cache_mtime: float = -1.0
_challenges: dict[bytes, tuple[str, float]] = {}


class RateLimited(Exception):
    def __init__(self, wait: int):
        super().__init__(f"Too many attempts. Try again in {wait} s")
        self.wait = wait


class AuthError(Exception):
    pass


# ---------------------------------------------------------------- storage

def data_dir() -> Path:
    return get_settings().DATABASE_PATH.parent


def auth_path() -> Path:
    return data_dir() / "auth.json"


def launcher_token_path() -> Path:
    return data_dir() / ".launcher_token"


def _blank() -> dict:
    return {"version": 1, "password": None, "recovery": None, "user_handle": None, "passkeys": [],
            "prefs": dict(DEFAULT_PREFS), "remote": {"enabled": False, "hosts": []}, "failures": {"count": 0, "until": 0.0}, "sessions": {}}


def _load() -> dict:
    """Read auth.json, re-reading it when the file changes (e.g. after reset_login.sh)."""
    global _cache, _cache_mtime
    p = auth_path()
    try:
        m = p.stat().st_mtime
    except FileNotFoundError:
        if _cache is None or _cache_mtime != 0.0:
            _cache, _cache_mtime = _blank(), 0.0
        return _cache
    if _cache is None or m != _cache_mtime:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.error("data/auth.json is unreadable; treating the login as not set up")
            d = _blank()
        base = _blank()
        base.update(d)
        base["prefs"] = {**DEFAULT_PREFS, **(d.get("prefs") or {})}
        base["remote"] = {"enabled": False, "hosts": [], **(d.get("remote") or {})}
        _cache, _cache_mtime = base, m
    return _cache


def _save(d: dict) -> None:
    global _cache, _cache_mtime
    p = auth_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    _cache, _cache_mtime = d, p.stat().st_mtime


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ---------------------------------------------------------------- state

def is_setup() -> bool:
    with _lock:
        return bool(_load().get("password"))


def prefs() -> dict:
    with _lock:
        return dict(_load()["prefs"])


def remote_prefs() -> dict:
    """Phone access over Tailscale (app/services/remote_access.py): {"enabled": bool, "hosts": [extra names]}."""
    with _lock:
        r = _load()["remote"]
        return {"enabled": bool(r.get("enabled", False)), "hosts": list(r.get("hosts") or [])}


def set_remote(enabled: bool | None = None, hosts: list[str] | None = None) -> dict:
    with _lock:
        d = _load()
        r = d["remote"]
        if enabled is not None:
            r["enabled"] = bool(enabled)
        if hosts is not None:
            r["hosts"] = list(dict.fromkeys(hosts))
        _save(d)
        return {"enabled": bool(r["enabled"]), "hosts": list(r["hosts"])}


def set_prefs(autolock: bool | None = None, idle_minutes: int | None = None, lock_on_sleep: bool | None = None,
              mac_unlock: bool | None = None) -> dict:
    with _lock:
        d = _load()
        p = d["prefs"]
        if autolock is not None:
            p["autolock"] = bool(autolock)
        if idle_minutes is not None:
            if idle_minutes not in IDLE_CHOICES:
                raise AuthError("Pick 1, 5, 15, 30 or 60 minutes")
            p["idle_minutes"] = idle_minutes
        if lock_on_sleep is not None:
            p["lock_on_sleep"] = bool(lock_on_sleep)
        if mac_unlock is not None:
            p["mac_unlock"] = bool(mac_unlock)
        _save(d)
        return dict(p)


def weakens(new: dict) -> bool:
    """True when a prefs change makes the lock less strict (needs a fresh confirmation)."""
    cur = prefs()
    if new.get("autolock") is False and cur["autolock"]:
        return True
    if new.get("idle_minutes") is not None and new["idle_minutes"] > cur["idle_minutes"]:
        return True
    if new.get("mac_unlock") and not cur["mac_unlock"]:  # a new way in
        return True
    return new.get("lock_on_sleep") is False and cur["lock_on_sleep"]


def password_problem(pw: str) -> str | None:
    if len(pw) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters"
    if len(pw) > 256:
        return "That's too long (256 characters at most)"
    if len(set(pw)) < 4:
        return "Use a less repetitive password"
    return None


# ---------------------------------------------------------------- attempts

def retry_after() -> int:
    with _lock:
        until = _load()["failures"].get("until", 0.0)
        return max(0, int(until - time.time() + 0.999))


def _check_wait() -> None:
    w = retry_after()
    if w:
        raise RateLimited(w)


def _failed(d: dict) -> None:
    f = d["failures"]
    f["count"] = int(f.get("count", 0)) + 1
    if f["count"] >= FREE_ATTEMPTS:
        f["until"] = time.time() + min(MAX_WAIT, 30 * 2 ** (f["count"] - FREE_ATTEMPTS))
    _save(d)
    log.warning("Failed unlock attempt (%d in a row)", f["count"])


def _succeeded(d: dict) -> None:
    d["failures"] = {"count": 0, "until": 0.0}


def attempts_left() -> int:
    with _lock:
        return max(0, FREE_ATTEMPTS - int(_load()["failures"].get("count", 0)))


def _verify(hash_: str | None, secret: str) -> bool:
    if not hash_:
        return False
    try:
        return _ph.verify(hash_, secret)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def check_password(pw: str) -> bool:
    """Rate-limited password check (sign-in and step-up)."""
    with _lock:
        _check_wait()
        d = _load()
        if _verify(d.get("password"), pw):
            _succeeded(d)
            if _ph.check_needs_rehash(d["password"]):
                d["password"] = _ph.hash(pw)
            _save(d)
            return True
        _failed(d)
        return False


# ---------------------------------------------------------------- sessions

def _new_session(d: dict) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    d["sessions"][_h(token)] = {"created": now, "active": now, "auth": now}
    return token


def _expired(s: dict, p: dict, now: float) -> bool:
    if p["autolock"]:
        if now - s["created"] > MAX_SESSION_LOCKING:
            return True
        if now - s["active"] > p["idle_minutes"] * 60 + IDLE_GRACE:
            return True
        return False
    return now - s["created"] > MAX_SESSION_NO_LOCK


def session(token: str | None) -> dict | None:
    if not token:
        return None
    with _lock:
        d = _load()
        key = _h(token)
        s = d["sessions"].get(key)
        if not s:
            return None
        if _expired(s, d["prefs"], time.time()):
            del d["sessions"][key]
            _save(d)
            return None
        return dict(s)


def touch(token: str) -> None:
    """Activity: keeps an auto-locking session open. Saved at most every 20 s."""
    with _lock:
        d = _load()
        s = d["sessions"].get(_h(token))
        if s and time.time() - s["active"] > 20:
            s["active"] = time.time()
            _save(d)


def mark_confirmed(token: str) -> None:
    with _lock:
        d = _load()
        s = d["sessions"].get(_h(token))
        if s:
            s["auth"] = s["active"] = s["reauth"] = time.time()
            _save(d)


def forget_confirmations() -> None:
    """Every session must confirm again before its next sensitive step (used when demo data is turned on, so
    whoever you hand the app to can't switch back to your data on a confirmation you just gave)."""
    with _lock:
        d = _load()
        for s in d["sessions"].values():
            s["auth"] = 0
            s.pop("reauth", None)
            s.pop("names_until", None)
        _save(d)


FRESH_SECONDS = 60  # a confirmation used for one thing only (showing location names) must be this recent


def take_fresh_confirmation(token: str | None) -> bool:
    """True once per password/passkey confirmation typed in the "Confirm it's you" dialog in the last minute, then
    used up. Signing in doesn't count, and neither does a confirmation already used for something else, so each
    reveal asks again even right after a sign-in or a buy."""
    if not token:
        return False
    with _lock:
        d = _load()
        s = d["sessions"].get(_h(token))
        if not s or not s.get("reauth") or time.time() - s["reauth"] > FRESH_SECONDS:
            return False
        s.pop("reauth", None)
        _save(d)
        return True


def open_names(token: str, seconds: int) -> None:
    with _lock:
        d = _load()
        s = d["sessions"].get(_h(token))
        if s:
            s["names_until"] = time.time() + seconds
            _save(d)


def names_open(token: str | None) -> bool:
    s = session(token)
    return bool(s) and time.time() < s.get("names_until", 0)


def close_names(token: str | None) -> None:
    if not token:
        return
    with _lock:
        d = _load()
        s = d["sessions"].get(_h(token))
        if s and s.pop("names_until", None) is not None:
            _save(d)


def recently_confirmed(token: str | None) -> bool:
    s = session(token)
    return bool(s) and time.time() - s["auth"] <= STEP_UP_SECONDS


def end_session(token: str | None) -> None:
    if not token:
        return
    with _lock:
        d = _load()
        if d["sessions"].pop(_h(token), None) is not None:
            _save(d)


def end_all(keep: str | None = None) -> int:
    with _lock:
        d = _load()
        k = _h(keep) if keep else None
        n = len(d["sessions"]) - (1 if k in d["sessions"] else 0)
        d["sessions"] = {h: s for h, s in d["sessions"].items() if h == k}
        _save(d)
        return n


# ---------------------------------------------------------------- password, setup, recovery

def _new_recovery(d: dict) -> str:
    raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(24))
    d["recovery"] = _ph.hash(raw)
    return "-".join(raw[i:i + 4] for i in range(0, 24, 4))


def _norm_code(code: str) -> str:
    return "".join(c for c in code.upper() if c.isalnum())


def setup(pw: str) -> tuple[str, str]:
    """First run: set the password. Returns (session token, recovery code)."""
    if (msg := password_problem(pw)):
        raise AuthError(msg)
    with _lock:
        d = _load()
        if d.get("password"):
            raise AuthError("A password is already set")
        d["password"] = _ph.hash(pw)
        d["user_handle"] = d.get("user_handle") or _b64(secrets.token_bytes(32))
        code = _new_recovery(d)
        _succeeded(d)
        token = _new_session(d)
        _save(d)
        log.info("Login password created")
        return token, code


def login(pw: str) -> str:
    if not check_password(pw):
        raise AuthError("Wrong password")
    with _lock:
        d = _load()
        token = _new_session(d)
        _save(d)
        return token


def change_password(pw: str, keep: str | None) -> None:
    if (msg := password_problem(pw)):
        raise AuthError(msg)
    with _lock:
        d = _load()
        d["password"] = _ph.hash(pw)
        _save(d)
    end_all(keep=keep)
    log.info("Login password changed; other sessions signed out")


def new_recovery_code() -> str:
    with _lock:
        d = _load()
        code = _new_recovery(d)
        _save(d)
        return code


def has_recovery() -> bool:
    with _lock:
        return bool(_load().get("recovery"))


def recover(code: str, new_pw: str) -> tuple[str, str]:
    """Forgot password: the one-time recovery code sets a new password. Returns (token, new code)."""
    if (msg := password_problem(new_pw)):
        raise AuthError(msg)
    with _lock:
        _check_wait()
        d = _load()
        if not _verify(d.get("recovery"), _norm_code(code)):
            _failed(d)
            raise AuthError("That recovery code doesn't match")
        _succeeded(d)
        d["password"] = _ph.hash(new_pw)
        d["sessions"] = {}
        new_code = _new_recovery(d)
        token = _new_session(d)
        _save(d)
        log.info("Password reset with the recovery code; a new code was issued")
        return token, new_code


def reset_login() -> None:
    """Clear password, recovery code, passkeys and sessions. Keeps auto-lock settings."""
    with _lock:
        d = _load()
        keep, remote = d["prefs"], d["remote"]
        d = _blank()
        d["prefs"], d["remote"] = keep, remote
        _save(d)
        log.info("Login cleared; the app will ask to create a new password")


# ---------------------------------------------------------------- passkeys

def passkeys() -> list[dict]:
    with _lock:
        return [{"id": k["id"], "name": k["name"], "created": k["created"], "last_used": k.get("last_used"),
                 "rp_id": k.get("rp_id", "localhost")} for k in _load()["passkeys"]]


def _new_challenge(purpose: str) -> bytes:
    now = time.time()
    for c, (_, exp) in list(_challenges.items()):
        if exp < now:
            del _challenges[c]
    c = secrets.token_bytes(32)
    _challenges[c] = (purpose, now + CHALLENGE_TTL)
    return c


def _take_challenge(client_data_b64: str, purpose: str) -> bytes:
    try:
        cd = json.loads(_unb64(client_data_b64))
        c = _unb64(cd["challenge"])
    except Exception as e:  # noqa: BLE001
        raise AuthError("Passkey response was malformed") from e
    got = _challenges.pop(c, None)
    if not got or got[0] != purpose or got[1] < time.time():
        raise AuthError("That passkey request expired. Try again")
    return c


def registration_options(rp_id: str) -> str:
    from webauthn import generate_registration_options, options_to_json
    from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                          ResidentKeyRequirement, UserVerificationRequirement)

    with _lock:
        d = _load()
        if not d.get("user_handle"):
            d["user_handle"] = _b64(secrets.token_bytes(32))
            _save(d)
        opts = generate_registration_options(
            rp_id=rp_id, rp_name="Coldbook", user_name="Coldbook", user_display_name=f"Coldbook ({P['this_machine']})",
            user_id=_unb64(d["user_handle"]), challenge=_new_challenge("register"),
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED),
            exclude_credentials=[PublicKeyCredentialDescriptor(id=_unb64(k["id"])) for k in d["passkeys"]],
        )
        return options_to_json(opts)


def register_passkey(credential: dict, name: str, rp_id: str, origin: str) -> dict:
    from webauthn import verify_registration_response

    ch = _take_challenge(credential.get("response", {}).get("clientDataJSON", ""), "register")
    try:
        v = verify_registration_response(credential=credential, expected_challenge=ch, expected_rp_id=rp_id,
                                         expected_origin=origin, require_user_verification=True)
    except Exception as e:  # noqa: BLE001
        raise AuthError("The passkey couldn't be verified") from e
    with _lock:
        d = _load()
        cid = _b64(v.credential_id)
        if any(k["id"] == cid for k in d["passkeys"]):
            raise AuthError("That passkey is already added")
        k = {"id": cid, "public_key": _b64(v.credential_public_key), "sign_count": v.sign_count,
             "name": (name or "Passkey").strip()[:60], "created": time.time(), "last_used": None, "rp_id": rp_id}
        d["passkeys"].append(k)
        _save(d)
        log.info("Passkey added")
        return {"id": cid, "name": k["name"], "created": k["created"], "last_used": None, "rp_id": rp_id}


def remove_passkey(cid: str) -> bool:
    with _lock:
        d = _load()
        before = len(d["passkeys"])
        d["passkeys"] = [k for k in d["passkeys"] if k["id"] != cid]
        if len(d["passkeys"]) != before:
            _save(d)
            log.info("Passkey removed")
            return True
        return False


def authentication_options(rp_id: str, purpose: str) -> str:
    from webauthn import generate_authentication_options, options_to_json
    from webauthn.helpers.structs import PublicKeyCredentialDescriptor, UserVerificationRequirement

    with _lock:
        all_keys = _load()["passkeys"]
        # A passkey belongs to the address it was added on (localhost, or this computer's Tailscale name).
        ids = [k["id"] for k in all_keys if k.get("rp_id", "localhost") == rp_id]
    if not ids:
        raise AuthError("No passkey has been added at this address yet. Sign in with your password, then add one in "
                        "Settings → Security" if all_keys else "No passkey has been added yet")
    opts = generate_authentication_options(
        rp_id=rp_id, challenge=_new_challenge(purpose),
        allow_credentials=[PublicKeyCredentialDescriptor(id=_unb64(i)) for i in ids],
        user_verification=UserVerificationRequirement.REQUIRED)
    return options_to_json(opts)


def verify_passkey(credential: dict, purpose: str, rp_id: str, origin: str) -> None:
    from webauthn import verify_authentication_response

    _check_wait()
    ch = _take_challenge(credential.get("response", {}).get("clientDataJSON", ""), purpose)
    with _lock:
        d = _load()
        k = next((k for k in d["passkeys"] if k["id"] == credential.get("rawId", credential.get("id"))), None)
        if not k or k.get("rp_id", "localhost") != rp_id:
            raise AuthError("That passkey isn't one of this app's passkeys")
        try:
            v = verify_authentication_response(
                credential=credential, expected_challenge=ch, expected_rp_id=rp_id, expected_origin=origin,
                credential_public_key=_unb64(k["public_key"]), credential_current_sign_count=k["sign_count"],
                require_user_verification=True)
        except Exception as e:  # noqa: BLE001
            raise AuthError("The passkey couldn't be verified") from e
        k["sign_count"] = v.new_sign_count
        k["last_used"] = time.time()
        _succeeded(d)
        _save(d)


def passkey_login(credential: dict, rp_id: str, origin: str) -> str:
    verify_passkey(credential, "login", rp_id, origin)
    with _lock:
        d = _load()
        token = _new_session(d)
        _save(d)
        return token


def mac_confirmed(purpose: str) -> str | None:
    """After macOS approved (Unlock with this Mac): a new session for "login", nothing for "reauth"."""
    with _lock:
        d = _load()
        _succeeded(d)
        token = _new_session(d) if purpose == "login" else None
        _save(d)
    log.info("Unlocked with this Mac (%s)", purpose)
    return token


# ---------------------------------------------------------------- launcher

def ensure_launcher_token() -> None:
    """The launcher (Dock app or Start menu shortcut) reads this owner-only file to check and restart the server while locked."""
    p = launcher_token_path()
    if p.exists():
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(secrets.token_urlsafe(32))


def launcher_ok(value: str | None) -> bool:
    if not value:
        return False
    try:
        want = launcher_token_path().read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return bool(want) and hmac.compare_digest(want, value.strip())


# ---------------------------------------------------------------- sleep

_watch_stop = threading.Event()


_TICK = 10  # seconds between checks


def slept_seconds(wall_delta: float, mono_delta: float, tick: float = _TICK) -> float:
    """How long the computer slept between two checks, roughly.

    macOS: the monotonic clock stops during sleep, so wall time runs ahead of it.
    Windows: the monotonic clock keeps counting during sleep, but this thread doesn't run, so the gap
    between two checks is much longer than the tick. Take whichever signal is larger.
    """
    return max(wall_delta - mono_delta, wall_delta - tick)


def _watch_sleep() -> None:
    last_wall, last_mono = time.time(), time.monotonic()
    while not _watch_stop.wait(_TICK):
        wall, mono = time.time(), time.monotonic()
        slept = slept_seconds(wall - last_wall, mono - last_mono)
        last_wall, last_mono = wall, mono
        if slept > 30 and prefs()["lock_on_sleep"]:
            n = end_all()
            if n:
                log.info("Computer slept for %d s: locked", int(slept))


def start_sleep_watch() -> None:
    _watch_stop.clear()
    threading.Thread(target=_watch_sleep, name="sleep-watch", daemon=True).start()


def stop_sleep_watch() -> None:
    _watch_stop.set()


# ---------------------------------------------------------------- CLI

def _cli() -> None:
    import sys

    if sys.argv[1:] != ["reset-login"]:
        print("Usage: python -m app.services.auth reset-login")
        raise SystemExit(2)
    if not is_setup() and not passkeys():
        print("No login is set. The app will ask you to create a password.")
        return
    print("This clears the app's password, recovery code and passkeys.")
    print("Your data and Keychain keys are kept. The app will then ask you to create a new password.")
    if input("Type RESET to continue: ").strip() != "RESET":
        print("Nothing changed.")
        raise SystemExit(1)
    reset_login()
    print("Done. Open the app to create a new password.")


if __name__ == "__main__":
    _cli()

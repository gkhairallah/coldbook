"""Unlock with this Mac: macOS's own approval prompt (Touch ID, Apple Watch or the Mac's password).

Passkeys live in iCloud Keychain, and macOS never lets an Apple Watch approve them: with the lid closed it
asks for the Mac's password instead. This asks macOS directly (LocalAuthentication,
LAPolicyDeviceOwnerAuthentication), the same prompt other Mac apps use, which offers the Watch's
double-click when Touch ID can't be reached.

Only on a Mac, only from a browser on this Mac (never over phone access: the prompt would appear on the Mac,
not on the phone), and only when it's turned on in Settings → Security. Needs the optional
pyobjc-framework-LocalAuthentication library, which the Mac installer adds.
"""
from __future__ import annotations

import logging
import threading

from app.platform_info import IS_MAC

log = logging.getLogger(__name__)

POLICY_DEVICE_OWNER = 2   # LAPolicyDeviceOwnerAuthentication: Touch ID, Apple Watch or the Mac's password
TIMEOUT = 90              # seconds before an unanswered prompt is withdrawn
ERR_USER_CANCEL = -2      # LAErrorUserCancel
ERR_SYSTEM_CANCEL = -4    # LAErrorSystemCancel (another app took focus, or the Mac locked)
ERR_APP_CANCEL = -9       # LAErrorAppCancel (our own timeout)

_busy = threading.Lock()  # one prompt at a time


class Unavailable(Exception):
    pass


class Busy(Exception):
    pass


def _framework():
    if not IS_MAC:
        raise Unavailable("Unlock with this Mac only works on a Mac")
    try:
        import LocalAuthentication  # type: ignore[import-not-found]  # pyobjc, Mac only
    except ImportError as e:
        raise Unavailable("Run the Coldbook installer again to add Unlock with this Mac") from e
    return LocalAuthentication


def available() -> bool:
    """True when this Mac can show the prompt (Touch ID, a paired Apple Watch or at least a password)."""
    try:
        la = _framework()
        ok, _err = la.LAContext.alloc().init().canEvaluatePolicy_error_(POLICY_DEVICE_OWNER, None)
        return bool(ok)
    except Unavailable:
        return False
    except Exception:  # noqa: BLE001
        log.exception("LocalAuthentication check failed")
        return False


def ask(reason: str) -> bool:
    """Show macOS's prompt and wait for it. True when approved; False when cancelled, refused or timed out.

    Raises Busy when a prompt is already showing and Unavailable when the Mac can't show one.
    """
    la = _framework()
    if not _busy.acquire(blocking=False):
        raise Busy("The Mac is already asking. Answer the prompt on the Mac")
    try:
        ctx = la.LAContext.alloc().init()
        ok, err = ctx.canEvaluatePolicy_error_(POLICY_DEVICE_OWNER, None)
        if not ok:
            raise Unavailable("This Mac can't show the unlock prompt right now")
        done = threading.Event()
        result: dict = {"ok": False, "code": None}

        def reply(success, error):  # called by macOS on its own thread
            result["ok"] = bool(success)
            result["code"] = int(error.code()) if error is not None else None
            done.set()

        ctx.evaluatePolicy_localizedReason_reply_(POLICY_DEVICE_OWNER, reason, reply)
        if not done.wait(TIMEOUT):
            ctx.invalidate()
            done.wait(5)
            log.info("Mac unlock prompt timed out")
            return False
        if not result["ok"] and result["code"] not in (ERR_USER_CANCEL, ERR_SYSTEM_CANCEL, ERR_APP_CANCEL):
            log.info("Mac unlock refused (LocalAuthentication error %s)", result["code"])
        return result["ok"]
    finally:
        _busy.release()

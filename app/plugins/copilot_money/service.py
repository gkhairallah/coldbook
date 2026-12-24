"""Copilot Money accounts (bank, investment, credit, loans, property) for the Net worth view.

Source: the Copilot Money Mac app's local data, read-only (see reader.py). Optional plugin, off by default.
Copilot's official MCP server only lets approved apps such as Claude or ChatGPT sign in, so a
local app can't use it.

No double counting: the dashboard already reads Coinbase and your Ledger wallets directly, so
Copilot's Coinbase account and any crypto wallet Copilot tracks by xpub/address are excluded
automatically. Every account also has an include/exclude switch in Settings.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from sqlmodel import Session, delete, select

from app.models import CopilotAccount, Setting, utcnow
from app.plugins.copilot_money import reader as copilot_local
from app.platform_info import IS_MAC, P

log = logging.getLogger(__name__)

from app.services.networth import CATEGORIES  # noqa: E402  (re-exported)
COINBASE_REASON = "Coinbase is synced directly by this app"
WALLET_REASON = "Crypto wallet: tracked directly by this app"


class CopilotError(Exception):
    pass


# ---------------------------------------------------------------------------
# Settings (stored in SQLite; there are no secrets here)
# ---------------------------------------------------------------------------


def _kv_get(s: Session, key: str) -> str | None:
    row = s.get(Setting, key)
    return row.value if row else None


def _kv_set(s: Session, key: str, value: str) -> None:
    row = s.get(Setting, key) or Setting(key=key, value=value)
    row.value = value
    s.add(row)


def data_root() -> Path:
    return Path(os.environ.get("COPILOT_DATA_DIR") or copilot_local.DEFAULT_ROOT)


def available() -> bool:
    if not P["copilot"] and not os.environ.get("COPILOT_DATA_DIR"):
        return False  # Copilot Money only has a Mac app (plus phone and web)
    try:
        return data_root().exists()
    except OSError:
        return False


def is_enabled(s: Session | None = None) -> bool:
    """Connected: the plugin is on (Settings → Plugins) and Copilot data was turned on."""
    from app import plugins

    if s is None:
        from app.db import get_engine

        with Session(get_engine()) as s2:
            return is_enabled(s2)
    return plugins.is_on(s, "copilot_money") and _kv_get(s, "copilot_enabled") == "1"


def auto_open(s: Session) -> bool:
    """Open the Copilot app in the background before a sync when it's closed (launch.py). On unless switched off."""
    return _kv_get(s, "copilot_auto_open") != "0"


def set_auto_open(s: Session, on: bool) -> None:
    _kv_set(s, "copilot_auto_open", "1" if on else "0")
    s.commit()


def set_enabled(s: Session, on: bool) -> None:
    if on:
        from app.services import history

        _kv_set(s, "copilot_enabled", "1")
        history.reset_copilot_backfill(s)  # fill in the history from Copilot's balance history at the next sync
        s.commit()
    else:
        purge(s)


def status(s: Session) -> dict:
    from app import plugins

    enabled = is_enabled(s)
    from app.plugins.copilot_money import transactions as cptx

    return {"plugin": plugins.is_on(s, "copilot_money"), "connected": enabled, "available": available(), "source": "Copilot Mac app",
            "data_as_of": _kv_get(s, "copilot_as_of") if enabled else None,
            # When Copilot's copy on this Mac last heard from Copilot's server: how fresh everything read from it is.
            "refreshed_at": _kv_get(s, "copilot_refreshed_at") if enabled else None,
            "can_auto_open": IS_MAC, "auto_open": auto_open(s),
            "transactions": enabled and cptx.is_on(s), "tx_report": cptx.report(s) if enabled else None}


# ---------------------------------------------------------------------------
# Mapping Copilot's account documents
# ---------------------------------------------------------------------------


def categorize(type_text: str) -> str:
    t = type_text.lower()
    if "credit" in t:
        return "credit"
    if any(k in t for k in ("loan", "mortgage", "liabilit", "line of credit", "heloc", "debt")):
        return "loan"
    if "crypto" in t:
        return "crypto"
    if any(k in t for k in ("real-estate", "real estate", "property", "home")):
        return "property"
    if any(k in t for k in ("invest", "brokerage", "retire", "401", "403b", "ira", "roth", "hsa", "529",
                            "pension", "stock", "securit")):
        return "investment"
    if any(k in t for k in ("depository", "checking", "saving", "cash", "money market", "venmo", "paypal",
                            "deposit", "bank", " cd")):
        return "cash"
    return "other"


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.replace(",", "").replace("$", ""))
        except ValueError:
            return None
    return None


def exclusion_reason(name: str, institution: str | None, subtype: str | None) -> str | None:
    text = f"{institution or ''} {name}".lower()
    if "coinbase" in text:
        return COINBASE_REASON
    if (subtype or "").lower() in ("crypto_by_address", "crypto_wallet") or "xpub" in text or "zpub" in text:
        return WALLET_REASON
    return None


def map_account(r: dict) -> dict | None:
    """One Copilot account document -> a row for CopilotAccount, or None to skip it."""
    if r.get("user_deleted") or r.get("provider_deleted"):
        return None  # removed in Copilot or at the bank; Copilot no longer counts it either
    bal = _num(r.get("current_balance"))
    if bal is None:
        bal = _num(r.get("available_balance"))
    if bal is None:
        return None
    name = str(r.get("nickname") or r.get("name") or r.get("official_name") or "Account")
    inst = r.get("institution_name") if isinstance(r.get("institution_name"), str) else None
    typ, sub = r.get("type"), r.get("subtype")
    type_text = " ".join(x for x in (typ, sub) if isinstance(x, str))
    updated = r.get("latest_balance_update")
    return {
        "id": str(r.get("id"))[:120],
        "name": name[:120],
        "institution": (inst or "")[:120] or None,
        "type": type_text[:80] or None,
        "category": categorize(type_text or name),
        "balance": bal,
        "currency": str(r.get("iso_currency_code") or "USD")[:8].upper(),
        "hidden": bool(r.get("user_hidden") or r.get("user_closed")),
        "excluded_reason": exclusion_reason(name, inst, sub if isinstance(sub, str) else None),
        "balance_as_of": updated if isinstance(updated, datetime) else None,
    }


# ---------------------------------------------------------------------------
# Sync + read model
# ---------------------------------------------------------------------------


def _permission_help() -> str:
    # The real binary, not the .venv link: macOS grants Full Disk Access to the file the link points to.
    return ("macOS blocked access to the Copilot app's data. Open System Settings → Privacy & Security → "
            f"Full Disk Access and add {os.path.realpath(sys.executable)}, then restart Coldbook")


class CopilotSync:
    def __init__(self, s: Session, root: Path | None = None,
                 progress: Callable[[str | None], None] | None = None) -> None:
        self.s = s
        self.root = root or data_root()
        # Only for the real Copilot data, not a folder given to this sync or in COPILOT_DATA_DIR.
        self.can_open = root is None and not os.environ.get("COPILOT_DATA_DIR")
        self.progress = progress or (lambda msg: None)
        self.errors: dict[str, str] = {}

    def run(self) -> int:
        """Balances (always), then, each on its own so a failure leaves the rest alone: the history backfill from
        Copilot's balance history (once), and the transactions (when that switch is on). Their errors are in
        `self.errors` ({"history" | "transactions": message}); the balances are saved either way."""
        from app.plugins.copilot_money import transactions as cptx
        from app.services import history

        self.errors: dict[str, str] = {}
        want_tx = cptx.is_on(self.s)
        want_hist = history.copilot_backfill_needed(self.s)
        extra = (copilot_local.TX_COLLECTIONS if want_tx else ()) + \
            (copilot_local.HISTORY_COLLECTIONS if want_tx or want_hist else ())
        if self.can_open and auto_open(self.s):
            from app.plugins.copilot_money import launch

            launch.refresh(self.root, self.progress)
        self.progress("reading the Copilot app's data")
        info: dict = {}
        try:
            got = copilot_local.read_all(self.root, extra, info)
            raw, shape = copilot_local.account_rows(got["accounts"], got["items"])
        except PermissionError as exc:
            raise CopilotError(_permission_help()) from exc
        except copilot_local.CopilotLocalError as exc:
            raise CopilotError(str(exc)) from exc
        if info.get("refreshed_at"):
            _kv_set(self.s, "copilot_refreshed_at", info["refreshed_at"].isoformat())
        n = self._accounts(raw, shape)
        if want_hist:
            self.progress("filling in the history")
            try:
                from app.plugins.copilot_money.transactions import balance_points

                history.backfill_copilot(self.s, balance_points(got.get("balance_history", [])))
            except Exception as exc:  # never fails the sync: the balances are saved already
                log.error("Copilot history backfill failed: %s", type(exc).__name__)
                self.s.rollback()
                self.errors["history"] = "The history couldn't be filled in from Copilot's balance history"
        if want_tx:
            self.progress("transactions")
            try:
                cptx.Mirror(self.s, got).run()
            except Exception as exc:
                log.error("Copilot transactions failed: %s", type(exc).__name__)
                log.debug("Copilot transactions failure detail", exc_info=True)
                self.s.rollback()
                msg = "Transactions couldn't be read; the ones from the last good read are kept"
                self.errors["transactions"] = msg
                cptx.record_error(self.s, msg)
        return n

    def _accounts(self, raw: list[dict], shape: dict) -> int:
        rows = [m for m in (map_account(r) for r in raw) if m]
        shape["mapped"] = len(rows)
        _kv_set(self.s, "copilot_debug", json.dumps(shape))
        if not rows:
            self.s.commit()
            raise CopilotError("No accounts found in the Copilot app's data (see Settings → Copilot → Details)")
        now = utcnow()
        seen: set[str] = set()
        for r in rows:
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            row = self.s.get(CopilotAccount, r["id"]) or CopilotAccount(id=r["id"], name=r["name"])
            for k in ("name", "institution", "type", "category", "balance", "currency", "hidden", "excluded_reason",
                      "balance_as_of"):
                setattr(row, k, r[k])
            row.updated_at = now
            self.s.add(row)
        self.s.exec(delete(CopilotAccount).where(CopilotAccount.id.not_in(seen)))
        as_of = max((r["balance_as_of"] for r in rows if r["balance_as_of"]), default=None)
        if as_of:
            _kv_set(self.s, "copilot_as_of", as_of.isoformat())
        self.s.commit()
        log.info("Copilot synced from the Mac app: %d account(s), %d excluded as tracked directly", len(seen),
                 sum(1 for r in rows if r["excluded_reason"]))
        return len(seen)


def purge(s: Session) -> None:
    from app.plugins.copilot_money import transactions as cptx

    cptx.remove_all(s)  # accounts and transactions mirrored on the Accounts page; your notes on them stay
    s.exec(delete(CopilotAccount))
    for row in s.exec(select(Setting).where(Setting.key.startswith("copilot_"))).all():
        s.delete(row)
    s.commit()


def include_override(s: Session, acct_id: str) -> bool | None:
    v = _kv_get(s, f"copilot_include:{acct_id}")
    return None if v is None else v == "1"


class AlreadyCounted(ValueError):
    """The account is Coinbase or a crypto wallet that this app already syncs itself."""


def set_include(s: Session, acct_id: str, included: bool) -> bool:
    a = s.get(CopilotAccount, acct_id)
    if a is None:
        return False
    if included and a.excluded_reason:
        raise AlreadyCounted(f"{a.name} is already counted from this app's own sync. "
                             "Counting Copilot's copy too would count it twice.")
    _kv_set(s, f"copilot_include:{acct_id}", "1" if included else "0")
    s.commit()
    return True


def included(s: Session, a: CopilotAccount) -> bool:
    if a.excluded_reason:  # Coinbase / crypto wallets: always from this app's own sync, never counted twice
        return False
    o = include_override(s, a.id)
    if o is not None:
        return o
    return not a.excluded_reason and not a.hidden


def signed_value(a: CopilotAccount) -> float:
    """Assets count positive, debts negative, whatever sign Copilot uses for a debt."""
    if CATEGORIES.get(a.category, CATEGORIES["other"])[2]:
        return -abs(a.balance)
    return a.balance


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def accounts_view(s: Session) -> list[dict]:
    out = []
    for a in s.exec(select(CopilotAccount)).all():
        label, color, liability = CATEGORIES.get(a.category, CATEGORIES["other"])
        inc = included(s, a)
        reason = None
        if not inc:
            reason = (a.excluded_reason or ("Excluded by you" if include_override(s, a.id) is False
                      else "Closed or hidden in Copilot" if a.hidden else None))
        out.append({"id": a.id, "name": a.name, "institution": a.institution, "type": a.type,
                    "category": a.category, "category_label": label, "color": color, "liability": liability,
                    "balance": round(a.balance, 2), "value": round(signed_value(a), 2), "currency": a.currency,
                    "included": inc, "excluded_reason": reason, "auto_excluded": bool(a.excluded_reason),
                    "balance_as_of": _iso(a.balance_as_of), "updated_at": _iso(a.updated_at)})
    order = list(CATEGORIES)
    out.sort(key=lambda x: (not x["included"], order.index(x["category"]) if x["category"] in order else 99,
                            -abs(x["balance"])))
    return out


def debug_info(s: Session) -> dict:
    try:
        return json.loads(_kv_get(s, "copilot_debug") or "{}")
    except ValueError:
        return {}

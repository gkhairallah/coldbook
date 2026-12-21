"""Plaid: your own bank logins, with your own Plaid keys.

What is kept where
  - Keychain (service "coldbook"): PLAID_CLIENT_ID, PLAID_SECRET and one PLAID_ACCESS_<item id> per linked login.
    None of them is ever written to the database, a log, or sent to the browser.
  - setting plaid:env        "sandbox" (Plaid's test banks) or "production" (real banks)
  - setting plaid:items      JSON list of linked logins: item id, environment, bank name, status, sync cursor and
                             which Plaid account became which Accounts-page account. No tokens.
  - setting plaid:created    JSON {env: n}: how many logins this Coldbook has ever linked, for the Trial counter.
  - setting plaid:link       the Hosted Link session waiting to finish (link token, kind, item for a repair).

How a login is linked (Hosted Link, no Plaid script in the page)
  /link/token/create with hosted_link {} → Plaid's own page opens in a new tab → the person signs in to their bank
  there → Coldbook polls /link/token/get until the session has finished → /item/public_token/exchange → the access
  token goes to the Keychain → first sync. A login that needs signing in again is repaired in "update mode" (the
  same Item, no new Trial slot), never by linking it again.

What a sync does, for each login in the current environment
  /accounts/get → one Accounts-page account per Plaid account (source "plaid"), today's balance as a dated balance.
  /transactions/sync (cursor) → added / modified / removed. Rows stay editable: Plaid only sets the date, amount
  and pending flag after the first time, so your category, payee, memo, tags and splits are kept. A posted
  transaction takes over its pending one (and whatever you set on it).

Plaid amounts are positive for money out; Coldbook's are negative for money out, so they are flipped.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import date, datetime, timedelta

import httpx
from sqlmodel import Session, func, select

from app.models import BalancePoint, Category, LedgerAccount, LedgerTx, Setting, utcnow
from app.services import region

log = logging.getLogger(__name__)

SOURCE = "plaid"
ENVS = {"sandbox": "https://sandbox.plaid.com", "production": "https://production.plaid.com"}
DEFAULT_ENV = "sandbox"  # start on test banks: nothing real is touched and no Trial slot is used
CLIENT_ITEM, SECRET_ITEM, ACCESS_PREFIX = "PLAID_CLIENT_ID", "PLAID_SECRET", "PLAID_ACCESS_"
ENV_KEY, ITEMS_KEY, CREATED_KEY, LINK_KEY, LAST_RUN_KEY = (
    "plaid:env", "plaid:items", "plaid:created", "plaid:link", "plaid:last_run")
TRIAL_ITEMS = 10  # Plaid's Trial plan: 10 production Items for the life of the account; removing one frees nothing
DAYS_REQUESTED = 730  # the most history Plaid lets a new login ask for
MIN_INTERVAL = timedelta(hours=4)  # the automatic sync asks Plaid at most this often; "Sync now" any time
LINK_LIFETIME = 30 * 60  # Plaid's default for a Hosted Link URL it doesn't deliver itself
REPAIR_CODES = {"ITEM_LOGIN_REQUIRED", "PENDING_EXPIRATION", "PENDING_DISCONNECT", "ACCESS_NOT_GRANTED",
                "NO_ACCOUNTS", "INSUFFICIENT_CREDENTIALS", "INVALID_UPDATED_USERNAME", "USER_PERMISSION_REVOKED"}
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
_transport: httpx.BaseTransport | None = None  # tests put a mock here

RETIREMENT = {"401a", "401k", "403b", "457b", "ira", "roth", "roth 401k", "sep ira", "simple ira", "pension",
              "keogh", "tsp", "thrift savings plan", "retirement", "sarsep", "profit sharing plan", "lif", "lira",
              "rrsp", "rrif", "prif", "rlif", "lrif", "lrsp", "sipp", "non-taxable brokerage account"}


class PlaidError(Exception):
    """A problem to tell the person. Never holds a key or token."""

    def __init__(self, message: str, code: str = "", status: int = 502):
        super().__init__(message)
        self.code = code
        self.status = status


# ---------------------------------------------------------------------------
# Settings and the Keychain
# ---------------------------------------------------------------------------


def _keychain():
    from app.services import accounts

    return accounts.keychain


def _get(s: Session, key: str) -> str | None:
    row = s.get(Setting, key)
    return row.value if row else None


def _set(s: Session, key: str, value: str | None) -> None:
    row = s.get(Setting, key)
    if value is None:
        if row is not None:
            s.delete(row)
        return
    row = row or Setting(key=key, value="")
    row.value = value
    s.add(row)


def _json(s: Session, key: str, default):
    try:
        v = json.loads(_get(s, key) or "null")
    except ValueError:
        v = None
    return default if v is None else v


def env(s: Session) -> str:
    v = _get(s, ENV_KEY)
    return v if v in ENVS else DEFAULT_ENV


def items(s: Session) -> list[dict]:
    v = _json(s, ITEMS_KEY, [])
    return v if isinstance(v, list) else []


def _save_items(s: Session, its: list[dict]) -> None:
    _set(s, ITEMS_KEY, json.dumps(its))


def _item(s: Session, item_id: str) -> dict:
    for it in items(s):
        if it.get("item_id") == item_id:
            return it
    raise PlaidError("That bank login isn't linked here", status=404)


def _put_item(s: Session, it: dict) -> None:
    its = [x for x in items(s) if x.get("item_id") != it["item_id"]]
    its.append(it)
    _save_items(s, its)


def created(s: Session) -> dict:
    v = _json(s, CREATED_KEY, {})
    return v if isinstance(v, dict) else {}


def _keys() -> tuple[str | None, str | None]:
    try:
        kc = _keychain()
        return kc.get(CLIENT_ITEM) or None, kc.get(SECRET_ITEM) or None
    except Exception:
        return None, None


def keys_saved() -> bool:
    cid, sec = _keys()
    return bool(cid and sec)


def _access(item_id: str) -> str | None:
    try:
        return _keychain().get(ACCESS_PREFIX + item_id) or None
    except Exception:
        return None


_ID = re.compile(r"^[A-Za-z0-9]{16,40}$")
_SECRET = re.compile(r"^[A-Za-z0-9]{20,40}$")


def save_keys(s: Session, client_id: str | None, secret: str | None, environment: str | None) -> None:
    """Saves whichever of the three is given. The client id and secret are checked for shape only; Plaid checks them
    on the first call (a wrong pair answers INVALID_API_KEYS)."""
    if environment is not None:
        if environment not in ENVS:
            raise ValueError("Choose Sandbox or Production")
        _set(s, ENV_KEY, environment)
        s.commit()
    kc = _keychain()
    if client_id is not None:
        client_id = client_id.strip()
        if not _ID.match(client_id):
            raise ValueError("That doesn't look like a Plaid client_id (24 letters and digits, from Plaid's "
                             "Dashboard → Developers → Keys).")
        kc.set(CLIENT_ITEM, client_id)
    if secret is not None:
        secret = secret.strip()
        if not _SECRET.match(secret):
            raise ValueError("That doesn't look like a Plaid secret (30 letters and digits, from Plaid's "
                             "Dashboard → Developers → Keys).")
        kc.set(SECRET_ITEM, secret)


def remove_keys() -> None:
    kc = _keychain()
    kc.delete(CLIENT_ITEM)
    kc.delete(SECRET_ITEM)


def keychain_names(s: Session | None = None) -> list[str]:
    """Every Keychain item this plugin may have written (for Reset Database → remove keys)."""
    names = [CLIENT_ITEM, SECRET_ITEM]
    try:
        if s is None:
            from app.db import get_engine

            with Session(get_engine()) as s2:
                its = items(s2)
        else:
            its = items(s)
        names += [ACCESS_PREFIX + it["item_id"] for it in its if it.get("item_id")]
    except Exception:  # noqa: BLE001  no database yet
        pass
    return names


# ---------------------------------------------------------------------------
# Talking to Plaid
# ---------------------------------------------------------------------------

_FRIENDLY = {
    "INVALID_API_KEYS": "Plaid didn't accept the client_id and secret. Check them, and that the secret is the one "
                        "for the environment chosen here (Sandbox and Production have different secrets).",
    "INVALID_ACCESS_TOKEN": "Plaid no longer knows this login. Remove it here and link the bank again.",
    "ITEM_NOT_FOUND": "Plaid no longer knows this login. Remove it here and link the bank again.",
    "ITEM_LOGIN_REQUIRED": "The bank wants you to sign in again. Press Reconnect.",
    "PENDING_EXPIRATION": "The bank's permission is about to run out. Press Reconnect.",
    "INSTITUTION_DOWN": "The bank isn't answering Plaid right now. It will be tried again later.",
    "INSTITUTION_NOT_RESPONDING": "The bank isn't answering Plaid right now. It will be tried again later.",
    "RATE_LIMIT_EXCEEDED": "Plaid asked to slow down. It will be tried again later.",
    "PRODUCT_NOT_READY": "Plaid is still fetching this bank's transactions. They appear at a later sync.",
    "ADDITION_LIMIT": "Your Plaid plan has no connections left. Plaid's Dashboard shows your plan and limits.",
    "INVALID_PRODUCT": "Your Plaid account isn't allowed Transactions in this environment yet. Check Plaid's "
                       "Dashboard → Developers → Production access.",
}


def _base(s: Session | None, environment: str | None = None) -> str:
    return ENVS[environment or (env(s) if s is not None else DEFAULT_ENV)]


def _post(s: Session | None, path: str, body: dict, environment: str | None = None) -> dict:
    cid, sec = _keys()
    if not (cid and sec):
        raise PlaidError("Save your Plaid client_id and secret first", "NO_KEYS", 400)
    url = _base(s, environment) + path
    try:
        with httpx.Client(timeout=TIMEOUT, transport=_transport) as c:
            r = c.post(url, json={"client_id": cid, "secret": sec, **body},
                       headers={"Plaid-Version": "2020-09-14"})
    except httpx.TimeoutException:
        raise PlaidError("Plaid took too long to answer. Try again in a minute.", "TIMEOUT") from None
    except (httpx.HTTPError, OSError):
        raise PlaidError("Couldn't reach Plaid. Check the internet connection.", "NETWORK") from None
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400 or not isinstance(data, dict) or data.get("error_code"):
        code = str(data.get("error_code") or f"HTTP_{r.status_code}") if isinstance(data, dict) else f"HTTP_{r.status_code}"
        msg = _FRIENDLY.get(code) or (isinstance(data, dict) and (data.get("display_message") or data.get("error_message"))) \
            or f"Plaid answered {r.status_code}"
        log.warning("Plaid %s failed: %s (request %s)", path, code, isinstance(data, dict) and data.get("request_id"))
        raise PlaidError(str(msg)[:300], code, 400 if code in ("INVALID_API_KEYS", "INVALID_PRODUCT") else 502)
    return data


# ---------------------------------------------------------------------------
# Linking a bank (Hosted Link) and repairing one (update mode)
# ---------------------------------------------------------------------------


def _user_id(s: Session) -> str:
    """A random id for "the person using this Coldbook", required by Plaid; it says nothing about them."""
    v = _get(s, "plaid:user")
    if not v:
        import secrets

        v = "coldbook-" + secrets.token_hex(8)
        _set(s, "plaid:user", v)
        s.commit()
    return v


def start_link(s: Session, item_id: str | None = None) -> dict:
    """Asks Plaid for a Hosted Link page. With `item_id` it is a repair of that login (update mode)."""
    environment = env(s)
    body: dict = {"client_name": "Coldbook", "language": "en", "country_codes": [region.code()],
                  "user": {"client_user_id": _user_id(s)},
                  "hosted_link": {"url_lifetime_seconds": LINK_LIFETIME}}
    if item_id:
        it = _item(s, item_id)
        body["country_codes"] = [it.get("country") or "US"]  # a repair: the country the login was linked in
        token = _access(item_id)
        if not token:
            raise PlaidError("This login's access key is missing from the " + _store() + ". Remove it and link the "
                             "bank again.", "NO_TOKEN", 400)
        if it.get("env") != environment:
            raise PlaidError(f"This login was linked in {it.get('env', '?').title()}. Switch Plaid's environment "
                             "back to repair it.", "WRONG_ENV", 400)
        body["access_token"] = token
    else:
        if environment == "production" and created(s).get("production", 0) >= TRIAL_ITEMS:
            # Not a hard stop (a paid plan has no such cap), but worth a clear word first: see the card.
            log.info("Plaid: linking login %d in production", created(s).get("production", 0) + 1)
        body["products"] = ["transactions"]
        body["transactions"] = {"days_requested": DAYS_REQUESTED}
    data = _post(s, "/link/token/create", body, environment)
    url, token = data.get("hosted_link_url"), data.get("link_token")
    if not url or not token:
        raise PlaidError("Plaid didn't return a sign-in page. Hosted Link may not be turned on for your Plaid "
                         "account yet; Plaid's support can turn it on.", "NO_HOSTED_LINK")
    _set(s, LINK_KEY, json.dumps({"token": token, "item_id": item_id, "env": environment, "country": region.code(),
                              "started": time.time()}))
    s.commit()
    return {"url": url, "repair": bool(item_id), "expires_in": LINK_LIFETIME}


def _store() -> str:
    from app.platform_info import P

    return P.get("keystore", "Keychain")


def cancel_link(s: Session) -> None:
    _set(s, LINK_KEY, None)
    s.commit()


def link_status(s: Session) -> dict:
    """Checks the waiting Hosted Link session once. state: none | waiting | done | exited | expired."""
    pending = _json(s, LINK_KEY, None)
    if not pending:
        return {"state": "none"}
    if time.time() - float(pending.get("started", 0)) > LINK_LIFETIME + 60:
        cancel_link(s)
        return {"state": "expired"}
    data = _post(s, "/link/token/get", {"link_token": pending["token"]}, pending.get("env"))
    sessions = data.get("link_sessions") or []
    finished = [x for x in sessions if x.get("finished_at")]
    if not finished:
        return {"state": "waiting", "repair": bool(pending.get("item_id"))}
    publics: list[tuple[str, dict]] = []
    ok = False
    for sess in finished:
        res = sess.get("results") or {}
        for r in res.get("item_add_results") or []:
            if r.get("public_token"):
                publics.append((r["public_token"], r.get("institution") or {}))
        legacy = sess.get("on_success") or {}
        if legacy.get("public_token") and not publics:
            publics.append((legacy["public_token"], (legacy.get("metadata") or {}).get("institution") or {}))
        if legacy or res.get("item_add_results") or res.get("item_update_results") or res.get("item_repair_results"):
            ok = True
    cancel_link(s)
    if pending.get("item_id"):  # a repair: no new token, the same Item works again
        if not ok and _exited(finished):
            return {"state": "exited", "repair": True}
        it = _item(s, pending["item_id"])
        it["status"], it["error"] = "ok", None
        _put_item(s, it)
        s.commit()
        return {"state": "done", "repair": True, "item": public_item(it)}
    if not publics:
        return {"state": "exited", "repair": False}
    added = [_add_item(s, tok, inst, pending.get("env") or env(s), pending.get("country") or "US") for tok, inst in publics]
    return {"state": "done", "repair": False, "items": [public_item(it) for it in added]}


def _exited(sessions: list[dict]) -> bool:
    return any(x.get("exit") or x.get("on_exit") for x in sessions)


def _add_item(s: Session, public_token: str, institution: dict, environment: str, country: str = "US") -> dict:
    data = _post(s, "/item/public_token/exchange", {"public_token": public_token}, environment)
    token, item_id = data.get("access_token"), data.get("item_id")
    if not token or not item_id:
        raise PlaidError("Plaid didn't finish linking the bank. Try again.", "NO_ACCESS_TOKEN")
    _keychain().set(ACCESS_PREFIX + item_id, token)
    it = {"item_id": item_id, "env": environment, "institution": institution.get("name") or "Bank",
          "institution_id": institution.get("institution_id"), "country": country, "created_at": utcnow().isoformat(),
          "status": "ok", "error": None, "cursor": None, "accounts": {}, "last_sync": None}
    _put_item(s, it)
    n = created(s)
    n[environment] = int(n.get(environment, 0)) + 1
    _set(s, CREATED_KEY, json.dumps(n))
    s.commit()
    log.info("Plaid: linked a login (%s)", environment)
    try:
        sync_item(s, it)
    except PlaidError as exc:  # transactions are often not ready yet; balances come at the next sync
        log.info("Plaid: first sync after linking: %s", exc.code)
    return _item(s, item_id)


def remove_item(s: Session, item_id: str, keep_rows: bool = True) -> dict:
    """Unlinks the login at Plaid and here. Its accounts stay (as accounts you keep by hand) unless keep_rows is
    False. On the Trial plan the slot it used is NOT given back."""
    it = _item(s, item_id)
    token = _access(item_id)
    if token:
        try:
            _post(s, "/item/remove", {"access_token": token}, it.get("env"))
        except PlaidError as exc:
            if exc.code not in ("ITEM_NOT_FOUND", "INVALID_ACCESS_TOKEN", "NO_KEYS"):
                raise
    _keychain().delete(ACCESS_PREFIX + item_id)
    from app.services import ledger as book

    accts = [s.get(LedgerAccount, aid) for aid in (it.get("accounts") or {}).values()]
    accts = [a for a in accts if a is not None and a.source == SOURCE]
    for a in accts:
        if keep_rows:
            a.source, a.source_ref = "manual", None
            s.add(a)
            for t in s.exec(select(LedgerTx).where(LedgerTx.account_id == a.id, LedgerTx.source == SOURCE)).all():
                t.source, t.source_ref = "manual", None
                s.add(t)
            for p in s.exec(select(BalancePoint).where(BalancePoint.account_id == a.id,
                                                       BalancePoint.source == SOURCE)).all():
                p.source = "manual"
                s.add(p)
    _save_items(s, [x for x in items(s) if x.get("item_id") != item_id])
    s.commit()
    if not keep_rows:
        for a in accts:
            book.delete_account(s, a)
    return {"removed": item_id, "accounts": len(accts), "kept": keep_rows}


def refresh_item(s: Session, item_id: str) -> None:
    """Asks the bank for new transactions now (/transactions/refresh; billed per call on pay-as-you-go plans)."""
    it = _item(s, item_id)
    token = _access(item_id)
    if not token:
        raise PlaidError("This login's access key is missing. Remove it and link the bank again.", "NO_TOKEN", 400)
    _post(s, "/transactions/refresh", {"access_token": token}, it.get("env"))


# ---------------------------------------------------------------------------
# Syncing
# ---------------------------------------------------------------------------


def _category_of(a: dict) -> str:
    t, sub = (a.get("type") or "").lower(), (a.get("subtype") or "").lower()
    if t == "credit":
        return "credit"
    if t == "loan":
        return "loan"
    if t in ("investment", "brokerage"):
        return "retirement" if sub in RETIREMENT else "investment"
    if t == "depository":
        return "cash"
    return "other"


def _account_name(a: dict) -> str:
    name = (a.get("name") or a.get("official_name") or "Account").strip()
    mask = (a.get("mask") or "").strip()
    return f"{name} ··{mask}"[:80] if mask and mask not in name else name[:80]


# Plaid's personal_finance_category → the starter categories (by name; a category you renamed or deleted is
# simply not used). Detailed first, then primary.
PFC_DETAILED = {
    "INCOME_WAGES": "Salary", "INCOME_INTEREST_EARNED": "Interest", "INCOME_DIVIDENDS": "Dividends",
    "FOOD_AND_DRINK_GROCERIES": "Groceries", "FOOD_AND_DRINK_RESTAURANT": "Restaurants",
    "FOOD_AND_DRINK_FAST_FOOD": "Restaurants", "FOOD_AND_DRINK_COFFEE": "Restaurants",
    "TRANSPORTATION_GAS": "Fuel", "TRANSPORTATION_PUBLIC_TRANSIT": "Public transit",
    "RENT_AND_UTILITIES_RENT": "Rent or mortgage", "LOAN_PAYMENTS_MORTGAGE_PAYMENT": "Rent or mortgage",
    "RENT_AND_UTILITIES_GAS_AND_ELECTRICITY": "Electricity & gas",
    "RENT_AND_UTILITIES_INTERNET_AND_CABLE": "Internet & phone", "RENT_AND_UTILITIES_TELEPHONE": "Internet & phone",
    "GENERAL_SERVICES_INSURANCE": "Insurance", "GENERAL_SERVICES_EDUCATION": "Education",
    "GOVERNMENT_AND_NON_PROFIT_DONATIONS": "Gifts & donations",
    "GOVERNMENT_AND_NON_PROFIT_TAX_PAYMENT": "Taxes", "ENTERTAINMENT_TV_AND_MOVIES": "Subscriptions",
    "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT": "Transfers",
}
PFC_PRIMARY = {
    "INCOME": "Other income", "TRANSFER_IN": "Transfers", "TRANSFER_OUT": "Transfers", "LOAN_PAYMENTS": "Transfers",
    "BANK_FEES": "Fees", "ENTERTAINMENT": "Entertainment", "FOOD_AND_DRINK": "Food",
    "GENERAL_MERCHANDISE": "Shopping", "HOME_IMPROVEMENT": "Home maintenance", "MEDICAL": "Health",
    "PERSONAL_CARE": "Health", "TRANSPORTATION": "Transport", "TRAVEL": "Travel", "RENT_AND_UTILITIES": "Utilities",
}
TRANSFER_PRIMARY = {"TRANSFER_IN", "TRANSFER_OUT"}


def _cats(s: Session) -> dict[str, Category]:
    out: dict[str, Category] = {}
    for c in s.exec(select(Category).where(Category.archived == False)).all():  # noqa: E712
        out.setdefault(c.name.lower(), c)
    return out


def _guess_category(s: Session, cats: dict[str, Category], payee: str, pfc: dict | None) -> Category | None:
    from app.services import ledger as book

    sug = book.suggestion(s, payee)
    if sug:
        return s.get(Category, sug["category_id"])
    pfc = pfc or {}
    for name in (PFC_DETAILED.get(pfc.get("detailed") or ""), PFC_PRIMARY.get(pfc.get("primary") or "")):
        if name and name.lower() in cats:
            return cats[name.lower()]
    return None


def _tx_type(amount: float, cat: Category | None, pfc: dict | None) -> str:
    from app.services import ledger as book

    if cat is None and (pfc or {}).get("primary") in TRANSFER_PRIMARY:
        return "transfer"
    return book.default_type(amount, cat)


def _day(v) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def _fetch_changes(s: Session, it: dict, token: str) -> tuple[list, list, list, str | None]:
    """Every page since the item's cursor. Plaid asks to start over when data changed mid-way."""
    for _attempt in range(3):
        cursor, added, modified, removed = it.get("cursor"), [], [], []
        try:
            while True:
                body = {"access_token": token, "count": 500}
                if cursor:
                    body["cursor"] = cursor
                data = _post(s, "/transactions/sync", body, it.get("env"))
                added += data.get("added") or []
                modified += data.get("modified") or []
                removed += data.get("removed") or []
                cursor = data.get("next_cursor") or cursor
                if not data.get("has_more"):
                    return added, modified, removed, cursor
        except PlaidError as exc:
            if exc.code != "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION":
                raise
    raise PlaidError("Plaid's data kept changing during the sync. It will be tried again later.", "MUTATION")


def sync_item(s: Session, it: dict) -> dict:
    """One login: accounts and balances, then transactions. Returns counts. Raises PlaidError (the item's status
    is saved first, so the card shows Reconnect when the bank wants a new sign-in)."""
    from app.services import ledger as book

    token = _access(it["item_id"])
    if not token:
        it["status"], it["error"] = "error", "The access key for this login is missing. Remove it and link it again."
        _put_item(s, it)
        s.commit()
        raise PlaidError(it["error"], "NO_TOKEN")
    try:
        acc_data = _post(s, "/accounts/get", {"access_token": token}, it.get("env"))
        inst = (acc_data.get("item") or {}).get("institution_name")
        if inst:
            it["institution"] = inst
        mapping: dict[str, int] = dict(it.get("accounts") or {})
        known = dict(mapping)
        touched: set[int] = set()
        new_accounts = 0
        today = book.today()
        for pa in acc_data.get("accounts") or []:
            pid = pa.get("account_id")
            if not pid:
                continue
            a = s.exec(select(LedgerAccount).where(LedgerAccount.source == SOURCE,
                                                   LedgerAccount.source_ref == pid)).first()
            if a is None and pid in known:
                continue  # you deleted it from the Accounts page: it stays deleted
            bal = (pa.get("balances") or {})
            cur = (bal.get("iso_currency_code") or bal.get("unofficial_currency_code") or region.currency()).upper()
            if a is None:
                a = LedgerAccount(name=_account_name(pa), institution=it.get("institution"),
                                  category=_category_of(pa), currency=cur, source=SOURCE, source_ref=pid,
                                  opening_date=today)
                s.add(a)
                s.flush()
                new_accounts += 1
                touched.add(a.id)
            mapping[pid] = a.id
            current = bal.get("current")
            if current is not None:
                p = s.exec(select(BalancePoint).where(BalancePoint.account_id == a.id,
                                                      BalancePoint.date == today)).first()
                if p is None or (p.source == SOURCE and abs(p.balance - float(current)) >= 0.005):
                    p = p or BalancePoint(account_id=a.id, date=today, balance=0.0, source=SOURCE)
                    p.balance = round(float(current), 2)
                    s.add(p)
                    touched.add(a.id)
        it["accounts"] = mapping
        s.flush()

        added, modified, removed, cursor = _fetch_changes(s, it, token)
        by_ref = {pid: aid for pid, aid in mapping.items() if s.get(LedgerAccount, aid) is not None}
        book.seed(s)  # the starter categories, if this is the first thing ever added
        cats = _cats(s)
        n_new = n_changed = n_removed = 0

        def row_of(tid: str | None) -> LedgerTx | None:
            if not tid:
                return None
            return s.exec(select(LedgerTx).where(LedgerTx.source == SOURCE, LedgerTx.source_ref == tid)).first()

        for t in added + modified:
            aid = by_ref.get(t.get("account_id"))
            day = _day(t.get("date"))
            if aid is None or day is None or t.get("amount") is None or not t.get("transaction_id"):
                continue
            amount = round(-float(t["amount"]), 2)
            row = row_of(t["transaction_id"]) or row_of(t.get("pending_transaction_id"))
            if row is None:
                payee = (t.get("merchant_name") or t.get("name") or "").strip()[:120]
                cat = _guess_category(s, cats, payee, t.get("personal_finance_category"))
                row = LedgerTx(account_id=aid, date=day, amount=amount, payee=payee,
                               category_id=cat.id if cat else None,
                               type=_tx_type(amount, cat, t.get("personal_finance_category")),
                               pending=bool(t.get("pending")), source=SOURCE, source_ref=t["transaction_id"])
                n_new += 1
            else:
                if (row.date, row.amount, row.pending, row.source_ref) == (day, amount, bool(t.get("pending")),
                                                                           t["transaction_id"]):
                    continue
                if row.amount != amount:
                    row.type = book.default_type(amount, s.get(Category, row.category_id) if row.category_id else None) \
                        if row.type != "transfer" else row.type
                row.account_id, row.date, row.amount = aid, day, amount
                row.pending, row.source_ref = bool(t.get("pending")), t["transaction_id"]
                row.updated_at = utcnow()
                n_changed += 1
            row.dedupe_hash = book._next_hash(s, row)
            s.add(row)
            s.flush()
            touched.add(aid)
        gone = [r for r in (row_of(x.get("transaction_id")) for x in removed) if r is not None]
        if gone:
            for r in gone:
                if r.transfer_pair_id:
                    other = s.get(LedgerTx, r.transfer_pair_id)
                    if other is not None:
                        other.transfer_pair_id = None
                        s.add(other)
                touched.add(r.account_id)
            book._delete_rows(s, gone)
            n_removed = len(gone)
        s.flush()
        for aid in touched:
            _fit_opening(s, aid)
        it["cursor"] = cursor
        it["status"], it["error"] = "ok", None
        it["last_sync"] = utcnow().isoformat()
        _put_item(s, it)
        s.commit()
    except PlaidError as exc:
        s.rollback()
        it = _item(s, it["item_id"])
        it["status"] = "login_required" if exc.code in REPAIR_CODES else "error"
        it["error"] = str(exc)
        _put_item(s, it)
        s.commit()
        raise
    from app.services import history

    for aid in touched:
        try:
            history.redraw_ledger_account(s, aid)
        except Exception:  # noqa: BLE001  history is redrawn again at the next change
            log.warning("Plaid: couldn't redraw the history of one account", exc_info=True)
    return {"accounts": len(mapping), "new_accounts": new_accounts, "new": n_new, "changed": n_changed,
            "removed": n_removed}


def _fit_opening(s: Session, aid: int) -> None:
    """Sets the starting balance so the transactions add up to the bank's balance: the account's past (Performance,
    history) then follows the transactions back to the first one."""
    from app.services import ledger as book

    a = s.get(LedgerAccount, aid)
    if a is None or a.source != SOURCE:
        return
    bp = s.exec(select(BalancePoint).where(BalancePoint.account_id == aid).order_by(BalancePoint.date).limit(1)).first()
    first = s.exec(select(func.min(LedgerTx.date)).where(LedgerTx.account_id == aid)).one()
    if bp is None:
        return
    total = s.exec(select(func.coalesce(func.sum(LedgerTx.amount), 0.0))
                   .where(LedgerTx.account_id == aid, LedgerTx.date <= bp.date)).one()
    a.opening_balance = round(bp.balance - book._sign(a) * float(total), 2)
    a.opening_date = min(d for d in (first, bp.date) if d)
    s.add(a)


def due(s: Session) -> bool:
    last = _get(s, LAST_RUN_KEY)
    try:
        return not last or datetime.fromisoformat(last) + MIN_INTERVAL <= utcnow()
    except ValueError:
        return True


def sync_all(s: Session, force: bool = False, progress=None) -> dict | None:
    """Every login in the current environment. None when nothing was due (the automatic sync waits MIN_INTERVAL
    between calls to Plaid). Errors are per login: one failing never stops the others."""
    if not keys_saved():
        return None
    environment = env(s)
    its = [it for it in items(s) if it.get("env") == environment]
    if not its or not (force or due(s)):
        return None
    _set(s, LAST_RUN_KEY, utcnow().isoformat())
    s.commit()
    out = {"items": 0, "new": 0, "changed": 0, "removed": 0, "errors": {}}
    for it in its:
        if progress:
            progress(it.get("institution") or "bank")
        try:
            r = sync_item(s, it)
            out["items"] += 1
            for k in ("new", "changed", "removed"):
                out[k] += r[k]
        except PlaidError as exc:
            out["errors"][it.get("institution") or it["item_id"]] = str(exc)
    return out


# ---------------------------------------------------------------------------
# What the card shows (never a key or token)
# ---------------------------------------------------------------------------


def public_item(it: dict) -> dict:
    return {"item_id": it.get("item_id"), "env": it.get("env"), "institution": it.get("institution"),
            "status": it.get("status") or "ok", "error": it.get("error"), "last_sync": it.get("last_sync"),
            "created_at": it.get("created_at"), "accounts": len(it.get("accounts") or {})}


def status(s: Session) -> dict:
    cid, sec = _keys()
    n = created(s)
    pending = _json(s, LINK_KEY, None)
    return {"client_id_saved": bool(cid), "secret_saved": bool(sec), "keys_saved": bool(cid and sec),
            "env": env(s), "envs": list(ENVS), "items": [public_item(it) for it in items(s)],
            "created": {"production": int(n.get("production", 0)), "sandbox": int(n.get("sandbox", 0))},
            "trial_items": TRIAL_ITEMS, "link_waiting": bool(pending),
            "min_interval_hours": int(MIN_INTERVAL.total_seconds() // 3600), "last_run": _get(s, LAST_RUN_KEY)}

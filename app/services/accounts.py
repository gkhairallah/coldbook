"""Where keys live, and how the Settings screen manages them.

Secrets are stored in the macOS Keychain (service "coldbook"). They are write-only from
the browser's point of view: the UI can add, replace or remove a key, but no endpoint ever returns
one. The UI only sees a fingerprint (a one-way hash), a label, the account type and the first
receive address, which is enough to recognise an account.

Keychain items:
  LEDGER_ACCOUNTS           JSON list of {"asset", "key" (xpub or address), "script_type" (BTC/LTC; null = auto), "label"}
  COINBASE_API_KEY_NAME     Phase 2
  COINBASE_API_PRIVATE_KEY  Phase 2
Keys set in .env still work; they appear in Settings as read-only ("from .env").
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import threading
from dataclasses import dataclass

from sqlmodel import Session

from app.config import KEYCHAIN_SERVICE, LEGACY_KEYCHAIN_SERVICE, Settings, get_settings
from app.models import Setting
from app.platform_info import P

log = logging.getLogger(__name__)
_lock = threading.Lock()

LEDGER_ITEM = "LEDGER_ACCOUNTS"
LEGACY_ITEM = "LEDGER_BTC_XPUB"  # single key saved by `python -m app.config set` (v0.1)
CB_NAME_ITEM = "COINBASE_API_KEY_NAME"
CB_KEY_ITEM = "COINBASE_API_PRIVATE_KEY"
BLOCKSCOUT_ITEM = "BLOCKSCOUT_API_KEY"  # free read-only key for Ethereum history (dev.blockscout.com)


class KeychainUnavailable(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Keychain access (thin wrapper so tests can swap in a fake)
# ---------------------------------------------------------------------------


class Keychain:
    def get(self, name: str) -> str | None:
        try:
            import keyring

            return keyring.get_password(KEYCHAIN_SERVICE, name)
        except Exception as exc:
            raise KeychainUnavailable(f"The {P['keystore']} could not be read") from exc

    def set(self, name: str, value: str) -> None:
        try:
            import keyring

            keyring.set_password(KEYCHAIN_SERVICE, name, value)
        except Exception as exc:
            raise KeychainUnavailable(f"The {P['keystore']} could not be written") from exc

    def delete(self, name: str) -> None:
        import keyring

        for service in (KEYCHAIN_SERVICE, LEGACY_KEYCHAIN_SERVICE):  # the old copy goes too
            try:
                keyring.delete_password(service, name)
            except Exception:
                pass

    def get_legacy(self, name: str) -> str | None:
        try:
            import keyring

            return keyring.get_password(LEGACY_KEYCHAIN_SERVICE, name)
        except Exception:
            return None


def migrate_keychain_service() -> int:
    """The app was renamed from "Crypto Portfolio" to Coldbook in 0.5.0. Copy every key saved under
    the old service name to the new one (never overwriting a newer key). The old items stay, so an
    older version still works; Reset Database with "remove keys" deletes both. Returns how many moved."""
    from app.api.data import keychain_items

    moved = 0
    for name in keychain_items():
        try:
            if keychain.get(name):
                continue
            old = keychain.get_legacy(name)
            if old:
                keychain.set(name, old)
                moved += 1
        except KeychainUnavailable:
            return moved
    if moved:
        log.info("Copied %d key(s) from the old Keychain service name to %s", moved, KEYCHAIN_SERVICE)
    return moved


keychain = Keychain()


# ---------------------------------------------------------------------------
# Ledger accounts
# ---------------------------------------------------------------------------


@dataclass
class StoredAccount:
    key: str
    script_type: str | None
    label: str
    source: str  # "keychain" | "env"
    asset: str = "BTC"


def _read_keychain_accounts() -> list[dict]:
    raw = keychain.get(LEDGER_ITEM)
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return [d for d in data if isinstance(d, dict) and d.get("key")]
    except ValueError:
        log.error("Keychain item %s is not valid JSON; ignoring it", LEDGER_ITEM)
        return []


def _write_keychain_accounts(items: list[dict]) -> None:
    if items:
        keychain.set(LEDGER_ITEM, json.dumps(items))
    else:
        keychain.delete(LEDGER_ITEM)


def migrate_legacy_keychain_item() -> None:
    """v0.1 stored one comma-separated string under LEDGER_BTC_XPUB. Move it into the list."""
    from app.services.sync import parse_key_specs

    try:
        legacy = keychain.get(LEGACY_ITEM)
    except KeychainUnavailable:
        return
    if not legacy:
        return
    with _lock:
        items = _read_keychain_accounts()
        known = {i["key"] for i in items}
        for n, spec in enumerate(parse_key_specs(legacy, asset="BTC"), len(items) + 1):
            if spec.key not in known:
                items.append({"asset": "BTC", "key": spec.key, "script_type": spec.script_type,
                              "label": f"Ledger account {n}"})
        _write_keychain_accounts(items)
        keychain.delete(LEGACY_ITEM)
    log.info("Moved Ledger key(s) into the Keychain account list")


def stored_accounts(settings: Settings | None = None) -> list[StoredAccount]:
    """All configured accounts, every coin: .env first (read-only in the UI), then the Keychain.
    Keychain items saved before multi-coin support have no "asset" and are Bitcoin."""
    from app.services.sync import parse_key_specs

    settings = settings or get_settings()
    out: list[StoredAccount] = []
    env_raw = settings.env_ledger_keys
    if env_raw:
        for n, spec in enumerate(parse_key_specs(env_raw, settings.LEDGER_BTC_SCRIPT), 1):
            out.append(StoredAccount(spec.key, spec.script_type, f"From .env #{n}", "env", spec.asset))
    try:
        for item in _read_keychain_accounts():
            asset = item.get("asset") or "BTC"
            st = item.get("script_type")
            if asset == "BTC" and st is None and settings.LEDGER_BTC_SCRIPT != "auto":
                st = settings.LEDGER_BTC_SCRIPT
            out.append(StoredAccount(item["key"], st, item.get("label") or "Ledger account", "keychain", asset))
    except KeychainUnavailable:
        log.warning("Keychain unavailable; using .env accounts only")
    seen, unique = set(), []
    for a in out:
        if (a.asset, a.key) not in seen:
            seen.add((a.asset, a.key))
            unique.append(a)
    return unique


def account_id_of(a: StoredAccount | dict) -> str:
    from app.services.sync import KeySpec, account_id

    if isinstance(a, dict):
        a = StoredAccount(a["key"], a.get("script_type"), "", "", a.get("asset") or "BTC")
    try:
        return account_id(KeySpec(a.key, a.script_type, a.asset))
    except Exception:
        # Unparseable entry: still give it a stable id so it can be removed from Settings.
        import hashlib

        return "bad-" + hashlib.sha256(f"{a.asset}:{a.key}".encode()).hexdigest()[:12]


def add_account(raw: str, label: str | None, script_type: str | None, asset: str | None = None):
    """Validate and store a key or address. Returns (KeySpec, account id); never echo the key."""
    from app.assets import ASSETS
    from app.services.sync import InvalidAccount, KeySpec, account_id, parse_key_specs, validate_spec

    asset = None if asset in (None, "", "auto") else asset
    specs = parse_key_specs(raw.strip(), asset=asset)
    if len(specs) != 1:
        raise InvalidAccount("Paste one key or address at a time")
    spec = specs[0]
    if ASSETS[spec.asset].kind == "xpub":
        chosen = script_type if script_type and script_type != "auto" else spec.script_type
        spec = KeySpec(spec.key, chosen, spec.asset)
    spec = validate_spec(spec)
    new_id = account_id(spec)
    with _lock:
        items = _read_keychain_accounts()
        if any(account_id_of(a) == new_id for a in stored_accounts()):
            raise InvalidAccount("That account is already added")
        same_coin = sum(1 for i in items if (i.get("asset") or "BTC") == spec.asset)
        items.append({"asset": spec.asset, "key": spec.key, "script_type": spec.script_type,
                      "label": (label or "").strip()[:60] or f"{ASSETS[spec.asset].name} account {same_coin + 1}"})
        _write_keychain_accounts(items)
    return spec, new_id


def rename_account(account_id: str, label: str) -> bool:
    with _lock:
        items = _read_keychain_accounts()
        for item in items:
            if account_id_of(item) == account_id:
                item["label"] = label.strip()[:60] or item.get("label")
                _write_keychain_accounts(items)
                return True
    return False


def remove_account(account_id: str) -> bool:
    with _lock:
        items = _read_keychain_accounts()
        kept = [i for i in items if account_id_of(i) != account_id]
        if len(kept) == len(items):
            return False
        _write_keychain_accounts(kept)
    return True


# ---------------------------------------------------------------------------
# Coinbase (Phase 2 consumer)
# ---------------------------------------------------------------------------


def blockscout_key() -> str | None:
    try:
        return keychain.get(BLOCKSCOUT_ITEM) or None
    except KeychainUnavailable:
        return None


def blockscout_status() -> dict:
    key = blockscout_key()
    return {"configured": bool(key), "hint": ("…" + key[-4:]) if key else None}


def save_blockscout_key(key: str) -> None:
    key = key.strip()
    if not re.fullmatch(r"proapi_\S{8,300}", key):
        raise ValueError("That doesn't look like a Blockscout Pro API key (it starts with proapi_)")
    keychain.set(BLOCKSCOUT_ITEM, key)


def remove_blockscout_key() -> None:
    keychain.delete(BLOCKSCOUT_ITEM)


def coinbase_status(settings: Settings | None = None) -> dict:
    settings = settings or get_settings()
    if settings.COINBASE_API_KEY_NAME.get_secret_value():
        name = settings.COINBASE_API_KEY_NAME.get_secret_value()
        return {"configured": True, "source": "env", "hint": "…" + name[-4:]}
    try:
        name = keychain.get(CB_NAME_ITEM)
    except KeychainUnavailable:
        return {"configured": False, "source": None, "hint": None}
    status = {"configured": bool(name), "source": "keychain" if name else None, "hint": ("…" + name[-4:]) if name else None}
    if name:
        try:
            status["issue"] = coinbase_key_problem(keychain.get(CB_KEY_ITEM) or "")
        except KeychainUnavailable:
            pass
    return status


ED25519_HELP = (
    "This looks like an Ed25519 key (a short secret with no BEGIN/END lines), which is Coinbase's "
    "default but is not accepted by the Advanced Trade API. Create a new key and set the signature "
    "algorithm to ECDSA under Advanced Settings. Its private key starts with -----BEGIN EC PRIVATE KEY-----."
)


def coinbase_key_problem(private_key: str) -> str | None:
    """Return a user-facing reason the key can't sign Advanced Trade requests, or None if it looks right.

    Advanced Trade signs JWTs with ES256, so it needs an ECDSA (P-256) key in PEM form.
    The message never echoes any part of the key.
    """
    k = private_key.strip().replace("\\n", "\n")
    if not k:
        return "Paste the private key"
    if "-----BEGIN" not in k:
        try:
            raw = base64.b64decode(re.sub(r"\s+", "", k), validate=True)
        except (binascii.Error, ValueError):
            raw = b""
        if len(raw) in (32, 64):
            return ED25519_HELP
        return "The private key should start with -----BEGIN EC PRIVATE KEY----- (an ECDSA key)."
    m = re.search(r"-----BEGIN ([A-Z ]*)PRIVATE KEY-----(.*?)-----END \1PRIVATE KEY-----", k, re.S)
    if not m:
        return "The private key looks cut off. Copy all of it, including the -----END EC PRIVATE KEY----- line."
    try:
        der = base64.b64decode(re.sub(r"\s+", "", m.group(2)), validate=True)
    except (binascii.Error, ValueError):
        return "The private key looks damaged. Copy it again exactly as Coinbase shows it."
    # SEC1 P-256 ("EC PRIVATE KEY") is ~121 bytes, PKCS#8 P-256 ~138; Ed25519 PKCS#8 is 48.
    if der[:1] != b"\x30" or len(der) < 100:
        if len(der) <= 64:
            return ED25519_HELP
        return "The private key looks damaged. Copy it again exactly as Coinbase shows it."
    if m.group(1) not in ("EC ", ""):
        return "This is not an ECDSA key. Create a new key with the ECDSA signature algorithm."
    return None


def save_coinbase(key_name: str, private_key: str) -> None:
    key_name, private_key = key_name.strip(), private_key.strip().replace("\\n", "\n")
    if not key_name or len(key_name) > 300:
        raise ValueError("Enter the API key name")
    if "/apiKeys/" not in key_name:
        raise ValueError(
            "Use the full API key name, which looks like organizations/…/apiKeys/…. "
            "A short ID on its own usually means the key was created as Ed25519."
        )
    problem = coinbase_key_problem(private_key)
    if problem:
        raise ValueError(problem)
    keychain.set(CB_NAME_ITEM, key_name)
    keychain.set(CB_KEY_ITEM, private_key)


def remove_coinbase() -> None:
    keychain.delete(CB_NAME_ITEM)
    keychain.delete(CB_KEY_ITEM)


def coinbase_credentials(settings: Settings | None = None) -> tuple[str, str] | None:
    """For the Phase 2 backend client only. Never expose this through an API."""
    settings = settings or get_settings()
    name = settings.COINBASE_API_KEY_NAME.get_secret_value()
    key = settings.COINBASE_API_PRIVATE_KEY.get_secret_value()
    if name and key:
        return name, key
    try:
        name, key = keychain.get(CB_NAME_ITEM), keychain.get(CB_KEY_ITEM)
    except KeychainUnavailable:
        return None
    return (name, key) if name and key else None


# ---------------------------------------------------------------------------
# Coinbase write keys (Phase 3). Each role is its own security domain: its own Keychain items, and
# a permission set checked against Coinbase when saved, so a leaked Trade key can't move coins off
# Coinbase and the Transfer key can't trade. Neither is ever read by the sync or sent to the browser.
# ---------------------------------------------------------------------------

WRITE_ROLES = {
    # role: (name item, key item, needs can_trade, needs can_transfer)
    "trade": ("COINBASE_TRADE_KEY_NAME", "COINBASE_TRADE_PRIVATE_KEY", True, False),
    "transfer": ("COINBASE_TRANSFER_KEY_NAME", "COINBASE_TRANSFER_PRIVATE_KEY", False, True),
    # Keys of the Personal portfolio. Coinbase scopes every CDP key to one portfolio, so the Personal keys
    # can only ever see and spend the Personal portfolio's funds (and the Primary keys only Primary's).
    "personal_view": ("COINBASE_PERSONAL_VIEW_KEY_NAME", "COINBASE_PERSONAL_VIEW_PRIVATE_KEY", False, False),
    "personal_trade": ("COINBASE_PERSONAL_TRADE_KEY_NAME", "COINBASE_PERSONAL_TRADE_PRIVATE_KEY", True, False),
    # Only moves funds between portfolios: Coinbase never sends or withdraws from a non-default portfolio.
    "personal_transfer": ("COINBASE_PERSONAL_TRANSFER_KEY_NAME", "COINBASE_PERSONAL_TRANSFER_PRIVATE_KEY", False, True),
    # Keys of a separate Coinbase Business login (its own account, its own default portfolio). They can only
    # see and spend that account's money; sends and deposit addresses come from its Transfer key.
    "business_view": ("COINBASE_BUSINESS_VIEW_KEY_NAME", "COINBASE_BUSINESS_VIEW_PRIVATE_KEY", False, False),
    "business_trade": ("COINBASE_BUSINESS_TRADE_KEY_NAME", "COINBASE_BUSINESS_TRADE_PRIVATE_KEY", True, False),
    "business_transfer": ("COINBASE_BUSINESS_TRANSFER_KEY_NAME", "COINBASE_BUSINESS_TRANSFER_PRIVATE_KEY", False, True),
}

# Coinbase portfolios the app knows. "primary" is the Coinbase default portfolio (deposits land there and
# sends leave from there); "personal" is a portfolio created in Coinbase Advanced in the same login. "business"
# is a separate Coinbase Business login: its own account and default portfolio, so it receives and sends
# itself, but money only moves between it and the others by a real transfer (not a portfolio move).
# `login` groups the portfolios of one Coinbase login; `default` marks the portfolio sends leave from.
# Ownership keys: "coinbase" (primary, kept for existing ownership settings), "coinbase:personal",
# "coinbase:business".
PORTFOLIOS = {
    "primary": {"label": "Primary", "trade": "trade", "transfer": "transfer", "view": None, "own_key": "coinbase",
                "login": "main", "default": True},
    "personal": {"label": "Personal", "trade": "personal_trade", "transfer": "personal_transfer",
                 "view": "personal_view", "own_key": "coinbase:personal", "login": "main", "default": False},
    "business": {"label": "Business", "trade": "business_trade", "transfer": "business_transfer",
                 "view": "business_view", "own_key": "coinbase:business", "login": "business", "default": True},
}
ROLE_PORTFOLIO = {"trade": "primary", "transfer": "primary", "personal_view": "personal", "personal_trade": "personal",
                  "personal_transfer": "personal", "business_view": "business", "business_trade": "business",
                  "business_transfer": "business"}
ROLE_LABEL = {"trade": "Trade", "transfer": "Transfer", "personal_view": "Personal View",
              "personal_trade": "Personal Trade", "personal_transfer": "Personal Transfer",
              "business_view": "Business View", "business_trade": "Business Trade",
              "business_transfer": "Business Transfer"}
VIEW_ROLES = {p["view"] for p in PORTFOLIOS.values() if p["view"]}
TRADE_ROLES = {p["trade"] for p in PORTFOLIOS.values()}


def send_portfolios() -> list[str]:
    """Portfolios that can receive deposits and send to a Ledger: each login's default portfolio."""
    return [p for p, v in PORTFOLIOS.items() if v["default"]]


def same_login(a: str, b: str) -> bool:
    return PORTFOLIOS[a]["login"] == PORTFOLIOS[b]["login"]


def trade_role(portfolio: str) -> str:
    if portfolio not in PORTFOLIOS:
        raise ValueError("Unknown Coinbase portfolio")
    return PORTFOLIOS[portfolio]["trade"]


def view_credentials(portfolio: str) -> tuple[str, str] | None:
    """Backend-only. The read key of a portfolio (Primary: the original read-only key)."""
    if portfolio == "primary":
        return coinbase_credentials()
    return write_credentials(PORTFOLIOS[portfolio]["view"])


def check_write_permissions(role: str, perms: dict) -> str | None:
    """`perms` is Coinbase's GET /api/v3/brokerage/key_permissions answer. Returns a reason to refuse."""
    can_trade, can_transfer = bool(perms.get("can_trade")), bool(perms.get("can_transfer"))
    if role in TRADE_ROLES:
        if not can_trade:
            return "This key doesn't have Trade permission. Create it with View and Trade checked."
        if can_transfer:
            return ("This key also has Transfer permission. For the Trade key, create one with View and Trade "
                    "only, so it can never send coins off Coinbase.")
    elif role in VIEW_ROLES:
        if not perms.get("can_view", True):
            return "This key doesn't have View permission."
        if can_trade or can_transfer:
            return (f"This key can also trade or transfer. For the {ROLE_LABEL[role]} key, create one with View "
                    "only, so the sync can never move money.")
    else:
        if not can_transfer:
            return "This key doesn't have Transfer permission. Create it with View and Transfer checked."
        if can_trade:
            return ("This key also has Trade permission. For the Transfer key, create one with View and "
                    "Transfer only, so it can never place orders.")
    return None


def check_key_portfolio(role: str, perms: dict, known: dict[str, str]) -> str | None:
    """Refuse a key created in the wrong Coinbase portfolio. `known` maps portfolio slot -> uuid seen on
    keys saved before. Keys made before portfolios existed report the default portfolio.

    Primary and Business are both default portfolios (of two different logins), so they're told apart by
    the uuid of keys saved before."""
    want = ROLE_PORTFOLIO[role]
    ptype = str(perms.get("portfolio_type") or "").upper()
    uuid = perms.get("portfolio_uuid") or ""
    owner = next((p for p, u in known.items() if uuid and u == uuid and p != want), None)
    label = PORTFOLIOS[want]["label"]
    if owner:
        return (f"This key belongs to the {PORTFOLIOS[owner]['label']} portfolio, not {label}. "
                + ("Create it while signed in to the Coinbase Business account." if want == "business" else
                   "Create it with the right portfolio selected in Coinbase."))
    if want == "personal" and ptype == "DEFAULT":
        return ("This key belongs to the Primary portfolio. In Coinbase, switch to the Personal portfolio "
                "first, then create the key there.")
    if want in ("primary", "business") and ptype in ("CONSUMER", "INTX"):
        return (f"This key belongs to another portfolio. Create it with the {label} (default) portfolio selected "
                "in Coinbase.")
    if uuid and known.get(want) and known[want] != uuid:
        return f"This key belongs to a different portfolio than your other {label} keys."
    return None


def validate_key_pair(key_name: str, private_key: str) -> tuple[str, str]:
    key_name, private_key = key_name.strip(), private_key.strip().replace("\\n", "\n")
    if not key_name or len(key_name) > 300:
        raise ValueError("Enter the API key name")
    if "/apiKeys/" not in key_name:
        raise ValueError(
            "Use the full API key name, which looks like organizations/…/apiKeys/…. "
            "A short ID on its own usually means the key was created as Ed25519."
        )
    problem = coinbase_key_problem(private_key)
    if problem:
        raise ValueError(problem)
    return key_name, private_key


def other_key_names(role: str) -> set[str]:
    names = set()
    creds = coinbase_credentials()
    if creds:
        names.add(creds[0])
    for r in WRITE_ROLES:
        if r != role:
            n = keychain.get(WRITE_ROLES[r][0])
            if n:
                names.add(n)
    return names


def save_write_key(role: str, key_name: str, private_key: str) -> None:
    name_item, key_item, _, _ = WRITE_ROLES[role]
    keychain.set(name_item, key_name)
    keychain.set(key_item, private_key)


def remove_write_key(role: str) -> None:
    name_item, key_item, _, _ = WRITE_ROLES[role]
    keychain.delete(name_item)
    keychain.delete(key_item)


def write_credentials(role: str) -> tuple[str, str] | None:
    """Backend-only. Write keys come from the Keychain only, never from .env."""
    name_item, key_item, _, _ = WRITE_ROLES[role]
    try:
        name, key = keychain.get(name_item), keychain.get(key_item)
    except KeychainUnavailable:
        return None
    return (name, key) if name and key else None


def portfolio_configured(portfolio: str) -> bool:
    """A portfolio other than Primary counts once its View key is saved."""
    if portfolio == "primary":
        return True
    try:
        return bool(write_credentials(PORTFOLIOS[portfolio]["view"]))
    except KeychainUnavailable:
        return False


def write_key_status(role: str) -> dict:
    try:
        name = keychain.get(WRITE_ROLES[role][0])
    except KeychainUnavailable:
        return {"configured": False, "hint": None}
    return {"configured": bool(name), "hint": ("…" + name[-4:]) if name else None}


# ---------------------------------------------------------------------------
# Non-secret preferences (SQLite)
# ---------------------------------------------------------------------------

INDEXERS = {
    "mempool": ("https://mempool.space/api", "https://blockstream.info/api"),
    "blockstream": ("https://blockstream.info/api", "https://mempool.space/api"),
}


def pref(s: Session, key: str, default):
    row = s.get(Setting, f"pref:{key}")
    if row is None:
        return default
    return type(default)(row.value) if default is not None else row.value


def set_pref(s: Session, key: str, value) -> None:
    row = s.get(Setting, f"pref:{key}") or Setting(key=f"pref:{key}", value=str(value))
    row.value = str(value)
    s.add(row)


def indexer_urls(s: Session, settings: Settings | None = None) -> tuple[str, str | None]:
    settings = settings or get_settings()
    choice = pref(s, "indexer", "")
    if choice in INDEXERS:
        return INDEXERS[choice]
    if choice == "custom":
        url = pref(s, "indexer_url", "")
        if url:
            return url, None
    return settings.ESPLORA_BASE_URL, settings.ESPLORA_FALLBACK_URL

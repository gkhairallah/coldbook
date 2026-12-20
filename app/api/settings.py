"""Settings API. Keys go in (to the Keychain) but never come back out."""
from __future__ import annotations

from app.api.auth import require_recent_auth
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, SecretStr
from sqlmodel import Session

from app import scheduler
from app.config import get_settings
from app.db import get_session
from app.services import accounts as acc
from app.assets import ASSETS, ORDER
from app.services.sync import InvalidAccount, KeySpec, account_id, ledger_accounts
from app.services.utxo import DETECT_ORDER, PREFIXES, SCRIPTS

STEP_UP = Depends(require_recent_auth)  # confirm with password or passkey within 5 minutes
router = APIRouter(prefix="/api/settings")

SCRIPT_CHOICES = {"auto", *SCRIPTS}


class AddAccount(BaseModel):
    key: SecretStr = Field(max_length=400)  # SecretStr keeps it out of logs and error output
    label: str | None = Field(default=None, max_length=60)
    script_type: str = "auto"
    asset: str = "auto"


class Rename(BaseModel):
    label: str = Field(min_length=1, max_length=60)


class CoinbaseKey(BaseModel):
    key_name: SecretStr = Field(max_length=300)
    private_key: SecretStr = Field(max_length=4000)


class BlockscoutKey(BaseModel):
    key: SecretStr = Field(max_length=400)


class SyncPrefs(BaseModel):
    interval_minutes: int = Field(ge=0, le=1440)
    indexer: str = Field(pattern="^(mempool|blockstream|custom)$")
    indexer_url: str | None = Field(default=None, max_length=200)


def _keychain_guard(fn):
    try:
        return fn()
    except acc.KeychainUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc


def _asset_choices() -> list[dict]:
    out = []
    for code in ORDER:
        a = ASSETS[code]
        item = {"code": code, "name": a.name, "kind": a.kind, "color": a.color}
        if a.kind == "xpub":
            item["script_choices"] = [{"id": "auto", "label": "Auto-detect"}] + [
                {"id": k, "label": f"{SCRIPTS[k][2]} ({PREFIXES[code][k]}…)"} for k in DETECT_ORDER[code]]
            item["hint"] = "Account xpub from Ledger Live (Account → ⋯ → Edit account → Advanced)"
        else:
            item["hint"] = {"ETH": "Your 0x… address", "SOL": "Your Solana address",
                            "XRP": "Your r… address"}[code]
        out.append(item)
    return out


@router.get("")
def get_settings_view(s: Session = Depends(get_session)):
    settings = get_settings()
    live = {a["account"]: a for a in ledger_accounts(s)}
    rows = []
    for a in _keychain_guard(lambda: acc.stored_accounts(settings)):
        asset = ASSETS.get(a.asset)
        try:
            fp = account_id(KeySpec(a.key, a.script_type, a.asset))
        except (InvalidAccount, ValueError) as exc:
            rows.append({"id": acc.account_id_of(a), "label": a.label, "source": a.source, "asset": a.asset,
                         "asset_name": asset.name if asset else a.asset, "account_type": "Address", "error": str(exc)})
            continue
        info = live.get(fp, {})
        script = info.get("script_type") or a.script_type
        if asset and asset.kind == "xpub":
            account_type = SCRIPTS[script][2] if script in SCRIPTS else None
            mode = "fixed" if a.script_type else "auto"
        else:
            account_type, mode = "Address", "fixed"
        rows.append({
            "id": fp,
            "label": a.label,
            "source": a.source,
            "asset": a.asset,
            "asset_name": asset.name if asset else a.asset,
            "script_type": script,
            "account_type": account_type,
            "type_mode": mode,
            "first_address": info.get("first_address") or (a.key if asset and asset.kind == "address" else None),
            "amount": info["base"] / asset.base if info and asset else None,
        })
    base, _ = acc.indexer_urls(s, settings)
    return {
        "ledger": {"accounts": rows},
        "coinbase": acc.coinbase_status(settings),
        "blockscout": _keychain_guard(acc.blockscout_status),
        "sync": {
            "interval_minutes": acc.pref(s, "sync_interval", settings.SYNC_INTERVAL_MINUTES),
            "indexer": acc.pref(s, "indexer", "") or ("mempool" if "mempool.space" in base else
                                                       "blockstream" if "blockstream" in base else "custom"),
            "indexer_url": acc.pref(s, "indexer_url", "") or None,
        },
        "assets": _asset_choices(),
    }


# Wallet accounts decide where sends may go, so adding or removing one needs a fresh password/passkey.
@router.post("/ledger", dependencies=[STEP_UP])
def add_ledger_account(body: AddAccount):
    if body.asset != "auto" and body.asset not in ASSETS:
        raise HTTPException(422, "Unsupported coin")
    if body.script_type not in SCRIPT_CHOICES:
        raise HTTPException(422, "Unknown account type")
    try:
        spec, new_id = _keychain_guard(lambda: acc.add_account(body.key.get_secret_value(), body.label,
                                                               body.script_type, body.asset))
    except InvalidAccount as exc:
        raise HTTPException(422, str(exc)) from exc
    scheduler.trigger_ledger_sync_async()
    return {"id": new_id, "asset": spec.asset, "script_type": spec.script_type}


@router.patch("/ledger/{account_id}")
def rename_ledger_account(account_id: str, body: Rename):
    if not _keychain_guard(lambda: acc.rename_account(account_id, body.label)):
        raise HTTPException(404, "Account not found (accounts from .env can't be renamed here)")
    return {"ok": True}


@router.delete("/ledger/{account_id}", dependencies=[STEP_UP])
def remove_ledger_account(account_id: str):
    if not _keychain_guard(lambda: acc.remove_account(account_id)):
        raise HTTPException(404, "Account not found (accounts from .env must be removed from .env)")
    scheduler.trigger_ledger_sync_async()
    return {"ok": True}


@router.put("/coinbase", dependencies=[STEP_UP])
def set_coinbase(body: CoinbaseKey):
    try:
        _keychain_guard(lambda: acc.save_coinbase(body.key_name.get_secret_value(), body.private_key.get_secret_value()))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    scheduler.trigger_ledger_sync_async()
    return acc.coinbase_status()


@router.delete("/coinbase")
def delete_coinbase():
    _keychain_guard(acc.remove_coinbase)
    scheduler.trigger_ledger_sync_async()
    return acc.coinbase_status()


# Read-only key for public Ethereum history, so no step-up (like the RentCast key).
@router.put("/blockscout")
def set_blockscout(body: BlockscoutKey):
    try:
        _keychain_guard(lambda: acc.save_blockscout_key(body.key.get_secret_value()))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    scheduler.trigger_ledger_sync_async()
    return acc.blockscout_status()


@router.delete("/blockscout")
def delete_blockscout():
    _keychain_guard(acc.remove_blockscout_key)
    return acc.blockscout_status()


@router.put("/sync")
def set_sync(body: SyncPrefs, s: Session = Depends(get_session)):
    if body.indexer == "custom":
        url = (body.indexer_url or "").strip().rstrip("/")
        if not url.startswith(("https://", "http://127.0.0.1", "http://localhost", "http://192.168.", "http://10.")):
            raise HTTPException(422, "Use an https:// URL, or a local node address")
        acc.set_pref(s, "indexer_url", url)
    acc.set_pref(s, "indexer", body.indexer)
    acc.set_pref(s, "sync_interval", body.interval_minutes)
    s.commit()
    scheduler.reschedule(body.interval_minutes)
    return {"ok": True}

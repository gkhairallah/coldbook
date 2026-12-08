"""Settings. Secrets come from .env first, then the macOS Keychain (service "coldbook").

Secrets are wrapped in SecretStr so they never show up in reprs, logs or API responses.
Ledger accounts and the Coinbase key are normally managed from the app's Settings screen, which
stores them in the Keychain (see app/services/accounts.py).
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
KEYCHAIN_SERVICE = "coldbook"
LEGACY_KEYCHAIN_SERVICE = "crypto-dashboard"  # before the app was named Coldbook (0.5.0); copied over at startup
SECRET_FIELDS = ("LEDGER_BTC_XPUB", "COINBASE_API_KEY_NAME", "COINBASE_API_PRIVATE_KEY")
# Keychain secrets (Ledger accounts, Coinbase keys) are read by app/services/accounts.py at the moment
# they're needed, never copied into these cached settings: otherwise a key replaced in Settings would
# keep using the old value, and a Keychain key would look like it came from .env.
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def _keychain_get(name: str) -> str | None:
    try:
        import keyring

        return keyring.get_password(KEYCHAIN_SERVICE, name)
    except Exception:  # no backend available (e.g. CI); .env is then the only source
        return None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    LEDGER_BTC_XPUB: SecretStr = SecretStr("")
    LEDGER_BTC_SCRIPT: str = "auto"

    ESPLORA_BASE_URL: str = "https://mempool.space/api"
    ESPLORA_FALLBACK_URL: str = "https://blockstream.info/api"
    GAP_LIMIT: int = 20
    SYNC_INTERVAL_MINUTES: int = 60

    HOST: str = "127.0.0.1"
    PORT: int = 8787
    DATABASE_PATH: Path = ROOT / "data" / "crypto.db"

    # Phase 2
    COINBASE_API_KEY_NAME: SecretStr = SecretStr("")
    COINBASE_API_PRIVATE_KEY: SecretStr = SecretStr("")

    @field_validator("HOST")
    @classmethod
    def _loopback_only(cls, v: str) -> str:
        if v not in LOOPBACK_HOSTS:
            raise ValueError(f"HOST must be a loopback address (got {v!r}); this app is never exposed to the network")
        return v

    @field_validator("LEDGER_BTC_SCRIPT")
    @classmethod
    def _supported_script(cls, v: str) -> str:
        v = v.strip().lower()
        allowed = {"auto", "p2wpkh", "p2tr", "p2sh-p2wpkh", "p2pkh"}
        if v not in allowed:
            raise ValueError(f"LEDGER_BTC_SCRIPT must be one of {sorted(allowed)}")
        return v

    @property
    def env_ledger_keys(self) -> str:
        """Ledger keys set in .env (or the environment). Keychain accounts are separate."""
        return self.LEDGER_BTC_XPUB.get_secret_value().strip()


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    from app import demo

    if demo.ACTIVE:
        # Demo mode (app/demo.py): the sample database, and no keys from .env.
        empty = SecretStr("")
        settings = settings.model_copy(update={"DATABASE_PATH": demo.DEMO_DB, "LEDGER_BTC_XPUB": empty,
                                               "COINBASE_API_KEY_NAME": empty, "COINBASE_API_PRIVATE_KEY": empty})
    return settings

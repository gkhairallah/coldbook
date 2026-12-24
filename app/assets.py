"""Supported assets. Everything asset-specific that isn't chain logic lives here."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Asset:
    code: str
    name: str
    decimals: int  # decimals of the stored base unit (sat, gwei, lamport, drop)
    unit: str  # name of the base unit
    kind: str  # "xpub" (UTXO, derived addresses) or "address" (account-based)
    coinbase_product: str  # public price source
    color: str  # categorical slot; palette validated for the dark surface (dataviz validator)
    explorer_tx: str  # URL template with {hash}
    explorer_address: str

    @property
    def base(self) -> int:
        return 10 ** self.decimals


ASSETS: dict[str, Asset] = {
    a.code: a
    for a in [
        Asset("BTC", "Bitcoin", 8, "sat", "xpub", "BTC-USD", "#d6801f",
              "https://mempool.space/tx/{hash}", "https://mempool.space/address/{address}"),
        Asset("ETH", "Ethereum", 9, "gwei", "address", "ETH-USD", "#8f84ee",
              "https://etherscan.io/tx/{hash}", "https://etherscan.io/address/{address}"),
        Asset("SOL", "Solana", 9, "lamport", "address", "SOL-USD", "#22a37b",
              "https://solscan.io/tx/{hash}", "https://solscan.io/account/{address}"),
        Asset("XRP", "XRP", 6, "drop", "address", "XRP-USD", "#3a8bd1",
              "https://livenet.xrpl.org/transactions/{hash}", "https://livenet.xrpl.org/accounts/{address}"),
        Asset("LTC", "Litecoin", 8, "litoshi", "xpub", "LTC-USD", "#d0709c",
              "https://litecoinspace.org/tx/{hash}", "https://litecoinspace.org/address/{address}"),
    ]
}
ORDER = list(ASSETS)  # display order


@dataclass(frozen=True)
class Stablecoin:
    """A dollar stablecoin, held at Coinbase or as a token on a Ledger Ethereum account. Counted as cash, like USD."""

    code: str
    name: str
    color: str
    contract: str  # its one real ERC-20 contract on Ethereum (lowercase); a token from any other address is ignored
    decimals: int = 6  # both contracts use 6, so amounts are kept exactly
    explorer_tx: str = "https://etherscan.io/tx/{hash}"
    explorer_address: str = "https://etherscan.io/address/{address}"

    @property
    def base(self) -> int:
        return 10 ** self.decimals

    @property
    def unit(self) -> str:
        return f"micro-{self.code}"


STABLECOINS: dict[str, Stablecoin] = {
    s.code: s
    for s in [
        Stablecoin("USDC", "USDC", "#5b8fd9", "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"),
        Stablecoin("USDT", "Tether", "#3aa58f", "0xdac17f958d2ee523a2206206994597c13d831ec7"),
    ]
}
# Counted as cash everywhere (net worth, Coinbase cash, the cash limit, taxes): US dollars and the stablecoins.
CASH = ("USD", *STABLECOINS)
# Everything a row of the `transaction` table can be in: the coins, and the stablecoins on a Ledger Ethereum account.
HELD: dict[str, Asset | Stablecoin] = {**ASSETS, **STABLECOINS}


def to_units(asset: str, base_amount: int | None) -> float | None:
    return None if base_amount is None else base_amount / HELD[asset].base

"""Common shape for account-based chains (ETH, SOL, XRP)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Movement:
    """What one transaction did to ONE of our addresses, in base units.
    `delta` excludes the fee; `fee_paid` is set only when this address paid the fee."""

    hash: str
    timestamp: datetime
    delta: int
    fee_paid: int = 0
    confirmed: bool = True
    block: int | None = None
    failed: bool = False
    note: str | None = None


@dataclass
class AddressResult:
    balance: int
    movements: list[Movement] = field(default_factory=list)
    # Newest item hash seen per history stream. Passed back next time as stop markers, so
    # transactions that didn't move our coins (spam, token-only) aren't re-read every sync.
    cursors: list[str] = field(default_factory=list)
    # False when only the balance could be read (the history source was missing or down).
    history: bool = True
    history_error: str | None = None


class InvalidAddress(ValueError):
    pass

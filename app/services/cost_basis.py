"""Cost-basis engine (scaffolding).

Phase 1 ships the pure lot-selection logic (unit-tested) so the data model is proven before
Coinbase buy prices arrive. Phase 2 will:
  1. create a TaxLot for every BUY (Coinbase) and every TRANSFER_IN with no linked source
     (unknown basis -> flagged for manual entry),
  2. treat Coinbase withdrawal <-> Ledger deposit pairs as SELF_TRANSFER: move lots, keep basis,
  3. consume lots for SELL and for on-chain fees paid in BTC, writing LotDisposal rows.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.models import CostBasisMethod


@dataclass
class LotView:
    id: int
    acquired_at: datetime
    remaining_sat: int
    unit_cost_usd: float  # USD per BTC


@dataclass
class Allocation:
    lot_id: int
    amount_sat: int
    cost_basis_usd: float


def select_lots(lots: list[LotView], amount_sat: int, method: CostBasisMethod) -> list[Allocation]:
    """Choose which lots a disposal of `amount_sat` consumes. Does not mutate inputs."""
    if amount_sat <= 0:
        return []
    if method == CostBasisMethod.FIFO:
        ordered = sorted(lots, key=lambda l: (l.acquired_at, l.id))
    elif method == CostBasisMethod.HIFO:
        ordered = sorted(lots, key=lambda l: (-l.unit_cost_usd, l.acquired_at, l.id))
    else:  # pragma: no cover
        raise ValueError(method)

    out: list[Allocation] = []
    need = amount_sat
    for lot in ordered:
        if need == 0:
            break
        take = min(lot.remaining_sat, need)
        if take <= 0:
            continue
        out.append(Allocation(lot.id, take, round(take / 1e8 * lot.unit_cost_usd, 2)))
        need -= take
    if need:
        raise ValueError(f"Insufficient lots: {need} sat uncovered")
    return out

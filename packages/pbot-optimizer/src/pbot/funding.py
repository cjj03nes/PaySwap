"""Funding model: pump.fun sends buyer SOL into the bonding curve, so only the CREATOR FEE can fund the bot.

Inputs are config values that are UNSET by default (we do not know the real fee yet). Nothing is invented."""
from __future__ import annotations

from decimal import Decimal
from typing import Iterable

from .config import Config


def creator_fee_funding(cfg: Config, buys_sol: Iterable[Decimal]) -> dict:
    buys = [Decimal(b) for b in buys_sol]
    if cfg.creator_fee_sol_per_buy is None and cfg.creator_fee_rate_of_buy is None:
        return {"status": "unset: set creator_fee_sol_per_buy or creator_fee_rate_of_buy", "funding_sol": None, "buys": len(buys)}
    if cfg.creator_fee_sol_per_buy is not None:
        total = cfg.creator_fee_sol_per_buy * len(buys)
        basis = "flat SOL per buy"
    else:
        total = cfg.creator_fee_rate_of_buy * sum(buys, Decimal("0"))
        basis = "fraction of each buy"
    return {"status": "ok", "basis": basis, "funding_sol": total, "buys": len(buys)}

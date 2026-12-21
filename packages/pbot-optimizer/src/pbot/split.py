"""Profit split calculator. COMPUTES AMOUNTS ONLY: nothing here can send funds.

25% SOL -> owner address, 50% pBOT-holder buyback amount, 25% USDC -> trading desk (blocked while no desk wallet)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from .config import Config
from .errors import PaperOnlyError, PayoutBlocked

_B58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
USD, SOL9 = Decimal("0.01"), Decimal("0.000000001")


def valid_solana_address(a: str | None) -> bool:
    return bool(a and _B58.match(a))


@dataclass(frozen=True)
class SplitLeg:
    name: str
    pct: Decimal
    usd: Decimal
    asset: str
    destination: str | None
    status: str          # "computed" | "blocked: no desk wallet" | "n/a: no profit"
    sol: Decimal | None = None
    msol: Decimal | None = None


def compute_split(cfg: Config, net_profit_usd: Decimal, sol_usd: Decimal | None = None, msol_usd: Decimal | None = None) -> list[SplitLeg]:
    """Split NET realized profit (after fees). Negative/zero profit -> nothing to distribute."""
    profit = max(Decimal(net_profit_usd), Decimal("0"))
    sol_usd = Decimal(sol_usd) if sol_usd else None
    msol_usd = Decimal(msol_usd) if msol_usd else None
    a = (profit * cfg.split_sol).quantize(USD, rounding=ROUND_DOWN)
    b = (profit * cfg.split_pbot).quantize(USD, rounding=ROUND_DOWN)
    c = profit - a - b                                   # remainder so the legs sum exactly
    no_profit = profit == 0

    def leg(name, pct, usd, asset, dest, status):
        s = (usd / sol_usd).quantize(SOL9, rounding=ROUND_DOWN) if sol_usd else None
        m = (usd / msol_usd).quantize(SOL9, rounding=ROUND_DOWN) if msol_usd else None
        return SplitLeg(name, pct, usd, asset, dest, "n/a: no profit" if no_profit else status, s, m)

    owner_ok = valid_solana_address(cfg.owner_solana_address)
    desk_ok = valid_solana_address(cfg.desk_wallet)
    return [
        leg("owner", cfg.split_sol, a, "SOL", cfg.owner_solana_address, "computed" if owner_ok else "blocked: invalid owner address"),
        leg("pbot_holders", cfg.split_pbot, b, "pBOT (buyback amount, USD value)", None,
            "computed (pBOT not launched: buyback amount only)"),
        leg("trading_desk", cfg.split_desk_usdc, c, "USDC", cfg.desk_wallet if desk_ok else None,
            "computed" if desk_ok else "blocked: no desk wallet"),
    ]


def run_payouts(cfg: Config, legs: list[SplitLeg]) -> None:
    """Refuses while the desk wallet is unset. Even when set, this paper build never sends funds."""
    if not valid_solana_address(cfg.desk_wallet):
        raise PayoutBlocked("blocked: no desk wallet")
    raise PaperOnlyError("payouts are not implemented in the paper build: amounts are computed only")

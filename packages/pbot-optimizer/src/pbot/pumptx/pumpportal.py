"""Adapter 2: PumpPortal Local Transaction API (https://pumpportal.fun/local-trading-api/trading-api/).

POST https://pumpportal.fun/api/trade-local  (JSON body, no key, no account) -> binary unsigned VersionedTransaction.
Fee (pumpportal.fun/fees): 0.5% on each Local trade. NOT used: the Lightning API (it generates a hosted wallet + API key),
and the trades data websocket (needs a paid API key since 1 May 2026). subscribeNewToken is free but is not wired here.
"""
from __future__ import annotations

from pathlib import Path

from .base import Provider, check_mint, check_payer
from .types import PAPER_PAYER, BuildResult, ProviderError, Quote

LOCAL_URL = "https://pumpportal.fun/api/trade-local"
FEE_BPS = 50


class PumpPortal(Provider):
    name = "pumpportal"
    url = LOCAL_URL
    keyless = True
    can_quote = can_build = True

    def quote(self, mint: str, side: str, amount: float) -> Quote:
        return self._curve_quote(mint, side, amount, FEE_BPS, "on-chain curve math + documented 0.5% PumpPortal local fee",
                                 ["PumpPortal has no quote endpoint; price = pump.fun curve plus its documented fee",
                                  "fee placement (on top vs inside the amount) is checked by simulate, see compare --simulate"])

    def build_unsigned_tx(self, mint: str, side: str, amount: float, payer: str = PAPER_PAYER, slippage_pct: float = 10.0,
                          priority_fee_sol: float = 0.00005, pool: str = "pump", out_dir: Path | None = None) -> BuildResult:
        check_mint(mint), check_payer(payer)
        if side not in ("buy", "sell"):
            raise ProviderError("side must be buy or sell")
        body = {"publicKey": payer, "action": side, "mint": mint, "amount": amount if side == "buy" else (amount if isinstance(amount, str) else amount),
                "denominatedInSol": "true" if side == "buy" else "false", "slippage": slippage_pct, "priorityFee": priority_fee_sol, "pool": pool}
        r = self._post(LOCAL_URL, json=body)
        if r.status_code != 200:
            raise ProviderError(f"pumpportal trade-local: HTTP {r.status_code}: {r.text[:300]}")
        return self._finish_build(r.content, mint, side, payer, body, out_dir)

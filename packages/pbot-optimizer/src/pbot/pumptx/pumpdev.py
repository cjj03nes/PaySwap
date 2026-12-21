"""Adapter 3: PumpDev (https://pumpdev.io) Trading API, client-side signing variant.

POST https://pumpdev.io/api/trade-local  (JSON body, no key) -> binary unsigned VersionedTransaction (docs: pumpdev.io/trade-api).
Fee (pumpdev.io/fees): 0.25% on client-side buy/sell, included inside the generated transaction.
NOT used: /api/trade-lightning (needs an api-key and a provider-hosted wallet). The websocket wss://pumpdev.io/ws is keyless but not wired.
"""
from __future__ import annotations

from pathlib import Path

from .base import Provider, check_mint, check_payer
from .types import PAPER_PAYER, BuildResult, ProviderError, Quote

LOCAL_URL = "https://pumpdev.io/api/trade-local"
FEE_BPS = 25


class PumpDev(Provider):
    name = "pumpdev"
    url = LOCAL_URL
    keyless = True
    can_quote = can_build = True

    def quote(self, mint: str, side: str, amount: float) -> Quote:
        return self._curve_quote(mint, side, amount, FEE_BPS, "on-chain curve math + documented 0.25% PumpDev fee",
                                 ["PumpDev has no quote endpoint; price = pump.fun curve plus its documented fee"])

    def build_unsigned_tx(self, mint: str, side: str, amount: float, payer: str = PAPER_PAYER, slippage_pct: float = 10.0,
                          priority_fee_sol: float = 0.00005, pool: str = "pump", out_dir: Path | None = None) -> BuildResult:
        check_mint(mint), check_payer(payer)
        if side not in ("buy", "sell"):
            raise ProviderError("side must be buy or sell")
        body = {"publicKey": payer, "action": side, "mint": mint, "amount": amount,
                "denominatedInSol": "true" if side == "buy" else "false", "slippage": slippage_pct, "priorityFee": priority_fee_sol}
        r = self._post(LOCAL_URL, json=body)
        if r.status_code != 200:
            raise ProviderError(f"pumpdev trade-local: HTTP {r.status_code}: {r.text[:300]}")
        if "json" in (r.headers.get("content-type") or ""):
            raise ProviderError(f"pumpdev trade-local returned JSON instead of a transaction: {r.text[:300]}")
        return self._finish_build(r.content, mint, side, payer, body, out_dir, ["pool is not selectable on PumpDev; it resolves the venue on-chain"])

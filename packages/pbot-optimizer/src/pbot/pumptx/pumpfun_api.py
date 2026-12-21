"""Adapter 1: pump.fun's own public API + on-chain bonding-curve math.

Real, verified-live facts (Dec 14 2026):
  * https://frontend-api-v3.pump.fun/coins/currently-live?limit=N  -> 200 JSON (coin info incl. bonding_curve, market cap, complete flag)
  * https://frontend-api-v3.pump.fun/coins/{mint}                   -> 404 "Cannot GET" (endpoint gone)
  * https://frontend-api-v3.pump.fun/trades/all/{mint}              -> 400 "chainId must match regex" even when a chainId is sent
  * pump.fun has NO public keyless transaction builder; quoting is done from the on-chain curve account over RPC (read-only).
"""
from __future__ import annotations

from .base import Provider, check_mint
from .curve import load_curve, quote_curve, spot_price_sol
from .solana import LAMPORTS, TOKEN_DECIMALS, bonding_curve_address
from .types import ProviderError, Quote, Unsupported

FRONTEND = "https://frontend-api-v3.pump.fun"
SOLANA_CHAIN_ID = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"


class PumpFunApi(Provider):
    name = "pumpfun"
    url = FRONTEND
    keyless = True
    can_quote = can_info = True
    can_build = False

    def quote(self, mint: str, side: str, amount: float) -> Quote:
        return self._curve_quote(mint, side, amount, 0.0, "on-chain bonding-curve math (RPC getAccountInfo), 1.25% pump.fun fee",
                                 ["no provider commission: this is the pump.fun protocol price"])

    def token_info(self, mint: str) -> dict:
        check_mint(mint)
        curve, addr = load_curve(self.rpc, mint)
        px = spot_price_sol(curve)
        return {"mint": mint, "bonding_curve": addr, "creator": curve.creator, "complete": curve.complete,
                "spot_price_sol": px, "market_cap_sol": px * curve.token_total_supply / 10**TOKEN_DECIMALS,
                "real_sol_reserves": curve.real_sol_reserves / LAMPORTS, "virtual_sol_reserves": curve.virtual_sol_reserves / LAMPORTS,
                "real_token_reserves": curve.real_token_reserves / 10**TOKEN_DECIMALS, "source": "on-chain bonding-curve account"}

    def price(self, mint: str) -> dict:
        i = self.token_info(mint)
        return {"mint": mint, "price_sol": i["spot_price_sol"], "market_cap_sol": i["market_cap_sol"], "source": i["source"]}

    # -- public frontend API (only the pieces that really answer) ---------------------------------------------------------
    def currently_live(self, limit: int = 20) -> list[dict]:
        j = self._json_or_error(self._get(f"{FRONTEND}/coins/currently-live", params={"limit": limit}), "currently-live")
        if not isinstance(j, list):
            raise ProviderError(f"pumpfun currently-live: unexpected payload type {type(j).__name__}")
        return j

    def active_solana_mints(self, limit: int = 30, only_on_curve: bool = True, sol_pairs_only: bool = True) -> list[dict]:
        """Public coin list -> Solana base58 mints (the list also contains EVM-chain coins), optionally only un-graduated."""
        from .solana import valid_pubkey
        out = []
        for c in self.currently_live(limit):
            m = c.get("mint", "")
            qm = c.get("quote_mint")
            is_sol = qm in (None, "", "11111111111111111111111111111111", "So11111111111111111111111111111111111111112")
            if not valid_pubkey(m) or (only_on_curve and c.get("complete")) or (sol_pairs_only and not is_sol):
                continue
            out.append({"mint": m, "symbol": c.get("symbol"), "name": c.get("name"), "usd_market_cap": c.get("usd_market_cap"),
                        "complete": c.get("complete"), "quote_mint": qm, "last_trade_timestamp": c.get("last_trade_timestamp"),
                        "bonding_curve": c.get("bonding_curve")})
        return out

    def trades(self, mint: str, limit: int = 20) -> list[dict]:
        check_mint(mint)
        r = self._get(f"{FRONTEND}/trades/all/{mint}", params={"limit": limit, "offset": 0, "chainId": SOLANA_CHAIN_ID})
        j = self._json_or_error(r, "trades/all")
        return j if isinstance(j, list) else []

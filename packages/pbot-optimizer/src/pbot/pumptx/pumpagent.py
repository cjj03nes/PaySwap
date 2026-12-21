"""Adapter 4: PumpAgent (npm "getpumpagent" v1.3.0, repo getPumpAgent/pumpagent-api, site pumpapi.markets, API https://api.pumpapi.markets).

Facts from the published SDK source (dist/client.js): GET /v1/tokens/{mint}, /v1/tokens/{mint}/risk ...; POST /v1/swap with
{inputMint, outputMint, amount(lamports), slippage, userWallet} -> {transaction (base64), platformFee{bps,percent,referralAccount}}.
The apiKey is documented as OPTIONAL (header x-api-key); pumptx never sends one.
STATUS (live, Dec 14 2026): api.pumpapi.markets accepts TCP but the TLS handshake dies ("unexpected eof"), and pumpapi.markets itself returns
HTTP 500. The adapter is written to the SDK's contract and its failures are surfaced verbatim; nothing is faked.
Note: /v1/swap takes generic inputMint/outputMint (a swap aggregator shape), not pump-specific params, and has no quote endpoint.
"""
from __future__ import annotations

from pathlib import Path

from .base import Provider, check_mint, check_payer
from .solana import LAMPORTS, TOKEN_DECIMALS, WSOL_MINT
from .types import PAPER_PAYER, BuildResult, ProviderError, Unsupported

BASE = "https://api.pumpapi.markets"


class PumpAgent(Provider):
    name = "pumpagent"
    url = BASE
    keyless = True        # apiKey documented as optional
    can_build = can_info = True

    def token_info(self, mint: str) -> dict:
        check_mint(mint)
        return self._json_or_error(self._get(f"{BASE}/v1/tokens/{mint}"), "tokens/{mint}")

    def price(self, mint: str) -> dict:
        info = self.token_info(mint)
        return {"mint": mint, "raw": info, "source": "pumpagent /v1/tokens/{mint}"}

    def build_unsigned_tx(self, mint: str, side: str, amount: float, payer: str = PAPER_PAYER, slippage_pct: float = 10.0,
                          priority_fee_sol: float = 0.00005, pool: str = "pump", out_dir: Path | None = None) -> BuildResult:
        check_mint(mint), check_payer(payer)
        if side == "buy":
            body = {"inputMint": WSOL_MINT, "outputMint": mint, "amount": int(round(amount * LAMPORTS)), "slippage": "auto", "userWallet": payer}
        elif side == "sell":
            body = {"inputMint": mint, "outputMint": WSOL_MINT, "amount": int(round(amount * 10**TOKEN_DECIMALS)), "slippage": "auto", "userWallet": payer}
        else:
            raise ProviderError("side must be buy or sell")
        j = self._json_or_error(self._post(f"{BASE}/v1/swap", json=body), "swap")
        tx = j.get("transaction") if isinstance(j, dict) else None
        if not tx:
            raise ProviderError(f"pumpagent swap: no 'transaction' field in response: {str(j)[:300]}")
        import base64
        res = self._finish_build(base64.b64decode(tx), mint, side, payer, body, out_dir)
        if isinstance(j, dict) and j.get("platformFee") is not None:
            res.notes.append(f"platformFee reported by provider: {j['platformFee']}")
        return res

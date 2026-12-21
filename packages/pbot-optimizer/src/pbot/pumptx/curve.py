"""On-chain pump.fun bonding-curve quoting from the curve account (read-only RPC). No provider needed.

Fee semantics VERIFIED by simulation (Dec 14 2026): for a buy of N SOL the providers' transactions move the curve by exactly N SOL
(simulated token output == vt*N/(vs+N) to 7 digits) and charge the pump.fun fee (1.25%) plus the provider commission ON TOP of N.
So: total SOL cost = N * (1 + curve_fee + provider_fee). Sells are modelled symmetrically (fees deducted from proceeds) - unverified, because a
sell cannot be simulated without holding the tokens.
"""
from __future__ import annotations

from .solana import BondingCurve, ReadOnlyRpc, TOKEN_DECIMALS, LAMPORTS, bonding_curve_address, parse_bonding_curve
from .types import NotOnCurve, NotSolPair, Quote, ProviderError

# pump.fun/docs/fees (updated 7 Dec 2026): bonding curve fees 0.30% creator + 0.95% protocol = 1.25% total, SOL or USDC coins.
CURVE_FEE_BPS = 125


def load_curve(rpc: ReadOnlyRpc, mint: str) -> tuple[BondingCurve, str]:
    addr = bonding_curve_address(mint)
    got = rpc.account_data(addr)
    if got is None:
        raise NotOnCurve(f"no bonding-curve account for {mint} (not a pump.fun coin, or never created)")
    curve = parse_bonding_curve(got[0])
    if curve.complete:
        raise NotOnCurve(f"{mint} has graduated (bonding curve complete): trades now route through the PumpSwap AMM, "
                         "so curve math does not apply")
    if curve.quote_mint:
        raise NotSolPair(f"{mint} is priced in {curve.quote_mint}, not SOL (custom-pair coin): SOL curve math/quotes do not apply "
                         "and a SOL buy transaction for it fails")
    return curve, addr


def spot_price_sol(c: BondingCurve) -> float:
    return (c.virtual_sol_reserves / LAMPORTS) / (c.virtual_token_reserves / 10**TOKEN_DECIMALS)


def quote_curve(provider: str, mint: str, side: str, amount: float, c: BondingCurve, provider_fee_bps: float = 0.0,
                fee_bps: int = CURVE_FEE_BPS, method: str = "on-chain bonding-curve math", notes: list[str] | None = None) -> Quote:
    """amount = SOL moved through the curve for a buy, UI tokens for a sell."""
    if amount <= 0:
        raise ProviderError("amount must be > 0")
    vt, vs = c.virtual_token_reserves, c.virtual_sol_reserves
    spot = spot_price_sol(c)
    notes = list(notes or [])
    if side == "buy":
        sol_in = amount * LAMPORTS
        tokens = min(vt * sol_in / (vs + sol_in), c.real_token_reserves)
        out = tokens / 10**TOKEN_DECIMALS
        curve_fee = sol_in * fee_bps / 10_000
        prov_fee = sol_in * provider_fee_bps / 10_000
        impact = (1 - (tokens / sol_in) * (vs / vt)) * 100
        total = amount + (curve_fee + prov_fee) / LAMPORTS
        return Quote(provider, mint, side, amount, "SOL", out, "tokens", curve_fee / LAMPORTS, prov_fee / LAMPORTS,
                     (curve_fee + prov_fee) / LAMPORTS, spot, total / out if out else float("inf"), impact, method, notes, total)
    if side == "sell":
        tok = amount * 10**TOKEN_DECIMALS
        gross = vs * tok / (vt + tok)
        curve_fee = gross * fee_bps / 10_000
        prov_fee = gross * provider_fee_bps / 10_000
        net = (gross - curve_fee - prov_fee) / LAMPORTS
        impact = (1 - (gross / tok) / (vs / vt)) * 100
        return Quote(provider, mint, side, amount, "tokens", net, "SOL", curve_fee / LAMPORTS, prov_fee / LAMPORTS,
                     (curve_fee + prov_fee) / LAMPORTS, spot, net / amount, impact, method, notes, net)
    raise ProviderError(f"side must be buy or sell, got {side!r}")

"""Settlement, interest allocation and principal-protection-reserve accounting (t185u). Paper bookkeeping only.

Rules as stated by the owner (t185u):
  * Loss (pr_$asset sale proceeds < principal): the user receives their principal as $USDC (from the backing); the
    pr_$asset sale proceeds go to the principal protection reserves.
  * Gain (sale proceeds > principal): the user receives the sale proceeds; the reserves receive the principal backing.
  * While stored, interest is allocated 25% to the owner's Solana $SOL address, 25% to the Solana $USDC address, and
    50% to the principal protection reserves.
  * Reserves are held as swap pairs swap_$USDC($USDY) and/or swap_$USDC($USYC), for principal protection and swap liquidity.
  * Interest earned by the reserves is allocated 25% / 25% / 50% (the 50% back into the reserves).
Principal = the principal floor recorded at store time.

Nothing here sends, signs or moves funds. Allocations are computed only.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from typing import Optional

from .model import DENOMINATION, StorageError, q_units, q_usd

SOL_ADDRESS = __import__("os").environ.get("ENCREAZE_TREASURY_SOL_ADDRESS", "").strip()     # owner's Solana $SOL address (25%)
USDC_ADDRESS = __import__("os").environ.get("ENCREAZE_TREASURY_USDC_ADDRESS", "").strip()   # owner's Solana $USDC address (25%)
SHARE_SOL_BPS, SHARE_USDC_BPS, SHARE_RESERVES_BPS = 2500, 2500, 5000

USDC_SOLANA_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"   # Circle USDC on Solana (existing PD-VADSM asset_registry)
SOLANA_MINTS = {  # from data/token_registry.json (issuer docs)
    "USDY": ("A1KLoBrKBde8Ty9qtNQUtq3C2ortoC3u7twggz7sEto6", 6),
    "USYC": ("7LWanZteUKtvFjv4MHYgKXXdAuCQYFPJysL9pxxdRQGn", 6),
}
JUPITER_QUOTE = "https://lite-api.jup.ag/swap/v1/quote"
RESERVE_TOKENS = ("USYC", "USDY", "USDC")


def split_interest(amount_usd: Decimal) -> dict:
    """25% / 25% / 50%. The reserves share is the remainder so the three parts add up exactly to the amount."""
    a = q_usd(amount_usd)
    s = q_usd(a * SHARE_SOL_BPS / 10000)
    u = q_usd(a * SHARE_USDC_BPS / 10000)
    return {
        "sol_address": {"address": SOL_ADDRESS, "share_bps": SHARE_SOL_BPS, "amount_usd": str(s), "asset": "$SOL", "sent": False},
        "usdc_address": {"address": USDC_ADDRESS, "share_bps": SHARE_USDC_BPS, "amount_usd": str(u), "asset": "$USDC", "sent": False},
        "principal_protection_reserves": {"share_bps": SHARE_RESERVES_BPS, "amount_usd": str(q_usd(a - s - u))},
    }


# --------------------------------------------------------------------------------------------- quotes
class JupiterQuoteProvider:
    """Read-only Jupiter quote (Solana) for converting a backing token into USDC. Never builds or sends a swap."""

    def __init__(self, timeout: int = 20, slippage_bps: int = 50):
        self.timeout, self.slippage_bps = timeout, slippage_bps

    def quote_to_usdc(self, token: str, units: Decimal) -> dict:
        if token not in SOLANA_MINTS:
            return {"status": "not quoted", "reason": "no Solana mint configured for %s" % token}
        mint, dec = SOLANA_MINTS[token]
        raw = int((units * (10 ** dec)).to_integral_value())
        if raw <= 0:
            return {"status": "not quoted", "reason": "zero amount"}
        url = JUPITER_QUOTE + "?" + urllib.parse.urlencode({"inputMint": mint, "outputMint": USDC_SOLANA_MINT, "amount": raw,
                                                            "slippageBps": self.slippage_bps})
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"user-agent": "pdvadsm-asset-storage/0.1"}), timeout=self.timeout) as r:
                j = json.loads(r.read().decode())
            if "outAmount" not in j:
                return {"status": "not quoted", "reason": "Jupiter: %s" % (j.get("error") or "no outAmount"), "url": url}
            out = Decimal(j["outAmount"]) / Decimal(10 ** 6)
            return {"status": "quoted", "source": "Jupiter lite-api swap/v1/quote (Solana)", "url": url, "input_units": str(units),
                    "input_raw": str(raw), "usdc_out": str(q_usd(out)), "price_impact_pct": j.get("priceImpactPct"),
                    "route": [p["swapInfo"].get("label") for p in j.get("routePlan", [])]}
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode())
                why = body.get("error") or str(body)
            except Exception:
                why = "HTTP %s" % e.code
            return {"status": "not quoted", "reason": "Jupiter: %s (HTTP %s)" % (why, e.code), "url": url}
        except Exception as e:
            return {"status": "not quoted", "reason": "Jupiter unavailable: %s: %s" % (type(e).__name__, e), "url": url}


class NoQuoteProvider:
    def quote_to_usdc(self, token: str, units: Decimal) -> dict:
        return {"status": "not quoted", "reason": "quote lookups disabled for this run"}


# --------------------------------------------------------------------------------------------- reserve state
class Reserves:
    """Principal protection reserves held as swap pairs: swap_$USDC($USDY) and swap_$USDC($USYC)."""

    def __init__(self):
        self.pairs = {p: {"USDC": Decimal(0), p: Decimal(0)} for p in ("USDY", "USYC")}
        self.unallocated_usd = Decimal(0)        # inflows in USD (e.g. pr sale proceeds) whose token form is not specified
        self.flows = []
        self.funded = False

    def to_dict(self, prices: Optional[dict] = None) -> dict:
        out = {"name": "principal_protection_reserves", "purposes": ["providing principal protection", "providing swap liquidity", "scaling",
                         "future expansion into other asset categories", "covering decreases in the price of $USYC or $USDY"],
               "required_for_storage": False,
               "pairs": {}, "unallocated_inflows_usd": str(q_usd(self.unallocated_usd)), "funded": self.funded}
        total, complete = self.unallocated_usd, True
        for tok, bal in self.pairs.items():
            d = {"pair": "swap_$USDC($%s)" % tok, "balances": {k: str(q_units(v)) for k, v in bal.items()}}
            if prices is not None:
                v = bal["USDC"]
                if bal[tok] != 0:
                    if tok in prices:
                        v += bal[tok] * prices[tok]
                    else:
                        complete = False
                        d["valuation"] = "not valued: no live price for %s" % tok
                d["value_usd"] = str(q_usd(v))
                total += v
            out["pairs"]["swap_$USDC($%s)" % tok] = d
        if prices is not None:
            out["total_value_usd"] = str(q_usd(total)) if complete else None
        out["flows"] = self.flows[-20:]
        return out


def reserves_of(state) -> Reserves:
    return state.reserves


def apply_reserve_event(st, t: str, d: dict, seq: int):
    rs = st.reserves
    if t == "RESERVE_LIQUIDITY_ADDED":
        rs.funded = True
        for c in d["credits"]:
            rs.pairs[c["pair_token"]][c["asset"]] += Decimal(c["units"])
    elif t == "BACKING_PROTECTION":
        for o in d.get("reserve_outflows", []):
            _take_usd(rs, Decimal(o["amount_usd"]), o.get("debits"))
    elif t == "SETTLEMENT":
        for o in d.get("reserve_outflows", []):
            _take_usd(rs, Decimal(o["amount_usd"]), o.get("debits"))
        for inflow in d.get("reserve_inflows", []):
            if inflow["form"] == "usd":
                rs.unallocated_usd += Decimal(inflow["amount_usd"])
            else:
                for c in inflow["components"]:
                    tok = c["token"]
                    rs.pairs[tok][tok] += Decimal(c["units"])
    elif t == "INTEREST_ALLOCATED":
        rs.unallocated_usd += Decimal(d["allocation"]["principal_protection_reserves"]["amount_usd"])
    elif t == "RESERVE_INTEREST_ALLOCATED":
        # the interest is earned by the reserves; the 25% + 25% shares then leave (computed only, never sent)
        rs.unallocated_usd += Decimal(d["interest_usd"])
        rs.unallocated_usd -= (Decimal(d["allocation"]["sol_address"]["amount_usd"]) + Decimal(d["allocation"]["usdc_address"]["amount_usd"]))
    else:
        return False
    rs.flows.append({"seq": seq, "type": t})
    return True


def reserve_usd_available(rs: Reserves, prices: dict):
    """USD value the reserves can pay out: unallocated USD inflows + USDC balances + pair tokens valued at live prices.
    Returns (available, unpriced_tokens)."""
    avail = rs.unallocated_usd + sum((p["USDC"] for p in rs.pairs.values()), Decimal(0))
    unpriced = []
    for tok, p in rs.pairs.items():
        if p[tok] > 0:
            if tok in prices:
                avail += p[tok] * prices[tok]
            else:
                unpriced.append(tok)
    return avail, unpriced


def plan_reserve_debit(rs: Reserves, amount: Decimal, prices: dict) -> list:
    """Which reserve balances pay `amount` USD: unallocated USD, then USDC, then pair tokens (USDY, USYC) at live prices."""
    debits, left = [], amount
    take = min(max(rs.unallocated_usd, Decimal(0)), left)
    if take > 0:
        debits.append({"bucket": "unallocated_usd", "asset": "USD", "units": str(q_usd(take)), "value_usd": str(q_usd(take))})
        left -= take
    usdc_total = sum((p["USDC"] for p in rs.pairs.values()), Decimal(0))
    if left > 0 and usdc_total > 0:
        take = min(usdc_total, left)
        for tok, p in rs.pairs.items():
            part = take * p["USDC"] / usdc_total
            if part > 0:
                debits.append({"bucket": "pair", "pair_token": tok, "asset": "USDC", "units": str(q_units(part)), "value_usd": str(q_usd(part))})
        left -= take
    for tok, p in rs.pairs.items():
        if left <= 0:
            break
        if p[tok] > 0 and tok in prices:
            take_val = min(p[tok] * prices[tok], left)
            debits.append({"bucket": "pair", "pair_token": tok, "asset": tok, "units": str(q_units(take_val / prices[tok])),
                           "price_usd": str(prices[tok]), "value_usd": str(q_usd(take_val))})
            left -= take_val
    return debits


def _take_usd(rs: Reserves, amount: Decimal, debits=None):
    if debits is None:   # legacy: unallocated USD then USDC
        take = min(rs.unallocated_usd, amount)
        rs.unallocated_usd -= take
        rest = amount - take
        usdc_total = sum(p["USDC"] for p in rs.pairs.values())
        if rest > 0 and usdc_total > 0:
            for p in rs.pairs.values():
                p["USDC"] -= rest * p["USDC"] / usdc_total
        return
    for d in debits:
        if d["bucket"] == "unallocated_usd":
            rs.unallocated_usd -= Decimal(d["units"])
        else:
            rs.pairs[d["pair_token"]][d["asset"]] -= Decimal(d["units"])

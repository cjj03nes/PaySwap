"""Read-only market data for the paper model: public, keyless, GET only. A failing source raises MarketError naming the source; nothing is estimated.

  * spot_usd(SOL|MSOL): Jupiter Price API v3, fallback CoinGecko simple/price (same order as the optimizer's pbot.prices). USDC counts 1.00 USD (par assumption).
  * quote(in, out, units): Jupiter lite-api swap/v1/quote (Solana). Never builds or sends a swap.
  * backing_quote(USYC|USDY): asset_storage's LivePriceProvider (issuer oracles with cross-checks).
  * backing_to_usdc(token, units): asset_storage's JupiterQuoteProvider (USYC is reported by Jupiter as not tradable: surfaced as 'not quoted').
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal

from . import config as C


class MarketError(Exception):
    def __init__(self, source: str, why: str):
        super().__init__(f"{source}: {why}")
        self.source, self.why = source, why


def _get(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers={"user-agent": "pbot-token-paper/0.1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Market:
    def __init__(self, prices=None):
        self._prices = prices

    @property
    def prices(self):
        if self._prices is None:
            self._prices = C.storage()[2].LivePriceProvider()
        return self._prices

    # ---- spot --------------------------------------------------------------------------------------------------------------
    def spot_usd(self, symbol: str) -> dict:
        s = symbol.upper()
        if s == "USDC":
            return {"symbol": "USDC", "usd": Decimal(1), "source": "par assumption (USDC counted at 1.00 USD, not a measured price)", "at": _now()}
        if s not in ("SOL", "MSOL"):
            raise MarketError("spot", f"no spot source configured for {s}")
        errors = []
        try:
            d = _get(f"{C.JUPITER_PRICE}?ids={C.SOLANA_TOKENS['SOL'][0]},{C.SOLANA_TOKENS['MSOL'][0]}")
            return {"symbol": s, "usd": Decimal(str(d[C.SOLANA_TOKENS[s][0]]["usdPrice"])), "source": "Jupiter Price API v3 (api.jup.ag/price/v3)", "at": _now()}
        except Exception as e:  # noqa: BLE001
            errors.append(f"jupiter-price: {type(e).__name__}: {e}")
        try:
            d = _get(C.COINGECKO)
            cg = {"SOL": "solana", "MSOL": "marinade-staked-sol"}[s]
            return {"symbol": s, "usd": Decimal(str(d[cg]["usd"])), "source": "CoinGecko simple/price", "at": _now(), "fallback_after": errors}
        except Exception as e:  # noqa: BLE001
            errors.append(f"coingecko: {type(e).__name__}: {e}")
        raise MarketError("spot-price", "; ".join(errors))

    # ---- swap quotes ---------------------------------------------------------------------------------------------------------
    def quote(self, in_sym: str, out_sym: str, units: Decimal, slippage_bps: int = 50) -> dict:
        i, o = in_sym.upper(), out_sym.upper()
        for s in (i, o):
            if s not in C.SOLANA_TOKENS:
                return {"status": "not quoted", "reason": f"{s} has no Solana mint in the registry", "in": i, "out": o}
        (imint, idec), (omint, odec) = C.SOLANA_TOKENS[i], C.SOLANA_TOKENS[o]
        raw = int((Decimal(units) * (10 ** idec)).to_integral_value())
        if raw <= 0:
            return {"status": "not quoted", "reason": "zero amount", "in": i, "out": o}
        url = C.JUPITER_QUOTE + "?" + urllib.parse.urlencode({"inputMint": imint, "outputMint": omint, "amount": raw, "slippageBps": slippage_bps})
        try:
            j = _get(url)
            if "outAmount" not in j:
                return {"status": "not quoted", "reason": "Jupiter: %s" % (j.get("error") or "no outAmount"), "in": i, "out": o}
            return {"status": "quoted", "source": "Jupiter lite-api swap/v1/quote (Solana)", "in": i, "out": o, "in_units": str(Decimal(units)),
                    "out_units": str(Decimal(j["outAmount"]) / Decimal(10 ** odec)), "price_impact_pct": str((Decimal(str(j.get("priceImpactPct", "0"))) * 100).quantize(Decimal("1e-6"))),
                    "route": [p["swapInfo"].get("label") for p in j.get("routePlan", [])], "at": _now()}
        except urllib.error.HTTPError as e:
            try:
                why = json.loads(e.read().decode()).get("error") or f"HTTP {e.code}"
            except Exception:  # noqa: BLE001
                why = f"HTTP {e.code}"
            return {"status": "not quoted", "reason": f"Jupiter: {why} (HTTP {e.code})", "in": i, "out": o}
        except Exception as e:  # noqa: BLE001
            return {"status": "not quoted", "reason": f"Jupiter unavailable: {type(e).__name__}: {e}", "in": i, "out": o}

    # ---- backing -----------------------------------------------------------------------------------------------------------------
    def backing_quote(self, token: str):
        """asset_storage Quote (usd, source, asof, checks) or raises asset_storage PriceUnavailable."""
        return self.prices.quote(token)

    def backing_unavailable_exc(self):
        return C.storage()[2].PriceUnavailable

    def backing_to_usdc(self, token: str, units: Decimal) -> dict:
        return C.storage()[3].JupiterQuoteProvider().quote_to_usdc(token, units)

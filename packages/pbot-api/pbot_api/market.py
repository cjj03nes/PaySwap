"""Market adapter for the API: the token package's read-only Market plus the two extra backings (OUSG, USDC). Failing sources are named; nothing is estimated."""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

from . import config as C
from pbot_token import config as TC
from pbot_token.market import Market, MarketError, _get, _now

MINTS = dict(TC.SOLANA_TOKENS)                       # symbol -> (mint, decimals)
MINTS["OUSG"] = (C.BACKING_REGISTRY["OUSG"]["solana"], None)   # decimals not recorded: a quote cannot be built without inventing them


class ApiMarket(Market):
    def backing_quote(self, token: str):
        """Live Jupiter quote for a backing token, or a 'not quoted' answer naming the reason (never an invented price)."""
        if token == "USDC":
            Quote = TC.storage()[2].Quote
            return Quote("USDC", Decimal(1), "par assumption (USDC counted at 1.00 USD, not a measured price)", None, ("par: not measured",))
        return self.prices.quote(token)

    def quote(self, in_sym: str, out_sym: str, units: Decimal, slippage_bps: int = 50) -> dict:
        """Live Jupiter quote for a swap; a 'not quoted' answer with the reason when no route exists."""
        i, o = in_sym.upper(), out_sym.upper()
        for s in (i, o):
            if s not in MINTS:
                return {"status": "not quoted", "reason": f"{s} has no Solana mint in the registry", "in": i, "out": o}
            if MINTS[s][1] is None:
                return {"status": "not quoted", "reason": f"{s} decimals are not recorded in this build (and Jupiter lists it as not tradable); no quote is invented", "in": i, "out": o}
        (imint, idec), (omint, odec) = MINTS[i], MINTS[o]
        raw = int((Decimal(units) * (10 ** idec)).to_integral_value())
        if raw <= 0:
            return {"status": "not quoted", "reason": "zero amount", "in": i, "out": o}
        url = TC.JUPITER_QUOTE + "?" + urllib.parse.urlencode({"inputMint": imint, "outputMint": omint, "amount": raw, "slippageBps": slippage_bps})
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

    def backing_to_usdc(self, token: str, units: Decimal) -> dict:
        """USDC value of backing units: 1:1 for USDC, a live quote otherwise, or 'not quoted' (never invented)."""
        if token == "USDC":
            return {"status": "quoted", "source": "USDC to USDC: 1:1", "usdc_out": str(Decimal(units))}
        if token == "OUSG":
            q = self.quote("OUSG", "USDC", units)
            if q["status"] != "quoted":
                return {"status": "not quoted", "reason": q.get("reason")}
            return {"status": "quoted", "source": q["source"], "usdc_out": q["out_units"]}
        return super().backing_to_usdc(token, units)

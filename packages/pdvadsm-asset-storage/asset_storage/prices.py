"""Price / NAV providers for the backing and view tokens (read-only public sources).

Sources (all public, no keys, no signing):
  USYC  https://usyc.hashnote.com/api/price  (cross-check: Circle-listed Ethereum oracle latestRoundData)
  USDY  Ondo USDYOracleWrapper.getPrice() on Ethereum   (cross-check: CoinGecko, best effort)
  OUSG  Ondo OndoOracle.getAssetPrice(OUSG) on Ethereum  (single source)
  USTRY https://api.etherfuse.com/lookup/stablebonds     (single source)
A failed, stale or disagreeing source raises PriceUnavailable. Nothing falls back to a made-up price.
"""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Optional

from .keccak import selector

ETH_RPC = "https://ethereum-rpc.publicnode.com"  # public read-only endpoint, no key
OUSG_ETH = "0x1B19C19393e2d034D8Ff31ff34c81252FcBbee92"
ORACLES = {
    "USYC": "0x74f2199AEb743f68f05943e5715A33EaF2b61f53",   # Circle docs: Ethereum Oracle
    "USDY": "0x87b126e5518b6a1Bb8465779b4607C45C643DF90",   # Ondo docs: USDYOracleWrapper
    "OUSG": "0x9Cad45a8BF0Ed41Ff33074449B357C7a1fAb4094",   # Ondo docs: OndoOracle
}
USYC_API = "https://usyc.hashnote.com/api/price"
ETHERFUSE_API = "https://api.etherfuse.com/lookup/stablebonds"
COINGECKO = "https://api.coingecko.com/api/v3/simple/price?ids=%s&vs_currencies=usd"
DEFAULT_MAX_AGE_HOURS = 96  # operational parameter: USYC reports once per business day (3-day holiday weekends)
CROSSCHECK_TOLERANCE = Decimal("0.01")  # 100 bps


class PriceUnavailable(Exception):
    def __init__(self, token: str, why: str):
        super().__init__("%s price unavailable: %s" % (token, why))
        self.token, self.why = token, why


@dataclass(frozen=True)
class Quote:
    token: str
    usd: Decimal
    source: str
    asof: Optional[str] = None         # ISO time of the source's own timestamp, when it has one
    checks: tuple = field(default_factory=tuple)  # cross-check notes

    def to_dict(self) -> dict:
        return {"token": self.token, "usd": str(self.usd), "source": self.source, "asof": self.asof, "checks": list(self.checks)}


def http_json(url: str, payload: Optional[dict] = None, timeout: int = 20):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"content-type": "application/json", "user-agent": "pdvadsm-asset-storage/0.1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _iso(ts) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).isoformat(timespec="seconds")


class LivePriceProvider:
    def __init__(self, fetch: Callable = http_json, eth_rpc: str = ETH_RPC, max_age_hours: int = DEFAULT_MAX_AGE_HOURS,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._fetch, self.eth_rpc, self.max_age_hours, self._now = fetch, eth_rpc, max_age_hours, now

    # --- helpers
    def _eth_call(self, to: str, data: str) -> str:
        res = self._fetch(self.eth_rpc, {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": to, "data": data}, "latest"]})
        if "result" not in res or res["result"] in (None, "0x"):
            raise ValueError("eth_call failed: %s" % (res.get("error") or "empty result"))
        return res["result"]

    def _words(self, hexres: str) -> list[int]:
        h = hexres[2:]
        return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]

    def _stale_check(self, tok: str, asof_iso: Optional[str]):
        if asof_iso is None:
            return
        age = (self._now() - datetime.fromisoformat(asof_iso)).total_seconds() / 3600
        if age > self.max_age_hours:
            raise PriceUnavailable(tok, "source timestamp %s is %.0f h old (limit %d h)" % (asof_iso, age, self.max_age_hours))

    def _crosscheck(self, tok: str, primary: Decimal, other: Optional[Decimal], label: str) -> str:
        if other is None:
            return "%s: not available (not used)" % label
        diff = abs(primary - other) / primary
        if diff > CROSSCHECK_TOLERANCE:
            raise PriceUnavailable(tok, "%s %s disagrees with primary %s by %.2f%%" % (label, other, primary, diff * 100))
        return "%s %s within %.2f%%" % (label, other, diff * 100)

    # --- per token
    def quote(self, tok: str) -> Quote:
        try:
            fn = {"USYC": self._usyc, "USDY": self._usdy, "OUSG": self._ousg, "USTRY": self._ustry}[tok]
        except KeyError:
            raise PriceUnavailable(tok, "no price source configured")
        try:
            q = fn()
        except PriceUnavailable:
            raise
        except Exception as e:  # network/parse error: fail closed, never fabricate
            raise PriceUnavailable(tok, "%s: %s" % (type(e).__name__, e))
        if q.usd <= 0:
            raise PriceUnavailable(tok, "non-positive price %s" % q.usd)
        return q

    def _usyc(self) -> Quote:
        j = self._fetch(USYC_API)["data"]
        price, asof = Decimal(j["price"]), _iso(j["timestamp"])
        self._stale_check("USYC", asof)
        other = None
        try:
            w = self._words(self._eth_call(ORACLES["USYC"], selector("latestRoundData()")))
            other = Decimal(w[1]) / Decimal(10 ** 18)
        except Exception:
            pass
        note = self._crosscheck("USYC", price, other, "Circle oracle 0x74f2… latestRoundData")
        return Quote("USYC", price, "usyc.hashnote.com/api/price (round %s)" % j.get("roundId"), asof, (note,))

    def _usdy(self) -> Quote:
        w = self._words(self._eth_call(ORACLES["USDY"], selector("getPrice()")))
        price = Decimal(w[0]) / Decimal(10 ** 18)
        other = None
        try:
            other = Decimal(str(self._fetch(COINGECKO % "ondo-us-dollar-yield")["ondo-us-dollar-yield"]["usd"]))
        except Exception:
            pass
        note = self._crosscheck("USDY", price, other, "CoinGecko ondo-us-dollar-yield")
        return Quote("USDY", price, "Ondo USDYOracleWrapper %s getPrice()" % ORACLES["USDY"], None, (note,))

    def _ousg(self) -> Quote:
        data = selector("getAssetPrice(address)") + OUSG_ETH.lower().replace("0x", "").rjust(64, "0")
        price = Decimal(self._words(self._eth_call(ORACLES["OUSG"], data))[0]) / Decimal(10 ** 18)
        return Quote("OUSG", price, "Ondo OndoOracle %s getAssetPrice(OUSG)" % ORACLES["OUSG"], None, ("single source, no cross-check",))

    def _ustry(self) -> Quote:
        j = self._fetch(ETHERFUSE_API)
        b = next(x for x in j["stablebonds"] if x["symbol"] == "USTRY")
        if b.get("bondCurrency") != "USD":
            raise PriceUnavailable("USTRY", "bondCurrency is %r, not USD" % b.get("bondCurrency"))
        asof = datetime.fromisoformat(j["calculatedAt"][:19] + "+00:00").isoformat(timespec="seconds")
        self._stale_check("USTRY", asof)
        return Quote("USTRY", Decimal(b["tokenPriceDecimal"]), "api.etherfuse.com/lookup/stablebonds", asof, ("single source, no cross-check",))

    def coingecko_usd(self, cg_id: str) -> Quote:
        try:
            p = Decimal(str(self._fetch(COINGECKO % cg_id)[cg_id]["usd"]))
        except Exception as e:
            raise PriceUnavailable(cg_id, "CoinGecko: %s: %s" % (type(e).__name__, e))
        return Quote(cg_id, p, "CoinGecko simple/price id=%s" % cg_id, None, ())


class FixedPriceProvider:
    """Explicit, caller-supplied prices (tests / offline fixtures). Tokens not given are unavailable."""

    def __init__(self, prices: dict, source: str = "fixture", asof: Optional[str] = None):
        self.prices = {k: Decimal(str(v)) for k, v in prices.items()}
        self.source, self.asof = source, asof

    def set(self, tok: str, price):
        if price is None:
            self.prices.pop(tok, None)
        else:
            self.prices[tok] = Decimal(str(price))

    def quote(self, tok: str) -> Quote:
        if tok not in self.prices:
            raise PriceUnavailable(tok, "no fixture price")
        return Quote(tok, self.prices[tok], self.source, self.asof, ())

    def coingecko_usd(self, cg_id: str) -> Quote:
        return self.quote(cg_id)

"""t240u: Read-only public DEX / aggregator quote & catalog checks.

Checks real public read-only endpoints for PancakeSwap, VVS Finance, pump.fun, MoonPay, and PayBox.
Zero live execution, zero private keys, zero API keys stored. Where an endpoint requires an API key,
passkey grant, or returns an error/unavailable, it is reported honestly as unavailable/auth_required."""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

PANCAKESWAP_CAKE_PRICE = "https://farms-api.pancakeswap.com/price/cake"
PANCAKESWAP_TOKENS = "https://tokens.pancakeswap.finance/pancakeswap-extended.json"
VVS_TOKENS = "https://api.vvs.finance/info/api/tokens"
JUPITER_PRICE_V3 = "https://lite-api.jup.ag/price/v3"
MOONPAY_CURRENCIES = "https://api.moonpay.com/v3/currencies"
MOONPAY_BUY_QUOTE = "https://api.moonpay.com/v3/currencies/sol/buy_quote?baseCurrencyAmount=100&baseCurrencyCode=usd"
PAYBOX_URL = "https://paybox.sh"

# Verified Solana pump.fun mints already in ENCREAZE assets.py
PUMPFUN_SAMPLE_MINTS = {
    "ALLHAIL": "FZa5SU5piBXKsjiwfpMemsjM1ipekXrVwjnYJtxjpump",
    "PE": "2mUVzjZkV1hhubR47tuFGyQp44ucSttX29C3WJRTpump",
    "TEEF": "9BjKy1WNsi8ddk8XmYQH493gZJd5X3NFA845Gw6cpump",
    "mg": "7d3saiQ1yWw3Sf2vbuafHePsSVLZrJFKQz4Tp94Ppump",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _http_get(url: str, timeout: int = 10) -> tuple[int, dict | list | str]:
    req = urllib.request.Request(url, headers={"User-Agent": "encreaze-paper/1 (read-only aggregator check)", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(250_000).decode("utf-8", errors="replace")
            try:
                return r.status, json.loads(body)
            except ValueError:
                return r.status, body[:400]
    except urllib.error.HTTPError as e:
        body = e.read(4096).decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, body[:300]


def _clean_dec(v) -> str | None:
    try:
        d = Decimal(str(v))
        if not d.is_finite() or d <= 0:
            return None
        return format(d.normalize(), "f")
    except (InvalidOperation, ValueError, TypeError):
        return None


class ReadOnlyAggregators:
    """Cached, read-only public quote & availability checks for PancakeSwap, VVS Finance, pump.fun, MoonPay, PayBox."""

    def __init__(self, fetch=_http_get, ttl: int = 90, clock=time.time):
        self.fetch = fetch
        self.ttl = ttl
        self.clock = clock
        self._cache: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()

    def _cached(self, key: str, fn) -> dict:
        now = self.clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < self.ttl:
                return hit[1]
        val = fn()
        with self._lock:
            self._cache[key] = (now, val)
        return val

    def check_pancakeswap(self) -> dict:
        def _run():
            try:
                code, data = self.fetch(PANCAKESWAP_CAKE_PRICE)
                if code == 200 and isinstance(data, dict) and _clean_dec(data.get("price")):
                    return {
                        "venue": "PancakeSwap",
                        "chain": "bnb",
                        "status": "ok",
                        "public_read_only": True,
                        "live_execution": False,
                        "endpoint": PANCAKESWAP_CAKE_PRICE,
                        "sample_quote": {"symbol": "CAKE", "price_usd": _clean_dec(data["price"]), "updated_at": data.get("updatedAt")},
                        "token_list_endpoint": PANCAKESWAP_TOKENS,
                        "at": _now(),
                    }
                return {"venue": "PancakeSwap", "chain": "bnb", "status": "unavailable", "http_status": code, "public_read_only": True, "live_execution": False, "at": _now()}
            except Exception as e:  # noqa: BLE001
                return {"venue": "PancakeSwap", "chain": "bnb", "status": "unavailable", "reason": type(e).__name__, "public_read_only": True, "live_execution": False, "at": _now()}
        return self._cached("pancakeswap", _run)

    def check_vvs(self) -> dict:
        def _run():
            try:
                code, data = self.fetch(VVS_TOKENS)
                if code == 200 and isinstance(data, dict) and isinstance(data.get("data"), dict):
                    wcro = data["data"].get("0x5C7F8A570d578ED84E63fdFA7b1eE72dEae1AE23")
                    price = _clean_dec(wcro.get("price")) if isinstance(wcro, dict) else None
                    return {
                        "venue": "VVS Finance",
                        "chain": "cronos",
                        "status": "ok" if price else "unavailable",
                        "public_read_only": True,
                        "live_execution": False,
                        "endpoint": VVS_TOKENS,
                        "tokens_listed": len(data["data"]),
                        "sample_quote": {"symbol": "WCRO", "price_usd": price} if price else None,
                        "at": _now(),
                    }
                return {"venue": "VVS Finance", "chain": "cronos", "status": "unavailable", "http_status": code, "public_read_only": True, "live_execution": False, "at": _now()}
            except Exception as e:  # noqa: BLE001
                return {"venue": "VVS Finance", "chain": "cronos", "status": "unavailable", "reason": type(e).__name__, "public_read_only": True, "live_execution": False, "at": _now()}
        return self._cached("vvs", _run)

    def check_pumpfun(self) -> dict:
        def _run():
            url = JUPITER_PRICE_V3 + "?ids=" + ",".join(PUMPFUN_SAMPLE_MINTS.values())
            try:
                code, data = self.fetch(url)
                if code == 200 and isinstance(data, dict):
                    quotes = {}
                    for sym, mint in PUMPFUN_SAMPLE_MINTS.items():
                        row = data.get(mint)
                        if isinstance(row, dict) and _clean_dec(row.get("usdPrice")):
                            quotes[sym] = {
                                "mint": mint,
                                "price_usd": _clean_dec(row["usdPrice"]),
                                "liquidity_usd": _clean_dec(row.get("liquidity")),
                                "launchpad": row.get("launchpad"),
                            }
                    return {
                        "venue": "pump.fun (via Jupiter Price API v3)",
                        "chain": "solana",
                        "status": "ok" if quotes else "unavailable",
                        "public_read_only": True,
                        "live_execution": False,
                        "endpoint": JUPITER_PRICE_V3,
                        "direct_frontend_api_status": "frontend-api-v3.pump.fun returned HTTP 404 on public /coins endpoints; Jupiter v3 provides live pump.fun launchpad quotes publicly",
                        "sample_quotes": quotes,
                        "at": _now(),
                    }
                return {"venue": "pump.fun", "chain": "solana", "status": "unavailable", "http_status": code, "public_read_only": True, "live_execution": False, "at": _now()}
            except Exception as e:  # noqa: BLE001
                return {"venue": "pump.fun", "chain": "solana", "status": "unavailable", "reason": type(e).__name__, "public_read_only": True, "live_execution": False, "at": _now()}
        return self._cached("pumpfun", _run)

    def check_moonpay(self) -> dict:
        def _run():
            try:
                c_code, c_data = self.fetch(MOONPAY_CURRENCIES)
                q_code, _ = self.fetch(MOONPAY_BUY_QUOTE)
                return {
                    "venue": "MoonPay",
                    "chain": "multi-chain",
                    "status": "auth_required_for_quotes",
                    "public_read_only": False,
                    "live_execution": False,
                    "catalog_endpoint": MOONPAY_CURRENCIES,
                    "catalog_http_status": c_code,
                    "catalog_count": len(c_data) if c_code == 200 and isinstance(c_data, list) else None,
                    "quote_endpoint": MOONPAY_BUY_QUOTE,
                    "quote_http_status": q_code,
                    "note": "MoonPay /v3/currencies catalog is public, but /v3/currencies/*/buy_quote requires a MoonPay publishable apiKey (HTTP 401 without key). No API key is configured; quotes are unavailable.",
                    "at": _now(),
                }
            except Exception as e:  # noqa: BLE001
                return {"venue": "MoonPay", "chain": "multi-chain", "status": "unavailable", "reason": type(e).__name__, "public_read_only": False, "live_execution": False, "at": _now()}
        return self._cached("moonpay", _run)

    def check_paybox(self) -> dict:
        return {
            "venue": "PayBox (https://paybox.sh)",
            "chain": "multi-chain",
            "status": "auth_required",
            "public_read_only": False,
            "live_execution": False,
            "endpoint": PAYBOX_URL,
            "note": "PayBox (by MoonPay) is a passkey-gated non-custodial wallet/CLI for AI agents, not an unauthenticated public swap-quote HTTP API. Not connected; no passkey or wallet grant is stored.",
            "at": _now(),
        }

    def summary(self) -> dict:
        venues = [
            self.check_pancakeswap(),
            self.check_vvs(),
            self.check_pumpfun(),
            self.check_moonpay(),
            self.check_paybox(),
        ]
        return {
            "mode": "PAPER",
            "read_only": True,
            "live_execution": False,
            "venues": venues,
            "public_ok": [v["venue"] for v in venues if v.get("status") == "ok"],
            "auth_or_unavailable": [v["venue"] for v in venues if v.get("status") != "ok"],
            "native_and_cross_chain_note": "ENCREAZE aggregates real read-only public quotes where available (Jupiter, DefiLlama, Kraken, Coinbase, PancakeSwap, VVS Finance, pump.fun via Jupiter v3) and never fabricates quotes for auth-gated venues (MoonPay quotes, PayBox).",
            "at": _now(),
        }

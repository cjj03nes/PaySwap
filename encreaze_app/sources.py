"""t231u: the tech-stack aggregation. Every public source ENCREAZE reads without a paid key, grouped by kind, with failover and averaging rules.

  * Price feeds / oracles (numeric): DefiLlama coins, Jupiter Price v3, Kraken Ticker (crypto + xStocks), CoinGecko simple price, Coinbase exchange rates,
    Pyth Hermes (oracle). marketPrice = the AVERAGE of the sources that actually returned a valid, fresh, non-outlier price for that asset
    (guard.check_reading + guard.consensus). Failed or rejected sources are left out and named. If none returns a price the price is unavailable.
  * RPC nodes (balances / account lookups): a pool of public endpoints per chain. A balance is an exact value, so it is NOT averaged across nodes
    (an average of a lagging node and a current node is a balance that never existed); the first node that answers is used and the others are the failover.
  * Explorers / viewers / trackers: public links only (nothing is read from them for balances).
No private RPC URL, API key or token is listed or read here. Nothing is sent, signed or broadcast."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

ZEROPOINT_LUCK_MODE = "score"
UA = {"User-Agent": "encreaze-paper/1 (local dashboard, read-only)", "Accept": "application/json"}

RPC_POOLS = {   # first entry = the endpoint the code used before t231u; the rest are public failovers (no key)
    "solana": ["https://api.mainnet-beta.solana.com", "https://solana-rpc.publicnode.com"],   # solana.drpc.org answered HTTP 400 without a key (2026-12-15): dropped
    "ethereum": ["https://ethereum-rpc.publicnode.com", "https://1rpc.io/eth", "https://eth.drpc.org", "https://eth.llamarpc.com", "https://cloudflare-eth.com"],
    "bnb": ["https://bsc-rpc.publicnode.com", "https://bsc-dataseed.bnbchain.org", "https://1rpc.io/bnb", "https://bsc.drpc.org"],
    "arbitrum": ["https://arbitrum-one-rpc.publicnode.com", "https://arb1.arbitrum.io/rpc", "https://1rpc.io/arb", "https://arbitrum.drpc.org"],
    "cronos": ["https://evm.cronos.org", "https://cronos-evm-rpc.publicnode.com", "https://cronos.drpc.org"],
}
REST_POOLS = {  # same idea for REST balance APIs: the path after the base is identical on every member
    "bitcoin": ["https://mempool.space/api/address/", "https://blockstream.info/api/address/"],
    "stellar": ["https://horizon.stellar.org/accounts/", "https://horizon.stellar.lobstr.co/accounts/"],
    "pi": ["https://api.mainnet.minepi.com/accounts/"],
}
RPC_PROBE = {"solana": ("getSlot", []), "ethereum": ("eth_blockNumber", []), "bnb": ("eth_blockNumber", []), "arbitrum": ("eth_blockNumber", []),
             "cronos": ("eth_blockNumber", [])}
REST_PROBE = {"bitcoin": "https://{host}/api/blocks/tip/height", "stellar": "https://{host}/", "pi": "https://{host}/"}
PRICE_FEEDS = {
    "DefiLlama coins": "https://coins.llama.fi/prices/current/coingecko:solana,coingecko:bitcoin,coingecko:ethereum",
    "Jupiter Price v3": "https://lite-api.jup.ag/price/v3?ids=So11111111111111111111111111111111111111112",
    "Kraken Ticker": "https://api.kraken.com/0/public/Ticker?pair=SOLUSD,XBTUSD,ETHUSD",
    "CoinGecko simple price": "https://api.coingecko.com/api/v3/simple/price?ids=solana,bitcoin,ethereum&vs_currencies=usd&include_last_updated_at=true",
    "Coinbase exchange rates": "https://api.coinbase.com/v2/exchange-rates?currency=USD",
    "Pyth Hermes (oracle)": "https://hermes.pyth.network/v2/updates/price/latest?ids[]=0xef0d8b6fda2ceba41da15d4095d1da392a0d2f8ed0c6c7bc0f4cfac8c280b56d&parsed=true",
}
VIEWERS = {   # public explorers / trackers (links only)
    "solana": ["https://solscan.io/account/", "https://explorer.solana.com/address/", "https://solana.fm/address/"],
    "ethereum": ["https://etherscan.io/address/", "https://ethplorer.io/address/", "https://blockscout.com/eth/mainnet/address/"],
    "bnb": ["https://bscscan.com/address/"], "arbitrum": ["https://arbiscan.io/address/"], "cronos": ["https://explorer.cronos.org/address/"],
    "bitcoin": ["https://mempool.space/address/", "https://blockstream.info/address/"],
    "stellar": ["https://stellar.expert/explorer/public/account/"], "pi": ["https://blockexplorer.minepi.com/mainnet/accounts/"],
    "trackers": ["https://www.coingecko.com/en/coins/", "https://defillama.com/", "https://www.geckoterminal.com/solana/pools"],
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def host(url: str) -> str:
    """Host part of a URL (reports name hosts, never full private URLs)."""
    return url.split("//", 1)[-1].split("/", 1)[0]


def http_get(url: str, timeout: int = 15):
    """Plain public JSON GET (no key)."""
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return json.loads(r.read().decode())


def http_rpc(url: str, method: str, params: list, timeout: int = 15):
    """Plain public JSON-RPC POST (no key); an RPC error answer raises."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=body, headers={**UA, "Content-Type": "application/json"}), timeout=timeout) as r:
        d = json.loads(r.read().decode())
    if d.get("error"):
        raise RuntimeError(f"{method}: {d['error']}")
    return d["result"]


def _pool_for_rpc(url: str) -> list:
    for urls in RPC_POOLS.values():
        if url in urls:
            return [url] + [u for u in urls if u != url]
    return [url]


def _pool_for_get(url: str) -> list:
    for bases in REST_POOLS.values():
        for b in bases:
            if url.startswith(b):
                tail = url[len(b):]
                return [url] + [o + tail for o in bases if o != b]
    return [url]


def _definitive(e: Exception) -> bool:
    """A real answer that another node would give too (404 = account does not exist; 400 = bad request): no failover."""
    return isinstance(e, urllib.error.HTTPError) and e.code in (400, 404)


def failover_rpc(url: str, method: str, params: list, timeout: int = 15, rpc=http_rpc):
    """JSON-RPC with failover across the chain's public pool (the first node that answers is used)."""
    last = None
    for u in _pool_for_rpc(url):
        try:
            return rpc(u, method, params, timeout=timeout)
        except Exception as e:  # noqa: BLE001   (any node error, incl. HTTP 400 from one node, moves on to the next node)
            last = e
    raise last


def failover_get(url: str, timeout: int = 15, get=http_get):
    """REST GET with failover across the matching public pool (404 / 400 are real answers and are not retried elsewhere)."""
    last = None
    for u in _pool_for_get(url):
        try:
            return get(u, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            if _definitive(e):
                raise
            last = e
    raise last


def probe(fetch=http_get, rpc=http_rpc, timeout: int = 10) -> dict:
    """Live check of every source in the stack: ok / failed with latency. Reports hosts only. Used by the t231u tech-stack check."""
    jobs = []
    for chain, urls in RPC_POOLS.items():
        m, p = RPC_PROBE[chain]
        for u in urls:
            jobs.append(("rpc", chain, u, lambda u=u, m=m, p=p: rpc(u, m, p, timeout=timeout)))
    for chain, bases in REST_POOLS.items():
        for b in bases:
            jobs.append(("rest", chain, b, lambda b=b, c=chain: fetch(REST_PROBE[c].format(host=host(b)), timeout=timeout)))
    for name, u in PRICE_FEEDS.items():
        jobs.append(("price", name, u, lambda u=u: fetch(u, timeout=timeout)))

    def run(j):
        kind, group, url, fn = j
        t0 = time.time()
        try:
            v = fn()
            ok = v is not None and v != {} and v != []
            return {"kind": kind, "group": group, "host": host(url), "status": "ok" if ok else "failed", "ms": int((time.time() - t0) * 1000),
                    **({} if ok else {"reason": "empty answer"})}
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", None)
            return {"kind": kind, "group": group, "host": host(url), "status": "failed", "ms": int((time.time() - t0) * 1000),
                    "reason": f"HTTP {code}" if code else type(e).__name__}
    with ThreadPoolExecutor(max_workers=8) as ex:
        rows = list(ex.map(run, jobs))
    return {"at": _now(), "rows": rows, "ok": sum(r["status"] == "ok" for r in rows), "failed": sum(r["status"] != "ok" for r in rows)}
